//! Advisory-error sink: where a source error is translated into an RM status.
//!
//! Most of this driver returns `NvStatus` to userspace, and `NvStatus` cannot
//! carry a Rust error type. The translation sites therefore have to drop the
//! source error; the question is only whether the drop is *silent*. It is not:
//! every translation goes through [`mapped`] / [`translated`] / [`dropped`],
//! which name the site and take the source error by value so the binding cannot
//! be renamed away from the gate that watches for it.
//!
//! In production and `nvidia_rs.ko` kernel builds, these helpers compile down
//! to zero-cost `#[inline(always)]` pass-throughs with no global statics, no
//! atomics, and no stack or relocation overhead. Enabling the `note-ring` Cargo
//! feature (and `#[cfg(test)]`) activates the lock-free `(origin, status)` ring
//! for offline diagnostics.

use nv_rs_abi::NvStatus;

#[cfg(any(test, feature = "note-ring"))]
mod ring {
    use core::sync::atomic::{AtomicU64, Ordering};

    /// Depth of the ring; older entries are overwritten.
    pub(crate) const DEPTH: usize = 512;

    /// `(origin hash << 32) | status`.
    pub(crate) static RING: [AtomicU64; DEPTH] = [const { AtomicU64::new(0) }; DEPTH];
    /// Total recordings ever made; the monotonic index of an entry.
    pub(crate) static WRITES: AtomicU64 = AtomicU64::new(0);

    pub(crate) fn hash(origin: &'static str) -> u32 {
        let mut hash = 0x811c_9dc5;
        for byte in origin.as_bytes() {
            hash ^= u32::from(*byte);
            hash = hash.wrapping_mul(0x0100_0193);
        }
        hash
    }

    pub(crate) fn record(origin: &'static str, status: u32) {
        record_into(&RING, &WRITES, origin, status);
    }

    pub(super) fn record_into(
        slots: &[AtomicU64; DEPTH],
        writes: &AtomicU64,
        origin: &'static str,
        status: u32,
    ) {
        let packed = (u64::from(hash(origin)) << 32) | u64::from(status);
        let index = writes.fetch_add(1, Ordering::AcqRel);
        slots[(index as usize) % DEPTH].store(packed, Ordering::Release);
    }
}

#[cfg(any(test, feature = "note-ring"))]
#[inline]
fn record(origin: &'static str, status: u32) {
    ring::record(origin, status);
}

#[cfg(not(any(test, feature = "note-ring")))]
#[inline(always)]
fn record(_origin: &'static str, _status: u32) {}

/// Translate a source error into an RM status at a named site.
///
/// The status is returned unchanged — this is a translation, not a status
/// change. `_source` is taken by value so the caller names it: a translation
/// whose source error is genuinely informative (a `ServiceError` with an
/// `executed` status, say) still propagates it through its own channel, and the
/// ones that reach this function are the pure `Result`-to-status conversions
/// where the only information is "this failed".
#[inline(always)]
pub fn mapped<T>(origin: &'static str, status: NvStatus, _source: T) -> NvStatus {
    record(origin, status.0);
    status
}

/// Translate a source error into a non-`NvStatus` error value at a named site.
///
/// The same contract as [`mapped`] for the error types this crate carries
/// internally (`Error`, `SafetyError`, `I2cError`, …): the source error is
/// bound and the mapped value is chosen at the site.
#[inline(always)]
pub fn translated<S, T>(origin: &'static str, status: S, _source: T) -> S {
    record(origin, 0);
    status
}

/// Drop a source error deliberately at a named site.
///
/// Used where an optional artifact's absent and malformed cases are the same
/// answer for the caller, and where a `match` arm maps an error to a concrete
/// alternative value. The alternative is stated at the call site; this only
/// makes the drop non-silent.
#[inline(always)]
pub fn dropped<T>(origin: &'static str, _source: T) {
    record(origin, u32::MAX);
}

#[cfg(test)]
mod tests {
    use core::sync::atomic::{AtomicU64, Ordering};

    use super::ring::{hash, record_into, DEPTH};
    use super::*;

    #[test]
    fn overwrites_oldest_entries_in_order() {
        let slots = [const { AtomicU64::new(0) }; DEPTH];
        let writes = AtomicU64::new(0);
        for index in 0..DEPTH + 2 {
            record_into(&slots, &writes, "note.rs:tests:overwrite", index as u32);
        }
        let next = writes.load(Ordering::Acquire) as usize;
        assert_eq!(next, DEPTH + 2);
        for index in next - DEPTH..next {
            let packed = slots[index % DEPTH].load(Ordering::Acquire);
            assert_eq!(packed as u32, index as u32);
        }
    }

    #[test]
    fn records_origin_status_and_order() {
        let slots = [const { AtomicU64::new(0) }; DEPTH];
        let writes = AtomicU64::new(DEPTH as u64 - 1);
        for (origin, status, slot) in [
            ("note.rs:tests:first", 0x1f, DEPTH - 1),
            ("note.rs:tests:second", u32::MAX, 0),
            ("note.rs:tests:third", 0, 1),
        ] {
            record_into(&slots, &writes, origin, status);
            let packed = slots[slot].load(Ordering::Acquire);
            assert_eq!((packed >> 32) as u32, hash(origin));
            assert_eq!(packed as u32, status);
        }
        assert_eq!(writes.load(Ordering::Acquire), DEPTH as u64 + 2);
        assert_eq!(mapped("first", NvStatus(0x1f), ()), NvStatus(0x1f));
        dropped("second", ());
        assert_eq!(translated("third", 7u8, ()), 7);
    }
}
