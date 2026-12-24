//! GA10x kernel-side memory for a GPU run by GSP-RM 580.178.04.
//!
//! With GSP-RM, NVIDIA's kernel side keeps client video memory, page tables and CPU mappings; GSP-RM keeps the
//! engines. This is that memory side (NVIDIA: `gpu_gspclient.c`, `kern_bus_gm107.c`, `kern_gmmu_tu102.c`; nouveau
//! `r535_bar_bar1_init`, `r535_mmu_vaspace_new`):
//!  - facts from `GET_GSP_STATIC_INFO`: the FB regions, GSP-RM's BAR1 / BAR2 root page directories, its internal
//!    client / device / subdevice, the GPU UUID, the engines exposed;
//!  - video memory reached through the BAR0 window (`NV_PBUS_BAR0_WINDOW` 0x1700, 1 MiB at BAR0 0x700000;
//!    `kbusSetBAR0WindowVidOffset_GM107` is still the GA102 path);
//!  - an allocator for kernel-side objects carved from the client heap (page tables, instance blocks, context
//!    buffers): 4 KiB pages, first fit in a bitmap, returned with their objects;
//!  - the BAR1 window: video memory 1:1 under GSP-RM's BAR1 root, 2 MiB pages (MMU format version 2: PDE =
//!    address >> 4 | aperture << 1, a 2 MiB PTE in the low half of a 16-byte PDE0 entry = address >> 4 | valid);
//!  - Hopper and later (`v3`): the window register moved (`NV_XAL_EP_BAR0_WINDOW`, `kbusSetBAR0WindowVidOffset_GH100`)
//!    and the tables are MMU format version 3, with one more directory level above (PDE4, `kgmmuFmtInitLevels_GH10X`);
//!  - TLB invalidates through `NV_VIRTUAL_FUNCTION_PRIV_MMU_INVALIDATE` (`kgmmuCommitTlbInvalidate_TU102`);
//!  - VA spaces whose page tables the kernel side owns, with GSP-RM's server-reserved range.
//!
//! Callers hold the RM API node's lock, or are the boot before the GPU is published.
use core::ffi::c_void;

use crate::ga10x_gsp::{Bytes, Regs, EINVAL, EIO, ENOMEM, ENOSPC, ETIMEDOUT};
use nv_rs_core::gpu::ga10x_gsp::{self as fw, VfTlbInvalidate};
use nv_rs_core::uvm::mmu_v3;

unsafe extern "C" {
    fn nv_rs_pci_is_removed(pci: *mut c_void) -> bool;
    fn nv_rs_pci_context_wc_flush();
    fn nv_rs_ga10x_bar0_fill32(pci: *mut c_void, offset: u64, value: u32, count: u32) -> i32;
    fn nv_rs_ga10x_bar0_write_vram_ptes(
        pci: *mut c_void,
        offset: u64,
        phys_start: u64,
        step_bytes: u64,
        flags: u64,
        count: u32,
    ) -> i32;
    fn nv_rs_ga10x_bar0_write_sysmem_ptes(
        pci: *mut c_void,
        offset: u64,
        dmas: *const u64,
        flags: u64,
        count: u32,
    ) -> i32;
    fn nv_rs_pci_bar1_map(pci: *mut c_void, offset: u64, bytes: u64) -> i32;
    fn nv_rs_pci_bar1_unmap(pci: *mut c_void);
    fn nv_rs_pci_bar1_read32(pci: *mut c_void, offset: u64, value: *mut u32) -> i32;
    fn nv_rs_pci_bar1_write32(pci: *mut c_void, offset: u64, value: u32) -> i32;
    fn nv_rs_pci_bar1_zero(pci: *mut c_void, offset: u64, bytes: u64) -> i32;
    fn nv_rs_pci_bar1_wc_map(pci: *mut c_void, offset: u64, bytes: u64) -> i32;
    fn nv_rs_pci_bar1_wc_unmap(pci: *mut c_void);
    fn nv_rs_pci_bar1_wc_read64(pci: *mut c_void, rel_off: u64, value: *mut u64) -> i32;
    fn nv_rs_pci_bar1_wc_write64(pci: *mut c_void, rel_off: u64, value: u64) -> i32;
    fn nv_rs_pci_bar1_wc_write64_batch(
        pci: *mut c_void,
        rel_off: u64,
        vals: *const u64,
        count: u32,
    ) -> i32;
    fn nv_rs_pci_bar1_wc_zero64_batch(pci: *mut c_void, rel_off: u64, count: u32) -> i32;
    fn nv_rs_pci_bar1_wc_write_words(
        pci: *mut c_void,
        rel_off: u64,
        words: *const u32,
        count: u32,
    ) -> i32;
    fn nv_rs_pci_bar1_wc_fill32(pci: *mut c_void, rel_off: u64, value: u32, count: u32) -> i32;
    fn nv_rs_pci_bar1_wc_write_vram_ptes(
        pci: *mut c_void,
        rel_off: u64,
        phys_start: u64,
        step_bytes: u64,
        flags: u64,
        count: u32,
    ) -> i32;
    fn nv_rs_pci_bar1_wc_write_sysmem_ptes(
        pci: *mut c_void,
        rel_off: u64,
        dmas: *const u64,
        flags: u64,
        count: u32,
    ) -> i32;
}

const PBUS_BAR0_WINDOW: u32 = 0x1700;
/// The same window from Hopper on; video memory only, so without a target field.
const XAL_EP_BAR0_WINDOW: u32 = 0x10_fd40;
const PRAMIN: u32 = 0x70_0000;
/// The page of `NV_VIRTUAL_FUNCTION_DOORBELL` (0x30090). Reached as coherent system memory of kind SMSKED_MESSAGE.
const VF_DOORBELL_PAGE: u64 = 0x3_0000;
const BAR1_DOORBELL_BYTES: u64 = 0x1_0000;

/// Queried boot footprints passed to [`Ga10xMem::init`] to size and place the internal VRAM pool.
pub(crate) struct PoolFootprint {
    pub gr_global_bytes: u64,
    pub gr_global_max_align: u64,
    pub gr_ctx_bytes: u64,
    pub has_display: bool,
}
/// `SPLIT_VAS_SERVER_RM_MANAGED_VA_START` / `_SIZE`: GSP-RM's range in a kernel-managed VA space.
pub(crate) const SPLIT_VAS_START: u64 = 0x1_0000_0000;
pub(crate) const SPLIT_VAS_SIZE: u64 = 0x2000_0000;

/// MMU v2 PDE to video memory: address 53:8 = pa >> 12 (pa >> 4), aperture 2:1 = 1.
pub(crate) const fn pde_vid(pa: u64) -> u64 {
    (pa >> 4) | 0x2
}

/// MMU v2 sparse PDE (PD3/PD2/PD1) and PD0 `DUAL_PDE` low qword (`kgmmuFmtFamiliesInit_GM200`
/// 0x290490..0x290624): `APERTURE = INVALID (0)`, `VOL = TRUE (1 << 3)`.
pub(crate) const SPARSE_PDE: u64 = 0x8;

/// MMU v2 sparse PTE (`make_sparse_pte_pascal` / `NV_MMU_VER2_PTE`): `VALID = FALSE (0)`,
/// `VOL = TRUE (1 << 3)`. Reads return 0 and writes are silently dropped without MMU fault.
pub(crate) const SPARSE_PTE: u64 = 0x8;

/// CPU-side list of every 4 KiB page-table / page-directory page allocated from [`Ga10xMem`] for
/// one kernel-managed VA space `root` (including `root` itself).
///
/// Matches NVIDIA `580.178.04` OGKM page-table ownership and teardown (`mmu_walk.c:1107-1285`,
/// `mmu_walk.c:205,1556-1590`, `gmmu_walk.c:107,554`, `gpu_vaspace.c:911,1238-1271,5197-5221`):
/// `_mmuWalkLevelInstAcquire` tracks each allocated table in host RAM (`pLevel->pInstances`), and
/// `gvaspaceDestruct_IMPL -> _gvaspaceGpuStateDestruct -> _gvaspaceForceFreePageLevelInstances ->
/// mmuWalkLevelInstancesForceFree -> _mmuWalkLevelInstRelease -> _gmmuWalkCBLevelFree` (followed
/// by `mmuWalkDestroy` at `mmu_walk.c:130-143`) frees every GPU page-table backing directly from
/// host RAM with zero PCIe BAR1/BAR0 reads. `620.73.04` is identical across `mmu_walk.c` (adding
/// only `mmuWalk{Get,Set}TraceInfo*` helpers) and `_gvaspaceForceFreePageLevelInstances`; `580.178.04`
/// additionally retains UVM root mirroring (`_mirrorLevel`/`pMirroredRoot` in `gmmu_walk.c:66-76,
/// 563-573`), which `620.73.04` removed and single-root [`Ga10xMem`] does not instantiate.
///
/// OOM parity: matching `580.178.04` `_mmuWalkLevelInstAcquire` / `_mmuWalkLevelInstRelease`,
/// host-heap OOM while registering a VAS (`vas_server_pdes`) or recording a newly allocated table
/// (`record_vas_page` / `alloc_vas_page` / `demote_2m_to_64k`) fails the operation with `ENOMEM`
/// and immediately unwinds the newly allocated GPU table page(s) before they are linked into any
/// parent PDE, preserving the existing tracked VAS intact with zero leaked pages. A new table for a
/// root without a list is refused and unwound the same way (`record_vas_page`).
struct VasPageList {
    root: u64,
    pages: crate::kernel_vec::KernelVec<u64>,
}

impl VasPageList {
    fn clear_and_deactivate(&mut self) {
        self.pages.clear_and_free();
        self.root = 0;
    }
}

#[cfg(test)]
std::thread_local! {
    static TEST_RD64_CALLS: core::cell::Cell<u64> = const { core::cell::Cell::new(0) };
    static TEST_FREE_CALLS: core::cell::Cell<u64> = const { core::cell::Cell::new(0) };
    static TEST_DOUBLE_FREE_CALLS: core::cell::Cell<u64> = const { core::cell::Cell::new(0) };
}

#[cfg(test)]
pub(crate) fn test_reset_pt_counters() {
    TEST_RD64_CALLS.with(|c| c.set(0));
    TEST_FREE_CALLS.with(|c| c.set(0));
    TEST_DOUBLE_FREE_CALLS.with(|c| c.set(0));
}

#[cfg(test)]
pub(crate) fn test_rd64_calls() -> u64 {
    TEST_RD64_CALLS.with(|c| c.get())
}

#[cfg(test)]
pub(crate) fn test_free_calls() -> u64 {
    TEST_FREE_CALLS.with(|c| c.get())
}

#[cfg(test)]
pub(crate) fn test_double_free_calls() -> u64 {
    TEST_DOUBLE_FREE_CALLS.with(|c| c.get())
}

/// Coherent system-memory pool backing `Ga10xMem` on `ZERO_FB` Blackwell SoC GPUs
/// (`GB10B`/`GB20B`/`GB20C`) where dedicated VRAM and BAR1 are absent (`<= 64 MiB` DMA cap).
pub(crate) const ZERO_FB_INTERNAL_POOL_BYTES: u64 = 32 << 20;

/// The memory side of one GA10x GPU. Valid all-zero.
pub(crate) struct Ga10xMem {
    pub regs: Regs,
    /// Hopper and later: MMU format version 3 (`MmuFormat::Ver3`).
    pub v3: bool,
    /// Integrated `ZERO_FB` Blackwell SoC (`GB10B`/`GB20B`/`GB20C`, `fb_length == 0`):
    /// kernel-side allocations and page tables reside in coherent system memory (`sys_pool`)
    /// instead of local VRAM / BAR0 PRAMIN / BAR1.
    pub zero_fb: bool,
    /// Per-chip sysmembar flush transport (stock 580.178.04 `kbusSendSysmembarSingle`).
    pub flush_mode: fw::SysmembarFlush,
    /// Per-chip BAR1 TLB invalidate mode (`AllPdbs = 0` is valid all-zero).
    pub bar1_invalidate: fw::Bar1Invalidate,
    pub info: fw::StaticInfo,
    pub bar1_phys: u64,
    pub bar1_size: u64,
    /// User video memory nvdriver's allocator hands out: `[client_base, client_last]`.
    pub client_base: u64,
    pub client_last: u64,
    /// Effective `vram_limit_mb` / `vram_limit_mb_map` ceiling in bytes (0 = uncapped).
    pub vram_limit_bytes: u64,
    pub int_floor: u64,
    pub int_top: u64,
    /// The user register access map GSP-RM reports, which the stock CPU-RM's reserved heap includes
    /// (`Ga10xGpu::user_register_access_map`); 0 before the query or when GSP-RM reports none.
    pub access_map: u64,
    pub pma_extra_context: u64,
    /// The GPU's display is not fused off, so the stock CPU-RM has a KernelDisplay and its reserved memory holds
    /// display instance memory (`fb_heap_gmc::cpu_rm_reserved`).
    pub has_display: bool,
    /// Turing on the 580 GSP-RM path: the stock CPU-RM's total memory is not the client heap extent but its
    /// `memmgrCalcReservedFbSpaceHal_GM107` reservation off the GSP-RM heap (`fb_heap_gmc::turing_total_from_usable`).
    pub turing_580_total: bool,
    map: *mut u64,
    pub int_used: u64,
    pub int_peak: u64,
    int_pages: usize,
    /// Coherent sysmem backing `[int_floor, int_top)` when `zero_fb` is true; allocated from
    /// `Ga10xGpu::sys` and freed only after `gsp.fini()` confirms GSP-RM has stopped.
    sys_pool: crate::ga10x_gsp::DmaBuf,
    sys_cpu: *mut u8,
    sys_bytes: u64,
    /// VRAM [0, bar1_mapped) is at BAR1 [0, bar1_mapped).
    pub bar1_mapped: u64,
    /// True when `[pt_wc_floor, int_top)` is write-combining mapped through BAR1 (`nv_rs_pci_bar1_wc_*`).
    pt_wc: bool,
    /// `int_floor`, or higher when only the top of the area is mapped (`fw::BAR1_PT_WINDOW`).
    pt_wc_floor: u64,
    /// Where the doorbell page is in BAR1 (MMU format version 3), 0 = nowhere.
    pub bar1_doorbell: u64,
    /// A TU10x / TU11x, GA100, Ada or GB20x GPU: its engines are exposed by NVIDIA's rule (`gsp_split_turing`), not by the
    /// RTX 3090's answers.
    pub ce_class_db: bool,
    /// SEC2 is an exposed engine: the static 580 class database of the board has a SEC2 class (AD106M [O]), set
    /// in `class_list_580_boot`. False on Turing, GB20x and the 615/GMC path (no evidence there).
    pub sec2_class: bool,
    /// Turing: `NV2080_CTRL_CE_UPDATE_CLASS_DB_PARAMS.stubbedCeMask` (bit i: COPYi has no physical engine), with
    /// the copy engines GSP-RM gave no runlist added.
    pub ce_stubbed: u32,
    /// Direct-mapped CPU-side cache of `(root, va >> 29, pd0_pa)` avoiding 3 BAR1 WC reads
    /// (`PD3 -> PD2 -> PD1`) on repeated maps/unmaps in the same 512 MiB region.
    pd0_cache: [(u64, u64, u64); 64],
    /// Per-VAS CPU-side table tracking (`root != 0` active slots). Valid all-zero.
    vas_pages: crate::kernel_vec::KernelVec<VasPageList>,
    /// Which `init` of any GPU this allocator is (never 0): a table it handed out goes back only to it.
    pub generation: u32,
}

/// The last [`Ga10xMem::generation`] handed out.
static GENERATION: core::sync::atomic::AtomicU32 = core::sync::atomic::AtomicU32::new(0);

/// [`Ga10xMem::pt_window`]: the kernel-side area, or its top, through the BAR1 write-combined window, written without the
/// allocator. Valid until that allocator's [`Ga10xMem::fini`] unmaps it; a UVM page tree drops its copy before then,
/// under the UVM lock it writes under (`uvm_node::nv_rs_uvm_vid_area_lost`).
#[derive(Clone, Copy)]
pub(crate) struct PtWindow {
    pci: *mut c_void,
    floor: u64,
    top: u64,
}

impl PtWindow {
    #[inline]
    fn check_range(&self, fb: u64, count: u32) -> Option<u64> {
        let bytes = u64::from(count).checked_mul(8)?;
        if (fb & 7) != 0 || fb < self.floor || !fb.checked_add(bytes).is_some_and(|e| e <= self.top)
        {
            return None;
        }
        Some(fb - self.floor)
    }

    /// One 8-byte entry at FB address `fb`; false: not written (`fb` unaligned or outside the area, or the write
    /// failed).
    pub fn wr64(&self, fb: u64, v: u64) -> bool {
        let Some(rel) = self.check_range(fb, 1) else {
            return false;
        };
        // SAFETY: `self.pci` is a live `nv_rs_pci` handle whose BAR1 WC window stays mapped until
        // `Ga10xMem::fini` drops all `PtWindow` copies under the UVM lock; `check_range` verified
        // `rel` is 8-byte aligned and `[rel, rel + 8)` lies within `[0, top - floor)`.
        unsafe { nv_rs_pci_bar1_wc_write64(self.pci, rel, v) == 0 }
    }

    /// Contiguous 64-bit non-tearing PTE writes starting at `fb` with a single trailing WC flush.
    pub fn wr64_batch(&self, fb: u64, vals: &[u64]) -> bool {
        if vals.is_empty() {
            return true;
        }
        let Ok(count) = u32::try_from(vals.len()) else {
            return false;
        };
        let Some(rel) = self.check_range(fb, count) else {
            return false;
        };
        // SAFETY: `self.pci` is a live `nv_rs_pci` handle whose BAR1 WC window stays mapped until
        // `Ga10xMem::fini` drops all `PtWindow` copies under the UVM lock; `check_range` verified
        // `rel` is 8-byte aligned and `[rel, rel + count * 8)` lies within `[0, top - floor)`;
        // `vals` is a valid aligned slice of `count` `u64`s readable for the synchronous C call.
        unsafe { nv_rs_pci_bar1_wc_write64_batch(self.pci, rel, vals.as_ptr(), count) == 0 }
    }

