//! The UVM kernel channel of a GA10x/AD10x GPU run by GSP-RM (managed plan step B): built with `ga10x_kchan` from
//! `nv_rs_core::gpu::uvm_kchan::SPEC`, initialised as stock initialises a CE channel, and used one push at a time
//! ([`push_wait`]). The consumers are the replayable fault servicer's replays and cancels (`uvm_hal_turing_*`
//! through `nv_rs_core::gpu::uvm_push`).
//!
//! Stock (615.71.09, `kernel-open/nvidia-uvm`): `channel_init` (`uvm_channel.c:2530-2570`) pushes the CE's
//! `init` (SET_OBJECT of the CE class) and the host's `init` (SET_OBJECT GP100_UVM_SW on the SW subchannel) and waits;
//! `uvm_channel_end_push` (`:1492-1600`) appends the tracking semaphore release (always a SYS membar,
//! `uvm_channel_tracking_semaphore_release`, `:1053-1063`); `internal_channel_submit_work` (`:984-1015`) writes the
//! GPFIFO entry, `mb()`, then `uvm_hal_turing_host_write_gpu_put` (`uvm_turing_host.c:222-235`) writes GP_PUT,
//! `wmb()`, and the work-submit token to `NVC361_NOTIFY_CHANNEL_PENDING` of the usermode region (`nv_gpu_ops.c:5727`,
//! BAR0 VF + 0x30000 on Turing through Ada, `kern_gpu_tu102.c:284-296`). The deviations of the layout are
//! listed in `nv_rs_core::gpu::uvm_kchan`.
//!
//! Off by default (`uvm_kchan=0`). Turing through Ada only (`!mem.v3`): Hopper and later ring the doorbell elsewhere.
//! [`bring_up`] runs in the GPU's boot before it is published, where nothing else reaches the GPU; the other functions
//! run under the RM API node lock, which also keeps the GPU from being freed.

use core::sync::atomic::{fence, Ordering};

use crate::ga10x::Ga10xGpu;
use crate::ga10x_gsp::{self, EINVAL, EIO, EOPNOTSUPP, ETIMEDOUT};
use crate::ga10x_kchan::{self as kc, KchanConfig, KchanNotes, KernelCeChannel};
use nv_rs_core::fifo::USERD_GP_PUT;
use nv_rs_core::gpu::uvm_kchan as uk;
use nv_rs_core::gpu::uvm_push::{self, GpfifoSync, Push, PushError, Sink};

unsafe extern "C" {
    fn nv_rs_uvm_kchan_enabled() -> bool;
}

/// How long a push may take: `GPU_TIMEOUT_DEFAULT` in graphics mode (`osGetTimeoutParams`, `os.c`), the bound stock's
/// `uvm_push_wait` would report a channel error after (`uvm_channel_check_errors`).
const PUSH_TIMEOUT_US: u64 = 4_000_000;

/// The channel of one GPU and its push state. Valid all-zero (no channel).
pub(crate) struct UvmKchan {
    pub ch: KernelCeChannel,
    /// `cpu_put`: the GPFIFO entry of the next push.
    cpu_put: u32,
    /// `tracking_sem.queued_value` and the completed value last read.
    queued: u64,
    completed: u64,
    /// Built and initialised: pushes may go.
    ready: bool,
    /// A push did not complete: nothing more is pushed until the channel is built again.
    broken: bool,
}

fn slot(g: &mut Ga10xGpu) -> &mut KernelCeChannel {
    &mut g.uvm_kchan.ch
}

static CFG: KchanConfig = KchanConfig {
    spec: uk::SPEC,
    request_userd_sysmem: true,
    slot,
    pick_ce: kc::pick_first_async_ce,
    notes: KchanNotes {
        copy_engine: b"uvm kchan: copy engine (rm_engine_type, runlist, pbdma, grce)\0",
        chosen: b"uvm kchan: chosen (ce, runlist, pbdma, rm_engine_type)\0",
        rpc: b"uvm kchan: rpc (step, object or cmd, status, errno)\0",
        mapped: b"uvm kchan: mapped (first dma, runs, pages, cache)\0",
        built: b"uvm kchan: built (chid, tsg, token, vas root)\0",
        userd: b"uvm kchan: userd (in sysmem, addr, reason)\0",
        client_free: b"uvm kchan: client free (status, errno)\0",
        free_unconfirmed: b"uvm kchan: client free not confirmed\0",
        tlb_failed: b"uvm kchan: TLB invalidate after free failed\0",
        ids_kept: b"uvm kchan: ids kept (chid, tsg)\0",
    },
};

