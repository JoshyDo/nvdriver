//! Pascal clock programs for the legacy CLK unit's class 0x02 group.

use super::{
    gp107_clock_domains::ClockDomains,
    gp107_clock_fll::{LUT_POINTS, LUT_STEP_UV},
    gp107_clock_points::VF_POINT_CAPACITY,
    gp107_clock_vfe::ClockVfe,
    gp107_vfe_boards::BoardInfo,
    rom_bit,
};
use crate::le;
use crate::rmapi::nvml_ctrl::GP102_LOW_SYS_BOARDS;
use nv_rs_abi::NvStatus;

const CLASS: u8 = 0x02;
const ROM_HEADER_BYTES: usize = 8;
// Clock Programming Table 1.0 record layout: 13-byte base entry (header byte 2) +
// 3 * SLAVE_COUNT (4) slave entries + 2 * VF_ENTRY_COUNT (1) VF entry = 27 bytes.
const ROM_PROGRAM_BYTES: usize = 27;
const ROM_MAX_MHZ_OFFSET: usize = 1;
// The limit of an FLL program on how steep its V/F curve is. From the base voltage (uV) up, the PMU lets the clock of a
// point be at most one step above the clock of the point before it. The ramp is in MHz for each uV (20.12 fixed point);
// 0 is no limit.
const ROM_SMOOTH_BASE_OFFSET: usize = 5;
const ROM_SMOOTH_RAMP_OFFSET: usize = 9;
const ROM_SLAVES_OFFSET: usize = 13;
const ROM_VFE_INDEX_OFFSET: usize = 25;
const SLAVE_COUNT: u8 = 4;
const VF_ENTRY_COUNT: u8 = 1;

const SLOT_COUNT: usize = 255;
const HEADER_BYTES: usize = 0x30;
const PROGRAM_BYTES: usize = 0xb0;
pub const GROUP_BYTES: usize = HEADER_BYTES + SLOT_COUNT * PROGRAM_BYTES;

const MASTER_RATIO: u8 = 0;
const MASTER_TABLE: u8 = 1;
const SLAVE: u8 = 2;
const PLL: u8 = 0;
const FLL: u8 = 2;

/// The programs that stock changes on some boards after it reads the VBIOS. Later VBIOS images of the boards have the
/// same numbers in the table.
#[derive(Clone, Copy)]
struct BoardPrograms {
    /// For [`GPC_PROGRAM`]: see [`ROM_SMOOTH_RAMP_OFFSET`].
    smooth_ramp: Option<u32>,
    /// SYS at 85 % of GPC and 3240 MHz, not 90 % and 3417 MHz.
    low_sys: bool,
}

const GPC_PROGRAM: usize = 12;
const SYS_PROGRAM: usize = 26;
const SYS_RATIO_OFFSET: usize = ROM_SLAVES_OFFSET + 3 + 1;

impl BoardPrograms {
    fn of(rom: &[u8], records: &[[u8; ROM_PROGRAM_BYTES]]) -> Self {
        // [D] `_nv020001rm` of 580.178.04.
        const GP102_TO_GP106: u32 = 0x0152_1937;
        const GP107_AND_GP108: u32 = 0x0152_7a2e;
        const RAMP_48: [(&[u8], u32); 17] = [
            (b"G6100000400", GP102_TO_GP106),
            (b"G6110000400", GP102_TO_GP106),
            (b"G6110030450", GP102_TO_GP106),
            (b"G6110050350", GP102_TO_GP106),
            (b"G6110051350", GP102_TO_GP106),
            (b"G4100015140", GP102_TO_GP106),
            (b"G4100020300", GP102_TO_GP106),
            (b"G4100025150", GP102_TO_GP106),
            (b"G4100030400", GP102_TO_GP106),
            (b"G4100040410", GP102_TO_GP106),
            (b"G4100050410", GP102_TO_GP106),
            (b"G4100100100", GP102_TO_GP106),
            (b"G4110000400", GP102_TO_GP106),
            (b"G4110020200", GP102_TO_GP106),
            (b"G4110077200", GP102_TO_GP106),
            (b"G4130000400", GP102_TO_GP106),
            (b"G4130005410", GP102_TO_GP106),
        ];
        const RAMP_54: [(&[u8], u32); 6] = [
            (b"G2100000400", GP107_AND_GP108),
            (b"G2100001300", GP107_AND_GP108),
            (b"G1100000300", GP107_AND_GP108),
            (b"G1100002310", GP107_AND_GP108),
            (b"G1110000310", GP107_AND_GP108),
            (b"G1110001310", GP107_AND_GP108),
        ];
        let board = BoardInfo::of(rom);
        let ratio_program = |record: &&[u8; ROM_PROGRAM_BYTES]| record[0] & 0x0f == MASTER_RATIO;
        let gpc = records.get(GPC_PROGRAM).filter(ratio_program);
        let sys = records.get(SYS_PROGRAM);
        Self {
            smooth_ramp: gpc.and_then(|_| {
                if board.is_on(&RAMP_48) {
                    Some(48)
                } else {
                    board.is_on(&RAMP_54).then_some(54)
                }
            }),
            low_sys: gpc.is_some_and(|gpc| gpc[SYS_RATIO_OFFSET] == 90)
                && sys.is_some_and(|sys| le::idx::u16(sys, ROM_MAX_MHZ_OFFSET) == 3417)
                && board.is_on(&GP102_LOW_SYS_BOARDS),
        }
    }

