//! The client's file: whether it may be read from the device, the lease on it, and where its blocks are.

use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::thread;
use std::time::Duration;

use crate::extents::{self, Segment};
use crate::{sys, Refusal};

/// Encrypted, verity (reading the device skips its check), data journalled (the newest data may still be in the
/// journal) and inline-data inodes, `FS_*_FL`. ext4 reports encrypted files' extents without any flag.
const UNREADABLE_INODE_FLAGS: u32 = 0x800 | 0x10_0000 | 0x4000 | 0x1000_0000;

/// A writer that breaks the lease waits this long at most, then the kernel drops the lease under us. By then the reads
/// in flight must have landed, or `stuck::protect` must have made the file immutable.
const MIN_LEASE_BREAK_SECONDS: u64 = 45;

pub(crate) fn check_lease_break_time() -> Result<(), Refusal> {
    let path = "/proc/sys/fs/lease-break-time";
    let text = fs::read_to_string(path).map_err(Refusal::call(path))?;
    match text.trim().parse::<u64>() {
        Ok(seconds) if seconds >= MIN_LEASE_BREAK_SECONDS => Ok(()),
        _ => Err(Refusal::new(
            sys::EINVAL,
            format!(
                "{path} is {}, need at least {MIN_LEASE_BREAK_SECONDS}",
                text.trim()
            ),
        )),
    }
}

/// The served block device, as files on it name it.
pub(crate) struct Device {
    dev: u64,
    /// `/proc/fs/ext4/<name>/options`
    ext4_options: String,
}

impl Device {
    pub(crate) fn new(dev: u64) -> Result<Self, Refusal> {
        let link = format!("/sys/dev/block/{}:{}", sys::major(dev), sys::minor(dev));
        let target = fs::read_link(&link).map_err(Refusal::call(&link))?;
        let name = target
            .file_name()
            .and_then(|n| n.to_str())
            .ok_or_else(|| Refusal::new(sys::EINVAL, format!("{link} names no device")))?;
        Ok(Self {
            dev,
            ext4_options: format!("/proc/fs/ext4/{name}/options"),
        })
    }

    /// Only ext4 in ordered mode: there, FIEMAP offsets are offsets in this device, and a mapped, written extent
    /// holds the file's data. (XFS realtime files, for one, name another device's offsets.)
    /// Returns whether the whole file system is read-only.
    fn check_file_system(&self) -> Result<bool, Refusal> {
        let options =
            fs::read_to_string(&self.ext4_options).map_err(Refusal::call(&self.ext4_options))?;
        let has = |option| options.lines().any(|o| o == option);
        if has("data=ordered") {
            Ok(has("ro"))
        } else {
            Err(Refusal::new(
                sys::EOPNOTSUPP,
                "ext4 is not mounted data=ordered",
            ))
        }
    }
}

/// The file, reopened, with a read lease (a delegation, see `sys::set_read_delegation`) that ends when this is dropped.
#[derive(Debug)]
pub(crate) struct LeasedFile {
    file: File,
    pub(crate) size: u64,
    /// The whole file system is, so nothing on it can be written or freed.
    pub(crate) read_only_fs: bool,
}

impl LeasedFile {
    pub(crate) fn open(client: OwnedFd, device: &Device) -> Result<Self, Refusal> {
        // Before anything that could block or have side effects: is it a file of the served file system?
        let client = File::from(client);
        let meta = client.metadata().map_err(Refusal::call("fstat"))?;
        if !meta.is_file() || meta.dev() != device.dev {
            return Err(Refusal::new(
                sys::EXDEV,
                "not a regular file on the served device",
            ));
        }
        let read_only_fs = device.check_file_system()?;
        // `stuck::protect` cannot work through a read-only mount, while a writer may use another one. If the whole file
        // system is read-only there is no writer.
        let mount = sys::mount_of(&client).map_err(Refusal::call("fstatfs"))?;
        if mount.read_only && !read_only_fs {
            return Err(Refusal::new(sys::EROFS, "file is on a read-only mount"));
        }
        Ok(Self {
            read_only_fs,
            ..Self::lease(&client)?
        })
    }

    fn lease(client: &File) -> Result<Self, Refusal> {
        // Our reopen below runs with our rights, and FIEMAP checks no mode, so check what the client's open got.
        let mode = sys::access_mode(client).map_err(Refusal::call("F_GETFL"))?;
        if mode != sys::O_RDONLY && mode != sys::O_RDWR {
            return Err(Refusal::new(sys::EACCES, "file is not open for reading"));
        }
        // O_NONBLOCK: do not wait for a write lease the client may hold.
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(sys::O_NONBLOCK)
            .open(format!("/proc/self/fd/{}", client.as_raw_fd()))
            .map_err(Refusal::call("reopen file"))?;
        take_lease(&file).map_err(Refusal::call("read lease (is the file open for writing?)"))?;
        let flags = sys::inode_flags(&file).map_err(Refusal::call("FS_IOC_GETFLAGS"))?;
        if flags & UNREADABLE_INODE_FLAGS != 0 {
            return Err(Refusal::new(
                sys::EOPNOTSUPP,
                format!("inode flags {flags:#x}"),
            ));
        }
        let size = file.metadata().map_err(Refusal::call("fstat"))?.len();
        Ok(Self {
            file,
            size,
            read_only_fs: false,
        })
    }