/// Writes a push's dwords straight into its pushbuffer slot, one volatile word at a time.
pub(crate) struct Slot<'a> {
    ch: &'a KernelCeChannel,
    base: u32,
}

impl Sink for Slot<'_> {
    fn put(&mut self, index: u32, value: u32) -> uvm_push::Result<()> {
        if index >= uk::PUSH_DWORDS {
            return Err(PushError::Full);
        }
        self.ch
            .pb_write(self.base + index * 4, value)
            .map_err(|_| PushError::Full)
    }
}

/// Whether the GPU's channel takes pushes.
pub(crate) fn ready(g: &Ga10xGpu) -> bool {
    g.uvm_kchan.ready && !g.uvm_kchan.broken
}

/// Builds and initialises the channel once GSP-RM is up (`uvm_kchan=1`), in the boot's best-effort steps before the
/// transport check (`Ga10xGpu::boot_rm`): a transport this build or the init push stopped keeps the GPU from being
/// published, and the init push's wait (up to [`PUSH_TIMEOUT_US`]) holds no lock other RM API callers need. A build or
/// push failure is logged and leaves the GPU without the channel until its next boot.
#[inline(never)]
pub(crate) fn bring_up(g: &mut Ga10xGpu) {
    if !unsafe { nv_rs_uvm_kchan_enabled() } || ready(g) {
        return;
    }
    if g.mem.v3 {
        ga10x_gsp::note(g.pci, b"uvm kchan: not on this GPU (MMU v3)\0", 0, 0, 0, 0);
        return;
    }
    if let Err(f) = kc::build(g, &CFG) {
        ga10x_gsp::error(
            g.pci,
            b"uvm kchan: build failed (step, status, errno)\0",
            f.step as u64,
            u64::from(f.status),
            kc::errno_note(Some(f.errno)),
            0,
        );
        return;
    }
    let u = &mut g.uvm_kchan;
    (u.cpu_put, u.queued, u.completed, u.broken) = (0, 0, 0, false);
    u.ready = true;
    // `channel_init`: the CE's SET_OBJECT, then GP100_UVM_SW on the SW subchannel
    let copy = g.ce_classes().map_or(0, |c| c.copy);
    let r = push_wait(g, |p| {
        p.ce_init(copy)?;
        p.host_init()
    });
    ga10x_gsp::note(
        g.pci,
        b"uvm kchan: init push (errno, ce class, payload)\0",
        kc::errno_note(r.err()),
        u64::from(copy),
        g.uvm_kchan.queued,
        0,
    );
    if r.is_err() {
        g.uvm_kchan.ready = false;
    }
}

