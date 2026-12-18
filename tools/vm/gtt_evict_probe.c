// SPDX-License-Identifier: MIT
/* Standalone raw-RM guest probe for #618 Tier 2 (GV100 idle eviction & first-map promotion).
 *
 * Uses only /dev/nvidiactl and /dev/nvidia0 (no CUDA context; only the scrub CE channel
 * is active) and runs the exact 6-step sequence against both Control (gtt_evict=0) and
 * Test (gtt_evict=1) VFIO guests:
 *   1. Allocate A first (default 32 MiB class 0x40, contiguous VRAM, pitch, no aliases/pins).
 *   2. CPU-map A via BAR1, write a deterministic SplitMix64 pattern, sfence + readback-verify
 *      its SHA-256, then fully munmap, close the map fd, and NV_ESC_RM_UNMAP_MEMORY.
 *   3. Fill VRAM with equal class 0x40 grants until the next request B hits VRAM pressure.
 *   4. Verify B's returned backing matches --mode (control: non-contiguous GTT spill;
 *      test: contiguous VRAM grant reusing A's exact original extent).
 *   5. Free B. Do not CPU-map A while displaced. Request the first GPU map (0x57) of A.
 *   6. Unmap GPU DMA (0x58), CPU-map A, read back all bytes, verify SHA-256 matches step 2,
 *      then clean up all RM handles and re-check kernel taint.
 *
 * Build: gcc -O2 -Wall -Wextra -Werror -static tools/vm/gtt_evict_probe.c -o gtt_evict_probe
 * Offline ABI + SHA-256 check: ./gtt_evict_probe --self-check
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/utsname.h>
#include <unistd.h>

#define CTL_NODE "/dev/nvidiactl"
#define GPU_NODE "/dev/nvidia0"
#define ESC(nr, size) _IOC(_IOC_READ | _IOC_WRITE, 'F', (nr), (size))

#define DEFAULT_GRANT_MIB 32U
#define MAX_GRANT_MIB 256U
#define DEFAULT_MAX_FILLERS 128U
#define MAX_ALLOWED_FILLERS 2048U

enum probe_mode {
    MODE_ANY = 0,
    MODE_CONTROL = 1,
    MODE_TEST = 2,
};

struct nvos64 {
    uint32_t root, parent, object, klass;
    uint64_t params, rights;
    uint32_t size, flags, status, pad;
};
struct nvos00 {
    uint32_t root, parent, object, status;
};
struct card {
    uint8_t valid, pad[3];
    uint32_t domain;
    uint8_t bus, slot, function, pad2;
    uint16_t vendor, device;
    uint32_t gpu_id;
    uint16_t irq, pad3;
    uint64_t reg, reg_size, fb, fb_size;
    uint32_t minor;
    uint8_t name[10], pad4[2];
};
struct dev_alloc {
    uint32_t device, share, target_client, target_device, flags, pad;
    uint64_t size, start, limit;
    uint32_t mode, pad2;
};
struct virt_alloc {
    uint64_t offset;
    uint64_t limit;
    uint32_t h_va_space;
    uint32_t pad;
};
struct memory {
    uint32_t owner, type, flags, width, height, pitch, attr, attr2, format, compr, zcull, pad;
    uint64_t range_lo, range_hi, size, alignment, offset, limit, address;
    uint32_t ctag, space, internal, tag, node, pad2;
};
struct nvos33 {
    uint32_t client, device, memory, pad;
    uint64_t offset, length, address;
    uint32_t status, flags;
    int32_t fd;
    uint32_t pad2;
};
struct nvos34 {
    uint32_t client, device, memory, pad;
    uint64_t address;
    uint32_t status, flags;
};
struct nvos46 {
    uint32_t client, device, dma, memory;
    uint64_t offset, length;
    uint32_t flags, flags2, kind_override, pad;
    uint64_t dma_offset;
    uint32_t status, pad2;
};
struct nvos47 {
    uint32_t client, device, dma, memory;
    uint32_t flags, pad;
    uint64_t dma_offset, size;
    uint32_t status, pad2;
};

/* --- Self-contained FIPS 180-4 SHA-256 --- */
struct sha256_ctx {
    uint32_t h[8];
    uint64_t bitlen;
    uint8_t buf[64];
    size_t len;
};

