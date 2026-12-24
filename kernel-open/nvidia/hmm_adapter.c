// SPDX-License-Identifier: MIT
/*
 * HMM (615-H step H3a), see hmm_adapter.h. After OGKM 615.71.09 kernel-open/nvidia-uvm/uvm_hmm.c and
 * uvm_va_space_mm.c; used by the fault worker's pass for deferred pageable faults (uvm_node.c, H3b-3).
 */
#include <linux/build_bug.h>
#include <linux/device.h>
#include <linux/dma-mapping.h>
#include <linux/errno.h>
#include <linux/mm.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/types.h>
#if IS_ENABLED(CONFIG_HMM_MIRROR) && IS_ENABLED(CONFIG_MMU_NOTIFIER)
#include <linux/hmm.h>
#include <linux/mmu_notifier.h>
#include <linux/userfaultfd_k.h>
#endif

#include "hmm_adapter.h"
#include "uvm_node.h"

void *nv_rs_uvm_dev_get(u32 gpu_id);

static DEFINE_MUTEX(nv_rs_hmm_mutex);

void nv_rs_hmm_lock(void)
{
    mutex_lock(&nv_rs_hmm_mutex);
}

void nv_rs_hmm_unlock(void)
{
    mutex_unlock(&nv_rs_hmm_mutex);
}

#if IS_ENABLED(CONFIG_HMM_MIRROR) && IS_ENABLED(CONFIG_MMU_NOTIFIER)

/* hmm_pfns are unsigned long in the kernel; the Rust side hands u64 arrays. */
static_assert(sizeof(unsigned long) == sizeof(u64));

struct nv_rs_hmm_notifier {
    struct mmu_interval_notifier mni;
    u64 cookie;
};

/*
 * hmm_invalidate (uvm_hmm.c:416-517): soft-dirty and release events need nothing (a full-range MMU_NOTIFY_UNMAP
 * follows the release in exit_mmap); a non-blockable range (only the OOM reaper) is refused; otherwise the sequence is
 * advanced under the mutex the mapping side holds, so a pending nv_rs_hmm_range_fault result is retried, and the GPU's
 * PTEs in the range are cleared and its TLB invalidated (nv_rs_uvm_hmm_invalidate, uvm_node.c).
 */
static bool nv_rs_hmm_invalidate(struct mmu_interval_notifier *mni, const struct mmu_notifier_range *range,
                                 unsigned long cur_seq)
{
    if (range->event == MMU_NOTIFY_SOFT_DIRTY || range->event == MMU_NOTIFY_RELEASE)
        return true;
    if (!mmu_notifier_range_blockable(range))
        return false;
    mutex_lock(&nv_rs_hmm_mutex);
    mmu_interval_set_seq(mni, cur_seq);
    /* the GPU stops mapping the range before the callback returns (H3c) */
    nv_rs_uvm_hmm_invalidate(container_of(mni, struct nv_rs_hmm_notifier, mni)->cookie, range->start, range->end);
    mutex_unlock(&nv_rs_hmm_mutex);
    return true;
}

static const struct mmu_interval_notifier_ops nv_rs_hmm_notifier_ops = {
    .invalidate = nv_rs_hmm_invalidate,
};

int nv_rs_hmm_register_mm(struct mm_struct *mm)
{
    int ret;

    if (!mm)
        return -EINVAL;
    mmap_write_lock(mm);
    ret = __mmu_notifier_register(NULL, mm);
    mmap_write_unlock(mm);
    return ret;
}

int nv_rs_hmm_register_mm_try(struct mm_struct *mm)
{
    int ret;

    if (!mm)
        return -EINVAL;
    if (!down_write_trylock(&mm->mmap_lock))
        return -EBUSY;
    ret = __mmu_notifier_register(NULL, mm);
    mmap_write_unlock(mm);
    return ret;
}

int nv_rs_hmm_notifier_insert(struct mm_struct *mm, u64 start, u64 length, u64 cookie,
                              struct nv_rs_hmm_notifier **out)
{
    struct nv_rs_hmm_notifier *notifier;
    int ret;

    if (!mm || !out || !length)
        return -EINVAL;
    notifier = kzalloc(sizeof(*notifier), GFP_KERNEL);
    if (!notifier)
        return -ENOMEM;
    notifier->cookie = cookie;
    ret = mmu_interval_notifier_insert(&notifier->mni, mm, (unsigned long)start, (unsigned long)length,
                                       &nv_rs_hmm_notifier_ops);
    if (ret) {
        kfree(notifier);
        return ret;
    }
    *out = notifier;
    return 0;
}

void nv_rs_hmm_notifier_remove(struct nv_rs_hmm_notifier *notifier)
{
    if (!notifier)
        return;
    mmu_interval_notifier_remove(&notifier->mni);
    kfree(notifier);
}

int nv_rs_hmm_vma_check(struct mm_struct *mm, u64 addr, u64 *vm_start, u64 *vm_end, bool *writable,
                        bool *io_pfnmap)
{
    struct vm_area_struct *vma;

    if (!mm)
        return -EINVAL;
    vma = find_vma(mm, (unsigned long)addr);
    /* uvm_hmm_vma_is_valid with allow_unreadable_vma false: no userfaultfd, not a UVM mapping, readable */
    if (!vma || addr < vma->vm_start || userfaultfd_armed(vma) || nv_rs_uvm_vma_is_managed(vma) ||
        !(vma->vm_flags & VM_READ))
        return -EFAULT;
    if (vm_start)
        *vm_start = vma->vm_start;
    if (vm_end)
        *vm_end = vma->vm_end;
    if (writable)
        *writable = !!(vma->vm_flags & VM_WRITE);
    if (io_pfnmap)
        *io_pfnmap = !!(vma->vm_flags & (VM_IO | VM_PFNMAP));
    return 0;
}

