//! Linux FFI (zero external crates): safe wrappers around the calls std does not have. 64-bit layouts.

use std::ffi::{c_char, c_int, c_long, c_uint, c_ulong, c_void};
use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::ptr;
use std::sync::atomic::AtomicU32;
use std::time::Duration;

#[cfg(test)]
pub(crate) const EPERM: i32 = 1;
const EINTR: i32 = 4;
pub(crate) const EIO: i32 = 5;
pub(crate) const EAGAIN: i32 = 11;
pub(crate) const EACCES: i32 = 13;
#[cfg(test)]
pub(crate) const EFAULT: i32 = 14;
const EBUSY: i32 = 16;
pub(crate) const EXDEV: i32 = 18;
pub(crate) const EINVAL: i32 = 22;
pub(crate) const EROFS: i32 = 30;
#[cfg(test)]
pub(crate) const ENOSYS: i32 = 38;
const ETIME: i32 = 62;
pub(crate) const EOPNOTSUPP: i32 = 95;
pub(crate) const ESTALE: i32 = 116;

pub(crate) const O_RDONLY: c_int = 0;
pub(crate) const O_RDWR: c_int = 2;
const O_ACCMODE: c_int = 3;
pub(crate) const O_NONBLOCK: c_int = 0o4000;
#[cfg(test)]
pub(crate) const O_TRUNC: c_int = 0o1000;
#[cfg(target_arch = "x86_64")]
pub(crate) const O_DIRECT: c_int = 0o40000;
#[cfg(target_arch = "aarch64")]
pub(crate) const O_DIRECT: c_int = 0o200000;
const O_PATH: c_int = 0o10000000;

const F_GETFL: c_int = 3;
const F_GETDELEG: c_int = 1039;
const F_SETDELEG: c_int = 1040;
const F_OFD_GETLK: c_int = 36;
const F_OFD_SETLK: c_int = 37;
const F_OFD_SETLKW: c_int = 38;
const F_RDLCK: c_int = 0;
const F_WRLCK: c_int = 1;
const F_UNLCK: c_int = 2;
const AT_EMPTY_PATH: c_int = 0x1000;
const O_CLOEXEC: c_int = 0o2000000;
const SIGIO: c_int = 29;
const SIG_IGN: usize = 1;

const FS_IOC_GETFLAGS: c_ulong = 0x8008_6601;
const FS_IOC_SETFLAGS: c_ulong = 0x4008_6602;
const FS_IOC_FIEMAP: c_ulong = 0xc020_660b;
const FIEMAP_FLAG_SYNC: u32 = 1;
const FIEMAP_BATCH: usize = 256;

const SOL_SOCKET: c_int = 1;
const SCM_RIGHTS: c_int = 1;
const MSG_NOSIGNAL: c_int = 0x4000;
const MSG_CMSG_CLOEXEC: c_int = 0x4000_0000;

const SYS_IO_URING_SETUP: c_long = 425;
const SYS_IO_URING_ENTER: c_long = 426;
const SYS_IO_URING_REGISTER: c_long = 427;
pub(crate) const IORING_OFF_SQ_RING: i64 = 0;
pub(crate) const IORING_OFF_CQ_RING: i64 = 0x800_0000;
pub(crate) const IORING_OFF_SQES: i64 = 0x1000_0000;
const IORING_OP_READ_FIXED: u8 = 4;
const IORING_ENTER_GETEVENTS: c_uint = 1;
const IORING_ENTER_EXT_ARG: c_uint = 8;
const IORING_REGISTER_BUFFERS2: c_uint = 15;
const IORING_REGISTER_BUFFERS_UPDATE: c_uint = 16;
const IORING_RSRC_REGISTER_SPARSE: u32 = 1;
const IORING_RSRC_UPDATE_EXTENDED: u32 = 2;
const IO_REGBUF_TYPE_DMABUF: u32 = 2;

const PROT_READ_WRITE: c_int = 3;
const MAP_SHARED_POPULATE: c_int = 0x1 | 0x8000;

