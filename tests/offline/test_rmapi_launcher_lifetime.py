#!/usr/bin/env python3
"""End-to-end runs of tools/rmapi_namespace_launcher.py with automatic staging (#3827).

They run the real command line up to and past exec, and check that the staged files stay usable after the
launcher removed its staging directory: for a command under --user, and for a background child that
outlives the command. /dev/null stands in for the control node, so no GPU or driver node is needed.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LAUNCHER = Path(__file__).resolve().parents[2] / "tools" / "rmapi_namespace_launcher.py"
TIMEOUT = 30
IS_ROOT = os.geteuid() == 0
# What a process in the namespace sees. The <> redirection opens the node read-write.
REPORT = """set -e
echo "ids=$(id -u):$(id -g)"
echo "groups=$(id -G)"
echo "namespace=$(readlink /proc/self/ns/mnt)"
left=$(ls -A "$TMPDIR")
echo "left=$left"
grep '^ModifyDeviceFiles:' /proc/driver/nvidia/params
echo "initstate=$(cat /sys/module/nvidia/initstate)"
: <>/dev/nvidiactl
echo "node=opened"
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "needs Linux mount namespaces")
class LauncherLifetime(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = scratch.name
        os.chmod(self.tmp, 0o755)  # the --user command lists it
        self.log = tempfile.TemporaryFile()
        self.addCleanup(self.log.close)

    def launch(self, script, *options, prefix=()):
        """Start `sh -c script` through the launcher, with pipes on stdin and stdout."""
        process = subprocess.Popen(
            [*prefix, sys.executable, "-I", str(LAUNCHER), "--allow-no-gpu", "--ctl-node", "/dev/null",
             "--uvm-node", "/dev/nvidia-rs-absent", *options, "--", "/bin/sh", "-c", script],
            env=dict(os.environ, TMPDIR=self.tmp), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self.log)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)
        return process

    def errors(self):
        self.log.seek(0)
        return self.log.read().decode(errors="replace")[-2000:]

    def check_report(self, output, ids):
        self.assertNotIn("namespace=%s\n" % os.readlink("/proc/self/ns/mnt"), output)
        lines = [line for line in output.splitlines() if not line.startswith(("namespace=", "groups="))]
        self.assertEqual(lines, ["ids=" + ids, "left=", "ModifyDeviceFiles: 0", "initstate=live",
                                 "node=opened"], self.errors())

    @unittest.skipUnless(IS_ROOT, "--user needs real root to change to another uid")
    def test_user_command_can_use_the_staged_files(self):
        process = self.launch(REPORT, "--user", "65534:65534")
        output, _ = process.communicate(timeout=TIMEOUT)
        self.assertEqual(process.returncode, 0, self.errors())
        self.check_report(output.decode(), "65534:65534")
        self.assertIn("\ngroups=65534\n", output.decode())
        self.assertEqual(os.listdir(self.tmp), [])

    def test_background_child_keeps_the_staged_files_after_the_command_exits(self):
        prefix = () if IS_ROOT else self.user_namespace()
        # The child reports only after a line on stdin, which is sent once the command has exited.
        process = self.launch("exec 3<&0\n(read -r go <&3\n%s) &\nexit 7" % REPORT, prefix=prefix)
        try:
            status = process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            self.fail(f"foreground command did not exit within {TIMEOUT}s before releasing "
                      f"the background child\nlauncher stderr:\n{self.errors()}")
        self.assertEqual(status, 7, self.errors())
        left = os.listdir(self.tmp)
        try:
            output, _ = process.communicate(b"go\n", timeout=TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            self.fail(f"background child did not finish within {TIMEOUT}s after foreground "
                      f"exit {status} and sending go\npartial stdout: {(exc.output or b'')[-2000:]!r}"
                      f"\nlauncher stderr:\n{self.errors()}")
        self.assertEqual(left, [])
        self.check_report(output.decode(), "0:0")
        self.assertEqual(os.listdir(self.tmp), [])

    def user_namespace(self):
        """Command prefix that makes an unprivileged user root in its own namespaces, or skip."""
        unshare = shutil.which("unshare")
        if unshare is None:
            self.skipTest("needs root or unshare")
        prefix = (unshare, "-Ur", "-m")
        probe = subprocess.run([*prefix, "true"], capture_output=True, text=True, timeout=TIMEOUT, check=False)
        if probe.returncode != 0:
            self.skipTest("no unprivileged user namespaces: " + probe.stderr.strip())
        return prefix


if __name__ == "__main__":
    unittest.main()
