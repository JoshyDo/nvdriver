//! Pure, read-only decoders for the CSTEP 1.0 and BOOST 1.0/1.1 ROM tables of
//! the Maxwell VBIOS, and the step selection of stock `_nv051013rm`.
//!
//! Evidence (580.178.04, `reports/maxwell-cstep-boost-rea/README.md`):
//! * [D] the table parsers `_nv000249rm` (CSTEP, `0x063f1080`, header reader
//!   `_nv013094rm` `0x063ed360`) and `_nv000243rm` (BOOST, `0x063e2c70`);
//! * [E] those parsers executed in Unicorn on seven Maxwell images; the decoders
//!   here are compared with that output only by a private oracle test
//!   (`NV_RS_CSTEP_ORACLE`, local images, skipped otherwise); the committed
//!   tests use synthetic tables;
//! * [D] only: no successful selection, range choice or output was executed. Limited
//!   early-exit probes are reported in the evidence record; the selection (`_nv051013rm` `0x06a00160`,
//!   `_nv050418rm` `0x069ff3e0`, `_nv060798rm` `0x06b39460`).
//!
//! Nothing here reads a register or is called by the driver. Stock reads the
//! tables through the VBIOS reader `_nv060179rm`; here a table is a byte slice
//! plus its offset. Errors that carry a stock status (`TableError::stock_status`)
//! are stock's own rejections; `Truncated` and `PromWindow` are local refusals
//! (stock's reader has its own failure statuses, not modelled).

use crate::le;
use crate::rmapi::nvml_ctrl::PROM_BYTES;

const PROM_LIMIT: usize = PROM_BYTES as usize;

/// `_nv000249rm` `0x063f1179`: more index records than this is `0x25`.
const MAX_CSTEP_INDEXES: u8 = 0x50;
/// Stock's per-record read formats: CSTEP index `"1w2b"` (4 bytes), CSTEP
/// entry `"1w3b"` (5 bytes), BOOST row `"3w"` (6 bytes), BOOST subentry
/// `"2b2w"` (6 bytes).
const CSTEP_INDEX_MIN: usize = 4;
const CSTEP_ENTRY_MIN: usize = 5;
const BOOST_ROW_MIN: usize = 6;
const BOOST_SUB_MIN: usize = 6;
/// `_nv051013rm` `0x06a00200`: the request is reduced by this many kHz when it
/// is (unsigned) above it.
const SELECTION_TOLERANCE_KHZ: u32 = 500;
/// `_nv050418rm` `0x069ff3e6` / `0x069ff43d`: the P-state collection's
/// "unavailable" sentinel, also the limit used when there is no collection.
const PSTATE_LIMIT_NONE: u32 = 0xb;
/// `_nv051013rm` / `_nv060798rm`: domain kinds that have a voltage request.
const DOMAIN_KIND_CLASS3: u32 = 7;
const DOMAIN_KIND_CLASS1: u32 = 13;

/// Why a table was not decoded.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TableError {
    /// Stock `0x56`: unsupported table version.
    Version,
    /// Stock `0x25`: header size below the minimum for the version.
    HeaderSize,
    /// Stock `0x25`: CSTEP index count above `0x50`.
    IndexCount,
    /// Stock `0x25`: CSTEP index record size below 4.
    IndexSize,
    /// Stock `0x25`: CSTEP entry record size below 5.
    EntrySize,
    /// Stock `0x25`: BOOST row size below 6.
    RowSize,
    /// Stock `0x25`: BOOST subentry size neither 0 nor at least 6.
    SubentrySize,
    /// Local: a record the header describes lies beyond the supplied bytes.
    Truncated,
    /// Local: the table or a record lies beyond the 1 MiB PROM window.
    PromWindow,
}

impl TableError {
    /// The status stock's parser returns for this rejection, `None` for the
    /// local refusals.
    pub const fn stock_status(self) -> Option<u32> {
        match self {
            Self::Version => Some(0x56),
            Self::HeaderSize
            | Self::IndexCount
            | Self::IndexSize
            | Self::EntrySize
            | Self::RowSize
            | Self::SubentrySize => Some(0x25),
            Self::Truncated | Self::PromWindow => None,
        }
    }
}

/// The bytes of a table from its first byte to the end of the PROM window.
struct Window<'a> {
    bytes: &'a [u8],
    /// The image extends past the window, so a short read is a window refusal.
    clipped: bool,
}

