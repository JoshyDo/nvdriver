// SPDX-License-Identifier: MIT
//! GP104 non-light-secure NVENC Falcon framebuffer DMA bootstrap.
use super::nvdec_hs_run as falcon;
use super::registers::RegisterIo;
use crate::le;
use crate::rmapi::status::{INVALID_ARGUMENT, INVALID_STATE, OUT_OF_RANGE};
use nv_rs_abi::NvStatus;

/// Stock `_nv028446rm` (`DMATRFCMD_FULL` wait) timeout line passed to `_nv059506rm`.
pub const DMATRF_CHECK_LINE: u32 = 0x590;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct EngineRegisters {
    falcon: u32,
    dma_aperture: u32,
}

impl EngineRegisters {
    /// OBJMSENC interface +0x60 dispatches to `_nv046358rm`.
    pub const fn for_instance(instance: u32) -> Option<Self> {
        match instance {
            0 => Some(Self {
                falcon: 0x1c8000,
                dma_aperture: 0x1c8800,
            }),
            1 => Some(Self {
                falcon: 0x1cc000,
                dma_aperture: 0x1cc800,
            }),
            _ => None,
        }
    }

    pub const fn falcon(self) -> u32 {
        self.falcon
    }

    pub const fn dma_aperture(self) -> u32 {
        self.dma_aperture
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ImageSegments {
    code_offset: u32,
    code_bytes: u32,
    data_offset: u32,
    max_dma_end: u32,
}

impl ImageSegments {
    /// `_nv028533rm` supplies the 0, 1, 2 indices used in `_nv028400rm`.
    /// Validates 256-byte alignment, non-empty IMEM load, and that the fixed
    /// 256-byte DMEM bootstrap DMA (`DMATRFCMD = 0x6600`) stays within `image_bytes`.
    pub fn parse(bytes: &[u8], image_bytes: u32) -> Option<Self> {
        if bytes.len() < 16 {
            return None;
        }
        let code_offset = le::idx::u32(bytes, 0);
        let raw_code_bytes = le::idx::u32(bytes, 4);
        let code_bytes = raw_code_bytes.checked_add(255)? & !255;
        let data_offset = le::idx::u32(bytes, 8);
        let data_bytes = le::idx::u32(bytes, 12);
        let code_end = code_offset.checked_add(code_bytes)?;
        let data_declared_end = data_offset.checked_add(data_bytes)?;
        let data_dma_end = data_offset.checked_add(data_bytes.max(256))?;
        if code_bytes == 0
            || code_offset & 255 != 0
            || data_offset & 255 != 0
            || code_end > image_bytes
            || data_declared_end > image_bytes
            || data_dma_end > image_bytes
        {
            return None;
        }
        Some(Self {
            code_offset,
            code_bytes,
            data_offset,
            max_dma_end: if code_end > data_dma_end {
                code_end
            } else {
                data_dma_end
            },
        })
    }
}

/// Services used by the GP104 OBJMC reset and Falcon DMA wait paths.
pub trait ResetIo: RegisterIo {
    fn delay_us(&mut self, usec: u32);
    fn timeout_start(&mut self) -> Result<(), NvStatus>;
    fn timeout_check(&mut self, line: u32) -> Result<NvStatus, NvStatus>;
}

impl EngineRegisters {
    fn read_hwcfg1_version<S: RegisterIo>(self, io: &mut S) -> Result<u8, NvStatus> {
        let _ = io.read32(self.falcon + falcon::HWCFG1)?;
        let word = io.read32(self.falcon + falcon::HWCFG1)? as u8;
        Ok((word << 4) | (word >> 6))
    }

    fn wait_dmatrf_not_full<S: ResetIo>(self, io: &mut S) -> Result<(), NvStatus> {
        // `_nv028446rm`: poll `DMATRFCMD` (`base + 0x118`) until bit 0 (`FULL`) clears.
        io.timeout_start()?;
        while io.read32(self.falcon + 0x118)? & 1 != 0 {
            let status = io.timeout_check(DMATRF_CHECK_LINE)?;
            if status != NvStatus::OK {
                return Err(status);
            }
        }
        Ok(())
    }

    fn wait_dmatrf_idle<S: ResetIo>(self, io: &mut S) -> Result<(), NvStatus> {
        // Poll `DMATRFCMD` (`base + 0x118`) until bit 1 (`IDLE`) sets before starting the CPU.
        io.timeout_start()?;
        while io.read32(self.falcon + 0x118)? & 2 == 0 {
            let status = io.timeout_check(DMATRF_CHECK_LINE)?;
            if status != NvStatus::OK {
                return Err(status);
            }
        }
        Ok(())
    }

    /// GP104 `Falcon+0xd0` (`_nv028401rm` -> `_nv028531rm` `MAILBOX0 = 0`, then
    /// `_nv028400rm`) using the non-virtual framebuffer aperture.
    ///
    /// The caller owns the copied image and has already applied reset and interrupt
    /// setup. If this returns an error after starting DMA transfers (for example
    /// `OUT_OF_RANGE` or an I/O fault), the caller must re-assert [`Self::hold_reset`]
    /// before releasing the framebuffer image.
    pub fn boot_framebuffer<S: ResetIo>(
        self,
        io: &mut S,
        image_address: u64,
        segments: &ImageSegments,
        version: u8,
    ) -> Result<(), NvStatus> {
        if image_address == 0 || image_address & 0xfff != 0 {
            return Err(INVALID_ARGUMENT);
        }
        let base = self.falcon;
        // `_nv028623rm` -> `_nv028416rm` / `_nv028484rm` -> `_nv028662rm`.
        // Validate the active DMA address ceiling (40-bit vs 49-bit) before
        // touching hardware registers.
        let (resolved_version, version_was_cached) = if version == 0 {
            (self.read_hwcfg1_version(io)?, false)
        } else {
            (version, true)
        };
        let dma_limit = if resolved_version > 0x5f {
            1u64 << 49
        } else {
            1u64 << 40
        };
        let dma_end = image_address
            .checked_add(u64::from(segments.max_dma_end))
            .ok_or(INVALID_ARGUMENT)?;
        if dma_end > dma_limit {
            return Err(INVALID_ARGUMENT);
        }
        // Check IMEM capacity before mutating DMA aperture or issuing DMEM DMA.
        let imem_bytes = (io.read32(base + 0x108)? & 0x1ff) << 8;
        if segments.code_bytes > imem_bytes {
            return Err(OUT_OF_RANGE);
        }
        // `_nv028401rm` -> `_nv028531rm`: clear MAILBOX0 on GP104 non-LS entry.
        io.write32(base + falcon::MAILBOX0, 0)?;
        // `_nv028747rm`, DMA index 6, framebuffer memory type 2.
        let config = io.read32(self.dma_aperture + 24)?;
        io.write32(self.dma_aperture + 24, (config & !3) | 4)?;
        io.write32(base + falcon::DMACTL, 1)?;
        // `_nv028446rm`: unconditional `DMATRFCMD` not-full poll before setting DMATRFBASE.
        self.wait_dmatrf_not_full(io)?;
        io.write32(base + 0x110, (image_address >> 8) as u32)?;
        if !version_was_cached {
            // Preserve the stock `_nv028623rm` read ordering when version was uncached.
            let _ = self.read_hwcfg1_version(io)?;
        }
        if resolved_version > 0x5f {
            io.write32(base + 0x128, ((image_address >> 40) & 0x1ff) as u32)?;
        }
        io.write32(base + 0x114, 0)?;
        io.write32(base + 0x11c, segments.data_offset)?;
        io.write32(base + 0x118, 0x6600)?;
        for offset in (0..segments.code_bytes).step_by(256) {
            self.wait_dmatrf_not_full(io)?;
            io.write32(base + 0x114, offset)?;
            io.write32(base + 0x11c, segments.code_offset + offset)?;
            io.write32(base + 0x118, 0x6610)?;
        }
        self.wait_dmatrf_idle(io)?;
        io.write32(base + falcon::BOOTVEC, 0)?;
        // `_nv028764rm` with the selected +0x1d0 `_nv028761rm`.
        let cpu_control = io.read32(base + falcon::CPUCTL)?;
        let start = if cpu_control & falcon::CPUCTL_ALIAS_EN == 0 {
            falcon::CPUCTL
        } else {
            falcon::CPUCTL_ALIAS
        };
        io.write32(base + start, falcon::CPUCTL_STARTCPU)
    }

    fn change_enable<S: ResetIo>(
        self,
        io: &mut S,
        mask: u32,
        enable: bool,
    ) -> Result<(), NvStatus> {
        let old = io.read32(falcon::PMC_ENABLE)?;
        let value = if enable { old | mask } else { old & !mask };
        io.write32(falcon::PMC_ENABLE, value)?;
        io.delay_us(2);
        Ok(())
    }

    fn reset_mask(reset_bit: u8) -> Result<u32, NvStatus> {
        1u32.checked_shl(reset_bit.into()).ok_or(INVALID_ARGUMENT)
    }

    /// `_nv046446rm` -> `_nv028773rm` -> `_nv028772rm` -> `_nv028467rm(false)`.
    /// Verifies the `PMC_ENABLE` bit actually cleared (returning `INVALID_STATE` if
    /// stuck) so the caller only releases the framebuffer image after observed reset.
    pub fn hold_reset<S: ResetIo>(self, io: &mut S, reset_bit: u8) -> Result<(), NvStatus> {
        let mask = Self::reset_mask(reset_bit)?;
        if io.read32(falcon::PMC_ENABLE)? & mask == 0 {
            return Ok(());
        }
        self.interface_enable(io, false)?;
        io.delay_us(1);
        io.write32(self.falcon + falcon::IRQMCLR, u32::MAX)?;
        self.change_enable(io, mask, false)?;
        if io.read32(falcon::PMC_ENABLE)? & mask != 0 {
            return Err(INVALID_STATE);
        }
        Ok(())
    }

    /// GP104 `Falcon+0x128` (`_nv028679rm` -> `_nv028678rm` -> `_nv028467rm(false, true)`),
    /// returning the cached `_nv028484rm` version field.
    ///
    /// On any post-enable error (including incomplete IMEM/DMEM scrub on timeout),
    /// re-asserts [`Self::hold_reset`] before returning so the engine is not left
    /// running in an uninitialized state; if rollback itself fails (e.g., sticky
    /// `PMC_ENABLE`), that error is propagated directly.
    pub fn reset_for_boot<S: ResetIo>(
        self,
        io: &mut S,
        reset_bit: u8,
        gpu_de0: u32,
        skip_scrub: bool,
    ) -> Result<u8, NvStatus> {
        let mask = Self::reset_mask(reset_bit)?;
        self.hold_reset(io, reset_bit)?;
        self.change_enable(io, mask, true)?;
        let result = (|| -> Result<u8, NvStatus> {
            let version = self.read_hwcfg1_version(io)?;
            if !skip_scrub {
                let mailbox = io.read32(self.falcon + falcon::MAILBOX0)?;
                io.write32(self.falcon + falcon::MAILBOX0, mailbox)?;
                io.timeout_start()?;
                while io.read32(self.falcon + falcon::DMACTL)? & 6 != 0 {
                    let status = io.timeout_check(falcon::SCRUB_CHECK_LINE)?;
                    if status != NvStatus::OK {
                        if io.read32(self.falcon + falcon::DMACTL)? & 6 != 0 {
                            return Err(status);
                        }
                        break;
                    }
                }
            }
            let _ = io.read32(falcon::PMC_ENABLE)?;
            io.write32(self.falcon + falcon::REG_84, gpu_de0)?;
            Ok(version)
        })();
        if result.is_err() {
            self.hold_reset(io, reset_bit)?;
        }
        result
    }

    /// `_nv028391rm` invokes `_nv028539rm` after the selected `Falcon+0x120`
    /// (`_nv028554rm`) returns false. A clear ready bit suppresses only `ITFEN`.
    pub fn enable_ready_interface<S: RegisterIo>(self, io: &mut S) -> Result<(), NvStatus> {
        if io.read32(self.falcon + 0x294)? & 0x11 == 0x11 {
            self.interface_enable(io, true)?;
        }
        Ok(())
    }

    /// `_nv028539rm` on the GP104 engine with `Falcon+0x3a6` set.
    pub fn interface_enable<S: RegisterIo>(self, io: &mut S, enable: bool) -> Result<(), NvStatus> {
        let address = self.falcon + falcon::ITFEN;
        let old = io.read32(address)?;
        let value = if enable { old | 3 } else { old & !3 };
        if value != old {
            io.write32(address, value)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    extern crate std;

    use self::std::vec::Vec;
    use super::*;

    #[derive(Default)]
    struct Trace {
        ops: Vec<(bool, u32, u32)>,
        delays: Vec<u32>,
        checked_lines: Vec<u32>,
        ready_reg: u32,
        itfen: u32,
        pmc_enable: u32,
        pmc_sticky_mask: u32,
        hwcfg1: u32,
        cpuctl: u32,
        dmactl_scrub_polls: u32,
        dmatrf_busy_polls: u32,
        dmatrf_idle_polls: u32,
        dmatrf_busy_on_write: u32,
        dmatrf_idle_on_write: u32,
        dmatrf_writes: u32,
        timeout_status: Option<NvStatus>,
    }

    impl Trace {
        fn with_ready(ready_reg: u32) -> Self {
            Self {
                ready_reg,
                hwcfg1: 4,
                ..Self::default()
            }
        }
    }

    fn segment_bytes(words: [u32; 4]) -> [u8; 16] {
        let mut out = [0u8; 16];
        for (i, w) in words.iter().enumerate() {
            le::idx::put_u32(&mut out, i * 4, *w);
        }
        out
    }

    impl RegisterIo for Trace {
        fn read32(&mut self, register: u32) -> Result<u32, NvStatus> {
            let value = match register {
                0x200 => self.pmc_enable,
                0x1c8048 | 0x1cc048 => self.itfen,
                0x1c8100 | 0x1cc100 => self.cpuctl,
                0x1c8108 | 0x1cc108 => 0x1010,
                0x1c810c | 0x1cc10c => {
                    if self.dmactl_scrub_polls > 0 {
                        self.dmactl_scrub_polls -= 1;
                        6
                    } else {
                        0
                    }
                }
                0x1c8118 | 0x1cc118 => {
                    if self.dmatrf_busy_polls > 0 {
                        self.dmatrf_busy_polls -= 1;
                        1
                    } else if self.dmatrf_idle_polls > 0 {
                        self.dmatrf_idle_polls -= 1;
                        0
                    } else {
                        2
                    }
                }
                0x1c812c | 0x1cc12c => self.hwcfg1,
                0x1c8294 | 0x1cc294 => self.ready_reg,
                _ => 0,
            };
            self.ops.push((false, register, value));
            Ok(value)
        }

        fn write32(&mut self, register: u32, value: u32) -> Result<(), NvStatus> {
            self.ops.push((true, register, value));
            if register == 0x200 {
                self.pmc_enable = value | self.pmc_sticky_mask;
            } else if register == 0x1c8048 || register == 0x1cc048 {
                self.itfen = value;
            } else if register == 0x1c8118 || register == 0x1cc118 {
                self.dmatrf_writes += 1;
                if self.dmatrf_busy_on_write != 0 && self.dmatrf_writes == self.dmatrf_busy_on_write
                {
                    self.dmatrf_busy_polls += 1;
                }
                if self.dmatrf_idle_on_write != 0 && self.dmatrf_writes == self.dmatrf_idle_on_write
                {
                    self.dmatrf_idle_polls += 1;
                }
            }
            Ok(())
        }
    }

    impl ResetIo for Trace {
        fn delay_us(&mut self, usec: u32) {
            self.delays.push(usec);
        }

        fn timeout_start(&mut self) -> Result<(), NvStatus> {
            Ok(())
        }

        fn timeout_check(&mut self, line: u32) -> Result<NvStatus, NvStatus> {
            self.checked_lines.push(line);
            Ok(self.timeout_status.unwrap_or(NvStatus::OK))
        }
    }

    #[test]
    fn gp104_encoder_instances_and_segment_bounds() {
        let e0 = EngineRegisters::for_instance(0).unwrap();
        let e1 = EngineRegisters::for_instance(1).unwrap();
        assert_eq!((e0.falcon(), e0.dma_aperture()), (0x1c8000, 0x1c8800));
        assert_eq!((e1.falcon(), e1.dma_aperture()), (0x1cc000, 0x1cc800));
        assert_eq!(EngineRegisters::for_instance(2), None);
        assert!(ImageSegments::parse(&[0; 15], 0x1000).is_none());
        // Zero code, misalignment, overflow, code_end > image, and fixed 256B DMEM DMA past end.
        #[rustfmt::skip]
        let bad: &[([u32; 4], u32)] = &[
            ([0, 0, 0x200, 0x100], 0x1000), ([0x10, 0x100, 0x200, 0x100], 0x1000),
            ([0, 0x100, 0x210, 0x100], 0x1000), ([0, u32::MAX, 0, 0], u32::MAX),
            ([0, 0x100, u32::MAX - 0xff, 0x200], u32::MAX), ([0xf00, 0x200, 0, 0x100], 0x1000),
            ([0, 0x500, 0x1000, 0x200], 0x1100), ([0, 0x100, 0x1000, 0], 0x1000),
        ];
        for &(words, len) in bad {
            assert!(ImageSegments::parse(&segment_bytes(words), len).is_none());
        }
    }

    #[test]
    fn gp104_encoder_framebuffer_trace_matches_original() {
        // Relocated 580.178.04 GP104 _nv028401rm -> _nv028531rm + _nv028400rm + _nv028446rm.
        let segments =
            ImageSegments::parse(&segment_bytes([0, 0x500, 0x1ab00, 0x400]), 0x1af00).unwrap();
        let mut trace = Trace {
            dmatrf_busy_polls: 1,
            ..Trace::with_ready(0)
        };
        let encoder = EngineRegisters::for_instance(0).unwrap();
        encoder
            .boot_framebuffer(&mut trace, 0x3f00_0000, &segments, 0x40)
            .unwrap();
        #[rustfmt::skip]
        let mut expected = Vec::from([
            (false, 0x1c8108, 0x1010), (true, 0x1c8040, 0), (false, 0x1c8818, 0),
            (true, 0x1c8818, 4), (true, 0x1c810c, 1), (false, 0x1c8118, 1),
            (false, 0x1c8118, 2), (true, 0x1c8110, 0x3f0000), (true, 0x1c8114, 0),
            (true, 0x1c811c, 0x1ab00), (true, 0x1c8118, 0x6600),
        ]);
        for offset in [0, 0x100, 0x200, 0x300, 0x400] {
            expected.extend([
                (false, 0x1c8118, 2),
                (true, 0x1c8114, offset),
                (true, 0x1c811c, offset),
                (true, 0x1c8118, 0x6610),
            ]);
        }
        expected.extend([
            (false, 0x1c8118, 2),
            (true, 0x1c8104, 0),
            (false, 0x1c8100, 0),
            (true, 0x1c8100, 2),
        ]);
        assert_eq!(
            (trace.ops, trace.checked_lines),
            (expected, Vec::from([DMATRF_CHECK_LINE]))
        );
    }

    #[test]
    fn gp104_encoder_boot_edges_49bit_alias_dmatrf_timeout_and_errors() {
        let segments =
            ImageSegments::parse(&segment_bytes([0, 0x100, 0x100, 0x100]), 0x200).unwrap();
        let cross =
            ImageSegments::parse(&segment_bytes([0, 0x100, 0x1000, 0x200]), 0x1200).unwrap();
        let enc1 = EngineRegisters::for_instance(1).unwrap();
        let mut io = Trace::with_ready(0);
        #[rustfmt::skip]
        let bad_addrs = [
            (0u64, &segments, 0x40u8), (0x1001, &segments, 0x40), (1u64 << 40, &segments, 0x40),
            ((1u64 << 40) - 0x1000, &cross, 0x40), (1u64 << 49, &segments, 0x60),
        ];
        for (addr, segs, ver) in bad_addrs {
            assert_eq!(
                enc1.boot_framebuffer(&mut io, addr, segs, ver),
                Err(INVALID_ARGUMENT)
            );
        }
        assert!(io.ops.is_empty());

        // Version > 0x5f writes upper bits ((addr >> 40) & 0x1ff) to +0x128; CPUCTL alias_en selects +0x130.
        io.cpuctl = falcon::CPUCTL_ALIAS_EN;
        enc1.boot_framebuffer(&mut io, (0x15au64 << 40) | 0x4000_0000, &segments, 0x60)
            .unwrap();
        assert!(io.ops.contains(&(true, 0x1cc128, 0x15a)));
        assert_eq!(io.ops.last(), Some(&(true, 0x1cc130, 2)));

        // Uncached version == 0 reads HWCFG1 to select 40-bit vs 49-bit DMA ceiling.
        let mut uncached40 = Trace::with_ready(0);
        assert_eq!(
            enc1.boot_framebuffer(&mut uncached40, 1u64 << 40, &segments, 0),
            Err(INVALID_ARGUMENT)
        );
        assert_eq!(uncached40.ops, [(false, 0x1cc12c, 4), (false, 0x1cc12c, 4)]);
        let mut uncached49 = Trace {
            hwcfg1: 6,
            ..Trace::with_ready(0)
        };
        enc1.boot_framebuffer(
            &mut uncached49,
            (0x15au64 << 40) | 0x4000_0000,
            &segments,
            0,
        )
        .unwrap();
        assert_eq!(uncached49.ops.first(), Some(&(false, 0x1cc12c, 6)));
        assert!(uncached49.ops.contains(&(true, 0x1cc128, 0x15a)));

        // IMEM overflow (> 0x10 * 256 = 0x1000) returns OUT_OF_RANGE before any DMA write.
        let big_segs =
            ImageSegments::parse(&segment_bytes([0, 0x1100, 0x1100, 0x100]), 0x1200).unwrap();
        let mut io2 = Trace::with_ready(0);
        assert_eq!(
            enc1.boot_framebuffer(&mut io2, 0x4000_0000, &big_segs, 0x40),
            Err(OUT_OF_RANGE)
        );
        assert_eq!(io2.ops, [(false, 0x1cc108, 0x1010)]);

        // DMATRFCMD timeout aborts boot before programming DMATRFBASE.
        let mut to_io = Trace {
            dmatrf_busy_polls: 4,
            timeout_status: Some(falcon::TIMEOUT),
            ..Trace::with_ready(0)
        };
        assert_eq!(
            enc1.boot_framebuffer(&mut to_io, 0x4000_0000, &segments, 0x40),
            Err(falcon::TIMEOUT)
        );
        assert!(!to_io.ops.iter().any(|&(w, r, _)| w && r == 0x1cc110));

        // Multi-chunk IMEM (> 8 FIFO entries): per-chunk FULL poll + final IDLE wait before STARTCPU.
        let multi = ImageSegments::parse(&segment_bytes([0, 0xa00, 0xa00, 0x100]), 0xb00).unwrap();
        let mut multi_io = Trace {
            dmatrf_busy_on_write: 5,
            dmatrf_idle_on_write: 11,
            ..Trace::with_ready(0)
        };
        enc1.boot_framebuffer(&mut multi_io, 0x4000_0000, &multi, 0x40)
            .unwrap();
        assert_eq!(multi_io.dmatrf_writes, 11);
        assert_eq!(
            multi_io.checked_lines,
            Vec::from([DMATRF_CHECK_LINE, DMATRF_CHECK_LINE])
        );

        // Mid-loop FULL timeout and final IDLE timeout both abort before BOOTVEC / CPUCTL_STARTCPU.
        let mut mid_to = Trace {
            dmatrf_busy_on_write: 2,
            timeout_status: Some(falcon::TIMEOUT),
            ..Trace::with_ready(0)
        };
        assert_eq!(
            enc1.boot_framebuffer(&mut mid_to, 0x4000_0000, &multi, 0x40),
            Err(falcon::TIMEOUT)
        );
        assert_eq!(mid_to.dmatrf_writes, 2);
        assert!(!mid_to
            .ops
            .iter()
            .any(|&(w, r, _)| w && (r == 0x1cc104 || r == 0x1cc100)));

        let mut idle_to = Trace {
            dmatrf_idle_on_write: 2,
            timeout_status: Some(falcon::TIMEOUT),
            ..Trace::with_ready(0)
        };
        assert_eq!(
            enc1.boot_framebuffer(&mut idle_to, 0x4000_0000, &segments, 0x40),
            Err(falcon::TIMEOUT)
        );
        assert_eq!(idle_to.dmatrf_writes, 2);
        assert!(!idle_to
            .ops
            .iter()
            .any(|&(w, r, _)| w && (r == 0x1cc104 || r == 0x1cc100)));
    }

    #[test]
    fn gp104_encoder_reset_skip_scrub_timeout_rollback_and_sticky_pmc() {
        let enc = EngineRegisters::for_instance(0).unwrap();
        let mut idle = Trace::default();
        enc.hold_reset(&mut idle, 18).unwrap();
        assert_eq!(idle.ops, [(false, 0x200, 0)]);

        let mut io = Trace {
            pmc_enable: 1 << 18,
            hwcfg1: 4,
            dmactl_scrub_polls: 1,
            ..Trace::default()
        };
        assert_eq!(
            enc.reset_for_boot(&mut io, 18, 0xdead_beef, false),
            Ok(0x40)
        );
        assert_eq!(
            (io.delays, io.checked_lines),
            (Vec::from([1, 2, 2]), Vec::from([falcon::SCRUB_CHECK_LINE]))
        );
        assert!(
            io.ops.contains(&(true, 0x1c8014, u32::MAX))
                && io.ops.contains(&(true, 0x1c8084, 0xdead_beef))
        );

        // skip_scrub = true skips MAILBOX0/DMACTL scrub polling completely.
        let mut skip = Trace {
            hwcfg1: 4,
            dmactl_scrub_polls: 3,
            ..Trace::default()
        };
        assert_eq!(enc.reset_for_boot(&mut skip, 18, 0x1234, true), Ok(0x40));
        assert!(!skip
            .ops
            .iter()
            .any(|&(_, r, _)| r == 0x1c810c || r == 0x1c8040));

        // Scrub timeout / error while DMACTL & 6 != 0 returns Err and rolls engine back into reset.
        for err in [falcon::TIMEOUT, INVALID_STATE] {
            let mut to = Trace {
                hwcfg1: 4,
                dmactl_scrub_polls: 4,
                timeout_status: Some(err),
                ..Trace::default()
            };
            assert_eq!(enc.reset_for_boot(&mut to, 18, 0x1234, false), Err(err));
            assert_eq!(to.pmc_enable & (1 << 18), 0);
        }

        // Sticky PMC_ENABLE bit fails hold_reset with INVALID_STATE and propagates out of reset_for_boot rollback.
        let mut sticky = Trace {
            pmc_enable: 1 << 18,
            pmc_sticky_mask: 1 << 18,
            ..Trace::default()
        };
        assert_eq!(
            (
                enc.hold_reset(&mut sticky, 18),
                enc.hold_reset(&mut sticky, 32)
            ),
            (Err(INVALID_STATE), Err(INVALID_ARGUMENT))
        );
        let mut sticky_rollback = Trace {
            pmc_enable: 0,
            pmc_sticky_mask: 1 << 18,
            hwcfg1: 4,
            dmactl_scrub_polls: 4,
            timeout_status: Some(falcon::TIMEOUT),
            ..Trace::default()
        };
        assert_eq!(
            enc.reset_for_boot(&mut sticky_rollback, 18, 0x1234, false),
            Err(INVALID_STATE)
        );
        assert_ne!(sticky_rollback.pmc_enable & (1 << 18), 0);
    }

    #[test]
    fn gp104_encoder_interface_enable_and_noop_suppression() {
        let encoder = EngineRegisters::for_instance(0).unwrap();
        for bits in [0, 1, 0x10, 0x11] {
            let mut io = Trace::with_ready(bits);
            encoder.enable_ready_interface(&mut io).unwrap();
            let mut expected = Vec::from([(false, 0x1c8294, bits)]);
            if bits == 0x11 {
                expected.extend([(false, 0x1c8048, 0), (true, 0x1c8048, 3)]);
            }
            assert_eq!(io.ops, expected);
        }
        let mut on = Trace {
            itfen: 3,
            ..Trace::default()
        };
        encoder.interface_enable(&mut on, true).unwrap();
        let mut off = Trace {
            itfen: 0,
            ..Trace::default()
        };
        encoder.interface_enable(&mut off, false).unwrap();
        assert_eq!(
            (on.ops, off.ops),
            (
                Vec::from([(false, 0x1c8048, 3)]),
                Vec::from([(false, 0x1c8048, 0)])
            )
        );
    }
}
