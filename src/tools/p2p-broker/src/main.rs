//! NVMe -> VRAM peer-to-peer reads for unprivileged clients.
//!
//! Linux 7.4 can DMA from an NVMe drive into a dma-buf only through the raw block device, which needs root. This
//! helper owns that device. A client passes it (over a Unix seqpacket socket, `tools/p2p_broker_client.h`) a dma-buf
//! of its video memory and files it has opened itself: opening the file is the permission check. The helper looks up
//! where a file's blocks are (FIEMAP, metadata only) and has the drive DMA them into the dma-buf. File data never
//! passes through this process, and the block device fd never leaves it.
//!
//! One process serves one connection, which is its stdin (systemd `Accept=yes`, see `systemd/`).
//! To install: the binary to /usr/local/sbin, the units to /etc/systemd/system, `P2P_BROKER_DEVICE=/dev/disk/by-uuid/<uuid>`
//! to /etc/default/p2p-broker, then `systemctl enable --now p2p-broker.socket`. Mark the files to serve with
//! `chattr +i`; others are refused, unless `P2P_BROKER_OPTIONS=--allow-mutable` is in /etc/default/p2p-broker as well.
//! To remove it, or to serve another device: `systemctl disable --now p2p-broker.socket`, stop `p2p-broker@*.service`,
//! then `systemctl start p2p-broker-cleanup.service`: once that succeeds, every file with a marker is cleared. Only
//! then remove or change the files. A power cut while a drive hung can have lost a marker: the journal names each inode
//! that was made immutable; `chattr -i` clears it.
//!
//! What keeps a client from reading someone else's blocks:
//! - its fd must be open for reading, on the file system that lives directly on our block device;
//! - a read lease is held from before the FIEMAP until the last read has landed. A writer or a truncate has to wait
//!   for it or fails, so the blocks cannot be freed and reused meanwhile;
//! - the kernel drops a contested lease after a while, but a read that hangs in the drive cannot be cancelled. So the
//!   file must be one that nobody can change, lease or not: the administrator has made it immutable, or the whole file
//!   system is read-only. `--allow-mutable` serves other files too and accepts that, with a drive that hangs, a client
//!   may in rare cases get blocks that belong to another file by then (`stuck.rs` has the cases);
//! - the lease is on our own open of the file. A lease belongs to the open file description, which a passed fd shares
//!   with the client: the client could drop a lease taken on that one;
//! - extents and files whose on-disk bytes are not the file's data are refused.
//!
//! Every refusal is a `-errno` reply; the client then reads the file the normal way.

mod extents;
mod file;
mod ring;
mod socket;
mod stuck;
mod sys;

use std::fs::{File, OpenOptions};
use std::io::{self, Seek, SeekFrom};
use std::os::fd::OwnedFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::process::ExitCode;
use std::time::Duration;

use extents::BLOCK;
use file::{Device, LeasedFile};
use ring::Ring;
use socket::{Op, Request};
use stuck::ImmutableBy;

/// A failed request: the errno the client gets and the reason for the journal.
#[derive(Debug)]
struct Refusal {
    errno: i32,
    why: String,
}

impl Refusal {
    fn new(errno: i32, why: impl Into<String>) -> Self {
        Self {
            errno,
            why: why.into(),
        }
    }

    /// For `map_err`: names the call that failed.
    fn call(what: &str) -> impl FnOnce(io::Error) -> Self + '_ {
        move |e| Self::new(e.raw_os_error().unwrap_or(sys::EIO), format!("{what}: {e}"))
    }
}

/// How long reads may stay in flight once a writer waits, before the file is made immutable. They normally take
/// milliseconds; the kernel drops the lease after `MIN_LEASE_BREAK_SECONDS` at the earliest.
const PATIENCE: Duration = Duration::from_secs(10);

/// Refuses a file that may change, and so free its blocks, while a read of it hangs.
fn check_fixed(
    immutable: ImmutableBy,
    read_only_fs: bool,
    allow_mutable: bool,
) -> Result<(), Refusal> {
    match immutable {
        ImmutableBy::Broker => Err(Refusal::new(
            sys::EAGAIN,
            "the drive hangs on other reads of the file",
        )),
        ImmutableBy::Nobody if !read_only_fs && !allow_mutable => Err(Refusal::new(
            sys::EOPNOTSUPP,
            "file is not immutable (chattr +i), and --allow-mutable is not set",
        )),
        ImmutableBy::Nobody | ImmutableBy::Administrator => Ok(()),
    }
}

struct Broker {
    allow_mutable: bool,
    device: Device,
    ring: Ring,
    /// Size of the registered dma-buf, which bounds a request. The kernel refuses more than 4 GiB.
    buffer: Option<u64>,
}

impl Broker {
    fn open(path: &str, allow_mutable: bool) -> Result<Self, Refusal> {
        let raw = OpenOptions::new()
            .read(true)
            .custom_flags(sys::O_DIRECT)
            .open(path)
            .map_err(Refusal::call(path))?;
        let meta = raw.metadata().map_err(Refusal::call("fstat device"))?;
        if !meta.file_type().is_block_device() {
            return Err(Refusal::new(
                sys::EINVAL,
                format!("{path} is not a block device"),
            ));
        }
        let ring = Ring::new(raw).map_err(Refusal::call("io_uring setup"))?;
        Ok(Self {
            allow_mutable,
            device: Device::new(meta.rdev())?,
            ring,
            buffer: None,
        })
    }

    fn handle(&mut self, request: Request, fd: OwnedFd) -> Result<(), Refusal> {
        match request.op {
            Op::SetBuffer => self.set_buffer(fd),
            Op::Read => self.read(&request, fd),
        }
    }