    /// Contiguous 64-bit non-tearing PTE clears starting at `fb` with a single trailing WC flush.
    pub fn zero64_batch(&self, fb: u64, count: u32) -> bool {
        if count == 0 {
            return true;
        }
        let Some(rel) = self.check_range(fb, count) else {
            return false;
        };
        // SAFETY: `self.pci` is a live `nv_rs_pci` handle whose BAR1 WC window stays mapped until
        // `Ga10xMem::fini` drops all `PtWindow` copies under the UVM lock; `check_range` verified
        // `rel` is 8-byte aligned and `[rel, rel + count * 8)` lies within `[0, top - floor)`.
        unsafe { nv_rs_pci_bar1_wc_zero64_batch(self.pci, rel, count) == 0 }
    }

    /// One 8-byte entry at FB address `fb`, through the same BAR1 window as [`Self::wr64`]. `None`: `fb` is
    /// unaligned or outside the area, or the read failed. A failed read is not a zero entry.
    pub fn rd64(&self, fb: u64) -> Option<u64> {
        let rel = self.check_range(fb, 1)?;
        let mut v = 0u64;
        // SAFETY: `self.pci` is a live `nv_rs_pci` handle whose BAR1 WC window stays mapped until
        // `Ga10xMem::fini` drops all `PtWindow` copies under the UVM lock; `check_range` verified
        // `rel` is 8-byte aligned and `[rel, rel + 8)` lies within `[0, top - floor)`; `&mut v` is
        // a valid, uniquely borrowed `u64` out-parameter for the synchronous C call.
        if unsafe { nv_rs_pci_bar1_wc_read64(self.pci, rel, &mut v) } == 0 {
            Some(v)
        } else {
            None
        }
    }
}

/// The GPU behind `pci` is removed or its DMA was revoked (lost during a suspend, AER); null counts as removed.
///
/// # Safety
/// `pci` is null or a live PCI adapter handle.
pub(crate) unsafe fn pci_gone(pci: *mut c_void) -> bool {
    // SAFETY: the caller's contract; both accept null
    unsafe { nv_rs_pci_is_removed(pci) || crate::pci::nv_rs_pci_is_suspend_dma_revoked(pci) }
}

impl Ga10xMem {
    /// The stock CPU-RM's `HEAP_SIZE` (CUDA's total memory); 0 when no modeled region table is available.
    /// On the 580 Turing path the region table is not decoded: derive the total from the static-info heap
    /// range and the Turing reserved heap (`fb_heap_gmc::turing_total_from_usable`).
    pub fn pma_total(&self) -> u64 {
        let reserved = nv_rs_core::gpu::fb_heap_gmc::cpu_rm_reserved(self.has_display, self.v3);
        let pma = self
            .info
            .pma
            .total(self.access_map, reserved, self.pma_extra_context);
        if pma != 0 {
            return pma;
        }
        if self.turing_580_total && self.info.heap_limit >= self.info.heap_base {
            let usable = self.info.heap_limit - self.info.heap_base + 1;
            return nv_rs_core::gpu::fb_heap_gmc::turing_total_from_usable(
                usable,
                self.has_display,
            );
        }
        0
    }

    /// Shrinks the client heap to the stock CPU-RM's total when that is smaller (580 Turing): the stock reserved heap
    /// is not client memory, so `HEAP_FREE` and the allocator's capacity match stock instead of exceeding `HEAP_SIZE`.
    pub fn cap_client_to_stock_total(&mut self) {
        let total = self.pma_total();
        self.client_last = nv_rs_core::gpu::fb_heap_gmc::cap_client_extent(
            self.client_base,
            self.client_last,
            total,
        );
    }

    fn clear_vas_pages(&mut self) {
        for entry in self.vas_pages.iter_mut() {
            entry.clear_and_deactivate();
        }
        self.vas_pages.clear_and_free();
    }

    #[inline(never)]
    fn register_vas_pages(&mut self, root: u64, initial: &[u64]) -> Result<(), i32> {
        // Root 0 marks a free slot.
        if root == 0 || self.vas_pages.iter().any(|entry| entry.root == root) {
            return Err(EINVAL);
        }
        let mut pages = crate::kernel_vec::KernelVec::new();
        if !pages.reserve(initial.len()) {
            return Err(ENOMEM);
        }
        for &p in initial {
            if pages.push(p).is_none() {
                pages.clear_and_free();
                return Err(ENOMEM);
            }
        }
        for entry in self.vas_pages.iter_mut() {
            if entry.root == 0 {
                entry.root = root;
                entry.pages = pages;
                return Ok(());
            }
        }
        if !self.vas_pages.reserve_one() {
            pages.clear_and_free();
            return Err(ENOMEM);
        }
        if self.vas_pages.push(VasPageList { root, pages }).is_none() {
            return Err(ENOMEM);
        }
        Ok(())
    }

    #[cfg(test)]
    fn test_configure_pool(
        &mut self,
        floor: u64,
        pages: usize,
        map: *mut u64,
        ram: *mut u8,
        reset_state: bool,
    ) {
        if reset_state {
            self.clear_vas_pages();
            self.pd0_cache = [(0, 0, 0); 64];
            self.int_used = 0;
            self.int_peak = 0;
            self.zero_fb = !ram.is_null();
            self.sys_cpu = ram;
            self.sys_bytes = if ram.is_null() {
                0
            } else {
                (pages as u64) * 0x1000
            };
        }
        self.int_floor = floor;
        self.int_top = floor + (pages as u64) * 0x1000;
        self.int_pages = pages;
        self.map = map;
    }

    #[cfg(test)]
    pub(crate) fn test_set_pool(&mut self, floor: u64, pages: usize, map: *mut u64) {
        self.test_configure_pool(floor, pages, map, core::ptr::null_mut(), map.is_null());
    }

    #[cfg(test)]
    pub(crate) fn test_set_ram_backing(
        &mut self,
        floor: u64,
        pages: usize,
        map: *mut u64,
        ram: *mut u8,
        v3: bool,
    ) {
        self.v3 = v3;
        self.test_configure_pool(floor, pages, map, ram, true);
    }

    /// A copy of the allocation bitmap. A test reads it through this, not through the buffer behind the pool's raw
    /// pointer.
    #[cfg(test)]
    pub(crate) fn test_pool_bitmap(&self) -> std::vec::Vec<u64> {
        // SAFETY: a test pool's map has a word per 64 pages and stays allocated until the pool is reset
        // (`test_configure_pool`).
        (0..self.int_pages / 64).map(|i| unsafe { *self.map.add(i) }).collect()
    }

    #[cfg(test)]
    pub(crate) fn test_vas_pages_len(&self) -> usize {
        self.vas_pages.len()
    }

    #[cfg(test)]
    pub(crate) fn test_register_vas_pages(&mut self, root: u64, pages: &[u64]) -> Result<(), i32> {
        self.register_vas_pages(root, pages)
    }

    #[cfg(test)]
    pub(crate) fn test_tracked_vas_count(&self) -> usize {
        self.vas_pages.iter().filter(|e| e.root != 0).count()
    }

    #[cfg(test)]
    pub(crate) fn test_vas_page_count(&self, root: u64) -> Option<usize> {
        self.vas_pages
            .iter()
            .find(|e| e.root == root)
            .map(|e| e.pages.len())
    }

    #[cfg(test)]
    pub(crate) fn test_vas_page_cap(&self, root: u64) -> Option<usize> {
        self.vas_pages
            .iter()
            .find(|e| e.root == root)
            .map(|e| e.pages.cap())
    }

    #[cfg(test)]
    pub(crate) fn test_find_pd0(&self, root: u64, va: u64) -> Option<u64> {
        self.find_pd0(root, va)
    }

    #[inline(never)]
    pub fn init(
        &mut self,
        pci: *mut c_void,
        info: fw::StaticInfo,
        bar1_phys: u64,
        bar1_size: u64,
        v3: bool,
        pool: &PoolFootprint,
    ) -> Result<(), i32> {
        self.regs = Regs(pci);
        self.v3 = v3;
        self.has_display = pool.has_display;
        self.info = info;
        self.bar1_phys = bar1_phys;
        self.bar1_size = bar1_size;
        let (bar1_usable, bar1_pt_bytes) =
            fw::bar1_usable_and_pt_bytes(bar1_size, info.fb_length, v3).unwrap_or((0, 0));
        let limit_mb = crate::adapter_start::effective_vram_limit_mb(pci);
        let Some(plan) = fw::plan_internal_vram_split(fw::InternalVramSpec {
            heap_base: info.heap_base,
            heap_limit: info.heap_limit,
            bar1_usable,
            vram_limit_mb: limit_mb,
            gr_global_bytes: pool.gr_global_bytes,
            gr_global_max_align: pool.gr_global_max_align,
            gr_ctx_bytes: pool.gr_ctx_bytes,
            bar1_pt_bytes,
            has_display: pool.has_display,
        }) else {
            return Err(ENOSPC);
        };
        self.int_pages = (plan.internal_bytes >> 12) as usize;
        self.int_floor = plan.int_floor;
        self.int_top = plan.int_top;
        self.client_base = plan.client_base;
        self.client_last = plan.client_last;
        self.vram_limit_bytes =
            nv_rs_core::mmu::vram::effective_vram_limit_bytes(info.fb_length, limit_mb);
        let p = crate::ga10x_gsp::alloc_zeroed(self.int_pages / 8).cast::<u64>();
        if p.is_null() {
            return Err(ENOMEM);
        }
        self.map = p;
        self.generation = GENERATION.fetch_add(1, core::sync::atomic::Ordering::Relaxed).wrapping_add(1).max(1);
        Ok(())
    }

    /// Initializes `Ga10xMem` for an integrated `ZERO_FB` Blackwell SoC (`GB10B`/`GB20B`/`GB20C`,
    /// `fb_length == 0`) using a coherent system-memory pool from `sys` without touching BAR1.
    #[inline(never)]
    pub fn init_zero_fb(
        &mut self,
        pci: *mut c_void,
        info: fw::StaticInfo,
        v3: bool,
        has_display: bool,
        sys: &mut crate::ga10x_objects::SysPool,
    ) -> Result<(), i32> {
        self.init_zero_fb_sized(pci, info, v3, has_display, sys, ZERO_FB_INTERNAL_POOL_BYTES)
    }

    #[inline(never)]
    pub(crate) fn init_zero_fb_sized(
        &mut self,
        pci: *mut c_void,
        info: fw::StaticInfo,
        v3: bool,
        has_display: bool,
        sys: &mut crate::ga10x_objects::SysPool,
        pool_bytes: u64,
    ) -> Result<(), i32> {
        let aligned = fw::align_up(pool_bytes, 0x1000);
        if aligned < 0x1000 || (aligned & 0xfff) != 0 {
            return Err(EINVAL);
        }
        sys.alloc_dma_buf(&mut self.sys_pool, aligned)?;
        let (cpu_ptr, cpu_bytes) = match unsafe {
            sys.dma()
                .shared_cpu_ptr(&self.sys_pool.backing, &self.sys_pool.mapping)
        } {
            Ok(v) => v,
            Err(e) => {
                sys.free_dma_buf(&mut self.sys_pool);
                return Err(e.0);
            }
        };
        if (cpu_bytes as u64) < aligned {
            sys.free_dma_buf(&mut self.sys_pool);
            return Err(EIO);
        }
        let int_pages = (aligned >> 12) as usize;
        let map_bytes = int_pages.div_ceil(64) * 8;
        let p = crate::ga10x_gsp::alloc_zeroed(map_bytes).cast::<u64>();
        if p.is_null() {
            sys.free_dma_buf(&mut self.sys_pool);
            return Err(ENOMEM);
        }
        let floor = self.sys_pool.addr();
        let Some(top) = floor.checked_add(aligned) else {
            crate::ga10x_gsp::free(p.cast());
            sys.free_dma_buf(&mut self.sys_pool);
            return Err(EINVAL);
        };
        self.regs = Regs(pci);
        self.v3 = v3;
        self.zero_fb = true;
        self.has_display = has_display;
        self.info = info;
        self.bar1_phys = 0;
        self.bar1_size = 0;
        self.bar1_mapped = 0;
        self.bar1_doorbell = 0;
        self.pt_wc = false;
        self.int_pages = int_pages;
        self.int_floor = floor;
        self.int_top = top;
        // Inclusive empty range (`client_base > client_last`): FB-info reports 0 bytes,
        // `start_client_heap_scrub` skips cleanly, and VRAM-only modeset allocations fail `-ENOMEM`.
        self.client_base = 1;
        self.client_last = 0;
        self.vram_limit_bytes = 0;
        self.sys_cpu = cpu_ptr;
        self.sys_bytes = cpu_bytes as u64;
        self.map = p;
        self.generation = GENERATION
            .fetch_add(1, core::sync::atomic::Ordering::Relaxed)
            .wrapping_add(1)
            .max(1);
        Ok(())
    }

    /// Releases the coherent `ZERO_FB` internal pool after `gsp.fini()` confirms GSP-RM and
    /// falcons have stopped (matching `CeScrubber::free_ring_after_gsp_stop`).
    #[inline(never)]
    pub fn free_sys_pool_after_gsp_stop(&mut self, sys: &mut crate::ga10x_objects::SysPool) {
        self.sys_cpu = core::ptr::null_mut();
        self.sys_bytes = 0;
        if self.sys_pool.live {
            sys.free_dma_buf(&mut self.sys_pool);
        }
    }

    pub fn fini(&mut self) {
        self.clear_vas_pages();
        for entry in &mut self.pd0_cache {
            *entry = core::hint::black_box((0, 0, 0));
        }
        self.sys_cpu = core::ptr::null_mut();
        self.sys_bytes = 0;
        if self.pt_wc {
            unsafe { nv_rs_pci_bar1_wc_unmap(self.regs.0) };
            self.pt_wc = false;
        }
        if !self.map.is_null() {
            crate::ga10x_gsp::note(
                self.regs.0,
                b"kernel-side video memory: peak, in use at teardown, reserved\0",
                self.int_peak,
                self.int_used,
                (self.int_pages as u64) << 12,
                0,
            );
            crate::ga10x_gsp::free(self.map.cast());
            self.map = core::ptr::null_mut();
        }
    }

    #[inline(always)]
    fn sys_pool_ptr(&self, addr: u64, bytes: u64) -> Option<*mut u8> {
        if !self.zero_fb || self.sys_cpu.is_null() || addr < self.int_floor {
            return None;
        }
        let rel = addr - self.int_floor;
        let end = rel.checked_add(bytes)?;
        if end <= self.sys_bytes && addr.checked_add(bytes).is_some_and(|e| e <= self.int_top) {
            Some(unsafe { self.sys_cpu.add(rel as usize) })
        } else {
            None
        }
    }

    #[inline(always)]
    fn pt_wc_off(&self, fb: u64, bytes: u64) -> Option<u64> {
        if self.pt_wc
            && fb >= self.pt_wc_floor
            && fb.checked_add(bytes).is_some_and(|end| end <= self.int_top)
        {
            Some(fb - self.pt_wc_floor)
        } else {
            None
        }
    }

    // ---- video memory through the BAR0 window ----

    /// Points the 1 MiB window at `fb` (64 KiB steps), propagating BAR0 access errors; returns the BAR0 offset of `fb`.
    fn try_window(&self, fb: u64) -> Result<u32, i32> {
        let want = (fb >> 16) as u32; // TARGET (25:24) 0: video memory
        let reg = if self.v3 {
            XAL_EP_BAR0_WINDOW
        } else {
            PBUS_BAR0_WINDOW
        };
        if self.regs.try_rd(reg)? != want {
            self.regs.try_wr(reg, want)?;
            let _ = self.regs.try_rd(reg)?;
        }
        Ok(PRAMIN + (fb & 0xffff) as u32)
    }

    /// Points the 1 MiB window at `fb` (64 KiB steps); returns the BAR0 offset of `fb`.
    fn window(&self, fb: u64) -> u32 {
        self.try_window(fb)
            .unwrap_or(PRAMIN + (fb & 0xffff) as u32)
    }

    pub fn rd32(&self, fb: u64) -> u32 {
        if self.zero_fb {
            return self
                .sys_pool_ptr(fb, 4)
                .filter(|_| (fb & 3) == 0)
                .map_or(0, |p| unsafe { core::ptr::read_volatile(p.cast::<u32>()) });
        }
        let a = self.window(fb);
        self.regs.rd(a)
    }

    pub fn try_rd32(&self, fb: u64) -> Result<u32, i32> {
        if self.zero_fb {
            if (fb & 3) != 0 {
                return Err(EINVAL);
            }
            let p = self.sys_pool_ptr(fb, 4).ok_or(EINVAL)?;
            return Ok(unsafe { core::ptr::read_volatile(p.cast::<u32>()) });
        }
        let a = self.try_window(fb)?;
        self.regs.try_rd(a)
    }

    pub fn wr32(&self, fb: u64, v: u32) {
        if self.zero_fb {
            if (fb & 3) == 0
                && let Some(p) = self.sys_pool_ptr(fb, 4)
            {
                unsafe { core::ptr::write_volatile(p.cast::<u32>(), v) };
            }
            return;
        }
        let a = self.window(fb);
        self.regs.wr(a, v);
    }

    pub fn try_wr32(&self, fb: u64, v: u32) -> Result<(), i32> {
        if self.zero_fb {
            if (fb & 3) != 0 {
                return Err(EINVAL);
            }
            let p = self.sys_pool_ptr(fb, 4).ok_or(EINVAL)?;
            unsafe { core::ptr::write_volatile(p.cast::<u32>(), v) };
            return Ok(());
        }
        let a = self.try_window(fb)?;
        self.regs.try_wr(a, v)
    }

