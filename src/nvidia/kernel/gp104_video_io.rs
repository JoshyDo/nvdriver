// SPDX-License-Identifier: LicenseRef-MITNC-1.1
//! Pure-I/O runtime bridge for GP104 (`chip HAL 0x1f`, arch `0x130`) video engines
//! (`NVDEC0` `0xc2b0` and dual `NVENC0/1` `0xc2b7`), binding caller-supplied BAR0,
//! delay, monotonic-clock, and clock-gating registry words to [`Gp104VideoRuntime`].
//!
//! Standalone Milestone 3 A4a groundwork (not yet wired into `adapter_start.rs` or
//! `rmapi_engine.rs`). Reuses `crate::firmware::Firmware` for heap-backed bounded
//! raw-DEFLATE unpacking (keeping kernel stack frames below 1 KiB),
//! `nv_rs_core::gpu::clock_gating_providers` for stock `_nv031034rm`/`_nv031133rm`
//! feature state tracking, and `crate::gp104_video` / `crate::gp104_video_fw`.

use crate::firmware::{self, Firmware};
use crate::gp104_video::{Gp104NvencSlotConfig, GP104_NVENC_RESET_BITS};
use crate::gp104_video_fw::Gp104VideoFirmware;
use nv_rs_abi::NvStatus;
use nv_rs_core::gpu::{
    clock_gating,
    clock_gating_providers as providers,
    firmware_pack::Record,
    firmware_unpack::{self, Role},
    gp104_nvenc::{ImageSegments, ResetIo},
    nvdec_hs_run as falcon,
    registers::RegisterIo,
};
use nv_rs_core::rmapi::status::{INSUFFICIENT_RESOURCES, INVALID_STATE};
use core::num::NonZeroUsize;

/// Direct `gp104-runtime.fw` descriptor for the non-LS GP104 `OBJMSENC` image (`_nv046336rm`).
pub const GP104_NVENC_IMAGE_DESC: u32 = 0x114_aca0;
/// Direct `gp104-runtime.fw` descriptor for the non-LS GP104 `OBJMSENC` segment header (`_nv046326rm`).
pub const GP104_NVENC_SEGMENTS_DESC: u32 = 0x114_add8;
/// Exact decoded byte length of the GP104 `OBJMSENC` image record (`0x114_aca0`).
pub const GP104_NVENC_IMAGE_BYTES: u32 = 110_336;
/// Exact decoded byte length of the GP104 `OBJMSENC` segment header record (`0x114_add8`).
pub const GP104_NVENC_SEGMENTS_BYTES: u32 = 236;

const MIN_NVENC_SEGMENTS_BYTES: u32 = 16;
const MAX_PTE_SELECTOR: u8 = 3;
const NVENC_UNPACK_MAX_BLOCKS: u32 = 4096;
const NVENC_UNPACK_MAX_SYMBOLS: u64 = 1 << 24;

struct NullDiagnostics;

impl providers::Diagnostics for NullDiagnostics {
    fn log(&mut self, _module: u32, _location: u32) -> Result<(), NvStatus> {
        Ok(())
    }

    fn assert_failed(&mut self, _line: u32) -> Result<(), NvStatus> {
        Ok(())
    }

    fn assert_status(&mut self, _status: NvStatus, _line: u32) -> Result<(), NvStatus> {
        Ok(())
    }
}

/// Default zeroed `clock_gating_providers::FeatureWords` matching `gv100_objbus_load`:
/// leaves BLCG and SLCG enabled unless overridden by registry dwords.
/// (Distinct from `read_registry_overrides`, which defaults absent `RMBlcg`/`RMSlcg` keys
/// to `u32::MAX` — pass registry-derived words explicitly when applying overrides.)
pub const fn default_feature_words() -> providers::FeatureWords {
    providers::FeatureWords {
        power_feature: 0,
        power_feature2: 0,
        clk_slow_down: 0,
        elcg: 0,
        blcg: 0,
        fspg: 0,
        slcg: 0,
        gpu_6d62: false,
    }
}

/// Adapter implementing [`RegisterIo`], [`ResetIo`], and [`clock_gating::Services`]
/// for [`crate::gp104_video::Gp104VideoRuntime`].
///
/// The caller supplies BAR0 register access `R`, a microsecond delay callback `D`,
/// a monotonic-nanosecond clock callback `C` (e.g. `|| crate::clock::LinuxClock.monotonic_ns()`),
/// the per-wait timeout interval in microseconds (must be `> 0`, otherwise `timeout_start`
/// rejects with `INVALID_ARGUMENT`), and clock-gating registry words.
/// `timeout_check` fails closed with `INVALID_STATE` if called before `timeout_start`.
/// `NullDiagnostics` discards non-fatal `clock_gating_providers` diagnostic notes.
/// Unsupported graphics/LPWR/child clock-gating callbacks fail closed with `NOT_SUPPORTED`.
pub struct Gp104VideoIo<'a, R, D, C> {
    regs: &'a mut R,
    delay: D,
    now_ns: C,
    timeout_us: u32,
    start_ns: Option<u64>,
    words: providers::FeatureWords,
    record: providers::FeatureRecord,
}

