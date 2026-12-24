use super::*;

/// Fixture: only the GTX 850M 82.07.47.00.05 ROM slice [O] is backed by real bytes; no other
/// card's real bytes are on hand (vandrak: P-state 4.0 table at image offset `0x74bb`, header
/// `0x21` bytes + 4 entries of `0x44` bytes: P8, P5, id `0xff`, P0).
const GM107M_850M: [u8; 305] = [
    0x40, 0x21, 0x20, 0x04, 0x09, 0x04, 0x80, 0x03, 0xfb, 0x01, 0x00, 0x07, 0xff, 0x00, 0x01, 0x05,
    0x00, 0x00, 0x00, 0x10, 0x43, 0x65, 0x87, 0x92, 0xba, 0xdc, 0xfe, 0x04, 0x06, 0x0d, 0xff, 0xa0,
    0x0f, 0x07, 0x00, 0x0d, 0x08, 0x00, 0x00, 0x00, 0x00, 0x00, 0x0e, 0xd8, 0x19, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x88, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x2a, 0x03, 0x00, 0x00, 0x2a, 0x03, 0x00, 0x00, 0x2a, 0x03, 0x00, 0x00, 0x95, 0x01, 0x00,
    0x00, 0x2a, 0x03, 0x00, 0x00, 0x88, 0x02, 0x00, 0x00, 0x95, 0x01, 0x00, 0x00, 0x44, 0x01, 0x00,
    0x00, 0x95, 0x01, 0x00, 0x00, 0x0a, 0x00, 0x08, 0x08, 0x00, 0x00, 0x00, 0x00, 0x00, 0x0a, 0xd8,
    0x38, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x2a, 0x43, 0x00, 0x00, 0x2a, 0x43, 0x00, 0x00, 0x2a, 0x43, 0x00,
    0x00, 0x20, 0x03, 0x00, 0x00, 0x2a, 0x43, 0x00, 0x00, 0x88, 0x02, 0x00, 0x00, 0x95, 0x01, 0x00,
    0x00, 0x44, 0x01, 0x00, 0x00, 0x1c, 0x02, 0x00, 0x00, 0xff, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x18, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0xff, 0xff, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x0f, 0x00, 0x07,
    0x08, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xd8, 0x0e, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff, 0xff, 0x00, 0x00, 0x00, 0x00, 0x38, 0x44, 0x00,
    0x00, 0x38, 0x44, 0x00, 0x00, 0x38, 0x44, 0x00, 0x00, 0x84, 0x43, 0x00, 0x00, 0x38, 0x44, 0x00,
    0x00, 0x38, 0x04, 0x00, 0x00, 0x1c, 0x02, 0x00, 0x00, 0x44, 0x01, 0x00, 0x00, 0x88, 0x02, 0x00,
    0x00,
];

fn header() -> PState40Header {
    pstate40_header(&GM107M_850M, 0).unwrap()
}

#[test]
fn header_byte6_error_bits_are_refused() {
    // Byte 6 bits 4..6 == 2 is stock's 0x280e88 error path [D].
    let mut rom = GM107M_850M;
    rom[6] = 0xa0;
    assert!(pstate40_header(&rom, 0).is_none());
    let mut rom = GM107M_850M;
    rom[6] = 0x80; // the 850M slice's own byte 6
    assert!(pstate40_header(&rom, 0).is_some());
    let mut rom = GM107M_850M;
    rom[6] = 0xb0;
    assert!(pstate40_header(&rom, 0).is_some());
}

#[test]
fn header_of_850m() {
    let h = header();
    assert_eq!(
        (h.base_size, h.sub_size, h.sub_count, h.entry_count),
        (0x20, 4, 9, 4)
    );
    assert_eq!(
        (h.table_type, h.domain_mask, h.entry_size),
        (3, 0x1fb, 0x44)
    );
}

#[test]
fn min_volt_requests_of_850m() {
    let h = header();
    let e = |i| pstate40_entry(&GM107M_850M, 0, &h, i).unwrap();
    assert_eq!(e(0).pstate_id, 0x07);
    assert_eq!(
        e(0).min_volt,
        MinVoltRequest::Type2 {
            entry: 13,
            flag14: false
        }
    );
    assert_eq!(
        (e(1).pstate_id, e(1).min_volt),
        (
            0x0a,
            MinVoltRequest::Type2 {
                entry: 8,
                flag14: false
            }
        )
    );
    assert_eq!(
        (e(3).pstate_id, e(3).min_volt),
        (
            0x0f,
            MinVoltRequest::Type2 {
                entry: 7,
                flag14: false
            }
        )
    );
    assert_eq!(
        (e(2).pstate_id, e(2).min_volt),
        (0xff, MinVoltRequest::Type1 { index: 0 })
    );
    assert_eq!(e(0).second_request_selector, 0);
}

