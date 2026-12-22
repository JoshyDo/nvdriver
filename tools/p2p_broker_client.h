// SPDX-License-Identifier: MIT
/*
 * Client side of p2p-broker (src/tools/p2p-broker): reads of a file from NVMe straight into video memory, without
 * root. One connection has one target buffer; use one connection per dma-buf (at most 4 GiB each).
 * A connection carries one call at a time: replies are not tagged, so threads must not share one without a lock.
 *
 *   int sock = p2p_broker_connect("/run/p2p-broker.sock");
 *   p2p_broker_set_buffer(sock, dmabuf_fd);                       // e.g. from nv_rs_export_dmabuf()
 *   p2p_broker_read(sock, file_fd, file_off, buf_off, len);       // blocks until the data is in video memory
 *
 * p2p_broker_connect() returns a socket or -errno, the other calls 0 or -errno. After an error the target range is
 * undefined; read it the normal way (through system memory). Errors are expected: the file may be sparse, encrypted,
 * on another drive or a read-only mount of a writable file system, or open for writing.
 *
 * -EPIPE is different: the connection is lost and with it the answer. The drive may still be writing to the target
 * range, so do not put anything else there. Close the socket and use new video memory.
 *
 * Offsets and length are multiples of 4096 and the range lies inside the file, so the caller reads a file's last
 * partial block itself.
 */
#ifndef P2P_BROKER_CLIENT_H
#define P2P_BROKER_CLIENT_H

#include <errno.h>
#include <stdint.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

enum { P2P_BROKER_SET_BUFFER = 1, P2P_BROKER_READ = 2 };

struct p2p_broker_request {
    uint64_t op;
    uint64_t file_off, buf_off, len; /* P2P_BROKER_READ only */
};

static inline int p2p_broker_connect(const char *path)
{
    struct sockaddr_un addr;
    int sock, err;

    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(path) >= sizeof(addr.sun_path))
        return -ENAMETOOLONG;
    strcpy(addr.sun_path, path);
    sock = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    if (sock < 0)
        return -errno;
    if (connect(sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        err = errno;
        close(sock);
        return -err;
    }
    return sock;
}

static inline int p2p_broker_call(int sock, const struct p2p_broker_request *req, int fd)
{
    union {
        struct cmsghdr align;
        char buf[CMSG_SPACE(sizeof(int))];
    } control;
    struct iovec iov;
    struct msghdr msg;
    struct cmsghdr *cmsg;
    int32_t status;
    ssize_t n;

    memset(&control, 0, sizeof(control));
    memset(&msg, 0, sizeof(msg));
    iov.iov_base = (void *)req;
    iov.iov_len = sizeof(*req);
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = control.buf;
    msg.msg_controllen = sizeof(control.buf);
    cmsg = CMSG_FIRSTHDR(&msg);
    cmsg->cmsg_level = SOL_SOCKET;
    cmsg->cmsg_type = SCM_RIGHTS;
    cmsg->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(cmsg), &fd, sizeof(int));

    do
        n = sendmsg(sock, &msg, MSG_NOSIGNAL);
    while (n < 0 && errno == EINTR);
    if (n < 0)
        return -errno;
    do
        n = recv(sock, &status, sizeof(status), 0);
    while (n < 0 && errno == EINTR);
    if (n == (ssize_t)sizeof(status))
        return status;
    shutdown(sock, SHUT_RDWR); /* a late reply must not answer the next call */
    return -EPIPE;
}

static inline int p2p_broker_set_buffer(int sock, int dmabuf_fd)
{
    struct p2p_broker_request req = { P2P_BROKER_SET_BUFFER, 0, 0, 0 };

    return p2p_broker_call(sock, &req, dmabuf_fd);
}

static inline int p2p_broker_read(int sock, int file_fd, uint64_t file_off, uint64_t buf_off, uint64_t len)
{
    struct p2p_broker_request req = { P2P_BROKER_READ, file_off, buf_off, len };

    return p2p_broker_call(sock, &req, file_fd);
}

#endif