static const uint32_t sha256_k[64] = {
    0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
    0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u, 0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
    0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu, 0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
    0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
    0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u, 0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
    0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u, 0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
    0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
    0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u, 0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u
};

static inline uint32_t rotr32(uint32_t x, unsigned n) { return (x >> n) | (x << (32 - n)); }

static void sha256_transform(struct sha256_ctx *c, const uint8_t blk[64])
{
    uint32_t w[64];
    for (int i = 0; i < 16; ++i) {
        w[i] = ((uint32_t)blk[i * 4] << 24) | ((uint32_t)blk[i * 4 + 1] << 16) |
               ((uint32_t)blk[i * 4 + 2] << 8) | (uint32_t)blk[i * 4 + 3];
    }
    for (int i = 16; i < 64; ++i) {
        uint32_t s0 = rotr32(w[i - 15], 7) ^ rotr32(w[i - 15], 18) ^ (w[i - 15] >> 3);
        uint32_t s1 = rotr32(w[i - 2], 17) ^ rotr32(w[i - 2], 19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }
    uint32_t a = c->h[0], b = c->h[1], cc = c->h[2], d = c->h[3];
    uint32_t e = c->h[4], f = c->h[5], g = c->h[6], h = c->h[7];
    for (int i = 0; i < 64; ++i) {
        uint32_t S1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t temp1 = h + S1 + ch + sha256_k[i] + w[i];
        uint32_t S0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
        uint32_t maj = (a & b) ^ (a & cc) ^ (b & cc);
        uint32_t temp2 = S0 + maj;
        h = g; g = f; f = e; e = d + temp1;
        d = cc; cc = b; b = a; a = temp1 + temp2;
    }
    c->h[0] += a; c->h[1] += b; c->h[2] += cc; c->h[3] += d;
    c->h[4] += e; c->h[5] += f; c->h[6] += g; c->h[7] += h;
}

static void sha256_init(struct sha256_ctx *c)
{
    c->h[0] = 0x6a09e667u; c->h[1] = 0xbb67ae85u; c->h[2] = 0x3c6ef372u; c->h[3] = 0xa54ff53au;
    c->h[4] = 0x510e527fu; c->h[5] = 0x9b05688cu; c->h[6] = 0x1f83d9abu; c->h[7] = 0x5be0cd19u;
    c->bitlen = 0;
    c->len = 0;
}

static void sha256_update(struct sha256_ctx *c, const uint8_t *data, size_t n)
{
    while (n > 0) {
        if (c->len == 0 && n >= 64) {
            sha256_transform(c, data);
            c->bitlen += 512;
            data += 64;
            n -= 64;
        } else {
            size_t take = 64 - c->len;
            if (take > n) take = n;
            memcpy(c->buf + c->len, data, take);
            c->len += take;
            data += take;
            n -= take;
            if (c->len == 64) {
                sha256_transform(c, c->buf);
                c->bitlen += 512;
                c->len = 0;
            }
        }
    }
}

static void sha256_final(struct sha256_ctx *c, uint8_t out[32])
{
    uint64_t total_bits = c->bitlen + (uint64_t)c->len * 8ULL;
    c->buf[c->len++] = 0x80;
    if (c->len > 56) {
        memset(c->buf + c->len, 0, 64 - c->len);
        sha256_transform(c, c->buf);
        c->len = 0;
    }
    memset(c->buf + c->len, 0, 56 - c->len);
    for (int i = 0; i < 8; ++i)
        c->buf[56 + i] = (uint8_t)(total_bits >> (56 - 8 * i));
    sha256_transform(c, c->buf);
    for (int i = 0; i < 8; ++i) {
        out[i * 4 + 0] = (uint8_t)(c->h[i] >> 24);
        out[i * 4 + 1] = (uint8_t)(c->h[i] >> 16);
        out[i * 4 + 2] = (uint8_t)(c->h[i] >> 8);
        out[i * 4 + 3] = (uint8_t)(c->h[i]);
    }
}

static void sha256_hex(const void *data, size_t n, char out[65])
{
    struct sha256_ctx ctx;
    uint8_t digest[32];
    sha256_init(&ctx);
    sha256_update(&ctx, (const uint8_t *)data, n);
    sha256_final(&ctx, digest);
    for (int i = 0; i < 32; ++i)
        snprintf(out + i * 2, 3, "%02x", digest[i]);
    out[64] = '\0';
}

static int run_self_check(void)
{
    if (sizeof(struct nvos64) != 48 || sizeof(struct nvos00) != 16 ||
        sizeof(struct card) != 72 || sizeof(struct dev_alloc) != 56 ||
        sizeof(struct virt_alloc) != 24 || sizeof(struct memory) != 128 ||
        sizeof(struct nvos33) != 56 || sizeof(struct nvos34) != 32 ||
        sizeof(struct nvos46) != 64 || sizeof(struct nvos47) != 48) {
        fprintf(stderr, "ABI struct size mismatch\n");
        return 1;
    }
    char hex[65];
    sha256_hex("", 0, hex);
    if (strcmp(hex, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855") != 0) {
        fprintf(stderr, "SHA-256 empty vector failed: %s\n", hex);
        return 1;
    }
    sha256_hex("abc", 3, hex);
    if (strcmp(hex, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad") != 0) {
        fprintf(stderr, "SHA-256 abc vector failed: %s\n", hex);
        return 1;
    }
    const char *two_blk = "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
    sha256_hex(two_blk, strlen(two_blk), hex);
    if (strcmp(hex, "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1") != 0) {
        fprintf(stderr, "SHA-256 56-byte vector failed: %s\n", hex);
        return 1;
    }
    printf("GTT_EVICT_PROBE_SELF_CHECK PASS\n");
    return 0;
}

static void kmsg_mark(const char *fmt, ...)
{
    static int kfd = -1;
    char buf[512];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf) - 1, fmt, ap);
    va_end(ap);
    if (n <= 0) return;
    if (n >= (int)sizeof(buf) - 1) n = (int)sizeof(buf) - 2;
    buf[n++] = '\n';
    buf[n] = '\0';
    fputs(buf, stdout);
    fflush(stdout);
    if (kfd < 0) kfd = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);
    if (kfd >= 0) {
        ssize_t r = write(kfd, buf, (size_t)n);
        (void)r;
    }
}

