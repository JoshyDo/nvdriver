// SPDX-License-Identifier: MIT
/* Character-device adapter for /dev/nvidia-rs-uvm. User memory is copied here;
 * all UVM ioctl and VA-space rules live in Rust (src/nvidia/src/uvm). */
#include <linux/atomic.h>
#include <linux/device.h>
#include <linux/dma-mapping.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/log2.h>
#include <linux/miscdevice.h>
#include <linux/version.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/rwsem.h>
#include <linux/sched.h>
#include <linux/sched/mm.h>
#include <linux/slab.h>
#include <linux/swiotlb.h>
#include <linux/sysfs.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>
#include <linux/workqueue.h>
#ifdef CONFIG_COMPAT
#include <linux/compat.h>
#endif
#include "gpu_bridge.h"
#include "gpu_owner.h"
#include "dmabuf_p2p.h"
#include "nv_rs_vm_flags.h"
#include "nv_rs_wq.h"
#include "rmapi_node.h"
#include "uvm_node.h"

#define NV_RS_UVM_MAP_EXTERNAL_ALLOCATION 0x21
struct nv_rs_external_map_diagnostic {
    const char *stage;
    s32 gpu_minor;
    u64 mapped_bytes;
};

#define NV_RS_UVM_INITIALIZE 0x30000001
#define NV_RS_UVM_MM_INITIALIZE 0x4b

extern size_t nv_rs_uvm_file_size(void);
extern void nv_rs_uvm_set_module_config(u32 bits);
extern size_t nv_rs_uvm_file_align(void);
extern const void *nv_rs_uvm_file_template(void);
extern int nv_rs_uvm_file_init(void *file);
extern int nv_rs_uvm_route_size(u32 command, size_t *size);
extern int nv_rs_uvm_route_status_offset(u32 command, size_t *offset);
extern int nv_rs_uvm_file_route_size(const void *file, u32 command, size_t *size);
extern int nv_rs_uvm_file_route_status_offset(const void *file, u32 command, size_t *offset);
extern int nv_rs_uvm_file_ioctl(void *file, u32 command, u8 *block, size_t length,
                                bool mm_same, void *mm_other, bool mm_live,
                                struct nv_rs_external_map_diagnostic *diagnostic, bool rm_lock_held);
extern int nv_rs_uvm_file_tools_copy(void *file, u32 command, u8 *block, size_t length);
extern bool nv_rs_uvm_file_mm_enabled(void *file);
extern bool nv_rs_uvm_file_is_mm(void *file);
extern void nv_rs_uvm_file_mm_shutdown(void *file);
/* VMA kinds, as managed_range_kind_at() returns them. The value 1 is unused: it stays free for
 * managed ranges that are populated by CPU faults, which this driver does not have. */
#define NV_RS_UVM_VMA_SEMAPHORE 0u
#define NV_RS_UVM_VMA_EAGER     2u

extern int nv_rs_uvm_file_mmap(void *file, void *vma, u64 start, u64 end,
                               u64 offset, bool shared_rw, bool same_mm, u8 *kind_out);
extern bool nv_rs_uvm_file_vma_closed(void *file, u64 start, u64 end, bool exiting,
                                      u64 *enclosing_start, u64 *enclosing_end);
extern int nv_rs_uvm_file_vma_split(void *file, u64 boundary);
extern void nv_rs_uvm_file_vma_unsplit(void *file, u64 boundary);
extern int nv_rs_uvm_file_vma_remap_cpu(void *file, void *vma, u64 start, u64 end);
extern void nv_rs_uvm_file_release(void *file);
extern void nv_rs_uvm_node_cleanup(void);
extern void nv_rs_uvm_retire_gpu_page_trees(struct device *dev);
extern void nv_rs_uvm_vid_area_lost(u32 gpu_id);
extern bool nv_rs_uvm_drain_deferred_frees(void);
extern u32 nv_rs_uvm_service_replayable_faults(bool legacy, u32 *pages_mapped_out,
                                               u32 *replays_out,
                                               u32 *cancelled_gpu_id_out,
                                               u64 *cancelled_inst_ptr_out,
                                               u64 *cancelled_va_out);
extern u32 nv_rs_rmapi_rc_recover_fault(u32 gpu_id, u64 inst_ptr, u32 xid_code,
                                        bool mmu_already_cancelled, u32 *ch_out, u32 *tsg_out,
                                        u32 *diag_out, bool *retry_out);
extern void nv_rs_rmapi_requeue_replayable_cancelled(u32 gpu_id, u64 inst_ptr, u64 page_va);

static DEFINE_MUTEX(nv_rs_uvm_lock);
/* Acquire the RM node lock before nv_rs_uvm_lock when changing GPU state. It protects the
 * GPU's RM objects and GSP-RM's RPC channel. The fault worker trylocks both in this order.
 * The kernel calls our .mmap and vm_ops->close under mmap_lock. The RM ioctl pins user
 * pages before acquiring the RM node lock. The stock UVM bridge waits for the node lock
 * during page directory unset and channel stop with both rm_api and nv_rs_uvm_lock released. */
void nv_rs_rmapi_node_lock(void);
int nv_rs_rmapi_node_trylock(void);
void nv_rs_rmapi_node_unlock(void);

bool nv_rs_uvm_drain_deferred_work(void);
extern void nv_rs_uvm_queue_backing_reclaim(bool retry);

/* Both locks, in the order above. A managed mmap can hold nv_rs_uvm_lock for seconds, so wait for it without
 * the RM node lock: holding that one meanwhile would stop every RM ioctl of every process. After a few lost
 * races, wait with it held so that the caller always gets through. */
static int nv_rs_uvm_lock_with_node(bool interruptible)
{
    u32 tries;

    for (tries = 0; tries < 8; tries++) {
        nv_rs_rmapi_node_lock();
        if (mutex_trylock(&nv_rs_uvm_lock))
            return 0;
        nv_rs_rmapi_node_unlock();
        if (!interruptible)
            mutex_lock(&nv_rs_uvm_lock);
        else if (mutex_lock_interruptible(&nv_rs_uvm_lock))
            return -ERESTARTSYS;
        mutex_unlock(&nv_rs_uvm_lock);
    }
    nv_rs_rmapi_node_lock();
    if (!interruptible) {
        mutex_lock(&nv_rs_uvm_lock);
    } else if (mutex_lock_interruptible(&nv_rs_uvm_lock)) {
        nv_rs_rmapi_node_unlock();
        return -ERESTARTSYS;
    }
    return 0;
}

bool nv_rs_uvm_drain_deferred_work(void)
{
    bool pending;

    nv_rs_uvm_lock_with_node(false);
    pending = nv_rs_uvm_drain_deferred_frees();
    mutex_unlock(&nv_rs_uvm_lock);
    nv_rs_rmapi_node_unlock();
    return pending;
}

static void nv_rs_uvm_drain_work_fn(struct work_struct *work)
{
    (void)work;
    if (nv_rs_uvm_drain_deferred_work())
        nv_rs_uvm_queue_backing_reclaim(true);
}

static DECLARE_WORK(nv_rs_uvm_drain_work, nv_rs_uvm_drain_work_fn);

void nv_rs_uvm_schedule_deferred_drain(void)
{
    schedule_work(&nv_rs_uvm_drain_work);
}
/* Why the fault poll worker runs: the legacy fault rings (GV100 and the managed ranges on demand) and the GA10x
 * R620 replayable buffers registered with GSP-RM (`uvm_r620`, counted in `nv_rs_uvm_fault_poll_r620_count`). The
 * worker runs while either is set, so a stop meant for the legacy rings (a ring disabled, stock nvidia-uvm.ko
 * taking the interrupt) does not strand a buffer GSP-RM still writes. Changed only under
 * `nv_rs_uvm_fault_poll_mutex`, a leaf lock the worker never takes. */
#define NV_RS_UVM_FAULT_POLL_LEGACY 1
#define NV_RS_UVM_FAULT_POLL_R620 2
static atomic_t nv_rs_uvm_fault_poll_active = ATOMIC_INIT(0);
static DEFINE_MUTEX(nv_rs_uvm_fault_poll_mutex);
/* Held by the worker across one pass and its fault recovery, under the RM API node lock, with the legacy reason read
 * inside it: a legacy stop that leaves the worker running for R620 takes it once after clearing the reason, so no pass
 * that saw the reason set is still in flight when the stop returns (stock nvidia-uvm.ko may own the ring next). */
static DEFINE_MUTEX(nv_rs_uvm_fault_legacy_mutex);
static u32 nv_rs_uvm_fault_poll_r620_count;
/* Set at module exit: the worker is never queued again, whatever is unregistered after. */
static bool nv_rs_uvm_fault_poll_closed;
static void nv_rs_uvm_fault_work_fn(struct work_struct *work);
static DECLARE_DELAYED_WORK(nv_rs_uvm_fault_work, nv_rs_uvm_fault_work_fn);
static const struct file_operations nv_rs_uvm_fops;

/* Zeroed 4 KiB sysmem page helpers for the 5-level GPU page-table tree
 * (streaming-mapped under the widened DMA mask) and UVM semaphore pools,
 * plus 16 KiB coherent contiguous ring for GV100 replayable faults. */
void *nv_rs_uvm_dev_get(u32 gpu_id);
void nv_rs_uvm_dev_put(void *dev_ptr);
int nv_rs_uvm_alloc_pt_page_for_dev(void *dev_ptr, u64 *dma_out, void **cpu_out,
                                    bool *coherent_out);
void nv_rs_uvm_free_pt_page_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                                    bool coherent);
int nv_rs_uvm_alloc_pt_page(u64 *phys_out, void **cpu_out);
void nv_rs_uvm_free_pt_page(void *cpu_ptr);
int nv_rs_uvm_alloc_fault_ring(u32 gpu_id, u64 *dma_out, void **cpu_out,
                               void **dev_out, u32 *entries_out);
void nv_rs_uvm_free_fault_ring(void *dev_ptr, void *cpu_ptr, u64 dma_addr);
u64 nv_rs_uvm_cpu_to_phys(void *cpu_ptr);
u64 nv_rs_uvm_cpu_to_dma(u32 gpu_id, void *cpu_ptr);
void nv_rs_uvm_fault_poll_start(void);
void nv_rs_uvm_fault_poll_stop(void);
void nv_rs_uvm_fault_poll_r620(bool on);
void nv_rs_uvm_write64_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                               bool coherent, u32 offset, u64 val);
void nv_rs_uvm_write64_batch_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                                     bool coherent, u32 first_offset,
                                     const u64 *vals, u32 count);
