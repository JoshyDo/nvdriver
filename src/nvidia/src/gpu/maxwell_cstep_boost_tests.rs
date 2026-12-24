use super::*;
extern crate std;
use std::vec;
use std::vec::Vec;

fn unhex(s: &str) -> Vec<u8> {
    assert_eq!(s.len() % 2, 0);
    (0..s.len() / 2)
        .map(|i| u8::from_str_radix(&s[2 * i..2 * i + 2], 16).unwrap())
        .collect()
}

fn u32_at(b: &[u8], at: usize) -> u32 {
    u32::from_le_bytes(b[at..at + 4].try_into().unwrap())
}

/// The 28-byte record stock's `_nv000249rm` writes for an entry
/// (`0x063f1400`-`0x063f14cb`); every byte the parser does not write is 0.
fn stock_entry_record(e: &CstepEntry) -> [u8; 28] {
    let mut r = [0u8; 28];
    r[0..4].copy_from_slice(&e.khz.to_le_bytes());
    r[4..8].copy_from_slice(&e.step.to_le_bytes());
    r[8..12].copy_from_slice(&e.flags.to_le_bytes());
    r[0x0d] = 1;
    r[0x14] = 2;
    r[0x15] = e.voltage_map;
    r
}

// ------------------------------------------------- private stock-parser oracle

/// Compares the decoders with the original parsers' executed output on
/// locally supplied images. `NV_RS_CSTEP_ORACLE` names a file written by
/// `tools/maxwell_cstep_private_oracle.py`; it is never
/// committed (it holds table bytes of the images). Skipped when unset.
#[test]
fn private_oracle_matches_stock_parser_output() {
    let Ok(path) = std::env::var("NV_RS_CSTEP_ORACLE") else {
        return;
    };
    let text = std::fs::read_to_string(path).unwrap();
    let (mut images, mut entries, mut records) = (0, 0, 0);
    for block in text.split("image ").skip(1) {
        let label = block.lines().next().unwrap();
        let field = |k: &str| -> Vec<&str> {
            block
                .lines()
                .filter_map(|l| l.strip_prefix(k).and_then(|r| r.strip_prefix('=')))
                .collect()
        };
        let cstep = unhex(field("cstep_table")[0]);
        let boost = unhex(field("boost_table")[0]);
        let stock_index = field("index");
        let stock_entries = field("entry");
        images += 1;
        if cstep.is_empty() {
            assert!(
                stock_index.is_empty() && stock_entries.is_empty(),
                "{label}: CSTEP records without a CSTEP table"
            );
        } else {
            let t = decode_cstep10(&cstep, Some(0)).unwrap().unwrap();
            assert_eq!(t.entry_count(), stock_entries.len(), "{label}");
            for (i, h) in stock_entries.iter().enumerate() {
                let e = t.entry(i).unwrap();
                assert_eq!(
                    stock_entry_record(&e).as_slice(),
                    unhex(h).as_slice(),
                    "{label} {i}"
                );
                assert_eq!(e.request_bytes().as_slice(), &unhex(h)[0x0c..0x1c]);
                entries += 1;
                records += 1;
            }
            let mut decoded: Vec<(u8, u8, u8)> = (0..t.index_count())
                .map(|i| {
                    let r = t.index(i).unwrap();
                    if r.is_sentinel_by_low5() {
                        (0x81, 0, 1)
                    } else {
                        (r.key_byte(), r.first, r.end())
                    }
                })
                .collect();
            let mut stock: Vec<(u8, u8, u8)> = field("index")
                .iter()
                .map(|h| {
                    let b = unhex(h);
                    (b[1], b[4], b[5])
                })
                .collect();
            decoded.sort_unstable();
            stock.sort_unstable();
            assert_eq!(decoded, stock, "{label}");
            records += stock_index.len();
        }
        let stock_boost = field("boost");
        if boost.is_empty() {
            assert!(
                stock_boost.is_empty(),
                "{label}: BOOST records without a BOOST table"
            );
        } else {
            let t = decode_boost(&boost, Some(0)).unwrap().unwrap();
            let mut decoded: Vec<(u8, u32, u32)> = (0..t.row_count())
                .map(|i| t.row(i).unwrap())
                .filter(|r| !r.skipped_by_low5())
                .map(|r| (r.key_byte(), r.min_khz(), r.max_khz()))
                .collect();
            for h in &stock_boost {
                let b = unhex(h);
                let row = (b[1], u32_at(&b, 4), u32_at(&b, 8));
                let at = decoded.iter().position(|d| *d == row);
                decoded.remove(at.unwrap_or_else(|| panic!("{label}: stock row {row:?}")));
            }
            records += stock_boost.len();
        }
    }
    assert!(images > 0);
    assert!(
        records > 0,
        "configured private oracle contains no compared records"
    );
    std::eprintln!("private oracle: {images} images, {entries} CSTEP entries compared");
}