impl<'a, R, D, C> Gp104VideoIo<'a, R, D, C>
where
    R: RegisterIo,
    D: FnMut(u32),
    C: FnMut() -> u64,
{
    pub const fn new(
        regs: &'a mut R,
        delay: D,
        now_ns: C,
        timeout_us: u32,
        words: providers::FeatureWords,
    ) -> Self {
        Self {
            regs,
            delay,
            now_ns,
            timeout_us,
            start_ns: None,
            words,
            record: providers::FeatureRecord {
                words: [0; 13],
                engine_field_read: [false; 8],
            },
        }
    }

    pub const fn regs(&self) -> &R {
        self.regs
    }

    pub fn regs_mut(&mut self) -> &mut R {
        self.regs
    }

    pub const fn timeout_us(&self) -> u32 {
        self.timeout_us
    }

    pub const fn start_ns(&self) -> Option<u64> {
        self.start_ns
    }

    pub fn clear_timeout(&mut self) {
        self.start_ns = None;
    }

    pub const fn feature_words(&self) -> &providers::FeatureWords {
        &self.words
    }

    pub fn set_feature_words(&mut self, words: providers::FeatureWords) {
        self.words = words;
    }

    pub const fn feature_record(&self) -> &providers::FeatureRecord {
        &self.record
    }
}

impl<R, D, C> RegisterIo for Gp104VideoIo<'_, R, D, C>
where
    R: RegisterIo,
    D: FnMut(u32),
    C: FnMut() -> u64,
{
    fn read32(&mut self, offset: u32) -> Result<u32, NvStatus> {
        self.regs.read32(offset)
    }

    fn write32(&mut self, offset: u32, value: u32) -> Result<(), NvStatus> {
        self.regs.write32(offset, value)
    }
}

impl<R, D, C> ResetIo for Gp104VideoIo<'_, R, D, C>
where
    R: RegisterIo,
    D: FnMut(u32),
    C: FnMut() -> u64,
{
    fn delay_us(&mut self, usec: u32) {
        (self.delay)(usec);
    }

    fn timeout_start(&mut self) -> Result<(), NvStatus> {
        // Clear any prior arm first so a rejected restart never leaves a stale start time.
        self.start_ns = None;
        if self.timeout_us == 0 {
            return Err(NvStatus::INVALID_ARGUMENT);
        }
        self.start_ns = Some((self.now_ns)());
        Ok(())
    }

    fn timeout_check(&mut self, _line: u32) -> Result<NvStatus, NvStatus> {
        let start = self.start_ns.ok_or(INVALID_STATE)?;
        let span_ns = u64::from(self.timeout_us).saturating_mul(1000);
        let now = (self.now_ns)();
        Ok(if now.saturating_sub(start) < span_ns {
            NvStatus::OK
        } else {
            falcon::TIMEOUT
        })
    }
}

impl<R, D, C> clock_gating::Services for Gp104VideoIo<'_, R, D, C>
where
    R: RegisterIo,
    D: FnMut(u32),
    C: FnMut() -> u64,
{
    fn feature_state(&mut self, feature: u32, descriptor: u32) -> Result<u32, NvStatus> {
        let mut diag = NullDiagnostics;
        providers::feature_state(&mut diag, &self.words, &mut self.record, feature, descriptor)
    }

    fn record_feature(
        &mut self,
        feature: u32,
        descriptor: u32,
        flag: bool,
    ) -> Result<(), NvStatus> {
        let mut diag = NullDiagnostics;
        providers::record_feature(&mut diag, &mut self.record, feature, descriptor, flag)
    }

    // GP104 video clock-gating tables (0x8_4000, 0x1c_8000, 0x1c_c000) are non-Graphics
    // tables (1 BLCG entry and 6 SLCG entries each). With default `GP104_OBJECT_22C8`
    // (`byte_269 = false`), none of the Graphics/LPWR/child hooks below are reached; if a
    // caller enables `ptr_11c0 && byte_269`, `load_slcg_for` calls `nv042890()` and fails
    // closed with `NOT_SUPPORTED`.
    fn graphics_select(&mut self) -> Result<(), NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn graphics_write32(&mut self, _offset: u32, _value: u32) -> Result<(), NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn nv042890(&mut self) -> Result<bool, NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn nv042924(&mut self) -> Result<(), NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn nv042925(&mut self) -> Result<(), NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn child_slot_118(&mut self, _flag: bool) -> Result<(), NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn child_slot_178(&mut self, _offset: u32) -> Result<bool, NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn graphics_slot_c78(&mut self) -> Result<u32, NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }

    fn graphics_slot_1038(&mut self) -> Result<(), NvStatus> {
        Err(NvStatus::NOT_SUPPORTED)
    }
}

