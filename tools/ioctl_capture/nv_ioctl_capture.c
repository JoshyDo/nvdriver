// LD_PRELOAD shim: records every ioctl a userspace process sends to /dev/nvidia* as JSON lines.
// It only reads the caller's memory (before and after the real ioctl); it changes nothing.
//
//   gcc -shared -fPIC -O1 -pthread -o nv_ioctl_capture.so nv_ioctl_capture.c -ldl
//   NV_CAPTURE_OUT=/path/capture.jsonl LD_PRELOAD=./nv_ioctl_capture.so <workload>
//
// Per record: seq, tid, t_ns (CLOCK_MONOTONIC when the call started; comparable across the processes of
// one boot that share a time namespace, since each namespace may offset the clock), dur_ns, dev, request,
// nr, rc, errno, "in" (top-level struct before), "out" (after),
// and for RM_CONTROL (0x2a) / RM_ALLOC (0x2b), NVKMS (0x0), and DRM buffer ioctls the nested
// parameter buffer "pin"/"pout", heap-allocated per call up to MAX_PARAM_BYTES (16 MiB),
// plus a nested list "pin2"/"pout2" for the RM controls that point at one from their
// parameter struct (0x801104, 0x801x01 caps tables, 0x20800101).
// If a requested parameter buffer exceeds MAX_PARAM_BYTES, cannot be allocated, or cannot be read
// in full, the record sets "param_truncated":true with "param_size", "param_kept_in", and
// "param_kept_out" instead of silently cutting the payload.
// No other nested pointers are followed. Set NV_CAPTURE_UVM_ABI to 580 or 620 for
// the corresponding RM list limits and known UVM blocks with rm_status. By default
// use the smaller 580 limits and the 512-byte fallback for unencoded requests.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

static FILE *out;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_once_t ioctl_once = PTHREAD_ONCE_INIT;
static pthread_once_t out_once = PTHREAD_ONCE_INIT;
static unsigned long seq;
static int (*real_ioctl)(int, unsigned long, ...);

static int uvm_abi;

enum { RM_TOP_MAX = 1024, UVM_TOP_MAX = 512 };

enum { RM_ALLOC_EVENT_PARAMS = 24 }; /* NV0005_ALLOC_PARAMETERS */

struct uvm_layout { size_t size, status; };

/* CUDA replay subset of uvm_ioctl.h and uvm_linux_ioctl.h. */
static struct uvm_layout uvm_layout_for(unsigned long request) {
    switch (request) {
    case 0x30000001: return (struct uvm_layout){16, 8}; /* INITIALIZE */
    case 0x17: /* CREATE_RANGE_GROUP */
    case 0x18: /* DESTROY_RANGE_GROUP */
        if (uvm_abi == 580) return (struct uvm_layout){16, 8};
        break;
    case 0x19: return (struct uvm_layout){32, 28}; /* REGISTER_GPU_VASPACE */
    case 0x1a: return (struct uvm_layout){20, 16}; /* UNREGISTER_GPU_VASPACE */
    case 0x1b: return (struct uvm_layout){56, 48}; /* REGISTER_CHANNEL */
    /* FREE and UNREGISTER_CHANNEL can switch layout per open file.
     * A process-wide ABI setting cannot identify their status offsets. */
    case 0x21: return (struct uvm_layout){9264, 9260}; /* MAP_EXTERNAL_ALLOCATION */
    case 0x25: return (struct uvm_layout){40, 36}; /* REGISTER_GPU */
    case 0x26: return (struct uvm_layout){20, 16}; /* UNREGISTER_GPU */
    case 0x27: /* PAGEABLE_MEM_ACCESS */
    case 0x4b: return (struct uvm_layout){8, 4}; /* MM_INITIALIZE */
    case 0x41: return (struct uvm_layout){40, 32}; /* MAP_DYNAMIC_PARALLELISM_REGION */
    case 0x44: return (struct uvm_layout){9248, 9240}; /* ALLOC_SEMAPHORE_POOL */
    case 0x46: return (struct uvm_layout){24, 20}; /* PAGEABLE_MEM_ACCESS_ON_GPU */
    case 0x48: /* VALIDATE_VA_RANGE */
    case 0x49: return (struct uvm_layout){24, 16}; /* CREATE_EXTERNAL_RANGE */
    }
    return (struct uvm_layout){0};
}