void nv_rs_uvm_zero64_batch_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                                    bool coherent, u32 first_offset, u32 count);
void nv_rs_uvm_write32(void *cpu_ptr, u32 offset, u32 val);
int nv_rs_uvm_insert_page(void *vma_ptr, u64 addr, void *cpu_ptr);
int nv_rs_uvm_alloc_insert_pages(void *vma_ptr, u64 addr, void **cpu_out, u32 count);
void *nv_rs_uvm_kvzalloc(size_t size);
void nv_rs_uvm_kvfree(void *ptr);
void nv_rs_uvm_cond_resched(void);
void nv_rs_uvm_tools_lock(void);
void nv_rs_uvm_tools_unlock(void);
size_t nv_rs_uvm_copy_to_user(u64 user, const void *src, size_t len);
size_t nv_rs_uvm_copy_from_user(void *dst, u64 user, size_t len);

static void nv_rs_uvm_fault_work_fn(struct work_struct *work)
{
    int active = atomic_read(&nv_rs_uvm_fault_poll_active);
    u32 pass;
    (void)work;
    if (!active)
        return;
    /* Drain queued cancelled-fault recoveries across channels/GPUs within the same
     * worker tick (bounded to 16 passes, dropping locks between passes so teardown
     * and concurrent RM ioctls are never starved). */
    for (pass = 0; pass < 16u; pass++) {
        u32 mapped = 0;
        u32 replays = 0;
        u32 raw = 0;
        u32 cancelled_gpu_id = 0;
        u64 cancelled_inst_ptr = 0;
        u64 cancelled_va = 0;
        bool has_cancelled = false;

        if (!atomic_read(&nv_rs_uvm_fault_poll_active))
            break;
        /* only tried: the RM API side may stop this worker while it holds the lock (same order as elsewhere) */
        if (!nv_rs_rmapi_node_trylock())
            break;
        {
            u32 chid = 0, tsg_id = 0, diag[3] = {0, 0, 0}, notified = 0;
            bool legacy;
            bool retry = false;

            mutex_lock(&nv_rs_uvm_fault_legacy_mutex);
            legacy = (atomic_read(&nv_rs_uvm_fault_poll_active) & NV_RS_UVM_FAULT_POLL_LEGACY) != 0;
            if (mutex_trylock(&nv_rs_uvm_lock)) {
                raw = nv_rs_uvm_service_replayable_faults(legacy, &mapped, &replays,
                                                          &cancelled_gpu_id,
                                                          &cancelled_inst_ptr,
                                                          &cancelled_va);
                mutex_unlock(&nv_rs_uvm_lock);
            }
            has_cancelled = (cancelled_inst_ptr != 0 || cancelled_gpu_id != 0);
            if (cancelled_inst_ptr != 0) {
                /* ReplayableFaultRing already flushed REPLAY_CANCEL_GLOBAL in hardware before
                 * surfacing this identity, so channel recovery must not issue another global
                 * all-VA MMU cancel or clear unrelated pending HUB faults. */
                notified = nv_rs_rmapi_rc_recover_fault(cancelled_gpu_id, cancelled_inst_ptr,
                                                        31, true, &chid, &tsg_id, diag, &retry);
                if (retry) {
                    nv_rs_rmapi_requeue_replayable_cancelled(cancelled_gpu_id,
                                                             cancelled_inst_ptr,
                                                             cancelled_va);
                }
            }
            mutex_unlock(&nv_rs_uvm_fault_legacy_mutex);
            nv_rs_rmapi_node_unlock();
            if (raw > 0) {
                pr_info("nvidia_rs: UVM replayable fault batch serviced: raw=%u mapped=%u replays=%u\n",
                        raw, mapped, replays);
            }
            if (retry)
                break;
            if (cancelled_inst_ptr != 0) {
                pr_err("NVRM: Xid (PCI:%04x:%02x:%02x.0): 31, Channel %08x, TSG %u, FaultVA 0x%llx (inst=0x%llx notified=%u gr_st=0x%x ctx=0x%x eng=0x%x)\n",
                       (cancelled_gpu_id >> 16) & 0xffffu, (cancelled_gpu_id >> 8) & 0xffu,
                       cancelled_gpu_id & 0xffu,
                       chid, tsg_id, (unsigned long long)cancelled_va,
                       (unsigned long long)cancelled_inst_ptr, notified,
                       diag[0], diag[1], diag[2]);
            } else if (cancelled_gpu_id != 0) {
                pr_err("NVRM: Xid (PCI:%04x:%02x:%02x.0): 31, unattributable replayable MMU fault, FaultVA 0x%llx (inst=0x0)\n",
                       (cancelled_gpu_id >> 16) & 0xffffu, (cancelled_gpu_id >> 8) & 0xffu,
                       cancelled_gpu_id & 0xffu,
                       (unsigned long long)cancelled_va);
            }
        }
        if (!has_cancelled)
            break;
    }
    if (atomic_read(&nv_rs_uvm_fault_poll_active))
        queue_delayed_work(NV_RS_SYSTEM_DFL_WQ, &nv_rs_uvm_fault_work, 1);
}

/* Caller holds `nv_rs_uvm_fault_poll_mutex`. The worker is queued while a reason is set and cancelled (waiting for
 * a running pass) once none is. */
static void nv_rs_uvm_fault_poll_set_locked(int active)
{
    if (nv_rs_uvm_fault_poll_closed)
        active = 0;
    atomic_set(&nv_rs_uvm_fault_poll_active, active);
    if (active)
        queue_delayed_work(NV_RS_SYSTEM_DFL_WQ, &nv_rs_uvm_fault_work, 1);
    else
        cancel_delayed_work_sync(&nv_rs_uvm_fault_work);
}

/* The legacy fault rings want the worker. */
void nv_rs_uvm_fault_poll_start(void)
{
    mutex_lock(&nv_rs_uvm_fault_poll_mutex);
    nv_rs_uvm_fault_poll_set_locked(atomic_read(&nv_rs_uvm_fault_poll_active) |
                                    NV_RS_UVM_FAULT_POLL_LEGACY);
    mutex_unlock(&nv_rs_uvm_fault_poll_mutex);
}

/* The legacy fault rings no longer want the worker: it stops unless an R620 buffer is still registered, and then
 * passes without the legacy rings. Either way no pass that may service them is in flight on return: the cancel
 * waits for a running one, or, with the worker kept for R620, `nv_rs_uvm_fault_legacy_mutex` does. */
void nv_rs_uvm_fault_poll_stop(void)
{
    mutex_lock(&nv_rs_uvm_fault_poll_mutex);
    nv_rs_uvm_fault_poll_set_locked(atomic_read(&nv_rs_uvm_fault_poll_active) &
                                    ~NV_RS_UVM_FAULT_POLL_LEGACY);
    if (atomic_read(&nv_rs_uvm_fault_poll_active)) {
        mutex_lock(&nv_rs_uvm_fault_legacy_mutex);
        mutex_unlock(&nv_rs_uvm_fault_legacy_mutex);
    }
    mutex_unlock(&nv_rs_uvm_fault_poll_mutex);
}

/* One GA10x R620 replayable buffer registered with GSP-RM (`on`), or unregistered: the worker runs while any is. */
void nv_rs_uvm_fault_poll_r620(bool on)
{
    int active;

    mutex_lock(&nv_rs_uvm_fault_poll_mutex);
    if (on)
        nv_rs_uvm_fault_poll_r620_count++;
    else if (nv_rs_uvm_fault_poll_r620_count > 0)
        nv_rs_uvm_fault_poll_r620_count--;
    active = atomic_read(&nv_rs_uvm_fault_poll_active) & ~NV_RS_UVM_FAULT_POLL_R620;
    if (nv_rs_uvm_fault_poll_r620_count > 0)
        active |= NV_RS_UVM_FAULT_POLL_R620;
    nv_rs_uvm_fault_poll_set_locked(active);
    mutex_unlock(&nv_rs_uvm_fault_poll_mutex);
}

/* Module exit: the worker stops whatever still wants it. */
static void nv_rs_uvm_fault_poll_shutdown(void)
{
    mutex_lock(&nv_rs_uvm_fault_poll_mutex);
    nv_rs_uvm_fault_poll_closed = true;
    nv_rs_uvm_fault_poll_set_locked(0);
    mutex_unlock(&nv_rs_uvm_fault_poll_mutex);
}

/* Mirrors `UvmCpuDmaRecord` in `src/nvidia/src/rmapi/alloc_registry.rs`. */
struct nv_rs_uvm_cpu_dma_record {
    void *cpu_ptr;
    struct page *page;
    u32 gpu_id;
    struct device *dev;
    u64 dma;
};

extern bool nv_rs_uvm_dma_find(void *cpu_ptr, u32 gpu_id, u64 *dma_out);
extern int nv_rs_uvm_dma_cached_prefix(void *const *cpu_pages, u32 gpu_id, u64 first_dma, u32 count);
extern int nv_rs_uvm_dma_insert(void *cpu_ptr, struct page *page, u32 gpu_id,
                                struct device *dev, u64 dma, u64 *existing_dma_out);
extern bool nv_rs_uvm_dma_pop_cpu(void *cpu_ptr, struct nv_rs_uvm_cpu_dma_record *out);
extern u32 nv_rs_uvm_dma_detach_dev(struct device *dev);
extern u32 nv_rs_uvm_dma_pop_detached_batch(u32 *head,
                                          struct nv_rs_uvm_cpu_dma_record *out, u32 capacity);
extern u32 nv_rs_uvm_dma_pop_batch(struct nv_rs_uvm_cpu_dma_record *out, u32 capacity);
extern void nv_rs_uvm_dma_release_storage(void);

/* Leaf mutex serializing Rust's `UvmCpuDmaLedger` (never acquires uvm or rmapi locks). */
static DEFINE_MUTEX(nv_rs_uvm_cpu_dma_lock);

void *nv_rs_uvm_dev_get(u32 gpu_id)
{
    struct device *dev = nv_rs_rmapi_gpu_device_get(gpu_id);
    if (dev)
        nv_rs_rmapi_gpu_negotiate_dma(gpu_id, nv_rs_rmapi_gpu_dma_bits(gpu_id));
    return dev;
}

void nv_rs_uvm_dev_put(void *dev_ptr)
{
    if (dev_ptr)
        put_device(dev_ptr);
}