    /// Writes `words` sequentially within a single 64 KiB BAR0 window (or via BAR1 WC / coherent sysmem pool).
    pub fn wr32_words(&self, fb: u64, words: &[u32]) {
        if words.is_empty() {
            return;
        }
        if self.zero_fb {
            if (fb & 3) == 0
                && let Some(p) = self.sys_pool_ptr(fb, (words.len() as u64) * 4)
            {
                let dst = p.cast::<u32>();
                for (i, &w) in words.iter().enumerate() {
                    unsafe { core::ptr::write_volatile(dst.add(i), w) };
                }
            }
            return;
        }
        if let Some(rel) = self.pt_wc_off(fb, (words.len() as u64) * 4) {
            if unsafe {
                nv_rs_pci_bar1_wc_write_words(self.regs.0, rel, words.as_ptr(), words.len() as u32)
            } == 0
            {
                return;
            }
        }
        let a = self.window(fb);
        for (i, &w) in words.iter().enumerate() {
            self.regs.wr(a + (i as u32) * 4, w);
        }
    }

    /// Drains any posted BAR1 WC page-table writes (matching `kbusFlushSingle_GV100` BAR1 readback)
    /// or orders CPU stores to the coherent `ZERO_FB` system-memory pool before MMIO flushes.
    pub fn drain_bar1_wc(&self) {
        if self.zero_fb {
            // Match the ARM64 DMA adapter's full-system mb() before MMIO.
            #[cfg(target_arch = "aarch64")]
            // SAFETY: DSB SY is a barrier with no operands or stack access.
            unsafe {
                core::arch::asm!("dsb sy", options(nostack, preserves_flags));
            }
            #[cfg(not(target_arch = "aarch64"))]
            core::sync::atomic::fence(core::sync::atomic::Ordering::SeqCst);
            return;
        }
        if self.pt_wc {
            let mut dummy = 0u64;
            let _ = unsafe { nv_rs_pci_bar1_wc_read64(self.regs.0, 0, &mut dummy) };
        }
    }

    /// Drains any posted BAR1 WC page-table writes and pulses the direct-MMIO sysmembar flush
    /// (`NV_XAL_EP_ZB_UFLUSH_FB_FLUSH` `0x10f800`/`0x10f804` for [`fw::SysmembarFlush::XalUflush`]
    /// or `NV_UFLUSH_FB_FLUSH` `0x70000` for [`fw::SysmembarFlush::LegacyUflush`]). Chips that
    /// require GSP control `0x2080_0a70` ([`fw::SysmembarFlush::GspControl`], GH100/GB100/GB102)
    /// must call [`crate::ga10x::Ga10x::fb_flush`] and fail closed here with `EOPNOTSUPP`.
    pub fn fb_flush(&self) -> Result<(), i32> {
        self.drain_bar1_wc();
        let ok = match self.flush_mode {
            fw::SysmembarFlush::XalUflush => {
                let start = self.regs.rd(fw::XAL_UFLUSH_FB_FLUSH);
                fw::xal_fb_flush_wait(
                    start,
                    || self.regs.rd(fw::XAL_UFLUSH_FB_FLUSH_COMPLETED),
                    crate::ga10x_gsp::now_ns,
                    || crate::ga10x_gsp::busy_us(1),
                )
            }
            fw::SysmembarFlush::LegacyUflush => {
                self.regs.wr(fw::UFLUSH_FB_FLUSH, 1);
                fw::fb_flush_wait(
                    || self.regs.rd(fw::UFLUSH_FB_FLUSH),
                    crate::ga10x_gsp::now_ns,
                    || crate::ga10x_gsp::busy_us(1),
                )
            }
            fw::SysmembarFlush::GspControl => return Err(-95), // -EOPNOTSUPP
        };
        if ok { Ok(()) } else { Err(ETIMEDOUT) }
    }

    pub fn rd64(&self, fb: u64) -> u64 {
        #[cfg(test)]
        TEST_RD64_CALLS.with(|c| c.set(c.get().saturating_add(1)));
        if self.zero_fb {
            if let Some(p) = self.sys_pool_ptr(fb, 8) {
                if (fb & 7) == 0 {
                    return unsafe { core::ptr::read_volatile(p.cast::<u64>()) };
                } else if (fb & 3) == 0 {
                    let lo = unsafe { core::ptr::read_volatile(p.cast::<u32>()) };
                    let hi = unsafe { core::ptr::read_volatile(p.cast::<u32>().add(1)) };
                    return u64::from(lo) | (u64::from(hi) << 32);
                }
            }
            return 0;
        }
        if (fb & 7) == 0 {
            if let Some(rel) = self.pt_wc_off(fb, 8) {
                let mut v = 0u64;
                if unsafe { nv_rs_pci_bar1_wc_read64(self.regs.0, rel, &mut v) } == 0 {
                    return v;
                }
            }
        }
        let a = self.window(fb);
        u64::from(self.regs.rd(a)) | u64::from(self.regs.rd(a + 4)) << 32
    }

    /// The BAR1 write-combined window over `[pt_wc_floor, int_top)`; `None`: the area has none.
    pub fn pt_window(&self) -> Option<PtWindow> {
        self.pt_wc.then_some(PtWindow {
            pci: self.regs.0,
            floor: self.pt_wc_floor,
            top: self.int_top,
        })
    }

    pub fn wr64(&self, fb: u64, v: u64) {
        if self.zero_fb {
            if let Some(p) = self.sys_pool_ptr(fb, 8) {
                if (fb & 7) == 0 {
                    unsafe { core::ptr::write_volatile(p.cast::<u64>(), v) };
                } else if (fb & 3) == 0 {
                    unsafe {
                        core::ptr::write_volatile(p.cast::<u32>(), v as u32);
                        core::ptr::write_volatile(p.cast::<u32>().add(1), (v >> 32) as u32);
                    }
                }
            }
            return;
        }
        if self.pt_window().is_some_and(|w| w.wr64(fb, v)) {
            return;
        }
        let a = self.window(fb);
        self.regs.wr(a, v as u32);
        self.regs.wr(a + 4, (v >> 32) as u32);
    }

    /// True when the GPU's PCI lease is live and neither removed nor suspend-DMA-revoked,
    /// so BAR1/BAR0 page-table updates and TLB invalidations are safe to issue.
    pub fn bar1_hw_live(&self) -> bool {
        !self.regs.0.is_null() && !self.hw_gone()
    }

    /// The GPU is removed or its DMA was revoked (lost during a suspend, AER): no register or video memory access.
    pub fn hw_gone(&self) -> bool {
        // SAFETY: a non-null `self.regs.0` points to the live PCI adapter lease.
        !self.regs.0.is_null() && unsafe { pci_gone(self.regs.0) }
    }

    /// Checked 64-bit VRAM page-table read using `pt_wc` when mapped, else BAR0/PRAMIN;
    /// fails closed on PCI errors or half-all-ones (`0xffff_ffff`) bus-loss reads.
    pub fn try_rd64(&self, fb: u64) -> Result<u64, nv_rs_abi::NvStatus> {
        use nv_rs_core::rmapi::status;
        if (fb & 7) == 0
            && let Some(rel) = self.pt_wc_off(fb, 8)
        {
            let mut v = 0u64;
            // SAFETY: `rel` is 8-byte aligned and validated within the mapped BAR1 WC PT window by `pt_wc_off`.
            if unsafe { nv_rs_pci_bar1_wc_read64(self.regs.0, rel, &mut v) } != 0 {
                return Err(status::INVALID_STATE);
            }
            if (v as u32) == u32::MAX || ((v >> 32) as u32) == u32::MAX {
                return Err(status::INVALID_STATE);
            }
            return Ok(v);
        }
        let a = self.try_window(fb).map_err(|_| status::INVALID_STATE)?;
        let lo = self.regs.try_rd(a).map_err(|_| status::INVALID_STATE)?;
        let hi = self.regs.try_rd(a + 4).map_err(|_| status::INVALID_STATE)?;
        if lo == u32::MAX || hi == u32::MAX {
            return Err(status::INVALID_STATE);
        }
        Ok(u64::from(lo) | (u64::from(hi) << 32))
    }

    /// Checked 64-bit VRAM page-table write using single-store `pt_wc` when mapped, else
    /// BAR0/PRAMIN; returns `(status, may_have_stored)` on failure.
    pub fn try_wr64(&self, fb: u64, value: u64) -> Result<(), (nv_rs_abi::NvStatus, bool)> {
        use nv_rs_core::rmapi::status;
        if (fb & 7) == 0
            && let Some(rel) = self.pt_wc_off(fb, 8)
        {
            // SAFETY: `rel` is 8-byte aligned and validated within the mapped BAR1 WC PT window by `pt_wc_off`.
            return if unsafe { nv_rs_pci_bar1_wc_write64(self.regs.0, rel, value) } == 0 {
                Ok(())
            } else {
                Err((status::INVALID_STATE, false))
            };
        }
        let a = self
            .try_window(fb)
            .map_err(|_| (status::INVALID_STATE, false))?;
        self.regs
            .try_wr(a, value as u32)
            .map_err(|_| (status::INVALID_STATE, true))?;
        self.regs
            .try_wr(a + 4, (value >> 32) as u32)
            .map_err(|_| (status::INVALID_STATE, true))?;
        Ok(())
    }

    /// `bytes` (4-byte multiple) of `v` from `fb`.
    #[inline(never)]
    pub fn fill(&self, mut fb: u64, v: u32, mut bytes: u64) -> Result<(), i32> {
        if (fb & 3) != 0 || (bytes & 3) != 0 {
            return Err(EINVAL);
        }
        let end = fb.checked_add(bytes).ok_or(EINVAL)?;
        if self.zero_fb {
            if bytes == 0 {
                return Ok(());
            }
            let p = self.sys_pool_ptr(fb, bytes).ok_or(EINVAL)?;
            let dst = p.cast::<u32>();
            let count = (bytes / 4) as usize;
            for i in 0..count {
                unsafe { core::ptr::write_volatile(dst.add(i), v) };
            }
            return Ok(());
        }
        if bytes > 0 && ((end - 1) >> 16) > 0x00ff_ffff {
            return Err(EINVAL);
        }
        if bytes > 0 && bytes <= u64::from(u32::MAX) * 4 {
            if let Some(rel) = self.pt_wc_off(fb, bytes) {
                if unsafe { nv_rs_pci_bar1_wc_fill32(self.regs.0, rel, v, (bytes / 4) as u32) } == 0
                {
                    return Ok(());
                }
            }
        }
        while bytes > 0 {
            let a = self.window(fb);
            let n = bytes.min(0x10_0000 - (fb & 0xffff));
            let rc =
                unsafe { nv_rs_ga10x_bar0_fill32(self.regs.0, u64::from(a), v, (n / 4) as u32) };
            if rc != 0 {
                return Err(rc);
            }
            fb += n;
            bytes -= n;
        }
        Ok(())
    }

    #[inline(never)]
    fn write_vram_ptes(
        &self,
        pt: u64,
        start_idx: u64,
        phys_start: u64,
        step_bytes: u64,
        flags: u64,
        count: u64,
    ) -> Result<(), i32> {
        if count == 0 {
            return Ok(());
        }
        let dst = pt + start_idx * 8;
        if self.zero_fb {
            if (dst & 7) != 0 {
                return Err(EINVAL);
            }
            let p = self.sys_pool_ptr(dst, count * 8).ok_or(EINVAL)?;
            let out = p.cast::<u64>();
            for i in 0..count {
                let pa = phys_start.wrapping_add(i.wrapping_mul(step_bytes));
                unsafe { core::ptr::write_volatile(out.add(i as usize), (pa >> 4) | flags) };
            }
            return Ok(());
        }
        if let Some(rel) = self.pt_wc_off(dst, count * 8) {
            let rc = unsafe {
                nv_rs_pci_bar1_wc_write_vram_ptes(
                    self.regs.0,
                    rel,
                    phys_start,
                    step_bytes,
                    flags,
                    count as u32,
                )
            };
            if rc == 0 {
                return Ok(());
            }
        }
        let pt_bar0 = self.window(pt);
        let a = u64::from(pt_bar0 + (start_idx as u32) * 8);
        let rc = unsafe {
            nv_rs_ga10x_bar0_write_vram_ptes(
                self.regs.0,
                a,
                phys_start,
                step_bytes,
                flags,
                count as u32,
            )
        };
        if rc == 0 {
            Ok(())
        } else {
            Err(rc)
        }
    }

    #[inline(never)]
    fn write_sysmem_ptes(
        &self,
        pt: u64,
        start_idx: u64,
        dmas: &[u64],
        flags: u64,
    ) -> Result<(), i32> {
        let count = dmas.len() as u64;
        if count == 0 {
            return Ok(());
        }
        let dst = pt + start_idx * 8;
        if self.zero_fb {
            if (dst & 7) != 0 {
                return Err(EINVAL);
            }
            let p = self.sys_pool_ptr(dst, count * 8).ok_or(EINVAL)?;
            let out = p.cast::<u64>();
            for (i, &dma) in dmas.iter().enumerate() {
                unsafe { core::ptr::write_volatile(out.add(i), (dma >> 4) | flags) };
            }
            return Ok(());
        }
        if let Some(rel) = self.pt_wc_off(dst, count * 8) {
            let rc = unsafe {
                nv_rs_pci_bar1_wc_write_sysmem_ptes(
                    self.regs.0,
                    rel,
                    dmas.as_ptr(),
                    flags,
                    count as u32,
                )
            };
            if rc == 0 {
                return Ok(());
            }
        }
        let pt_bar0 = self.window(pt);
        let a = u64::from(pt_bar0 + (start_idx as u32) * 8);
        let rc = unsafe {
            nv_rs_ga10x_bar0_write_sysmem_ptes(self.regs.0, a, dmas.as_ptr(), flags, count as u32)
        };
        if rc == 0 {
            Ok(())
        } else {
            Err(rc)
        }
    }

    #[inline(never)]
    fn zero_ptes(&self, pt: u64, start_idx: u64, count: u64) {
        if count == 0 {
            return;
        }
        let dst = pt + start_idx * 8;
        if self.zero_fb {
            if (dst & 7) == 0
                && let Some(p) = self.sys_pool_ptr(dst, count * 8)
            {
                let out = p.cast::<u64>();
                for i in 0..count as usize {
                    unsafe { core::ptr::write_volatile(out.add(i), 0) };
                }
            }
            return;
        }
        if let Some(rel) = self.pt_wc_off(dst, count * 8) {
            if unsafe { nv_rs_pci_bar1_wc_fill32(self.regs.0, rel, 0, (count as u32) * 2) } == 0 {
                return;
            }
        }
        let pt_bar0 = self.window(pt);
        let a = pt_bar0 + (start_idx as u32) * 8;
        let _ =
            unsafe { nv_rs_ga10x_bar0_fill32(self.regs.0, u64::from(a), 0, (count as u32) * 2) };
    }

    // ---- kernel-side video memory: 4 KiB pages, first fit ----

    fn bit(&self, i: usize) -> bool {
        unsafe { *self.map.add(i / 64) >> (i % 64) & 1 != 0 }
    }

    fn set_bits(&mut self, start: usize, n: usize, on: bool) {
        for i in start..start + n {
            let w = unsafe { &mut *self.map.add(i / 64) };
            if on {
                *w |= 1 << (i % 64);
            } else {
                *w &= !(1 << (i % 64));
            }
        }
    }

    /// `size` bytes at an address aligned to `align` (a power of two), zeroed; `None` when the area is full.
    #[inline(never)]
    pub fn alloc(&mut self, size: u64, align: u64) -> Option<u64> {
        self.alloc_inner(size, align, false)
    }

    /// Like [`Self::alloc`], but places the allocation as high as possible in `[int_floor, int_top)`
    /// so permanent 4 KiB BAR1 identity tables do not occupy `int_floor + 0` and push a
    /// large-alignment GR global buffer (such as GB205's 50 MiB Attribute CB) to the next alignment
    /// boundary.
    #[inline(never)]
    fn alloc_top(&mut self, size: u64, align: u64) -> Option<u64> {
        self.alloc_inner(size, align, true)
    }

    /// A zeroed 4 KiB page table inside [`Self::pt_window`], the highest free page; `None` when it is full.
    #[inline(never)]
    pub fn alloc_pt(&mut self) -> Option<u64> {
        if self.map.is_null() || !self.pt_wc {
            return None;
        }
        let first = ((self.pt_wc_floor - self.int_floor) >> 12) as usize;
        let mut end = self.int_pages;
        while end > first {
            // the pages of one bitmap word below `end`
            let base = ((end - 1) / 64 * 64).max(first);
            // SAFETY: `base < int_pages`, and `map` holds a bit for each of them.
            if unsafe { *self.map.add(base / 64) } != u64::MAX
                && let Some(i) = (base..end).rev().find(|&i| !self.bit(i))
            {
                self.set_bits(i, 1, true);
                self.int_used += 0x1000;
                self.int_peak = self.int_peak.max(self.int_used);
                let pa = self.int_floor + ((i as u64) << 12);
                if self.fill(pa, 0, 0x1000).is_err() {
                    self.free(pa, 0x1000);
                    return None;
                }
                return Some(pa);
            }
            end = base;
        }
        None
    }

    #[inline(never)]
    fn alloc_inner(&mut self, size: u64, align: u64, top_down: bool) -> Option<u64> {
        if self.map.is_null() || size == 0 {
            return None;
        }
        let n = (fw::align_up(size, 0x1000) >> 12) as usize;
        let step = (align.max(0x1000).next_power_of_two() >> 12) as usize;
        // the first page index whose address is aligned
        let floor_page = (self.int_floor >> 12) as usize;
        let r = (step - floor_page % step) % step;
        let found = if !top_down {
            let mut i = r;
            let mut res = None;
            while i + n <= self.int_pages {
                if step == 1 && (i & 63) == 0 && i + 64 <= self.int_pages {
                    let w = unsafe { *self.map.add(i / 64) };
                    if w == u64::MAX {
                        i += 64;
                        continue;
                    }
                }
                match (i..i + n).find(|&k| self.bit(k)) {
                    None => {
                        res = Some(i);
                        break;
                    }
                    Some(used) => {
                        // the first aligned index past the used page
                        let next = used + 1;
                        i = next + (r + step - next % step) % step;
                    }
                }
            }
            res
        } else if n <= self.int_pages && self.int_pages - n >= r {
            let max_start = self.int_pages - n;
            let mut i = max_start - (max_start - r) % step;
            let mut res = None;
            loop {
                match (i..i + n).rev().find(|&k| self.bit(k)) {
                    None => {
                        res = Some(i);
                        break;
                    }
                    Some(used) => {
                        if used < n {
                            break;
                        }
                        let cand = used - n;
                        if cand < r {
                            break;
                        }
                        i = cand - (cand - r) % step;
                    }
                }
            }
            res
        } else {
            None
        };
        if let Some(i) = found {
            self.set_bits(i, n, true);
            self.int_used += (n as u64) << 12;
            self.int_peak = self.int_peak.max(self.int_used);
            let pa = self.int_floor + ((i as u64) << 12);
            if self.fill(pa, 0, (n as u64) << 12).is_err() {
                self.free(pa, size);
                return None;
            }
            return Some(pa);
        }
        crate::ga10x_gsp::error(
            self.regs.0,
            b"kernel-side video memory full (in use, wanted)\0",
            self.int_used,
            size,
            0,
            0,
        );
        None
    }

