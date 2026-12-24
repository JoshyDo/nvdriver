"""Both activation paths read the InfoROM flash file system.

No host test can run an activation, so this checks the source order of the calls."""

import re
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "src/nvidia/kernel/rmapi_node.rs"


class FlashInfoRomActivationTests(unittest.TestCase):
    def calls(self, name):
        """The InfoROM steps the function `name` calls, in source order, comments left out."""
        functions = re.findall(
            rf"^(?:pub\S* )?unsafe fn {name}\(.*?^}}$", SOURCE.read_text(encoding="utf-8"), re.M | re.S
        )
        self.assertEqual(len(functions), 1, name)
        code = re.sub(r"//[^\n]*|/\*.*?\*/", "", functions[0], flags=re.S)
        return re.findall(
            r"\b(populate_live_inforom|refresh_flash_inforom|apply_live_inforom_retired_pages)\(",
            code,
        )

    def test_gv100_reads_it_between_the_flat_scan_and_the_retired_pages(self):
        self.assertEqual(
            self.calls("finish_runtime_activation"),
            ["populate_live_inforom", "refresh_flash_inforom", "apply_live_inforom_retired_pages"],
        )

    def test_the_legacy_path_reads_it_once(self):
        self.assertEqual(self.calls("activate_legacy_runtime").count("refresh_flash_inforom"), 1)


if __name__ == "__main__":
    unittest.main()
