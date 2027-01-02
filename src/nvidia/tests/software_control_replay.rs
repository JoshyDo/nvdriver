//! Differential replay of actual software-only original driver requests.
//! Opaque generated client handles are normalized; all status/data/padding bytes
//! are compared. Unsupported ROOT_CLIENT FINN decoding returns the original
//! version-mismatch status after validating and copying the input.
use nv_rs_abi::NvStatus;
use nv_rs_core::{rm::PerFileRm, transport::dispatch};
type Case = (
    &'static str,
    u32,
    &'static [u8],
    &'static [u8],
    &'static [u8],
    &'static [u8],
);
fn word(b: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(b[offset..offset + 4].try_into().unwrap())
}
fn normalize(b: &mut [u8], offset: usize, map: &[(u32, u32)]) {
    let value = word(b, offset);
    if let Some((_, new)) = map.iter().find(|(old, _)| *old == value) {
        b[offset..offset + 4].copy_from_slice(&new.to_le_bytes());
    }
}
#[test]
fn original_software_control_trace() {
    let cases: &[Case] = &include!("fixtures/software_controls.rs");
    assert!(
        !cases.is_empty(),
        "software control replay fixture has no cases"
    );
    let mut rm = PerFileRm::<64>::new();
    let mut map = Vec::new();
    let mut compared = 0;
    for &(label, req, input, payload, output, expected_payload) in cases {
        let mut top = input.to_vec();
        let mut nested = payload.to_vec();
        let kind = req & 255;
        let offsets: &[usize] = match kind {
            0x2b => &[0, 4, 8],
            0x2a => &[0, 4],
            0x29 => &[0, 4, 8],
            _ => panic!("unsupported fixture"),
        };
        for &offset in offsets {
            normalize(&mut top, offset, &map);
        }
        if kind == 0x2a && !nested.is_empty() {
            normalize(&mut nested, 0, &map);
            let size = word(&top, 24) as usize;
            nested.truncate(size);
        }
        let params = if nested.is_empty() {
            None
        } else {
            Some(nested.as_mut_slice())
        };
        let status = dispatch(req, &mut top, params, &mut rm).unwrap();
        if kind == 0x2b
            && word(input, 0) == 0
            && word(output, 8) != 0
            && (status == NvStatus::OK || word(output, 8) != word(input, 8))
        {
            map.push((word(output, 8), word(&top, 8)));
        }
        let mut expected = output.to_vec();
        for &offset in offsets {
            normalize(&mut expected, offset, &map);
        }
        assert_eq!(top, expected, "top {label}");
        if !nested.is_empty() {
            let mut expected = expected_payload.to_vec();
            normalize(&mut expected, 0, &map);
            expected.truncate(nested.len());
            assert_eq!(nested, expected, "nested {label}");
        }
        compared += 1;
    }
    assert_eq!(compared, cases.len());
    assert_eq!(rm.live_count(), 0);
}