    fn apply(self, index: usize, record: &mut [u8; ROM_PROGRAM_BYTES]) {
        if index == GPC_PROGRAM {
            if let Some(ramp) = self.smooth_ramp {
                le::idx::put_u32(record, ROM_SMOOTH_BASE_OFFSET, 500_000);
                le::idx::put_u32(record, ROM_SMOOTH_RAMP_OFFSET, ramp);
            }
            if self.low_sys {
                record[SYS_RATIO_OFFSET] = 85;
            }
        } else if index == SYS_PROGRAM && self.low_sys {
            le::idx::put_u16(record, ROM_MAX_MHZ_OFFSET, 3240);
        }
    }
}

pub struct ClockPrograms<'a> {
    vbios_records: &'a [[u8; ROM_PROGRAM_BYTES]],
    board: BoardPrograms,
}

#[derive(Clone, Copy)]
pub enum VfSource {
    Frequency { max_mhz: u16, step_mhz: u8 },
    FllVoltage,
}

#[derive(Clone, Copy)]
pub struct VfProgram {
    pub program_index: u8,
    pub first: u16,
    pub last: u16,
    pub min_mhz: u16,
    pub max_mhz: u16,
    pub source: VfSource,
}

impl VfProgram {
    /// Expected serialized MHz for a `VfSource::Frequency` point at `index`,
    /// or `None` for `VfSource::FllVoltage`.
    pub fn expected_frequency_mhz(&self, index: u16) -> Result<Option<u16>, NvStatus> {
        match self.source {
            VfSource::FllVoltage => Ok(None),
            VfSource::Frequency { max_mhz, step_mhz } => self
                .last
                .checked_sub(index)
                .and_then(|steps| steps.checked_mul(u16::from(step_mhz)))
                .and_then(|diff| max_mhz.checked_sub(diff))
                .map(Some)
                .ok_or(NvStatus::INVALID_ARGUMENT),
        }
    }

    /// Expected input microvolts serialized for a `VfSource::FllVoltage` point at `index`,
    /// or `None` for `VfSource::Frequency`.
    pub fn expected_voltage_uv(&self, index: u16) -> Result<Option<u32>, NvStatus> {
        match self.source {
            VfSource::Frequency { .. } => Ok(None),
            VfSource::FllVoltage => index
                .checked_sub(self.first)
                .and_then(|step| {
                    super::gp107_clock_fll::LUT_MIN_UV.checked_add(
                        u32::from(step).checked_mul(super::gp107_clock_fll::LUT_STEP_UV)?,
                    )
                })
                .map(Some)
                .ok_or(NvStatus::INVALID_ARGUMENT),
        }
    }
}

fn clock_source(flags: u8) -> u8 {
    (flags >> 4) & 7
}

impl<'a> ClockPrograms<'a> {
    /// Parse the Pascal single-rail clock programming table.
    pub fn from_rom(rom: &'a [u8]) -> Result<Self, NvStatus> {
        let token = super::gp107_voltage::locate_token_v2(rom, rom_bit::BitTokenId::Clock)?;
        if token.len() < 0x18 {
            return Err(NvStatus(0x56));
        }
        let table = super::gp107_voltage::table_slice(rom, token, 0x0c)?;
        let &[0x10, 8, 13, count, 3, SLAVE_COUNT, 2, VF_ENTRY_COUNT, ..] = table else {
            return Err(NvStatus::NOT_SUPPORTED);
        };
        if count == 0 {
            return Err(NvStatus::NOT_SUPPORTED);
        }
        let records_end = ROM_HEADER_BYTES + usize::from(count) * ROM_PROGRAM_BYTES;
        let records = table
            .get(ROM_HEADER_BYTES..records_end)
            .ok_or(NvStatus::INVALID_ARGUMENT)?
            .as_chunks::<ROM_PROGRAM_BYTES>()
            .0;
        for record in records {
            if record[0] & 0x0f > SLAVE || clock_source(record[0]) > FLL {
                return Err(NvStatus::NOT_SUPPORTED);
            }
            if record[0] & 0x0f == MASTER_RATIO {
                let slaves = record[ROM_SLAVES_OFFSET..ROM_VFE_INDEX_OFFSET]
                    .as_chunks::<3>()
                    .0;
                for (i, a) in slaves.iter().enumerate() {
                    if a[1] == 0 {
                        continue;
                    }
                    for b in &slaves[i + 1..] {
                        if b[0] == a[0] && b[1] != 0 && b[1] != a[1] {
                            return Err(NvStatus::NOT_SUPPORTED);
                        }
                    }
                }
            }
        }
        Ok(Self {
            vbios_records: records,
            board: BoardPrograms::of(rom, records),
        })
    }

