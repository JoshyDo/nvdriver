//! What happens when the drive hangs on reads while a writer waits for the file.
//!
//! The kernel takes a contested lease away after a while (`MIN_LEASE_BREAK_SECONDS`), and a read that the drive
//! already has cannot be cancelled. If the writer then freed the file's blocks, the read could bring in what they hold
//! next. A file that the administrator has made immutable is safe from that, whatever happens to the broker or the
//! journal, so by default only such files are read (`ImmutableBy`), and those of a read-only file system. The rest of
//! this module is for `--allow-mutable`: before the lease goes, the file is made immutable, which has no timeout, until
//! the reads are over.
//!
//! What `--allow-mutable` does not cover: a broker killed, or held up for longer than the kernel waits, while its
//! reads are stuck and before it has set the flag; a drive so stuck that ext4 cannot set the flag either (a truncate
//! needs the same journal); a writer whose open has outwaited the lease and that then swaps the blocks into another
//! file (`EXT4_IOC_MOVE_EXT` checks the flag only on the other file).
//!
//! Not covered either way: an administrator who, while reads are stuck, clears the flag they set and the broker is no
//! longer there to set it again, or makes a read-only file system writable.
//!
//! The flag is on disk and outlives us. Each file we flag therefore has a marker in the state directory, and
//! `cleanup` clears what a killed broker or a reboot left behind. A flag without a marker is the administrator's, or
//! ours if the marker could not be written; the journal then names the inode, and somebody has to clear it. The
//! reverse is not certain: if a broker dies between changing the flag and the marker, and the administrator sets the
//! flag before the cleanup has run, the cleanup clears it. File systems offer nothing to tell the two apart.
//!
//! How `cleanup` knows that a dead broker's reads are over: the broker locks a byte of its open block device, at the
//! file's inode number. Such a lock lasts as long as the open file description. io_uring takes a reference to
//! that for each read (`io_file_get_normal`) and drops it only after the device has completed the read, whether or not
//! the process still exists.

use std::collections::HashSet;
use std::ffi::OsString;
use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::thread;
use std::time::Duration;

use crate::sys::{self, FileHandle};

const IMMUTABLE: u32 = 0x10;

fn state_directory() -> PathBuf {
    std::env::var_os("STATE_DIRECTORY")
        .map_or_else(|| PathBuf::from("/var/lib/p2p-broker"), PathBuf::from)
}

fn markers() -> PathBuf {
    state_directory().join("markers")
}

/// Held while the flag, the marker and the device lock of one file change together. Each file has its own: setting the
/// flag can wait for other I/O on the file, and that must not keep other files unprotected, nor those on another drive.
struct FileLock(#[expect(dead_code, reason = "closing it releases the lock")] File);

impl FileLock {
    fn new(dev: u64, inode: u64) -> io::Result<Self> {
        let locks = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(state_directory().join(format!("lock-{dev:x}")))?;
        sys::lock_byte_exclusive(&locks, inode)?;
        Ok(Self(locks))
    }
}

fn marker_of(file: &File) -> io::Result<PathBuf> {
    let id = FileId {
        fs: sys::mount_of(file)?.fs_id,
        inode: file.metadata()?.ino(),
        handle: FileHandle::of(file)?,
    };
    Ok(markers().join(id.marker_name()))
}

/// Finds a file again without its path.
struct FileId {
    fs: u64,
    inode: u64,
    handle: FileHandle,
}

impl FileId {
    /// The name says it all, so that a marker cannot be half written.
    fn marker_name(&self) -> String {
        let hex: String = self
            .handle
            .bytes()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        let kind = self.handle.kind();
        format!("{:x}-{}-{kind}-{hex}", self.fs, self.inode)
    }

    fn parse(name: &str) -> Option<Self> {
        let mut parts = name.split('-');
        let mut next = || parts.next();
        let (fs, inode, kind, hex) = (next()?, next()?, next()?, next()?);
        let (pairs, []) = hex.as_bytes().as_chunks::<2>() else {
            return None;
        };
        let bytes = pairs
            .iter()
            .map(|pair| u8::from_str_radix(str::from_utf8(pair).ok()?, 16).ok())
            .collect::<Option<Vec<u8>>>()?;
        let id = Self {
            fs: u64::from_str_radix(fs, 16).ok()?,
            inode: inode.parse().ok()?,
            handle: FileHandle::new(kind.parse().ok()?, &bytes)?,
        };
        // Only the one spelling that leads back to the marker.
        (id.marker_name() == name).then_some(id)
    }
}

/// Announces reads of `file` on `device`, before the first is submitted and until `release`. Whoever wants to clear the
/// flag sees them, or has the file's lock already: then this waits until the flag is cleared.
pub(crate) fn announce(file: &File, device: &File) -> io::Result<()> {
    let meta = file.metadata()?;
    let (dev, inode) = (meta.dev(), meta.ino());
    sys::lock_byte(device, inode)?;
    if let Err(e) = FileLock::new(dev, inode) {
        sys::unlock_byte(device, inode)?;
        return Err(e);
    }
    Ok(())
}

/// Who made a file immutable, if it is.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ImmutableBy {
    Nobody,
    /// Until its stuck reads are over. New reads would only prolong that.
    Broker,
    /// No broker clears this one: nobody can open the file for writing, truncate or delete it.
    Administrator,
}