int nv_rs_uvm_alloc_pt_page_for_dev(void *dev_ptr, u64 *dma_out, void **cpu_out,
                                    bool *coherent_out)
{
    struct device *dev = dev_ptr;
    struct page *page;
    dma_addr_t dma = 0;
    void *cpu;

    if (!dma_out || !cpu_out || !coherent_out)
        return -EINVAL;
    *coherent_out = false;
    if (dev) {
        u64 mask = dma_get_mask(dev);
        u64 limit = dev->bus_dma_limit ? min(mask, dev->bus_dma_limit) : mask;

        /* Prefer normal-memory streaming DMA under the widened DMA mask rather
         * than dma_alloc_coherent(). Probe keeps coherent_dma_mask at 32 bits
         * for 32-bit DMA leases, so coherent page-table pages pull from
         * ZONE_DMA32 and exhaust it under large multi-GPU cudaHostRegister
         * mappings. Skip streaming DMA whenever swiotlb could bounce the page
         * (swiotlb=force, confidential computing, or a page above the device's
         * direct DMA limit), because dma_sync_single_for_device() copies into
         * a bounce buffer with memcpy (which is not guaranteed atomic for 8B
         * GPU PTE/PDE updates) and fall back to dma_alloc_coherent() instead. */
        if (!is_swiotlb_force_bounce(dev) && limit > DMA_BIT_MASK(32)) {
            page = alloc_page(GFP_KERNEL | __GFP_ZERO);
            if (!page)
                return -ENOMEM;
            if ((u64)PFN_PHYS(page_to_pfn(page)) + PAGE_SIZE - 1 <= limit) {
                dma = dma_map_page(dev, page, 0, PAGE_SIZE, DMA_TO_DEVICE);
                if (!dma_mapping_error(dev, dma)) {
                    *dma_out = (u64)dma;
                    *cpu_out = page_address(page);
                    *coherent_out = false;
                    return 0;
                }
            }
            __free_page(page);
        }

        cpu = dma_alloc_coherent(dev, PAGE_SIZE, &dma, GFP_KERNEL);
        if (!cpu)
            return -ENOMEM;
        memset(cpu, 0, PAGE_SIZE);
        *dma_out = (u64)dma;
        *cpu_out = cpu;
        *coherent_out = true;
        return 0;
    }
    return nv_rs_uvm_alloc_pt_page(dma_out, cpu_out);
}

void nv_rs_uvm_free_pt_page_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                                    bool coherent)
{
    struct device *dev = dev_ptr;
    if (!cpu_ptr)
        return;
    if (dev) {
        if (coherent) {
            dma_free_coherent(dev, PAGE_SIZE, cpu_ptr, (dma_addr_t)dma_addr);
        } else {
            dma_unmap_page(dev, (dma_addr_t)dma_addr, PAGE_SIZE, DMA_TO_DEVICE);
            __free_page(virt_to_page(cpu_ptr));
        }
    } else {
        free_page((unsigned long)cpu_ptr);
    }
}

int nv_rs_uvm_alloc_fault_ring(u32 gpu_id, u64 *dma_out, void **cpu_out,
                               void **dev_out, u32 *entries_out)
{
    struct device *dev;
    dma_addr_t dma = 0;
    void *cpu;
    struct page *p;

    if (!dma_out || !cpu_out || !dev_out || !entries_out)
        return -EINVAL;
    dev = nv_rs_uvm_dev_get(gpu_id);
    if (dev) {
        cpu = dma_alloc_coherent(dev, 4 * PAGE_SIZE, &dma, GFP_KERNEL);
        if (!cpu) {
            put_device(dev);
            return -ENOMEM;
        }
        memset(cpu, 0, 4 * PAGE_SIZE);
        *dma_out = (u64)dma;
        *cpu_out = cpu;
        *dev_out = dev;
        *entries_out = (4 * PAGE_SIZE) / 32;
        return 0;
    }
    /* Order 2 = 4 pages = 16 KiB = 512 x 32-byte NVC369_BUF_ENTRY slots. */
    p = alloc_pages(GFP_KERNEL_ACCOUNT | __GFP_ZERO, 2);
    if (!p)
        return -ENOMEM;
    *dma_out = (u64)PFN_PHYS(page_to_pfn(p));
    *cpu_out = page_address(p);
    *dev_out = NULL;
    *entries_out = (4 * PAGE_SIZE) / 32;
    return 0;
}

void nv_rs_uvm_free_fault_ring(void *dev_ptr, void *cpu_ptr, u64 dma_addr)
{
    struct device *dev = dev_ptr;
    if (!cpu_ptr) {
        if (dev)
            put_device(dev);
        return;
    }
    if (dev) {
        dma_free_coherent(dev, 4 * PAGE_SIZE, cpu_ptr, (dma_addr_t)dma_addr);
        put_device(dev);
    } else {
        __free_pages(virt_to_page(cpu_ptr), 2);
    }
}

u64 nv_rs_uvm_cpu_to_phys(void *cpu_ptr)
{
    if (!cpu_ptr)
        return 0;
    return (u64)PFN_PHYS(page_to_pfn(virt_to_page(cpu_ptr)));
}

u64 nv_rs_uvm_cpu_to_dma(u32 gpu_id, void *cpu_ptr)
{
    struct device *dev;
    struct page *page;
    dma_addr_t dma;
    u64 existing = 0;
    int rc;

    if (!cpu_ptr)
        return 0;

    mutex_lock(&nv_rs_uvm_cpu_dma_lock);
    if (nv_rs_uvm_dma_find(cpu_ptr, gpu_id, &existing)) {
        mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
        return existing;
    }
    mutex_unlock(&nv_rs_uvm_cpu_dma_lock);

    page = virt_to_page(cpu_ptr);
    dev = nv_rs_uvm_dev_get(gpu_id);
    if (!dev)
        return (u64)PFN_PHYS(page_to_pfn(page));
    /* Hold a page reference across the lifetime of the DMA mapping so concurrent
     * page release cannot reuse the page before dma_unmap_page() completes. */
    get_page(page);
    dma = dma_map_page(dev, page, 0, PAGE_SIZE, DMA_BIDIRECTIONAL);
    if (dma_mapping_error(dev, dma)) {
        put_page(page);
        put_device(dev);
        return 0;
    }

    mutex_lock(&nv_rs_uvm_cpu_dma_lock);
    rc = nv_rs_uvm_dma_insert(cpu_ptr, page, gpu_id, dev, (u64)dma, &existing);
    mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
    if (rc == 0)
        return (u64)dma;

    dma_unmap_page(dev, dma, PAGE_SIZE, DMA_BIDIRECTIONAL);
    put_page(page);
    put_device(dev);
    return rc == 1 ? existing : 0;
}

/* Read-only batch of already mapped pages, never creates a DMA mapping.
 * The outer fault-service locks retain the existing range/engine lifetime;
 * this leaf mutex is acquired in the same order as cpu_to_dma(). */
int nv_rs_uvm_cached_dma_prefix(u32 gpu_id, void *const *cpu_pages, u64 first_dma, u32 count);
int nv_rs_uvm_cached_dma_prefix(u32 gpu_id, void *const *cpu_pages, u64 first_dma, u32 count)
{
    int matched;
    if (!cpu_pages || !count || count > 32 || !cpu_pages[0])
        return -1;
    mutex_lock(&nv_rs_uvm_cpu_dma_lock);
    matched = nv_rs_uvm_dma_cached_prefix(cpu_pages, gpu_id, first_dma, count);
    mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
    return matched;
}

static void nv_rs_uvm_unmap_cpu_dma(void *cpu_ptr)
{
    struct nv_rs_uvm_cpu_dma_record rec;

    if (!cpu_ptr)
        return;
    for (;;) {
        bool found;

        mutex_lock(&nv_rs_uvm_cpu_dma_lock);
        found = nv_rs_uvm_dma_pop_cpu(cpu_ptr, &rec);
        mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
        if (!found)
            break;
        dma_unmap_page(rec.dev, (dma_addr_t)rec.dma, PAGE_SIZE, DMA_BIDIRECTIONAL);
        put_page(rec.page);
        put_device(rec.dev);
    }
}

void nv_rs_uvm_unmap_gpu_dev(struct device *dev)
{
    struct nv_rs_uvm_cpu_dma_record records[16] = {};
    u32 dead_head;

    if (!dev)
        return;
    mutex_lock(&nv_rs_uvm_cpu_dma_lock);
    dead_head = nv_rs_uvm_dma_detach_dev(dev);
    mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
    while (dead_head) {
        u32 count, i;

        mutex_lock(&nv_rs_uvm_cpu_dma_lock);
        count = nv_rs_uvm_dma_pop_detached_batch(&dead_head, records, ARRAY_SIZE(records));
        mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
        if (!count)
            break;
        for (i = 0; i < count; i++) {
            dma_unmap_page(records[i].dev, (dma_addr_t)records[i].dma,
                           PAGE_SIZE, DMA_BIDIRECTIONAL);
            put_page(records[i].page);
            put_device(records[i].dev);
        }
    }
}

void nv_rs_uvm_retire_pci_dma(struct device *dev)
{
    mutex_lock(&nv_rs_uvm_lock);
    nv_rs_uvm_retire_gpu_page_trees(dev);
    nv_rs_uvm_unmap_gpu_dev(dev);
    mutex_unlock(&nv_rs_uvm_lock);
}

/* GA10x end (ga10x.rs) calls this under the RM API node lock, before the GPU's kernel-side video memory allocator
 * and its BAR1 window go: page trees with tables there stop using them (same rmapi -> uvm order as elsewhere). */
void nv_rs_uvm_vid_area_ending(u32 gpu_id)
{
    mutex_lock(&nv_rs_uvm_lock);
    nv_rs_uvm_vid_area_lost(gpu_id);
    mutex_unlock(&nv_rs_uvm_lock);
}

void nv_rs_uvm_write32(void *cpu_ptr, u32 offset, u32 val)
{
    if (cpu_ptr && offset <= PAGE_SIZE - sizeof(u32)) {
        smp_wmb();
        WRITE_ONCE(*(u32 *)((u8 *)cpu_ptr + offset), val);
    }
}

/* UVM kernel memory is charged to the caller's memory cgroup, as stock nvidia-uvm does
 * (uvm_mem.c NV_UVM_GFP_FLAGS_ACCOUNT). */
void *nv_rs_uvm_kvzalloc(size_t size)
{
    return kvzalloc(size, GFP_KERNEL_ACCOUNT);
}

/* Budget for eagerly allocated UVM kernel pages (semaphore pools, managed mmap ranges):
 * half of RAM, like the RM sysmem budget on a runtime engine. */
u64 nv_rs_uvm_eager_budget_bytes(void)
{
    return ((u64)totalram_pages() << PAGE_SHIFT) / 2;
}

void nv_rs_uvm_kvfree(void *ptr)
{
    kvfree(ptr);
}

void nv_rs_uvm_cond_resched(void)
{
    cond_resched();
}