    /// Program `index` with the change that stock makes for the board.
    fn record(&self, index: usize) -> Option<[u8; ROM_PROGRAM_BYTES]> {
        let mut record = *self.vbios_records.get(index)?;
        self.board.apply(index, &mut record);
        Some(record)
    }

    fn records(&self) -> impl Iterator<Item = [u8; ROM_PROGRAM_BYTES]> + '_ {
        (0..self.vbios_records.len()).filter_map(|index| self.record(index))
    }

    pub fn validate_vfe(&self, vfe: &ClockVfe<'_>) -> Result<(), NvStatus> {
        for record in self.records() {
            let index = record[ROM_VFE_INDEX_OFFSET];
            if record[0] & 0x0f != SLAVE && index != u8::MAX && !vfe.has_equation(index) {
                return Err(NvStatus::NOT_SUPPORTED);
            }
        }
        Ok(())
    }

    pub fn slave_ratio(&self, program: u8, domain: u8) -> Option<u8> {
        let record = self.record(usize::from(program))?;
        if record[0] & 0x0f != MASTER_RATIO {
            return None;
        }
        record[ROM_SLAVES_OFFSET..ROM_VFE_INDEX_OFFSET]
            .as_chunks::<3>()
            .0
            .iter()
            .find(|entry| entry[0] == domain && entry[1] != 0)
            .map(|entry| entry[1])
    }

    /// Visit V/F point ranges in their PMU allocation order. The class 0x05
    /// group must use the same order, including the ranges allocated by FLL.
    pub fn visit_vf_programs(
        &self,
        domains: &ClockDomains<'_>,
        fll_point_count: u8,
        mut visitor: impl FnMut(VfProgram) -> Result<(), NvStatus>,
    ) -> Result<(), NvStatus> {
        let mut next = 0u16;
        let mut visited = [0u8; SLOT_COUNT.div_ceil(8)];
        for domain in domains.domains() {
            let Some((first, last)) = domain.program_range else {
                continue;
            };
            if first > last || usize::from(last) >= self.vbios_records.len() {
                return Err(NvStatus::INVALID_ARGUMENT);
            }
            if domain.master_index.is_some() {
                continue;
            }
            let mut previous_max = 0u16;
            for program_index in first..=last {
                let index = usize::from(program_index);
                let record = self.record(index).ok_or(NvStatus::INVALID_ARGUMENT)?;
                let bit = 1 << (index % 8);
                if record[0] & 0x0f == SLAVE || visited[index / 8] & bit != 0 {
                    return Err(NvStatus::NOT_SUPPORTED);
                }
                visited[index / 8] |= bit;

                let max_mhz = le::idx::u16(&record, ROM_MAX_MHZ_OFFSET);
                let lower_bound = previous_max;
                if max_mhz <= lower_bound {
                    return Err(NvStatus::NOT_SUPPORTED);
                }
                previous_max = max_mhz;
                if record[ROM_VFE_INDEX_OFFSET] == u8::MAX {
                    continue;
                }
                let source = clock_source(record[0]);
                let (point_source, count) = if source == FLL {
                    (VfSource::FllVoltage, u16::from(fll_point_count))
                } else {
                    let step_mhz = if source == PLL { record[4] } else { 0 };
                    let count = if step_mhz == 0 {
                        1
                    } else {
                        let span = max_mhz
                            .checked_sub(lower_bound)
                            .and_then(|span| span.checked_sub(1))
                            .ok_or(NvStatus::NOT_SUPPORTED)?;
                        1 + span / u16::from(step_mhz)
                    };
                    (VfSource::Frequency { max_mhz, step_mhz }, count)
                };
                if count == 0 || usize::from(next) + usize::from(count) > VF_POINT_CAPACITY {
                    return Err(NvStatus::NOT_SUPPORTED);
                }
                visitor(VfProgram {
                    program_index,
                    first: next,
                    last: next + count - 1,
                    min_mhz: lower_bound,
                    max_mhz,
                    source: point_source,
                })?;
                next += count;
            }
        }
        Ok(())
    }

    pub fn serialize_group(
        &self,
        domains: &ClockDomains<'_>,
        vfe: &ClockVfe<'_>,
        fll_point_count: u8,
        out: &mut [u8],
    ) -> Result<(), NvStatus> {
        if out.len() != GROUP_BYTES || fll_point_count != LUT_POINTS {
            return Err(NvStatus::INVALID_ARGUMENT);
        }
        self.validate_vfe(vfe)?;
        let mut allocated_points = 0usize;
        self.visit_vf_programs(domains, fll_point_count, |p| {
            allocated_points += usize::from(p.last - p.first) + 1;
            Ok(())
        })?;
        if allocated_points == 0 {
            return Err(NvStatus::NOT_SUPPORTED);
        }
        super::gp107_voltage::init_boardobj_header(
            out,
            CLASS,
            u8::MAX,
            CLASS,
            self.vbios_records.len() as u16,
        );
        out[0x28] = SLAVE_COUNT;
        out[0x29] = VF_ENTRY_COUNT;
        for (index, record) in self.records().enumerate() {
            out[8 + index / 8] |= 1 << (index % 8);
            let start = HEADER_BYTES + index * PROGRAM_BYTES;
            let row = &mut out[start..start + PROGRAM_BYTES];
            let usage = record[0] & 0x0f;
            row[0] = match usage {
                MASTER_RATIO => 3,
                MASTER_TABLE => 4,
                _ => 1,
            };
            row[6] = clock_source(record[0]);
            row[8] = record[1];
            row[9] = record[2];
            if row[6] == PLL {
                row[0x0a] = record[3];
                row[0x0b] = record[4];
            }
            if usage == SLAVE {
                continue;
            }
            row[0x0d] = record[0] >> 7;
            row[0x0e] = record[ROM_VFE_INDEX_OFFSET];
            // The firmware consumes a byte-sized VFE index and two aligned
            // 16-bit V/F point indices. Byte 0x0f is alignment padding.
            le::idx::put_u16(row, 0x10, u16::MAX);
            le::idx::put_u16(row, 0x12, u16::MAX);
            if row[6] == FLL {
                let ramp = le::idx::u32(&record, ROM_SMOOTH_RAMP_OFFSET);
                let step_mhz = (u64::from(ramp) * u64::from(LUT_STEP_UV)) >> 12;
                let base_uv = le::idx::u32(&record, ROM_SMOOTH_BASE_OFFSET);
                le::idx::put_u32(row, 0x50, base_uv);
                le::idx::put_u32(row, 0x54, ramp);
                // Stock too keeps only the low 16 bits.
                le::idx::put_u16(row, 0x58, step_mhz as u16);
            }
            for (slot, entry) in record[ROM_SLAVES_OFFSET..ROM_VFE_INDEX_OFFSET]
                .as_chunks::<3>()
                .0
                .iter()
                .enumerate()
            {
                if usage == MASTER_RATIO {
                    let offset = 0x5d + slot * 2;
                    row[offset] = entry[0];
                    row[offset + 1] = entry[1];
                } else {
                    let offset = 0x5e + slot * 4;
                    row[offset] = entry[0];
                    le::idx::put_u16(row, offset + 2, le::idx::u16(entry, 1) & 0x3fff);
                }
            }
        }

        self.visit_vf_programs(domains, fll_point_count, |program| {
            let start = HEADER_BYTES + usize::from(program.program_index) * PROGRAM_BYTES;
            le::idx::put_u16(out, start + 0x10, program.first);
            le::idx::put_u16(out, start + 0x12, program.last);
            Ok(())
        })
    }
}

