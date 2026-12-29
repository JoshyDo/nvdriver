import errno
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import driver_bench as bench


class BenchmarkOutputFailureTests(unittest.TestCase):
    def test_failed_publish_cleans_up_only_the_pending_file(self):
        destination = Path("reports/driver-bench.json")
        pending = Mock()
        failure = OSError(errno.ENOSPC, "simulated publish failure")
        pending.replace.side_effect = failure
        stream = Mock(name="temporary stream")
        stream.name = "reports/pending"
        with (patch.object(bench.tempfile, "NamedTemporaryFile") as temporary,
              patch.object(bench, "Path", return_value=pending) as pending_path,
              self.assertRaises(OSError) as raised):
            temporary.return_value.__enter__.return_value = stream
            bench.save_text(destination, "{}\n")
        self.assertIs(raised.exception, failure)
        pending_path.assert_called_once_with(stream.name)
        pending.replace.assert_called_once_with(destination)
        pending.unlink.assert_called_once_with(missing_ok=True)
