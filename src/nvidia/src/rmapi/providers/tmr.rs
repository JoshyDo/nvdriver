//! PTIMER as RM controls report it.

use crate::gpu::stage::GPU_IS_LOST;
use crate::rmapi::status;
use nv_rs_abi::NvStatus;

/// `NV_PTIMER_TIME_0` / `NV_PTIMER_TIME_1` (`dev_timer.h`): nanoseconds, low and high word.
pub const TIME_0: u32 = 0x9400;
pub const TIME_1: u32 = 0x9410;

/// Bits of TIME_0 outside `NV_PTIMER_TIME_0_NSEC` (31:5): never set in a good reading.
const TIME_0_BAD_BITS: u32 = 0x1f;

/// `tmrGetTimeEx_GM107` over checked reads: TIME_1, TIME_0 (at most three tries for a word
/// without bad bits), TIME_1 again, repeated while the high word changes. `read` answers
/// `None` for a failed access.
///
/// A failed access, or a PRI error word in TIME_1, is `GPU_IS_LOST`; bad TIME_0 bits, or a
/// high word that never settles, are `INVALID_STATE`. TIME_0 is not checked for the PRI
/// pattern: `0xbadxxxxx` is an ordinary low word for about 1 ms of every 4.3 s, while TIME_1
/// cannot reach it in use.
pub fn time_ns(mut read: impl FnMut(u32) -> Option<u32>) -> Result<u64, NvStatus> {
    let mut read = |reg| {
        read(reg)
            .filter(|&word| reg == TIME_0 || !super::kernel_ce::register_unreadable(word))
            .ok_or(GPU_IS_LOST)
    };
    let mut high = read(TIME_1)?;
    for _ in 0..8 {
        let mut low = read(TIME_0)?;
        for _ in 1..3 {
            if low & TIME_0_BAD_BITS == 0 {
                break;
            }
            low = read(TIME_0)?;
        }
        if low & TIME_0_BAD_BITS != 0 {
            return Err(status::INVALID_STATE);
        }
        let again = read(TIME_1)?;
        if again == high {
            return Ok(u64::from(high) << 32 | u64::from(low));
        }
        high = again;
    }
    Err(status::INVALID_STATE)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(words: &[Option<u32>]) -> Result<u64, NvStatus> {
        let (mut at, mut last) = (0, 0);
        let got = time_ns(|reg| {
            assert_ne!((last, reg), (TIME_1, TIME_1));
            last = reg;
            at += 1;
            words[at - 1]
        });
        assert_eq!(at, words.len());
        got
    }

    #[test]
    fn time_is_read_around_a_high_word_change() {
        assert_eq!(run(&[Some(1), Some(0x20), Some(1)]), Ok(0x1_0000_0020));
        let wrap = [Some(1), Some(0xffff_ffe0), Some(2), Some(0x40), Some(2)];
        assert_eq!(run(&wrap), Ok(0x2_0000_0040));
    }

    #[test]
    fn a_low_word_that_looks_like_a_pri_error_is_a_time() {
        for low in [0xbad0_0000, 0xbadf_1100, 0xbadf_ffe0] {
            assert_eq!(
                run(&[Some(7), Some(low), Some(7)]),
                Ok(7 << 32 | u64::from(low))
            );
        }
    }

    #[test]
    fn a_low_word_with_bad_bits_is_read_again_and_then_refused() {
        let good = [Some(1), Some(0x21), Some(u32::MAX), Some(0x40), Some(1)];
        assert_eq!(run(&good), Ok(0x1_0000_0040));
        let bad = [Some(1), Some(u32::MAX), Some(1), Some(0x1f)];
        assert_eq!(run(&bad), Err(status::INVALID_STATE));
    }

    #[test]
    fn a_failed_read_is_never_a_time() {
        assert_eq!(run(&[None]), Err(GPU_IS_LOST));
        assert_eq!(run(&[Some(1), None]), Err(GPU_IS_LOST));
        assert_eq!(run(&[Some(1), Some(0), None]), Err(GPU_IS_LOST));
        for bad in [u32::MAX, 0xbadf_1100] {
            assert_eq!(run(&[Some(bad)]), Err(GPU_IS_LOST));
            assert_eq!(run(&[Some(1), Some(0), Some(bad)]), Err(GPU_IS_LOST));
        }
        let mut n = 0;
        let unsettled = time_ns(|_| {
            n += 1;
            Some(n << 5)
        });
        assert_eq!((unsettled, n), (Err(status::INVALID_STATE), 17));
    }
}