#[cfg(test)]
mod tests {
    extern crate std;

    use super::*;

    #[test]
    fn vf_point_allocator_uses_the_class_05_capacity() {
        let mut rom = super::super::gp107_voltage::test_rom::synthetic_bit_rom(
            0x100,
            0x20,
            &[(b'C', 2, 16, 0x50)],
        );
        rom[0x58..0x5c].copy_from_slice(&0x80u32.to_le_bytes());
        rom[0x80..0x87].copy_from_slice(&[0x10, 7, 9, 9, 2, 0, 0]);
        for (record, (usage, program)) in rom[0x87..0xd8].as_chunks_mut::<9>().0.iter_mut().zip([
            (1, 0),
            (2, 0),
            (1, 1),
            (2, 0),
            (2, 0),
            (0, 0),
            (0, 0),
            (1, 2),
            (2, 0),
        ]) {
            record[0] = usage;
            record[1] = program;
            record[2] = program;
        }
        let domains = ClockDomains::from_rom(&rom).unwrap();
        let mut records = [[0; ROM_PROGRAM_BYTES]; 3];
        records[0][4] = 1;
        records[1][1..3].copy_from_slice(&405u16.to_le_bytes());
        records[1][ROM_VFE_INDEX_OFFSET] = u8::MAX;

        for (first_count, second_count, expected) in [
            (256u16, 1u16, Ok(())),
            (2047, 1, Ok(())),
            (2047, 2, Err(NvStatus::NOT_SUPPORTED)),
        ] {
            records[0][1..3].copy_from_slice(&first_count.to_le_bytes());
            records[2][1..3].copy_from_slice(&second_count.to_le_bytes());
            records[2][4] = 1;
            let mut next = 0;
            let actual = ClockPrograms {
                vbios_records: &records,
                board: BoardPrograms {
                    smooth_ramp: None,
                    low_sys: false,
                },
            }
            .visit_vf_programs(&domains, 1, |program| {
                assert_eq!(program.first, next);
                next = program.last + 1;
                Ok(())
            });
            assert_eq!(actual, expected);
            if actual.is_ok() {
                assert_eq!(next, first_count + second_count);
            }
        }
    }

