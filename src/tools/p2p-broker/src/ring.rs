//! The io_uring that reads the block device into the client's dma-buf (Linux 7.4 `IO_REGBUF_TYPE_DMABUF`).

use std::fs::File;
use std::io;
use std::os::fd::OwnedFd;
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

use crate::extents::Segment;
use crate::sys::{self, Cqe, Sqe};
use crate::{sys::Mapping, Refusal};

/// Reads in flight: 8 x 4 MiB reached the drive's limit on a Samsung 970 EVO Plus (3.2 GB/s).
const DEPTH: u32 = 8;

/// How often a wait for the drive looks at the lease.
const POLL: Duration = Duration::from_secs(1);

pub(crate) struct Ring {
    fd: OwnedFd,
    device: File,
    params: sys::UringParams,
    sq: Mapping,
    cq: Mapping,
    sqes: Mapping,
}

impl Ring {
    pub(crate) fn new(device: File) -> io::Result<Self> {
        let mut params = sys::UringParams::default();
        let fd = sys::uring_setup(DEPTH, &mut params)?;
        let sq = Mapping::new(
            &fd,
            sys::IORING_OFF_SQ_RING,
            params.sq_off.array as usize + params.sq_entries as usize * size_of::<u32>(),
        )?;
        let cq = Mapping::new(
            &fd,
            sys::IORING_OFF_CQ_RING,
            params.cq_off.cqes as usize + params.cq_entries as usize * size_of::<Cqe>(),
        )?;
        let sqes = Mapping::new(
            &fd,
            sys::IORING_OFF_SQES,
            params.sq_entries as usize * size_of::<Sqe>(),
        )?;
        sys::uring_register_empty_buffer(&fd)?;
        Ok(Self {
            fd,
            device,
            params,
            sq,
            cq,
            sqes,
        })
    }

    /// Makes `dmabuf` the read target, replacing the previous one.
    pub(crate) fn register_dmabuf(&self, dmabuf: &OwnedFd) -> io::Result<()> {
        sys::uring_register_dmabuf(&self.fd, dmabuf, &self.device)
    }

    pub(crate) fn device(&self) -> &File {
        &self.device
    }

    fn sq_u32(&self, offset: u32) -> &AtomicU32 {
        self.sq.atomic(offset as usize)
    }

    fn cq_u32(&self, offset: u32) -> &AtomicU32 {
        self.cq.atomic(offset as usize)
    }

    fn push(&self, segment: &Segment) {
        let tail = self.sq_u32(self.params.sq_off.tail);
        let position = tail.load(Ordering::Relaxed);
        let index = position & (self.params.sq_entries - 1);
        // A dma-buf buffer starts at address 0. The tag is the length to expect back.
        let sqe = Sqe::read_fixed(
            &self.device,
            segment.dev_off,
            segment.buf_off,
            segment.len,
            u64::from(segment.len),
        );
        self.sqes.write(index as usize * size_of::<Sqe>(), sqe);
        self.sq_u32(self.params.sq_off.array + index * size_of::<u32>() as u32)
            .store(index, Ordering::Relaxed);
        tail.store(position.wrapping_add(1), Ordering::Release);
    }

    fn pop(&self) -> Option<Cqe> {
        let head = self.cq_u32(self.params.cq_off.head);
        let position = head.load(Ordering::Relaxed);
        if position == self.cq_u32(self.params.cq_off.tail).load(Ordering::Acquire) {
            return None;
        }
        let index = position & (self.params.cq_entries - 1);
        let cqe = self
            .cq
            .read(self.params.cq_off.cqes as usize + index as usize * size_of::<Cqe>());
        head.store(position.wrapping_add(1), Ordering::Release);
        Some(cqe)
    }

    /// Takes back the last `count` entries, which the kernel has not seen: it reads the queue only in
    /// `io_uring_enter`.
    fn unpush(&self, count: u32) {
        let tail = self.sq_u32(self.params.sq_off.tail);
        tail.store(
            tail.load(Ordering::Relaxed).wrapping_sub(count),
            Ordering::Release,
        );
    }

