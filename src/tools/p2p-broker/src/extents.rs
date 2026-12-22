//! Turns a file's FIEMAP extents into block-device reads.

use crate::sys::FiemapExtent;

/// Granularity of a request: the NVMe controller page and the VRAM page a dma-buf is made of.
pub(crate) const BLOCK: u64 = 4096;
/// Largest single read.
const CHUNK: u64 = 4 << 20;

const LAST: u32 = 0x1;
const MERGED: u32 = 0x1000;
const SHARED: u32 = 0x2000;

/// One read: at most `CHUNK` bytes, contiguous on the device and in the buffer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Segment {
    pub(crate) buf_off: u64,
    pub(crate) dev_off: u64,
    pub(crate) len: u32,
}

/// Appends the part of `extent` that covers `[pos, end)`, whose first byte belongs at `buf_off`. Returns the
/// position after it, or why the extent cannot be read from the device.
///
/// An extent that continues the last segment fills that one up first: ext4 reports one run of blocks as several
/// extents until its extent cache is warm, and the same blocks have to give the same segments both times.
pub(crate) fn push(
    segments: &mut Vec<Segment>,
    extent: &FiemapExtent,
    pos: u64,
    end: u64,
    buf_off: u64,
) -> Result<u64, String> {
    // Unwritten, delayed, inline, encoded, unknown: the device bytes are not the file's. Listing the harmless
    // flags instead also refuses the ones a later kernel adds.
    if extent.flags & !(LAST | MERGED | SHARED) != 0 {
        return Err(format!(
            "extent at {} has flags {:#x}",
            extent.logical, extent.flags
        ));
    }
    if extent.logical > pos {
        return Err(format!("hole at {pos}"));
    }
    let extent_end = extent
        .logical
        .checked_add(extent.length)
        .filter(|&e| e > pos)
        .ok_or_else(|| format!("extent at {} does not cover {pos}", extent.logical))?;
    let skip = pos - extent.logical;
    let dev_off = extent
        .physical
        .checked_add(skip)
        .filter(|&p| p % BLOCK == 0 && p.checked_add(extent.length).is_some())
        .ok_or_else(|| format!("extent at {} is not 4 KiB aligned", extent.logical))?;
    let stop = extent_end.min(end);
    if stop % BLOCK != 0 {
        return Err(format!("extent ends at {stop}, not 4 KiB aligned"));
    }
    let mut filled = 0;
    if let Some(last) = segments.last_mut()
        && last.buf_off + u64::from(last.len) == buf_off
        && last.dev_off + u64::from(last.len) == dev_off
    {
        filled = (CHUNK - u64::from(last.len)).min(stop - pos);
        last.len += filled as u32;
    }
    segments.extend(
        (filled..stop - pos)
            .step_by(CHUNK as usize)
            .map(|done| Segment {
                buf_off: buf_off + done,
                dev_off: dev_off + done,
                len: (stop - pos - done).min(CHUNK) as u32,
            }),
    );
    Ok(stop)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn extent(logical: u64, physical: u64, length: u64, flags: u32) -> FiemapExtent {
        FiemapExtent {
            logical,
            physical,
            length,
            flags,
            ..FiemapExtent::default()
        }
    }

    #[test]
    fn clips_to_the_range_and_splits_into_chunks() {
        let mut segments = Vec::new();
        let e = extent(0, 1 << 30, 16 << 20, LAST);
        let end = 4096 + CHUNK + 8192;
        assert_eq!(push(&mut segments, &e, 4096, end, 65536), Ok(end));
        assert_eq!(
            segments,
            [
                Segment {
                    buf_off: 65536,
                    dev_off: (1 << 30) + 4096,
                    len: CHUNK as u32
                },
                Segment {
                    buf_off: 65536 + CHUNK,
                    dev_off: (1 << 30) + 4096 + CHUNK,
                    len: 8192
                },
            ]
        );
    }

    #[test]
    fn a_split_run_of_blocks_gives_the_same_segments() {
        const DEV: u64 = 1 << 30;
        let end = 3 * CHUNK + 8192;
        let read = |extents: &[FiemapExtent]| {
            let mut segments = Vec::new();
            let stop = extents.iter().fold(4096, |pos, e| {
                push(&mut segments, e, pos, end, 65536 + pos - 4096).unwrap()
            });
            assert_eq!(stop, end);
            segments
        };
        let whole = read(&[extent(0, DEV, end, LAST)]);
        for cut in [8192, CHUNK, CHUNK + 4096, 2 * CHUNK + 12288] {
            let head = extent(0, DEV, cut, 0);
            let tail = |physical| extent(cut, physical, end - cut, LAST);
            assert_eq!(read(&[head, tail(DEV + cut)]), whole, "cut at {cut}");
            // moved blocks still show
            assert_ne!(read(&[head, tail(DEV + cut + 4096)]), whole, "cut at {cut}");
        }
    }

    #[test]
    fn stops_at_the_end_of_the_extent() {
        let mut segments = Vec::new();
        assert_eq!(
            push(&mut segments, &extent(0, 8192, 8192, 0), 0, 1 << 20, 0),
            Ok(8192)
        );
        assert_eq!(segments.len(), 1);
    }

    #[test]
    fn refuses_what_is_not_plain_file_data() {
        let refused = |e: FiemapExtent, pos| {
            let mut segments = Vec::new();
            assert!(
                push(&mut segments, &e, pos, 1 << 20, 0).is_err(),
                "{e:?} at {pos}"
            );
            assert!(segments.is_empty());
        };
        // unknown, delalloc, encoded, encrypted, not aligned, inline, tail, unwritten, and a flag of the future
        for flag in [0x2, 0x4, 0x8, 0x80, 0x100, 0x200, 0x400, 0x800, 0x4000] {
            refused(extent(0, 8192, 1 << 20, flag), 0);
        }
        refused(extent(4096, 8192, 1 << 20, 0), 0); // hole
        refused(extent(0, 8192, 4096, 0), 4096); // ends before pos
        refused(extent(0, 8192, 0, 0), 0); // empty: must not loop
        refused(extent(0, 1024, 1 << 20, 0), 0); // 1 KiB file system blocks
        refused(extent(0, 8192, 5120, 0), 0);
        refused(extent(4096, 0, u64::MAX, 0), 4096); // overflow
    }
}