unsafe extern "C" {
    fn fcntl(fd: c_int, cmd: c_int, ...) -> c_int;
    fn ioctl(fd: c_int, request: c_ulong, ...) -> c_int;
    fn name_to_handle_at(
        dir: c_int,
        path: *const c_char,
        handle: *mut FileHandle,
        mount_id: *mut c_int,
        flags: c_int,
    ) -> c_int;
    fn open_by_handle_at(mount: c_int, handle: *mut FileHandle, flags: c_int) -> c_int;
    fn fstatfs(fd: c_int, buf: *mut StatFs) -> c_int;
    fn signal(signum: c_int, handler: usize) -> usize;
    fn syscall(number: c_long, ...) -> c_long;
    fn mmap(
        addr: *mut c_void,
        len: usize,
        prot: c_int,
        flags: c_int,
        fd: c_int,
        off: i64,
    ) -> *mut c_void;
    fn munmap(addr: *mut c_void, len: usize) -> c_int;
    fn recvmsg(fd: c_int, msg: *mut MsgHdr, flags: c_int) -> isize;
    #[link_name = "send"]
    fn c_send(fd: c_int, buf: *const c_void, len: usize, flags: c_int) -> isize;
}

fn check(result: impl Into<i64>) -> io::Result<i64> {
    match result.into() {
        -1 => Err(io::Error::last_os_error()),
        value => Ok(value),
    }
}

pub(crate) fn is_transient(e: &io::Error) -> bool {
    matches!(e.raw_os_error(), Some(EINTR | EAGAIN | EBUSY | ETIME))
}

pub(crate) fn major(dev: u64) -> u64 {
    ((dev >> 8) & 0xfff) | ((dev >> 32) & 0xffff_f000)
}

pub(crate) fn minor(dev: u64) -> u64 {
    (dev & 0xff) | ((dev >> 12) & 0xffff_ff00)
}

// ---- files ----

/// `O_RDONLY`, `O_WRONLY` or `O_RDWR`. An `O_PATH` fd, which grants no access, is an error.
pub(crate) fn access_mode(fd: &impl AsRawFd) -> io::Result<c_int> {
    // SAFETY: F_GETFL takes no argument.
    let flags = check(unsafe { fcntl(fd.as_raw_fd(), F_GETFL) })? as c_int;
    if flags & O_PATH != 0 {
        return Err(io::Error::from_raw_os_error(EACCES));
    }
    Ok(flags & O_ACCMODE)
}

/// Breaking a delegation sends its holder SIGIO, which would kill us; `read_delegation_held` is polled instead.
pub(crate) fn ignore_lease_signal() {
    // SAFETY: SIG_IGN installs no handler.
    unsafe { signal(SIGIO, SIG_IGN) };
}

/// `struct delegation` of <linux/fcntl.h>
#[repr(C)]
struct Delegation {
    flags: u32,
    kind: u16,
    pad: u16,
}

impl Delegation {
    fn new(kind: c_int) -> Self {
        Self {
            flags: 0,
            kind: kind as u16,
            pad: 0,
        }
    }
}

/// A delegation is a lease that a change of the inode breaks too. A plain read lease lets `O_RDONLY | O_TRUNC` through,
/// which frees the file's blocks.
pub(crate) fn set_read_delegation(fd: &impl AsRawFd) -> io::Result<()> {
    // SAFETY: F_SETDELEG reads a struct delegation.
    check(unsafe { fcntl(fd.as_raw_fd(), F_SETDELEG, &Delegation::new(F_RDLCK)) }).map(drop)
}

#[cfg(test)]
pub(crate) fn drop_delegation(fd: &impl AsRawFd) -> io::Result<()> {
    // SAFETY: F_SETDELEG reads a struct delegation.
    check(unsafe { fcntl(fd.as_raw_fd(), F_SETDELEG, &Delegation::new(F_UNLCK)) }).map(drop)
}

/// F_GETDELEG already reports F_UNLCK while a break is pending.
pub(crate) fn read_delegation_held(fd: &impl AsRawFd) -> bool {
    let mut held = Delegation::new(F_UNLCK);
    // SAFETY: F_GETDELEG fills in a struct delegation.
    let result = unsafe { fcntl(fd.as_raw_fd(), F_GETDELEG, &mut held) };
    result == 0 && c_int::from(held.kind) == F_RDLCK
}

pub(crate) fn inode_flags(fd: &impl AsRawFd) -> io::Result<u32> {
    // The request is declared with a long, but the kernel stores an int.
    let mut flags = 0u32;
    // SAFETY: `flags` is the int the kernel stores to.
    check(unsafe { ioctl(fd.as_raw_fd(), FS_IOC_GETFLAGS, &raw mut flags) })?;
    Ok(flags)
}