    #[test]
    fn from_rom_accepts_tesla_p40_extended_source_data_bytes() {
        let mut rom_zero = super::super::gp107_voltage::test_rom::synthetic_pascal_clock_rom();
        // Give the 3 master domains (0, 2, 7) disjoint program index ranges: 0..=1, 2..=2, 3..=3.
        for (dom, first, last) in [(0usize, 0u8, 1u8), (2, 2, 2), (7, 3, 3)] {
            let off = 0x307 + dom * 9;
            rom_zero[off + 1] = first;
            rom_zero[off + 2] = last;
        }
        // ClockPrograms table @ 0x400 (Clock token + 0x0c) with 4 programs.
        rom_zero[0x20c..0x210].copy_from_slice(&0x0400u32.to_le_bytes());
        rom_zero[0x400..0x408].copy_from_slice(&[
            0x10,
            8,
            13,
            4,
            3,
            SLAVE_COUNT,
            2,
            VF_ENTRY_COUNT,
        ]);
        for (idx, max_mhz) in [1000u16, 1531, 1200, 3615].into_iter().enumerate() {
            let off = 0x408 + idx * ROM_PROGRAM_BYTES;
            let rec = &mut rom_zero[off..off + ROM_PROGRAM_BYTES];
            rec[0] = MASTER_RATIO | (FLL << 4);
            rec[1..3].copy_from_slice(&max_mhz.to_le_bytes());
            rec[3] = 0;
            rec[4] = 0;
        }

        // The numbers in the VBIOS of a Tesla P40: 500 mV and a ramp of 46.
        let mut rom_p40 = rom_zero.clone();
        for idx in 0..2 {
            let off = 0x408 + idx * ROM_PROGRAM_BYTES;
            rom_p40[off + 5..off + 13].copy_from_slice(&[0x20, 0xa1, 0x07, 0, 0x2e, 0, 0, 0]);
        }

        let vfe_rom = super::super::gp107_voltage::test_rom::synthetic_vfe_rom(16, &[0, 8]);
        let vfe = ClockVfe::from_rom(&vfe_rom).unwrap();
        let domains = ClockDomains::from_rom(&rom_zero).unwrap();
        let progs_zero = ClockPrograms::from_rom(&rom_zero).unwrap();
        let progs_p40 =
            ClockPrograms::from_rom(&rom_p40).expect("P40 extended source_data accepted");
        assert_eq!(progs_p40.vbios_records.len(), 4);

        let mut out_zero = std::vec![0u8; GROUP_BYTES];
        let mut out_p40 = std::vec![0u8; GROUP_BYTES];
        // Mismatched FLL point count must fail closed so class-02 and class-05 stay in sync.
        assert_eq!(
            progs_p40.serialize_group(&domains, &vfe, 4, &mut out_p40),
            Err(NvStatus::INVALID_ARGUMENT)
        );
        progs_zero
            .serialize_group(&domains, &vfe, LUT_POINTS, &mut out_zero)
            .unwrap();
        progs_p40
            .serialize_group(&domains, &vfe, LUT_POINTS, &mut out_p40)
            .unwrap();
        // NVIDIA's driver sends 500000 uV, 46 and 112 MHz for them.
        for idx in 0..2 {
            let row = HEADER_BYTES + idx * PROGRAM_BYTES;
            out_zero[row + 0x50..row + 0x5a]
                .copy_from_slice(&[0x20, 0xa1, 0x07, 0, 0x2e, 0, 0, 0, 0x70, 0]);
        }
        assert_eq!(out_p40, out_zero);
        // A master program referencing a disabled VFE equation (eq 0 disabled) fails closed.
        let bad_vfe_rom = super::super::gp107_voltage::test_rom::synthetic_vfe_rom(16, &[1]);
        let bad_vfe = ClockVfe::from_rom(&bad_vfe_rom).unwrap();
        assert_eq!(
            progs_p40.serialize_group(&domains, &bad_vfe, LUT_POINTS, &mut out_p40),
            Err(NvStatus::NOT_SUPPORTED)
        );

        let mut pts_zero = std::vec![0u8; super::super::gp107_clock_points::GROUP_BYTES];
        let mut pts_p40 = std::vec![0u8; super::super::gp107_clock_points::GROUP_BYTES];
        super::super::gp107_clock_points::serialize_group(&progs_zero, &domains, &mut pts_zero)
            .unwrap();
        super::super::gp107_clock_points::serialize_group(&progs_p40, &domains, &mut pts_p40)
            .unwrap();
        assert_eq!(pts_p40, pts_zero);

        let mut vf_zero = std::vec::Vec::new();
        let mut vf_p40 = std::vec::Vec::new();
        progs_zero
            .visit_vf_programs(&domains, LUT_POINTS, |p| {
                vf_zero.push((p.program_index, p.first, p.last));
                Ok(())
            })
            .unwrap();
        progs_p40
            .visit_vf_programs(&domains, LUT_POINTS, |p| {
                vf_p40.push((p.program_index, p.first, p.last));
                Ok(())
            })
            .unwrap();
        assert_eq!(vf_p40, vf_zero);
        assert_eq!(vf_p40.len(), 4);
    }