    /// After channel retirement, a new owner may immediately zero the same
    /// pages via the CPU. A sysmembar alone does not evict GPU L2 lines.
    /// Keep the bitmap reservations until GSP stop if eviction fails.
    #[inline(never)]
    pub fn retire_channel_pages(&mut self, ranges: &[(u64, u64)]) {
        if self.zero_fb && ranges.iter().any(|&(pa, len)| pa != 0 && len != 0) {
            self.drain_bar1_wc();
            if self.flush_mode != fw::SysmembarFlush::XalUflush
                || !evict_sysmem_l2(|reg| self.regs.rd(reg))
            {
                crate::ga10x_gsp::error(
                    self.regs.0,
                    b"ZERO_FB: L2 eviction failed, retaining channel pages until stop\0",
                    0, 0, 0, 0,
                );
                return;
            }
        }
        for &(pa, len) in ranges {
            self.free(pa, len);
        }
    }

    /// Returns pages to the area; a range outside it or with free pages in it is refused (logged).
    #[inline(never)]
    pub fn free(&mut self, pa: u64, size: u64) {
        if pa == 0 || size == 0 || self.map.is_null() {
            return;
        }
        let size = fw::align_up(size, 0x1000);
        if pa < self.int_floor || pa + size > self.int_top || pa & 0xfff != 0 {
            crate::ga10x_gsp::error(
                self.regs.0,
                b"kernel-side free outside the area (pa, size)\0",
                pa,
                size,
                0,
                0,
            );
            return;
        }
        let start = ((pa - self.int_floor) >> 12) as usize;
        let n = (size >> 12) as usize;
        if (start..start + n).any(|k| !self.bit(k)) {
            #[cfg(test)]
            TEST_DOUBLE_FREE_CALLS.with(|c| c.set(c.get().saturating_add(1)));
            crate::ga10x_gsp::error(
                self.regs.0,
                b"kernel-side free of pages not allocated (pa, size)\0",
                pa,
                size,
                0,
                0,
            );
            return;
        }
        self.set_bits(start, n, false);
        self.int_used -= size;
        #[cfg(test)]
        TEST_FREE_CALLS.with(|c| c.set(c.get().saturating_add(n as u64)));
    }

    // ---- TLB ----

    fn invalidate_wait(&self) -> Result<(), i32> {
        if crate::ga10x_gsp::poll_busy(200_000, || {
            self.regs.rd(fw::VF_MMU_INVALIDATE) & (1 << 31) == 0
        }) {
            Ok(())
        } else {
            Err(ETIMEDOUT)
        }
    }

    /// TLB invalidate of `pdb` (0 = every PDB).
    #[inline(never)]
    pub fn tlb_invalidate(&self, pdb: u64) -> Result<(), i32> {
        let command = if pdb == 0 {
            VfTlbInvalidate::AllPdbs
        } else if self.zero_fb {
            VfTlbInvalidate::SysmemPdb(pdb)
        } else {
            VfTlbInvalidate::VideoPdb(pdb)
        };
        command.issue(
            || self.invalidate_wait(),
            |reg, value| self.regs.wr(reg, value),
        )
    }

    // ---- page-table entries ----

    /// A directory entry to a table in video memory (or coherent sysmem on `ZERO_FB`).
    fn pde(&self, pa: u64) -> u64 {
        if self.v3 {
            mmu_v3::make_single_pde(Some((pa, !self.zero_fb)), false)
        } else {
            pde_vid(pa)
        }
    }

    /// The table a directory entry points to; `None` for a PTE or an entry without one.
    pub fn pde_target(&self, e: u64) -> Option<u64> {
        if self.v3 {
            mmu_v3::pde_child(e)
        } else if e & 1 != 0 || (e >> 1) & 3 == 0 {
            None
        } else {
            Some(((e >> 8) & ((1 << 46) - 1)) << 12)
        }
    }

    fn pte(&self, pa: u64, sys: bool, kind: u8, priv_only: bool, read_only: bool) -> u64 {
        if self.v3 {
            return mmu_v3::make_rm_pte(pa, sys, kind, priv_only, read_only);
        }
        // valid, aperture 0 video / 2 coherent system (+ VOL), PRIVILEGE (5), READ_ONLY (6), address 53:8, kind 63:56
        (pa >> 4)
            | 1
            | if sys { (2 << 1) | (1 << 3) } else { 0 }
            | if priv_only { 1 << 5 } else { 0 }
            | if read_only { 1 << 6 } else { 0 }
            | (u64::from(kind) << 56)
    }

    /// `va`'s entry in each directory from the root down, as byte offsets: the last one is the small-page half of its
    /// PD0 entry. Version 2: PD3 (4 x 8 B, VA 48:47), PD2 (512 x 8 B, 46:38), PD1 (37:29), PD0 (256 x 16 B, 28:21).
    /// Version 3: PD4 (2 x 8 B, VA 56) above, and PD3 is a full table (55:47).
    fn dirs(&self, va: u64) -> ([u64; 5], usize) {
        let [_, _, pd2, pd1, pd0] = fw::v3_dirs(va);
        if self.v3 {
            (fw::v3_dirs(va), 5)
        } else {
            ([((va >> 47) & 3) * 8, pd2, pd1, pd0, 0], 4)
        }
    }

    // ---- BAR1 ----

    /// Maps video memory 1:1 into BAR1 under GSP-RM's BAR1 root (2 MiB pages), then checks a word both ways.
    /// On non-ReBAR MMU v2 GPUs (`fw::plan_gsp_dynamic_bar1`), keeps `[0, static_end)` permanently 1:1
    /// (covering GSP-RM reserved low VRAM, `pt_wc`, and a static client prefix) and activates `dyn_bar1`
    /// over `[static_end, vram - 4 KiB)` to map arbitrary physical VRAM addresses across the full VRAM heap.
    /// When BAR1 stops below the client heap (`client_base >= vram`) the static prefix holds only the
    /// minimum 2 MiB and there is no static client page: the root switch is then verified by the dynamic
    /// BAR1 round-trip check (`bar1_dyn_check`) inside `activate_dynamic_bar1`, and a failed activation
    /// fails this open instead of continuing without a client mapping.
    /// The extent is published (`bar1_mapped`) only once the invalidate and the check succeeded; on any failure
    /// the tables go back (and dynamic BAR1 falls back cleanly to static 1:1 if its probe fails).
    #[inline(never)]
    pub fn bar1_identity(
        &mut self,
        chip: nv_rs_core::gpu::chip_arch::BootId,
        gpu_id: u32,
        dyn_bar1: &mut crate::bar1_dynamic_hw::DynamicBar1Hw,
    ) -> Result<(), i32> {
        let kind = fw::Bar1Invalidate::from_boot(chip);
        self.bar1_invalidate = kind;
        // The last 2 MiB go to the doorbell in version 3 (`kfifoConstructUsermodeMemdescs_GH100`): `vram` is what is left.
        let doorbell_bytes = if self.v3 { fw::BAR1_DOORBELL_SLOT } else { 0 };
        let Some((len, n_pd0, vram)) =
            fw::bar1_identity_extent(self.bar1_size, self.info.fb_length)
                .and_then(|(len, n)| Some((len, n, len.checked_sub(doorbell_bytes)?)))
                .filter(|e| e.2 != 0)
        else {
            crate::ga10x_gsp::error(
                self.regs.0,
                b"BAR1 window: no usable extent (BAR1 bytes, video memory bytes)\0",
                self.bar1_size,
                self.info.fb_length,
                0,
                0,
            );
            return Err(EINVAL);
        };
        let root = self.info.bar1_pde;
        let old = self.rd64(root);
        if !kind.root_entry_readable(old) {
            crate::ga10x_gsp::error(
                self.regs.0,
                b"BAR1 root: unreadable entry (root, entry)\0",
                root,
                old,
                0,
                0,
            );
            return Err(EIO);
        }
        let dyn_plan = fw::plan_gsp_dynamic_bar1(
            vram,
            self.int_top,
            self.client_base,
            self.client_last,
            self.v3,
        );
        let static_end = dyn_plan.map_or(vram, |p| p.static_end);
        // `bar1_check(static_end)` needs a client page inside the static prefix. A BAR1 that stops
        // below the client heap (`client_base >= vram`) has none: the plan is accepted for exactly
        // that geometry and its root switch is verified by `bar1_dyn_check` in
        // `activate_dynamic_bar1` instead.
        let static_verify =
            fw::bar1_plan_has_static_client_probe(vram, static_end, self.client_base, self.client_last);
        let dyn_verified = dyn_plan.is_some() && !static_verify;
        // the top of the kernel-side area in the BAR1 space the plan left for it (2 MiB entries)
        let pt_slot = dyn_plan.map_or(0, |p| p.dynamic_va_start - p.static_end);
        let pt_slot_fb = self.int_top.saturating_sub(pt_slot);
        let pt_slot = if pt_slot_fb >= self.int_floor && pt_slot_fb & ((2 << 20) - 1) == 0 {
            pt_slot
        } else {
            0
        };
        // the directories between the root and PD0, a page each: PD1, PD2 and, in version 3, PD3.
        // Place them at the top of the internal pool so `int_floor + 0` stays free for aligned GR globals.
        let uppers: u64 = if self.v3 { 3 } else { 2 };
        let Some(pd1) = self.alloc_top(uppers << 12, 0x1000) else {
            return Err(ENOMEM);
        };
        let Some(pd0) = self.alloc_top((n_pd0 as u64) << 12, 0x1000) else {
            self.free(pd1, uppers << 12);
            return Err(ENOMEM);
        };
        let mut va = 0u64;
        while va < len {
            let entry = if va >= static_end && va - static_end < pt_slot {
                self.pte(pt_slot_fb + (va - static_end), false, 0, false, false)
            } else if dyn_plan.is_some() && va >= static_end {
                SPARSE_PDE
            } else {
                self.pte(va, false, 0, false, false)
            };
            self.wr64(pd0 + (va >> 21) * 16, entry);
            va += 2 << 20;
        }
        for i in 0..n_pd0 as u64 {
            self.wr64(pd1 + 8 * i, self.pde(pd0 + (i << 12)));
        }
        for i in 1..uppers {
            self.wr64(pd1 + (i << 12), self.pde(pd1 + ((i - 1) << 12)));
        }
        let mut small = None;
        if self.v3 {
            let Some(pt) = self.alloc_top(0x1000, 0x1000) else {
                self.free(pd0, (n_pd0 as u64) << 12);
                self.free(pd1, uppers << 12);
                return Err(ENOMEM);
            };
            for i in 0..BAR1_DOORBELL_BYTES >> 12 {
                let reg = VF_DOORBELL_PAGE + (i << 12);
                self.wr64(
                    pt + 8 * i,
                    self.pte(
                        reg,
                        true,
                        mmu_v3::PTE_KIND_SMSKED_MESSAGE as u8,
                        false,
                        false,
                    ),
                );
            }
            let [big, small_pde] = mmu_v3::make_dual_pde(None, Some((pt, true)), false);
            self.wr64(pd0 + (vram >> 21) * 16, big);
            self.wr64(pd0 + (vram >> 21) * 16 + 8, small_pde);
            small = Some(pt);
        }
        let entry = self.pde(pd1 + ((uppers - 1) << 12));
        if dyn_plan.is_some() {
            // Bound and revoke any pre-activation raw BAR1 dma-bufs extending beyond `static_end`
            // BEFORE switching BAR1 page tables to sparse/dynamic slots (`nv_rs_rmapi_node_lock`
            // is not held here, and dynamic BAR1 admission remains closed until `publish_facts`).
            // SAFETY: Caller (`ga10x::open`) does not hold `nv_rs_rmapi_node_lock`.
            unsafe { crate::rmapi_node::mark_bar1_static_ready(gpu_id, static_end) };
        }
        let r = kind.replace_bar1_root(self, root, old, entry, self.info.fb_length, || {
            if static_verify {
                self.bar1_check(static_end)
            } else if dyn_verified {
                Ok(())
            } else {
                Err(EINVAL)
            }
        });
        if let Err((e, rollback)) = r {
            // without the invalidate the GPU may still walk these tables: then they stay allocated
            if rollback.is_ok() {
                self.free(pd0, (n_pd0 as u64) << 12);
                self.free(pd1, uppers << 12);
                if let Some(pt) = small {
                    self.free(pt, 0x1000);
                }
                if dyn_plan.is_some() {
                    // `old` is back in the root and BAR1 was invalidated: withdraw the static
                    // ceiling published before the root switch so a failed open leaves no
                    // stale limit behind. If the rollback failed the ceiling stays (fail closed).
                    // SAFETY: Caller (`ga10x::open`) does not hold `nv_rs_rmapi_node_lock`.
                    unsafe { crate::rmapi_node::clear_bar1_static_state(gpu_id) };
                }
            }
            crate::ga10x_gsp::error(
                self.regs.0,
                b"BAR1 window: setup failed (error, rollback error)\0",
                e as u64,
                rollback.err().unwrap_or(0) as u64,
                0,
                0,
            );
            return Err(e);
        }
        self.bar1_mapped = static_end;
        self.bar1_doorbell = if self.v3 { vram } else { 0 };
        if self.int_top <= static_end {
            self.map_pt_wc(self.int_floor, self.int_floor);
        }
        if let Some(plan) = dyn_plan {
            if let Err(e) = self.activate_dynamic_bar1(dyn_bar1, root, pd1, vram, plan) {
                let dyn_torn = dyn_bar1.teardown_if_restored(self);
                if !dyn_torn {
                    // Owned PDE0 / PT pages may still be linked from PD1/PDE0 until
                    // `restore_hw_tables` succeeds; mark dynamic BAR1 inactive while keeping
                    // page ownership tracked so GPU teardown can retry unlinking and reclaim.
                    dyn_bar1.deactivate_retaining_pt_pages();
                }
                if !static_verify {
                    // No static client page exists to carry the boot round-trip probe: fail the
                    // open closed instead of continuing with an unverified client mapping. The
                    // root switch was deferred to this activation, so put the saved `old` root
                    // back before returning; free our tables and withdraw the early static BAR1
                    // ceiling only once that restore + BAR1 invalidate succeeded. If either fails,
                    // the tables stay allocated and the ceiling stays published (fail closed),
                    // since the GPU may still walk the replacement root.
                    if kind
                        .restore_bar1_root(self, root, old, self.info.fb_length)
                        .is_ok()
                    {
                        if dyn_torn {
                            self.free(pd0, (n_pd0 as u64) << 12);
                            self.free(pd1, uppers << 12);
                            if let Some(pt) = small {
                                self.free(pt, 0x1000);
                            }
                        }
                        // SAFETY: Caller (`ga10x::open`) does not hold `nv_rs_rmapi_node_lock`;
                        // the previous static 1:1 root is active and BAR1 was invalidated.
                        unsafe { crate::rmapi_node::clear_bar1_static_state(gpu_id) };
                        crate::ga10x_gsp::error(
                            self.regs.0,
                            b"BAR1 dynamic init failed below the client heap; restored previous root (err, dyn_torn)\0",
                            e as u64,
                            dyn_torn as u64,
                            0,
                            0,
                        );
                    } else {
                        crate::ga10x_gsp::error(
                            self.regs.0,
                            b"BAR1 dynamic init failed below the client heap; root restore failed, keeping tables and static limit (err, static_mapped)\0",
                            e as u64,
                            self.bar1_mapped,
                            0,
                            0,
                        );
                    }
                    return Err(EINVAL);
                }
                let mut writes_ok = true;
                let mut fb = static_end;
                while fb < vram {
                    let pte = self.pte(fb, false, 0, false, false);
                    if self.try_wr64(pd0 + (fb >> 21) * 16, pte).is_err()
                        || self.try_wr64(pd0 + (fb >> 21) * 16 + 8, 0).is_err()
                    {
                        writes_ok = false;
                        break;
                    }
                    fb += 2 << 20;
                }
                let restored_hw =
                    writes_ok && self.fb_flush().is_ok() && kind.issue(self, root).is_ok();
                if restored_hw {
                    let upper_probe_ok = fw::bar1_static_fallback_probe_va(
                        self.client_base,
                        self.client_last,
                        static_end,
                        vram,
                    )
                    .is_some_and(|va| {
                        self.bar1_roundtrip_probe(va, va)
                            .is_ok_and(|(got, back)| got == 0x6a10_2b1a && back == 0x51de_0ba1)
                    });
                    if upper_probe_ok {
                        self.bar1_mapped = vram;
                        crate::ga10x_gsp::error(
                            self.regs.0,
                            b"BAR1 dynamic init failed; restored static 1:1 (err, static_mapped)\0",
                            e as u64,
                            self.bar1_mapped,
                            0,
                            0,
                        );
                    } else {
                        crate::ga10x_gsp::error(
                            self.regs.0,
                            b"BAR1 dynamic init failed; static restore check failed, keeping verified prefix (err, static_mapped)\0",
                            e as u64,
                            self.bar1_mapped,
                            0,
                            0,
                        );
                    }
                } else {
                    crate::ga10x_gsp::error(
                        self.regs.0,
                        b"BAR1 dynamic init failed; static restore failed, keeping verified prefix (err, static_mapped)\0",
                        e as u64,
                        self.bar1_mapped,
                        0,
                        0,
                    );
                }
            } else if pt_slot != 0 {
                self.map_pt_slot(pt_slot_fb, static_end);
            }
        }
        crate::ga10x_gsp::note(
            self.regs.0,
            b"BAR1 window: VRAM 1:1 (bytes, PD1, PD0, root)\0",
            self.bar1_mapped,
            pd1,
            pd0,
            root,
        );
        Ok(())
    }