/* Upper bound per nested parameter buffer (pin/pout) so a bogus length cannot OOM the caller. */
static const size_t MAX_PARAM_BYTES = 16UL << 20;

static void resolve_real_ioctl(void) {
    real_ioctl = dlsym(RTLD_NEXT, "ioctl");
}

static void open_capture_out(void) {
    const char *path = getenv("NV_CAPTURE_OUT");
    const char *abi = getenv("NV_CAPTURE_UVM_ABI");
    if (abi && strcmp(abi, "580") == 0) uvm_abi = 580;
    if (abi && strcmp(abi, "620") == 0) uvm_abi = 620;
    out = fopen(path ? path : "/dev/stderr", "a");
    if (out) setvbuf(out, NULL, _IOFBF, 1 << 16);
}

static size_t safe_read(const void *p, void *dst, size_t n) {
    size_t done = 0;
    if (!p) return 0;
    while (done < n) {
        size_t step = 4096 - (((uintptr_t)p + done) & 4095);
        if (step > n - done) step = n - done;
        struct iovec l = {(char *)dst + done, step}, r = {(char *)p + done, step};
        if (process_vm_readv(getpid(), &l, 1, &r, 1, 0) != (ssize_t)step) break;
        done += step;
    }
    return done;
}

static void hex(const unsigned char *b, size_t n) {
    for (size_t i = 0; i < n; i++) fprintf(out, "%02x", b[i]);
}

static void json_str(const char *s) {
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        if (*p == '"' || *p == '\\') {
            fputc('\\', out);
            fputc(*p, out);
        } else if (*p < 0x20) {
            fprintf(out, "\\u%04x", *p);
        } else {
            fputc(*p, out);
        }
    }
}