static int read_taint(unsigned long *out)
{
    FILE *tf = fopen("/proc/sys/kernel/tainted", "r");
    if (!tf) return -1;
    int ok = (fscanf(tf, "%lu", out) == 1) ? 0 : -1;
    fclose(tf);
    return ok;
}

static uint32_t rm_alloc_root(int fd, uint32_t *client_out)
{
    struct nvos64 a;
    memset(&a, 0, sizeof(a));
    a.status = 0xdddddddd;
    if (ioctl(fd, ESC(0x2b, sizeof(a)), &a) != 0) return 0xffffffffu;
    *client_out = a.object;
    return a.status;
}

static uint32_t rm_alloc(int fd, uint32_t client, uint32_t parent, uint32_t handle, uint32_t klass, void *params)
{
    struct nvos64 a;
    memset(&a, 0, sizeof(a));
    a.root = client;
    a.parent = parent;
    a.object = handle;
    a.klass = klass;
    a.params = (uint64_t)(uintptr_t)params;
    a.status = 0xdddddddd;
    if (ioctl(fd, ESC(0x2b, sizeof(a)), &a) != 0) return 0xffffffffu;
    return a.status;
}

static uint32_t rm_free(int fd, uint32_t client, uint32_t object)
{
    struct nvos00 f;
    memset(&f, 0, sizeof(f));
    f.root = client;
    f.parent = 0;
    f.object = object;
    f.status = 0xdddddddd;
    if (ioctl(fd, ESC(0x29, sizeof(f)), &f) != 0) return 0xffffffffu;
    return f.status;
}