    /// Maps `[floor, int_top)`, which is at BAR1 `bar1_va`, write-combined for [`Self::pt_window`].
    #[inline(never)]
    fn map_pt_wc(&mut self, floor: u64, bar1_va: u64) {
        let bytes = self.int_top - floor;
        // SAFETY: `regs.0` is the live PCI adapter handle; the call checks the range against BAR1.
        let rc = unsafe { nv_rs_pci_bar1_wc_map(self.regs.0, bar1_va, bytes) };
        if rc == 0 {
            self.pt_wc_floor = floor;
            self.pt_wc = true;
        }
        crate::ga10x_gsp::note(
            self.regs.0,
            b"BAR1 PT pool WC map (floor, bytes, rc, BAR1 offset)\0",
            floor,
            bytes,
            rc as u64,
            bar1_va,
        );
    }

    /// [`Self::map_pt_wc`] for the top of an area above BAR1, after a word went both ways through the
    /// slot. Without the window page tables stay in system memory.
    #[inline(never)]
    fn map_pt_slot(&mut self, floor: u64, bar1_va: u64) {
        let Some(page) = self.alloc_top(0x1000, 0x1000) else {
            return;
        };
        let probe = if page >= floor {
            self.bar1_roundtrip_probe(page, bar1_va + (page - floor))
        } else {
            Err(ENOMEM)
        };
        self.free(page, 0x1000);
        match probe {
            Ok((0x6a10_2b1a, 0x51de_0ba1)) => self.map_pt_wc(floor, bar1_va),
            other => {
                let (got, back) = other.unwrap_or((0, 0));
                crate::ga10x_gsp::error(
                    self.regs.0,
                    b"BAR1 page-table window: check failed (floor, BAR1 offset, words read)\0",
                    floor,
                    bar1_va,
                    u64::from(got),
                    u64::from(back),
                );
            }
        }
    }

    #[inline(never)]
    fn activate_dynamic_bar1(
        &mut self,
        dyn_bar1: &mut crate::bar1_dynamic_hw::DynamicBar1Hw,
        root: u64,
        pd1: u64,
        vram: u64,
        plan: fw::GspDynamicBar1Plan,
    ) -> Result<(), i32> {
        let probe_phys =
            fw::bar1_dyn_probe_phys(self.client_base, self.client_last, plan.static_end, vram)
                .ok_or(EINVAL)?;
        dyn_bar1
            .init_range(root, pd1, plan.dynamic_va_start, vram, plan.force_64k)
            .map_err(|_| ENOMEM)?;
        self.bar1_dyn_check(dyn_bar1, probe_phys)?;
        crate::ga10x_gsp::note(
            self.regs.0,
            b"BAR1 dynamic window: active (static_end, dyn_start, dyn_end, probe_phys)\0",
            plan.static_end,
            dyn_bar1.va_start(),
            dyn_bar1.va_end(),
            probe_phys,
        );
        Ok(())
    }

    /// Zeroes newly allocated video memory (4-byte aligned, typically 4 KiB granular): it may hold
    /// what another process left there, and programs rely on it being zero. Uses the fast 1:1 BAR1
    /// window for the prefix below `bar1_mapped` and falls back to the verified BAR0/PRAMIN window
    /// for any tail at or above `bar1_mapped`, failing closed if any byte cannot be zeroed.
    #[inline(never)]
    pub fn zero(&self, phys: u64, bytes: u64) -> Result<(), i32> {
        fw::zero_vram_range(
            phys,
            bytes,
            self.bar1_mapped,
            EINVAL,
            |at, len| unsafe { nv_rs_pci_bar1_zero(self.regs.0, at, len) } == 0,
            |at, len| self.fill(at, 0, len),
        )
    }

    /// Writes `0x6a10_2b1a` via BAR0 at `phys`, reads back through `bar1_va`, writes `0x51de_0ba1`
    /// through `bar1_va + 4`, reads back via BAR0 at `phys + 4`, and zeroes both words.
    #[inline(never)]
    fn bar1_roundtrip_probe(&self, phys: u64, bar1_va: u64) -> Result<(u32, u32), i32> {
        let pci = self.regs.0;
        // SAFETY: `pci` is the live PCI adapter handle and `bar1_va` is a page-aligned 4 KiB BAR1 window.
        if unsafe { nv_rs_pci_bar1_map(pci, bar1_va, 0x1000) } != 0 {
            return Err(EIO);
        }
        self.wr32(phys, 0x6a10_2b1a);
        let (mut got, mut flush) = (0u32, 0u32);
        unsafe {
            nv_rs_pci_bar1_read32(pci, 0, &mut got);
            nv_rs_pci_bar1_write32(pci, 4, 0x51de_0ba1);
            nv_rs_pci_bar1_read32(pci, 4, &mut flush);
            nv_rs_pci_bar1_unmap(pci);
        }
        let back = self.rd32(phys + 4);
        self.wr32(phys, 0);
        self.wr32(phys + 4, 0);
        Ok((got, back))
    }

    /// A word written through the BAR0 window reads back through BAR1, and the other way round.
    #[inline(never)]
    fn bar1_check(&self, mapped_len: u64) -> Result<(), i32> {
        let va = fw::bar1_probe_va(self.client_base, self.client_last, mapped_len).ok_or(EINVAL)?;
        let (got, back) = self.bar1_roundtrip_probe(va, va)?;
        crate::ga10x_gsp::note(
            self.regs.0,
            b"BAR1 check: window->BAR1, BAR1->window (want 6a102b1a, 51de0ba1)\0",
            u64::from(got),
            u64::from(back),
            0,
            0,
        );
        if got == 0x6a10_2b1a && back == 0x51de_0ba1 {
            Ok(())
        } else {
            Err(EIO)
        }
    }

    /// Boot-time dynamic BAR1 roundtrip self-check: maps 64 KiB of high VRAM at `probe_phys`
    /// into `[dyn_bar1.va_start(), dyn_bar1.va_end())`, verifies BAR0 <-> BAR1 read/write, and
    /// unmaps cleanly with zero residual pinned spans.
    #[inline(never)]
    fn bar1_dyn_check(
        &mut self,
        dyn_bar1: &mut crate::bar1_dynamic_hw::DynamicBar1Hw,
        probe_phys: u64,
    ) -> Result<(), i32> {
        let mut chunks = crate::kernel_vec::AutoKernelVec::new();
        let cookie = dyn_bar1
            .map(
                self,
                &[(probe_phys, nv_rs_core::mmu::bar1_dynamic::BAR1_PAGE_64K)],
                false,
                false,
                &mut chunks.0,
            )
            .map_err(|_| EIO)?;
        let bar1_va = if chunks.0.len() == 1 {
            chunks.0.as_slice()[0].base
        } else {
            dyn_bar1.unmap(self, cookie);
            return Err(EIO);
        };
        let probe = if bar1_va >= dyn_bar1.va_start()
            && bar1_va
                .checked_add(nv_rs_core::mmu::bar1_dynamic::BAR1_PAGE_64K)
                .is_some_and(|end| end <= dyn_bar1.va_end())
        {
            self.bar1_roundtrip_probe(probe_phys, bar1_va)
        } else {
            Err(EIO)
        };
        dyn_bar1.unmap(self, cookie);
        let (got, back) = probe?;
        crate::ga10x_gsp::note(
            self.regs.0,
            b"BAR1 dynamic check: window->BAR1, BAR1->window (phys, bar1_va)\0",
            u64::from(got),
            u64::from(back),
            probe_phys,
            bar1_va,
        );
        if got == 0x6a10_2b1a && back == 0x51de_0ba1 && !dyn_bar1.has_pinned_vram() {
            Ok(())
        } else {
            Err(EIO)
        }
    }

    // ---- VA spaces the kernel side manages ----

    /// The page directories of a new kernel-managed VA space down to the PD0 that covers GSP-RM's reserved range,
    /// and `NV90F1_CTRL_VASPACE_COPY_SERVER_RESERVED_PDES_PARAMS` (0xb8 bytes) for them: levels PD3 0x20 bytes
    /// (shift 47), PD2 / PD1 / PD0 0x1000 bytes (38 / 29 / 21), video memory, 2 MiB pages, as NVIDIA's kernel side
    /// sent them on this card. Version 3: PD4 0x10 bytes (shift 56) above, and PD3 0x1000 bytes. Returns the root.
    #[inline(never)]
    pub fn vas_server_pdes(&mut self, params: &mut [u8]) -> Result<u64, i32> {
        const SHIFT: [u32; 5] = [56, 47, 38, 29, 21];
        let (shift, root_size) = if self.v3 {
            (&SHIFT[..], 0x10)
        } else {
            (&SHIFT[1..], 0x20)
        };
        let n = shift.len();
        let mut pd = [0u64; 5];
        let va = SPLIT_VAS_START;
        if params.len() < 0xb8 {
            return Err(EINVAL);
        }
        for i in 0..n {
            match self.alloc(0x1000, 0x1000) {
                Some(p) => pd[i] = p,
                None => {
                    for &p in pd[..i].iter() {
                        self.free(p, 0x1000);
                    }
                    return Err(ENOMEM);
                }
            }
        }
        // each directory down to PD1 -> the next one (PD0's entries are GSP-RM's)
        let (dirs, _) = self.dirs(va);
        for i in 0..n - 1 {
            self.wr64(pd[i] + dirs[i], self.pde(pd[i + 1]));
        }
        fw::zero(&mut params[..0xb8]);
        let w = |p: &mut [u8], o: usize, v: u64| fw::wr64(p, o, v).map_err(|_| EINVAL);
        w(params, 0x08, 0x20_0000)?;
        w(params, 0x10, va)?;
        w(params, 0x18, va + SPLIT_VAS_SIZE - 1)?;
        fw::wr32(params, 0x20, n as u32).map_err(|_| EINVAL)?;
        let aperture = if self.zero_fb { 4u32 } else { 1u32 }; // GMMU_APERTURE_SYS_COH (4) vs VIDEO (1)
        for i in 0..n {
            let l = 0x28 + 24 * i;
            w(params, l, pd[i])?;
            w(params, l + 8, if i == 0 { root_size } else { 0x1000 })?;
            fw::wr32(params, l + 16, aperture).map_err(|_| EINVAL)?;
            fw::wr32(params, l + 20, shift[i]).map_err(|_| EINVAL)?;
        }
        if let Err(err) = self.register_vas_pages(pd[0], &pd[..n]) {
            for &p in pd[..n].iter().rev() {
                self.free(p, 0x1000);
            }
            return Err(err);
        }
        Ok(pd[0])
    }

    /// Adds the new table `page` to the list of `root`. Every root that is mapped into comes from `vas_server_pdes` and
    /// has its list until [`Self::free_tracked_vas_pages`]. A root without one (0 marks a free slot) is refused with
    /// `EINVAL`: nothing would free the page later. Most callers report that as `ENOMEM`, so it is logged here.
    #[inline(never)]
    fn record_vas_page(&mut self, root: u64, page: u64) -> Result<(), i32> {
        for entry in self.vas_pages.iter_mut() {
            if root != 0 && entry.root == root {
                // Match `580.178.04` `_mmuWalkLevelInstAcquire`: propagate host-heap OOM so the
                // caller unwinds the newly allocated table instance instead of dropping tracking.
                return entry.pages.push(page).map(|_| ()).ok_or(ENOMEM);
            }
        }
        crate::ga10x_gsp::error(
            self.regs.0,
            b"no table list for a kernel-managed VA space, a new table is refused (root, table)\0",
            root,
            page,
            0,
            0,
        );
        Err(EINVAL)
    }

    /// Records the new, still unlinked table `page` for `root`, or frees it when that fails.
    #[inline(never)]
    fn record_or_free_vas_page(&mut self, root: u64, page: u64) -> Result<u64, i32> {
        if let Err(err) = self.record_vas_page(root, page) {
            self.free(page, 0x1000);
            return Err(err);
        }
        Ok(page)
    }

    #[inline(never)]
    fn alloc_vas_page(&mut self, root: u64) -> Option<u64> {
        let p = self.alloc(0x1000, 0x1000)?;
        self.record_or_free_vas_page(root, p).ok()
    }

    /// Frees every 4 KiB page-table / directory page tracked in CPU RAM for `root` with zero PCIe
    /// BAR1/BAR0 reads (matching `580.178.04` `_gvaspaceForceFreePageLevelInstances` /
    /// `mmuWalkLevelInstancesForceFree` / `mmuWalkDestroy`). Returns `true` when `root` was tracked
    /// and all its pages were freed, or `false` when `root` has no list (`vas_server_pdes` did not
    /// make it, or its tables were already freed) and nothing was freed.
    #[inline(never)]
    pub fn free_tracked_vas_pages(&mut self, root: u64) -> bool {
        if root == 0 {
            return false;
        }
        self.invalidate_pd0_cache_root(root);
        let Some(idx) = self.vas_pages.iter().position(|e| e.root == root) else {
            return false;
        };
        let mut pages = {
            let slot = &mut self.vas_pages.as_mut_slice()[idx];
            slot.root = 0;
            core::mem::replace(&mut slot.pages, crate::kernel_vec::KernelVec::new())
        };
        for i in (0..pages.len()).rev() {
            let pa = pages.as_slice()[i];
            if pa >= self.int_floor && pa < self.int_top {
                self.free(pa, 0x1000);
            }
        }
        pages.clear_and_free();
        if self.vas_pages.iter().all(|e| e.root == 0) {
            self.vas_pages.clear();
        }
        true
    }

    #[inline(never)]
    fn fill_ptes(&self, pt: u64, start_idx: u64, count: u64, val: u64) {
        if count == 0 {
            return;
        }
        if val == 0 {
            self.zero_ptes(pt, start_idx, count);
        } else {
            let _ = self.write_vram_ptes(pt, start_idx, 0, 0, val, count);
        }
    }

    #[inline(never)]
    fn fill_sparse_table(&self, table: u64, is_pd0: bool) {
        if is_pd0 {
            // PD0 holds 256 × 16-byte DUAL_PDE entries; sparse pattern is (low = 0x8, high = 0x0)
            // (`kgmmuFmtFamiliesInit_GM200` 0x2905be..0x290624). `table` is zeroed by `alloc`.
            for i in 0..256u64 {
                self.wr64(table + i * 16, SPARSE_PDE);
            }
        } else {
            self.fill_ptes(table, 0, 512, SPARSE_PDE);
        }
    }

    /// The child table an MMU v2 directory entry points to, made (zeroed, or initialized to
    /// sparse entries when splitting a `SPARSE_PDE`) from the kernel-side area when absent.
    #[inline(never)]
    fn pde_child(&mut self, root: u64, table: u64, off: u64, child_is_pd0: bool) -> Option<u64> {
        let e = self.rd64(table + off);
        if (e >> 1) & 3 != 0 {
            return Some(((e >> 8) & ((1 << 46) - 1)) << 12);
        }
        let child = self.alloc_vas_page(root)?;
        if e == SPARSE_PDE {
            self.fill_sparse_table(child, child_is_pd0);
        }
        self.wr64(table + off, pde_vid(child));
        Some(child)
    }

    /// Maps one 4 KiB page at `va` in the kernel-managed space with root `root` (PD3): PD3 (4 x 8 B, VA 48:47), PD2
    /// (512 x 8 B, 46:38), PD1 (512 x 8 B, 37:29), PD0 (256 x 16 B, 28:21; the small-page table in the upper 8
    /// bytes), PT (512 x 8 B, 20:12). `sys`: coherent system memory. `kind`: `NV_MMU_VER2_PTE_KIND` (bits 63:56).
    #[inline(never)]
    pub fn map4k(&mut self, root: u64, va: u64, pa: u64, sys: bool) -> Result<(), i32> {
        self.map4k_kind(root, va, pa, sys, 0)
    }

    /// Walks PD3 -> PD2 -> PD1 for `va`, creating missing directories (splitting sparse PDEs).
    #[inline(never)]
    fn ensure_pd1(&mut self, root: u64, va: u64) -> Result<u64, i32> {
        let pd2 = self
            .pde_child(root, root, ((va >> 47) & 3) * 8, false)
            .ok_or(ENOMEM)?;
        self.pde_child(root, pd2, ((va >> 38) & 0x1ff) * 8, false)
            .ok_or(ENOMEM)
    }

    #[inline(always)]
    fn pd0_slot(root: u64, key: u64) -> usize {
        (((root >> 12).wrapping_mul(0x9e37_79b9)) ^ key) as usize & 63
    }

    /// Invalidates all cached PD0 entries belonging to VA space `root` (called on VAS teardown).
    pub fn invalidate_pd0_cache_root(&mut self, root: u64) {
        for entry in &mut self.pd0_cache {
            if entry.0 == root {
                *entry = core::hint::black_box((0, 0, 0));
            }
        }
    }

    /// Invalidates the cached PD0 entry covering `(root, va)` (called when a PD1 slot is cleared).
    pub fn invalidate_pd0_cache_va(&mut self, root: u64, va: u64) {
        let key = va >> 29;
        let slot = Self::pd0_slot(root, key);
        if self.pd0_cache[slot].0 == root && self.pd0_cache[slot].1 == key {
            self.pd0_cache[slot] = core::hint::black_box((0, 0, 0));
        }
    }

