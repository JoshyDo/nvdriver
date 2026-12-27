import os
import select
import subprocess
import sys
import unittest
from unittest import mock

if __package__:
    from ._process_group import run_process_group
else:
    from _process_group import run_process_group


class ProcessGroupTests(unittest.TestCase):
    def test_timeout_stops_blocked_descendant_after_leader_exits(self):
        release_read, release_write = os.pipe()
        stopped_read, stopped_write = os.pipe()
        for fd in (release_read, release_write, stopped_read):
            self.addCleanup(os.close, fd)
        writer = os.fdopen(stopped_write, "wb")
        self.addCleanup(writer.close)

        child = "import os, sys; os.write(1, b'ready\\n'); os.read(int(sys.argv[1]), 1)"
        leader = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], "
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
        with (
            mock.patch("subprocess.Popen", return_value=proc),
            mock.patch("os.waitid", side_effect=ChildProcessError),
            mock.patch("os.killpg") as killpg,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            run_process_group(["cmd"], timeout=1)
        killpg.assert_not_called()
        proc.wait.assert_not_called()