/// Setting FS_IMMUTABLE_FL first waits for direct I/O on the file.
pub(crate) fn set_inode_flags(fd: &impl AsRawFd, flags: u32) -> io::Result<()> {
    // SAFETY: the kernel reads an int, as for FS_IOC_GETFLAGS.
    check(unsafe { ioctl(fd.as_raw_fd(), FS_IOC_SETFLAGS, &raw const flags) }).map(drop)
}

#[repr(C)]
#[derive(Default)]
struct StatFs {
    kind: i64,
    block_size: i64,
    counts: [u64; 5],
    id: [u32; 2],
    name_len: i64,
    fragment_size: i64,
    flags: i64,
    spare: [i64; 4],
}

pub(crate) struct Mount {
    /// ext4 derives it from the file system's UUID.
    pub(crate) fs_id: u64,
    /// The mount the file was opened through, or the whole file system, is read-only.
    pub(crate) read_only: bool,
}

pub(crate) fn mount_of(fd: &impl AsRawFd) -> io::Result<Mount> {
    const ST_RDONLY: i64 = 1;
    let mut fs = StatFs::default();
    // SAFETY: `fs` is the kernel's 64-bit struct statfs.
    check(unsafe { fstatfs(fd.as_raw_fd(), &raw mut fs) })?;
    let [low, high] = fs.id.map(u64::from);
    Ok(Mount {
        fs_id: high << 32 | low,
        read_only: fs.flags & ST_RDONLY != 0,
    })
}

#[repr(C)]
struct Flock {
    kind: i16,
    whence: i16,
    start: i64,
    len: i64,
    pid: c_int,
}

/// An open-file-description lock command on the byte at `offset`; returns the type of lock it leaves in `Flock`.
fn byte_lock(fd: &impl AsRawFd, cmd: c_int, kind: c_int, offset: u64) -> io::Result<c_int> {
    let mut lock = Flock {
        kind: kind as i16,
        whence: 0,
        start: offset as i64,
        len: 1,
        pid: 0,
    };
    // SAFETY: `lock` is the kernel's struct flock.
    check(unsafe { fcntl(fd.as_raw_fd(), cmd, &raw mut lock) })?;
    Ok(c_int::from(lock.kind))
}

/// A shared lock that lasts until `unlock_byte` or until nothing refers to the open file description any more.
pub(crate) fn lock_byte(fd: &impl AsRawFd, offset: u64) -> io::Result<()> {
    byte_lock(fd, F_OFD_SETLK, F_RDLCK, offset).map(drop)
}

/// Waits for the lock, which lasts until `fd` is closed.
pub(crate) fn lock_byte_exclusive(fd: &impl AsRawFd, offset: u64) -> io::Result<()> {
    byte_lock(fd, F_OFD_SETLKW, F_WRLCK, offset).map(drop)
}

pub(crate) fn unlock_byte(fd: &impl AsRawFd, offset: u64) -> io::Result<()> {
    byte_lock(fd, F_OFD_SETLK, F_UNLCK, offset).map(drop)
}

/// Whether another open file description has the byte locked.
pub(crate) fn byte_is_locked(fd: &impl AsRawFd, offset: u64) -> io::Result<bool> {
    byte_lock(fd, F_OFD_GETLK, F_WRLCK, offset).map(|kind| kind != F_UNLCK)
}

const MAX_HANDLE: usize = 64;

/// The kernel's `struct file_handle`: names a file within its file system, whatever its path.
#[repr(C)]
pub(crate) struct FileHandle {
    len: u32,
    kind: c_int,
    bytes: [u8; MAX_HANDLE],
}

impl FileHandle {
    pub(crate) fn new(kind: c_int, bytes: &[u8]) -> Option<Self> {
        let mut handle = Self {
            len: bytes.len() as u32,
            kind,
            bytes: [0; MAX_HANDLE],
        };
        handle.bytes.get_mut(..bytes.len())?.copy_from_slice(bytes);
        Some(handle)
    }