impl<'a> Window<'a> {
    fn new(rom: &'a [u8], table: usize) -> Result<Self, TableError> {
        if table >= PROM_LIMIT {
            return Err(TableError::PromWindow);
        }
        let end = rom.len().min(PROM_LIMIT);
        let bytes = rom.get(table..end).ok_or(TableError::Truncated)?;
        Ok(Self {
            bytes,
            clipped: rom.len() > PROM_LIMIT,
        })
    }

    fn short(&self) -> TableError {
        if self.clipped {
            TableError::PromWindow
        } else {
            TableError::Truncated
        }
    }

    fn byte(&self, at: usize) -> Result<u8, TableError> {
        self.bytes.get(at).copied().ok_or_else(|| self.short())
    }

    /// `Ok` when `len` bytes starting at `at` lie inside the window.
    fn require(&self, at: usize, len: usize) -> Result<(), TableError> {
        let end = at.checked_add(len).ok_or_else(|| self.short())?;
        if end > self.bytes.len() {
            return Err(self.short());
        }
        Ok(())
    }
}

/// Stock `_nv000178rm` / the high half of `_nv013014rm` (`0x063eefb5`-`0x063eefe5`)
/// for a 5-bit field: `0..=15 -> 15 - n`, `16 -> 16`, `17..=31 -> 0xff`.
const fn high_key_byte(high5: u8) -> u8 {
    if high5 <= 0xf {
        0xf - high5
    } else if high5 == 0x10 {
        0x10
    } else {
        0xff
    }
}

// ---------------------------------------------------------------- CSTEP 1.0

/// One CSTEP index record as read by stock (`"1w2b"`), before the selector
/// mapping of the low five bits that `_nv000177rm` applies.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CstepIndex {
    /// The record's first word.
    pub word: u16,
    /// Record byte 2: stock stores it as the normalized record's byte `+4`.
    pub first: u8,
    /// Record byte 3: stock stores `byte3 + 1` (as a byte) at `+5`.
    pub last: u8,
}

impl CstepIndex {
    /// `word & 0x1f`: the field stock maps through `_nv000177rm`.
    pub const fn low5(self) -> u8 {
        (self.word & 0x1f) as u8
    }

    /// `(word >> 5) & 0x1f`.
    /// Raw high five bits, exposed to make the source key field inspectable.
    pub const fn high5(self) -> u8 {
        ((self.word >> 5) & 0x1f) as u8
    }

    /// The second byte of the normalized record's first dword
    /// (`_nv013014rm` `0x063eefb5`-`0x063eefe8`).
    pub const fn key_byte(self) -> u8 {
        high_key_byte(self.high5())
    }

    /// `_nv013014rm` `0x063eef7f`: `low5 == 0x10` makes the normalized record
    /// the sentinel (first dword `0x8100`, byte `+4` 0, byte `+5` 1). Stock also
    /// makes it a sentinel when `_nv000177rm` fails or maps to zero; that
    /// mapping depends on the GPU's descriptor selector and is not decoded.
    pub const fn is_sentinel_by_low5(self) -> bool {
        self.low5() == 0x10
    }

    /// Exclusive end of the entry range: byte `+5` (`_nv000249rm` `0x063f11ce`-`0x063f11d9`).
    pub const fn end(self) -> u8 {
        self.last.wrapping_add(1)
    }
}

/// One CSTEP entry as stock normalizes it into a 28-byte record
/// (`_nv000249rm` `0x063f1400`-`0x063f14cb`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CstepEntry {
    /// Record `+0x00`: the entry word times 1000.
    pub khz: u32,
    /// Record `+0x04`: byte 2 as `0 -> 0`, `1 -> 1`, else `byte2 * 1000`.
    pub step: u32,
    /// Record `+0x08`: bit 0 when `byte3 & 3 == 1`, bit 1 when `== 2`.
    pub flags: u32,
    /// Record `+0x15`: byte 4, the voltage-map index.
    pub voltage_map: u8,
}

impl CstepEntry {
    /// The bytes `_nv051013rm` copies to its output (record `+0x0c..+0x1c`):
    /// byte `+0x0d` is 1, byte `+0x14` is 2, `+0x15` the map index, every
    /// other byte is never written by the parser (zero in all executed
    /// vectors; the heap's zero-fill is not established).
    pub const fn request_bytes(self) -> [u8; 16] {
        let mut out = [0u8; 16];
        out[1] = 1;
        out[8] = 2;
        out[9] = self.voltage_map;
        out
    }
}