/* The UVM tools commands that copy to or from user memory (nv_rs_uvm_file_tools_copy) run with no
 * lock held and take nv_rs_uvm_lock only around each look at the VA space, as stock uvm_tools.c
 * drops the VA space lock around its user copies: a user page fault under nv_rs_uvm_lock would
 * invert the order nv_rs_uvm_mmap takes (mmap_lock, then nv_rs_uvm_lock). */
void nv_rs_uvm_tools_lock(void)
{
    mutex_lock(&nv_rs_uvm_lock);
}

void nv_rs_uvm_tools_unlock(void)
{
    mutex_unlock(&nv_rs_uvm_lock);
}

/* Bytes not copied, as copy_to_user / copy_from_user. */
size_t nv_rs_uvm_copy_to_user(u64 user, const void *src, size_t len)
{
    return copy_to_user(u64_to_user_ptr(user), src, len);
}

size_t nv_rs_uvm_copy_from_user(void *dst, u64 user, size_t len)
{
    return copy_from_user(dst, u64_to_user_ptr(user), len);
}

int nv_rs_uvm_alloc_pt_page(u64 *phys_out, void **cpu_out)
{
    struct page *p;
    if (!phys_out || !cpu_out)
        return -EINVAL;
    p = alloc_page(GFP_KERNEL_ACCOUNT | __GFP_ZERO);
    if (!p)
        return -ENOMEM;
    *phys_out = (u64)PFN_PHYS(page_to_pfn(p));
    *cpu_out = page_address(p);
    return 0;
}

void nv_rs_uvm_free_pt_page(void *cpu_ptr)
{
    if (!cpu_ptr)
        return;
    nv_rs_uvm_unmap_cpu_dma(cpu_ptr);
    free_page((unsigned long)cpu_ptr);
}

void nv_rs_uvm_write64_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                               bool coherent, u32 offset, u64 val)
{
    struct device *dev = dev_ptr;

    if (!cpu_ptr || offset > PAGE_SIZE - sizeof(u64))
        return;
    if (dev && !coherent)
        dma_sync_single_for_cpu(dev, (dma_addr_t)(dma_addr + offset),
                                sizeof(u64), DMA_TO_DEVICE);
    smp_wmb();
    WRITE_ONCE(*(u64 *)((u8 *)cpu_ptr + offset), val);
    if (dev && !coherent)
        dma_sync_single_for_device(dev, (dma_addr_t)(dma_addr + offset),
                                   sizeof(u64), DMA_TO_DEVICE);
}

static void nv_rs_uvm_store64_batch_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                                            bool coherent, u32 first_offset,
                                            const u64 *vals, u32 count)
{
    struct device *dev = dev_ptr;
    size_t bytes;
    u64 *dst;
    u32 i;

    if (!cpu_ptr || count == 0 || count > PAGE_SIZE / sizeof(u64))
        return;
    bytes = (size_t)count * sizeof(u64);
    if (first_offset > PAGE_SIZE - bytes || (first_offset & (sizeof(u64) - 1)) != 0)
        return;
    if (dev && !coherent)
        dma_sync_single_for_cpu(dev, (dma_addr_t)(dma_addr + first_offset),
                                bytes, DMA_TO_DEVICE);
    smp_wmb();
    dst = (u64 *)((u8 *)cpu_ptr + first_offset);
    if (vals) {
        for (i = 0; i < count; i++)
            WRITE_ONCE(dst[i], vals[i]);
    } else {
        for (i = 0; i < count; i++)
            WRITE_ONCE(dst[i], 0);
    }
    smp_wmb();
    if (dev && !coherent)
        dma_sync_single_for_device(dev, (dma_addr_t)(dma_addr + first_offset),
                                   bytes, DMA_TO_DEVICE);
}

void nv_rs_uvm_write64_batch_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                                     bool coherent, u32 first_offset,
                                     const u64 *vals, u32 count)
{
    if (!vals)
        return;
    nv_rs_uvm_store64_batch_for_dev(dev_ptr, cpu_ptr, dma_addr, coherent,
                                    first_offset, vals, count);
}

void nv_rs_uvm_zero64_batch_for_dev(void *dev_ptr, void *cpu_ptr, u64 dma_addr,
                                    bool coherent, u32 first_offset, u32 count)
{
    nv_rs_uvm_store64_batch_for_dev(dev_ptr, cpu_ptr, dma_addr, coherent,
                                    first_offset, NULL, count);
}

/*
 * The VA space's mm (HMM H2, 615 uvm_va_space_mm.c / uvm.c), for a VA space with an mm association
 * (nv_rs_uvm_file_mm_enabled):
 * - UVM_INITIALIZE keeps the creating mm in the VA-space file's handle with a reference on the structure (mmgrab,
 *   uvm_va_space_mm_register);
 * - UVM_MM_INITIALIZE on a second file takes a user reference on it (mmget_not_zero) and holds the VA-space file
 *   (fget), so that file outlives it;
 * - closing that mm file shuts the VA space down (nv_rs_uvm_file_mm_shutdown), then drops the structure
 *   reference, the user reference and the file (uvm_release_mm: mmdrop in uvm_va_space_mm_unregister, mmput,
 *   fput), with no lock held: mmput can tear the mm down, and that closes this module's VMAs;
 * - a VA-space file closed without an mm file drops the structure reference (uvm_va_space_destroy for
 *   UVM_VA_SPACE_MM_STATE_UNINITIALIZED).
 * mm and mm_uvm_file change under nv_rs_uvm_lock.
 */
struct nv_rs_uvm_handle {
    void *state;
    /* Per-file address_space (stock uvm_open, uvm.c:152-177) so unmap_mapping_range
     * never zaps PTEs of another /dev/nvidia-uvm open sharing the same offset. */
    struct address_space *mapping;
    /* Leaf rw_semaphore, as vma_wrapper->lock in stock uvm_cpu_insert_page: serializes
     * restoring vma->vm_page_prot from vma->vm_flags against concurrent inserts. */
    struct rw_semaphore vma_prot_lock;
    /* VA-space file: the mm the UVM_INITIALIZE that created the VA space grabbed; NULL once its mm file released
     * it, as uvm_release_mm clears va_space_mm.mm (uvm.c:245) */
    struct mm_struct *mm;
    /* mm file: the VA-space file it holds */
    struct file *mm_uvm_file;
};

/* Page protection for the CPU PTEs of a UVM VMA: vm_get_page_prot() as in stock, and on x86
 * _PAGE_DIRTY for writable PTEs, which saves the hardware dirty-bit update on the first CPU write
 * to each page (stock divergence SD-78). Dirty without _PAGE_RW marks a shadow stack on x86 (pfn_pte() warns about it), so
 * a read-only protection never gets it. */
static pgprot_t nv_rs_uvm_page_prot(vm_flags_t flags)
{
    pgprot_t prot = vm_get_page_prot(flags);

#ifdef CONFIG_X86
    if (pgprot_val(prot) & _PAGE_RW)
        prot = __pgprot(pgprot_val(prot) | _PAGE_DIRTY);
#endif
    return prot;
}

/* Sets vma->vm_page_prot to nv_rs_uvm_page_prot(vma->vm_flags) and returns handle->vma_prot_lock
 * held for reading, for the caller to keep across vm_insert_page(). Same lock sequence as stock
 * uvm_cpu_insert_page. The value has to be derived anew for every insert: x86 pgprot_modify()
 * keeps _PAGE_DIRTY, so mprotect(PROT_READ) leaves it in vm_page_prot without _PAGE_RW. */
static struct rw_semaphore *nv_rs_uvm_vma_prot_read_lock(struct vm_area_struct *vma)
{
    struct nv_rs_uvm_handle *handle = vma->vm_file ? vma->vm_file->private_data : NULL;
    struct rw_semaphore *lock = handle ? &handle->vma_prot_lock : NULL;
    pgprot_t target_prot = nv_rs_uvm_page_prot(vma->vm_flags);

    if (!lock)
        return NULL;
    down_read(lock);
    if (pgprot_val(vma->vm_page_prot) != pgprot_val(target_prot)) {
        up_read(lock);
        down_write(lock);
        if (pgprot_val(vma->vm_page_prot) != pgprot_val(target_prot))
            vma->vm_page_prot = target_prot;
        downgrade_write(lock);
    }
    return lock;
}

int nv_rs_uvm_insert_page(void *vma_ptr, u64 addr, void *cpu_ptr)
{
    struct vm_area_struct *vma = vma_ptr;
    struct rw_semaphore *prot_lock;
    struct page *page;
    int rc;

    if (!vma || !cpu_ptr)
        return -EINVAL;
    page = virt_to_page(cpu_ptr);
    prot_lock = nv_rs_uvm_vma_prot_read_lock(vma);
    rc = vm_insert_page(vma, (unsigned long)addr, page);
    if (prot_lock)
        up_read(prot_lock);
    return rc;
}

/* Most pages one nv_rs_uvm_alloc_insert_pages call takes (the Rust caller's chunk). */
#define NV_RS_UVM_INSERT_BATCH 64u

/* Up to this size a mapping is filled from single pages: they come from the per-CPU lists, while splitting
 * blocks and merging them again costs more than it saves (measured on a TU102 at 2 and 4 MiB; blocks win at 16). */
#define NV_RS_UVM_SINGLE_PAGES_MAX (8ul << 20)

/* `count` zeroed order-0 pages into cpu_out (all NULL on entry), inserted at `addr`. A mapping over
 * NV_RS_UVM_SINGLE_PAGES_MAX takes high-order blocks. They are split, so each page is freed on its own by
 * nv_rs_uvm_free_pt_page(); a block that is not free at once is not waited for (no reclaim or compaction),
 * a smaller one is taken. On error the pages already in cpu_out stay the caller's. */
int nv_rs_uvm_alloc_insert_pages(void *vma_ptr, u64 addr, void **cpu_out, u32 count)
{
    struct vm_area_struct *vma = vma_ptr;
    struct page *pages[NV_RS_UVM_INSERT_BATCH];
    struct rw_semaphore *prot_lock;
    bool blocks;
    u32 done = 0, i;
    int rc = 0;

    if (!vma || !cpu_out || !count || count > NV_RS_UVM_INSERT_BATCH)
        return -EINVAL;
    blocks = vma->vm_end - vma->vm_start > NV_RS_UVM_SINGLE_PAGES_MAX;
    while (done < count) {
        unsigned int order = blocks ? ilog2(count - done) : 0;
        struct page *head = NULL;

        for (; order > 0; order--) {
            head = alloc_pages(((GFP_KERNEL_ACCOUNT | __GFP_ZERO) & ~__GFP_DIRECT_RECLAIM) | __GFP_NOWARN,
                               order);
            if (head) {
                split_page(head, order);
                break;
            }
        }
        if (!head)
            head = alloc_page(GFP_KERNEL_ACCOUNT | __GFP_ZERO);
        if (!head)
            return -ENOMEM;
        for (i = 0; i < (1u << order); i++, done++) {
            pages[done] = head + i;
            cpu_out[done] = page_address(head + i);
        }
    }
    prot_lock = nv_rs_uvm_vma_prot_read_lock(vma);
#ifdef NV_RS_HAVE_VM_INSERT_PAGES
    {
        unsigned long remaining = count;

        rc = vm_insert_pages(vma, (unsigned long)addr, pages, &remaining);
        if (!rc && remaining)
            rc = -EAGAIN;
    }
#else
    for (i = 0; i < count && !rc; i++)
        rc = vm_insert_page(vma, (unsigned long)addr + i * PAGE_SIZE, pages[i]);
#endif
    if (prot_lock)
        up_read(prot_lock);
    return rc;
}