impl ImmutableBy {
    pub(crate) fn of(file: &File) -> io::Result<Self> {
        Ok(if sys::inode_flags(file)? & IMMUTABLE == 0 {
            Self::Nobody
        } else if marker_of(file)?.try_exists()? {
            Self::Broker
        } else {
            Self::Administrator
        })
    }
}

/// Makes `file` immutable until `release`. To be repeated while reads are stuck: the flag may be the administrator's,
/// who can clear it at any time.
pub(crate) fn protect(file: &File) -> io::Result<()> {
    let meta = file.metadata()?;
    let (dev, inode) = (meta.dev(), meta.ino());
    let lock = FileLock::new(dev, inode)?;
    let flags = sys::inode_flags(file)?;
    if flags & IMMUTABLE != 0 {
        return Ok(());
    }
    let marker = marker_of(file)?;
    let marked = fs::create_dir_all(markers()).and_then(|()| File::create(&marker));
    if let Err(e) = sys::set_inode_flags(file, flags | IMMUTABLE) {
        // It may have failed after setting the flag. Then the marker has to stay.
        if marked.is_ok() && sys::inode_flags(file).is_ok_and(|now| now & IMMUTABLE == 0) {
            fs::remove_file(&marker)?;
        }
        return Err(e);
    }
    if let Err(e) = marked {
        // The state directory is full, for example. A file that stays immutable is better than reads of reused blocks.
        eprintln!(
            "the drive hangs and a writer waits: made inode {inode} immutable. It stays so until somebody runs \
             chattr -i, because there is no marker: {}: {e}",
            marker.display()
        );
        return Ok(());
    }
    eprintln!(
        "the drive hangs and a writer waits: made inode {inode} immutable until the reads are over \
         (if it stays so after that: chattr -i, and remove {})",
        marker.display()
    );
    drop(lock);
    // Only now, because it can hang on the same drive and the file must be safe first; and in a thread, because the caller
    // has to see when the reads are over. A power cut before this is done can leave the flag without its marker.
    if let Err(e) = thread::Builder::new().spawn(sync_markers) {
        eprintln!("cannot sync the markers: {e}");
    }
    Ok(())
}

fn sync_markers() {
    for dir in [markers(), state_directory()] {
        if let Err(e) = File::open(&dir).and_then(|dir| dir.sync_all()) {
            eprintln!("cannot sync {}: {e}", dir.display());
        }
    }
}

