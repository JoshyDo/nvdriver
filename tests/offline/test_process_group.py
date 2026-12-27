import os
import select
import signal
import subprocess
import sys
import unittest
from unittest import mock

if __package__:
    from ._process_group import run_process_group
else:
    from _process_group import run_process_group


class ProcessGroupTests(unittest.TestCase):
    def test_wait_timeout_reaps_live_leader_without_capture(self):
        spawned = []
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            proc = popen(*args, **kwargs)
            spawned.append(proc)
            return proc

        with mock.patch("subprocess.Popen", side_effect=spawn), self.assertRaises(subprocess.TimeoutExpired):
            run_process_group([sys.executable, "-c", "import time; time.sleep(3)"], timeout=0.1)
        self.assertEqual(spawned[0].returncode, -signal.SIGKILL)

    def test_timeout_stops_blocked_descendant_after_leader_exits(self):
        release_read, release_write = os.pipe()
        stopped_read, stopped_write = os.pipe()
        for fd in (release_read, release_write, stopped_read):
            self.addCleanup(os.close, fd)
        writer = os.fdopen(stopped_write, "wb")
        self.addCleanup(writer.close)

        child = (
            "import os, sys, time\n"
            "while os.getppid() == int(sys.argv[1]): time.sleep(0.01)\n"
            "os.write(1, b'ready\\n')\n"
            "os.read(int(sys.argv[2]), 1)\n"
        )
        leader = (
            "import os, subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], str(os.getpid()), sys.argv[2]], "
            "pass_fds=tuple(map(int, sys.argv[2:])))"
        )
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            run_process_group(
                [sys.executable, "-c", leader, child, str(release_read), str(stopped_write)],
                capture_output=True, pass_fds=(release_read, stopped_write), timeout=2,
            )
        self.assertIn(b"ready\n", caught.exception.stdout or b"")
        # Drop the test's writer; EOF requires the blocked descendant to be gone.
        writer.close()
        readable, _, _ = select.select([stopped_read], [], [], 2)
        self.assertEqual(readable, [stopped_read], "descendant survived timeout")
        self.assertEqual(os.read(stopped_read, 1), b"")

    @unittest.skipUnless(hasattr(os, "waitid"), "requires non-reaping child lookup")
    def test_does_not_signal_after_losing_child_ownership(self):
        proc = mock.Mock(pid=1234, returncode=None, stdin=None, stdout=None, stderr=None)
        proc.communicate.side_effect = subprocess.TimeoutExpired(["cmd"], 1)
        with mock.patch("subprocess.Popen", return_value=proc), mock.patch("os.killpg") as killpg:
            with mock.patch("os.waitid", side_effect=ChildProcessError), self.assertRaises(subprocess.TimeoutExpired):
                run_process_group(["cmd"], timeout=1)
        killpg.assert_not_called()
        proc.wait.assert_not_called()

    @unittest.skipUnless(hasattr(os, "waitid"), "requires non-reaping child lookup")
    def test_interruption_cleans_up_an_owned_group(self):
        proc = mock.Mock(pid=1234, returncode=None, stdin=None, stdout=None, stderr=None)
        proc.communicate.side_effect = KeyboardInterrupt
        with mock.patch("subprocess.Popen", return_value=proc), mock.patch("os.waitid", return_value=None):
            with mock.patch("os.killpg") as killpg, self.assertRaises(KeyboardInterrupt):
                run_process_group(["cmd"], timeout=1)
        killpg.assert_called_once_with(1234, signal.SIGKILL)
        proc.wait.assert_called_once_with(timeout=1)

    def test_rejects_automatic_reaping_before_spawning(self):
        with mock.patch("signal.getsignal", return_value=signal.SIG_IGN), mock.patch("subprocess.Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "SIGCHLD"):
                run_process_group(["cmd"], timeout=1)
        popen.assert_not_called()

    def test_checked_failure_preserves_captured_output(self):
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            run_process_group(
                ["sh", "-c", "echo out; echo err >&2; exit 7"],
                timeout=2, capture_output=True, text=True, check=True,
            )
        self.assertEqual(
            (caught.exception.returncode, caught.exception.stdout, caught.exception.stderr),
            (7, "out\n", "err\n"),
        )


if __name__ == "__main__":
    unittest.main()
