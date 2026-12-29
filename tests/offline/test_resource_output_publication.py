import json
import os
from pathlib import Path
import runpy
import shutil
import tempfile
import unittest
from unittest.mock import patch


GENERATOR = Path(__file__).resolve().parents[2] / "tools/generate_resources.py"
MAIN = runpy.run_path(str(GENERATOR))["main"]


class ResourceOutputPublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(MAIN.__globals__, ROOT=self.root))
        self.input = self.root / "input.json"
        row = dict(internal_class="0x1", allocation_parameter_size=4, required=False,
                   multi_instance=False, any_parent=True, flags="0x0", free_priority=0,
                   required_rights_length=0, parent_internal_classes=[], class_info={"symbol": "fixture"})
        self.input.write_text(json.dumps({
            "resources": [dict(row, external_class=hex(i)) for i in range(279)],
            "input_sha256": "0" * 64, "scope": "synthetic",
        }))
        self.rust = self.root / "src/nvidia/src/resources.rs"
        self.report = self.root / "reports/resource-metadata-provenance.json"
        self.rust.parent.mkdir(parents=True)
        self.report.parent.mkdir()
        self.report.write_bytes(b"old report")
        self.enterContext(patch.dict(MAIN.__globals__, find_rustfmt=lambda: "fake"))
        self.enterContext(patch("subprocess.check_output", return_value="new rust"))

    def generate(self):
        MAIN(["--input", str(self.input)])

    def assert_no_staging(self):
        self.assertEqual(list(self.root.rglob(".resources.rs-*")), [])
        self.assertEqual(list(self.root.rglob(".resource-metadata-provenance.json-*")), [])

    def test_second_staging_write_leaves_previous_pair(self):
        self.rust.write_bytes(b"old Rust")
        write = Path.write_text
        failure = OSError("second staging write failed")

        def partial_write(path, text, **kwargs):
            if path == self.report or (path.name == "new" and path.parent.parent == self.report.parent):
                write(path, text[:1], **kwargs)
                raise failure
            return write(path, text, **kwargs)

        with patch.object(Path, "write_text", partial_write), self.assertRaises(OSError) as raised:
            self.generate()
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.rust.read_bytes(), b"old Rust")
        self.assertEqual(self.report.read_bytes(), b"old report")
        self.assert_no_staging()

    def test_second_replace_restores_existing_rust_or_removes_new_rust(self):
        replace = os.replace
        failure = OSError("report replacement failed")

        def fail_report(source, destination):
            if destination == self.report:
                self.assertEqual(self.rust.read_bytes(), b"new rust")
                raise failure
            replace(source, destination)

        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    self.rust.write_bytes(b"old Rust")
                with patch("os.replace", side_effect=fail_report), self.assertRaises(OSError) as raised:
                    self.generate()
                self.assertIs(raised.exception, failure)
                self.assertEqual(self.rust.exists(), existing)
                if existing:
                    self.assertEqual(self.rust.read_bytes(), b"old Rust")
                self.assertEqual(self.report.read_bytes(), b"old report")
                self.assert_no_staging()

    def test_failed_rollback_retains_backup_and_primary_error(self):
        self.rust.write_bytes(b"old Rust")
        replace = os.replace
        failure = OSError("report replacement failed")
        recovery_error = PermissionError("Rust restoration denied")

        def fail_publication_and_restore(source, destination):
            if destination == self.report:
                raise failure
            if destination == self.rust and source.name == "previous":
                raise recovery_error
            replace(source, destination)

        with patch("os.replace", side_effect=fail_publication_and_restore), self.assertRaises(OSError) as raised:
            self.generate()

        self.assertIs(raised.exception, failure)
        recovery, = self.root.rglob(".resources.rs-*")
        self.assertEqual((recovery / "previous").read_bytes(), b"old Rust")
        self.assertEqual(self.rust.read_bytes(), b"new rust")
        self.assertEqual(self.report.read_bytes(), b"old report")
        self.assertIn(
            f"Could not restore {self.rust}: {recovery_error}; recovery directory: {recovery}",
            failure.__notes__,
        )

    def test_cleanup_error_does_not_mask_publication_error(self):
        failure = OSError("publication failed")
        with (patch("os.replace", side_effect=failure),
              patch.object(shutil, "rmtree", side_effect=PermissionError("cleanup failed")),
              self.assertRaises(OSError) as raised):
            self.generate()
        self.assertIs(raised.exception, failure)
        self.assertTrue(any("cleanup failed" in note for note in failure.__notes__))
        self.assertFalse(self.rust.exists())
        self.assertEqual(self.report.read_bytes(), b"old report")

    def test_success_publishes_both_outputs_and_removes_staging(self):
        self.generate()
        self.assertEqual(self.rust.read_bytes(), b"new rust")
        self.assertEqual(json.loads(self.report.read_bytes()), {
            "source": str(self.input), "source_sha256": "0" * 64,
            "record_count": 279, "scope": "synthetic",
        })
        self.assert_no_staging()
