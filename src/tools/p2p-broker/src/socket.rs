//! The client protocol: one 32-byte request with one fd per packet, answered by one `i32` (0 or `-errno`).
//! `tools/p2p_broker_client.h` is the other end.

use std::io;
use std::os::fd::{AsFd, OwnedFd};

use crate::{sys, Refusal};

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Op {
    /// The fd is the dma-buf that later reads go to.
    SetBuffer,
    /// The fd is a file; read `[file_off, file_off + len)` of it to `buf_off` in the dma-buf.
    Read,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Request {
    pub(crate) op: Op,
    pub(crate) file_off: u64,
    pub(crate) buf_off: u64,
    pub(crate) len: u64,
}

const REQUEST_SIZE: usize = 32;

impl Request {
    fn parse(bytes: &[u8]) -> Option<Self> {
        let (words, []) = bytes.as_chunks::<8>() else {
            return None;
        };
        let &[op, file_off, buf_off, len] = words else {
            return None;
        };
        Some(Self {
            op: match u64::from_ne_bytes(op) {
                1 => Op::SetBuffer,
                2 => Op::Read,
                _ => return None,
            },
            file_off: u64::from_ne_bytes(file_off),
            buf_off: u64::from_ne_bytes(buf_off),
            len: u64::from_ne_bytes(len),
        })
    }
}

pub(crate) struct Connection(OwnedFd);

impl Connection {
    pub(crate) fn from_stdin() -> io::Result<Self> {
        io::stdin().as_fd().try_clone_to_owned().map(Self)
    }

    /// The next request, or `None` when the client has hung up. The inner error is a malformed packet.
    pub(crate) fn receive(&self) -> io::Result<Option<Result<(Request, OwnedFd), Refusal>>> {
        // One byte more than a request, so a longer packet does not look like one.
        let mut bytes = [0; REQUEST_SIZE + 1];
        let (n, fds) = sys::receive_with_fds(&self.0, &mut bytes)?;
        if n == 0 {
            return Ok(None);
        }
        let request = bytes.get(..n).and_then(Request::parse);
        Ok(Some(match (request, <[OwnedFd; 1]>::try_from(fds)) {
            (Some(request), Ok([fd])) => Ok((request, fd)),
            _ => Err(Refusal::new(sys::EINVAL, "malformed request")),
        }))
    }

    pub(crate) fn reply(&self, status: i32) -> io::Result<()> {
        sys::send(&self.0, &status.to_ne_bytes())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::File;
    use std::os::unix::fs::MetadataExt;

    fn packet(words: [u64; 4]) -> Vec<u8> {
        words.iter().flat_map(|w| w.to_ne_bytes()).collect()
    }

    #[test]
    fn receives_a_request_with_its_fd() {
        let (client, server) = sys::seqpacket_pair().unwrap();
        let server = Connection(server);
        let file = File::open("/proc/self/exe").unwrap();
        sys::send_with_fds(&client, &packet([2, 4096, 8192, 12288]), &[&file]).unwrap();
        let (request, fd) = server.receive().unwrap().unwrap().unwrap();
        assert_eq!(
            request,
            Request {
                op: Op::Read,
                file_off: 4096,
                buf_off: 8192,
                len: 12288
            }
        );
        assert_eq!(
            File::from(fd).metadata().unwrap().ino(),
            file.metadata().unwrap().ino()
        );
        drop(client);
        assert!(server.receive().unwrap().is_none());
    }

    #[test]
    fn refuses_malformed_packets_and_goes_on() {
        let (client, server) = sys::seqpacket_pair().unwrap();
        let server = Connection(server);
        let file = File::open("/proc/self/exe").unwrap();
        let good = packet([1, 0, 0, 0]);
        let long: Vec<u8> = good.iter().copied().chain([0]).collect();
        let many = [&file; 5];
        for (bytes, fds) in [
            (&good, &many[..0]),
            (&good, &many[..2]),
            (&good, &many[..5]),
            (&long, &many[..1]),
            (&vec![1], &many[..1]),
            (&packet([3, 0, 0, 0]), &many[..1]),
        ] {
            sys::send_with_fds(&client, bytes, fds).unwrap();
            assert!(server.receive().unwrap().unwrap().is_err());
        }
        sys::send_with_fds(&client, &good, &many[..1]).unwrap();
        assert!(server.receive().unwrap().unwrap().is_ok());
    }
}