    /// A VBIOS of the board `name` with 27 programs, from `change` of the table.
    fn board_rom(
        name: &[u8; 11],
        build: u32,
        change: impl FnOnce(&mut [[u8; ROM_PROGRAM_BYTES]]),
    ) -> std::vec::Vec<u8> {
        use super::super::gp107_voltage::test_rom::{
            synthetic_bit_rom, synthetic_pascal_clock_rom,
        };
        let tokens = [(b'C', 2, 0x20, 0x0200), (b'i', 2, 0x42, 0x0780)];
        let mut rom = synthetic_bit_rom(0x800, 0x100, &tokens);
        rom[0x200..0x600].copy_from_slice(&synthetic_pascal_clock_rom()[0x200..0x600]);
        le::idx::put_u32(&mut rom, 0x780 + 7, build);
        rom[0x780 + 0x34..0x780 + 0x3c].copy_from_slice(&name[..8]);
        rom[0x780 + 0x30..0x780 + 0x33].copy_from_slice(&name[8..]);
        // One program for each of the three master domains.
        for (domain, program) in [(0, 0), (2, 1), (7, 2)] {
            let at = 0x307 + domain * 9;
            rom[at + 1..at + 3].copy_from_slice(&[program, program]);
        }
        le::idx::put_u32(&mut rom, 0x20c, 0x0400);
        rom[0x400..0x408].copy_from_slice(&[0x10, 8, 13, 27, 3, SLAVE_COUNT, 2, VF_ENTRY_COUNT]);
        let table = rom[0x408..0x408 + 27 * ROM_PROGRAM_BYTES]
            .as_chunks_mut::<ROM_PROGRAM_BYTES>()
            .0;
        for record in &mut *table {
            record[ROM_MAX_MHZ_OFFSET] = 100;
        }
        change(table);
        rom
    }

    /// What the PMU gets for the programs of a VBIOS.
    fn sent(rom: &[u8]) -> std::vec::Vec<[u8; PROGRAM_BYTES]> {
        let vfe_rom = super::super::gp107_voltage::test_rom::synthetic_vfe_rom(4, &[0]);
        let mut out = std::vec![0u8; GROUP_BYTES];
        ClockPrograms::from_rom(rom)
            .unwrap()
            .serialize_group(
                &ClockDomains::from_rom(rom).unwrap(),
                &ClockVfe::from_rom(&vfe_rom).unwrap(),
                LUT_POINTS,
                &mut out,
            )
            .unwrap();
        out[HEADER_BYTES..].as_chunks::<PROGRAM_BYTES>().0[..27].to_vec()
    }

    /// The expected numbers are the ones that 580.178.04 makes from a VBIOS of each of these boards.
    #[test]
    fn a_board_gets_the_curve_limit_of_stock() {
        const RATIO: u8 = MASTER_RATIO | FLL << 4;
        // Base voltage, ramp and step of program 12. No other program has a limit.
        let curve_limit = |name, build, flags, vbios: [u32; 2]| {
            let rows = sent(&board_rom(name, build, |table| {
                table[12][0] = flags;
                le::idx::put_u32(&mut table[12], 5, vbios[0]);
                le::idx::put_u32(&mut table[12], 9, vbios[1]);
            }));
            let limit =
                |row: &[u8; PROGRAM_BYTES]| [0x50, 0x54, 0x58].map(|at| le::idx::u32(row, at));
            for (index, row) in rows.iter().enumerate() {
                assert!(index == 12 || limit(row) == [0; 3], "program {index}");
            }
            limit(&rows[12])
        };
        for (name, newer, expected) in [
            (b"G6110050350", 0x0152_1937, [500_000, 48, 117]), // GTX 1080 Ti
            (b"G4130000400", 0x0152_1937, [500_000, 48, 117]), // GTX 1080
            (b"G4100020300", 0x0152_1937, [500_000, 48, 117]), // GTX 1060 3 GB
            (b"G2100001300", 0x0152_7a2e, [500_000, 54, 131]), // GTX 1050
            (b"G1100000300", 0x0152_7a2e, [500_000, 54, 131]), // GT 1030
        ] {
            let sent = |build, flags, vbios| curve_limit(name, build, flags, vbios);
            assert_eq!(sent(newer - 1, RATIO, [0, 0]), expected, "{name:?}");
            // A newer VBIOS has its own numbers.
            assert_eq!(sent(newer, RATIO, [0, 0]), [0; 3]);
            assert_eq!(sent(newer, RATIO, [500_000, 46]), [500_000, 46, 112]);
            // Stock changes only a program of the ratio type.
            assert_eq!(sent(newer - 1, MASTER_TABLE | FLL << 4, [0, 0]), [0; 3]);
            assert_eq!(sent(newer - 1, SLAVE | FLL << 4, [0, 0]), [0; 3]);
        }
        let other = |flags| curve_limit(b"G6100200895", 0, flags, [500_000, 46]);
        assert_eq!(other(RATIO), [500_000, 46, 112]); // Tesla P40
        assert_eq!(other(MASTER_TABLE | FLL << 4), [500_000, 46, 112]);
        // Stock reads the numbers only for an FLL, and sends none for a slave.
        assert_eq!(other(MASTER_RATIO | PLL << 4), [0; 3]);
        assert_eq!(other(SLAVE | FLL << 4), [0; 3]);
    }

