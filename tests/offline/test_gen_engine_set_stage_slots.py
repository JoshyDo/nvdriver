"""Verify stage mappings with a synthetic engine dossier."""
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest import mock


TOOL = Path(__file__).resolve().parents[2] / "tools/gen_engine_set_tables.py"
render = runpy.run_path(str(TOOL))["render"]


class EngineSetTablesTests(unittest.TestCase):
    def test_stage_mapping_is_complete_and_independent_of_key_order(self):
        direct = ("ConstructEngine", {"wrapper": "_nv000001rm", "body": "_nv000002rm"})
        through_hal = ("PostUnload", {"wrapper": "_nv000003rm", "body": "_nv000004rm"})
        child = {
            "name": "Example", "class_id": 1, "gpu_offset": 8, "slots": 2,
            "early": False, "gv100_instances": 1,
            "stage_bodies_via_hal": {"PostUnload": {"function": "_nv000005rm", "object_slot": "0x20"}},
        }
        data = {"children": [child], "order_list": [{"index": 0, "class_id": "0x1", "flags": 3}]}
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "dossier.json"
            with mock.patch.dict(render.__globals__, SOURCE=source, CORRECTIONS={}, formatted=lambda text: text):
                child["stage_slots"] = dict((direct, through_hal))
                source.write_text(json.dumps(data))
                output = render()
                stage = output.split("stage: [\n", 1)[1].split("],", 1)[0]
                self.assertEqual(
                    [line.strip() for line in stage.strip().splitlines()],
                    ["class(1, 2),"] + ["None,"] * 10 + ["hal(3, 5, 0x20),"] + ["None,"] * 2,
                )
                self.assertIn("class_id: 0x000001,\n        flags: 3,", output)
                child["stage_slots"] = dict((through_hal, direct))
                source.write_text(json.dumps(data))
                self.assertEqual(render(), output)
                child["stage_slots"]["PostUnlod"] = child["stage_slots"].pop("PostUnload")
                source.write_text(json.dumps(data))
                with self.assertRaisesRegex(SystemExit, "PostUnlod"):
                    render()