/// A validated CSTEP 1.0 table; records are read on demand.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CstepTable<'a> {
    bytes: &'a [u8],
    header_size: usize,
    index_size: usize,
    index_count: usize,
    entry_size: usize,
    entry_count: usize,
    /// Header bytes 6, 7 and 8. Stock defaults byte 6 to 0 and bytes 7/8 to
    /// `0xff` when the header is too short to carry them, and copies bytes 7
    /// and 8 to the Perf CSTEP block (`_nv000249rm` `0x063f116a`-`0x063f1176`).
    pub header_tail: [u8; 3],
}

impl<'a> CstepTable<'a> {
    /// Index records stock keeps: 0 when the header's index or entry count is 0.
    pub const fn index_count(&self) -> usize {
        self.index_count
    }
    /// Entries stock keeps: 0 when the header's index or entry count is 0.
    pub const fn entry_count(&self) -> usize {
        self.entry_count
    }

    /// Index record `i`, in table order (stock reorders them afterwards,
    /// `_nv015102rm`; nothing here depends on that order and it is not done).
    pub fn index(&self, i: usize) -> Option<CstepIndex> {
        if i >= self.index_count {
            return None;
        }
        let at = self
            .header_size
            .checked_add(self.index_size.checked_mul(i)?)?;
        Some(CstepIndex {
            word: le::get::u16(self.bytes, at)?,
            first: *self.bytes.get(at.checked_add(2)?)?,
            last: *self.bytes.get(at.checked_add(3)?)?,
        })
    }

    pub fn entry(&self, i: usize) -> Option<CstepEntry> {
        if i >= self.entry_count {
            return None;
        }
        let base = self
            .header_size
            .checked_add(self.index_size.checked_mul(self.index_count)?)?;
        let at = base.checked_add(self.entry_size.checked_mul(i)?)?;
        let step_raw = u32::from(*self.bytes.get(at.checked_add(2)?)?);
        let flag_raw = *self.bytes.get(at.checked_add(3)?)? & 3;
        Some(CstepEntry {
            khz: u32::from(le::get::u16(self.bytes, at)?) * 1000,
            step: if step_raw <= 1 {
                step_raw
            } else {
                step_raw * 1000
            },
            flags: if flag_raw == 3 {
                0
            } else {
                u32::from(flag_raw)
            },
            voltage_map: *self.bytes.get(at.checked_add(4)?)?,
        })
    }
}

/// Decode a CSTEP table at `table` (`None`: no table pointer, absent).
///
/// Accepts what stock's `_nv013094rm` + `_nv000249rm` accept: version `0x10`;
/// header size 6, 7, 8 or at least 9 (formats `"6b"`, `"7b"`, `"7b"`, `"9b"`);
/// at most `0x50` index records; index record size at least 4; entry size at
/// least 5; any entry count. A zero index count or zero entry count is
/// success with nothing kept. Stock's read-error statuses are not reproduced.
pub fn decode_cstep10<'a>(
    rom: &'a [u8],
    table: Option<usize>,
) -> Result<Option<CstepTable<'a>>, TableError> {
    let Some(table) = table else { return Ok(None) };
    let w = Window::new(rom, table)?;
    if w.byte(0)? != 0x10 {
        return Err(TableError::Version);
    }
    let header_size = usize::from(w.byte(1)?);
    let read_len = match header_size {
        0..=5 => return Err(TableError::HeaderSize),
        6 => 6,
        7 | 8 => 7,
        _ => 9,
    };
    w.require(0, read_len)?;
    let index_size = usize::from(w.byte(2)?);
    let index_count = w.byte(3)?;
    let entry_size = usize::from(w.byte(4)?);
    let entry_count = w.byte(5)?;
    let header_tail = [
        if read_len >= 7 { w.byte(6)? } else { 0 },
        if read_len >= 9 { w.byte(7)? } else { 0xff },
        if read_len >= 9 { w.byte(8)? } else { 0xff },
    ];
    if index_count > MAX_CSTEP_INDEXES {
        return Err(TableError::IndexCount);
    }
    let kept = index_count != 0 && entry_count != 0;
    let (index_count, entry_count) = if kept {
        (usize::from(index_count), usize::from(entry_count))
    } else {
        (0, 0)
    };
    if kept {
        if index_size < CSTEP_INDEX_MIN {
            return Err(TableError::IndexSize);
        }
        w.require(
            header_size + index_size * (index_count - 1),
            CSTEP_INDEX_MIN,
        )?;
        if entry_size < CSTEP_ENTRY_MIN {
            return Err(TableError::EntrySize);
        }
        w.require(
            header_size + index_size * index_count + entry_size * (entry_count - 1),
            CSTEP_ENTRY_MIN,
        )?;
    }
    Ok(Some(CstepTable {
        bytes: w.bytes,
        header_size,
        index_size,
        index_count,
        entry_size,
        entry_count,
        header_tail,
    }))
}