    /// The expected numbers are the ones that 580.178.04 makes from a VBIOS of a GTX 1080 Ti.
    #[test]
    fn a_gtx_1080_ti_gets_the_sys_clock_of_stock() {
        // The ratio in the two places that use it, and the maximum clock.
        let sys = |name, build, percent: u8, mhz: u16| {
            let rom = board_rom(name, build, |table| {
                table[12][0] = MASTER_RATIO | FLL << 4;
                table[12][13..19].copy_from_slice(&[1, 97, 0, 3, percent, 0]);
                table[26][0] = SLAVE | FLL << 4;
                le::idx::put_u16(&mut table[26], 1, mhz);
            });
            let rows = sent(&rom);
            assert_eq!(rows[12][0x5d..0x60], [1, 97, 3]);
            let programs = ClockPrograms::from_rom(&rom).unwrap();
            assert_eq!(programs.slave_ratio(12, 1), Some(97));
            (
                rows[12][0x60],
                programs.slave_ratio(12, 3),
                le::idx::u16(&rows[26], 8),
            )
        };
        let vbios = (90, Some(90), 3417);
        assert_eq!(
            sys(b"G6110050350", 0x015d_87de, 90, 3417),
            (85, Some(85), 3240)
        );
        // A newer VBIOS, another board, and a listed one without both of the numbers that stock looks for.
        assert_eq!(sys(b"G6110050350", 0x015d_87df, 90, 3417), vbios);
        assert_eq!(sys(b"G6110500875", 0, 90, 3417), vbios);
        assert_eq!(sys(b"G6110050350", 0, 90, 3416), (90, Some(90), 3416));
        assert_eq!(sys(b"G6110050350", 0, 91, 3417), (91, Some(91), 3417));
    }

    #[test]
    #[ignore = "requires the GP107 board ROM and a PMU capture from NVIDIA's driver"]
    fn gp107_clock_programs_match_stock() {
        let rom = std::fs::read(std::env::var_os("GP107_BOARD_ROM").unwrap()).unwrap();
        let dir = std::path::PathBuf::from(std::env::var_os("GP107_STOCK_BOARD_GROUPS").unwrap());
        let capture = std::fs::read(dir.join("group_0d_02_07f3f0.bin")).unwrap();
        let fll_capture = std::fs::read(dir.join("group_0d_04_07ebc0.bin")).unwrap();
        let programs = ClockPrograms::from_rom(&rom).unwrap();
        let domains = ClockDomains::from_rom(&rom).unwrap();
        let vfe = ClockVfe::from_rom(&rom).unwrap();
        let mut output = std::vec![0u8; GROUP_BYTES];
        programs
            .serialize_group(&domains, &vfe, fll_capture[0x18], &mut output)
            .unwrap();
        assert_eq!(output.len(), capture.len());
        for (offset, (&actual, stock)) in output.iter().zip(capture).enumerate() {
            if offset >= HEADER_BYTES {
                let within_row = (offset - HEADER_BYTES) % PROGRAM_BYTES;
                let row_type = output[offset - within_row];
                let master_padding = matches!(row_type, 3 | 4) && within_row == 0x0f;
                let table_padding =
                    row_type == 4 && matches!(within_row, 0x5f | 0x63 | 0x67 | 0x6b);
                if master_padding || table_padding {
                    assert_eq!(actual, 0, "CLK class 0x02 padding offset {offset:#x}");
                    continue;
                }
            }
            assert_eq!(actual, stock, "CLK class 0x02 offset {offset:#x}");
        }
    }
    #[test]
    fn visit_vf_programs_rejects_non_increasing_max_mhz_for_fll_zero_step_and_skipped_vfe() {
        for (mode_flags, vfe_index) in [
            (FLL << 4, 0u8),     // FLL record
            (0u8, 0u8),          // zero-step PLL record
            (FLL << 4, u8::MAX), // skipped-VFE record
        ] {
            let mut rom = super::super::gp107_voltage::test_rom::synthetic_pascal_clock_rom();
            rom.resize(0x800, 0);
            // Give all three master domains (0, 2, 7) disjoint program ranges: 0..=2, 3..=3, 4..=4.
            for (dom, first, last) in [(0usize, 0u8, 2u8), (2, 3, 3), (7, 4, 4)] {
                let off = 0x307 + dom * 9;
                rom[off + 1] = first;
                rom[off + 2] = last;
            }
            rom[0x20c..0x210].copy_from_slice(&0x0400u32.to_le_bytes());
            rom[0x400..0x408].copy_from_slice(&[0x10, 8, 13, 5, 3, SLAVE_COUNT, 2, VF_ENTRY_COUNT]);
            // Programs 3 and 4 for masters 2 and 7 (valid positive frequencies).
            for (slot, mhz) in [(3usize, 405u16), (4, 1000u16)] {
                let rec = &mut rom
                    [0x408 + slot * ROM_PROGRAM_BYTES..0x408 + (slot + 1) * ROM_PROGRAM_BYTES];
                rec[0] = 0;
                rec[1..3].copy_from_slice(&mhz.to_le_bytes());
            }
            // Control: strictly increasing (1000, 1500, 2000) succeeds for every record kind.
            for (slot, flags, mhz, vfe) in [
                (0usize, FLL << 4, 1000u16, 0u8),
                (1, mode_flags, 1500, vfe_index),
                (2, FLL << 4, 2000, 0),
            ] {
                let rec = &mut rom
                    [0x408 + slot * ROM_PROGRAM_BYTES..0x408 + (slot + 1) * ROM_PROGRAM_BYTES];
                rec[0] = flags;
                rec[1..3].copy_from_slice(&mhz.to_le_bytes());
                rec[ROM_VFE_INDEX_OFFSET] = vfe;
            }
            {
                let domains = ClockDomains::from_rom(&rom).unwrap();
                let programs = ClockPrograms::from_rom(&rom).unwrap();
                assert_eq!(
                    programs.visit_vf_programs(&domains, LUT_POINTS, |_| Ok(())),
                    Ok(())
                );
            }
            // Non-increasing (1500, 1000, 2000) must fail with NOT_SUPPORTED.
            rom[0x408 + 1..0x408 + 3].copy_from_slice(&1500u16.to_le_bytes());
            rom[0x408 + ROM_PROGRAM_BYTES + 1..0x408 + ROM_PROGRAM_BYTES + 3]
                .copy_from_slice(&1000u16.to_le_bytes());
            let domains = ClockDomains::from_rom(&rom).unwrap();
            let programs = ClockPrograms::from_rom(&rom).unwrap();
            let res = programs.visit_vf_programs(&domains, LUT_POINTS, |_| Ok(()));
            assert_eq!(res, Err(NvStatus::NOT_SUPPORTED));
        }
    }