// ------------------------------------------- synthetic decoder property tests

/// Index records follow `_nv013014rm` / `_nv000249rm`: key byte from bits 5-9
/// (`15 - n`, `0x10`, `0xff`), sentinel for low five bits `0x10`, `+4` =
/// byte 2, `+5` = byte 3 + 1 (wrapping).
#[test]
fn cstep_index_records_follow_the_normalisation_rules() {
    let mut rom = cstep_bytes(&[0x10, 6, 0, 0, 0, 0], 8, 5, 5, 1);
    // word, byte2, byte3 (pad to the 8-byte stride)
    let recs: [(u16, u8, u8); 5] = [
        (7 << 5, 3, 9),           // high5 7 -> key 8, low 0
        (15 << 5 | 0x0d, 0, 255), // high5 15 -> key 0, end wraps to 0
        (16 << 5, 1, 1),          // high5 16 -> 0x10
        (31 << 5 | 2, 4, 5),      // high5 31 -> 0xff
        (3 << 5 | 0x10, 9, 9),    // low5 0x10: sentinel
    ];
    for (i, (w, b2, b3)) in recs.iter().enumerate() {
        let at = 6 + 8 * i;
        rom[at..at + 2].copy_from_slice(&w.to_le_bytes());
        rom[at + 2] = *b2;
        rom[at + 3] = *b3;
    }
    let t = decode_cstep10(&rom, Some(0)).unwrap().unwrap();
    let got: Vec<(u8, u8, u8, bool)> = (0..5)
        .map(|i| {
            let r = t.index(i).unwrap();
            (r.key_byte(), r.first, r.end(), r.is_sentinel_by_low5())
        })
        .collect();
    assert_eq!(
        got,
        [
            (8, 3, 10, false),
            (0, 0, 0, false),
            (0x10, 1, 2, false),
            (0xff, 4, 6, false),
            (12, 9, 10, true)
        ]
    );
    assert!(t.index(5).is_none());
}

/// BOOST rows: key byte, the low-five-bit skip, kHz scaling, and rows with
/// and without subentries (`"3w"` / `"2b2w"`).
#[test]
fn boost_rows_follow_the_parser_rules_with_and_without_subentries() {
    for (sub_size, sub_count) in [(0usize, 0usize), (6, 2), (8, 1)] {
        let stride = 6 + sub_size * sub_count;
        let mut rom = boost_bytes(&[0x11, 6, 6, sub_size as u8, sub_count as u8, 3], 3, stride);
        // (word0, min MHz, max MHz): high5 7 -> key 8; low5 0x10 skipped; high5 31 -> 0xff
        for (i, (w, lo, hi)) in [
            (7u16 << 5, 270u16, 810u16),
            (0x10, 1, 2),
            (31 << 5 | 1, 5, 6),
        ]
        .iter()
        .enumerate()
        {
            let at = 6 + stride * i;
            rom[at..at + 2].copy_from_slice(&w.to_le_bytes());
            rom[at + 2..at + 4].copy_from_slice(&lo.to_le_bytes());
            rom[at + 4..at + 6].copy_from_slice(&hi.to_le_bytes());
        }
        let t = decode_boost(&rom, Some(0)).unwrap().unwrap();
        assert_eq!(t.row_count(), 3);
        let r: Vec<_> = (0..3).map(|i| t.row(i).unwrap()).collect();
        assert_eq!(
            (r[0].key_byte(), r[0].min_khz(), r[0].max_khz()),
            (8, 270_000, 810_000)
        );
        assert!(!r[0].skipped_by_low5() && r[1].skipped_by_low5() && !r[2].skipped_by_low5());
        assert_eq!(r[2].key_byte(), 0xff);
        assert_eq!(t.subentry_count(), sub_count);
        if sub_count > 0 {
            let at = 6 + stride * 2 + 6 + sub_size * (sub_count - 1);
            rom[at..at + 6].copy_from_slice(&[4, 90, 0x2a, 0x03, 0x35, 0x0a]);
            let t = decode_boost(&rom, Some(0)).unwrap().unwrap();
            let s = t.subentry(2, sub_count - 1).unwrap();
            assert_eq!(
                (s.selector, s.second, s.word_a_mhz, s.word_b_mhz),
                (4, 90, 810, 2613)
            );
        } else {
            assert!(t.subentry(0, 0).is_none());
        }
    }
}