int ioctl(int fd, unsigned long req, ...) {
    int saved_errno = errno;
    va_list ap;
    va_start(ap, req);
    void *arg = va_arg(ap, void *);
    va_end(ap);

    pthread_once(&ioctl_once, resolve_real_ioctl);
    if (!real_ioctl) {
        errno = ENOSYS;
        return -1;
    }

    char link[64], dev[128];
    int nv = 0;
    if (fd >= 0) {
        snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
        ssize_t dn = readlink(link, dev, sizeof dev - 1);
        if (dn > 0) {
            dev[dn] = 0;
            nv = strncmp(dev, "/dev/nvidia", 11) == 0;
            if (!nv && getenv("NV_CAPTURE_DRM") && strncmp(dev, "/dev/dri/", 9) == 0)
                nv = 1;
        }
    }
    if (!nv) {
        errno = saved_errno;
        return real_ioctl(fd, req, arg);
    }

    pthread_once(&out_once, open_capture_out);
    unsigned type = (req >> 8) & 0xff, nr = req & 0xff;
    size_t size = (req >> 16) & 0x3fff;
    int is_rm = type == 'F';
    int is_drm = type == 'd';
    int is_nvkms = type == 'm';
    int is_uvm = uvm_abi && (strcmp(dev, "/dev/nvidia-uvm") == 0 ||
                             strcmp(dev, "/dev/nvidia-rs-uvm") == 0);
    struct uvm_layout uvm = is_uvm ? uvm_layout_for(req) : (struct uvm_layout){0};
    size_t cap = uvm.size ? uvm.size : (is_rm || is_drm || is_nvkms ? size : 512);
    size_t limit = uvm.size ? UVM_TOP_MAX : RM_TOP_MAX;
    if (cap > limit) cap = limit;

    static __thread unsigned char top_in[RM_TOP_MAX], top_out[RM_TOP_MAX];
    unsigned char *pin = NULL, *pout = NULL;
    size_t top_in_n = 0, plen = 0, pin_n = 0;
    uint64_t pptr = 0, req_plen = 0;
    int param_alloc_failed = 0;
    /* Nested parameter list: a few RM controls carry a pointer to a small list
     * inside the parameter struct (GR_GET_INFO 0x801104, the 0x801x01 caps
     * tables, GPU_GET_INFO 0x20800101). Record that list before/after the ioctl
     * as pin2/pout2. */
    unsigned char *nin = NULL, *nout = NULL;
    size_t nested_len = 0, nin_n = 0, nout_n = 0;
    uint64_t nested_ptr = 0;
    if (out) {
        top_in_n = safe_read(arg, top_in, cap);
        if (is_rm && (nr == 0x2a || nr == 0x2b)) {
            uint32_t l = 0;
            if (nr == 0x2a && top_in_n >= 28) {
                memcpy(&pptr, top_in + 16, 8);
                memcpy(&l, top_in + 24, 4);
            } else if (nr == 0x2b && size >= 48 && top_in_n >= 36) {
                memcpy(&pptr, top_in + 16, 8);
                memcpy(&l, top_in + 32, 4);
            } else if (nr == 0x2b && size < 48 && top_in_n >= 28) {
                memcpy(&pptr, top_in + 16, 8);
                memcpy(&l, top_in + 24, 4);
            }
            if (nr == 0x2b && !l && pptr && top_in_n >= 16) {
                uint32_t class;
                memcpy(&class, top_in + 12, sizeof class);
                /* A zero paramsSize lets RM choose the class's fixed layout. */
                if (class == 0x05 || class == 0x79)
                    l = RM_ALLOC_EVENT_PARAMS;
                /* CUDA 580 sends NV_MEMORY_ALLOCATION_PARAMS this way. */
                else if (class == 0x40 && size == 48)
                    l = 128;
            }
            if (pptr != 0)
                req_plen = l;
        } else if (is_nvkms && nr == 0 && top_in_n >= 16) {
            uint32_t l = 0;
            memcpy(&l, top_in + 4, 4);
            memcpy(&pptr, top_in + 8, 8);
            if (pptr != 0)
                req_plen = l;
        } else if (is_drm && (nr == 0x41 || nr == 0x49 || nr == 0x4d || nr == 0x54) && top_in_n >= 24) {
            uint64_t l = 0;
            memcpy(&pptr, top_in + 8, 8);
            memcpy(&l, top_in + 16, 8);
            if (pptr != 0)
                req_plen = l;
        }
        if (req_plen > 0) {
            plen = req_plen > MAX_PARAM_BYTES ? MAX_PARAM_BYTES : (size_t)req_plen;
            pin = malloc(plen);
            pout = malloc(plen);
            if (pin && pout) {
                pin_n = safe_read((void *)(uintptr_t)pptr, pin, plen);
                if (is_rm && nr == 0x2a && req_plen == 16 && pin_n == 16) {
                    uint32_t ncmd = 0, ncnt = 0;
                    memcpy(&ncmd, top_in + 8, 4);
                    memcpy(&ncnt, pin + 0, 4);
                    memcpy(&nested_ptr, pin + 8, 8);
                    if (ncmd == 0x801104) {
                        if (ncnt > 0 && ncnt <= (uvm_abi == 620 ? 0x3fU : 0x3aU))
                            nested_len = (size_t)ncnt * 8;
                    } else if (ncmd == 0x801102 || ncmd == 0x801301 ||
                               ncmd == 0x801401 || ncmd == 0x801701) {
                        if (ncnt > 0 && ncnt <= 64)
                            nested_len = ncnt;
                    } else if (ncmd == 0x20800101) {
                        if (ncnt > 0 && ncnt <= (uvm_abi == 620 ? 0x49U : 0x46U))
                            nested_len = (size_t)ncnt * 8;
                    }
                    if (nested_len && nested_ptr) {
                        nin = malloc(nested_len);
                        nout = malloc(nested_len);
                        if (nin && nout)
                            nin_n = safe_read((void *)(uintptr_t)nested_ptr, nin, nested_len);
                        else {
                            free(nin);
                            free(nout);
                            nin = nout = NULL;
                            nested_len = 0;
                        }
                    }
                }
            } else {
                free(pin);
                free(pout);
                pin = pout = NULL;
                plen = 0;
                param_alloc_failed = 1;
            }
        }
    }

    errno = saved_errno;
    struct timespec ts0 = {0, 0}, ts1 = {0, 0};
    clock_gettime(CLOCK_MONOTONIC, &ts0);
    int rc = real_ioctl(fd, req, arg);
    int err = errno;
    clock_gettime(CLOCK_MONOTONIC, &ts1);
    long long dur_ns = (long long)(ts1.tv_sec - ts0.tv_sec) * 1000000000LL + (long long)(ts1.tv_nsec - ts0.tv_nsec);
    if (dur_ns < 0) dur_ns = 0;

    if (out) {
        size_t top_out_n = safe_read(arg, top_out, cap);
        size_t pout_n = plen ? safe_read((void *)(uintptr_t)pptr, pout, plen) : 0;
        int param_truncated = param_alloc_failed ||
            (req_plen > 0 && (req_plen > MAX_PARAM_BYTES || pin_n < req_plen || pout_n < req_plen));
        pthread_mutex_lock(&lock);
        long long t_ns = (long long)ts0.tv_sec * 1000000000LL + (long long)ts0.tv_nsec;
        fprintf(out, "{\"seq\":%lu,\"tid\":%ld,\"t_ns\":%lld,\"dur_ns\":%lld,\"dev\":\"",
                seq++, (long)syscall(SYS_gettid), t_ns, dur_ns);
        json_str(dev);
        fprintf(out, "\",\"request\":\"0x%lx\",\"nr\":\"0x%x\",\"rc\":%d,\"errno\":%d,\"in\":\"",
                req, nr, rc, rc < 0 ? err : 0);
        hex(top_in, top_in_n);
        fprintf(out, "\",\"out\":\"");
        hex(top_out, top_out_n);
        fprintf(out, "\"");
        if (uvm.size && rc == 0 && top_out_n == cap) {
            uint32_t status;
            /* Keep the 512-byte capture limit. For large blocks only read the
             * trailing status word after a successful call. */
            int have = uvm.status + sizeof status <= top_out_n;
            if (have)
                memcpy(&status, top_out + uvm.status, sizeof status);
            else
                have = safe_read((const void *)((uintptr_t)arg + uvm.status),
                                 &status, sizeof status) == sizeof status;
            if (have)
                fprintf(out, ",\"rm_status\":%u", status);
        }
        if (nested_len && nested_ptr && nin && nout) {
            nout_n = safe_read((void *)(uintptr_t)nested_ptr, nout, nested_len);
            /* Only a full pair of reads is a snapshot: a failed/partial read is
             * omitted rather than emitted as a complete record. */
            if (nin_n == nested_len && nout_n == nested_len) {
                fprintf(out, ",\"pin2\":\"");
                hex(nin, nin_n);
                fprintf(out, "\",\"pout2\":\"");
                hex(nout, nout_n);
                fprintf(out, "\"");
            }
        }
        if (plen || param_truncated) {
            fprintf(out, ",\"pin\":\"");
            if (pin_n) hex(pin, pin_n);
            fprintf(out, "\",\"pout\":\"");
            if (pout_n) hex(pout, pout_n);
            fprintf(out, "\"");
            if (param_truncated) {
                fprintf(out,
                        ",\"param_truncated\":true,\"param_size\":%" PRIu64
                        ",\"param_kept_in\":%zu,\"param_kept_out\":%zu",
                        req_plen, pin_n, pout_n);
            }
        }
        fprintf(out, "}\n");
        fflush(out);
        pthread_mutex_unlock(&lock);
    }
    free(pin);
    free(pout);
    free(nin);
    free(nout);
    errno = err;
    return rc;
}