    #[test]
    fn from_rom_rejects_conflicting_duplicate_slave_ratios() {
        let mut rom = super::super::gp107_voltage::test_rom::synthetic_pascal_clock_rom();
        rom.resize(0x800, 0);
        rom[0x20c..0x210].copy_from_slice(&0x0400u32.to_le_bytes());
        rom[0x400..0x408].copy_from_slice(&[0x10, 8, 13, 1, 3, SLAVE_COUNT, 2, VF_ENTRY_COUNT]);
        let rec = &mut rom[0x408..0x408 + ROM_PROGRAM_BYTES];
        rec[0] = MASTER_RATIO | (FLL << 4);
        rec[1..3].copy_from_slice(&1500u16.to_le_bytes());
        // Conflicting ratios (50 vs 90) for the same slave domain 1.
        rec[ROM_SLAVES_OFFSET..ROM_SLAVES_OFFSET + 6].copy_from_slice(&[1, 50, 0, 1, 90, 0]);
        assert_eq!(
            ClockPrograms::from_rom(&rom).err(),
            Some(NvStatus::NOT_SUPPORTED)
        );
        // Matching duplicate ratio (50 and 50) is accepted cleanly.
        rom[0x408 + ROM_SLAVES_OFFSET + 4] = 50;
        let programs = ClockPrograms::from_rom(&rom).expect("consistent slave ratio");
        assert_eq!(programs.slave_ratio(0, 1), Some(50));
    }

    #[test]
    fn serialize_group_rejects_empty_vf_point_set_consistently_with_class_05() {
        let mut rom = super::super::gp107_voltage::test_rom::synthetic_pascal_clock_rom();
        rom.resize(0x800, 0);
        for (dom, slot) in [(0usize, 0u8), (2, 1), (7, 2)] {
            let off = 0x307 + dom * 9;
            rom[off + 1] = slot;
            rom[off + 2] = slot;
        }
        rom[0x20c..0x210].copy_from_slice(&0x0400u32.to_le_bytes());
        rom[0x400..0x408].copy_from_slice(&[0x10, 8, 13, 3, 3, SLAVE_COUNT, 2, VF_ENTRY_COUNT]);
        for (slot, mhz) in [(0usize, 1500u16), (1, 405), (2, 1000)] {
            let rec =
                &mut rom[0x408 + slot * ROM_PROGRAM_BYTES..0x408 + (slot + 1) * ROM_PROGRAM_BYTES];
            rec[0] = 0; // MASTER_RATIO
            rec[1..3].copy_from_slice(&mhz.to_le_bytes());
            rec[ROM_VFE_INDEX_OFFSET] = u8::MAX; // 0xff VFE sentinel -> 0 allocated VF points
        }
        let domains = ClockDomains::from_rom(&rom).unwrap();
        let programs = ClockPrograms::from_rom(&rom).unwrap();
        let vfe_rom = super::super::gp107_voltage::test_rom::synthetic_vfe_rom(4, &[0]);
        let vfe = ClockVfe::from_rom(&vfe_rom).unwrap();
        let mut class02 = std::vec![0u8; GROUP_BYTES];
        let mut class05 = std::vec![0u8; super::super::gp107_clock_points::GROUP_BYTES];
        assert_eq!(
            programs.serialize_group(&domains, &vfe, LUT_POINTS, &mut class02),
            Err(NvStatus::NOT_SUPPORTED)
        );
        assert_eq!(
            super::super::gp107_clock_points::serialize_group(&programs, &domains, &mut class05),
            Err(NvStatus::NOT_SUPPORTED)
        );
    }
}