#[test]
fn absent_table_and_generation_gate() {
    assert!(decode_cstep10(&[], None).unwrap().is_none());
    assert!(decode_boost(&[], None).unwrap().is_none());
    let rom = cstep_bytes(&[0x10, 6, 0, 0, 0, 0], 4, 1, 5, 1);
    let t = decode_maxwell_perf_tables(&rom, false, Some(0), Some(0)).unwrap();
    assert!(t.cstep.is_none() && t.boost.is_none());
    let t = decode_maxwell_perf_tables(&rom, true, Some(0), None).unwrap();
    assert!(t.cstep.is_some() && t.boost.is_none());
    // Maxwell with both pointers: CSTEP at 0 (15 bytes), BOOST 1.0 at 15.
    let mut rom = cstep_bytes(&[0x10, 6, 0, 0, 0, 0], 4, 1, 5, 1);
    assert_eq!(rom.len(), 15);
    rom.extend_from_slice(&boost_bytes(&[0x10, 4, 6, 1], 1, 6));
    rom[19..25].copy_from_slice(&[0xe0, 0, 0x0e, 1, 0x2a, 3]);
    let t = decode_maxwell_perf_tables(&rom, true, Some(0), Some(15)).unwrap();
    assert_eq!(t.cstep.unwrap().entry_count(), 1);
    let row = t.boost.unwrap().row(0).unwrap();
    assert_eq!(
        (row.key_byte(), row.min_khz(), row.max_khz()),
        (8, 270_000, 810_000)
    );
    // The same bytes with the generation gate closed drop both tables.
    let t = decode_maxwell_perf_tables(&rom, false, Some(0), Some(15)).unwrap();
    assert!(t.cstep.is_none() && t.boost.is_none());
}

// ------------------------------------------------------ synthetic table shapes

fn cstep_bytes(
    header: &[u8],
    index_size: usize,
    index_count: u8,
    entry_size: usize,
    entry_count: u8,
) -> Vec<u8> {
    let mut v = vec![0u8; header.len()];
    v.copy_from_slice(header);
    v[2] = index_size as u8;
    v[3] = index_count;
    v[4] = entry_size as u8;
    v[5] = entry_count;
    v.resize(
        header.len()
            + index_size * usize::from(index_count)
            + entry_size * usize::from(entry_count),
        0,
    );
    v
}

#[test]
fn cstep_accepts_every_header_and_stride_stock_accepts() {
    for (hdr, tail) in [
        (6usize, [0u8, 0xff, 0xff]),
        (7, [0xe0, 0xff, 0xff]),
        (8, [0xe0, 0xff, 0xff]),
        (9, [0xe0, 0x11, 0x22]),
        (12, [0xe0, 0x11, 0x22]),
    ] {
        for (isz, esz) in [(4usize, 5usize), (8, 5), (8, 8), (13, 9)] {
            let mut header = vec![0u8; hdr];
            header[0] = 0x10;
            header[1] = hdr as u8;
            if hdr >= 7 {
                header[6] = 0xe0;
            }
            if hdr >= 9 {
                header[7] = 0x11;
                header[8] = 0x22;
            }
            let mut rom = cstep_bytes(&header, isz, 2, esz, 3);
            rom[hdr..hdr + 4].copy_from_slice(&[0xe0, 0, 5, 7]);
            // second entry: 2039 MHz, step byte 1, flags 2, map 41.
            let at = hdr + isz * 2 + esz;
            rom[at..at + 5].copy_from_slice(&[0xf7, 0x07, 1, 2, 41]);
            let t = decode_cstep10(&rom, Some(0)).unwrap().unwrap();
            assert_eq!((t.index_count(), t.entry_count()), (2, 3));
            let index = t.index(0).unwrap();
            assert_eq!((index.word, index.first, index.end()), (0xe0, 5, 8));
            // Index 1 sits at `hdr + isz`: pins the index stride (4, 8, 13).
            rom[hdr + isz..hdr + isz + 4].copy_from_slice(&[0x61, 0x01, 9, 3]);
            let t = decode_cstep10(&rom, Some(0)).unwrap().unwrap();
            let index = t.index(1).unwrap();
            assert_eq!(
                (index.word, index.first, index.end()),
                (0x0161, 9, 4),
                "header {hdr} index size {isz}"
            );
            assert_eq!(t.header_tail, tail, "header {hdr}");
            let e = t.entry(1).unwrap();
            assert_eq!(
                (e.khz, e.step, e.flags, e.voltage_map),
                (2_039_000, 1, 2, 41),
                "header {hdr} sizes {isz}/{esz}"
            );
        }
    }
    // More than 81 entries: stock has no upper bound.
    let mut header = [0x10u8, 7, 0, 0, 0, 0, 0];
    header[1] = 7;
    let rom = cstep_bytes(&header, 4, 1, 5, 255);
    let t = decode_cstep10(&rom, Some(0)).unwrap().unwrap();
    assert_eq!(t.entry_count(), 255);
}

