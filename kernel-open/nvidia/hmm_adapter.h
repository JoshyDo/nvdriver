/* SPDX-License-Identifier: MIT */
/*
 * HMM (615-H step H3a): the kernel facilities the pageable-fault service needs, after OGKM 615.71.09
 * kernel-open/nvidia-uvm/uvm_hmm.c and uvm_va_space_mm.c, for the fault worker's pass over deferred pageable faults
 * (uvm_node.c, H3b-3); reports/hmm-rea/README.md sections 11 and 12.
 *
 * Lock rules (section 11.3): none of these is called with the RM API node lock or nv_rs_uvm_lock held, except
 * nv_rs_hmm_read_retry and the dma helpers, which take nothing that touches the mm. The invalidate callback takes
 * only nv_rs_hmm_mutex, which nobody holds while touching user memory or the mmap_lock.
 */
#ifndef NV_RS_HMM_ADAPTER_H
#define NV_RS_HMM_ADAPTER_H

#include <linux/types.h>

struct mm_struct;
struct nv_rs_hmm_notifier;

/* uvm_va_space_mm_register's __mmu_notifier_register(NULL, mm) (uvm_va_space_mm.c:199-213): lets
 * mmu_interval_notifier_insert run later under the mmap_lock held for read. Takes the mmap_lock for write. */
int nv_rs_hmm_register_mm(struct mm_struct *mm);
/* The same without sleeping on the mmap_lock (returns -EBUSY when it is held): the fault worker may run while a
 * CPU invalidation callback holds the mmap_lock and GPU teardown waits for the worker to stop. */
int nv_rs_hmm_register_mm_try(struct mm_struct *mm);

/* hmm_va_block_find_create's mmu_interval_notifier_insert over [start, start + length) (uvm_hmm.c:667-673); cookie is
 * handed to the invalidate path. Caller holds the mmap_lock for read, after nv_rs_hmm_register_mm. */
int nv_rs_hmm_notifier_insert(struct mm_struct *mm, u64 start, u64 length, u64 cookie,
                              struct nv_rs_hmm_notifier **out);

/* mmu_interval_notifier_remove: waits for a running invalidate, so no lock the invalidate takes may be held. */
void nv_rs_hmm_notifier_remove(struct nv_rs_hmm_notifier *notifier);

/* uvm_hmm_vma_is_valid (uvm_hmm.c:573-589) for addr: 0 with the VMA's bounds and whether it is writable and VM_IO or
 * VM_PFNMAP, -EFAULT when stock would cancel. Caller holds the mmap_lock for read. */
int nv_rs_hmm_vma_check(struct mm_struct *mm, u64 addr, u64 *vm_start, u64 *vm_end, bool *writable,
                        bool *io_pfnmap);

/* hmm_make_resident_cpu's hmm_range_fault (uvm_hmm.c:2479-2541) over npages pages from start, write access when
 * write: pfns[] receives the HMM pfns, *seq the notifier sequence to check with nv_rs_hmm_read_retry before the pages
 * are used. -EBUSY means a concurrent invalidation: retry. Caller holds the mmap_lock for read. */
int nv_rs_hmm_range_fault(struct nv_rs_hmm_notifier *notifier, u64 start, u64 npages, bool write, u64 *pfns,
                          unsigned long *seq);

/* mmu_interval_read_retry under nv_rs_hmm_mutex: true when an invalidation ran since nv_rs_hmm_range_fault. */
bool nv_rs_hmm_read_retry(struct nv_rs_hmm_notifier *notifier, unsigned long seq);

/* The mutex the invalidate callback holds; hold it from nv_rs_hmm_read_retry until the GPU mapping is written. */
void nv_rs_hmm_lock(void);
void nv_rs_hmm_unlock(void);

/* The page hmm_range_fault returned may be written through (HMM_PFN_WRITE). */
bool nv_rs_hmm_pfn_writable(u64 hmm_pfn);
void nv_rs_hmm_pfn_get(u64 hmm_pfn);
void nv_rs_hmm_pfn_put(u64 hmm_pfn);

/* The GPU's DMA address of the page behind an HMM pfn, and its release. No page reference is taken: the mapping is
 * valid until the notifier's invalidation, which unmaps it (uvm_hmm.c: struct page pointers dropped there). */
u64 nv_rs_hmm_dma_map(u32 gpu_id, u64 hmm_pfn, void **dev_out);
void nv_rs_hmm_dma_unmap(void *dev, u64 dma);

#endif