fn validate_nvenc_record(
    rec: &Record<'_>,
    expected_desc: u32,
    min_decoded: u32,
    max_decoded: u32,
    require_word_aligned: bool,
) -> Result<u32, NvStatus> {
    if rec.descriptor != expected_desc || rec.bundle != 0 || rec.tag != 0 {
        return Err(NvStatus::INVALID_ARGUMENT);
    }
    let decoded = rec.header.decoded_size;
    if decoded < min_decoded || decoded > max_decoded || rec.stored.is_empty() {
        return Err(NvStatus::INVALID_ARGUMENT);
    }
    if require_word_aligned && (decoded & 3) != 0 {
        return Err(NvStatus::INVALID_ARGUMENT);
    }
    if (rec.header.flags & 1) == 0 && rec.stored.len() != decoded as usize {
        return Err(NvStatus::INVALID_ARGUMENT);
    }
    Ok(decoded)
}

fn map_firmware_error(err: firmware::Error) -> NvStatus {
    match err {
        firmware::Error::Allocation => INSUFFICIENT_RESOURCES,
        firmware::Error::Context | firmware::Error::Cleanup(_) => INVALID_STATE,
        firmware::Error::Bounds(_)
        | firmware::Error::Decode(_)
        | firmware::Error::Signature(_)
        | firmware::Error::NotDecoded => NvStatus::INVALID_ARGUMENT,
    }
}

/// Unpacks a validated GP104 `OBJMSENC` firmware record (`0x114_aca0` primary image or
/// `0x114_add8` segment metadata) via [`Firmware::unpack`], supporting both raw-DEFLATE
/// compressed records (`flags & 1 != 0`, including trailing gzip CRC32/ISIZE bytes as seen
/// in `gp104-runtime.fw`) and exact-sized uncompressed records (`flags & 1 == 0`).
///
/// Allocates both `firmware_unpack::Workspace` and output on the kernel heap so stack usage
/// stays well within the 1 KiB kernel-object limit. `max_bytes` bounds both `decoded_size`
/// and the allocation size (rounded up to 256 bytes for [`Role::Primary`]). Performs zero MMIO.
///
/// Note: on unrecoverable `kvfree` failure inside `Firmware::close()` / `Drop`, this helper
/// returns `INVALID_STATE` rather than returning a retained `Firmware` owner; callers that
/// need retryable cleanup ownership should invoke [`Firmware::unpack`] directly.
pub fn unpack_nvenc_record(
    record: Record<'_>,
    role: Role,
    max_bytes: u32,
) -> Result<Firmware, NvStatus> {
    let (expected_desc, min_decoded, require_word_aligned) = match role {
        Role::Primary => (GP104_NVENC_IMAGE_DESC, 1, false),
        Role::Metadata => (GP104_NVENC_SEGMENTS_DESC, MIN_NVENC_SEGMENTS_BYTES, true),
    };
    let expected_len = validate_nvenc_record(
        &record,
        expected_desc,
        min_decoded,
        max_bytes,
        require_word_aligned,
    )?;
    let max_alloc = record
        .header
        .allocation_size(role)
        .ok()
        .and_then(NonZeroUsize::new)
        .filter(|n| n.get() <= max_bytes as usize)
        .ok_or(NvStatus::INVALID_ARGUMENT)?;
    let limits = firmware_unpack::Limits {
        max_output: max_bytes as usize,
        max_blocks: NVENC_UNPACK_MAX_BLOCKS,
        max_symbols: NVENC_UNPACK_MAX_SYMBOLS,
    };
    let mut unpacked = Firmware::unpack(record.header, role, record.stored, limits, max_alloc)
        .map_err(|failure| map_firmware_error(failure.error))?;
    let len_ok = unpacked.bytes().map(<[u8]>::len) == Some(expected_len as usize);
    if !len_ok {
        let _ = unpacked.close();
        return Err(INVALID_STATE);
    }
    Ok(unpacked)
}