    pub(crate) fn of(fd: &impl AsRawFd) -> io::Result<Self> {
        let mut handle = Self {
            len: MAX_HANDLE as u32,
            kind: 0,
            bytes: [0; MAX_HANDLE],
        };
        let mut mount_id = 0;
        // SAFETY: `handle` has room for the `len` bytes it announces.
        check(unsafe {
            name_to_handle_at(
                fd.as_raw_fd(),
                c"".as_ptr(),
                &raw mut handle,
                &raw mut mount_id,
                AT_EMPTY_PATH,
            )
        })?;
        Ok(handle)
    }

    pub(crate) fn kind(&self) -> c_int {
        self.kind
    }

    pub(crate) fn bytes(&self) -> &[u8] {
        self.bytes.get(..self.len as usize).unwrap_or(&self.bytes)
    }

    /// Opens the file for reading through `mount`, any open file of its file system.
    pub(crate) fn open(&self, mount: &impl AsRawFd) -> io::Result<File> {
        // SAFETY: the kernel only reads the handle.
        let fd = check(unsafe {
            open_by_handle_at(
                mount.as_raw_fd(),
                ptr::from_ref(self).cast_mut(),
                O_RDONLY | O_CLOEXEC,
            )
        })?;
        // SAFETY: a new fd that is ours.
        Ok(unsafe { File::from_raw_fd(fd as RawFd) })
    }
}

#[repr(C)]
#[derive(Debug, Default, Clone, Copy)]
pub(crate) struct FiemapExtent {
    pub(crate) logical: u64,
    pub(crate) physical: u64,
    pub(crate) length: u64,
    pub(crate) reserved64: [u64; 2],
    pub(crate) flags: u32,
    pub(crate) reserved: [u32; 3],
}

#[repr(C)]
struct Fiemap {
    start: u64,
    length: u64,
    flags: u32,
    mapped_extents: u32,
    extent_count: u32,
    reserved: u32,
    extents: [FiemapExtent; FIEMAP_BATCH],
}

/// The first extents of `[start, start + length)`, after writing back dirty pages.
pub(crate) fn fiemap(fd: &impl AsRawFd, start: u64, length: u64) -> io::Result<Vec<FiemapExtent>> {
    let mut map = Fiemap {
        start,
        length,
        flags: FIEMAP_FLAG_SYNC,
        mapped_extents: 0,
        extent_count: FIEMAP_BATCH as u32,
        reserved: 0,
        extents: [FiemapExtent::default(); FIEMAP_BATCH],
    };
    // SAFETY: `map` has room for the `extent_count` extents it announces.
    check(unsafe { ioctl(fd.as_raw_fd(), FS_IOC_FIEMAP, &raw mut map) })?;
    Ok(map
        .extents
        .iter()
        .take(map.mapped_extents as usize)
        .copied()
        .collect())
}

// ---- socket ----

#[repr(C)]
struct IoVec {
    base: *mut c_void,
    len: usize,
}

#[repr(C)]
struct MsgHdr {
    name: *mut c_void,
    name_len: u32,
    iov: *mut IoVec,
    iov_len: usize,
    control: *mut c_void,
    control_len: usize,
    flags: c_int,
}

/// Room for one SCM_RIGHTS message. The kernel closes what does not fit.
#[repr(C)]
struct Control {
    len: usize,
    level: c_int,
    kind: c_int,
    fds: [RawFd; 4],
}

const CONTROL_HEADER: usize = size_of::<Control>() - size_of::<[RawFd; 4]>();

/// Receives one packet; returns its length (cut to `bytes`) and the fds that came with it.
pub(crate) fn receive_with_fds(
    socket: &impl AsRawFd,
    bytes: &mut [u8],
) -> io::Result<(usize, Vec<OwnedFd>)> {
    let mut iov = IoVec {
        base: bytes.as_mut_ptr().cast(),
        len: bytes.len(),
    };
    let mut control = Control {
        len: 0,
        level: 0,
        kind: 0,
        fds: [-1; 4],
    };
    let mut msg = MsgHdr {
        name: ptr::null_mut(),
        name_len: 0,
        iov: &raw mut iov,
        iov_len: 1,
        control: (&raw mut control).cast(),
        control_len: size_of::<Control>(),
        flags: 0,
    };
    let n = loop {
        // SAFETY: `msg` points at `iov`, `bytes` and `control`, all alive and of the stated lengths.
        match check(unsafe { recvmsg(socket.as_raw_fd(), &raw mut msg, MSG_CMSG_CLOEXEC) } as i64) {
            Err(e) if e.raw_os_error() == Some(EINTR) => {}
            result => break result?,
        }
    };
    let is_rights = msg.control_len >= CONTROL_HEADER
        && (control.level, control.kind) == (SOL_SOCKET, SCM_RIGHTS);
    let count = if is_rights {
        control.len.saturating_sub(CONTROL_HEADER) / size_of::<RawFd>()
    } else {
        0
    };
    let fds = control
        .fds
        .iter()
        .take(count)
        // SAFETY: the kernel has just installed these fds for us; nobody else owns them.
        .map(|&fd| unsafe { OwnedFd::from_raw_fd(fd) })
        .collect();
    Ok((n as usize, fds))
}