/// Ends `announce` once the reads on `device` are over, and undoes `protect`, no matter which broker's, unless another
/// one still has reads.
pub(crate) fn release(file: &File, device: &File) -> io::Result<()> {
    let meta = file.metadata()?;
    let (dev, inode) = (meta.dev(), meta.ino());
    sys::unlock_byte(device, inode)?;
    // After the unlock: a broker that leaves the flag to us has seen our lock. By the marker, not the flag: if the
    // administrator has cleared the flag, the marker must go too.
    let marker = marker_of(file)?;
    if !marker.try_exists()? {
        return Ok(());
    }
    let lock = FileLock::new(dev, inode)?;
    if !marker.try_exists()? || sys::byte_is_locked(device, inode)? {
        return Ok(());
    }
    clear(file)?;
    // In a thread, because it can hang and the client waits for its answer. If it fails or the broker exits first, the
    // marker stays for the cleanup. With its own open of the file: a clone would keep the lease, and writers waiting.
    let file = File::open(format!("/proc/self/fd/{}", file.as_raw_fd()))?;
    thread::Builder::new().spawn(move || {
        let _lock = lock;
        if let Err(e) = forget(&file, &marker) {
            eprintln!("cannot remove {} for good: {e}", marker.display());
        }
    })?;
    Ok(())
}

/// Like chattr, this reads all flags and writes them back; the kernel has no call that changes only one.
fn clear(file: &File) -> io::Result<()> {
    sys::set_inode_flags(file, sys::inode_flags(file)? & !IMMUTABLE)?;
    eprintln!(
        "the reads are over: inode {} is no longer immutable",
        file.metadata()?.ino()
    );
    Ok(())
}

/// Removes the marker after `clear`. Without the sync, a power cut could bring back the flag, but not the marker.
fn forget(file: &File, marker: &Path) -> io::Result<()> {
    file.sync_all()?;
    fs::remove_file(marker)?;
    sync_removals()
}

/// Else a power cut brings markers back, and a later cleanup would clear flags that the administrator has set since.
fn sync_removals() -> io::Result<()> {
    match File::open(markers()) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        dir => dir?.sync_all(),
    }
}

/// Clears the flags that brokers left behind, each as soon as the reads of its file are over. `dev` is the device number
/// of the file system on `device`. Returns false if some could not be cleared.
pub(crate) fn cleanup(device: &File, dev: u64) -> io::Result<bool> {
    let mut failed = HashSet::new();
    loop {
        // Read again after each pass: more markers may have come.
        let mut names = marker_names()?;
        names.retain(|name| !failed.contains(name));
        if names.is_empty() {
            // Also if there was nothing to do: whoever removed the last marker may not have got to this.
            sync_removals()?;
            return Ok(failed.is_empty());
        }
        let mut waiting = false;
        for name in names {
            let result = match FileId::parse(&name) {
                Some(id) => cleanup_one(device, dev, &id),
                None => Err(io::Error::from_raw_os_error(sys::EINVAL)),
            };
            match result {
                Ok(done) => waiting |= !done,
                Err(e) => {
                    eprintln!("marker {name}: {e}");
                    failed.insert(name);
                }
            }
        }
        if waiting {
            thread::sleep(Duration::from_secs(1));
        }
    }
}

fn marker_names() -> io::Result<Vec<String>> {
    match fs::read_dir(markers()) {
        Ok(entries) => entries
            .map(|entry| entry.map(|e| e.file_name().to_string_lossy().into_owned()))
            .collect(),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(Vec::new()),
        Err(e) => Err(e),
    }
}