static int nv_rs_uvm_open(struct inode *inode, struct file *file)
{
    struct nv_rs_uvm_handle *handle;
    int err;
    if (nv_rs_uvm_file_align() > ARCH_KMALLOC_MINALIGN ||
        nv_rs_uvm_file_size() > 4 * 1024 * 1024)
        return -EINVAL;
    handle = kzalloc(sizeof(*handle), GFP_KERNEL_ACCOUNT);
    if (!handle)
        return -ENOMEM;
    init_rwsem(&handle->vma_prot_lock);
    handle->state = kvmalloc(nv_rs_uvm_file_size(), GFP_KERNEL_ACCOUNT);
    if (!handle->state) {
        kfree(handle);
        return -ENOMEM;
    }
    handle->mapping = kzalloc(sizeof(*handle->mapping), GFP_KERNEL_ACCOUNT);
    if (!handle->mapping) {
        kvfree(handle->state);
        kfree(handle);
        return -ENOMEM;
    }
    address_space_init_once(handle->mapping);
    handle->mapping->host = inode;
    handle->mapping->a_ops = inode->i_mapping->a_ops;
    memcpy(handle->state, nv_rs_uvm_file_template(), nv_rs_uvm_file_size());
    nv_rs_rmapi_node_lock();
    err = nv_rs_uvm_file_init(handle->state);
    nv_rs_rmapi_node_unlock();
    if (err) {
        kfree(handle->mapping);
        kvfree(handle->state);
        kfree(handle);
        return err;
    }
    file->f_mapping = handle->mapping;
    file->private_data = handle;
    return 0;
}

static int nv_rs_uvm_release(struct inode *inode, struct file *file)
{
    struct nv_rs_uvm_handle *handle = file->private_data;
    struct mm_struct *mm = NULL;
    (void)inode;
    if (!handle)
        return 0;
    nv_rs_uvm_lock_with_node(false);
    if (handle->mm_uvm_file) {
        /* uvm_release_mm: the VA space is shut down before its mm goes */
        struct nv_rs_uvm_handle *va = handle->mm_uvm_file->private_data;

        nv_rs_uvm_file_mm_shutdown(va->state);
        mm = va->mm;
        va->mm = NULL;
    } else {
        /* a VA space whose mm was never bound (uvm_va_space_destroy) */
        mm = handle->mm;
        handle->mm = NULL;
    }
    nv_rs_uvm_file_release(handle->state);
    mutex_unlock(&nv_rs_uvm_lock);
    nv_rs_rmapi_node_unlock();
    if (handle->mm_uvm_file) {
        /* uvm_va_space_mm_unregister's mmdrop, then uvm_release_mm's mmput and fput */
        if (mm) {
            mmdrop(mm);
            mmput(mm);
        }
        fput(handle->mm_uvm_file);
    } else if (mm) {
        mmdrop(mm);
    }
    if (handle->mapping) {
        file->f_mapping = NULL;
        kfree(handle->mapping);
    }
    kvfree(handle->state);
    kfree(handle);
    return 0;
}

/* nvidia_rs extension (not in NVIDIA's UVM ABI): export the video memory behind a CUDA device pointer as a
 * dma-buf fd. libcuda's own cuMemGetHandleForAddressRange(DMA_BUF_FD) refuses this GPU in user space
 * (CU_DEVICE_ATTRIBUTE_DMA_BUF_SUPPORTED=0) before asking the kernel; this asks the kernel directly. Issued on
 * the process's own /dev/nvidia-uvm VA-space fd (the one libcuda opened): [va, va + size) must lie inside one
 * cuMemAlloc / cuMemMap external mapping of it, page aligned, and the memory's RM client must belong to rm_fd
 * (an RM file the caller holds, as for NV_ESC_EXPORT_TO_DMABUF_FD). status is the NV_STATUS (0 = fd is valid). */
#define NV_RS_UVM_EXPORT_DMABUF 0x4e520001u
struct nv_rs_uvm_export_dmabuf_params {
    u64 va;     /* IN: CUDA device pointer */
    u64 size;   /* IN: bytes */
    u32 flags;  /* IN: bit 0 = the dma-buf may be mmap()ed by the CPU (write-combined BAR1); others 0 */
    s32 fd;     /* OUT */
    u32 status; /* OUT */
    s32 rm_fd;  /* IN: the RM control (or device) fd whose client owns the memory, as UVM's rmCtrlFd */
};
extern int nv_rs_uvm_file_external_object(void *file, u64 va, u64 len, u32 *client, u32 *object,
                                          u64 *offset);
extern int nv_rs_rmapi_export_dmabuf_object(int rm_fd, u32 h_client, u32 h_memory, u64 offset,
                                            u64 size, bool allow_mmap, u32 *status_out,
                                            struct nv_rs_dmabuf_pending *pending);

static long nv_rs_uvm_export_dmabuf(struct nv_rs_uvm_handle *handle, unsigned long arg)
{
    struct nv_rs_uvm_export_dmabuf_params p;
    struct nv_rs_dmabuf_pending pending = { 0 };
    u32 client = 0, object = 0;
    u64 offset = 0;
    int rc;

    if (!handle)
        return -EBADFD;
    if (copy_from_user(&p, (void __user *)arg, sizeof(p)))
        return -EFAULT;
    p.fd = -1;
    p.status = 0;
    if (p.flags & ~1u) {
        p.status = 0x0000001fu; /* NV_ERR_INVALID_ARGUMENT */
        goto out;
    }
    /* the lookup only reads this file's VA space; the export resolves the memory again under
     * the RM API lock, so a mapping that changes in between exports memory the caller still
     * owns or fails */
    if (mutex_lock_interruptible(&nv_rs_uvm_lock))
        return -ERESTARTSYS;
    rc = nv_rs_uvm_file_external_object(handle->state, p.va, p.size, &client, &object, &offset);
    mutex_unlock(&nv_rs_uvm_lock);
    if (rc != 0) {
        p.status = 0x0000001eu; /* NV_ERR_INVALID_ADDRESS: no external mapping covers [va, va + size) */
    } else {
        rc = nv_rs_rmapi_export_dmabuf_object(p.rm_fd, client, object, offset, p.size,
                                              p.flags & 1u, &p.status, &pending);
        if (rc == -ERESTARTSYS)
            return rc; /* a signal, not a bad argument: restart the call */
        if (rc >= 0)
            p.fd = rc;
    }
    if (p.status != 0)
        pr_info_ratelimited("nvidia_rs: UVM export dmabuf va=0x%llx size=0x%llx (client 0x%x memory 0x%x offset 0x%llx): status 0x%x\n",
                            p.va, p.size, client, object, offset, p.status);
out:
    /* the fd is installed only once the reply carrying it has arrived */
    if (copy_to_user((void __user *)arg, &p, sizeof(p))) {
        nv_rs_dmabuf_publish_fd(&pending, false);
        return -EFAULT;
    }
    nv_rs_dmabuf_publish_fd(&pending, true);
    return 0;
}

/*
 * Returns false ONLY for UVM ioctls that are strictly host VA-space metadata
 * operations and never touch RM handles, GSP-RM, GPU teardown, page tables,
 * or rmapi_node state (protected by nv_rs_uvm_lock alone, while
 * drain_deferred_tlb_and_frees(false) uses non-blocking flush_gpu_tlb_trylock
 * to prevent lock-order inversion).
 *
 * [S] 580.178.04 OGKM evidence (zero uvm_rm_locked_call / uvm_va_space_down_read_rm /
 * nvUvmInterface* calls; hold only uvm_va_space_down_write or down_read):
 * - 0x2a UVM_SET_PREFERRED_LOCATION:   uvm_policy.c:322-454  (va_space.rs: ManagedPolicy only)
 * - 0x2b UVM_UNSET_PREFERRED_LOCATION: uvm_policy.c:456-501  (va_space.rs: ManagedPolicy only)
 * - 0x2c UVM_ENABLE_READ_DUPLICATION:  uvm_policy.c:949-954  (va_space.rs: ManagedPolicy only)
 * - 0x2d UVM_DISABLE_READ_DUPLICATION: uvm_policy.c:956-961  (va_space.rs: ManagedPolicy only)
 * - 0x2f UVM_UNSET_ACCESSED_BY:        uvm_policy.c:692-697  (va_space.rs: set_bit=false, no prefetch)
 * - 0x48 UVM_VALIDATE_VA_RANGE:        uvm_va_range.c:762-776 (va_space.rs: &self lookup only)
 *
 * All other opcodes — including 0x2e (UVM_SET_ACCESSED_BY -> managed_prefetch_gpu),
 * 0x17/0x18/0x28/0x29 (range groups), 0x49 (UVM_CREATE_EXTERNAL_RANGE),
 * 0x4e (UVM_ALLOC_DEVICE_P2P -> stock uvm_va_range_device_p2p.c:515 calls RM),
 * and 0x51 (R615+ query residency) — keep nv_rs_rmapi_node_lock held.
 */
static bool nv_rs_uvm_cmd_needs_rm_lock(unsigned int cmd)
{
    switch (cmd) {
    case 0x2a: /* UVM_SET_PREFERRED_LOCATION */
    case 0x2b: /* UVM_UNSET_PREFERRED_LOCATION */
    case 0x2c: /* UVM_ENABLE_READ_DUPLICATION */
    case 0x2d: /* UVM_DISABLE_READ_DUPLICATION */
    case 0x2f: /* UVM_UNSET_ACCESSED_BY (never calls RM / managed_prefetch_gpu) */
    case 0x48: /* UVM_VALIDATE_VA_RANGE */
        return false;
    default:
        return true;
    }
}