    /// Reads all `segments`, `DEPTH` at a time, as long as `may_read` holds before each submission. On an error it
    /// starts no more and still waits for those in flight: the caller's lease must outlive them. If some are still in
    /// flight `patience` after `may_read` last held, it calls `stuck` about every second until they are over. (Not after
    /// it was first seen false: if this process was held up, the kernel's own time limit has been running meanwhile.)
    pub(crate) fn read_all(
        &self,
        segments: &[Segment],
        may_read: impl Fn() -> bool,
        patience: Duration,
        mut stuck: impl FnMut(),
    ) -> Result<(), Refusal> {
        let mut todo = segments.iter();
        let mut result = Ok(());
        let mut in_flight = 0;
        let mut unsubmitted = 0;
        let mut last_allowed = Instant::now();
        loop {
            while result.is_ok()
                && in_flight < DEPTH
                && let Some(segment) = todo.next()
            {
                self.push(segment);
                in_flight += 1;
                unsubmitted += 1;
            }
            // Right before the kernel takes them, also those that a transient error left over. A broken lease lasts
            // `MIN_LEASE_BREAK_SECONDS` more, far longer than the step from here to the submission.
            if unsubmitted > 0 && (result.is_err() || !may_read()) {
                self.unpush(unsubmitted);
                in_flight -= unsubmitted;
                unsubmitted = 0;
                result = result.and(Err(Refusal::new(sys::EAGAIN, "a writer wants the file")));
            }
            if in_flight == 0 {
                return result;
            }
            match sys::uring_enter(&self.fd, unsubmitted, POLL) {
                Ok(submitted) => unsubmitted -= submitted,
                Err(e) if sys::is_transient(&e) => {}
                // Reads may be in flight with nobody to wait for them. Exiting tears the ring down.
                Err(e) => panic!("io_uring_enter: {e}"),
            }
            while let Some(cqe) = self.pop() {
                in_flight -= 1;
                if result.is_ok() && u64::try_from(cqe.res) != Ok(cqe.user_data) {
                    let errno = if cqe.res < 0 { -cqe.res } else { sys::EIO };
                    result = Err(Refusal::new(errno, format!("device read: res {}", cqe.res)));
                }
            }
            // The time before the check: the lease may be contested right after it.
            let now = Instant::now();
            if may_read() {
                last_allowed = now;
            } else if in_flight > 0 && last_allowed.elapsed() >= patience {
                stuck();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::fd::AsRawFd;

    /// Needs no dma-buf: reads into the empty buffer slot fail, which exercises the ring and the error path.
    #[test]
    fn failed_reads_are_reported_after_all_have_completed() {
        let ring = match Ring::new(File::open("/proc/self/exe").unwrap()) {
            Ok(ring) => ring,
            // io_uring may be switched off (containers, kernel.io_uring_disabled)
            Err(e) if matches!(e.raw_os_error(), Some(sys::EPERM | sys::ENOSYS)) => return,
            Err(e) => panic!("{e}"),
        };
        let segments = [Segment {
            buf_off: 0,
            dev_off: 0,
            len: 4096,
        }; 20];
        for _ in 0..3 {
            assert_eq!(
                ring.read_all(&segments, || true, POLL, || unreachable!())
                    .unwrap_err()
                    .errno,
                sys::EFAULT
            );
        }
        assert_eq!(
            ring.read_all(&segments, || false, POLL, || unreachable!())
                .unwrap_err()
                .errno,
            sys::EAGAIN
        );
        assert!(ring.pop().is_none());
        // Nothing of the refused batch is left in the queue.
        assert_eq!(
            sys::uring_enter(&ring.fd, DEPTH, Duration::from_millis(1)).unwrap(),
            0
        );
    }

    /// A pipe stands in for a drive that hangs.
    #[test]
    fn reports_stuck_reads_and_still_waits_for_them() {
        let (reader, mut writer) = std::io::pipe().unwrap();
        let ring = match Ring::new(File::from(OwnedFd::from(reader))) {
            Ok(ring) => ring,
            Err(e) if matches!(e.raw_os_error(), Some(sys::EPERM | sys::ENOSYS)) => return,
            Err(e) => panic!("{e}"),
        };
        let buffer = [0u8; 4096];
        sys::uring_register_memory(&ring.fd, &buffer).unwrap();
        let segment = Segment {
            buf_off: buffer.as_ptr().expose_provenance() as u64,
            dev_off: 0,
            len: 4096,
        };
        let asked = std::cell::Cell::new(0);
        let mut calls = 0;
        let result = ring.read_all(
            &[segment],
            || {
                asked.set(asked.get() + 1);
                if asked.get() == 2 {
                    std::thread::sleep(Duration::from_millis(1500)); // this process is held up
                }
                asked.get() == 1 // a writer comes once the read is in flight
            },
            Duration::from_millis(1500),
            || {
                calls += 1;
                if calls == 1 {
                    assert_eq!(asked.get(), 2, "the delay counts as waiting");
                }
                if calls == 2 {
                    std::io::Write::write_all(&mut writer, &[1; 4096]).unwrap();
                }
            },
        );
        assert!(result.is_ok(), "{result:?}");
        assert_eq!(calls, 2);
    }

    /// What `stuck` relies on to know that a dead broker's reads are over.
    #[test]
    fn a_read_in_flight_keeps_the_lock_on_the_device() {
        let (reader, mut writer) = std::io::pipe().unwrap();
        let device = File::from(OwnedFd::from(reader));
        let observer = File::open(format!("/proc/self/fd/{}", device.as_raw_fd())).unwrap();
        let mut ring = match Ring::new(device) {
            Ok(ring) => ring,
            Err(e) if matches!(e.raw_os_error(), Some(sys::EPERM | sys::ENOSYS)) => return,
            Err(e) => panic!("{e}"),
        };
        let buffer = [0u8; 4096];
        sys::uring_register_memory(&ring.fd, &buffer).unwrap();
        sys::lock_byte(&ring.device, 7).unwrap();
        ring.push(&Segment {
            buf_off: buffer.as_ptr().expose_provenance() as u64,
            dev_off: 0,
            len: 4096,
        });
        assert_eq!(
            sys::uring_enter(&ring.fd, 1, Duration::from_millis(50)).unwrap(),
            1
        );
        ring.device = File::open("/dev/null").unwrap(); // closes the only fd of the device
        assert!(ring.pop().is_none());
        assert!(sys::byte_is_locked(&observer, 7).unwrap());

        std::io::Write::write_all(&mut writer, &[1; 4096]).unwrap();
        while ring.pop().is_none() {
            let _ = sys::uring_enter(&ring.fd, 0, Duration::from_millis(50));
        }
        let _ = sys::uring_enter(&ring.fd, 0, Duration::from_millis(50));
        assert!(!sys::byte_is_locked(&observer, 7).unwrap());
    }
}