static uint32_t rm_map_cpu(int fd, uint32_t client, uint32_t device, uint32_t memory,
                           uint64_t offset, uint64_t length, int target_fd, struct nvos33 *m)
{
    memset(m, 0, sizeof(*m));
    m->client = client;
    m->device = device;
    m->memory = memory;
    m->offset = offset;
    m->length = length;
    m->status = 0xdddddddd;
    m->fd = target_fd;
    m->flags = 0;
    if (ioctl(fd, ESC(0x4e, sizeof(*m)), m) != 0) return 0xffffffffu;
    return m->status;
}

static uint32_t rm_unmap_cpu(int fd, uint32_t client, uint32_t device, uint32_t memory, uint64_t address)
{
    struct nvos34 u;
    memset(&u, 0, sizeof(u));
    u.client = client;
    u.device = device;
    u.memory = memory;
    u.address = address;
    u.status = 0xdddddddd;
    if (ioctl(fd, ESC(0x4f, sizeof(u)), &u) != 0) return 0xffffffffu;
    return u.status;
}

static uint32_t rm_map_dma(int fd, uint32_t client, uint32_t device, uint32_t h_dma, uint32_t h_mem,
                           uint64_t offset, uint64_t length, struct nvos46 *m)
{
    memset(m, 0, sizeof(*m));
    m->client = client;
    m->device = device;
    m->dma = h_dma;
    m->memory = h_mem;
    m->offset = offset;
    m->length = length;
    m->status = 0xdddddddd;
    if (ioctl(fd, ESC(0x57, sizeof(*m)), m) != 0) return 0xffffffffu;
    return m->status;
}

static uint32_t rm_unmap_dma(int fd, uint32_t client, uint32_t device, uint32_t h_dma, uint32_t h_mem,
                             uint64_t dma_offset, uint64_t size)
{
    struct nvos47 u;
    memset(&u, 0, sizeof(u));
    u.client = client;
    u.device = device;
    u.dma = h_dma;
    u.memory = h_mem;
    u.dma_offset = dma_offset;
    u.size = size;
    u.status = 0xdddddddd;
    if (ioctl(fd, ESC(0x58, sizeof(u)), &u) != 0) return 0xffffffffu;
    return u.status;
}