    fn set_buffer(&mut self, fd: OwnedFd) -> Result<(), Refusal> {
        // The kernel does not check the fd's mode here, and we are about to write to the buffer.
        if sys::access_mode(&fd).map_err(Refusal::call("F_GETFL"))? != sys::O_RDWR {
            return Err(Refusal::new(sys::EACCES, "dma-buf is not open for writing"));
        }
        self.ring
            .register_dmabuf(&fd)
            .map_err(Refusal::call("register dma-buf"))?;
        self.buffer = None;
        let size = File::from(fd)
            .seek(SeekFrom::End(0))
            .map_err(Refusal::call("dma-buf size"))?;
        self.buffer = Some(size);
        Ok(())
    }

    fn read(&mut self, request: &Request, fd: OwnedFd) -> Result<(), Refusal> {
        let buffer = self
            .buffer
            .ok_or_else(|| Refusal::new(sys::EINVAL, "read before a buffer was set"))?;
        let &Request {
            file_off,
            buf_off,
            len,
            ..
        } = request;
        if len == 0 || (file_off | buf_off | len) % BLOCK != 0 {
            return Err(Refusal::new(sys::EINVAL, "range is not 4 KiB aligned"));
        }
        if buf_off.checked_add(len).is_none_or(|end| end > buffer) {
            return Err(Refusal::new(sys::EINVAL, "range is outside the dma-buf"));
        }

        let file = LeasedFile::open(fd, &self.device)?;
        // Bytes past the end of the file in its last block are not the file's data.
        if file_off.checked_add(len).is_none_or(|end| end > file.size) {
            return Err(Refusal::new(
                sys::EINVAL,
                "range is outside the file's whole blocks",
            ));
        }
        stuck::announce(file.file(), self.ring.device()).map_err(Refusal::call("lock device"))?;
        let result = self.read_announced(&file, file_off, buf_off, len);
        if let Err(e) = stuck::release(file.file(), self.ring.device()) {
            // Exiting starts the cleanup service, which tries again.
            eprintln!("cannot undo the immutable flag: {e}");
            std::process::exit(1);
        }
        result
    }

    fn read_announced(
        &self,
        file: &LeasedFile,
        file_off: u64,
        buf_off: u64,
        len: u64,
    ) -> Result<(), Refusal> {
        // Under the lease: whoever opened the file for writing before it became immutable is gone.
        let immutable = ImmutableBy::of(file.file()).map_err(Refusal::call("immutable flag"))?;
        check_fixed(immutable, file.read_only_fs, self.allow_mutable)?;
        let segments = file.segments(file_off, buf_off, len)?;
        let mut last_error = None;
        self.ring.read_all(
            &segments,
            || file.lease_held(),
            PATIENCE,
            || {
                let error = stuck::protect(file.file()).err().map(|e| e.to_string());
                if error != last_error
                    && let Some(e) = &error
                {
                    eprintln!("cannot make the file immutable, trying on: {e}");
                }
                last_error = error;
            },
        )?;
        if file.segments(file_off, buf_off, len)? != segments {
            return Err(Refusal::new(
                sys::ESTALE,
                "the file's blocks moved during the read",
            ));
        }
        Ok(())
    }
}

fn serve(device: &str, allow_mutable: bool) -> Result<(), Refusal> {
    file::check_lease_break_time()?;
    sys::ignore_lease_signal();
    let mut broker = Broker::open(device, allow_mutable)?;
    let connection = socket::Connection::from_stdin().map_err(Refusal::call("stdin"))?;
    while let Some(message) = connection.receive().map_err(Refusal::call("recvmsg"))? {
        let result = message.and_then(|(request, fd)| broker.handle(request, fd));
        let status = match result {
            Ok(()) => 0,
            Err(refusal) => {
                eprintln!("refused: {} (errno {})", refusal.why, refusal.errno);
                -refusal.errno
            }
        };
        connection.reply(status).map_err(Refusal::call("send"))?;
    }
    Ok(())
}

/// `--cleanup`: after a broker was killed, and when the socket is started (that is, after a reboot).
fn cleanup(path: &str) -> Result<(), Refusal> {
    let device = File::open(path).map_err(Refusal::call(path))?;
    let dev = device.metadata().map_err(Refusal::call("fstat"))?.rdev();
    match stuck::cleanup(&device, dev).map_err(Refusal::call("cleanup"))? {
        true => Ok(()),
        false => Err(Refusal::new(
            sys::EIO,
            "some files are still immutable or have a marker",
        )),
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let result = match args[..] {
        ["--cleanup", device] => cleanup(device),
        ["--allow-mutable", device] => serve(device, true),
        [device] => serve(device, false),
        _ => {
            eprintln!(
                "usage: p2p-broker [--allow-mutable] <block device>   (stdin: a connected SOCK_SEQPACKET socket)"
            );
            eprintln!("       p2p-broker --cleanup <block device>");
            return ExitCode::from(2);
        }
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(refusal) => {
            eprintln!("p2p-broker: {}", refusal.why);
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_files_that_cannot_change_are_read_unless_allowed() {
        use ImmutableBy::{Administrator, Broker, Nobody};
        // immutable by, read-only file system, --allow-mutable: errno
        for (immutable, read_only_fs, allow_mutable, errno) in [
            (Nobody, false, false, Some(sys::EOPNOTSUPP)),
            (Nobody, false, true, None),
            (Nobody, true, false, None),
            (Administrator, false, false, None),
            (Administrator, false, true, None),
            // This one ends as soon as the stuck reads are over.
            (Broker, false, false, Some(sys::EAGAIN)),
            (Broker, false, true, Some(sys::EAGAIN)),
        ] {
            let result = check_fixed(immutable, read_only_fs, allow_mutable);
            assert_eq!(result.err().map(|e| e.errno), errno, "{immutable:?}");
        }
    }
}
