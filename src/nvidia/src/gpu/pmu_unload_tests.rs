extern crate std;
use super::*;
use crate::gpu::pmu_fbq::{MSGQ_HEAD, MSGQ_TAIL};
use crate::gpu::pmu_irq_service::tests::{deliveries, field, number, oracle, Model};
use std::{format, vec::Vec};

#[test]
fn detach_request_bytes() {
    let request = detach_request();
    assert_eq!(request.len(), 0x14);
    assert_eq!(&request[..4], &[0, 0x0f, 1, 0]);
    assert!(request[4..].iter().all(|byte| *byte == 0));
}

#[test]
fn unload_refuses_a_state_it_does_not_know() {
    let (mut model, mut transport) = Model::started(1, 1);
    let inputs = Inputs {
        kernel_state: 3,
        pmu_9a2: false,
        buffer_mapped: true,
    };
    assert_eq!(
        unload(&mut model, &mut transport, &inputs),
        Err(NOT_SUPPORTED)
    );
    assert!(model.trace.is_empty());
}

#[test]
fn cleanup_may_release_mappings_truth_table() {
    // Independent expected outcomes: confirmed `pmu_stopped` AND `!fan_stop_unconfirmed`
    // are both required; `!pmu_stopped` never authorizes `Space::release()`.
    for (stopped, fan_unconfirmed, want) in [
        (false, false, false),
        (false, true, false),
        (true, false, true),
        (true, true, false),
    ] {
        assert_eq!(cleanup_may_release_mappings(stopped, fan_unconfirmed), want);
    }
}

/// Pre-arming `reset_pending` before `unload` defers all three unmap hooks even when
/// `PMU_DETACH` succeeds (`detached && !reset`), preserves the deferred mask and DMA across
/// a failed ACR PMU reset (`!pmu_stopped`), and drains only once `pmu_stopped` is confirmed.
#[test]
fn pre_armed_reset_pending_defers_unmaps_until_pmu_stop_confirmed() {
    let (mut m, mut t) = Model::started(1, 1);
    let mut msg = [
        0x0f, 0x18, 0, 1, 0, 0x0f, 0x04, 0, 0, 0, 0x14, 0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0,
    ];
    let sum = msg
        .as_chunks::<2>()
        .0
        .iter()
        .fold(0u16, |a, w| a.wrapping_add(u16::from_le_bytes(*w)));
    msg[0xe..0x10].copy_from_slice(&0u16.wrapping_sub(sum).to_le_bytes());
    let slot1 = (pmu_fbq::MSGQ_OFFSET + pmu_fbq::MESSAGE_ELEMENT) as usize;
    m.deliveries = std::vec![(1, 2, std::vec![(slot1, msg.to_vec())])];
    m.checks = std::vec![0, 0x65];
    m.reset_pending = true;

    let inp = Inputs {
        kernel_state: STATE_INIT_DONE,
        pmu_9a2: false,
        buffer_mapped: true,
    };
    let out = unload(&mut m, &mut t, &inp).unwrap();
    let any_unmap = |m: &Model| {
        m.trace
            .iter()
            .any(|e| e.starts_with("u:") || e.starts_with("vu:"))
    };
    assert!(out.detached && !out.reset && !m.trace.iter().any(|e| e == "rst"));
    assert!(!any_unmap(&m) && m.deferred_unmaps == 0b111);

    let drain = |m: &mut Model, stopped: bool, fan_unconfirmed: bool| {
        if cleanup_may_release_mappings(stopped, fan_unconfirmed) {
            m.reset_pending = false;
            let mask = core::mem::take(&mut m.deferred_unmaps);
            let hooks: [fn(&mut Model) -> Result<(), NvStatus>; 3] =
                [Io::surface_cpu_unmap, Io::surface_unmap, Io::buffer_unmap];
            for (bit, hook) in hooks.into_iter().enumerate() {
                if mask & (1 << bit) != 0 {
                    hook(m).unwrap();
                }
            }
        }
    };
    drain(&mut m, false, true);
    drain(&mut m, false, false);
    assert!(!any_unmap(&m) && m.deferred_unmaps == 0b111);
    use crate::gpu::level_guard::{dma_release, Reach, Release};
    let reach = Reach {
        mastering_off: false,
        falcons_stopped: false,
        unmapped: false,
    };
    assert_eq!(dma_release(reach), Release::Leak);

    drain(&mut m, true, false);
    assert_eq!(m.deferred_unmaps, 0);
    let tail = &m.trace[m.trace.len() - 3..];
    assert!(
        tail[0].starts_with("u:")
            && tail[1].starts_with("vu:4000000:")
            && tail[2].starts_with("vu:5000000:")
    );
}

/// Kind U of the service oracle: _nv052517rm executed.
#[test]
#[ignore = "needs NV_RS_PMU_SERVICE_ORACLE"]
fn compare_original_unload() {
    let rows = oracle("U|");
    for row in &rows {
        let label = row[1].as_str();
        let state = number(field(label, "sw").unwrap());
        let (mut model, mut transport) = if state == STATE_INIT_DONE {
            Model::started(1, 1)
        } else {
            (Model::new(0, 0), Transport::default())
        };
        model.deliveries = deliveries(field(label, "d"));
        model.checks =
            field(label, "checks").map_or(Vec::new(), |text| text.split(',').map(number).collect());
        let inputs = Inputs {
            kernel_state: state,
            pmu_9a2: field(label, "pmu") == Some("9a2=1"),
            buffer_mapped: true,
        };
        let outcome = unload(&mut model, &mut transport, &inputs).unwrap();
        assert_eq!(format!("{:x}", outcome.status.0), row[2], "{label}");
        assert_eq!(model.joined(), row[4], "{label}");
        let extra = row[3].as_str();
        assert_eq!(
            field(extra, "state").map(number),
            Some(outcome.kernel_state),
            "{label}"
        );
        assert_eq!(
            field(extra, "ready").map(number),
            Some(u32::from(transport.is_ready())),
            "{label}"
        );
        assert_eq!(
            field(extra, "f70").map(number),
            Some(u32::from(transport.detach_pending)),
            "{label}"
        );
        assert_eq!(
            field(extra, "tail").map(number),
            Some(model.register(MSGQ_TAIL))
        );
        assert_eq!(outcome.reset, row[4].contains(" rst "), "{label}");
        let _ = MSGQ_HEAD;
    }
    assert_eq!(rows.len(), 11);
}