    /// Walks PD3 -> PD2 -> PD1 -> PD0 for `va`, creating missing directories, and returns PD0 PA.
    #[inline(never)]
    fn ensure_pd0(&mut self, root: u64, va: u64) -> Result<u64, i32> {
        let key = va >> 29;
        let slot = Self::pd0_slot(root, key);
        let (c_root, c_key, c_pd0) = self.pd0_cache[slot];
        if c_pd0 != 0 && c_root == root && c_key == key {
            return Ok(c_pd0);
        }
        let pd1 = self.ensure_pd1(root, va)?;
        let pd0 = self
            .pde_child(root, pd1, ((va >> 29) & 0x1ff) * 8, true)
            .ok_or(ENOMEM)?;
        self.pd0_cache[slot] = (root, key, pd0);
        Ok(pd0)
    }

    /// Walks PD3 -> PD2 -> PD1 for `va` without allocating; returns `None` if absent.
    #[inline(never)]
    fn find_pd1(&self, root: u64, va: u64) -> Option<u64> {
        let walk = |table: u64, off: u64| -> Option<u64> {
            let e = self.rd64(table + off);
            if (e >> 1) & 3 != 0 {
                Some(((e >> 8) & ((1 << 46) - 1)) << 12)
            } else {
                None
            }
        };
        let pd2 = walk(root, ((va >> 47) & 3) * 8)?;
        walk(pd2, ((va >> 38) & 0x1ff) * 8)
    }

    /// Walks PD3 -> PD2 -> PD1 -> PD0 for `va` without allocating; returns `None` if absent.
    #[inline(never)]
    fn find_pd0(&self, root: u64, va: u64) -> Option<u64> {
        let key = va >> 29;
        let slot = Self::pd0_slot(root, key);
        let (c_root, c_key, c_pd0) = self.pd0_cache[slot];
        if c_pd0 != 0 && c_root == root && c_key == key {
            return Some(c_pd0);
        }
        let pd1 = self.find_pd1(root, va)?;
        let e = self.rd64(pd1 + ((va >> 29) & 0x1ff) * 8);
        if (e >> 1) & 3 != 0 {
            Some(((e >> 8) & ((1 << 46) - 1)) << 12)
        } else {
            None
        }
    }

    /// Demotes an active 2 MiB PD0 leaf PTE at `pd0 + slot_off` into a 4 KiB Small-PT at `pd0 + slot_off + 8`.
    #[inline(never)]
    fn demote_2m_to_4k(&mut self, root: u64, pd0: u64, slot_off: u64) -> Result<u64, i32> {
        let low = self.rd64(pd0 + slot_off);
        let small_pt = self
            .pde_child(root, pd0, slot_off + 8, false)
            .ok_or(ENOMEM)?;
        if (low & 1) != 0 {
            let base_pa = ((low >> 8) & ((1 << 46) - 1)) << 12;
            let flags = low & !0x003f_ffff_ffff_ff00u64;
            self.write_vram_ptes(small_pt, 0, base_pa, 0x1000, flags, 512)?;
            self.wr64(pd0 + slot_off, 0);
        }
        Ok(small_pt)
    }

    /// Demotes an active 2 MiB PD0 leaf PTE at `pd0 + slot_off` into a 64 KiB Big-PT at `pd0 + slot_off`.
    #[inline(never)]
    fn demote_2m_to_64k(&mut self, root: u64, pd0: u64, slot_off: u64) -> Result<u64, i32> {
        let low = self.rd64(pd0 + slot_off);
        let big_pt = self.alloc(0x1000, 0x1000).ok_or(ENOMEM)?;
        if (low & 1) != 0 {
            let base_pa = ((low >> 8) & ((1 << 46) - 1)) << 12;
            let flags = low & !0x003f_ffff_ffff_ff00u64;
            if let Err(e) = self.write_vram_ptes(big_pt, 0, base_pa, 0x1_0000, flags, 32) {
                self.free(big_pt, 0x1000);
                return Err(e);
            }
        }
        let big_pt = self.record_or_free_vas_page(root, big_pt)?;
        self.wr64(pd0 + slot_off, pde_vid(big_pt));
        Ok(big_pt)
    }

    /// Demotes one valid 64 KiB Big-PT entry (`big_idx` in `0..32`) into 16 × 4 KiB Small-PT entries.
    #[inline(never)]
    fn demote_64k_to_4k(&self, big_pt: u64, small_pt: u64, big_idx: u64) -> Result<(), i32> {
        let entry = self.rd64(big_pt + big_idx * 8);
        if (entry & 1) != 0 {
            let base_pa = ((entry >> 8) & ((1 << 46) - 1)) << 12;
            let flags = entry & !0x003f_ffff_ffff_ff00u64;
            self.write_vram_ptes(small_pt, big_idx * 16, base_pa, 0x1000, flags, 16)?;
            self.wr64(big_pt + big_idx * 8, 0);
        }
        Ok(())
    }

    /// Ensures the Small-PT for `cur_va` exists and has no overlapping 2 MiB / 64 KiB entries
    /// (including sparse entries) in `[pt_idx .. pt_idx + chunk)`.
    #[inline(never)]
    fn prepare_small_pt_with_pd0(
        &mut self,
        root: u64,
        pd0: u64,
        cur_va: u64,
        pt_idx: u64,
        chunk: u64,
    ) -> Result<u64, i32> {
        let slot_off = ((cur_va >> 21) & 0xff) * 16;
        let low = self.rd64(pd0 + slot_off);
        if (low & 1) != 0 {
            return self.demote_2m_to_4k(root, pd0, slot_off);
        }
        if low == SPARSE_PDE {
            let small_pt = self
                .pde_child(root, pd0, slot_off + 8, false)
                .ok_or(ENOMEM)?;
            self.fill_ptes(small_pt, 0, 512, SPARSE_PTE);
            self.wr64(pd0 + slot_off, 0);
            return Ok(small_pt);
        }
        let small_pt = self
            .pde_child(root, pd0, slot_off + 8, false)
            .ok_or(ENOMEM)?;
        if (low >> 1) & 3 != 0 {
            let big_pt = ((low >> 8) & ((1 << 46) - 1)) << 12;
            let b0 = pt_idx >> 4;
            let b1 = (pt_idx + chunk - 1) >> 4;
            for bi in b0..=b1 {
                let entry = self.rd64(big_pt + bi * 8);
                if (entry & 1) != 0 {
                    self.demote_64k_to_4k(big_pt, small_pt, bi)?;
                } else if entry == SPARSE_PTE {
                    self.fill_ptes(small_pt, bi * 16, 16, SPARSE_PTE);
                    self.wr64(big_pt + bi * 8, 0);
                }
            }
        }
        Ok(small_pt)
    }

    #[inline(never)]
    fn prepare_small_pt(
        &mut self,
        root: u64,
        cur_va: u64,
        pt_idx: u64,
        chunk: u64,
    ) -> Result<u64, i32> {
        let pd0 = self.ensure_pd0(root, cur_va)?;
        self.prepare_small_pt_with_pd0(root, pd0, cur_va, pt_idx, chunk)
    }

    /// The child table a directory entry points to, made (zeroed, from the kernel-side area) when absent.
    #[inline(never)]
    fn pde_child_v3(&mut self, root: u64, table: u64, off: u64) -> Option<u64> {
        if let Some(child) = self.pde_target(self.rd64(table + off)) {
            return Some(child);
        }
        let child = self.alloc_vas_page(root)?;
        self.wr64(table + off, self.pde(child));
        Some(child)
    }

    /// Maps one 4 KiB page at `va` in the kernel-managed space with root `root`: the directories of `dirs`, then PT
    /// (512 x 8 B, VA 20:12). `sys`: coherent system memory. `kind`: `NV_MMU_PTE_KIND_*`. `priv_only`, `read_only`:
    /// the privilege and read-only bits (version 3: their `PCF` values).
    #[inline(never)]
    #[allow(clippy::too_many_arguments)]
    pub fn map4k_flags(
        &mut self,
        root: u64,
        va: u64,
        pa: u64,
        sys: bool,
        kind: u8,
        priv_only: bool,
        read_only: bool,
    ) -> Result<(), i32> {
        if self.v3 {
            let (dirs, n) = self.dirs(va);
            let mut pt = root;
            for &off in &dirs[..n] {
                pt = self.pde_child_v3(root, pt, off).ok_or(ENOMEM)?;
            }
            let pte = self.pte(pa, sys, kind, priv_only, read_only);
            self.wr64(pt + ((va >> 12) & 0x1ff) * 8, pte);
        } else {
            let pt_idx = (va >> 12) & 0x1ff;
            let pt = self.prepare_small_pt(root, va, pt_idx, 1)?;
            let pte = self.pte(pa, sys, kind, priv_only, read_only);
            self.wr64(pt + pt_idx * 8, pte);
        }
        Ok(())
    }

    /// Maps one 4 KiB unprivileged read-write page with explicit `NV_MMU_PTE_KIND_*`.
    #[inline(never)]
    pub fn map4k_kind(
        &mut self,
        root: u64,
        va: u64,
        pa: u64,
        sys: bool,
        kind: u8,
    ) -> Result<(), i32> {
        self.map4k_flags(root, va, pa, sys, kind, false, false)
    }

    /// Batched context-buffer mapper: maps `bytes` (4 KiB pages) from `pa` at `va` with explicit
    /// `sys` / `priv_only` / `read_only` flags, caching PD0/PT lookups across 512-entry chunks and
    /// writing MMU v2 PTEs via BAR1 WC burst writes.
    #[inline(never)]
    #[allow(clippy::too_many_arguments)]
    pub fn map4k_range_ctx(
        &mut self,
        root: u64,
        va: u64,
        pa: u64,
        bytes: u64,
        sys: bool,
        priv_only: bool,
        read_only: bool,
    ) -> Result<(), i32> {
        let pages_n = bytes.div_ceil(0x1000);
        if pages_n == 0 || pa == 0 {
            return Ok(());
        }
        let last_off = (pages_n - 1).checked_mul(0x1000).ok_or(EINVAL)?;
        va.checked_add(bytes - 1).ok_or(EINVAL)?;
        va.checked_add(last_off).ok_or(EINVAL)?;
        pa.checked_add(bytes - 1).ok_or(EINVAL)?;
        pa.checked_add(last_off).ok_or(EINVAL)?;
        let flags = if self.v3 {
            0
        } else {
            self.pte(0, sys, 0, priv_only, read_only)
        };
        let mut done = 0u64;
        let mut cached_pd0_key = u64::MAX;
        let mut cached_pd0 = 0u64;
        while done < pages_n {
            let cur_va = va + (done << 12);
            let cur_pa = pa + (done << 12);
            let pt_idx = (cur_va >> 12) & 0x1ff;
            let chunk = (pages_n - done).min(512 - pt_idx);
            if self.v3 {
                let (dirs, n) = self.dirs(cur_va);
                let mut pt = root;
                for &off in &dirs[..n] {
                    pt = self.pde_child_v3(root, pt, off).ok_or(ENOMEM)?;
                }
                for j in 0..chunk {
                    let pte = self.pte(cur_pa + (j << 12), sys, 0, priv_only, read_only);
                    self.wr64(pt + (pt_idx + j) * 8, pte);
                }
            } else {
                let pd0_key = cur_va >> 29;
                let pd0 = if pd0_key == cached_pd0_key {
                    cached_pd0
                } else {
                    let p = self.ensure_pd0(root, cur_va)?;
                    cached_pd0_key = pd0_key;
                    cached_pd0 = p;
                    p
                };
                let pt = self.prepare_small_pt_with_pd0(root, pd0, cur_va, pt_idx, chunk)?;
                self.write_vram_ptes(pt, pt_idx, cur_pa, 0x1000, flags, chunk)?;
            }
            done += chunk;
        }
        Ok(())
    }

    /// Maps `pages_n` contiguous 4 KiB VRAM pages starting at `(va, phys_start)` using MMU v2
    /// 2 MiB huge pages (PD0 low leaf PTE) and 64 KiB big pages (PD0 low Big-PT) wherever aligned,
    /// falling back to 4 KiB Small-PT entries for unaligned head/tail regions.
    #[allow(dead_code)]
    #[inline(never)]
    pub fn map4k_range_vram(
        &mut self,
        root: u64,
        va: u64,
        phys_start: u64,
        pages_n: u64,
        kind: u8,
    ) -> Result<(), i32> {
        self.map4k_range_vram_flags(root, va, phys_start, pages_n, kind, false, false)
    }

    /// Variant of [`Self::map4k_range_vram`] programming explicit MMU v2 `read_only` (bit 6)
    /// and `volatile` (bit 3) PTE attributes.
    #[allow(dead_code)]
    #[inline(never)]
    #[allow(clippy::too_many_arguments)]
    pub fn map4k_range_vram_flags(
        &mut self,
        root: u64,
        va: u64,
        phys_start: u64,
        pages_n: u64,
        kind: u8,
        read_only: bool,
        volatile: bool,
    ) -> Result<(), i32> {
        self.map4k_range_vram_flags_tracked(
            root,
            va,
            phys_start,
            pages_n,
            kind,
            read_only,
            volatile,
        )
        .map_err(|(e, _)| e)
    }

    /// Like [`Self::map4k_range_vram_flags`], returning `Err((errno, written_pages))` on failure
    /// where `written_pages` is the exact count of 4 KiB-equivalent pages whose PTEs were written
    /// before the error (0 if the first writer call rejected before modifying any PTE).
    #[inline(never)]
    #[allow(clippy::too_many_arguments)]
    pub fn map4k_range_vram_flags_tracked(
        &mut self,
        root: u64,
        va: u64,
        phys_start: u64,
        pages_n: u64,
        kind: u8,
        read_only: bool,
        volatile: bool,
    ) -> Result<(), (i32, u64)> {
        if self.v3 {
            let mut v3t = V3RootTables { mem: self, root };
            return fw::v3_set_4k(&mut v3t, root, va, pages_n, true, |i, _| {
                fw::v3_range_pte(phys_start + (i << 12), false, kind, read_only, volatile)
            })
            .map_err(|done| (ENOMEM, done));
        }
        let mut flags = 1u64 | (u64::from(kind) << 56);
        if volatile {
            flags |= 1 << 3;
        }
        if read_only {
            flags |= 1 << 6;
        }
        let mut done = 0u64;
        let mut cached_pd0_key = u64::MAX;
        let mut cached_pd0 = 0u64;
        while done < pages_n {
            let cur_va = va + (done << 12);
            let cur_pa = phys_start + (done << 12);
            let pt_idx = (cur_va >> 12) & 0x1ff;
            let slot_rem = (pages_n - done).min(512 - pt_idx);
            let pd0_key = cur_va >> 29;
            let pd0 = if pd0_key == cached_pd0_key {
                cached_pd0
            } else {
                let p = self.ensure_pd0(root, cur_va).map_err(|e| (e, done))?;
                cached_pd0_key = pd0_key;
                cached_pd0 = p;
                p
            };
            let slot_off = ((cur_va >> 21) & 0xff) * 16;
            let low = self.rd64(pd0 + slot_off);
            let high = self.rd64(pd0 + slot_off + 8);

            // Fast path 1: 2 MiB huge page in PD0 low 8 bytes (0 PT allocs, 1 GPU TLB entry).
            if pt_idx == 0
                && slot_rem == 512
                && (cur_pa & 0x1f_ffff) == 0
                && high == 0
                && (low == 0 || low == SPARSE_PDE || (low & 1) != 0)
            {
                self.wr64(pd0 + slot_off, (cur_pa >> 4) | flags);
                done += 512;
                continue;
            }

            // Fast path 2: 64 KiB big pages in PD0 low Big-PT (32 entries/PD0, 16x fewer TLB entries).
            if (pt_idx & 0xf) == 0 && slot_rem >= 16 && (cur_pa & 0xffff) == 0 {
                let n_big = slot_rem >> 4;
                let big_idx = pt_idx >> 4;
                let big_pt = if (low & 1) != 0 {
                    self.demote_2m_to_64k(root, pd0, slot_off)
                        .map_err(|e| (e, done))?
                } else if (low >> 1) & 3 != 0 {
                    ((low >> 8) & ((1 << 46) - 1)) << 12
                } else {
                    let p = self.alloc_vas_page(root).ok_or((ENOMEM, done))?;
                    if low == SPARSE_PDE && high == 0 {
                        self.fill_ptes(p, 0, 32, SPARSE_PTE);
                    }
                    self.wr64(pd0 + slot_off, pde_vid(p));
                    p
                };
                self.write_vram_ptes(big_pt, big_idx, cur_pa, 0x1_0000, flags, n_big)
                    .map_err(|e| (e, done))?;
                if (high >> 1) & 3 != 0 {
                    let small_pt = ((high >> 8) & ((1 << 46) - 1)) << 12;
                    self.zero_ptes(small_pt, pt_idx, n_big * 16);
                }
                done += n_big * 16;
                continue;
            }

            // Path 3: 4 KiB small pages (if VA/PA share 64 KiB alignment phase, align up to next 64 KiB boundary).
            let chunk = if ((cur_va ^ cur_pa) & 0xffff) == 0 && (pt_idx & 0xf) != 0 {
                slot_rem.min(16 - (pt_idx & 0xf))
            } else {
                slot_rem
            };
            let small_pt = self
                .prepare_small_pt_with_pd0(root, pd0, cur_va, pt_idx, chunk)
                .map_err(|e| (e, done))?;
            self.write_vram_ptes(small_pt, pt_idx, cur_pa, 0x1000, flags, chunk)
                .map_err(|e| (e, done))?;
            done += chunk;
        }
        Ok(())
    }

    /// Maps a slice of 4 KiB coherent system-memory DMA addresses starting at `va` with MMU v2
    /// PTE `kind` (bits 63:56), demoting any overlapping 2 MiB / 64 KiB entries and writing PTEs
    /// via BAR1 WC (or BAR0 fallback).
    #[allow(dead_code)]
    #[inline(never)]
    pub fn map4k_range_sysmem(
        &mut self,
        root: u64,
        va: u64,
        dmas: &[u64],
        kind: u8,
    ) -> Result<(), i32> {
        self.map4k_range_sysmem_flags(root, va, dmas, kind, false, true)
    }