// ---------------------------------------------------------------- BOOST 1.x

/// One BOOST row as read by stock (`"3w"`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BoostRow {
    pub word0: u16,
    pub min_mhz: u16,
    pub max_mhz: u16,
}

impl BoostRow {
    /// `word0 & 0x1f`: mapped by `_nv000177rm`; `0x10` skips the row
    /// (`_nv000243rm` `0x063e312d`-`0x063e3136`).
    pub const fn low5(self) -> u8 {
        (self.word0 & 0x1f) as u8
    }

    /// `(word0 >> 5) & 0x1f` (`0x063e3162`-`0x063e3168`).
    /// Raw high five bits, exposed to make the source key field inspectable.
    pub const fn high5(self) -> u8 {
        ((self.word0 >> 5) & 0x1f) as u8
    }

    /// The second byte of the emitted row's key dword: `_nv000178rm(high5)`
    /// (`0x063e316b`, `0x063e3174`).
    pub const fn key_byte(self) -> u8 {
        high_key_byte(self.high5())
    }

    /// Stock skips the row when `low5 == 0x10`, or when `_nv000177rm` fails or
    /// maps the field to zero; the latter depends on the descriptor selector
    /// and is not decoded.
    pub const fn skipped_by_low5(self) -> bool {
        self.low5() == 0x10
    }

    pub const fn min_khz(self) -> u32 {
        self.min_mhz as u32 * 1000
    }

    pub const fn max_khz(self) -> u32 {
        self.max_mhz as u32 * 1000
    }
}

/// One BOOST subentry as read by stock (`"2b2w"`). Stock stores the two words
/// times 1000 at descriptor `+4` / `+8` (`0x063e3254`-`0x063e3299`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BoostSubentry {
    /// Byte 0: mapped by `_nv000177rm`; `0x10` skips the subentry.
    pub selector: u8,
    /// Byte 1: stored at descriptor `+1`.
    pub second: u8,
    pub word_a_mhz: u16,
    pub word_b_mhz: u16,
}

/// A validated BOOST table; records are read on demand.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BoostTable<'a> {
    bytes: &'a [u8],
    version: u8,
    header_size: usize,
    row_size: usize,
    sub_size: usize,
    sub_count: usize,
    row_count: usize,
}

impl<'a> BoostTable<'a> {
    pub const fn version(&self) -> u8 {
        self.version
    }
    /// Rows in the table: 0 when the header says 0.
    pub const fn row_count(&self) -> usize {
        self.row_count
    }
    /// Subentries per row: 0 when the subentry size is 0 (version 1.0 has none).
    pub const fn subentry_count(&self) -> usize {
        self.sub_count
    }

    fn row_at(&self, i: usize) -> Option<usize> {
        let stride = self
            .row_size
            .checked_add(self.sub_size.checked_mul(self.sub_count)?)?;
        self.header_size.checked_add(stride.checked_mul(i)?)
    }

    pub fn row(&self, i: usize) -> Option<BoostRow> {
        if i >= self.row_count {
            return None;
        }
        let at = self.row_at(i)?;
        Some(BoostRow {
            word0: le::get::u16(self.bytes, at)?,
            min_mhz: le::get::u16(self.bytes, at.checked_add(2)?)?,
            max_mhz: le::get::u16(self.bytes, at.checked_add(4)?)?,
        })
    }