/// Returns false while reads are in flight.
fn cleanup_one(device: &File, dev: u64, id: &FileId) -> io::Result<bool> {
    // The device may have been changed in the configuration: its locks and handles would mean other files.
    let mount = open_mount(dev)?;
    if sys::mount_of(&mount)?.fs_id != id.fs {
        return Err(io::Error::other("from another file system"));
    }
    if sys::byte_is_locked(device, id.inode)? {
        return Ok(false);
    }
    let _lock = FileLock::new(dev, id.inode)?;
    let marker = markers().join(id.marker_name());
    if !marker.try_exists()? {
        return Ok(true);
    }
    if sys::byte_is_locked(device, id.inode)? {
        return Ok(false);
    }
    match id.handle.open(&mount) {
        // One after the other: all files are on one file system, so a sync that hangs would stop the others as well.
        Ok(file) => {
            clear(&file)?;
            forget(&file, &marker)?;
        }
        // Somebody cleared the flag and deleted the file.
        Err(e) if e.raw_os_error() == Some(sys::ESTALE) => fs::remove_file(&marker)?,
        Err(e) => return Err(e),
    }
    Ok(true)
}

/// Opens the root of a writable mount of the file system `dev`.
fn open_mount(dev: u64) -> io::Result<File> {
    let id = format!("{}:{}", sys::major(dev), sys::minor(dev));
    // Bytes: a mount point need not be UTF-8.
    fs::read("/proc/self/mountinfo")?
        .split(|&b| b == b'\n')
        .filter_map(|line| {
            let mut fields = line.split(|&b| b == b' ').skip(2);
            (fields.next()? == id.as_bytes()).then(|| fields.nth(1))?
        })
        .filter_map(|path| File::open(OsString::from_vec(unescape(path))).ok())
        // Something else may be mounted on top.
        .filter(|root| root.metadata().is_ok_and(|m| m.dev() == dev))
        .find(|root| sys::mount_of(root).is_ok_and(|m| !m.read_only))
        .ok_or_else(|| io::Error::other("the file system is not mounted writable"))
}