#[test]
fn cstep_entry_field_conversions_follow_the_parser() {
    let header = [0x10u8, 6, 0, 0, 0, 0];
    let mut rom = cstep_bytes(&header, 4, 1, 5, 6);
    let base = 6 + 4;
    // (step byte, flag byte) -> (step, flags): 0 -> 0, 1 -> 1, else * 1000;
    // flags: low two bits 1 -> 1, 2 -> 2, 0 and 3 -> 0 (`0x063f1411`-`0x063f1426`).
    let cases = [
        (0u8, 0u8, 0u32, 0u32),
        (1, 1, 1, 1),
        (2, 2, 2000, 2),
        (255, 3, 255_000, 0),
        (7, 0xfd, 7000, 1),
        (9, 0xfe, 9000, 2),
    ];
    for (i, (s, f, _, _)) in cases.iter().enumerate() {
        rom[base + 5 * i + 2] = *s;
        rom[base + 5 * i + 3] = *f;
    }
    let t = decode_cstep10(&rom, Some(0)).unwrap().unwrap();
    for (i, (_, _, step, flags)) in cases.iter().enumerate() {
        let e = t.entry(i).unwrap();
        assert_eq!((e.step, e.flags), (*step, *flags), "case {i}");
    }
}

#[test]
fn cstep_rejections_carry_stock_statuses_in_stock_order() {
    let ok = cstep_bytes(&[0x10, 7, 0, 0, 0, 0, 0], 8, 1, 5, 1);
    let with = |f: &dyn Fn(&mut Vec<u8>)| {
        let mut r = ok.clone();
        f(&mut r);
        decode_cstep10(&r, Some(0)).map(|t| t.is_some())
    };
    assert_eq!(with(&|_| {}), Ok(true));
    assert_eq!(with(&|r| r[0] = 0x11), Err(TableError::Version));
    assert_eq!(TableError::Version.stock_status(), Some(0x56));
    for h in 0..6 {
        assert_eq!(with(&|r| r[1] = h), Err(TableError::HeaderSize), "{h}");
    }
    assert_eq!(TableError::HeaderSize.stock_status(), Some(0x25));
    assert_eq!(with(&|r| r[3] = 0x51), Err(TableError::IndexCount));
    assert_eq!(with(&|r| r[3] = 0x50), Err(TableError::Truncated));
    assert_eq!(with(&|r| r[2] = 3), Err(TableError::IndexSize));
    assert_eq!(with(&|r| r[4] = 4), Err(TableError::EntrySize));
    assert_eq!(TableError::IndexSize.stock_status(), Some(0x25));
    assert_eq!(TableError::IndexCount.stock_status(), Some(0x25));
    assert_eq!(TableError::EntrySize.stock_status(), Some(0x25));
    // Version is checked before the header size; the index count before sizes.
    assert_eq!(
        with(&|r| {
            r[0] = 0x11;
            r[1] = 0;
        }),
        Err(TableError::Version)
    );
    assert_eq!(
        with(&|r| {
            r[3] = 0x51;
            r[2] = 0;
        }),
        Err(TableError::IndexCount)
    );
    // Index size is checked before the index records are read; the index
    // records are read before the entry size is checked.
    assert_eq!(
        with(&|r| {
            r[2] = 3;
            r.truncate(8);
        }),
        Err(TableError::IndexSize)
    );
    assert_eq!(
        with(&|r| {
            r[4] = 4;
            r.truncate(8);
        }),
        Err(TableError::Truncated)
    );
    // A zero index or entry count is success before any size check.
    for (idx, ent) in [(0u8, 1u8), (1, 0), (0, 0)] {
        let rom = [0x10, 6, 0, idx, 0, ent];
        let r = decode_cstep10(&rom, Some(0)).unwrap().unwrap();
        assert_eq!((r.index_count(), r.entry_count()), (0, 0));
    }
    // Local refusals.
    assert_eq!(with(&|r| r.truncate(7 + 8 + 4)), Err(TableError::Truncated));
    assert_eq!(
        decode_cstep10(&ok, Some(PROM_LIMIT)),
        Err(TableError::PromWindow)
    );
    assert_eq!(
        decode_cstep10(&ok, Some(ok.len() + 1)),
        Err(TableError::Truncated)
    );
    assert_eq!(TableError::Truncated.stock_status(), None);
    assert_eq!(TableError::PromWindow.stock_status(), None);
    let mut big = vec![0u8; PROM_LIMIT + 64];
    big[PROM_LIMIT - 7..PROM_LIMIT].copy_from_slice(&[0x10, 7, 8, 1, 5, 1, 0]);
    assert_eq!(
        decode_cstep10(&big, Some(PROM_LIMIT - 7)),
        Err(TableError::PromWindow)
    );
}