    pub fn subentry(&self, row: usize, j: usize) -> Option<BoostSubentry> {
        if row >= self.row_count || j >= self.sub_count {
            return None;
        }
        let at = self
            .row_at(row)?
            .checked_add(self.row_size)?
            .checked_add(self.sub_size.checked_mul(j)?)?;
        Some(BoostSubentry {
            selector: *self.bytes.get(at)?,
            second: *self.bytes.get(at.checked_add(1)?)?,
            word_a_mhz: le::get::u16(self.bytes, at.checked_add(2)?)?,
            word_b_mhz: le::get::u16(self.bytes, at.checked_add(4)?)?,
        })
    }
}

/// Decode a BOOST table at `table` (`None`: no table pointer, absent).
///
/// Accepts what stock's `_nv000243rm` accepts: version `0x10` with header size
/// exactly 4 (`row_size`, `row_count` at bytes 2 and 3) or version `0x11` with
/// header size at least 6 (bytes 2..5: row size, subentry size, subentry count,
/// row count); a zero row count (success before any size check); row size at
/// least 6; subentry size 0 or at least 6.
pub fn decode_boost<'a>(
    rom: &'a [u8],
    table: Option<usize>,
) -> Result<Option<BoostTable<'a>>, TableError> {
    let Some(table) = table else { return Ok(None) };
    let w = Window::new(rom, table)?;
    let version = w.byte(0)?;
    let header_size = usize::from(w.byte(1)?);
    let (row_size, sub_size, sub_count, row_count) = match version {
        0x10 => {
            if header_size != 4 {
                return Err(TableError::HeaderSize);
            }
            w.require(0, 4)?;
            (usize::from(w.byte(2)?), 0, 0, w.byte(3)?)
        }
        0x11 => {
            if header_size < 6 {
                return Err(TableError::HeaderSize);
            }
            w.require(0, 6)?;
            (
                usize::from(w.byte(2)?),
                usize::from(w.byte(3)?),
                usize::from(w.byte(4)?),
                w.byte(5)?,
            )
        }
        _ => return Err(TableError::Version),
    };
    let mut kept = BoostTable {
        bytes: w.bytes,
        version,
        header_size,
        row_size,
        sub_size,
        sub_count: 0,
        row_count: 0,
    };
    if row_count == 0 {
        return Ok(Some(kept));
    }
    if row_size < BOOST_ROW_MIN {
        return Err(TableError::RowSize);
    }
    if sub_size != 0 && sub_size < BOOST_SUB_MIN {
        return Err(TableError::SubentrySize);
    }
    kept.row_count = usize::from(row_count);
    kept.sub_count = if sub_size == 0 { 0 } else { sub_count };
    // Last row, last subentry (or the row itself when there are none).
    let last = kept.row_count - 1;
    let row_at = kept.row_at(last).ok_or_else(|| w.short())?;
    w.require(row_at, BOOST_ROW_MIN)?;
    if kept.sub_count != 0 {
        w.require(
            row_at + row_size + sub_size * (kept.sub_count - 1),
            BOOST_SUB_MIN,
        )?;
    }
    Ok(Some(kept))
}

/// Both tables of one image. `None` is "absent"; a non-Maxwell image is absent
/// (the evidence covers GM107, GM108, GM200, GM204 and GM206 only). The caller
/// resolves the BIT pointers; a Maxwell image with neither pointer is absent.
#[derive(Clone, Copy, Debug)]
pub struct MaxwellPerfTables<'a> {
    pub cstep: Option<CstepTable<'a>>,
    pub boost: Option<BoostTable<'a>>,
}

pub fn decode_maxwell_perf_tables<'a>(
    rom: &'a [u8],
    is_maxwell: bool,
    cstep_pointer: Option<usize>,
    boost_pointer: Option<usize>,
) -> Result<MaxwellPerfTables<'a>, TableError> {
    if !is_maxwell {
        return Ok(MaxwellPerfTables {
            cstep: None,
            boost: None,
        });
    }
    Ok(MaxwellPerfTables {
        cstep: decode_cstep10(rom, cstep_pointer)?,
        boost: decode_boost(rom, boost_pointer)?,
    })
}

// ---------------------------------------------------------------- selection

