use nv_rs_core::gpu::{pmu_irq_service, pmu_unload};
use std::ptr::NonNull;

const NOTE_DMA_KEPT: u32 = 1;
const NOTE_CLEANUP: u32 = 2;

struct Notes;
impl Notes {
    fn note(&self, _: u32, _: u32) {}
}

struct Space {
    mapped: u32,
    descriptors_live: bool,
}

impl Space {
    fn in_use(&self) -> bool {
        self.mapped != 0
    }

    fn release(&mut self) -> Result<(), ()> {
        if self.in_use() {
            return Err(());
        }
        self.descriptors_live = false;
        Ok(())
    }
}

struct Persist {
    space: Space,
    buffer: Option<u32>,
    second: Option<u32>,
    deferred: u32,
    reset_pending: bool,
    load_attempted: bool,
    kernel_state: u32,
    fail_step_one: bool,
    cleanup: u32,
    pmu_vbios: Option<Box<()>>,
    status_shape: Option<()>,
}

struct Parts<'a> {
    persist: NonNull<Persist>,
    notes: Notes,
    dma: Option<&'a mut Vec<u32>>,
}

type LockedGpuRegisters = Vec<u32>;

#[derive(Default)]
struct Unloaded {
    ran: bool,
    fallback: bool,
}

struct PmuIo<'a, 'b> {
    registers: &'a mut LockedGpuRegisters,
    parts: &'a mut Parts<'b>,
}

macro_rules! field {
    ($io:expr, $name:ident) => {{
        // SAFETY: The test owns the live Persist, and each access is exclusive.
        unsafe { &mut (*$io.parts.persist.as_ptr()).$name }
    }};
}

impl PmuIo<'_, '_> {
    fn unmap_step(&mut self, step: u32) -> Result<(), ()> {
        self.registers.push(step);
        if step == 1 && *field!(self, fail_step_one) {
            return Err(());
        }
        let mask = 1 << step;
        field!(self, space).mapped &= !mask;
        *field!(self, cleanup) |= mask;
        Ok(())
    }
}

fn system_release(dma: &mut Vec<u32>, backing: u32) -> bool {
    dma.push(backing);
    true
}

/* PRODUCTION */

#[test]
fn only_confirmed_or_unpublished_mappings_can_be_released() {
    use CleanupOutcome::{Complete, Retained};
    for (case, mapped, stopped, expected) in [
        ("unconfirmed", 7, false, Retained),
        ("descriptor only", 0, false, Retained),
        ("failed unmap", 7, true, Retained),
        ("confirmed", 7, true, Complete),
        ("pre-Load", 0, false, Complete),
    ] {
        let mut state = Persist {
            space: Space {
                mapped,
                descriptors_live: true,
            },
            buffer: Some(8),
            second: Some(9),
            deferred: mapped & 3,
            reset_pending: true,
            load_attempted: case != "pre-Load",
            kernel_state: pmu_irq_service::STATE_NONE,
            fail_step_one: case == "failed unmap",
            cleanup: 0,
            pmu_vbios: Some(Box::new(())),
            status_shape: Some(()),
        };
        let mut freed = Vec::new();
        let mut registers = Vec::new();
        let mut parts = Parts {
            persist: NonNull::from(&mut state),
            notes: Notes,
            dma: Some(&mut freed),
        };

        let outcome = cleanup(&mut registers, &mut parts, stopped, &Unloaded::default());
        let unmaps: &[u32] = if stopped { &[0, 1, 0, 1, 2] } else { &[] };
        assert_eq!(registers, unmaps, "unmap order: {case}");
        assert_eq!(outcome, expected, "cleanup outcome: {case}");
        assert_eq!(state.space.descriptors_live, expected == Retained, "{case}");
        if expected == Complete {
            assert_eq!((state.space.mapped, state.cleanup), (0, 0x3f), "{case}");
            assert_eq!(freed, [8, 9], "{case}");
        } else {
            assert_eq!(state.space.mapped, if stopped { 2 } else { mapped });
            assert_eq!((state.buffer, state.second), (Some(8), Some(9)), "{case}");
            assert!(freed.is_empty(), "{case}");
        }
    }
}