fn boost_bytes(header: &[u8], rows: usize, stride: usize) -> Vec<u8> {
    let mut v = header.to_vec();
    v.resize(header.len() + rows * stride, 0);
    v
}

#[test]
fn boost_accepts_every_shape_stock_accepts() {
    // 1.0: header 4, row size and row count at bytes 2 and 3, no subentries.
    let mut rom = boost_bytes(&[0x10, 4, 6, 2], 2, 6);
    rom[4 + 6..4 + 6 + 6].copy_from_slice(&[0xe0, 0, 0x0e, 1, 0x2a, 3]);
    let t = decode_boost(&rom, Some(0)).unwrap().unwrap();
    assert_eq!(
        (t.version(), t.row_count(), t.subentry_count()),
        (0x10, 2, 0)
    );
    assert_eq!(t.row(1).unwrap().max_mhz, 810);
    // 1.1 with a longer header, wider rows and subentries.
    let mut rom = boost_bytes(&[0x11, 9, 8, 7, 2, 2, 0, 0, 0], 2, 8 + 2 * 7);
    let at = 9 + 22 + 8 + 7;
    rom[at..at + 6].copy_from_slice(&[1, 2, 0x10, 0, 0x20, 0]);
    let t = decode_boost(&rom, Some(0)).unwrap().unwrap();
    assert_eq!(t.subentry_count(), 2);
    let s = t.subentry(1, 1).unwrap();
    assert_eq!(
        (s.selector, s.second, s.word_a_mhz, s.word_b_mhz),
        (1, 2, 16, 32)
    );
    // Subentry size 0: the count is ignored and the stride is the row size.
    let rom = boost_bytes(&[0x11, 6, 6, 0, 9, 3], 3, 6);
    let t = decode_boost(&rom, Some(0)).unwrap().unwrap();
    assert_eq!((t.row_count(), t.subentry_count()), (3, 0));
    assert!(t.subentry(0, 0).is_none() && t.row(2).is_some());
    let rom = boost_bytes(&[0x11, 6, 6, 0, 0, 1], 1, 6);
    let t = decode_boost(&rom, Some(0)).unwrap().unwrap();
    assert_eq!((t.row_count(), t.subentry_count()), (1, 0));
    // Row count 0: success before any size check.
    let t = decode_boost(&[0x11, 6, 0, 3, 0, 0], Some(0))
        .unwrap()
        .unwrap();
    assert_eq!(t.row_count(), 0);
    assert!(decode_boost(&[0x10, 4, 0, 0], Some(0)).unwrap().is_some());
}

