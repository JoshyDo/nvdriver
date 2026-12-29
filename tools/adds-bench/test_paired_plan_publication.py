import errno
import unittest
from unittest.mock import MagicMock, Mock, patch

import paired_plan


class PlanPublicationTests(unittest.TestCase):
    def test_close_failure_after_write_does_not_publish(self):
        destination = Mock()
        pending = Mock()
        failure = OSError(errno.ENOSPC, "simulated close failure")
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.__exit__.side_effect = failure
        pending.open.return_value = stream
        with (patch.object(paired_plan, "TemporaryDirectory") as directory,
              patch.object(paired_plan, "Path") as path,
              self.assertRaises(OSError) as raised):
            path.return_value.__truediv__.return_value = pending
            with paired_plan.plan_output(destination) as output:
                output.write("complete plan")
        stream.write.assert_called_once_with("complete plan")
        stream.__exit__.assert_called_once_with(None, None, None)
        self.assertIs(raised.exception, failure)
        self.assertEqual(destination.mock_calls, [])
        directory.return_value.__exit__.assert_called_once()

    def test_interrupted_write_can_be_retried_without_opening_destination(self):
        destination = Mock()
        stream = MagicMock()
        pending = Mock()
        pending.open.return_value = stream
        directory = MagicMock()
        with (patch.object(paired_plan, "TemporaryDirectory", return_value=directory),
              patch.object(paired_plan, "Path") as path):
            path.return_value.__truediv__.return_value = pending
            with self.assertRaises(KeyboardInterrupt):
                with paired_plan.plan_output(destination) as output:
                    output.write("partial")
                    raise KeyboardInterrupt
            destination.hardlink_to.assert_not_called()
            directory.__exit__.assert_called_once()

            with paired_plan.plan_output(destination) as output:
                output.write("complete")
                destination.hardlink_to.assert_not_called()
            destination.hardlink_to.assert_called_once_with(pending)
            destination.open.assert_not_called()

    def test_existing_destination_is_not_replaced_or_deleted(self):
        destination = Mock()
        destination.hardlink_to.side_effect = FileExistsError
        with (patch.object(paired_plan, "TemporaryDirectory") as directory,
              patch.object(paired_plan, "Path"),
              self.assertRaises(FileExistsError)):
            with paired_plan.plan_output(destination) as stream:
                stream.write("complete")
        destination.hardlink_to.assert_called_once()
        destination.replace.assert_not_called()
        destination.unlink.assert_not_called()
        directory.return_value.__exit__.assert_called_once()

    def test_unsupported_hardlink_does_not_fall_back_to_writing_destination(self):
        destination = Mock()
        failure = OSError(errno.EOPNOTSUPP, "hard links unsupported")
        destination.hardlink_to.side_effect = failure
        with (patch.object(paired_plan, "TemporaryDirectory") as directory,
              patch.object(paired_plan, "Path"),
              self.assertRaises(OSError) as raised):
            with paired_plan.plan_output(destination) as stream:
                stream.write("complete")
        self.assertIs(raised.exception, failure)
        directory.assert_called_once_with(dir=destination.parent, ignore_cleanup_errors=True)
        destination.open.assert_not_called()
        destination.replace.assert_not_called()
        destination.unlink.assert_not_called()