int nv_rs_hmm_range_fault(struct nv_rs_hmm_notifier *notifier, u64 start, u64 npages, bool write, u64 *pfns,
                          unsigned long *seq)
{
    struct hmm_range range = {
        .notifier = notifier ? &notifier->mni : NULL,
        .start = (unsigned long)start,
        .end = (unsigned long)(start + npages * PAGE_SIZE),
        .hmm_pfns = (unsigned long *)pfns,
        /* stock asks for write access when the fault is a write or the VMA is writable; the caller decides */
        .default_flags = HMM_PFN_REQ_FAULT | (write ? HMM_PFN_REQ_WRITE : 0),
        .pfn_flags_mask = 0,
        /* device-private pages are H4 (dev_private_owner = &g_uvm_global in stock) */
        .dev_private_owner = NULL,
    };
    int ret;

    if (!notifier || !pfns || !seq || !npages || (start & ~PAGE_MASK))
        return -EINVAL;
    range.notifier_seq = mmu_interval_read_begin(&notifier->mni);
    ret = hmm_range_fault(&range);
    if (ret)
        return ret;
    *seq = range.notifier_seq;
    return 0;
}

bool nv_rs_hmm_read_retry(struct nv_rs_hmm_notifier *notifier, unsigned long seq)
{
    return !notifier || mmu_interval_read_retry(&notifier->mni, seq);
}

bool nv_rs_hmm_pfn_writable(u64 hmm_pfn)
{
    return (hmm_pfn & HMM_PFN_VALID) && (hmm_pfn & HMM_PFN_WRITE);
}

/* A reference on the page of `hmm_pfn`, so it is not freed or reused while the GPU may still translate to it (its
 * PTE or TLB entry could not be retired); dropped with nv_rs_hmm_pfn_put once it is. */
void nv_rs_hmm_pfn_get(u64 hmm_pfn)
{
    if (hmm_pfn & HMM_PFN_VALID)
        get_page(hmm_pfn_to_page((unsigned long)hmm_pfn));
}

void nv_rs_hmm_pfn_put(u64 hmm_pfn)
{
    if (hmm_pfn & HMM_PFN_VALID)
        put_page(hmm_pfn_to_page((unsigned long)hmm_pfn));
}

u64 nv_rs_hmm_dma_map(u32 gpu_id, u64 hmm_pfn, void **dev_out)
{
    struct device *dev;
    struct page *page;
    dma_addr_t dma;

    if (!dev_out || !(hmm_pfn & HMM_PFN_VALID))
        return 0;
    *dev_out = NULL;
    dev = nv_rs_uvm_dev_get(gpu_id);
    if (!dev)
        return 0;
    page = hmm_pfn_to_page((unsigned long)hmm_pfn);
    /* the GPU writes the page itself and nothing syncs it for the CPU: a page swiotlb would bounce is not mapped (the
     * page-table pages follow the same rule, nv_rs_uvm_alloc_pt_page_for_dev) */
    if (!nv_rs_uvm_dma_maps_directly(dev, (u64)page_to_phys(page))) {
        put_device(dev);
        return 0;
    }
    dma = dma_map_page(dev, page, 0, PAGE_SIZE, DMA_BIDIRECTIONAL);
    if (dma_mapping_error(dev, dma)) {
        put_device(dev);
        return 0;
    }
    *dev_out = dev;
    return (u64)dma;
}

void nv_rs_hmm_dma_unmap(void *dev_ptr, u64 dma)
{
    struct device *dev = dev_ptr;

    if (!dev)
        return;
    dma_unmap_page(dev, (dma_addr_t)dma, PAGE_SIZE, DMA_BIDIRECTIONAL);
    put_device(dev);
}

#else /* no HMM mirror or MMU notifiers: UVM_IS_CONFIG_HMM() is false and pageable access stays off */

struct nv_rs_hmm_notifier {
    u64 cookie;
};

int nv_rs_hmm_register_mm(struct mm_struct *mm)
{
    return -EOPNOTSUPP;
}

int nv_rs_hmm_register_mm_try(struct mm_struct *mm)
{
    (void)mm;
    return -EOPNOTSUPP;
}

int nv_rs_hmm_notifier_insert(struct mm_struct *mm, u64 start, u64 length, u64 cookie,
                              struct nv_rs_hmm_notifier **out)
{
    return -EOPNOTSUPP;
}

void nv_rs_hmm_notifier_remove(struct nv_rs_hmm_notifier *notifier)
{
}

int nv_rs_hmm_vma_check(struct mm_struct *mm, u64 addr, u64 *vm_start, u64 *vm_end, bool *writable,
                        bool *io_pfnmap)
{
    return -EOPNOTSUPP;
}

int nv_rs_hmm_range_fault(struct nv_rs_hmm_notifier *notifier, u64 start, u64 npages, bool write, u64 *pfns,
                          unsigned long *seq)
{
    return -EOPNOTSUPP;
}

bool nv_rs_hmm_read_retry(struct nv_rs_hmm_notifier *notifier, unsigned long seq)
{
    return true;
}

bool nv_rs_hmm_pfn_writable(u64 hmm_pfn)
{
    return false;
}

void nv_rs_hmm_pfn_get(u64 hmm_pfn)
{
}

void nv_rs_hmm_pfn_put(u64 hmm_pfn)
{
}

u64 nv_rs_hmm_dma_map(u32 gpu_id, u64 hmm_pfn, void **dev_out)
{
    return 0;
}

void nv_rs_hmm_dma_unmap(void *dev_ptr, u64 dma)
{
}

#endif