    pub(crate) fn file(&self) -> &File {
        &self.file
    }

    /// False once a writer or truncate waits for the lease. It cannot come back.
    pub(crate) fn lease_held(&self) -> bool {
        sys::read_delegation_held(&self.file)
    }

    /// The reads that bring `[file_off, file_off + len)` to `buf_off`.
    pub(crate) fn segments(
        &self,
        file_off: u64,
        buf_off: u64,
        len: u64,
    ) -> Result<Vec<Segment>, Refusal> {
        let end = file_off + len;
        let mut segments = Vec::new();
        let mut pos = file_off;
        while pos < end {
            let extents =
                sys::fiemap(&self.file, pos, end - pos).map_err(Refusal::call("FIEMAP"))?;
            if extents.is_empty() {
                return Err(Refusal::new(sys::EOPNOTSUPP, format!("hole at {pos}")));
            }
            for extent in &extents {
                if pos == end {
                    break;
                }
                pos = extents::push(&mut segments, extent, pos, end, buf_off + (pos - file_off))
                    .map_err(|why| Refusal::new(sys::EOPNOTSUPP, why))?;
            }
        }
        if !self.lease_held() {
            return Err(Refusal::new(sys::EAGAIN, "a writer wants the file"));
        }
        Ok(segments)
    }
}

/// EAGAIN means a writer has the file open, or somebody holds the inode's lock right now, such as another broker in
/// FIEMAP. The second is over in a moment.
fn take_lease(file: &File) -> io::Result<()> {
    for _ in 0..20 {
        match sys::set_read_delegation(file) {
            Err(e) if e.raw_os_error() == Some(sys::EAGAIN) => {
                thread::sleep(Duration::from_millis(1));
            }
            result => return result,
        }
    }
    sys::set_read_delegation(file)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    /// A file of ours (a lease needs the owner or CAP_LEASE), removed at the end of the test.
    struct TempFile(PathBuf);

    impl TempFile {
        fn new(name: &str) -> Self {
            let path =
                std::env::temp_dir().join(format!("p2p-broker-{}-{name}", std::process::id()));
            fs::write(&path, vec![7u8; 8192]).unwrap();
            Self(path)
        }
    }

    impl Drop for TempFile {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.0);
        }
    }

    fn try_write(path: &PathBuf) -> io::Result<File> {
        OpenOptions::new()
            .write(true)
            .custom_flags(sys::O_NONBLOCK)
            .open(path)
    }

    #[test]
    fn client_cannot_drop_the_lease_and_a_writer_breaks_it() {
        sys::ignore_lease_signal();
        let temp = TempFile::new("lease");
        let client = File::open(&temp.0).unwrap();
        let leased = LeasedFile::lease(&client).unwrap();
        assert_eq!(leased.size, 8192);
        assert!(sys::drop_delegation(&client).is_err());
        assert!(leased.lease_held());

        assert_eq!(
            try_write(&temp.0).unwrap_err().raw_os_error(),
            Some(sys::EAGAIN)
        );
        assert!(!leased.lease_held());
        drop(leased);
        try_write(&temp.0).unwrap();
    }

    /// It is not an open for writing, but frees the blocks.
    #[test]
    fn read_only_open_with_truncate_breaks_the_lease() {
        sys::ignore_lease_signal();
        let temp = TempFile::new("truncate");
        let leased = LeasedFile::lease(&File::open(&temp.0).unwrap()).unwrap();
        let truncated = OpenOptions::new()
            .read(true)
            .custom_flags(sys::O_TRUNC)
            .open(&temp.0);
        assert_eq!(truncated.unwrap_err().raw_os_error(), Some(sys::EAGAIN));
        assert!(!leased.lease_held());
        assert_eq!(fs::metadata(&temp.0).unwrap().len(), 8192);
    }

    #[test]
    fn refuses_files_open_for_writing_or_not_readable() {
        let temp = TempFile::new("modes");
        let write_only = try_write(&temp.0).unwrap();
        assert_eq!(
            LeasedFile::lease(&write_only).unwrap_err().errno,
            sys::EACCES
        );
        let reader = File::open(&temp.0).unwrap();
        assert_eq!(LeasedFile::lease(&reader).unwrap_err().errno, sys::EAGAIN);
    }

    #[test]
    fn refuses_files_of_another_file_system() {
        let temp = TempFile::new("dev");
        let device = Device {
            dev: u64::MAX,
            ext4_options: String::new(),
        };
        let fd = File::open(&temp.0).unwrap().into();
        assert_eq!(LeasedFile::open(fd, &device).unwrap_err().errno, sys::EXDEV);
    }

    /// Run as root with TEST_RO_FS a file on an ext4 that is mounted read-only, and TEST_RO_MOUNT a file on a read-only
    /// bind mount of a writable ext4.
    #[test]
    #[ignore = "needs root and mounts"]
    fn accepts_a_read_only_file_system_but_not_a_read_only_mount() {
        let open = |name| {
            let file = File::open(std::env::var_os(name).unwrap()).unwrap();
            let device = Device::new(file.metadata().unwrap().dev())?;
            LeasedFile::open(file.into(), &device).map(|leased| leased.read_only_fs)
        };
        assert!(open("TEST_RO_FS").unwrap());
        assert_eq!(open("TEST_RO_MOUNT").unwrap_err().errno, sys::EROFS);
    }
}
