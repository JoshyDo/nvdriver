//! Stock-parity regression test for the last two GP100 P-state rows.
//!
//! Pins rows 8 and 9 of the GP100 clock tables to the recorded stock
//! 580.178.04 order (two Tesla P100-PCIE-16GB, dcr000's recordings in
//! PR #713): `0x20809019` position 8 is domain `0x40` with the
//! 648-1080 MHz range, position 9 is domain `0x200000` with 3/3/3.
//! NVML pairs the P0 entries with the domain list by position, so the
//! rows must keep stock's order. No clock values are changed.

use crate::rmapi::nvml_ctrl;
use crate::rmapi::status;
extern crate std;

fn word(buf: &[u8], off: usize) -> u32 {
    u32::from_le_bytes(buf[off..off + 4].try_into().unwrap())
}

#[test]
fn gp100_p0_rows_8_and_9_match_the_recorded_domain_order() {
    let mut domains = std::vec![0u8; 10800];
    assert_eq!(nvml_ctrl::clk_domains_info_gp100(&mut domains), status::OK);
    assert_eq!(word(&domains, 0x30 + 0x150 * 8 + 4), 0x40, "domain 8");
    assert_eq!(word(&domains, 0x30 + 0x150 * 9 + 4), 0x20_0000, "domain 9");

    let mut info = std::vec![0u8; 14988];
    assert_eq!(nvml_ctrl::perf_pstates_info_gp100(&mut info), status::OK);
    let mut status_buf = std::vec![0u8; 19724];
    assert_eq!(
        nvml_ctrl::perf_pstates_status_gp100(&mut status_buf),
        status::OK
    );

    for (buf, base) in [(&info, 0x59c), (&status_buf, 0x74c)] {
        let e8 = base + 8 * 0x1c;
        assert_eq!(word(buf, e8), 5, "row 8 flags");
        assert_eq!(word(buf, e8 + 4), 648_000, "row 8 min");
        assert_eq!(word(buf, e8 + 12), 1_080_000, "row 8 max");
        assert_eq!(word(buf, e8 + 20), 810_000, "row 8 nominal");

        let e9 = base + 9 * 0x1c;
        assert_eq!(word(buf, e9), 3, "row 9 flags");
        assert_eq!(word(buf, e9 + 4), 3, "row 9 min");
        assert_eq!(word(buf, e9 + 12), 3, "row 9 max");
        assert_eq!(word(buf, e9 + 20), 3, "row 9 nominal");
    }

    // Status answer (0x74c): the second value of each pair is the status
    // maximum for a range's max slot and 0 for a fixed clock.
    assert_eq!(
        word(&status_buf, 0x74c + 8 * 0x1c + 8),
        648_000,
        "row 8 second min"
    );
    assert_eq!(
        word(&status_buf, 0x74c + 8 * 0x1c + 16),
        1_080_000,
        "row 8 second max"
    );
    assert_eq!(
        word(&status_buf, 0x74c + 8 * 0x1c + 24),
        810_000,
        "row 8 second nominal"
    );
    assert_eq!(
        word(&status_buf, 0x74c + 9 * 0x1c + 8),
        0,
        "row 9 second min"
    );
    assert_eq!(
        word(&status_buf, 0x74c + 9 * 0x1c + 16),
        0,
        "row 9 second max"
    );
    assert_eq!(
        word(&status_buf, 0x74c + 9 * 0x1c + 24),
        0,
        "row 9 second nominal"
    );
}

