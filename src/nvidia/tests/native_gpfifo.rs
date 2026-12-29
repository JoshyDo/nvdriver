use nv_rs_core::channels::{GpEntry, HostFormat};
include!("../../../tests/oracles/native-gpfifo-vectors.rs");
#[test]
fn original_inherited_volta_kernel_setter_and_class_header_match() {
    let cases = CASES;
    assert!(!cases.is_empty(), "native GPFIFO fixture has no cases");
    for &(address, bytes, wait, expected) in cases {
        let kernel = GpEntry::encode(HostFormat::MaxwellKernel, address, bytes, wait).unwrap();
        assert_eq!(u64::from_le_bytes(kernel.to_le_bytes()), expected);
        let user = GpEntry::encode(HostFormat::Turing, address, bytes, wait).unwrap();
        assert_eq!(
            u64::from_le_bytes(user.to_le_bytes()) ^ expected,
            1u64 << 40
        );
    }
}