#[test]
fn boost_rejections_carry_stock_statuses_in_stock_order() {
    let ok = boost_bytes(&[0x11, 6, 6, 6, 1, 1], 1, 12);
    let with = |f: &dyn Fn(&mut Vec<u8>)| {
        let mut r = ok.clone();
        f(&mut r);
        decode_boost(&r, Some(0)).map(|t| t.is_some())
    };
    assert_eq!(with(&|_| {}), Ok(true));
    for v in [0u8, 0x0f, 0x12, 0xff] {
        assert_eq!(with(&|r| r[0] = v), Err(TableError::Version), "{v:#x}");
    }
    assert_eq!(with(&|r| r[1] = 5), Err(TableError::HeaderSize));
    assert_eq!(
        decode_boost(&[0x10, 6, 6, 1], Some(0)),
        Err(TableError::HeaderSize)
    );
    assert_eq!(
        decode_boost(&[0x10, 3, 6, 1], Some(0)),
        Err(TableError::HeaderSize)
    );
    assert_eq!(with(&|r| r[2] = 5), Err(TableError::RowSize));
    assert_eq!(with(&|r| r[3] = 5), Err(TableError::SubentrySize));
    assert_eq!(with(&|r| r[3] = 1), Err(TableError::SubentrySize));
    assert_eq!(TableError::RowSize.stock_status(), Some(0x25));
    assert_eq!(TableError::SubentrySize.stock_status(), Some(0x25));
    // Row count zero returns before the size checks.
    assert_eq!(
        with(&|r| {
            r[5] = 0;
            r[2] = 1;
            r[3] = 1;
        }),
        Ok(true)
    );
    // Row size is checked before subentry size.
    assert_eq!(
        with(&|r| {
            r[2] = 1;
            r[3] = 1;
        }),
        Err(TableError::RowSize)
    );
    // Local refusals.
    assert_eq!(with(&|r| r.truncate(6 + 11)), Err(TableError::Truncated));
    assert_eq!(with(&|r| r.truncate(6 + 5)), Err(TableError::Truncated));
    assert_eq!(
        decode_boost(&ok, Some(PROM_LIMIT)),
        Err(TableError::PromWindow)
    );
}

// ------------------------------------------------------------------ selection

/// A CSTEP table with the given entry clocks in MHz and map bytes.
fn cstep_with(clocks: &[(u16, u8)]) -> Vec<u8> {
    let mut rom = cstep_bytes(&[0x10, 6, 0, 0, 0, 0], 4, 1, 5, clocks.len() as u8);
    for (i, (mhz, map)) in clocks.iter().enumerate() {
        let at = 6 + 4 + 5 * i;
        rom[at..at + 2].copy_from_slice(&mhz.to_le_bytes());
        rom[at + 4] = *map;
    }
    rom
}

const BLK: PerfBlock = PerfBlock {
    first: 0,
    end: 3,
    lowest_khz: 0,
    offset_khz: 0,
};

fn row(max_khz: u32, first: u8, end: u8) -> PerfBoostRow {
    PerfBoostRow {
        max_khz,
        entry_first: first,
        entry_end: end,
    }
}

struct Fixture {
    cstep: Vec<u8>,
    blocks: Vec<PerfBlock>,
    boost: Vec<PerfBoostRow>,
    kinds: Vec<u32>,
    limit: Option<u32>,
    blocked: bool,
}

impl Fixture {
    fn new() -> Self {
        Self {
            cstep: cstep_with(&[(1, 10), (2, 11), (3, 12), (4, 13)]),
            blocks: vec![BLK; 3],
            boost: vec![row(1_000_000, 0, 4); 3],
            kinds: vec![0, 13],
            limit: Some(2),
            blocked: false,
        }
    }

    fn run(&self, kind: u32, pstate: u32, request: u32) -> Result<SelectedStep, SelectionError> {
        let table = decode_cstep10(&self.cstep, Some(0)).unwrap().unwrap();
        let domains: Vec<PerfDomain<'_>> = self
            .kinds
            .iter()
            .map(|&k| PerfDomain {
                kind: k,
                blocks: &self.blocks,
            })
            .collect();
        let state = PerfSelectionState {
            domains: &domains,
            pstate_limit: self.limit,
            boost_rows: &self.boost,
            voltage_blocked: self.blocked,
        };
        select_cstep(&state, &table, kind, pstate, request)
    }
}

#[test]
fn selection_output_is_the_stock_buffer() {
    let f = Fixture::new();
    let s = f.run(13, 1, 2_000).unwrap();
    assert_eq!(
        (s.entry_index, s.entry.voltage_map, s.entry.khz),
        (1, 11, 2000)
    );
    assert_eq!(s.output, [1, 1, 0, 0, 0, 0, 0, 0, 2, 11, 0, 0, 0, 0, 0, 0]);
    let mut f = Fixture::new();
    f.kinds = vec![0, 7];
    assert_eq!(f.run(7, 1, 2_000).unwrap().output[0], 3);
}