#[test]
fn gp100_sxm2_vbios_clocks_update_pstate_and_vpstate_tables() {
    let sxm2 = nvml_ctrl::VbiosP0Clocks {
        base_gpc_khz: 1_328_500,     // 2657 MHz doubled
        boost_gpc_khz: 1_480_500,    // 2961 MHz doubled
        cuda_max_gpc_khz: 1_480_500, // 2961 MHz doubled
        p0_gpc_max_khz: 1_480_500,   // 2961 MHz doubled
        p0_mclk_khz: 715_000,
    };

    let mut info = std::vec![0u8; 14988];
    assert_eq!(
        nvml_ctrl::perf_pstates_info_gp100_with_clocks(Some(&sxm2), &mut info),
        status::OK
    );
    let mut status_buf = std::vec![0u8; 19724];
    assert_eq!(
        nvml_ctrl::perf_pstates_status_gp100_with_clocks(Some(&sxm2), &mut status_buf),
        status::OK
    );
    // All four doubled domains (GPC2CLK=0, XBAR2CLK=1, LTC2CLK=2, SYS2CLK=4) carry 2961 MHz max.
    for row in [0usize, 1, 2, 4] {
        assert_eq!(
            word(&info, 0x59c + row * 0x1c + 12),
            2_961_000,
            "info max row {row}"
        );
        assert_eq!(
            word(&status_buf, 0x74c + row * 0x1c + 12),
            2_961_000,
            "status max row {row}"
        );
    }
    assert_eq!(
        word(&status_buf, 0x74c + 16),
        2_961_000,
        "GPC2CLK second max"
    );
    assert_eq!(
        word(&status_buf, 0x74c + 4 * 0x1c + 16),
        2_657_000,
        "SYS2CLK second max"
    );

    // Vpstates 0 & 1 carry SXM2 base (2657 MHz), vpstates 2 & 3 carry SXM2 boost (2961 MHz).
    let mut vp_info = std::vec![0u8; 67396];
    assert_eq!(
        nvml_ctrl::perf_vpstates_info_gp100_with_clocks(Some(&sxm2), &mut vp_info),
        status::OK
    );
    let u16_at = |buf: &[u8], off: usize| u16::from_le_bytes([buf[off], buf[off + 1]]);
    for vp in [0usize, 1] {
        assert_eq!(
            u16_at(&vp_info, 0x4c + vp * 0x108 + 6),
            2657,
            "vpstate {vp} base"
        );
    }
    for vp in [2usize, 3] {
        assert_eq!(
            u16_at(&vp_info, 0x4c + vp * 0x108 + 6),
            2961,
            "vpstate {vp} boost"
        );
    }

    let mut vp_ctrl = std::vec![0u8; 34720];
    assert_eq!(
        nvml_ctrl::perf_vpstates_control_gp100_with_clocks(Some(&sxm2), &mut vp_ctrl),
        status::OK
    );
    for vp in [0usize, 1] {
        assert_eq!(
            u16_at(&vp_ctrl, 0x28 + vp * 0x88 + 6),
            2657,
            "vpctrl {vp} base"
        );
    }
    for vp in [2usize, 3] {
        assert_eq!(
            u16_at(&vp_ctrl, 0x28 + vp * 0x88 + 6),
            2961,
            "vpctrl {vp} boost"
        );
    }

    // Distinct turbo boost (2961 MHz) vs CUDA_MAX (2657 MHz): row 2 gets boost, row 3 gets CUDA_MAX.
    let split_cuda = nvml_ctrl::VbiosP0Clocks {
        cuda_max_gpc_khz: 1_328_500, // 2657 MHz doubled
        ..sxm2
    };
    assert_eq!(
        nvml_ctrl::perf_vpstates_info_gp100_with_clocks(Some(&split_cuda), &mut vp_info),
        status::OK
    );
    assert_eq!(
        u16_at(&vp_info, 0x4c + 2 * 0x108 + 6),
        2961,
        "vpstate 2 turbo"
    );
    assert_eq!(
        u16_at(&vp_info, 0x4c + 3 * 0x108 + 6),
        2657,
        "vpstate 3 cuda_max"
    );
    assert_eq!(
        nvml_ctrl::perf_vpstates_control_gp100_with_clocks(Some(&split_cuda), &mut vp_ctrl),
        status::OK
    );
    assert_eq!(
        u16_at(&vp_ctrl, 0x28 + 2 * 0x88 + 6),
        2961,
        "vpctrl 2 turbo"
    );
    assert_eq!(
        u16_at(&vp_ctrl, 0x28 + 3 * 0x88 + 6),
        2657,
        "vpctrl 3 cuda_max"
    );

    // When cuda_max_gpc_khz is unavailable (0), row 3 falls back to boost_gpc_khz.
    let zero_cuda = nvml_ctrl::VbiosP0Clocks {
        cuda_max_gpc_khz: 0,
        ..sxm2
    };
    assert_eq!(
        nvml_ctrl::perf_vpstates_info_gp100_with_clocks(Some(&zero_cuda), &mut vp_info),
        status::OK
    );
    assert_eq!(
        u16_at(&vp_info, 0x4c + 3 * 0x108 + 6),
        2961,
        "vpstate 3 fallback"
    );

    // Without VBIOS clocks (and on recorded 10de:15f8), defaults stay byte-identical.
    let mut default_info = std::vec![0u8; 14988];
    let mut none_info = std::vec![0u8; 14988];
    assert_eq!(
        nvml_ctrl::perf_pstates_info_gp100(&mut default_info),
        status::OK
    );
    assert_eq!(
        nvml_ctrl::perf_pstates_info_gp100_with_clocks(None, &mut none_info),
        status::OK
    );
    assert_eq!(default_info, none_info);
}