    /// Variant of [`Self::map4k_range_sysmem`] programming explicit MMU v2 `read_only` (bit 6)
    /// and `volatile` (bit 3) PTE attributes.
    #[allow(dead_code)]
    #[inline(never)]
    pub fn map4k_range_sysmem_flags(
        &mut self,
        root: u64,
        va: u64,
        dmas: &[u64],
        kind: u8,
        read_only: bool,
        volatile: bool,
    ) -> Result<(), i32> {
        self.map4k_range_sysmem_flags_tracked(root, va, dmas, kind, read_only, volatile)
            .map_err(|(e, _)| e)
    }

    /// Like [`Self::map4k_range_sysmem_flags`], returning `Err((errno, written_pages))` on failure
    /// where `written_pages` is the exact count of pages whose PTEs were written before the error.
    #[inline(never)]
    pub fn map4k_range_sysmem_flags_tracked(
        &mut self,
        root: u64,
        va: u64,
        dmas: &[u64],
        kind: u8,
        read_only: bool,
        volatile: bool,
    ) -> Result<(), (i32, u64)> {
        if self.v3 {
            let mut v3t = V3RootTables { mem: self, root };
            return fw::v3_set_4k(&mut v3t, root, va, dmas.len() as u64, true, |i, _| {
                fw::v3_range_pte(dmas[i as usize], true, kind, read_only, volatile)
            })
            .map_err(|done| (ENOMEM, done));
        }
        let mut flags = 1u64 | (2 << 1) | (u64::from(kind) << 56);
        if volatile {
            flags |= 1 << 3;
        }
        if read_only {
            flags |= 1 << 6;
        }
        let total = dmas.len() as u64;
        let mut done = 0u64;
        let mut cached_pd0_key = u64::MAX;
        let mut cached_pd0 = 0u64;
        while done < total {
            let cur_va = va + (done << 12);
            let pt_idx = (cur_va >> 12) & 0x1ff;
            let chunk = (total - done).min(512 - pt_idx);
            let pd0_key = cur_va >> 29;
            let pd0 = if pd0_key == cached_pd0_key {
                cached_pd0
            } else {
                let p = self.ensure_pd0(root, cur_va).map_err(|e| (e, done))?;
                cached_pd0_key = pd0_key;
                cached_pd0 = p;
                p
            };
            let pt = self
                .prepare_small_pt_with_pd0(root, pd0, cur_va, pt_idx, chunk)
                .map_err(|e| (e, done))?;
            let slice = &dmas[done as usize..(done + chunk) as usize];
            self.write_sysmem_ptes(pt, pt_idx, slice, flags)
                .map_err(|e| (e, done))?;
            done += chunk;
        }
        Ok(())
    }

    /// Marks all unmapped entries in `[va, va + len)` as MMU v2 sparse (`SPARSE_PDE` / `SPARSE_PTE`,
    /// `VOL = 1, VALID = 0`), using 512 MiB PD1 and 2 MiB PD0 sparse entries wherever aligned so
    /// multi-gigabyte Vulkan sparse pools require only a handful of page-table writes.
    #[inline(never)]
    pub fn sparsify_range(&mut self, root: u64, va: u64, len: u64) -> Result<(), i32> {
        let mut cur_va = va & !0xfff;
        let mut rem = len.div_ceil(0x1000).saturating_mul(0x1000);
        if self.v3 {
            let mut v3t = V3RootTables { mem: self, root };
            return fw::v3_sparsify(&mut v3t, root, cur_va, rem >> 12).map_err(|_| ENOMEM);
        }
        while rem > 0 {
            // Fast path 1: 512 MiB aligned PD1 sparse entry.
            if (cur_va & 0x1fff_ffff) == 0 && rem >= 0x2000_0000 {
                let pd1 = self.ensure_pd1(root, cur_va)?;
                let idx = (cur_va >> 29) & 0x1ff;
                let e = self.rd64(pd1 + idx * 8);
                if e == 0 {
                    self.wr64(pd1 + idx * 8, SPARSE_PDE);
                    cur_va += 0x2000_0000;
                    rem -= 0x2000_0000;
                    continue;
                } else if e == SPARSE_PDE {
                    cur_va += 0x2000_0000;
                    rem -= 0x2000_0000;
                    continue;
                }
            }

            // Fast path 2: 2 MiB aligned PD0 sparse DUAL_PDE entry.
            let pd0 = self.ensure_pd0(root, cur_va)?;
            let slot_off = ((cur_va >> 21) & 0xff) * 16;
            let low = self.rd64(pd0 + slot_off);
            let high = self.rd64(pd0 + slot_off + 8);
            if (cur_va & 0x1f_ffff) == 0 && rem >= 0x20_0000 {
                if low == 0 && high == 0 {
                    self.wr64(pd0 + slot_off, SPARSE_PDE);
                    cur_va += 0x20_0000;
                    rem -= 0x20_0000;
                    continue;
                } else if low == SPARSE_PDE && high == 0 {
                    cur_va += 0x20_0000;
                    rem -= 0x20_0000;
                    continue;
                }
            }

            let pt_idx = (cur_va >> 12) & 0x1ff;
            let slot_pages = (rem >> 12).min(512 - pt_idx);
            if low == SPARSE_PDE && high == 0 {
                let step = slot_pages << 12;
                cur_va += step;
                rem -= step;
                continue;
            }

            // Fast path 3: 64 KiB aligned Big-PT sparse entries when no Small-PT is present.
            if (pt_idx & 0xf) == 0 && slot_pages >= 16 && high == 0 && (low & 1) == 0 {
                let n_big = slot_pages >> 4;
                let big_idx = pt_idx >> 4;
                let big_pt = if (low >> 1) & 3 != 0 {
                    ((low >> 8) & ((1 << 46) - 1)) << 12
                } else {
                    let p = self.alloc_vas_page(root).ok_or(ENOMEM)?;
                    self.wr64(pd0 + slot_off, pde_vid(p));
                    p
                };
                for bi in big_idx..big_idx + n_big {
                    if self.rd64(big_pt + bi * 8) == 0 {
                        self.wr64(big_pt + bi * 8, SPARSE_PTE);
                    }
                }
                let step = (n_big * 16) << 12;
                cur_va += step;
                rem -= step;
                continue;
            }

            // Path 4: 4 KiB Small-PT sparse entries (preserve any already-valid PTEs).
            if (low & 1) != 0 {
                let step = slot_pages << 12;
                cur_va += step;
                rem -= step;
                continue;
            }
            let chunk = if (pt_idx & 0xf) != 0 && high == 0 {
                slot_pages.min(16 - (pt_idx & 0xf))
            } else {
                slot_pages
            };
            let small_pt = self.prepare_small_pt(root, cur_va, pt_idx, chunk)?;
            for i in pt_idx..pt_idx + chunk {
                if self.rd64(small_pt + i * 8) == 0 {
                    self.wr64(small_pt + i * 8, SPARSE_PTE);
                }
            }
            let step = chunk << 12;
            cur_va += step;
            rem -= step;
        }
        Ok(())
    }

    /// Clears all sparse and valid entries in `[va, va + len)` back to `0` (`INVALID`) when a
    /// `FLAG_SPARSE` virtual range is freed. Propagates any page-table allocation error when
    /// splitting a partial 512 MiB / 2 MiB / 64 KiB entry so the caller preserves the reservation.
    #[inline(never)]
    pub fn unsparsify_range(&mut self, root: u64, va: u64, len: u64) -> Result<(), i32> {
        let page_off = va & 0xfff;
        let mut cur_va = va & !0xfff;
        let mut rem = page_off
            .saturating_add(len)
            .div_ceil(0x1000)
            .saturating_mul(0x1000);
        if self.v3 {
            let mut v3t = V3RootTables { mem: self, root };
            return fw::v3_unsparsify(&mut v3t, root, cur_va, rem >> 12).map_err(|_| ENOMEM);
        }
        while rem > 0 {
            let pd1_rem = 0x2000_0000 - (cur_va & 0x1fff_ffff);
            let Some(pd1) = self.find_pd1(root, cur_va) else {
                let step = rem.min(pd1_rem);
                cur_va += step;
                rem -= step;
                continue;
            };
            let pd1_idx = (cur_va >> 29) & 0x1ff;
            let pd1_e = self.rd64(pd1 + pd1_idx * 8);
            if pd1_e == 0 {
                let step = rem.min(pd1_rem);
                cur_va += step;
                rem -= step;
                continue;
            }
            if pd1_e == SPARSE_PDE {
                if (cur_va & 0x1fff_ffff) == 0 && rem >= 0x2000_0000 {
                    self.wr64(pd1 + pd1_idx * 8, 0);
                    self.invalidate_pd0_cache_va(root, cur_va);
                    cur_va += 0x2000_0000;
                    rem -= 0x2000_0000;
                    continue;
                }
                self.ensure_pd0(root, cur_va)?;
            }
            let slot_rem_bytes = 0x20_0000 - (cur_va & 0x1f_ffff);
            let step = rem.min(slot_rem_bytes);
            if let Some(pd0) = self.find_pd0(root, cur_va) {
                let slot_off = ((cur_va >> 21) & 0xff) * 16;
                let low = self.rd64(pd0 + slot_off);
                let high = self.rd64(pd0 + slot_off + 8);
                if low == SPARSE_PDE && high == 0 {
                    if (cur_va & 0x1f_ffff) == 0 && step == 0x20_0000 {
                        self.wr64(pd0 + slot_off, 0);
                    } else {
                        let small_pt = self.prepare_small_pt(
                            root,
                            cur_va,
                            (cur_va >> 12) & 0x1ff,
                            step >> 12,
                        )?;
                        self.zero_ptes(small_pt, (cur_va >> 12) & 0x1ff, step >> 12);
                    }
                    cur_va += step;
                    rem -= step;
                    continue;
                }
            }
            self.unmap4k_range_opt(root, cur_va, step >> 12, false)?;
            cur_va += step;
            rem -= step;
        }
        Ok(())
    }

    /// Splits the 2 MiB leaf or 64 KiB entry that `end`, the end of an MMU v2 range to unmap, cuts through. The
    /// translations stay the same. `keep_sparse`: a sparse 64 KiB entry stays whole.
    #[inline(never)]
    fn split_unmap_end(&mut self, root: u64, end: u64, keep_sparse: bool) -> Result<(), i32> {
        let pt_idx = (end >> 12) & 0x1ff;
        if pt_idx == 0 {
            return Ok(());
        }
        let Some(pd0) = self.find_pd0(root, end) else {
            return Ok(());
        };
        let low = self.rd64(pd0 + ((end >> 21) & 0xff) * 16);
        let mut cut = (low & 1) != 0;
        if !cut && (low >> 1) & 3 != 0 && pt_idx & 0xf != 0 {
            let big_pt = ((low >> 8) & ((1 << 46) - 1)) << 12;
            let entry = self.rd64(big_pt + (pt_idx >> 4) * 8);
            cut = (entry & 1) != 0 || (entry == SPARSE_PTE && !keep_sparse);
        }
        if cut {
            self.prepare_small_pt_with_pd0(root, pd0, end, pt_idx, 1)?;
        }
        Ok(())
    }

    /// Clears `pages_n` 4 KiB-equivalent VA pages starting at `va` across 2 MiB leaf PTEs,
    /// 64 KiB Big-PTs, and 4 KiB Small-PTs (demoting cleanly on partial unmaps). When
    /// `restore_sparse` is true, unmapped entries revert to `SPARSE_PTE` (`0x8`) instead of `0`.
    /// Propagates demotion allocation errors on partial unmaps while keeping whole-leaf clears
    /// allocation-free. After such an error the whole range is still mapped: only the pages the range's ends cut
    /// through need a table, the end's is made first and the start's before the first clear. `EINVAL`, with nothing
    /// changed, for a range whose end is not a 64-bit address.
    #[inline(never)]
    pub fn unmap4k_range_opt(
        &mut self,
        root: u64,
        va: u64,
        pages_n: u64,
        restore_sparse: bool,
    ) -> Result<(), i32> {
        // An empty range has no end to split at.
        if pages_n == 0 {
            return Ok(());
        }
        let end = pages_n
            .checked_mul(0x1000)
            .and_then(|bytes| va.checked_add(bytes))
            .ok_or(EINVAL)?;
        if self.v3 {
            let fill = if restore_sparse {
                mmu_v3::make_sparse_pte()
            } else {
                0
            };
            let mut v3t = V3RootTables { mem: self, root };
            return fw::v3_set_4k(&mut v3t, root, va, pages_n, false, |_, _| fill)
                .map_err(|_| ENOMEM);
        }
        self.split_unmap_end(root, end, restore_sparse)?;
        let fill_val = if restore_sparse { SPARSE_PTE } else { 0 };
        let mut done = 0u64;
        let mut cached_pd0_key = u64::MAX;
        let mut cached_pd0: Option<u64> = None;
        while done < pages_n {
            let cur_va = va + (done << 12);
            let pt_idx = (cur_va >> 12) & 0x1ff;
            let chunk = (pages_n - done).min(512 - pt_idx);
            let pd0_key = cur_va >> 29;
            let pd0_opt = if pd0_key == cached_pd0_key {
                cached_pd0
            } else {
                let p = self.find_pd0(root, cur_va);
                cached_pd0_key = pd0_key;
                cached_pd0 = p;
                p
            };
            if let Some(pd0) = pd0_opt {
                let slot_off = ((cur_va >> 21) & 0xff) * 16;
                let low = self.rd64(pd0 + slot_off);
                let high = self.rd64(pd0 + slot_off + 8);
                if (low & 1) != 0 {
                    if pt_idx == 0 && chunk == 512 {
                        self.wr64(pd0 + slot_off, fill_val);
                    } else {
                        let small_pt = self.demote_2m_to_4k(root, pd0, slot_off)?;
                        self.fill_ptes(small_pt, pt_idx, chunk, fill_val);
                    }
                } else {
                    let mut created_small = false;
                    if (low >> 1) & 3 != 0 {
                        let big_pt = ((low >> 8) & ((1 << 46) - 1)) << 12;
                        let b0 = pt_idx >> 4;
                        let b1 = (pt_idx + chunk - 1) >> 4;
                        for bi in b0..=b1 {
                            let b_start = bi * 16;
                            let b_end = b_start + 16;
                            let u_start = pt_idx.max(b_start);
                            let u_end = (pt_idx + chunk).min(b_end);
                            if u_start == b_start && u_end == b_end {
                                self.wr64(big_pt + bi * 8, if high == 0 { fill_val } else { 0 });
                            } else {
                                let entry = self.rd64(big_pt + bi * 8);
                                if (entry & 1) != 0 {
                                    let small_pt = self
                                        .pde_child(root, pd0, slot_off + 8, false)
                                        .ok_or(ENOMEM)?;
                                    created_small = true;
                                    self.demote_64k_to_4k(big_pt, small_pt, bi)?;
                                    self.fill_ptes(small_pt, u_start, u_end - u_start, fill_val);
                                } else if entry == SPARSE_PTE && !restore_sparse {
                                    let small_pt = self
                                        .pde_child(root, pd0, slot_off + 8, false)
                                        .ok_or(ENOMEM)?;
                                    created_small = true;
                                    self.fill_ptes(small_pt, b_start, 16, SPARSE_PTE);
                                    self.wr64(big_pt + bi * 8, 0);
                                    self.zero_ptes(small_pt, u_start, u_end - u_start);
                                }
                            }
                        }
                    }
                    let cur_high = if high != 0 {
                        high
                    } else if created_small {
                        self.rd64(pd0 + slot_off + 8)
                    } else {
                        0
                    };
                    if (cur_high >> 1) & 3 != 0 {
                        let small_pt = ((cur_high >> 8) & ((1 << 46) - 1)) << 12;
                        self.fill_ptes(small_pt, pt_idx, chunk, fill_val);
                    }
                }
            }
            done += chunk;
        }
        Ok(())
    }

    /// Clears `pages_n` 4 KiB-equivalent VA pages starting at `va` to `0` (`INVALID`).
    #[inline(never)]
    pub fn unmap4k_range(&mut self, root: u64, va: u64, pages_n: u64) -> Result<(), i32> {
        self.unmap4k_range_opt(root, va, pages_n, false)
    }

    /// `va`'s small-page entry in the space `root`, read-only (`fw::walk_4k`).
    #[inline(never)]
    pub fn probe4k(&self, root: u64, va: u64) -> (u32, u64, u64) {
        let (dirs, n) = self.dirs(va);
        fw::walk_4k(&dirs[..n], root, va, |a| self.rd64(a), |e| self.pde_target(e))
    }

    /// Clears one 4 KiB PTE at `va` in the kernel-managed space `root` if mapped.
    #[allow(dead_code)]
    #[inline(never)]
    pub fn unmap4k(&mut self, root: u64, va: u64) {
        if self.v3 {
            let (dirs, n) = self.dirs(va);
            let mut pt = root;
            for &off in &dirs[..n] {
                let Some(child) = self.pde_target(self.rd64(pt + off)) else {
                    return;
                };
                pt = child;
            }
            self.wr64(pt + ((va >> 12) & 0x1ff) * 8, 0);
        } else {
            let _ = self.unmap4k_range(root, va, 1);
        }
    }

    /// `GspStaticConfigInfo.engineCaps` by `NV2080_ENGINE_TYPE` (on an RTX 3090: GR0 1, COPY0..4 9..0xd, NVDEC0
    /// 0x13, NVENC0 0x1b, SW 0x22, SEC2 0x26, OFA 0x33). On the RTX 3090 NVIDIA's kernel side exposes all but SEC2 and
    /// COPY4 (its GET_ENGINES_V2 and CE_GET_ALL_CAPS answers on that card; CE4 work faults with RC 71 when a client
    /// uses it); with `ce_class_db` the rule is `ExposurePolicy::ClassDatabase` (SEC2 only with `sec2_class`).
    pub fn exposed_engines(&self) -> nv_rs_core::gpu::gsp_split_turing::ExposedEngines {
        use nv_rs_core::gpu::gsp_split_turing::{ExposedEngines, ExposurePolicy};
        let policy = if self.ce_class_db {
            ExposurePolicy::ClassDatabase {
                stubbed_ce_mask: self.ce_stubbed,
                sec2_class: self.sec2_class,
            }
        } else {
            ExposurePolicy::LegacySplit
        };
        ExposedEngines::from_report(&self.info.engine_caps, policy)
    }
}