static long nv_rs_uvm_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
    struct nv_rs_uvm_handle *handle = file->private_data;
    struct file *target_file = NULL;
    struct nv_rs_uvm_handle *other_handle = NULL;
    struct mm_struct *put_mm = NULL;
    void *mm_other = NULL;
    bool mm_same = false;
    bool need_rm_lock;
    bool mm_live = false;
    bool log_runtime, have_status = false;
    size_t size = 0, status_off = 0;
    u8 stack_buf[128];
    u8 *buf = NULL;
    int route, rc;
    struct nv_rs_external_map_diagnostic diagnostic = { 0 };

    if (!handle)
        return -EBADFD;
    if (cmd == NV_RS_UVM_EXPORT_DMABUF)
        return nv_rs_uvm_export_dmabuf(handle, arg);
    route = nv_rs_uvm_file_route_size(handle->state, cmd, &size);
    if (route < 0)
        return route;
    if (route == 1)
        return 0;
    buf = size <= sizeof(stack_buf) ? stack_buf : kvmalloc(size ? size : 1, GFP_KERNEL_ACCOUNT);
    if (!buf)
        return -ENOMEM;
    if (size && copy_from_user(buf, (void __user *)arg, size)) {
        if (buf != stack_buf)
            kvfree(buf);
        return -EFAULT;
    }
    if (unlikely(cmd == NV_RS_UVM_MM_INITIALIZE) && size >= 4) {
        s32 target_fd;
        memcpy(&target_fd, buf, sizeof(target_fd));
        target_file = fget(target_fd);
        if (target_file && target_file->f_op == &nv_rs_uvm_fops) {
            struct nv_rs_uvm_handle *other = target_file->private_data;
            if (other == handle)
                mm_same = true;
            else if (other) {
                mm_other = other->state;
                other_handle = other;
            }
        }
    }
    need_rm_lock = nv_rs_uvm_cmd_needs_rm_lock(cmd);
    rc = need_rm_lock ? nv_rs_uvm_lock_with_node(true) : mutex_lock_interruptible(&nv_rs_uvm_lock);
    if (rc) {
        if (target_file)
            fput(target_file);
        if (buf != stack_buf)
            kvfree(buf);
        return -ERESTARTSYS;
    }
    if (other_handle && other_handle->mm) {
        /* uvm_api_mm_initialize: a user reference on the VA space's mm, kept only if the call binds it */
        mm_live = mmget_not_zero(other_handle->mm);
        if (mm_live)
            put_mm = other_handle->mm;
    }
    {
        bool was_mm = nv_rs_uvm_file_is_mm(handle->state);
        bool had_mm_association = nv_rs_uvm_file_mm_enabled(handle->state);

        rc = nv_rs_uvm_file_ioctl(handle->state, cmd, buf, size, mm_same, mm_other, mm_live,
                                  &diagnostic, need_rm_lock);
        if (cmd == NV_RS_UVM_MM_INITIALIZE && put_mm && !was_mm && nv_rs_uvm_file_is_mm(handle->state)) {
            /* bound: this file now holds the user reference and the VA-space file */
            handle->mm_uvm_file = target_file;
            target_file = NULL;
            put_mm = NULL;
        }
        /* uvm_va_space_mm_register, once, by the UVM_INITIALIZE that created the VA space: a repeated one on the
         * same file answers from the existing VA space and registers nothing (uvm_api_initialize) */
        if (cmd == NV_RS_UVM_INITIALIZE && !had_mm_association && current->mm &&
            nv_rs_uvm_file_mm_enabled(handle->state)) {
            mmgrab(current->mm);
            handle->mm = current->mm;
        }
    }
    /* Resolve the per-file layout under the lock, then read the final status after tools copy. */
    log_runtime = nv_rs_runtime_engines();
    if (log_runtime)
        have_status = nv_rs_uvm_file_route_status_offset(handle->state, cmd, &status_off) == 0 &&
                      status_off + sizeof(u32) <= size;
    mutex_unlock(&nv_rs_uvm_lock);
    if (need_rm_lock)
        nv_rs_rmapi_node_unlock();
    /* an unbound user reference and the target file go with no lock held */
    if (put_mm)
        mmput(put_mm);
    if (target_file)
        fput(target_file);
    /* the tools commands that move data through user memory finish here, outside both locks */
    if (rc == 0)
        rc = nv_rs_uvm_file_tools_copy(handle->state, cmd, buf, size);
    if (log_runtime) {
        u32 rm_st = 0;
        if (have_status)
            memcpy(&rm_st, buf + status_off, sizeof(rm_st));
        /* Skip benign NV_WARN_* status codes (0x10000..=0x1ffff, e.g.
         * NV_WARN_NOTHING_TO_DO 0x10006 from UVM_MM_INITIALIZE when HMM is off)
         * when the ioctl itself succeeded. */
        if (rc != 0 || (rm_st != 0 && (rm_st < 0x10000u || rm_st > 0x1ffffu))) {
            u64 a0 = 0, a1 = 0;
            if (size >= 8)
                memcpy(&a0, buf, sizeof(a0));
            if (size >= 16)
                memcpy(&a1, buf + 8, sizeof(a1));
            if (cmd == NV_RS_UVM_MAP_EXTERNAL_ALLOCATION) {
                if (diagnostic.stage)
                    pr_info_ratelimited("nvidia_rs: rt UVM cmd=0x%x rc=%d rmStatus=0x%x stage=%s gpu_minor=%d mapped_bytes=%llu requested_bytes=%llu\n",
                                        cmd, rc, rm_st, diagnostic.stage, diagnostic.gpu_minor,
                                        diagnostic.mapped_bytes, a1);
                else
                    pr_info_ratelimited("nvidia_rs: rt UVM cmd=0x%x rc=%d rmStatus=0x%x requested_bytes=%llu\n",
                                        cmd, rc, rm_st, a1);
            } else
                pr_info_ratelimited("nvidia_rs: rt UVM cmd=0x%x rc=%d rmStatus=0x%x a0=0x%llx a1=0x%llx\n",
                    cmd, rc, rm_st, (unsigned long long)a0, (unsigned long long)a1);
        }
    }
    if (rc == 0 && size && copy_to_user((void __user *)arg, buf, size))
        rc = -EFAULT;
    if (buf != stack_buf)
        kvfree(buf);
    return rc;
}

#ifdef CONFIG_COMPAT
static long nv_rs_uvm_compat_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
    return nv_rs_uvm_ioctl(file, cmd, (unsigned long)compat_ptr(arg));
}
#endif

static vm_fault_t nv_rs_uvm_vm_fault_sigbus(struct vm_fault *vmf)
{
    (void)vmf;
    return VM_FAULT_SIGBUS;
}

static const struct vm_operations_struct nv_rs_uvm_vm_ops_disabled = {
    .fault = nv_rs_uvm_vm_fault_sigbus,
};
static const struct vm_operations_struct nv_rs_uvm_vm_ops;
static const struct vm_operations_struct nv_rs_uvm_vm_ops_eager;

static void nv_rs_uvm_zap_file_va_span(struct vm_area_struct *vma, u64 full_start, u64 full_end)
{
    /* unmap_mapping_range() treats holelen == 0 as "unmap to EOF"; skip empty spans. */
    if (!vma || !vma->vm_file || !vma->vm_file->f_mapping || full_start >= full_end)
        return;
    if (full_start <= (u64)vma->vm_start) {
        u64 vma_off = (u64)vma->vm_pgoff << PAGE_SHIFT;
        u64 delta = (u64)vma->vm_start - full_start;
        if (vma_off >= delta)
            unmap_mapping_range(vma->vm_file->f_mapping, (loff_t)(vma_off - delta),
                                full_end - full_start, 1);
    }
}

static void nv_rs_uvm_zap_vma_file_range(struct vm_area_struct *vma)
{
    if (vma)
        nv_rs_uvm_zap_file_va_span(vma, (u64)vma->vm_start, (u64)vma->vm_end);
}

/*
 * Per-VMA ownership context stored in `vma->vm_private_data`, one for each VMA and never shared,
 * as stock's uvm_vma_wrapper_t (uvm_va_range.h). `.open(new_vma)` reads the copied parent `ctx` to
 * locate `original`, while `.close(vma)` verifies `ctx->vma == vma` so an un-opened rollback copy
 * (e.g. Linux 6.1 `__split_vma` error rollback) never frees or tears down the parent VMA's live
 * context. `split_boundary` is the address where `.open(vma)` split the Rust range (0 for the VMA
 * of `mmap`), for the rollback.
 */
struct nv_rs_uvm_vma_ctx {
    struct vm_area_struct *vma;
    u64 split_boundary;
};

static struct nv_rs_uvm_vma_ctx *nv_rs_uvm_vma_ctx_alloc(struct vm_area_struct *vma)
{
    struct nv_rs_uvm_vma_ctx *ctx = kzalloc(sizeof(*ctx), GFP_KERNEL_ACCOUNT);

    if (ctx)
        ctx->vma = vma;
    return ctx;
}

static void nv_rs_uvm_detach_vma(struct vm_area_struct *vma)
{
    struct nv_rs_uvm_vma_ctx *ctx = vma->vm_private_data;

    vma->vm_ops = &nv_rs_uvm_vm_ops_disabled;
    vma->vm_private_data = NULL;
    if (ctx && ctx->vma == vma)
        kfree(ctx);
}

static void nv_rs_uvm_disable_vma(struct vm_area_struct *vma)
{
    nv_rs_uvm_zap_vma_file_range(vma);
    nv_rs_uvm_detach_vma(vma);
}

/* `exiting`: .close from exit_mmap(). Rust then keeps the managed ranges, so nothing can hit OOM. */
static void nv_rs_uvm_close_vma_range_locked(struct nv_rs_uvm_handle *handle,
                                             struct vm_area_struct *vma, bool exiting)
{
    u64 full_start = 0, full_end = 0;
    bool closed;

    if (!handle || !vma)
        return;
    mutex_lock(&nv_rs_uvm_lock);
    closed = nv_rs_uvm_file_vma_closed(handle->state, (u64)vma->vm_start,
                                       (u64)vma->vm_end, exiting, &full_start, &full_end);
    mutex_unlock(&nv_rs_uvm_lock);
    if (!closed && full_start < full_end) {
        /*
         * `vma` covers only a part of a Rust range, and there is no memory to split it. .open splits
         * the range at every new VMA edge or disables both VMAs, so a VMA covers whole ranges and no
         * close should get here (stock asserts the same in uvm_destroy_vma_managed). Linux does not
         * retry .close: retire the whole span, which needs no allocation. Zap it first, other VMAs in
         * it may still map its pages. They are not changed, munmap() may hold mmap_lock for read
         * only: their faults get SIGBUS and their own .close finds no range, unless another process
         * that shares the file has mapped the offsets again (that .close then retires the new range).
         */
        nv_rs_uvm_zap_file_va_span(vma, full_start, full_end);
        mutex_lock(&nv_rs_uvm_lock);
        nv_rs_uvm_file_vma_closed(handle->state, full_start, full_end, false, NULL, NULL);
        mutex_unlock(&nv_rs_uvm_lock);
    }
}

