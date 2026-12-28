import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class LedgerUvmIdentifierTests(unittest.TestCase):
    def test_longer_identifier_does_not_count_as_the_requested_control(self):
        source = Path(__file__).resolve().parents[2] / "tools/build_parity_ledger.py"
        audit = runpy.run_path(str(source))["audit_uvm"]
        paths = [
            SimpleNamespace(name="first.rs", read_text=lambda: "const UVM_EXAMPLE_EXTRA: u32 = 1;"),
            SimpleNamespace(name="second.rs", read_text=lambda: "const UVM_PRESENT: u32 = 2;"),
        ]
        with (
            patch.object(Path, "glob", side_effect=[paths, paths[::-1]]),
            patch("subprocess.check_output", return_value="uvm_api_example\nuvm_api_present\n"),
        ):
            forward = audit(Path("synthetic"))
            reverse = audit(Path("synthetic"))
        self.assertEqual(json.dumps(forward), json.dumps(reverse))
        self.assertEqual({row["id"]: row["status"] for row in forward},
                         {"uvm_api_example": "MISSING", "uvm_api_present": "PORTED"})