/// Validates `fw.nvenc.image` bounds, unpacks `fw.nvenc.segments` (`0x114_add8`, compressed
/// or uncompressed), and parses [`ImageSegments`] against `fw.nvenc.image.header.decoded_size`.
///
/// `Gp104Nvenc::non_light_secure` pins the exact stock sizes (`110_336` / `236`); this helper
/// accepts `1..=110_336` and 4-byte-aligned `16..=236` so synthetic records can be tested
/// directly, while failing closed on missing, empty, misaligned, oversized, corrupt, or
/// out-of-bounds records. Returns `(segments, image_bytes)` and surfaces `close()` errors as
/// `INVALID_STATE`. Performs zero MMIO.
pub fn decode_nvenc_segments(fw: &Gp104VideoFirmware<'_>) -> Result<(ImageSegments, u32), NvStatus> {
    let image_bytes = validate_nvenc_record(
        &fw.nvenc.image,
        GP104_NVENC_IMAGE_DESC,
        1,
        GP104_NVENC_IMAGE_BYTES,
        false,
    )?;
    let mut unpacked = unpack_nvenc_record(
        fw.nvenc.segments,
        Role::Metadata,
        GP104_NVENC_SEGMENTS_BYTES,
    )?;
    let parsed = unpacked
        .bytes()
        .and_then(|bytes| ImageSegments::parse(bytes, image_bytes))
        .ok_or(NvStatus::INVALID_ARGUMENT);
    let close_res = unpacked.close();
    if close_res.is_err() {
        return Err(INVALID_STATE);
    }
    parsed.map(|segments| (segments, image_bytes))
}

