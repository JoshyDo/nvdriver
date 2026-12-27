"""Bounded subprocess runs for offline tests that may start descendants."""

from contextlib import suppress
import os
import signal
import subprocess


def _owns_group(proc, error):
    if proc.returncode is not None:
        return False
    if not hasattr(os, "waitid"):
        # Older macOS Python cannot check an interrupted wait for reaping.
        # communicate's own timeout leaves the leader unreaped.
        return isinstance(error, subprocess.TimeoutExpired)
    try:
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return False
    return True


def run_process_group(argv, *, timeout, check=False, capture_output=False, **kwargs):
    """Run in a private session and kill its group before reaping on timeout.

    The calling test must keep the default SIGCHLD disposition and must not
    reap this runner's children from elsewhere.
    """
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise RuntimeError("run_process_group requires the default SIGCHLD disposition")
    if capture_output:
        if "stdout" in kwargs or "stderr" in kwargs:
            raise ValueError("stdout and stderr cannot be passed with capture_output")
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    proc = subprocess.Popen(argv, start_new_session=True, **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException as error:
        # An unreaped leader pins the PGID, even if a descendant alone holds a pipe open.
        if _owns_group(proc, error):
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1)
        raise
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    result = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result