static void nv_rs_uvm_disable_forked_vma(struct vm_area_struct *vma,
                                         struct vm_area_struct *original,
                                         struct nv_rs_uvm_handle *handle)
{
#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 9, 0)
    bool had_wipeonfork = (vma->vm_flags & VM_WIPEONFORK) != 0;
#endif

    /*
     * Preserve the parent's CPU PTEs while ensuring the forked child cannot inherit
     * usable PTEs. On Linux >= 6.9, dup_mmap() calls vm_ops->open(child) BEFORE
     * inserting child into f_mapping->i_mmap and BEFORE testing VM_WIPEONFORK to
     * decide whether to run copy_page_range(). Setting VM_WIPEONFORK here skips
     * copy_page_range() even if userspace cleared both VM_DONTCOPY (MADV_DOFORK)
     * and VM_WIPEONFORK (MADV_KEEPONFORK), without ever calling unmap_mapping_range()
     * on the parent's mapping.
     */
    nv_rs_vm_flags_set(vma, VM_WIPEONFORK);
    nv_rs_uvm_detach_vma(vma);

#if LINUX_VERSION_CODE < KERNEL_VERSION(6, 9, 0)
    /*
     * Pre-6.9 dup_mmap() inserted child into f_mapping->i_mmap and ran
     * copy_page_range() before vm_ops->open(). If VM_WIPEONFORK was still set,
     * copy_page_range() was already skipped and the parent stays untouched; only
     * when userspace cleared both VM_DONTCOPY and VM_WIPEONFORK must we zap the
     * shared file offset range and re-populate the parent VMA (stock uvm.c:611-624).
     */
    if (!had_wipeonfork && vma->vm_file && vma->vm_file->f_mapping && vma->vm_start < vma->vm_end) {
        nv_rs_uvm_zap_vma_file_range(vma);
        if (handle && original && original->vm_mm &&
            original->vm_ops != &nv_rs_uvm_vm_ops_disabled) {
            int rc;
            mutex_lock(&nv_rs_uvm_lock);
            rc = nv_rs_uvm_file_vma_remap_cpu(handle->state, original,
                                              (u64)original->vm_start,
                                              (u64)original->vm_end);
            mutex_unlock(&nv_rs_uvm_lock);
            if (rc) {
                nv_rs_uvm_disable_vma(original);
                nv_rs_uvm_close_vma_range_locked(handle, original, false);
            }
        }
    }
#else
    (void)original;
    (void)handle;
#endif
}

static bool nv_rs_uvm_vma_open_prepare(struct vm_area_struct *vma,
                                       struct vm_area_struct **orig_out,
                                       struct nv_rs_uvm_handle **handle_out)
{
    struct nv_rs_uvm_vma_ctx *orig_ctx = vma->vm_private_data;
    struct vm_area_struct *original = orig_ctx ? orig_ctx->vma : NULL;
    struct nv_rs_uvm_handle *handle = vma->vm_file ? vma->vm_file->private_data : NULL;
    bool is_fork = !original || vma->vm_mm != original->vm_mm;

    vma->vm_private_data = NULL;
    if (is_fork) {
        nv_rs_uvm_disable_forked_vma(vma, original, handle);
        return false;
    }
    *orig_out = original;
    *handle_out = handle;
    return true;
}

static void nv_rs_uvm_vma_open_semaphore(struct vm_area_struct *vma)
{
    struct vm_area_struct *original;
    struct nv_rs_uvm_handle *handle;

    if (!nv_rs_uvm_vma_open_prepare(vma, &original, &handle))
        return;
    /*
     * Stock 580.178.04 parity (kernel-open/nvidia-uvm/uvm.c:577-635,
     * uvm_vm_open_semaphore_pool): semaphore pool VMAs cannot be split or moved.
     * On any same-mm .open() (mprotect/munmap split or mremap move), stock
     * disables both origin_vma and vma (uvm_vm_ops_disabled) and unmaps CPU
     * user PTEs (uvm_mem_unmap_cpu_user), leaving the SemaphorePool VA range
     * alive for UVM_FREE while clearing cpu_mapped. Revoke CPU PTEs across both
     * pieces BEFORE clearing cpu_mapped in Rust so neither UVM_FREE retirement
     * nor a concurrent mmap on a shared handle can observe cpu_mapped == false
     * while any CPU PTE is still live.
     */
    nv_rs_uvm_disable_vma(vma);
    nv_rs_uvm_disable_vma(original);
    nv_rs_uvm_close_vma_range_locked(handle, original, false);
}

static void nv_rs_uvm_vma_open_eager(struct vm_area_struct *vma)
{
    struct vm_area_struct *original;
    struct nv_rs_uvm_handle *handle;
    struct nv_rs_uvm_vma_ctx *new_ctx;
    u64 boundary;
    int rc;

    if (!nv_rs_uvm_vma_open_prepare(vma, &original, &handle))
        return;
    if (!handle ||
        vma->vm_start < original->vm_start || vma->vm_end > original->vm_end ||
        (vma->vm_start == original->vm_start && vma->vm_end == original->vm_end) ||
        (vma->vm_start != original->vm_start && vma->vm_end != original->vm_end)) {
        /*
         * Non-split same-mm .open() (e.g. mremap move via copy_vma()): new `vma` has no
         * CPU PTEs yet (move_page_tables() runs after .open()). Detach `vma` to disabled
         * ops WITHOUT calling unmap_mapping_range(), which operates by file offset and
         * would zap the still-live `original` VMA even if move_page_tables() fails and
         * rolls back. Once move_page_tables() commits, Linux invokes
         * original->vm_ops->mremap(new_vma) -> nv_rs_uvm_vma_mremap_eager(), which
         * revokes transferred PTEs BEFORE do_vmi_munmap(old) runs (so even a partial-move
         * source-unmap OOM that skips original->close() leaves zero accessible PTEs).
         */
        nv_rs_uvm_detach_vma(vma);
        return;
    }
    boundary = (vma->vm_start == original->vm_start) ? (u64)vma->vm_end : (u64)vma->vm_start;
    new_ctx = nv_rs_uvm_vma_ctx_alloc(vma);
    if (!new_ctx) {
        rc = -ENOMEM;
    } else {
        mutex_lock(&nv_rs_uvm_lock);
        rc = nv_rs_uvm_file_vma_split(handle->state, boundary);
        mutex_unlock(&nv_rs_uvm_lock);
    }
    if (rc) {
        /*
         * Stock 580.178.04 parity (kernel-open/nvidia-uvm/uvm.c:371-394,
         * 470-492, uvm_vm_open_managed -> uvm_vm_open_failure): Linux's
         * vm_ops->open() returns void and offers no fallible pre-split
         * reservation hook. When splitting fails (ctx OOM, range table
         * full, or backing pointer-array OOM), nv_rs_uvm_file_vma_split()
         * leaves both VaSpace and MANAGED_RANGES unmodified. Disable both
         * VMAs and tear down `original`'s full unsplit range (needing zero
         * extra allocations or splits). VMAs split off earlier have their
         * own ctx and range and keep working.
         */
        kfree(new_ctx);
        nv_rs_uvm_disable_vma(original);
        nv_rs_uvm_disable_vma(vma);
        nv_rs_uvm_close_vma_range_locked(handle, original, false);
        return;
    }
    new_ctx->split_boundary = boundary;
    vma->vm_private_data = new_ctx;
}

static int nv_rs_uvm_vma_mremap_eager(struct vm_area_struct *new_vma)
{
    /*
     * Linux move_vma() invokes source->vm_ops->mremap(new_vma) strictly AFTER
     * move_page_tables() succeeds and strictly BEFORE do_vmi_munmap() tears down the
     * source interval (mm/mremap.c across Linux 5.15 through 7.x). Zap the transferred
     * file-offset range here so even if a partial move's source VMA split hits OOM
     * (preventing source->vm_ops->close()), the detached destination VMA cannot retain
     * accessible CPU PTEs.
     */
    nv_rs_uvm_zap_vma_file_range(new_vma);
    return 0;
}

static void nv_rs_uvm_vma_close(struct vm_area_struct *vma)
{
    struct nv_rs_uvm_handle *handle;
    struct nv_rs_uvm_vma_ctx *ctx;
    u64 split_boundary;
    bool exiting;

    if (!vma)
        return;
    ctx = vma->vm_private_data;
    vma->vm_private_data = NULL;
    if (!ctx || ctx->vma != vma)
        return;
    split_boundary = ctx->split_boundary;
    kfree(ctx);

    handle = vma->vm_file ? vma->vm_file->private_data : NULL;
    if (handle && vma->vm_start == vma->vm_end) {
        /*
         * Only a failed split closes an empty VMA: Linux 6.1 and 6.2 __split_vma() calls .open,
         * then vma_adjust() can fail in mas_preallocate(), and the new VMA is emptied and closed.
         * The original VMA still covers both halves, so undo the split .open committed; repeated
         * failures would otherwise fill the fixed-size Rust range table. Linux 6.3 and later
         * preallocates before .open. stock divergence SD-90.
         */
        mutex_lock(&nv_rs_uvm_lock);
        nv_rs_uvm_file_vma_unsplit(handle->state, split_boundary);
        mutex_unlock(&nv_rs_uvm_lock);
    } else if (handle) {
        /*
         * mm_users is 0 only in exit_mmap() (process exit, or the old mm of an exec), which has
         * already unmapped every CPU page of the mm. An mm file (UVM_MM_INITIALIZE) holds a
         * user reference until nv_rs_uvm_release() has shut the VA space down; that release may run
         * in another process, so current->mm says nothing here. Without an mm file, or after a stop
         * that was not confirmed, the GPU may still use the managed ranges: they stay until the
         * VA-space file closes, in every case.
         * stock divergence SD-81.
         */
        exiting = atomic_read(&vma->vm_mm->mm_users) == 0;
        /* Zap PTEs at this VMA's per-file offset so a moved mremap() VMA sharing vm_pgoff
         * cannot retain copied writable CPU PTEs after the old VMA closes (stock uvm.c:353-357). */
        if (!exiting)
            nv_rs_uvm_zap_vma_file_range(vma);
        nv_rs_uvm_close_vma_range_locked(handle, vma, exiting);
    }
}

static const struct vm_operations_struct nv_rs_uvm_vm_ops = {
    .open = nv_rs_uvm_vma_open_semaphore,
    .close = nv_rs_uvm_vma_close,
    .fault = nv_rs_uvm_vm_fault_sigbus,
};