#[test]
fn selection_status_exits_follow_stock_order() {
    let mut f = Fixture::new();
    // 0x52 from _nv051013rm: nothing to scan, or no record of that kind.
    f.kinds.clear();
    assert_eq!(f.run(13, 1, 1), Err(SelectionError::NoDomain));
    f.kinds = vec![0, 13];
    assert_eq!(f.run(9, 1, 1), Err(SelectionError::NoDomain));
    // 0x52 from _nv050418rm: the record found is index 0.
    assert_eq!(f.run(0, 1, 1), Err(SelectionError::DomainIndex));
    // The P-state limit check comes first (0x4a): `limit < pstate`.
    assert_eq!(f.run(0, 3, 1), Err(SelectionError::PstateAboveLimit));
    assert_eq!(f.run(13, 3, 1), Err(SelectionError::PstateAboveLimit));
    assert_eq!(f.run(13, 2, 1).map(|s| s.entry_index), Ok(0));
    // No collection: limit 0xb for the first check, then 0x4a.
    f.limit = None;
    assert_eq!(
        f.run(13, 0xb, 1),
        Err(SelectionError::CollectionUnavailable)
    );
    assert_eq!(f.run(13, 0xc, 1), Err(SelectionError::PstateAboveLimit));
    assert_eq!(f.run(0, 0xb, 1), Err(SelectionError::DomainIndex));
    f.limit = Some(0xb);
    assert_eq!(f.run(13, 1, 1), Err(SelectionError::CollectionUnavailable));
    f.limit = Some(0xc);
    assert_eq!(
        f.run(13, 0xc, 1).map(|s| s.entry_index),
        Err(SelectionError::BlockMissing)
    );
    f.limit = Some(2);
    // Empty BOOST range: end byte 0.
    f.blocks[1].end = 0;
    assert_eq!(f.run(13, 1, 1), Err(SelectionError::EmptyBoostRange));
    f.blocks[1].end = 3;
    // 0x56 comes last: the voltage flag first, then the domain kind.
    f.blocked = true;
    assert_eq!(f.run(13, 1, 1), Err(SelectionError::VoltageBlocked));
    f.kinds = vec![0, 8];
    assert_eq!(f.run(8, 1, 1), Err(SelectionError::VoltageBlocked));
    f.blocked = false;
    assert_eq!(f.run(8, 1, 1), Err(SelectionError::UnsupportedDomain));
    assert_eq!(SelectionError::NoDomain.stock_status(), Some(0x52));
    assert_eq!(SelectionError::DomainIndex.stock_status(), Some(0x52));
    assert_eq!(SelectionError::PstateAboveLimit.stock_status(), Some(0x4a));
    assert_eq!(
        SelectionError::CollectionUnavailable.stock_status(),
        Some(0x4a)
    );
    assert_eq!(SelectionError::EmptyBoostRange.stock_status(), Some(0x4a));
    assert_eq!(SelectionError::VoltageBlocked.stock_status(), Some(0x56));
    assert_eq!(SelectionError::BlockMissing.stock_status(), None);
    assert_eq!(SelectionError::BoostRowMissing.stock_status(), None);
    assert_eq!(SelectionError::UnsupportedDomain.stock_status(), Some(0x56));
    assert_eq!(SelectionError::EntryMissing.stock_status(), None);
}

#[test]
fn selection_local_refusals_for_missing_state() {
    let mut f = Fixture::new();
    f.boost.truncate(1);
    f.blocks[1] = PerfBlock {
        first: 0,
        end: 3,
        ..BLK
    };
    // Scan reaches row 1 (end - 1 = 2 is never compared but must exist).
    f.boost[0].max_khz = 1;
    assert_eq!(
        f.run(13, 1, 5_000).map(|s| s.entry_index),
        Err(SelectionError::BoostRowMissing)
    );
    let mut f = Fixture::new();
    f.boost[0] = row(1_000_000, 0, 9);
    f.boost[1] = row(1_000_000, 0, 9);
    f.boost[2] = row(1_000_000, 0, 9);
    assert_eq!(
        f.run(13, 1, 9_000_000).map(|s| s.entry_index),
        Err(SelectionError::EntryMissing)
    );
}