/// Provenance of the selection inputs (`PerfBlock`, `PerfDomain`,
/// `PerfBoostRow`, `PerfSelectionState`): the offsets are what the selection
/// instructions read. Where stock's own source of a value is not established
/// (`offset_khz`, `pstate_limit`, `voltage_blocked`; `lowest_khz` rests on the
/// adjudication only) the value is caller-supplied and stock's source is not
/// established; see the rea record.
///
/// The per-(domain, P-state) block of stock's Perf object at
/// `Perf + 0x1bc8 + 0x168*domain + 0x20*(pstate+1)`: range bytes `+0`/`+1`,
/// lowest clamp `+4` (`Perf+0x1bcc`), offset `+0x10` (`Perf+0x1bf8+0x20*pstate`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PerfBlock {
    /// First BOOST row of the range (`+0`).
    pub first: u8,
    /// End of the BOOST row range (`+1`); 0 means no range.
    pub end: u8,
    pub lowest_khz: u32,
    pub offset_khz: u32,
}

/// One domain record of Perf (`Perf+0x1bc0+0x168*i`; record 0 is stock's
/// sentinel). `blocks[p]` is the block for P-state `p`.
#[derive(Clone, Copy, Debug)]
pub struct PerfDomain<'a> {
    /// Record dword 0, compared with the requested domain kind.
    pub kind: u32,
    pub blocks: &'a [PerfBlock],
}

/// A BOOST row as the selection sees it in `*(Perf+0x1b80)` after
/// `_nv050986rm` rebuilt it: max kHz at `+8`, CSTEP entry range bytes at
/// `+0xe` and `+0xf`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PerfBoostRow {
    pub max_khz: u32,
    pub entry_first: u8,
    pub entry_end: u8,
}

/// The parts of stock's Perf and Volt objects the selection reads.
#[derive(Clone, Copy, Debug)]
pub struct PerfSelectionState<'a> {
    /// Domain records; their number is `Perf+0x1bb8`.
    pub domains: &'a [PerfDomain<'a>],
    /// `[[Perf+0x380]+0x190]`; `None` when `Perf+0x380` is null.
    pub pstate_limit: Option<u32>,
    /// The rows at `*(Perf+0x1b80)`.
    pub boost_rows: &'a [PerfBoostRow],
    /// `[Volt+0x152] != 0` (`_nv060798rm` `0x06b39468`).
    pub voltage_blocked: bool,
}

/// Why a selection failed. The first group carries stock's status, the second
/// group are local refusals where stock would read memory outside the state it
/// was given.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SelectionError {
    /// `0x52`: no domain record has the requested kind (`_nv051013rm` `0x06a002c8`).
    NoDomain,
    /// `0x52`: matched domain index 0, stock's sentinel record
    /// (`_nv050418rm` `0x069ff425`-`0x069ff427`; the other `0x52` condition,
    /// index not below the count, cannot hold for a scanned index).
    DomainIndex,
    /// `0x4a`: the P-state collection limit (0xb when there is none) is below
    /// the P-state index (`0x069ff40f`-`0x069ff412`).
    PstateAboveLimit,
    /// `0x4a`: no P-state collection, or its limit is the sentinel `0xb`
    /// (`0x069ff42d`-`0x069ff444`).
    CollectionUnavailable,
    /// `0x4a`: the block's range end byte is 0 (`0x069ff464`-`0x069ff46d`).
    EmptyBoostRange,
    /// `0x56`: `[Volt+0x152] != 0`, checked first (`_nv060798rm` `0x06b39468`).
    VoltageBlocked,
    /// `0x56`: domain kind neither 7 nor 13 (`0x06b39471`-`0x06b39479`).
    UnsupportedDomain,
    /// Local: the domain has no block for the P-state index.
    BlockMissing,
    /// Local: the BOOST row the selection needs is not in `boost_rows`.
    BoostRowMissing,
    /// Local: the CSTEP entry the selection needs is not in the table.
    EntryMissing,
}

