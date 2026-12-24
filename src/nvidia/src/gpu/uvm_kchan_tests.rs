use super::*;
use crate::gpu::kchan::{SPLIT_VAS_SIZE, SPLIT_VAS_START, VA_LIMIT_V2};
use crate::gpu::uvm_push::{self, GpfifoSync, Push};

#[test]
fn the_layout_fits_and_keeps_its_parts_apart() {
    let g = SPEC.geometry;
    assert!(g.fits_va_space(VA_LIMIT_V2, SPLIT_VAS_START, SPLIT_VAS_SIZE));
    // pushbuffer slots end where the ring begins; the ring ends where USERD's page begins
    assert_eq!(GPFIFO_ENTRIES * PUSH_SLOT_BYTES, GPFIFO_OFFSET);
    assert_eq!(GPFIFO_OFFSET + GPFIFO_ENTRIES * 8, USERD_PAGE * 0x1000);
    assert_eq!(SEMAPHORE_OFFSET, (USERD_PAGE + 1) * 0x1000);
    assert_eq!(g.channel_size, SEMAPHORE_OFFSET + 0x1000);
    assert_eq!(g.zero_word, Some(SEMAPHORE_OFFSET));
    const { assert!(SPEC.uvm_owned) };
    assert_eq!(
        SPEC.extra.map(|e| e.class),
        Some(crate::gpu::kchan::CLASS_UVM_SW)
    );
}

#[test]
fn slots_follow_the_ring_and_wrap() {
    let s = slot(0).unwrap();
    assert_eq!(
        (s.pb_offset, s.pb_va, s.entry_offset, s.new_put),
        (0, PB_VA, GPFIFO_OFFSET, 1)
    );
    let last = slot(GPFIFO_ENTRIES - 1).unwrap();
    assert_eq!(last.new_put, 0);
    assert_eq!(last.pb_offset + PUSH_SLOT_BYTES, GPFIFO_OFFSET);
    assert_eq!(last.entry_offset + 8, USERD_PAGE * 0x1000);
    assert_eq!(slot(GPFIFO_ENTRIES), None);
    // every slot's GPFIFO entry is encodable (VA below 2^40, length a multiple of 4)
    for put in [0, 1, GPFIFO_ENTRIES - 1] {
        let s = slot(put).unwrap();
        assert!(uvm_push::gpfifo_entry(s.pb_va, PUSH_SLOT_BYTES, GpfifoSync::Proceed).is_some());
    }
}

#[test]
fn a_push_keeps_room_for_its_end() {
    let mut buf = [0u32; PUSH_DWORDS as usize];
    let mut p = Push::new(&mut buf[..], PUSH_DWORDS - END_DWORDS, 0xc7b5);
    while p.replay_faults(uvm_push::Replay::Start).is_ok() {}
    p.set_limit(PUSH_DWORDS);
    let before = p.dwords();
    p.end_semaphore_release(SEMAPHORE_VA, 1).unwrap();
    assert_eq!(p.dwords() - before, END_DWORDS);
    assert!(p.dwords() <= PUSH_DWORDS);
}

#[test]
fn completion_is_by_tracking_value() {
    assert!(is_completed(5, 5));
    assert!(is_completed(6, 5));
    assert!(!is_completed(4, 5));
    // the semaphore's low word wraps; the tracking value does not
    let c = uvm_push::tracking_completed(0xffff_fffe, 1).unwrap();
    assert!(is_completed(c, 0x1_0000_0001));
}