struct V3RootTables<'a> {
    mem: &'a mut Ga10xMem,
    root: u64,
}

impl fw::V3Tables for V3RootTables<'_> {
    fn rd64(&self, pa: u64) -> u64 {
        Ga10xMem::rd64(self.mem, pa)
    }
    fn wr64(&mut self, pa: u64, v: u64) {
        Ga10xMem::wr64(self.mem, pa, v)
    }
    fn alloc_table(&mut self) -> Option<u64> {
        self.mem.alloc_vas_page(self.root)
    }
    fn tables_in_vidmem(&self) -> bool {
        !self.mem.zero_fb
    }
}

/// A heap buffer for one GSP-RM parameter block (kept off the stack).
pub(crate) fn params(len: usize) -> Result<Bytes, i32> {
    Bytes::zeroed(len.max(16))
}

impl fw::Bar1RootIo for Ga10xMem {
    fn read_reg(&self, reg: u32) -> u32 {
        self.regs.rd(reg)
    }

    fn write_reg(&self, reg: u32, value: u32) {
        self.regs.wr(reg, value)
    }

    fn flush_writes(&self) {
        unsafe { nv_rs_pci_context_wc_flush() }
    }

    fn read_fb32(&self, addr: u64) -> u32 {
        self.rd32(addr)
    }

    fn read_root(&self, addr: u64) -> u64 {
        self.rd64(addr)
    }

    fn write_root(&self, addr: u64, entry: u64) {
        self.wr64(addr, entry)
    }

    fn poll_bind(&self, done: impl FnMut() -> bool) -> bool {
        crate::ga10x_gsp::poll_busy(200_000, done)
    }

    fn invalidate_wait(&self) -> Result<(), i32> {
        Ga10xMem::invalidate_wait(self)
    }
}

impl crate::bar1_dynamic_hw::DynBar1Io for Ga10xMem {
    fn hw_live(&self) -> bool {
        self.bar1_hw_live()
    }

    fn read64_checked(&self, phys: u64) -> Result<u64, nv_rs_abi::NvStatus> {
        self.try_rd64(phys)
    }

    fn write64_checked(&self, phys: u64, value: u64) -> Result<(), (nv_rs_abi::NvStatus, bool)> {
        self.try_wr64(phys, value)
    }

    fn alloc_pt_page(&mut self) -> Option<u64> {
        self.alloc_top(0x1000, 0x1000)
    }

    fn free_pt_page(&mut self, phys: u64) {
        self.free(phys, 0x1000);
    }

    fn invalidate_bar1(&self, pde3: u64) -> Result<(), nv_rs_abi::NvStatus> {
        use nv_rs_core::rmapi::status;
        if self.regs.0.is_null() || pde3 == 0 {
            return Err(status::INVALID_STATE);
        }
        let map_err = |e: i32| {
            if e == ETIMEDOUT {
                status::TIMEOUT
            } else {
                status::INVALID_STATE
            }
        };
        self.fb_flush().map_err(map_err)?;
        self.bar1_invalidate.issue(self, pde3).map_err(map_err)?;
        self.fb_flush().map_err(map_err)?;
        Ok(())
    }
}

/// R580 kmemsysCacheOp_GH100 / kmemsysDoCacheOp_GH100, FB_CACHE_SYSTEM_MEMORY.
/// Each read starts one operation. Wait for its ticket before the next
/// read. The VF register pair is relative to FULL_PHYS_OFFSET (dev_vm.h).
fn evict_sysmem_l2(mut read: impl FnMut(u32) -> u32) -> bool {
    const FLUSH_DIRTY: u32 = 0x10_f810;
    const INVALIDATE_SYSMEM: u32 = 0xb8_0000 + 0x0f10;
    for reg in [fw::XAL_UFLUSH_FB_FLUSH, FLUSH_DIRTY, INVALIDATE_SYSMEM] {
        if !fw::xal_fb_flush_wait(
            read(reg),
            || read(reg + 4),
            crate::ga10x_gsp::now_ns,
            || crate::ga10x_gsp::busy_us(1),
        ) {
            return false;
        }
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    unsafe extern "C" {
        fn fixture_pci_create() -> *mut c_void;
        fn fixture_pci_close(pci: *mut c_void) -> i32;
    }

    #[test]
    fn zero_fb_eviction_orders_tickets_and_stops_on_bus_loss() {
        let expected = [
            0x10f800, 0x10f804, 0x10f804, 0x10f810, 0x10f814, 0x10f814,
            0xb80f10, 0xb80f14, 0xb80f14,
        ];
        for fail_at in 0..=expected.len() {
            let mut i = 0;
            let ok = evict_sysmem_l2(|reg| {
                assert_eq!(reg, expected[i]);
                let value = if i == fail_at { u32::MAX } else { [7, 0x8000_0007, 8][i % 3] };
                i += 1;
                value
            });
            assert_eq!(ok, fail_at == expected.len());
            assert_eq!(i, (fail_at + 1).min(expected.len()));
        }
    }

    #[test]
    fn zero_fb_sysmem_pool_init_vas_map_probe_and_teardown() {
        let pci = unsafe { fixture_pci_create() };
        assert!(!pci.is_null());
        let mut sys = unsafe { core::mem::zeroed::<crate::ga10x_objects::SysPool>() };
        sys.open(pci, 0x10000).expect("open test syspool");

        let mut mem = unsafe { core::mem::zeroed::<Ga10xMem>() };
        let info = fw::StaticInfo {
            fb_length: 0,
            heap_base: 0,
            heap_limit: 0,
            ..Default::default()
        };
        // A 4 KiB GR request on a 64 KiB host must satisfy both alignments.
        for align in [0, 0x800, 0x3000] {
            assert_eq!(sys.alloc_dma_buf_aligned(&mut mem.sys_pool, 0x1000, align), Err(EINVAL));
        }
        for align in [0x1000, 0x10000] {
            sys.alloc_dma_buf_aligned(&mut mem.sys_pool, 0x1000, align).unwrap();
            assert_eq!(mem.sys_pool.backing.alignment, 0x10000);
            assert_eq!(mem.sys_pool.addr() & 0xffff, 0);
            sys.free_dma_buf(&mut mem.sys_pool);
        }
        mem.init_zero_fb_sized(pci, info, true, false, &mut sys, 1 << 20)
            .expect("init_zero_fb");
        assert!(mem.zero_fb);
        assert_eq!(mem.sys_pool.backing.alignment, 0x10000);
        assert_eq!(mem.bar1_mapped, 0);
        assert_eq!(mem.bar1_doorbell, 0);
        assert!(mem.client_base > mem.client_last);
        assert!(mem.int_floor != 0);
        assert_eq!(mem.int_top - mem.int_floor, 1 << 20);

        // Allocation, fill, read/write, and out-of-range refusal stay inside sysmem pool.
        let buf = mem.alloc(0x2000, 0x1000).expect("alloc from zero_fb pool");
        mem.fill(buf, 0xdead_beef, 0x2000).expect("fill zero_fb buf");
        assert_eq!(mem.rd32(buf), 0xdead_beef);
        assert_eq!(mem.try_rd32(buf + 0x1ffc), Ok(0xdead_beef));
        assert_eq!(mem.try_rd32(0), Err(EINVAL));
        // No usable XAL transport: a retired channel cannot be recycled.
        let used = mem.int_used;
        mem.retire_channel_pages(&[(buf, 0x2000)]);
        assert_eq!(mem.int_used, used);
        let next = mem.alloc(0x1000, 0x1000).unwrap();
        assert_ne!(next, buf);
        mem.free(next, 0x1000);
        mem.free(buf, 0x2000);

        // Page tables come from the window only, from its top down, zeroed, until it is full.
        assert_eq!(mem.alloc_pt(), None);
        let (free, top) = (mem.int_used, mem.int_top);
        mem.pt_wc = true;
        mem.pt_wc_floor = top - (70 << 12);
        mem.fill(top - 0x1000, u32::MAX, 0x1000).unwrap();
        for i in 1..=70u64 {
            let page = mem.alloc_pt().expect("a page in the window");
            assert_eq!(page, top - (i << 12));
            assert_eq!(mem.rd32(page + 0xffc), 0);
        }
        assert_eq!(mem.alloc_pt(), None);
        mem.free(top - 0x5000, 0x1000);
        assert_eq!(mem.alloc_pt(), Some(top - 0x5000));
        mem.free(top - (70 << 12), 70 << 12);
        assert_eq!(mem.int_used, free);
        mem.pt_wc = false;

        // Server-reserved VAS PDEs use GMMU_APERTURE_SYS_COH (4) and coherent-sysmem v3 PDEs.
        let mut params = [0u8; 0xb8];
        let root = mem.vas_server_pdes(&mut params).expect("vas_server_pdes");
        assert_eq!(fw::rd32(&params, 0x20), Ok(5));
        for i in 0..5 {
            assert_eq!(fw::rd32(&params, 0x28 + 24 * i + 16), Ok(4));
        }

        // Map a 4 KiB coherent sysmem page in the v3 page tree and verify PDE + PTE via probe4k.
        let va = 0x1000_0000u64;
        let target_dma = 0x2_0000_4000u64;
        mem.map4k_range_sysmem(root, va, &[target_dma], 0)
            .expect("map4k_range_sysmem on zero_fb");
        let pd4_entry = mem.rd64(root);
        assert_eq!(
            pd4_entry & mmu_v3::PDE_APERTURE_SYSTEM_NON_COHERENT_MEMORY,
            mmu_v3::PDE_APERTURE_SYSTEM_COHERENT_MEMORY
        );
        let (lvl, pte, _) = mem.probe4k(root, va);
        assert_eq!(lvl, 5);
        assert_ne!(pte & mmu_v3::PTE_VALID_TRUE, 0);
        assert_eq!((pte >> 1) & 3, 2); // coherent sysmem aperture

        // `fini()` releases CPU bitmap and clears `sys_cpu` while retaining `sys_pool` until GSP stop.
        mem.fini();
        assert!(mem.sys_pool.live);
        assert_eq!(mem.try_rd32(root), Err(EINVAL));
        mem.free_sys_pool_after_gsp_stop(&mut sys);
        assert!(!mem.sys_pool.live);
        assert!(sys.close());
        assert_eq!(unsafe { fixture_pci_close(pci) }, 0);
    }

    #[test]
    fn map4k_range_ctx_matches_scalar_v2_and_v3_across_2m_boundary() {
        // SAFETY: `fixture_pci_create` returns a freshly allocated host test PCI handle (or null,
        // checked below) paired with `fixture_pci_close` at the end of this test.
        let pci = unsafe { fixture_pci_create() };
        assert!(!pci.is_null());
        let info = fw::StaticInfo {
            fb_length: 0,
            heap_base: 0,
            heap_limit: 0,
            ..Default::default()
        };
        // Cross the 2 MiB boundary (pt_idx = 508..512, then 0..6) with a partial tail length.
        let va = 0x0000_7ff8_001f_c000u64;
        let pa = 0x0000_0002_0000_0000u64;
        let bytes = 9u64 * 0x1000 + 0x123;
        let pages_n = bytes.div_ceil(0x1000);

        for (v3, sys_flag, priv_only, read_only) in [
            (false, false, true, false),
            (false, false, true, true),
            (false, true, true, true),
            (false, false, false, false),
            (true, true, true, true),
        ] {
            // SAFETY: `SysPool` consists solely of raw pointers, integers, booleans, and
            // zero-valid POD structs/arrays (`LinuxDma`, `[DmaBuf; _]`, `[[u64; _]; _]`) where
            // all-zeros represents a closed empty pool before `SysPool::open`.
            let mut sys_pool = unsafe { core::mem::zeroed::<crate::ga10x_objects::SysPool>() };
            sys_pool.open(pci, 0x10000).expect("open test syspool");
            // SAFETY: `Ga10xMem` consists solely of raw pointers, integers, booleans, arrays,
            // zero-valid POD structs (`Regs`, `StaticInfo`, `DmaBuf`), and `#[repr(u8)]` enums
            // with valid 0 discriminants (`SysmembarFlush`, `Bar1Invalidate`), initialized via
            // `init_zero_fb_sized` immediately below.
            let mut mem = unsafe { core::mem::zeroed::<Ga10xMem>() };
            mem.init_zero_fb_sized(pci, info, v3, false, &mut sys_pool, 1 << 20)
                .expect("init_zero_fb");
            let [root_s, root_b] = [(); 2].map(|()| {
                let root = mem.alloc(0x1000, 0x1000).unwrap();
                mem.register_vas_pages(root, &[root]).unwrap();
                root
            });

            let mut off = 0u64;
            while off < bytes {
                mem.map4k_flags(
                    root_s,
                    va + off,
                    pa + off,
                    sys_flag,
                    0,
                    priv_only,
                    read_only,
                )
                .unwrap();
                off += 0x1000;
            }
            mem.map4k_range_ctx(root_b, va, pa, bytes, sys_flag, priv_only, read_only)
                .unwrap();

            for i in 0..pages_n {
                let cur_va = va + (i << 12);
                let (ls, ps, _) = mem.probe4k(root_s, cur_va);
                let (lb, pb, _) = mem.probe4k(root_b, cur_va);
                assert_eq!(lb, ls, "v3={v3} page {i} level mismatch");
                assert_eq!(pb, ps, "v3={v3} page {i} PTE mismatch");
            }
            // Cross a 512 MiB PD0 boundary (`cur_va >> 29` changes mid-call) so cached PD0
            // refresh is exercised against scalar `map4k_flags`.
            let va_512m = 0x0000_7ff8_1fff_c000u64;
            let pa_512m = 0x0000_0002_1000_0000u64;
            let bytes_512m = 8u64 * 0x1000;
            assert_ne!(va_512m >> 29, (va_512m + bytes_512m - 1) >> 29);
            for i in 0..8u64 {
                mem.map4k_flags(
                    root_s,
                    va_512m + (i << 12),
                    pa_512m + (i << 12),
                    sys_flag,
                    0,
                    priv_only,
                    read_only,
                )
                .unwrap();
            }
            mem.map4k_range_ctx(
                root_b, va_512m, pa_512m, bytes_512m, sys_flag, priv_only, read_only,
            )
            .unwrap();
            for i in 0..8u64 {
                let cur_va = va_512m + (i << 12);
                let (ls, ps, _) = mem.probe4k(root_s, cur_va);
                let (lb, pb, _) = mem.probe4k(root_b, cur_va);
                assert_eq!(lb, ls, "v3={v3} 512M-crossing page {i} level mismatch");
                assert_eq!(pb, ps, "v3={v3} 512M-crossing page {i} PTE mismatch");
            }
            // Exercise a full 512-entry (2 MiB aligned) burst plus a 5-page partial following
            // chunk and verify adjacent unmapped entries on both sides remain untouched.
            let va_2m = 0x0000_7ff8_4000_0000u64;
            let pa_2m = 0x0000_0002_2000_0000u64;
            let pages_2m = 517u64;
            let bytes_2m = pages_2m * 0x1000;
            for i in 0..pages_2m {
                mem.map4k_flags(
                    root_s,
                    va_2m + (i << 12),
                    pa_2m + (i << 12),
                    sys_flag,
                    0,
                    priv_only,
                    read_only,
                )
                .unwrap();
            }
            mem.map4k_range_ctx(
                root_b, va_2m, pa_2m, bytes_2m, sys_flag, priv_only, read_only,
            )
            .unwrap();
            for i in 0..pages_2m {
                let cur_va = va_2m + (i << 12);
                let (ls, ps, _) = mem.probe4k(root_s, cur_va);
                let (lb, pb, _) = mem.probe4k(root_b, cur_va);
                assert_eq!(lb, ls, "v3={v3} 2M+tail page {i} level mismatch");
                assert_eq!(pb, ps, "v3={v3} 2M+tail page {i} PTE mismatch");
            }
            let (_, before_pte, _) = mem.probe4k(root_b, va_2m - 0x1000);
            let (_, after_pte, _) = mem.probe4k(root_b, va_2m + (pages_2m << 12));
            assert_eq!(before_pte, 0, "v3={v3} entry before 2M burst must stay unmapped");
            assert_eq!(after_pte, 0, "v3={v3} entry after 2M+tail burst must stay unmapped");
            // No-op on zero bytes or zero pa; EINVAL on aligned or unaligned va/pa overflow
            // with zero partial table allocations.
            let used = mem.int_used;
            assert_eq!(
                mem.map4k_range_ctx(root_b, 0x2000, 0x4000, 0, false, true, false),
                Ok(())
            );
            assert_eq!(
                mem.map4k_range_ctx(root_b, 0x2000, 0, 0x4000, false, true, false),
                Ok(())
            );
            assert_eq!(
                mem.map4k_range_ctx(root_b, 0x2000, u64::MAX - 0x0fff, 0x2000, false, true, false),
                Err(EINVAL)
            );
            assert_eq!(
                mem.map4k_range_ctx(root_b, u64::MAX - 0x0fff, 0x4000, 0x2000, false, true, false),
                Err(EINVAL)
            );
            assert_eq!(
                mem.map4k_range_ctx(
                    root_b,
                    0xffff_ffff_ffff_e800,
                    0x4000,
                    0x2000,
                    false,
                    true,
                    false
                ),
                Err(EINVAL)
            );
            assert_eq!(
                mem.map4k_range_ctx(
                    root_b,
                    0x2000,
                    0xffff_ffff_ffff_f800,
                    0x1000,
                    false,
                    true,
                    false
                ),
                Err(EINVAL)
            );
            assert_eq!(
                mem.map4k_range_ctx(
                    root_b,
                    0x2000,
                    0xffff_ffff_ffff_e800,
                    0x2000,
                    false,
                    true,
                    false
                ),
                Err(EINVAL)
            );
            assert_eq!(mem.int_used, used);

            mem.fini();
            mem.free_sys_pool_after_gsp_stop(&mut sys_pool);
            assert!(sys_pool.close());
        }
        // SAFETY: `pci` is the live fixture handle created above and all pools/mappings using it
        // have been torn down.
        assert_eq!(unsafe { fixture_pci_close(pci) }, 0);
    }
}