/// mountinfo writes space, tab, newline and backslash as a backslash and three octal digits.
fn unescape(mut path: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(path.len());
    while let Some((&byte, rest)) = path.split_first() {
        path = rest;
        if byte == b'\\'
            && let Some((&[a @ b'0'..=b'3', b @ b'0'..=b'7', c @ b'0'..=b'7'], rest)) =
                path.split_first_chunk()
        {
            out.push((a - b'0') << 6 | (b - b'0') << 3 | (c - b'0'));
            path = rest;
        } else {
            out.push(byte);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn marker_names_round_trip() {
        let id = FileId {
            fs: u64::MAX,
            inode: 42,
            handle: FileHandle::new(1, &[0, 0xff, 0x10]).unwrap(),
        };
        let name = "ffffffffffffffff-42-1-00ff10";
        assert_eq!(id.marker_name(), name);
        assert_eq!(FileId::parse(name).unwrap().marker_name(), name);
        for bad in [
            "",
            "1-42-1",
            "1-42-1-0",
            "1-42-1-zz",
            "1-x-1-00",
            "z-42-1-00",
            "1-42-1-é0",
            "1-42-1-00-x",
            "1-042-1-00",
            "01-42-1-00",
            "1-42-1-0A",
        ] {
            assert!(FileId::parse(bad).is_none(), "{bad}");
        }
    }

    #[test]
    fn unescapes_mount_points_that_are_not_utf8() {
        assert_eq!(unescape(b"/a\\040b\\134\\011\xff"), b"/a b\\\t\xff");
        assert_eq!(unescape(b"/x\\04"), b"/x\\04");
    }

    #[test]
    fn device_lock_lasts_as_long_as_any_reference() {
        let device = File::open("/proc/self/exe").unwrap();
        let other = File::open("/proc/self/exe").unwrap();
        sys::lock_byte(&device, 7).unwrap();
        let in_flight = device.try_clone().unwrap(); // what a read in flight holds
        drop(device);
        assert!(sys::byte_is_locked(&other, 7).unwrap());
        assert!(!sys::byte_is_locked(&other, 8).unwrap());
        drop(in_flight);
        assert!(!sys::byte_is_locked(&other, 7).unwrap());
    }

    /// Run as root with STATE_DIRECTORY set to an empty directory and TEST_DIR on an ext4 file system.
    #[test]
    #[ignore = "needs root and ext4"]
    fn protects_until_all_brokers_are_done() {
        let dir = PathBuf::from(std::env::var_os("TEST_DIR").unwrap());
        let path = dir.join("p2p-broker-stuck-test");
        fs::write(&path, "data").unwrap();
        let file = File::open(&path).unwrap();
        let dev = file.metadata().unwrap().dev();
        // An already open writer must not get to free blocks either.
        let writer = OpenOptions::new().write(true).open(&path).unwrap();
        let open_device = || File::open("/proc/self/exe").unwrap();
        let immutable = || sys::inode_flags(&file).unwrap() & IMMUTABLE != 0;
        let (a, b) = (open_device(), open_device());

        announce(&file, &a).unwrap();
        protect(&file).unwrap();
        announce(&file, &b).unwrap();
        protect(&file).unwrap();
        assert!(immutable());
        assert_eq!(
            writer.set_len(0).unwrap_err().raw_os_error(),
            Some(sys::EPERM)
        );
        release(&file, &a).unwrap();
        assert!(immutable(), "b still has reads");
        release(&file, &b).unwrap();
        assert!(!immutable());

        // A killed broker with a read in flight: cleanup has to wait for it.
        announce(&file, &a).unwrap();
        protect(&file).unwrap();
        let in_flight = a.try_clone().unwrap();
        drop(a);
        let cleaner = thread::spawn(move || cleanup(&open_device(), dev).unwrap());
        thread::sleep(Duration::from_millis(1500));
        assert!(immutable() && !cleaner.is_finished());
        drop(in_flight);
        assert!(cleaner.join().unwrap());
        assert!(!immutable());

        // A file whose reads go on does not keep another one waiting.
        let other_path = dir.join("p2p-broker-stuck-test-2");
        fs::write(&other_path, "data").unwrap();
        let other = File::open(&other_path).unwrap();
        let (dead, alive) = (open_device(), open_device());
        announce(&other, &dead).unwrap();
        protect(&other).unwrap();
        announce(&file, &alive).unwrap();
        protect(&file).unwrap();
        drop(dead);
        let cleaner = thread::spawn(move || cleanup(&open_device(), dev).unwrap());
        thread::sleep(Duration::from_millis(500));
        assert!(sys::inode_flags(&other).unwrap() & IMMUTABLE == 0 && immutable());
        drop(alive);
        assert!(cleaner.join().unwrap() && !immutable());
        fs::remove_file(&other_path).unwrap();

        // A lock on one file does not stop `protect` of another.
        let _busy = FileLock::new(dev, 1).unwrap();
        announce(&file, &b).unwrap();
        protect(&file).unwrap();
        release(&file, &b).unwrap();

        // A broker that still waits for the file's lock already counts as one with reads in flight.
        let inode = file.metadata().unwrap().ino();
        let busy = FileLock::new(dev, inode).unwrap();
        let (waiter, waiter_file) = (open_device(), file.try_clone().unwrap());
        let (announced_tx, announced) = std::sync::mpsc::channel();
        let waiting = thread::spawn(move || {
            announce(&waiter_file, &waiter).unwrap();
            announced_tx.send(()).unwrap();
            protect(&waiter_file).unwrap();
            waiter
        });
        thread::sleep(Duration::from_millis(300));
        assert!(sys::byte_is_locked(&open_device(), inode).unwrap() && !immutable());
        // Whoever has the lock may be about to clear the flag: no read may start before that is over.
        assert!(announced.try_recv().is_err());
        drop(busy);
        announced.recv().unwrap();
        release(&file, &waiting.join().unwrap()).unwrap();
        assert!(!immutable());

        // What a dead broker left behind is undone by the next request too, which is refused itself.
        protect(&file).unwrap();
        announce(&file, &b).unwrap();
        assert_eq!(ImmutableBy::of(&file).unwrap(), ImmutableBy::Broker);
        release(&file, &b).unwrap();
        assert!(!immutable());

        // If the administrator clears our flag, the marker goes with the reads all the same.
        announce(&file, &b).unwrap();
        protect(&file).unwrap();
        sys::set_inode_flags(&file, sys::inode_flags(&file).unwrap() & !IMMUTABLE).unwrap();
        release(&file, &b).unwrap();
        // The marker goes in the background, under the file's lock.
        drop(FileLock::new(dev, inode).unwrap());
        assert!(marker_names().unwrap().is_empty());

        // A marker of another file system is left alone.
        let foreign = markers().join("1-2-1-00");
        File::create(&foreign).unwrap();
        assert!(!cleanup(&b, dev).unwrap());
        fs::remove_file(&foreign).unwrap();

        // `release` ends the announcement also if nothing was stuck.
        sys::lock_byte(&b, file.metadata().unwrap().ino()).unwrap();
        release(&file, &b).unwrap();
        assert!(!sys::byte_is_locked(&open_device(), file.metadata().unwrap().ino()).unwrap());

        // The administrator's flag stays.
        sys::set_inode_flags(&file, sys::inode_flags(&file).unwrap() | IMMUTABLE).unwrap();
        announce(&file, &b).unwrap();
        protect(&file).unwrap();
        release(&file, &b).unwrap();
        assert!(cleanup(&b, dev).unwrap() && immutable());
        assert_eq!(ImmutableBy::of(&file).unwrap(), ImmutableBy::Administrator);
        // If he clears it while reads are stuck, the next `protect` sets ours.
        announce(&file, &b).unwrap();
        protect(&file).unwrap();
        sys::set_inode_flags(&file, sys::inode_flags(&file).unwrap() & !IMMUTABLE).unwrap();
        protect(&file).unwrap();
        assert_eq!(ImmutableBy::of(&file).unwrap(), ImmutableBy::Broker);
        release(&file, &b).unwrap();
        assert!(!immutable());
        sys::set_inode_flags(&file, sys::inode_flags(&file).unwrap() & !IMMUTABLE).unwrap();
        writer.set_len(0).unwrap();
        drop(writer);

        // Without room for a marker the file is protected all the same, and stays so.
        drop(FileLock::new(dev, inode).unwrap()); // the last marker goes in the background
        fs::remove_dir(markers()).unwrap();
        fs::write(markers(), "in the way").unwrap();
        announce(&file, &b).unwrap();
        protect(&file).unwrap();
        fs::remove_file(markers()).unwrap();
        release(&file, &b).unwrap();
        assert!(cleanup(&b, dev).unwrap() && immutable());
        sys::set_inode_flags(&file, sys::inode_flags(&file).unwrap() & !IMMUTABLE).unwrap();

        // The lease ends with the caller's file, not with the marker.
        let leased = File::open(&path).unwrap();
        sys::set_read_delegation(&leased).unwrap();
        announce(&leased, &b).unwrap();
        protect(&leased).unwrap();
        release(&leased, &b).unwrap();
        drop(leased);
        OpenOptions::new()
            .write(true)
            .custom_flags(sys::O_NONBLOCK)
            .open(&path)
            .unwrap();
        drop(FileLock::new(dev, inode).unwrap());

        // What reads without --allow-mutable rely on: nobody gets to change the file, or even to contest the lease.
        sys::set_inode_flags(&file, sys::inode_flags(&file).unwrap() | IMMUTABLE).unwrap();
        let leased = File::open(&path).unwrap();
        sys::set_read_delegation(&leased).unwrap();
        for result in [
            OpenOptions::new().write(true).open(&path).map(drop),
            OpenOptions::new()
                .read(true)
                .custom_flags(sys::O_TRUNC)
                .open(&path)
                .map(drop),
            fs::remove_file(&path),
        ] {
            assert_eq!(result.unwrap_err().raw_os_error(), Some(sys::EPERM));
        }
        assert!(sys::read_delegation_held(&leased));
        drop(leased);
        sys::set_inode_flags(&file, sys::inode_flags(&file).unwrap() & !IMMUTABLE).unwrap();
        fs::remove_file(&path).unwrap();
    }
}