/// Builds a [`Gp104NvencSlotConfig`] for GP104 `OBJMSENC` `instance` (`0` or `1`),
/// rejecting out-of-range `instance` or `pte_selector > 3` and assigning the authoritative
/// `PMC_ENABLE` reset bit from [`GP104_NVENC_RESET_BITS`] (`18` / `19`).
#[allow(clippy::too_many_arguments)]
pub fn build_nvenc_slot_config<'a>(
    instance: u32,
    gpu_de0: u32,
    skip_scrub: bool,
    image_address: u64,
    segments: &'a ImageSegments,
    version: u8,
    pte_selector: u8,
    suppressed_classes: &'a [u32],
) -> Result<Gp104NvencSlotConfig<'a>, NvStatus> {
    let idx = usize::try_from(instance).map_err(|_| NvStatus::INVALID_ARGUMENT)?;
    let &reset_bit = GP104_NVENC_RESET_BITS
        .get(idx)
        .ok_or(NvStatus::INVALID_ARGUMENT)?;
    if pte_selector > MAX_PTE_SELECTOR {
        return Err(NvStatus::INVALID_ARGUMENT);
    }
    Ok(Gp104NvencSlotConfig {
        reset_bit,
        gpu_de0,
        skip_scrub,
        image_address,
        segments,
        version,
        pte_selector,
        suppressed_classes,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::gp104_video::{Gp104VideoLoadConfig, Gp104VideoRuntime};
    use crate::gp104_video_fw::Gp104NvdecLsRecords;
    use nv_rs_core::gpu::{
        clock_gating::{self, ChipTable, Inputs as ClockGatingInputs, Services, FEATURE_BLCG, FEATURE_SLCG},
        firmware_pack::{Gp104NvdecHsBundle, Gp104Nvenc},
        firmware_unpack::Header,
        gp104_nvenc::{GP104_NVENC_ALLOC_PARAM_BYTES, GP104_NVENC_CLASS, GP104_NVENC_FUSE_REG},
        nvdec_hs_run::{HWCFG1, PMC_ENABLE},
        video_falcon::FALCON_SCTL_LSMODE,
    };
    use core::cell::{Cell, RefCell};
    use nv_rs_core::le;
    use std::collections::BTreeMap;
    use std::vec::Vec;

    const ZERO_SHA: [u8; 32] = [0; 32];

    #[derive(Default)]
    struct MockRegs {
        regs: BTreeMap<u32, u32>,
        writes: Vec<(u32, u32)>,
        reads: Vec<u32>,
        busy_dmatrf_once: bool,
    }

    impl MockRegs {
        fn gp104(fuse: u32) -> Self {
            let mut m = Self::default();
            m.regs.insert(GP104_NVENC_FUSE_REG, fuse);
            m.regs.insert(0x8_4240, FALCON_SCTL_LSMODE);
            for b in [0x1c_8000u32, 0x1c_c000] {
                for (o, v) in [(HWCFG1, 4), (0x108, 0x100), (0x118, 0x2), (0x294, 0x11)] {
                    m.regs.insert(b + o, v);
                }
            }
            m
        }
    }

    impl RegisterIo for MockRegs {
        fn read32(&mut self, offset: u32) -> Result<u32, NvStatus> {
            self.reads.push(offset);
            if self.busy_dmatrf_once && offset == 0x1c_8118 {
                self.busy_dmatrf_once = false;
                return Ok(0x1); // FULL set, IDLE clear -> exercises ResetIo::timeout_check
            }
            Ok(*self.regs.get(&offset).unwrap_or(&0))
        }

        fn write32(&mut self, offset: u32, value: u32) -> Result<(), NvStatus> {
            self.writes.push((offset, value));
            self.regs.insert(
                offset,
                if matches!(offset, 0x1c_8118 | 0x1c_c118) {
                    value | 2
                } else {
                    value
                },
            );
            Ok(())
        }
    }

    fn make_record<'a>(descriptor: u32, decoded_size: u32, flags: u32, stored: &'a [u8]) -> Record<'a> {
        Record {
            descriptor,
            bundle: 0,
            tag: 0,
            header: Header { decoded_size, flags },
            stored,
            stored_sha256: &ZERO_SHA,
        }
    }

    fn make_fw<'a>(image: Record<'a>, segments: Record<'a>) -> Gp104VideoFirmware<'a> {
        let dummy = make_record(0, 0, 0, &[]);
        Gp104VideoFirmware {
            nvdec_ls: Gp104NvdecLsRecords {
                image: dummy,
                layout: dummy,
                signature: dummy,
            },
            nvdec_hs: Gp104NvdecHsBundle {
                image: dummy,
                layout: dummy,
                patch_location: dummy,
                patch_index: dummy,
                debug_signature: dummy,
                production_signature: dummy,
            },
            nvenc: Gp104Nvenc { image, segments },
        }
    }

    /// Wraps `payload` (<= 65535 bytes) in a single final RFC 1951 stored DEFLATE block.
    fn stored_deflate(payload: &[u8]) -> Vec<u8> {
        let len = payload.len() as u16;
        let nlen = !len;
        let mut out = Vec::with_capacity(5 + payload.len());
        out.push(0x01);
        out.push(len as u8);
        out.push((len >> 8) as u8);
        out.push(nlen as u8);
        out.push((nlen >> 8) as u8);
        out.extend_from_slice(payload);
        out
    }

    fn valid_segments_bytes(total: usize, image_bytes: u32) -> Vec<u8> {
        let mut raw = vec![0u8; total];
        le::idx::put_u32(&mut raw, 0, 0);
        le::idx::put_u32(&mut raw, 4, 256);
        le::idx::put_u32(&mut raw, 8, 256);
        le::idx::put_u32(&mut raw, 12, image_bytes.saturating_sub(256).min(256));
        raw
    }

    #[test]
    fn reset_io_timeout_semantics_and_delay_delegation() {
        let mut regs = MockRegs::default();
        let delays = RefCell::new(Vec::new());
        let now = Cell::new(10_000u64);
        let mut io = Gp104VideoIo::new(
            &mut regs,
            |us| delays.borrow_mut().push(us),
            || now.get(),
            50,
            default_feature_words(),
        );

        // Unstarted timeout_check fails closed.
        assert_eq!(io.timeout_check(1), Err(INVALID_STATE));
        assert_eq!(io.start_ns(), None);

        io.delay_us(7);
        io.delay_us(42);
        assert_eq!(*delays.borrow(), vec![7, 42]);

        // Start records start_ns = 10_000 ns; expires once elapsed >= 50_000 ns.
        io.timeout_start().unwrap();
        assert_eq!(io.start_ns(), Some(10_000));
        assert_eq!(io.timeout_check(0x590), Ok(NvStatus::OK));
        now.set(59_999);
        assert_eq!(io.timeout_check(0x590), Ok(NvStatus::OK));
        now.set(60_000);
        assert_eq!(io.timeout_check(0x590), Ok(falcon::TIMEOUT));

        // Restart resets start time relative to the new clock reading.
        io.timeout_start().unwrap();
        assert_eq!(io.start_ns(), Some(60_000));
        assert_eq!(io.timeout_check(0x590), Ok(NvStatus::OK));

        // Near u64::MAX, elapsed comparison does not prematurely time out.
        let high_now = Cell::new(u64::MAX - 10);
        let mut high_io =
            Gp104VideoIo::new(&mut regs, |_| {}, || high_now.get(), 50, default_feature_words());
        high_io.timeout_start().unwrap();
        high_now.set(u64::MAX);
        assert_eq!(high_io.timeout_check(0x590), Ok(NvStatus::OK));

        // Zero timeout_us fails closed and clears any prior armed start time.
        let mut zero_io = Gp104VideoIo::new(&mut regs, |_| {}, || 500, 0, default_feature_words());
        assert_eq!(zero_io.timeout_start(), Err(NvStatus::INVALID_ARGUMENT));
        assert_eq!(zero_io.timeout_check(0), Err(INVALID_STATE));

        // Clear disarms an active start time.
        let mut clear_io = Gp104VideoIo::new(&mut regs, |_| {}, || 500, 5, default_feature_words());
        clear_io.timeout_start().unwrap();
        clear_io.clear_timeout();
        assert_eq!(clear_io.timeout_check(0), Err(INVALID_STATE));
    }

    #[test]
    fn clock_gating_services_feature_tracking_and_unsupported_hooks() {
        let mut regs = MockRegs::default();
        let mut words = default_feature_words();
        // Force BLCG (feature 7, power_feature shift 18) = 1 (disabled) and SLCG (feature 0x13,
        // power_feature2 shift 6) = 2 (per-engine: NVDEC bit 13 = 1 -> disabled, NVENC bit 14 = 0).
        words.power_feature = 1 << 18;
        words.power_feature2 = 2 << 6;
        words.slcg = 1 << 13;

        let mut io = Gp104VideoIo::new(&mut regs, |_| {}, || 0, 100, words);
        assert_eq!(io.feature_state(FEATURE_BLCG, 0x8f99_e100), Ok(1));
        assert_eq!(io.feature_state(FEATURE_SLCG, 0x8f99_e100), Ok(1));
        assert_eq!(io.feature_state(FEATURE_SLCG, 0xe97b_6c00), Ok(0));
        assert!(io.feature_record().engine_field_read[7]);

        // 4-bit BLCG field distinguishes true (3) from false (1); 1-bit SLCG sets summary word 1 = 2.
        io.record_feature(FEATURE_BLCG, 0x8f99_e100, true).unwrap();
        assert_eq!((io.feature_record().words[5] >> 16) & 0xf, 3);
        io.record_feature(FEATURE_BLCG, 0x8f99_e100, false).unwrap();
        assert_eq!((io.feature_record().words[5] >> 16) & 0xf, 1);
        io.record_feature(FEATURE_SLCG, 0xe97b_6c00, true).unwrap();
        io.record_feature(FEATURE_SLCG, 0x8f99_e100, false).unwrap();
        assert_eq!((io.feature_record().words[7] >> 14) & 1, 1);
        assert_eq!((io.feature_record().words[7] >> 13) & 1, 1);
        assert_eq!((io.feature_record().words[1] >> 6) & 3, 2);

        // set_feature_words updates subsequent queries.
        io.set_feature_words(default_feature_words());
        assert_eq!(io.feature_state(FEATURE_BLCG, 0x8f99_e100), Ok(0));
        assert_eq!(
            clock_gating::blcg_table_for(ChipTable::Gp104, 0x1c_8000),
            &[(0x1c_8f20, 0xc042)]
        );

        // Unsupported Graphics/LPWR/child hooks fail closed.
        assert_eq!(io.graphics_select(), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.graphics_write32(0, 0), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.nv042890(), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.nv042924(), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.nv042925(), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.child_slot_118(false), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.child_slot_178(0), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.graphics_slot_c78(), Err(NvStatus::NOT_SUPPORTED));
        assert_eq!(io.graphics_slot_1038(), Err(NvStatus::NOT_SUPPORTED));
    }

    #[test]
    fn decode_nvenc_segments_accepts_compressed_trailing_and_uncompressed() {
        let seg_raw = valid_segments_bytes(GP104_NVENC_SEGMENTS_BYTES as usize, GP104_NVENC_IMAGE_BYTES);
        let mut seg_deflate = stored_deflate(&seg_raw);
        // Append 8-byte trailer matching real gp104-runtime.fw gzip CRC32/ISIZE suffix.
        seg_deflate.extend_from_slice(&[0xde, 0xad, 0xbe, 0xef, 0xec, 0x00, 0x00, 0x00]);
        let img_stub = [0u8; 8];

        let fw_compressed = make_fw(
            make_record(GP104_NVENC_IMAGE_DESC, GP104_NVENC_IMAGE_BYTES, 0x0b, &img_stub),
            make_record(GP104_NVENC_SEGMENTS_DESC, GP104_NVENC_SEGMENTS_BYTES, 0x0b, &seg_deflate),
        );
        let (parsed_c, img_bytes_c) = decode_nvenc_segments(&fw_compressed).unwrap();
        assert_eq!(img_bytes_c, GP104_NVENC_IMAGE_BYTES);

        let img_raw = vec![0u8; 1024];
        let seg_small = valid_segments_bytes(16, 1024);
        let fw_plain = make_fw(
            make_record(GP104_NVENC_IMAGE_DESC, 1024, 0x02, &img_raw),
            make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x02, &seg_small),
        );
        let (parsed_p, img_bytes_p) = decode_nvenc_segments(&fw_plain).unwrap();
        assert_eq!(img_bytes_p, 1024);
        assert_eq!(parsed_c, parsed_p);
    }

    #[test]
    fn decode_nvenc_segments_rejects_empty_corrupt_oversized_and_misaligned() {
        let img_stub = [0u8; 8];
        let seg_ok = valid_segments_bytes(16, 1024);
        let seg_deflate_ok = stored_deflate(&seg_ok);
        let img_ok = make_record(GP104_NVENC_IMAGE_DESC, 1024, 0x0b, &img_stub);

        // Wrong descriptor / non-zero bundle / non-zero tag.
        let bad_desc = make_record(0x114_0000, 16, 0x02, &seg_ok);
        assert_eq!(decode_nvenc_segments(&make_fw(img_ok, bad_desc)), Err(NvStatus::INVALID_ARGUMENT));
        let mut bad_bundle = make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x02, &seg_ok);
        bad_bundle.bundle = 1;
        assert_eq!(decode_nvenc_segments(&make_fw(img_ok, bad_bundle)), Err(NvStatus::INVALID_ARGUMENT));
        let mut bad_tag = make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x02, &seg_ok);
        bad_tag.tag = 0x23;
        assert_eq!(decode_nvenc_segments(&make_fw(img_ok, bad_tag)), Err(NvStatus::INVALID_ARGUMENT));

        // Empty stored payloads.
        assert_eq!(
            decode_nvenc_segments(&make_fw(
                make_record(GP104_NVENC_IMAGE_DESC, 1024, 0x0b, &[]),
                make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x02, &seg_ok),
            )),
            Err(NvStatus::INVALID_ARGUMENT)
        );
        assert_eq!(
            decode_nvenc_segments(&make_fw(img_ok, make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x0b, &[]))),
            Err(NvStatus::INVALID_ARGUMENT)
        );

        // Zero, oversized, under-minimum, and unaligned records (with matching stored lengths so
        // each guard is actually exercised independently of the stored-length check).
        assert_eq!(
            decode_nvenc_segments(&make_fw(
                make_record(GP104_NVENC_IMAGE_DESC, GP104_NVENC_IMAGE_BYTES + 1, 0x0b, &img_stub),
                make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x0b, &seg_deflate_ok),
            )),
            Err(NvStatus::INVALID_ARGUMENT)
        );
        let seg_18 = vec![0u8; 18];
        let seg_240 = vec![0u8; (GP104_NVENC_SEGMENTS_BYTES + 4) as usize];
        for (dec, stored) in [
            (0u32, &seg_ok[..]),
            (12, &seg_ok[..12]),
            (18, &seg_18[..]),
            (GP104_NVENC_SEGMENTS_BYTES + 4, &seg_240[..]),
        ] {
            assert_eq!(
                decode_nvenc_segments(&make_fw(img_ok, make_record(GP104_NVENC_SEGMENTS_DESC, dec, 0x02, stored))),
                Err(NvStatus::INVALID_ARGUMENT)
            );
        }

        // Uncompressed size mismatch (trailing byte and truncated).
        let mut extra = seg_ok.clone();
        extra.push(0);
        assert_eq!(
            decode_nvenc_segments(&make_fw(img_ok, make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x02, &extra))),
            Err(NvStatus::INVALID_ARGUMENT)
        );
        assert_eq!(
            decode_nvenc_segments(&make_fw(img_ok, make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x02, &seg_ok[..12]))),
            Err(NvStatus::INVALID_ARGUMENT)
        );

        // Role::Primary: valid uncompressed unpack succeeds; non-256-aligned max_bytes fails closed.
        let primary_buf = vec![0x5au8; 256];
        let primary_ok = make_record(GP104_NVENC_IMAGE_DESC, 256, 0x02, &primary_buf);
        let unpacked = unpack_nvenc_record(primary_ok, Role::Primary, 256).unwrap();
        assert_eq!(unpacked.bytes().map(<[u8]>::len), Some(256));
        drop(unpacked);
        let primary_100 = make_record(GP104_NVENC_IMAGE_DESC, 100, 0x02, &primary_buf[..100]);
        assert_eq!(unpack_nvenc_record(primary_100, Role::Primary, 100).err(), Some(NvStatus::INVALID_ARGUMENT));

        // Corrupt compressed stream & decoded-size mismatch.
        assert_eq!(
            decode_nvenc_segments(&make_fw(img_ok, make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x0b, &[0xff, 0xff]))),
            Err(NvStatus::INVALID_ARGUMENT)
        );
        assert_eq!(
            decode_nvenc_segments(&make_fw(img_ok, make_record(GP104_NVENC_SEGMENTS_DESC, 20, 0x0b, &seg_deflate_ok))),
            Err(NvStatus::INVALID_ARGUMENT)
        );

        // Segment range exceeds image_bytes -> ImageSegments::parse fails closed.
        let mut oob = valid_segments_bytes(16, 1024);
        le::idx::put_u32(&mut oob, 8, 1024);
        let oob_deflate = stored_deflate(&oob);
        assert_eq!(
            decode_nvenc_segments(&make_fw(img_ok, make_record(GP104_NVENC_SEGMENTS_DESC, 16, 0x0b, &oob_deflate))),
            Err(NvStatus::INVALID_ARGUMENT)
        );
    }

    #[test]
    fn build_nvenc_slot_config_assigns_reset_bits_and_rejects_invalid_args() {
        let seg = ImageSegments::parse(&valid_segments_bytes(16, 1024), 1024).unwrap();
        let suppressed = [0x9999u32];

        let s0 = build_nvenc_slot_config(0, 0x1340_00a1, true, 0x10_0000, &seg, 0, 0, &suppressed).unwrap();
        assert_eq!((s0.reset_bit, s0.pte_selector, s0.image_address, s0.suppressed_classes), (18, 0, 0x10_0000, &suppressed[..]));
        let s1 = build_nvenc_slot_config(1, 0x1340_00a1, false, 0x20_0000, &seg, 0x5f, 3, &[]).unwrap();
        assert_eq!((s1.reset_bit, s1.pte_selector, s1.version), (19, 3, 0x5f));

        assert_eq!(build_nvenc_slot_config(2, 0, true, 0x10_0000, &seg, 0, 0, &[]).err(), Some(NvStatus::INVALID_ARGUMENT));
        assert_eq!(build_nvenc_slot_config(u32::MAX, 0, true, 0x10_0000, &seg, 0, 0, &[]).err(), Some(NvStatus::INVALID_ARGUMENT));
        assert_eq!(build_nvenc_slot_config(0, 0, true, 0x10_0000, &seg, 0, 4, &[]).err(), Some(NvStatus::INVALID_ARGUMENT));
    }

    #[test]
    fn runtime_state_load_and_unload_end_to_end_via_gp104_video_io() {
        let seg_raw = valid_segments_bytes(GP104_NVENC_SEGMENTS_BYTES as usize, GP104_NVENC_IMAGE_BYTES);
        let seg_deflate = stored_deflate(&seg_raw);
        let img_stub = [0u8; 8];
        let fw = make_fw(
            make_record(GP104_NVENC_IMAGE_DESC, GP104_NVENC_IMAGE_BYTES, 0x0b, &img_stub),
            make_record(GP104_NVENC_SEGMENTS_DESC, GP104_NVENC_SEGMENTS_BYTES, 0x0b, &seg_deflate),
        );
        let (segments, _img_bytes) = decode_nvenc_segments(&fw).unwrap();
        let slot0 = build_nvenc_slot_config(0, 0x1340_00a1, true, 0x10_0000, &segments, 0, 3, &[]).unwrap();
        let slot1 = build_nvenc_slot_config(1, 0x1340_00a1, true, 0x20_0000, &segments, 0, 3, &[]).unwrap();

        let mut regs = MockRegs::gp104(0);
        regs.busy_dmatrf_once = true;
        let delays = RefCell::new(Vec::new());
        let now = Cell::new(1_000u64);
        let mut io = Gp104VideoIo::new(
            &mut regs,
            |us| delays.borrow_mut().push(us),
            || {
                let next = now.get() + 100;
                now.set(next);
                next
            },
            10_000,
            default_feature_words(),
        );

        let cfg = Gp104VideoLoadConfig {
            enable_nvdec: true,
            nvdec_ls_mode: true,
            nvdec_scrubbing: false,
            cg_inputs: ClockGatingInputs { gpu_22c8: None, gpu_6d41: false },
            nvenc: [Some(slot0), Some(slot1)],
        };
        let classes = [
            (GP104_NVENC_CLASS, 0xe97b_6c00),
            (GP104_NVENC_CLASS, 0xe97b_6c01),
        ]
        .into_iter();
        let mut rt: Gp104VideoRuntime<Vec<u32>> = Gp104VideoRuntime::new();

        let presence = rt.state_load(&mut io, cfg, classes, |_, n| Some(vec![0; n])).unwrap();
        assert!(presence.nvenc0 && presence.nvenc1 && rt.is_loaded());
        assert!(rt.nvdec_cg_loaded() && rt.nvenc_cg_loaded(0) && rt.nvenc_cg_loaded(1));
        assert!(!delays.borrow().is_empty());
        assert!(io.start_ns().is_some());
        assert!(!io.regs().busy_dmatrf_once); // busy DMATRFCMD fired and triggered timeout_check
        assert!(io.regs().reads.iter().filter(|&&r| r == 0x1c_8118).count() >= 4);
        assert_eq!(io.feature_record().words[7] & ((1 << 13) | (1 << 14)), (1 << 13) | (1 << 14));

        assert_eq!(rt.alloc_nvenc_channel(0, GP104_NVENC_CLASS, GP104_NVENC_ALLOC_PARAM_BYTES), Ok(1));
        assert_eq!(rt.free_nvenc_channel(0), Ok(0));

        rt.state_unload(&mut io, [Some(18), Some(19)], |_| Ok(())).unwrap();
        assert!(!rt.is_loaded() && !rt.needs_cleanup());
        assert_eq!(
            (
                io.regs().regs.get(&0x8_5320),
                io.regs().regs.get(&0x1c_8f20),
                io.regs().regs.get(&0x1c_cf20),
            ),
            (Some(&0), Some(&0), Some(&0))
        );
        assert_eq!(io.regs().regs.get(&PMC_ENABLE).copied().unwrap_or(0) & ((1 << 18) | (1 << 19)), 0);
    }
}