pub(crate) fn send(socket: &impl AsRawFd, bytes: &[u8]) -> io::Result<()> {
    // SAFETY: `bytes` is readable for its length.
    let sent = unsafe {
        c_send(
            socket.as_raw_fd(),
            bytes.as_ptr().cast(),
            bytes.len(),
            MSG_NOSIGNAL,
        )
    };
    check(sent as i64).map(drop)
}

#[cfg(test)]
pub(crate) fn seqpacket_pair() -> io::Result<(OwnedFd, OwnedFd)> {
    unsafe extern "C" {
        fn socketpair(domain: c_int, kind: c_int, protocol: c_int, fds: *mut RawFd) -> c_int;
    }
    let mut fds = [-1; 2];
    // SAFETY: AF_UNIX, SOCK_SEQPACKET; `fds` has room for two.
    check(unsafe { socketpair(1, 5, 0, fds.as_mut_ptr()) })?;
    // SAFETY: both fds are new and ours.
    Ok(unsafe { (OwnedFd::from_raw_fd(fds[0]), OwnedFd::from_raw_fd(fds[1])) })
}

#[cfg(test)]
pub(crate) fn send_with_fds(socket: &impl AsRawFd, bytes: &[u8], fds: &[&File]) -> io::Result<()> {
    unsafe extern "C" {
        fn sendmsg(fd: c_int, msg: *const MsgHdr, flags: c_int) -> isize;
    }
    #[repr(C)]
    struct Big {
        len: usize,
        level: c_int,
        kind: c_int,
        fds: [RawFd; 8],
    }
    let mut control = Big {
        len: CONTROL_HEADER + fds.len() * size_of::<RawFd>(),
        level: SOL_SOCKET,
        kind: SCM_RIGHTS,
        fds: [-1; 8],
    };
    for (slot, fd) in control.fds.iter_mut().zip(fds) {
        *slot = fd.as_raw_fd();
    }
    let mut iov = IoVec {
        base: bytes.as_ptr().cast_mut().cast(),
        len: bytes.len(),
    };
    let msg = MsgHdr {
        name: ptr::null_mut(),
        name_len: 0,
        iov: &raw mut iov,
        iov_len: 1,
        control: (&raw mut control).cast(),
        control_len: if fds.is_empty() {
            0
        } else {
            control.len.next_multiple_of(8)
        },
        flags: 0,
    };
    // SAFETY: `msg` points at live buffers of the stated lengths.
    check(unsafe { sendmsg(socket.as_raw_fd(), &raw const msg, 0) } as i64).map(drop)
}

// ---- io_uring ----

#[repr(C)]
#[derive(Default)]
pub(crate) struct SqOffsets {
    head: u32,
    pub(crate) tail: u32,
    ring_mask: u32,
    ring_entries: u32,
    flags: u32,
    dropped: u32,
    pub(crate) array: u32,
    resv1: u32,
    user_addr: u64,
}

#[repr(C)]
#[derive(Default)]
pub(crate) struct CqOffsets {
    pub(crate) head: u32,
    pub(crate) tail: u32,
    ring_mask: u32,
    ring_entries: u32,
    overflow: u32,
    pub(crate) cqes: u32,
    flags: u32,
    resv1: u32,
    user_addr: u64,
}