#[test]
fn selection_target_arithmetic() {
    let mut f = Fixture::new();
    // One BOOST row per request class: max 1, 500, 1_000_000 (last, not compared).
    f.boost = vec![row(1, 0, 4), row(500, 1, 4), row(1_000_000, 2, 4)];
    // 500 is not reduced; 501 is (to 1). Row 0 holds max 1.
    assert_eq!(f.run(13, 1, 500).unwrap().boost_row, 1);
    assert_eq!(f.run(13, 1, 501).unwrap().boost_row, 0);
    assert_eq!(f.run(13, 1, 1_000).unwrap().boost_row, 1); // 500
    assert_eq!(f.run(13, 1, 1_001).unwrap().boost_row, 2); // 501
                                                           // Offset is subtracted with 32-bit wrap.
    f.blocks[1].offset_khz = 100;
    assert_eq!(f.run(13, 1, 600).unwrap().boost_row, 1); // 500
    assert_eq!(f.run(13, 1, 601).unwrap().boost_row, 0); // 501 -> 1
    assert_eq!(f.run(13, 1, 101).unwrap().boost_row, 0); // 1
                                                         // Raise to lowest: a request of 1 would select row 0 but is raised to
                                                         // 1000 (then 500) and selects row 1; the raise is signed, so a request
                                                         // below the offset (negative after the wrap) is raised as well.
    f.blocks[1].offset_khz = 0;
    f.blocks[1].lowest_khz = 1_000;
    assert_eq!(f.run(13, 1, 1).unwrap().boost_row, 1);
    assert_eq!(f.run(13, 1, 999).unwrap().boost_row, 1);
    assert_eq!(f.run(13, 1, 1_000).unwrap().boost_row, 1);
    f.blocks[1].offset_khz = 5_000;
    assert_eq!(f.run(13, 1, 100).unwrap().boost_row, 1);
    // Equal to the lowest is not raised (and not reduced when 500).
    f.blocks[1].offset_khz = 0;
    f.blocks[1].lowest_khz = 500;
    assert_eq!(f.run(13, 1, 500).unwrap().boost_row, 1);
    f.blocks[1].lowest_khz = 501;
    assert_eq!(f.run(13, 1, 1).unwrap().boost_row, 0); // 501 -> 1
                                                       // A wrapped request that is above lowest 0 as unsigned stays negative as
                                                       // signed and is raised to the lowest.
    f.blocks[1].offset_khz = 1;
    f.blocks[1].lowest_khz = 0;
    assert_eq!(f.run(13, 1, 0).unwrap().boost_row, 0);
}

#[test]
fn selection_ranges_are_inclusive_first_match_and_end_minus_one() {
    let mut f = Fixture::new();
    // Entries at 1000, 2000, 3000, 4000 kHz, one BOOST row spanning all.
    f.boost = vec![row(10_000, 0, 4); 3];
    // Equal to an entry that is not the last of the range: that entry, not
    // the next (first with khz >= target).
    assert_eq!(f.run(13, 1, 2_500).unwrap().entry_index, 1); // target 2000
    assert_eq!(f.run(13, 1, 1_500).unwrap().entry_index, 0); // target 1000
    assert_eq!(f.run(13, 1, 1_501).unwrap().entry_index, 1); // target 1001
                                                             // Above every entry in range: end - 1, which is never compared.
    assert_eq!(f.run(13, 1, 9_000).unwrap().entry_index, 3);
    // end - 1 = 2: entry 2 is returned even though entry 3 exists.
    f.boost = vec![row(10_000, 0, 3); 3];
    assert_eq!(f.run(13, 1, 9_000).unwrap().entry_index, 2);
    // first >= end - 1 (signed): entry[first] without a scan, including
    // first beyond end and end == 0 (end - 1 = -1).
    f.boost = vec![row(10_000, 2, 3); 3];
    assert_eq!(f.run(13, 1, 1).unwrap().entry_index, 2);
    f.boost = vec![row(10_000, 3, 1); 3];
    assert_eq!(f.run(13, 1, 1).unwrap().entry_index, 3);
    f.boost = vec![row(10_000, 1, 0); 3];
    assert_eq!(f.run(13, 1, 1).unwrap().entry_index, 1);
    // BOOST range: first row whose max >= target, inclusive; else end - 1.
    f.boost = vec![row(1_000, 0, 1), row(2_000, 1, 2), row(3_000, 2, 3)];
    f.blocks[1] = PerfBlock {
        first: 0,
        end: 3,
        ..BLK
    };
    assert_eq!(f.run(13, 1, 1_500).unwrap().boost_row, 0); // target 1000
    assert_eq!(f.run(13, 1, 1_501).unwrap().boost_row, 1); // target 1001
    assert_eq!(f.run(13, 1, 9_000).unwrap().boost_row, 2);
    // A malformed range (end <= first) selects `first` after stock's log.
    f.blocks[1] = PerfBlock {
        first: 1,
        end: 1,
        ..BLK
    };
    assert_eq!(f.run(13, 1, 9_000).unwrap().boost_row, 1);
    f.blocks[1] = PerfBlock {
        first: 2,
        end: 1,
        ..BLK
    };
    assert_eq!(f.run(13, 1, 9_000).unwrap().boost_row, 2);
}