static const struct vm_operations_struct nv_rs_uvm_vm_ops_eager = {
    .open = nv_rs_uvm_vma_open_eager,
    .close = nv_rs_uvm_vma_close,
    .mremap = nv_rs_uvm_vma_mremap_eager,
    .fault = nv_rs_uvm_vm_fault_sigbus,
};

static int nv_rs_uvm_mmap(struct file *file, struct vm_area_struct *vma)
{
    struct nv_rs_uvm_handle *handle = file->private_data;
    struct nv_rs_uvm_vma_ctx *ctx;
    bool shared_rw;
    u8 kind = NV_RS_UVM_VMA_SEMAPHORE;
    int rc;

    if (!handle)
        return -EBADFD;
    ctx = nv_rs_uvm_vma_ctx_alloc(vma);
    if (!ctx)
        return -ENOMEM;

    shared_rw = (vma->vm_flags & (VM_SHARED | VM_READ | VM_WRITE)) ==
                (VM_SHARED | VM_READ | VM_WRITE);
    /* VM_WIPEONFORK from the start: stock divergence SD-77 */
    nv_rs_vm_flags_set(vma, VM_MIXEDMAP | VM_DONTEXPAND | VM_DONTCOPY | VM_WIPEONFORK);
    vma->vm_ops = &nv_rs_uvm_vm_ops;
    vma->vm_private_data = ctx;

    if (mutex_lock_interruptible(&nv_rs_uvm_lock)) {
        vma->vm_ops = NULL;
        vma->vm_private_data = NULL;
        kfree(ctx);
        return -ERESTARTSYS;
    }
    /* uvm_mmap: with an mm association every vma must come from the VA space's mm (va_space_mm.mm != current->mm
     * -> -EOPNOTSUPP, uvm.c:782-788). handle->mm is NULL once the mm file released it, as stock's va_space_mm.mm
     * (uvm.c:245), so every mapping is refused from then on, and a freed mm's address is never compared. Without an
     * association the Rust side ignores this, and an mm file is refused there first (-EBADFD). */
    rc = nv_rs_uvm_file_mmap(handle->state, vma, (u64)vma->vm_start,
                             (u64)vma->vm_end,
                             (u64)vma->vm_pgoff << PAGE_SHIFT,
                             shared_rw, handle->mm && handle->mm == current->mm, &kind);
    mutex_unlock(&nv_rs_uvm_lock);
    if (rc == 0) {
        if (kind == NV_RS_UVM_VMA_EAGER)
            vma->vm_ops = &nv_rs_uvm_vm_ops_eager;
    } else {
        vma->vm_ops = NULL;
        vma->vm_private_data = NULL;
        kfree(ctx);
    }
    if (nv_rs_runtime_engines() && rc != 0)
        pr_info("nvidia_rs: rt UVM mmap [0x%lx, 0x%lx) off=0x%lx rc=%d\n",
                vma->vm_start, vma->vm_end, vma->vm_pgoff << PAGE_SHIFT, rc);
    return rc;
}

static const struct file_operations nv_rs_uvm_fops = {
    .owner = THIS_MODULE,
    .open = nv_rs_uvm_open,
    .release = nv_rs_uvm_release,
    .mmap = nv_rs_uvm_mmap,
    .unlocked_ioctl = nv_rs_uvm_ioctl,
#ifdef CONFIG_COMPAT
    .compat_ioctl = nv_rs_uvm_compat_ioctl,
#endif
    /* Match stock 580.178.04 uvm_fops: omit .llseek (NULL -> -ESPIPE on all kernels). */
};

static struct miscdevice nv_rs_uvm_device = {
    .minor = MISC_DYNAMIC_MINOR,
    .name = "nvidia-rs-uvm",
    .fops = &nv_rs_uvm_fops,
};

/* Stock 580.178.04 nvidia-uvm option (uvm_mmu.c:70-97): unset = video memory with a system memory fallback,
 * sys = system memory. vid keeps the fallback here: tables made under .mmap cannot reach the video memory
 * allocator. Other values keep the default, as in stock. */
static char *uvm_page_table_location;
module_param(uvm_page_table_location, charp, 0444);
MODULE_PARM_DESC(uvm_page_table_location,
                 "Set the location for UVM-allocated page tables. Choices are: vid, sys.");

bool nv_rs_uvm_pt_location_vid(void);
bool nv_rs_uvm_pt_location_vid(void)
{
    return !uvm_page_table_location || strcmp(uvm_page_table_location, "sys") != 0;
}

static bool uvm_sysfs_compat = true;
module_param(uvm_sysfs_compat, bool, 0444);
MODULE_PARM_DESC(uvm_sysfs_compat,
                 "Expose /sys/module/nvidia_uvm for built-in UVM when nvidia_rs owns major 195 (default 1; set 0 to disable)");
static bool nv_rs_sysfs_nvidia_uvm_linked;

/*
 * The stock open module's switches for the VA space's mm and HMM (OGKM 615.71.09 uvm_va_space_mm.c:159,
 * uvm_hmm.c:29), same names, types and defaults, but parameters of nvidia_rs, whose integrated UVM replaces
 * nvidia_uvm: a setting is written `options nvidia_rs <name>=<value>`, and an `options nvidia_uvm ...` line does not
 * reach it (the module it names is not loaded). /sys/module/nvidia_rs/parameters/<name> shows the value in effect.
 * They count only with a 6xx driver profile, and only for what the kernel side implements (uvm_node.rs:
 * HMM_SUPPORT): uvm_enable_va_space_mm since H2; uvm_disable_hmm is accepted and a non-default value reported as
 * having no effect until H3 (nv_rs_uvm_node_init).
 */
static int uvm_enable_va_space_mm = 1;
module_param(uvm_enable_va_space_mm, int, 0444);
MODULE_PARM_DESC(uvm_enable_va_space_mm,
                 "Set to 0 to disable UVM from using mmu_notifiers to create an association between a UVM VA space "
                 "and a process. This will also disable pageable memory access via either ATS or HMM. "
                 "(nvidia_rs: set as options nvidia_rs; an options nvidia_uvm line does not reach it)");
static bool uvm_disable_hmm;
module_param(uvm_disable_hmm, bool, 0444);
MODULE_PARM_DESC(uvm_disable_hmm, "Force-disable HMM functionality in the UVM driver. Default: false. "
                 "(nvidia_rs: set as options nvidia_rs; an options nvidia_uvm line does not reach it)");

/* ModuleConfig bits (nv_rs_core::uvm::va_space). */
#define NV_RS_UVM_CFG_MMU_NOTIFIERS      0x1u
#define NV_RS_UVM_CFG_CONFIG_HMM         0x2u
#define NV_RS_UVM_CFG_ENABLE_VA_SPACE_MM 0x4u
#define NV_RS_UVM_CFG_DISABLE_HMM        0x8u

static u32 nv_rs_uvm_module_config(void)
{
    u32 bits = 0;

    /* UVM_CAN_USE_MMU_NOTIFIERS() (uvm_linux.h:121-125) */
    if (IS_ENABLED(CONFIG_MMU_NOTIFIER))
        bits |= NV_RS_UVM_CFG_MMU_NOTIFIERS;
    /* UVM_IS_CONFIG_HMM() (uvm_linux.h:90-94); migrate_device_range() probed by kernel-open/compat_probes.mk */
#if defined(CONFIG_HMM_MIRROR) && defined(CONFIG_DEVICE_PRIVATE) && defined(NV_RS_HAVE_MIGRATE_DEVICE_RANGE)
    bits |= NV_RS_UVM_CFG_CONFIG_HMM;
#endif
    if (uvm_enable_va_space_mm)
        bits |= NV_RS_UVM_CFG_ENABLE_VA_SPACE_MM;
    if (uvm_disable_hmm)
        bits |= NV_RS_UVM_CFG_DISABLE_HMM;
    return bits;
}

int nv_rs_uvm_node_init(void)
{
    struct kobject *module = &THIS_MODULE->mkobj.kobj;
    int status;

    nv_rs_uvm_device.mode = nv_rs_device_file_initial_mode();
    nv_rs_uvm_set_module_config(nv_rs_uvm_module_config());
    /* no HMM step reads uvm_disable_hmm yet (HMM_SUPPORT, H3): say so rather than ignore it */
    if (uvm_disable_hmm)
        pr_notice("nvidia_rs: UVM: uvm_disable_hmm=1 accepted as the stock module's switch; no effect until HMM "
                  "(pageable memory access) is implemented\n");
    status = misc_register(&nv_rs_uvm_device);

    if (status)
        return status;

    /* CUDA probes initstate before asking nvidia-modprobe to load stock UVM. */
    if (uvm_sysfs_compat && nv_rs_rmapi_owns_standard_nodes() && module->parent)
        nv_rs_sysfs_nvidia_uvm_linked =
            sysfs_create_link_nowarn(module->parent, module, "nvidia_uvm") == 0;
    return 0;
}

static void nv_rs_uvm_drain_cpu_dma_ht(void)
{
    struct nv_rs_uvm_cpu_dma_record records[16] = {};

    for (;;) {
        u32 count, i;

        mutex_lock(&nv_rs_uvm_cpu_dma_lock);
        count = nv_rs_uvm_dma_pop_batch(records, ARRAY_SIZE(records));
        mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
        if (!count)
            break;
        for (i = 0; i < count; i++) {
            dma_unmap_page(records[i].dev, (dma_addr_t)records[i].dma,
                           PAGE_SIZE, DMA_BIDIRECTIONAL);
            put_page(records[i].page);
            put_device(records[i].dev);
        }
    }
    mutex_lock(&nv_rs_uvm_cpu_dma_lock);
    nv_rs_uvm_dma_release_storage();
    mutex_unlock(&nv_rs_uvm_cpu_dma_lock);
}

void nv_rs_uvm_node_exit(void)
{
    if (nv_rs_sysfs_nvidia_uvm_linked) {
        sysfs_remove_link(THIS_MODULE->mkobj.kobj.parent, "nvidia_uvm");
        nv_rs_sysfs_nvidia_uvm_linked = false;
    }
    nv_rs_uvm_fault_poll_shutdown();
    misc_deregister(&nv_rs_uvm_device);
    cancel_work_sync(&nv_rs_uvm_drain_work);
    nv_rs_rm_api_lock();
    nv_rs_rmapi_node_lock();
    mutex_lock(&nv_rs_uvm_lock);
    nv_rs_uvm_node_cleanup();
    mutex_unlock(&nv_rs_uvm_lock);
    nv_rs_rmapi_node_unlock();
    nv_rs_rm_api_unlock();
    cancel_work_sync(&nv_rs_uvm_drain_work);
    nv_rs_uvm_drain_cpu_dma_ht();
}