#[repr(C)]
#[derive(Default)]
pub(crate) struct UringParams {
    pub(crate) sq_entries: u32,
    pub(crate) cq_entries: u32,
    flags: u32,
    sq_thread_cpu: u32,
    sq_thread_idle: u32,
    features: u32,
    wq_fd: u32,
    resv: [u32; 3],
    pub(crate) sq_off: SqOffsets,
    pub(crate) cq_off: CqOffsets,
}

#[repr(C)]
#[derive(Default)]
pub(crate) struct Sqe {
    opcode: u8,
    flags: u8,
    ioprio: u16,
    fd: i32,
    off: u64,
    addr: u64,
    len: u32,
    rw_flags: u32,
    user_data: u64,
    buf_index: u16,
    personality: u16,
    splice_fd_in: i32,
    addr3: u64,
    pad: u64,
}

impl Sqe {
    /// A read into registered buffer 0.
    pub(crate) fn read_fixed(
        fd: &impl AsRawFd,
        off: u64,
        addr: u64,
        len: u32,
        user_data: u64,
    ) -> Self {
        Self {
            opcode: IORING_OP_READ_FIXED,
            fd: fd.as_raw_fd(),
            off,
            addr,
            len,
            user_data,
            ..Self::default()
        }
    }
}

#[repr(C)]
#[derive(Clone, Copy)]
pub(crate) struct Cqe {
    pub(crate) user_data: u64,
    pub(crate) res: i32,
    flags: u32,
}

#[repr(C)]
#[derive(Default)]
struct RsrcRegister {
    nr: u32,
    flags: u32,
    resv2: u64,
    data: u64,
    tags: u64,
}

#[repr(C)]
#[derive(Default)]
struct RsrcUpdate2 {
    offset: u32,
    flags: u32,
    data: u64,
    tags: u64,
    nr: u32,
    resv2: u32,
}

#[repr(C)]
#[derive(Default)]
struct RegbufDesc {
    kind: u32,
    flags: u32,
    size: u64,
    uaddr: u64,
    dmabuf_fd: i32,
    target_fd: i32,
    resv: [u64; 6],
}

const _: () = {
    assert!(size_of::<FiemapExtent>() == 56);
    assert!(size_of::<MsgHdr>() == 56 && CONTROL_HEADER == 16);
    assert!(size_of::<UringParams>() == 120);
    assert!(size_of::<Sqe>() == 64 && size_of::<Cqe>() == 16);
    assert!(size_of::<RsrcRegister>() == 32 && size_of::<RsrcUpdate2>() == 32);
    assert!(size_of::<RegbufDesc>() == 80);
    assert!(size_of::<GeteventsArg>() == 24 && size_of::<Flock>() == 32);
    assert!(size_of::<StatFs>() == 120);
};

pub(crate) fn uring_setup(entries: u32, params: &mut UringParams) -> io::Result<OwnedFd> {
    // SAFETY: `params` is the kernel's io_uring_params.
    let fd = check(unsafe { syscall(SYS_IO_URING_SETUP, entries, ptr::from_mut(params)) })?;
    // SAFETY: a new fd that is ours.
    Ok(unsafe { OwnedFd::from_raw_fd(fd as RawFd) })
}

#[repr(C)]
struct GeteventsArg {
    sigmask: u64,
    sigmask_size: u32,
    min_wait_usec: u32,
    timeout: u64,
}

/// Submits `submit` queued entries and waits up to `timeout` for a completion; returns how many it submitted. A
/// timeout with nothing submitted is a transient error.
pub(crate) fn uring_enter(ring: &OwnedFd, submit: u32, timeout: Duration) -> io::Result<u32> {
    let time = [timeout.as_secs(), u64::from(timeout.subsec_nanos())]; // struct __kernel_timespec
    let arg = GeteventsArg {
        sigmask: 0,
        sigmask_size: 0,
        min_wait_usec: 0,
        timeout: time.as_ptr().expose_provenance() as u64,
    };
    // SAFETY: `arg` is the kernel's io_uring_getevents_arg and points at a live timespec.
    check(unsafe {
        syscall(
            SYS_IO_URING_ENTER,
            ring.as_raw_fd(),
            submit,
            1u32,
            IORING_ENTER_GETEVENTS | IORING_ENTER_EXT_ARG,
            &raw const arg,
            size_of::<GeteventsArg>(),
        )
    })
    .map(|n| n as u32)
}