impl SelectionError {
    pub const fn stock_status(self) -> Option<u32> {
        match self {
            Self::NoDomain | Self::DomainIndex => Some(0x52),
            Self::PstateAboveLimit | Self::CollectionUnavailable | Self::EmptyBoostRange => {
                Some(0x4a)
            }
            Self::VoltageBlocked | Self::UnsupportedDomain => Some(0x56),
            Self::BlockMissing | Self::BoostRowMissing | Self::EntryMissing => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SelectedStep {
    /// Index chosen in the domain's BOOST row range.
    pub boost_row: u8,
    /// Index of the chosen CSTEP entry.
    pub entry_index: u8,
    pub entry: CstepEntry,
    /// The 16 bytes stock leaves in the caller's buffer: the entry's
    /// `+0x0c..+0x1c` with byte 0 replaced by the class (1 for kind 13, 3 for
    /// kind 7).
    pub output: [u8; 16],
}

/// The first position in `first..last` whose key is at least `target`, else
/// `last` (stock never compares the element at `last`); `first >= last`
/// yields `first`. `last` is `end - 1` as a signed value, so `end == 0` gives
/// -1. `key(i)` is `None` when the element is missing.
fn first_at_least(
    first: u8,
    end: u8,
    mut key: impl FnMut(u8) -> Option<u32>,
    target: u32,
) -> Option<u8> {
    let last = i32::from(end) - 1;
    if i32::from(first) >= last {
        return Some(first);
    }
    let mut i = first;
    loop {
        if key(i)? >= target {
            return Some(i);
        }
        i += 1;
        if i32::from(i) >= last {
            return Some(i);
        }
    }
}

/// [D] Stock `_nv051013rm` for one `(domain kind, P-state, request)`; never
/// executed against stock. `request_khz` is the requested frequency. Checks
/// run in stock's order.
pub fn select_cstep(
    state: &PerfSelectionState<'_>,
    cstep: &CstepTable<'_>,
    domain_kind: u32,
    pstate_index: u32,
    request_khz: u32,
) -> Result<SelectedStep, SelectionError> {
    // `_nv051013rm` `0x06a0017f`-`0x06a001b4`: first record of this kind.
    let (domain, record) = state
        .domains
        .iter()
        .enumerate()
        .find(|(_, d)| d.kind == domain_kind)
        .ok_or(SelectionError::NoDomain)?;
    // `_nv050418rm`.
    if state.pstate_limit.unwrap_or(PSTATE_LIMIT_NONE) < pstate_index {
        return Err(SelectionError::PstateAboveLimit);
    }
    // The second `0x52` condition (index not below the count) cannot hold for
    // an index the scan above found; only index 0 can reach this exit.
    if domain == 0 {
        return Err(SelectionError::DomainIndex);
    }
    if matches!(state.pstate_limit, None | Some(PSTATE_LIMIT_NONE)) {
        return Err(SelectionError::CollectionUnavailable);
    }
    let block = usize::try_from(pstate_index)
        .ok()
        .and_then(|p| record.blocks.get(p))
        .copied()
        .ok_or(SelectionError::BlockMissing)?;
    if block.end == 0 {
        return Err(SelectionError::EmptyBoostRange);
    }
    // `_nv051013rm` `0x06a001e7`-`0x06a0020e`: 32-bit wrap, signed raise to the
    // lowest, then 500 off when unsigned above 500.
    let mut target = request_khz.wrapping_sub(block.offset_khz);
    if (target as i32) < (block.lowest_khz as i32) {
        target = block.lowest_khz;
    }
    if target > SELECTION_TOLERANCE_KHZ {
        target -= SELECTION_TOLERANCE_KHZ;
    }
    // `_nv050418rm` `0x069ff47e`-`0x069ff4b0`. `end <= first` is logged by
    // stock and the scan continues with `first`, which the helper yields.
    let rows = state.boost_rows;
    let boost_row = first_at_least(
        block.first,
        block.end,
        |i| rows.get(usize::from(i)).map(|r| r.max_khz),
        target,
    )
    .ok_or(SelectionError::BoostRowMissing)?;
    let row = rows
        .get(usize::from(boost_row))
        .ok_or(SelectionError::BoostRowMissing)?;
    // `_nv051013rm` `0x06a00231`-`0x06a002e2`.
    let entry_index = first_at_least(
        row.entry_first,
        row.entry_end,
        |i| cstep.entry(usize::from(i)).map(|e| e.khz),
        target,
    )
    .ok_or(SelectionError::EntryMissing)?;
    let entry = cstep
        .entry(usize::from(entry_index))
        .ok_or(SelectionError::EntryMissing)?;
    // `_nv060798rm`.
    if state.voltage_blocked {
        return Err(SelectionError::VoltageBlocked);
    }
    let class = match domain_kind {
        DOMAIN_KIND_CLASS1 => 1,
        DOMAIN_KIND_CLASS3 => 3,
        _ => return Err(SelectionError::UnsupportedDomain),
    };
    let mut output = entry.request_bytes();
    output[0] = class;
    Ok(SelectedStep {
        boost_row,
        entry_index,
        entry,
        output,
    })
}

#[cfg(test)]
#[path = "maxwell_cstep_boost_tests.rs"]
mod tests;