/// One push: `f` writes its methods, the tracking semaphore release ends it, it is submitted, and the call returns once
/// the semaphore reached its value. `EIO` without a ready channel, `EINVAL` for a push `f` could not write or a slot
/// write that failed, `ETIMEDOUT` (and the channel broken) when the GPU did not complete it in time.
#[inline(never)]
pub(crate) fn push_wait(
    g: &mut Ga10xGpu,
    f: impl FnOnce(&mut Push<Slot<'_>>) -> uvm_push::Result<()>,
) -> Result<(), i32> {
    if g.mem.v3 {
        return Err(EOPNOTSUPP);
    }
    if !ready(g) {
        return Err(EIO);
    }
    let copy = g.ce_classes().ok_or(EIO)?.copy;
    let token = g.uvm_kchan.ch.token;
    let userd = g.uvm_kchan.ch.userd;
    let userd_sysmem = g.uvm_kchan.ch.userd_sysmem;
    let u = &mut g.uvm_kchan;
    let s = uk::slot(u.cpu_put).ok_or(EINVAL)?;
    let payload = uvm_push::next_payload(u.queued);
    let dwords = {
        let mut p = Push::new(
            Slot {
                ch: &u.ch,
                base: s.pb_offset,
            },
            uk::PUSH_DWORDS - uk::END_DWORDS,
            copy,
        );
        f(&mut p).map_err(|_| EINVAL)?;
        p.set_limit(uk::PUSH_DWORDS);
        p.end_semaphore_release(uk::SEMAPHORE_VA, payload as u32)
            .map_err(|_| EINVAL)?;
        p.dwords()
    };
    let entry = uvm_push::gpfifo_entry(s.pb_va, dwords * 4, GpfifoSync::Proceed).ok_or(EINVAL)?;
    u.ch.pb_write(s.entry_offset, entry as u32)?;
    u.ch.pb_write(s.entry_offset + 4, (entry >> 32) as u32)?;
    // `mb()` before GP_PUT, `wmb()` before the doorbell
    fence(Ordering::SeqCst);
    if userd_sysmem {
        u.ch.pb_write(uk::USERD_PAGE * 0x1000 + USERD_GP_PUT as u32, s.new_put)?;
    }
    u.queued = payload;
    u.cpu_put = s.new_put;
    if !userd_sysmem {
        g.mem.wr32(userd + USERD_GP_PUT, s.new_put);
    }
    fence(Ordering::SeqCst);
    // `NVC361_NOTIFY_CHANNEL_PENDING` in the usermode region, which Turing through Ada place at `NV_VIRTUAL_FUNCTION`
    // (VF + 0x30000, `kern_gpu_tu102.c:284-296`; `NV_VIRTUAL_FUNCTION_DOORBELL` 0x30090, `dev_vm.h`): the scrubber's
    g.mem.regs.wr(crate::ga10x_scrub::VF_DOORBELL, token);
    let u = &mut g.uvm_kchan;
    let mut completed = u.completed;
    let mut lost = false;
    let done = ga10x_gsp::poll_busy(PUSH_TIMEOUT_US, || {
        match uvm_push::tracking_completed(completed, u.ch.pb_read(uk::SEMAPHORE_OFFSET)) {
            Some(c) => completed = c,
            None => lost = true,
        }
        lost || uk::is_completed(completed, payload)
    });
    u.completed = completed;
    if done && !lost {
        return Ok(());
    }
    let put = s.new_put;
    u.broken = true;
    // no push is served any more: pageable faults on this GPU are off now, not only when its r620 buffer unlinks
    crate::uvm_r620::kchan_broken(g);
    ga10x_gsp::error(
        g.pci,
        b"uvm kchan: push not completed (payload, completed, semaphore jump, put)\0",
        payload,
        completed,
        u64::from(lost),
        u64::from(put),
    );
    Err(ETIMEDOUT)
}

/// After teardown, once `gsp.fini()` confirmed GSP-RM stopped (`dma_closed`): the channel buffer
/// pages [`tear_down`] kept are freed too.
#[inline(never)]
pub(crate) fn free_after_gsp_stop(g: &mut Ga10xGpu) {
    g.uvm_kchan.ch.free_pages_after_gsp_stop();
}

/// When the GPU is retired without GSP-RM's stop confirmed (`Ga10xGpu::abandon_dma`): the channel buffer pages are
/// abandoned with the GPU's other DMA memory, kept allocated and mapped, instead of being stranded with no owner.
#[inline(never)]
pub(crate) fn abandon(g: &mut Ga10xGpu) {
    g.uvm_kchan.ch.abandon_pages();
}

/// At teardown, before GSP-RM goes: the channel is left to GSP-RM's unload, with no FREE sent or waited for, and held
/// until the stop is confirmed (`ga10x_kchan::hold_until_gsp_stop`); its buffer pages go in [`free_after_gsp_stop`].
#[inline(never)]
pub(crate) fn tear_down(g: &mut Ga10xGpu) {
    let busy = g.uvm_kchan.ch.is_busy();
    g.uvm_kchan.ready = false;
    if busy {
        kc::hold_until_gsp_stop(g, &CFG);
    }
}