fn uring_register<T>(ring: &OwnedFd, op: c_uint, arg: &T) -> io::Result<i64> {
    // SAFETY: both ops used here take a struct of `size_of::<T>()` bytes, which the kernel only reads.
    check(unsafe {
        syscall(
            SYS_IO_URING_REGISTER,
            ring.as_raw_fd(),
            op,
            ptr::from_ref(arg),
            size_of::<T>() as c_uint,
        )
    })
}

/// Creates the buffer table with one empty slot.
pub(crate) fn uring_register_empty_buffer(ring: &OwnedFd) -> io::Result<()> {
    let table = RsrcRegister {
        nr: 1,
        flags: IORING_RSRC_REGISTER_SPARSE,
        ..RsrcRegister::default()
    };
    uring_register(ring, IORING_REGISTER_BUFFERS2, &table).map(drop)
}

/// Puts `dmabuf` into slot 0, for I/O on `target`.
pub(crate) fn uring_register_dmabuf(
    ring: &OwnedFd,
    dmabuf: &impl AsRawFd,
    target: &impl AsRawFd,
) -> io::Result<()> {
    let desc = RegbufDesc {
        kind: IO_REGBUF_TYPE_DMABUF,
        dmabuf_fd: dmabuf.as_raw_fd(),
        target_fd: target.as_raw_fd(),
        ..RegbufDesc::default()
    };
    let update = RsrcUpdate2 {
        flags: IORING_RSRC_UPDATE_EXTENDED,
        data: (&raw const desc).expose_provenance() as u64,
        nr: 1,
        ..RsrcUpdate2::default()
    };
    match uring_register(ring, IORING_REGISTER_BUFFERS_UPDATE, &update)? {
        1 => Ok(()),
        _ => Err(io::Error::from_raw_os_error(EIO)),
    }
}

/// Puts ordinary memory into slot 0. `buffer` must outlive the reads into it.
#[cfg(test)]
pub(crate) fn uring_register_memory(ring: &OwnedFd, buffer: &[u8]) -> io::Result<()> {
    let iov = [buffer.as_ptr().expose_provenance(), buffer.len()];
    let update = RsrcUpdate2 {
        data: iov.as_ptr().expose_provenance() as u64,
        nr: 1,
        ..RsrcUpdate2::default()
    };
    uring_register(ring, IORING_REGISTER_BUFFERS_UPDATE, &update).map(drop)
}

/// A shared mapping of one of the ring's areas.
pub(crate) struct Mapping {
    base: *mut u8,
    len: usize,
}

impl Mapping {
    pub(crate) fn new(ring: &OwnedFd, offset: i64, len: usize) -> io::Result<Self> {
        // SAFETY: a new mapping at an address the kernel picks.
        let base = unsafe {
            mmap(
                ptr::null_mut(),
                len,
                PROT_READ_WRITE,
                MAP_SHARED_POPULATE,
                ring.as_raw_fd(),
                offset,
            )
        };
        if base.addr() == usize::MAX {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            base: base.cast(),
            len,
        })
    }

    fn at<T>(&self, offset: usize) -> *mut T {
        assert!(
            offset
                .checked_add(size_of::<T>())
                .is_some_and(|end| end <= self.len)
                && offset.is_multiple_of(align_of::<T>())
        );
        // SAFETY: in bounds, checked above.
        unsafe { self.base.add(offset).cast() }
    }

    pub(crate) fn atomic(&self, offset: usize) -> &AtomicU32 {
        // SAFETY: in bounds and aligned (`at`); the kernel accesses these words atomically too.
        unsafe { AtomicU32::from_ptr(self.at(offset)) }
    }

    pub(crate) fn write(&self, offset: usize, sqe: Sqe) {
        // SAFETY: in bounds and aligned; the kernel does not read an entry before the tail passes it.
        unsafe { self.at::<Sqe>(offset).write(sqe) }
    }

    pub(crate) fn read(&self, offset: usize) -> Cqe {
        // SAFETY: in bounds and aligned; the kernel does not reuse an entry before the head passes it.
        unsafe { self.at::<Cqe>(offset).read() }
    }
}

impl Drop for Mapping {
    fn drop(&mut self) {
        // SAFETY: the mapping made in `new`; no reference into it outlives `self`.
        unsafe { munmap(self.base.cast(), self.len) };
    }
}