static uint64_t splitmix64(uint64_t *state)
{
    uint64_t z = (*state += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

static void wc_store_fence(void)
{
#if defined(__x86_64__) || defined(__i386__)
    __asm__ __volatile__("sfence" ::: "memory");
#else
    __sync_synchronize();
#endif
}

static int parse_u32_range(const char *s, uint32_t lo, uint32_t hi, uint32_t *out)
{
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(s, &end, 10);
    if (errno != 0 || !s[0] || (end && *end != '\0') || v < lo || v > hi)
        return -1;
    *out = (uint32_t)v;
    return 0;
}

static const char *mode_name(enum probe_mode m)
{
    switch (m) {
    case MODE_CONTROL: return "control";
    case MODE_TEST: return "test";
    default: return "any";
    }
}

int main(int argc, char **argv)
{
    enum probe_mode mode = MODE_ANY;
    uint32_t grant_mib = DEFAULT_GRANT_MIB;
    uint32_t max_fillers = DEFAULT_MAX_FILLERS;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--self-check") == 0) {
            return run_self_check();
        } else if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            const char *m = argv[++i];
            if (strcmp(m, "any") == 0) mode = MODE_ANY;
            else if (strcmp(m, "control") == 0) mode = MODE_CONTROL;
            else if (strcmp(m, "test") == 0) mode = MODE_TEST;
            else {
                fprintf(stderr, "invalid --mode: %s (expected any|control|test)\n", m);
                return 2;
            }
        } else if (strcmp(argv[i], "--grant-mib") == 0 && i + 1 < argc) {
            if (parse_u32_range(argv[++i], 1, MAX_GRANT_MIB, &grant_mib) != 0) {
                fprintf(stderr, "invalid --grant-mib (expected 1..%u)\n", MAX_GRANT_MIB);
                return 2;
            }
        } else if (strcmp(argv[i], "--max-fillers") == 0 && i + 1 < argc) {
            if (parse_u32_range(argv[++i], 1, MAX_ALLOWED_FILLERS, &max_fillers) != 0) {
                fprintf(stderr, "invalid --max-fillers (expected 1..%u)\n", MAX_ALLOWED_FILLERS);
                return 2;
            }
        } else {
            fprintf(stderr,
                    "usage: %s [--self-check] [--mode any|control|test] [--grant-mib 1..%u] [--max-fillers 1..%u]\n",
                    argv[0], MAX_GRANT_MIB, MAX_ALLOWED_FILLERS);
            return 2;
        }
    }

    if (run_self_check() != 0)
        return 2;

    const uint64_t grant_bytes = (uint64_t)grant_mib * 1024ULL * 1024ULL;
    long page_size = sysconf(_SC_PAGESIZE);
    struct utsname uts;
    memset(&uts, 0, sizeof(uts));
    uname(&uts);
    unsigned long taint_start = 0;
    if (read_taint(&taint_start) != 0) {
        fprintf(stderr, "Failed to read /proc/sys/kernel/tainted\n");
        return 2;
    }
    kmsg_mark("GTT_EVICT_PROBE_START mode=%s kernel=%s page_size=%ld taint=%lu grant_mib=%u max_fillers=%u",
              mode_name(mode), uts.release, page_size, taint_start, grant_mib, max_fillers);
    if (page_size != 4096 || (taint_start & 128UL) != 0) {
        kmsg_mark("GTT_EVICT_PROBE_ABORT page_size=%ld taint=%lu", page_size, taint_start);
        return 2;
    }

    int rc = 1;
    int ctl_fd = -1, gpu_fd = -1;
    uint32_t client = 0;
    const uint32_t h_dev = 0x5c000001u;
    const uint32_t h_va  = 0x70000001u;
    const uint32_t h_A   = 0x40000001u;
    int has_dev = 0, has_va = 0, has_A = 0, has_B = 0;
    uint32_t h_B = 0;
    uint32_t *fillers = (uint32_t *)calloc(max_fillers, sizeof(uint32_t));
    uint64_t *filler_offs = (uint64_t *)calloc(max_fillers, sizeof(uint64_t));
    uint32_t n_fillers = 0;
    uint64_t *expected = (uint64_t *)malloc(grant_bytes);
    uint64_t *actual = (uint64_t *)malloc(grant_bytes);
    if (!fillers || !filler_offs || !expected || !actual) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL oom");
        goto cleanup;
    }

    ctl_fd = open(CTL_NODE, O_RDWR | O_CLOEXEC);
    gpu_fd = open(GPU_NODE, O_RDWR | O_CLOEXEC);
    if (ctl_fd < 0 || gpu_fd < 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL open ctl=%d gpu=%d errno=%d", ctl_fd, gpu_fd, errno);
        goto cleanup;
    }

    struct card cards[32];
    memset(cards, 0, sizeof(cards));
    if (ioctl(ctl_fd, ESC(0xc8, sizeof(cards)), cards) != 0 || cards[0].valid != 1) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL card_info errno=%d valid=%u", errno, cards[0].valid);
        goto cleanup;
    }
    kmsg_mark("GTT_EVICT_PROBE_GPU bdf=%04x:%02x:%02x.%x vendor=0x%04x device=0x%04x gpu_id=0x%x fb_size=0x%" PRIx64,
              cards[0].domain, cards[0].bus, cards[0].slot, cards[0].function,
              cards[0].vendor, cards[0].device, cards[0].gpu_id, cards[0].fb_size);

    uint32_t st = rm_alloc_root(ctl_fd, &client);
    if (st != 0 || client == 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL alloc_root st=0x%x client=0x%x", st, client);
        goto cleanup;
    }

    struct dev_alloc dev;
    memset(&dev, 0, sizeof(dev));
    dev.device = 0;
    dev.share = client;
    dev.mode = 2;
    st = rm_alloc(ctl_fd, client, client, h_dev, 0x80, &dev);
    if (st != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL alloc_device st=0x%x", st);
        goto cleanup;
    }
    has_dev = 1;

    struct virt_alloc va_req;
    memset(&va_req, 0, sizeof(va_req));
    va_req.offset = 0;
    va_req.limit = 0x100000000ULL;
    va_req.h_va_space = 0;
    st = rm_alloc(ctl_fd, client, h_dev, h_va, 0x70, &va_req);
    if (st != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL alloc_virtual st=0x%x", st);
        goto cleanup;
    }
    has_va = 1;
    kmsg_mark("GTT_EVICT_PROBE_CLIENT client=0x%x h_dev=0x%x h_va=0x%x", client, h_dev, h_va);

    /* Step 1: Allocate A first (contiguous VRAM, pitch, no aliases/exports/pins). */
    struct memory mem_A;
    memset(&mem_A, 0, sizeof(mem_A));
    mem_A.owner = client;
    mem_A.type = 0;
    mem_A.flags = 0;
    mem_A.attr = 0; /* VIDMEM(0), PHYSICALITY_DEFAULT(0)->contiguous+evictable, PITCH */
    mem_A.attr2 = 0;
    mem_A.size = grant_bytes;
    st = rm_alloc(ctl_fd, client, h_dev, h_A, 0x40, &mem_A);
    if (st != 0 || mem_A.size != grant_bytes ||
        ((mem_A.attr >> 25) & 3u) != 0 || ((mem_A.attr >> 27) & 3u) != 2 ||
        (mem_A.attr & 0x20000u) != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step1_alloc_a st=0x%x off=0x%" PRIx64 " sz=0x%" PRIx64 " attr=0x%x",
                  st, mem_A.offset, mem_A.size, mem_A.attr);
        goto cleanup;
    }
    has_A = 1;
    const uint64_t A_orig_off = mem_A.offset;
    kmsg_mark("GTT_EVICT_PROBE_STEP1_A handle=0x%x offset=0x%" PRIx64 " size=0x%" PRIx64 " attr=0x%x attr2=0x%x flags=0x%x",
              h_A, A_orig_off, mem_A.size, mem_A.attr, mem_A.attr2, mem_A.flags);

    /* Step 2: Write deterministic pattern via CPU, sync, record SHA-256, fully unmap & release refs. */
    uint64_t rng = 0x61800000CAFEBABEULL;
    const size_t n_u64 = (size_t)(grant_bytes / sizeof(uint64_t));
    for (size_t i = 0; i < n_u64; ++i)
        expected[i] = splitmix64(&rng);

    char hash_before[65];
    sha256_hex(expected, (size_t)grant_bytes, hash_before);

    int mfd = open(GPU_NODE, O_RDWR | O_CLOEXEC);
    if (mfd < 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step2_open_mfd errno=%d", errno);
        goto cleanup;
    }
    struct nvos33 map_A;
    st = rm_map_cpu(ctl_fd, client, h_dev, h_A, 0, grant_bytes, mfd, &map_A);
    if (st != 0) {
        close(mfd);
        kmsg_mark("GTT_EVICT_PROBE_FAIL step2_map_a st=0x%x", st);
        goto cleanup;
    }
    volatile uint64_t *vptr = (volatile uint64_t *)mmap(NULL, (size_t)grant_bytes,
                                                        PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0);
    if (vptr == MAP_FAILED) {
        close(mfd);
        (void)rm_unmap_cpu(ctl_fd, client, h_dev, h_A, map_A.address);
        kmsg_mark("GTT_EVICT_PROBE_FAIL step2_mmap_a errno=%d", errno);
        goto cleanup;
    }
    for (size_t i = 0; i < n_u64; ++i)
        vptr[i] = expected[i];
    wc_store_fence();
    for (size_t i = 0; i < n_u64; ++i)
        actual[i] = vptr[i];
    char hash_pre_unmap[65];
    sha256_hex(actual, (size_t)grant_bytes, hash_pre_unmap);
    int munmap_rc = munmap((void *)vptr, (size_t)grant_bytes);
    int close_rc = close(mfd);
    st = rm_unmap_cpu(ctl_fd, client, h_dev, h_A, map_A.address);
    if (strcmp(hash_before, hash_pre_unmap) != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step2_verify expected=%s got=%s", hash_before, hash_pre_unmap);
        goto cleanup;
    }
    if (munmap_rc != 0 || close_rc != 0 || st != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step2_unmap munmap=%d close=%d st=0x%x", munmap_rc, close_rc, st);
        goto cleanup;
    }
    kmsg_mark("GTT_EVICT_PROBE_STEP2_DONE sha256_before=%s pre_unmap_match=1", hash_before);

    /* Step 3: Fill VRAM with equal grants until the next request B hits pressure. */
    uint64_t B_off = 0;
    uint32_t B_attr = 0;
    uint32_t B_phys = 0;
    for (uint32_t i = 1; i <= max_fillers; ++i) {
        uint32_t h = h_A + i;
        struct memory req;
        memset(&req, 0, sizeof(req));
        req.owner = client;
        req.type = 0;
        req.flags = 0;
        req.attr = 0;
        req.attr2 = 0;
        req.size = grant_bytes;
        st = rm_alloc(ctl_fd, client, h_dev, h, 0x40, &req);
        if (st != 0) {
            kmsg_mark("GTT_EVICT_PROBE_FAIL step3_alloc idx=%u handle=0x%x st=0x%x", i, h, st);
            goto cleanup;
        }
        uint32_t phys = (req.attr >> 27) & 3u;
        int overlap = (req.offset == A_orig_off);
        for (uint32_t j = 0; !overlap && j < n_fillers; ++j) {
            if (req.offset == filler_offs[j]) overlap = 1;
        }
        if (overlap || phys != 2u) {
            h_B = h;
            has_B = 1;
            B_off = req.offset;
            B_attr = req.attr;
            B_phys = phys;
            kmsg_mark("GTT_EVICT_PROBE_STEP3_B handle=0x%x fillers=%u offset=0x%" PRIx64 " size=0x%" PRIx64 " attr=0x%x phys=%u reused_a_extent=%d",
                      h_B, n_fillers, B_off, req.size, B_attr, B_phys,
                      (B_off == A_orig_off && B_phys == 2u) ? 1 : 0);
            break;
        }
        fillers[n_fillers] = h;
        filler_offs[n_fillers] = req.offset;
        n_fillers++;
    }
    if (!has_B) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step3_no_pressure fillers=%u", n_fillers);
        goto cleanup;
    }

    /* Step 4: Enforce expected Control vs. Test backing semantics for B. */
    if (mode == MODE_CONTROL && B_phys != 1u) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step4_control_expected_spill B=0x%x off=0x%" PRIx64 " attr=0x%x phys=%u",
                  h_B, B_off, B_attr, B_phys);
        goto cleanup;
    }
    if (mode == MODE_TEST && !(B_off == A_orig_off && B_phys == 2u)) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step4_test_expected_reuse B=0x%x A_off=0x%" PRIx64 " B_off=0x%" PRIx64 " attr=0x%x phys=%u",
                  h_B, A_orig_off, B_off, B_attr, B_phys);
        goto cleanup;
    }
    kmsg_mark("GTT_EVICT_PROBE_STEP4_OK mode=%s A=0x%x A_orig_off=0x%" PRIx64 " B=0x%x B_off=0x%" PRIx64 " B_phys=%u fillers=%u last_filler_off=0x%" PRIx64,
              mode_name(mode), h_A, A_orig_off, h_B, B_off, B_phys, n_fillers,
              n_fillers > 0 ? filler_offs[n_fillers - 1] : 0ULL);

    /* Step 5: Free B. Do NOT CPU-map A while displaced. Request first GPU map of A. */
    st = rm_free(ctl_fd, client, h_B);
    has_B = 0;
    if (st != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step5_free_b handle=0x%x st=0x%x", h_B, st);
        goto cleanup;
    }
    kmsg_mark("GTT_EVICT_PROBE_STEP5_FREED_B handle=0x%x", h_B);

    struct nvos46 dma_A;
    st = rm_map_dma(ctl_fd, client, h_dev, h_va, h_A, 0, grant_bytes, &dma_A);
    if (st != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step5_gpu_map_a handle=0x%x st=0x%x", h_A, st);
        goto cleanup;
    }
    kmsg_mark("GTT_EVICT_PROBE_STEP5_GPU_MAP_A handle=0x%x h_va=0x%x va=0x%" PRIx64 " st=0x%x",
              h_A, h_va, dma_A.dma_offset, st);

    /* Step 6: Unmap GPU map, CPU-map A, read back all bytes, compare SHA-256. */
    st = rm_unmap_dma(ctl_fd, client, h_dev, h_va, h_A, dma_A.dma_offset, grant_bytes);
    if (st != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step6_unmap_dma_a st=0x%x", st);
        goto cleanup;
    }

    int mfd2 = open(GPU_NODE, O_RDWR | O_CLOEXEC);
    if (mfd2 < 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step6_open_mfd2 errno=%d", errno);
        goto cleanup;
    }
    struct nvos33 map_A2;
    st = rm_map_cpu(ctl_fd, client, h_dev, h_A, 0, grant_bytes, mfd2, &map_A2);
    if (st != 0) {
        close(mfd2);
        kmsg_mark("GTT_EVICT_PROBE_FAIL step6_map_a2 st=0x%x", st);
        goto cleanup;
    }
    volatile uint64_t *vptr2 = (volatile uint64_t *)mmap(NULL, (size_t)grant_bytes,
                                                         PROT_READ | PROT_WRITE, MAP_SHARED, mfd2, 0);
    if (vptr2 == MAP_FAILED) {
        close(mfd2);
        (void)rm_unmap_cpu(ctl_fd, client, h_dev, h_A, map_A2.address);
        kmsg_mark("GTT_EVICT_PROBE_FAIL step6_mmap_a2 errno=%d", errno);
        goto cleanup;
    }
    memset(actual, 0, (size_t)grant_bytes);
    for (size_t i = 0; i < n_u64; ++i)
        actual[i] = vptr2[i];

    char hash_after[65];
    sha256_hex(actual, (size_t)grant_bytes, hash_after);

    int64_t first_diff = -1;
    uint64_t diff_exp = 0, diff_got = 0;
    size_t diff_words = 0;
    for (size_t i = 0; i < n_u64; ++i) {
        if (actual[i] != expected[i]) {
            if (first_diff < 0) {
                first_diff = (int64_t)(i * sizeof(uint64_t));
                diff_exp = expected[i];
                diff_got = actual[i];
            }
            diff_words++;
        }
    }
    int hash_match = (strcmp(hash_before, hash_after) == 0 && diff_words == 0);
    kmsg_mark("GTT_EVICT_PROBE_STEP6_HASH sha256_before=%s sha256_after=%s match=%d diff_words=%zu first_diff=%" PRId64 " exp=0x%" PRIx64 " got=0x%" PRIx64,
              hash_before, hash_after, hash_match, diff_words, first_diff, diff_exp, diff_got);

    munmap_rc = munmap((void *)vptr2, (size_t)grant_bytes);
    close_rc = close(mfd2);
    st = rm_unmap_cpu(ctl_fd, client, h_dev, h_A, map_A2.address);
    if (munmap_rc != 0 || close_rc != 0 || st != 0) {
        kmsg_mark("GTT_EVICT_PROBE_FAIL step6_unmap munmap=%d close=%d st=0x%x", munmap_rc, close_rc, st);
        goto cleanup;
    }

    if (hash_match)
        rc = 0;

cleanup:
    if (ctl_fd >= 0 && client != 0) {
        if (has_B) (void)rm_free(ctl_fd, client, h_B);
        if (has_A) (void)rm_free(ctl_fd, client, h_A);
        for (uint32_t j = 0; j < n_fillers; ++j)
            (void)rm_free(ctl_fd, client, fillers[j]);
        if (has_va) (void)rm_free(ctl_fd, client, h_va);
        if (has_dev) (void)rm_free(ctl_fd, client, h_dev);
        (void)rm_free(ctl_fd, client, client);
    }
    if (gpu_fd >= 0) close(gpu_fd);
    if (ctl_fd >= 0) close(ctl_fd);
    free(fillers);
    free(filler_offs);
    free(expected);
    free(actual);

    unsigned long taint_end = 0;
    int taint_rc = read_taint(&taint_end);
    if (taint_rc != 0 || (taint_end & 128UL) != 0)
        rc = 1;
    kmsg_mark("GTT_EVICT_PROBE_DONE mode=%s rc=%d taint_end=%lu", mode_name(mode), rc, taint_end);
    return rc;
}