#[test]
fn type2_entry_flag14_and_second_selector_decode() {
    // Synthetic w@2 = 0x78ab: bit 11 set, low byte 0xab, bit 14 set, bits 12..14 = 3.
    let mut rom = GM107M_850M;
    rom[0x21 + 2] = 0xab;
    rom[0x21 + 3] = 0x78;
    let h = pstate40_header(&rom, 0).unwrap();
    let e = pstate40_entry(&rom, 0, &h, 0).unwrap();
    assert_eq!(
        e.min_volt,
        MinVoltRequest::Type2 {
            entry: 0xab,
            flag14: true
        }
    );
    assert_eq!(e.second_request_selector, 3);
}

#[test]
fn clocks_of_850m() {
    let h = header();
    let c = |i, d| pstate40_clock(&GM107M_850M, 0, &h, i, d);
    assert_eq!(
        c(3, 3),
        Some(PState40Clock {
            domain: 3,
            mhz: 900,
            mode: 1
        })
    );
    assert_eq!(c(0, 3).map(|k| k.mhz), Some(405));
    assert_eq!(c(1, 3).map(|k| k.mhz), Some(800));
}

#[test]
fn wrong_version_or_header_size_is_none() {
    let mut rom = GM107M_850M;
    rom[0] = 0x50;
    assert!(pstate40_header(&rom, 0).is_none());
    let mut rom = GM107M_850M;
    rom[1] = 0x20;
    assert!(pstate40_header(&rom, 0).is_none());
    // One trailing byte: a 0x22 header would fit in the slice, so only the size check can
    // reject it.
    let mut rom = GM107M_850M.to_vec();
    rom.push(0);
    rom[1] = 0x22;
    assert!(pstate40_header(&rom, 0).is_none());
}

#[test]
fn table_offset_is_respected() {
    // One leading byte: the same table at offset 1 parses, and with its last byte cut off
    // only the bounds check can reject it.
    let mut rom = GM107M_850M.to_vec();
    rom.insert(0, 0);
    assert!(pstate40_header(&rom, 1).is_some());
    rom.truncate(rom.len() - 1);
    assert!(pstate40_header(&rom, 1).is_none());
}

#[test]
fn truncated_table_is_none() {
    assert!(pstate40_header(&GM107M_850M[..GM107M_850M.len() - 1], 0).is_none());
    assert!(pstate40_header(&GM107M_850M[..0x20], 0).is_none());
}

#[test]
fn mode_3_subentry_is_none() {
    let mut rom = GM107M_850M;
    // Entry 3 (P0), domain 3: word at 0x21 + 3 * 0x44 + 0x20 + 3 * 4.
    let at = 0x21 + 3 * 0x44 + 0x20 + 12;
    rom[at + 1] |= 0xc0;
    let h = pstate40_header(&rom, 0).unwrap();
    assert!(pstate40_clock(&rom, 0, &h, 3, 3).is_none());
    assert!(pstate40_clock(&rom, 0, &h, 3, 0).is_some());
}

#[test]
fn mode_2_subentry_is_some() {
    let mut rom = GM107M_850M;
    // Entry 0 (P8), domain 8: word at 0x21 + 0x20 + 8 * 4, mode bits 00 -> 10.
    let at = 0x21 + 0x20 + 8 * 4;
    rom[at + 1] |= 0x80;
    let h = pstate40_header(&rom, 0).unwrap();
    assert_eq!(
        pstate40_clock(&rom, 0, &h, 0, 8).map(|k| (k.mhz, k.mode)),
        Some((405, 2))
    );
}

#[test]
fn domain_outside_mask_is_none() {
    let h = header();
    // Mask 0x1fb has bit 2 clear: domain 2 is present in the bytes but skipped.
    assert!(pstate40_clock(&GM107M_850M, 0, &h, 0, 2).is_none());
}

#[test]
fn entry_or_domain_out_of_count_is_none() {
    // One extra entry of zero bytes: entry 4 and its sub-entries are inside the slice, so
    // only the declared entry count can reject them. Mask bit 9 set (0x3fb, not the 850M's
    // 0x1fb): domain 9's bytes are readable too, so only sub_count = 9 rejects it.
    let mut rom = GM107M_850M.to_vec();
    rom[9] = 0x03;
    rom.extend_from_slice(&[0; 0x44]);
    let h = pstate40_header(&rom, 0).unwrap();
    assert!(pstate40_entry(&rom, 0, &h, 4).is_none());
    assert!(pstate40_clock(&rom, 0, &h, 4, 0).is_none());
    assert!(pstate40_clock(&rom, 0, &h, 0, 9).is_none());
    assert_eq!(pstate40_clock(&rom, 0, &h, 0, 8).map(|k| k.mhz), Some(405));
}

#[test]
fn type1_request_keeps_ten_bits() {
    let mut rom = GM107M_850M;
    rom[0x21 + 2] = 0xff;
    rom[0x21 + 3] = 0x07;
    let h = pstate40_header(&rom, 0).unwrap();
    let e = pstate40_entry(&rom, 0, &h, 0).unwrap();
    assert_eq!(e.min_volt, MinVoltRequest::Type1 { index: 0x3ff });
    assert_eq!(e.second_request_selector, 0);
}
