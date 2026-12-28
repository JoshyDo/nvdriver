"""Exercise relocation cardinality without loading or running an RM object."""
import hashlib
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest import mock


TOOL = Path(__file__).resolve().parents[2] / "tools/check_host_time_bindings.py"
extract = runpy.run_path(str(TOOL))["extract_thunk_bindings"]


class HostTimeBindingsTests(unittest.TestCase):
    def test_each_thunk_requires_exactly_one_target_relocation(self):
        thunks = list(extract.__globals__["THUNK_TARGETS"].items())
        symbols = [(name, 0, 1, i * 8, 8) for i, (name, _) in enumerate(thunks)]
        symbols += [(target, 0, 0, 0, 0) for _, target in thunks]
        relocations = [(i * 8, ((i + len(thunks)) << 32) | 4, -4) for i in range(len(thunks))]
        raw = b"synthetic object"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.o"
            path.write_bytes(raw)
            for entries, error in (
                (relocations, None),
                (relocations[1:], "got \\[\\]"),
                (relocations + relocations[:1], "Expected single relocation"),
            ):
                with self.subTest(error=error), mock.patch.dict(
                    extract.__globals__,
                    DIGEST=hashlib.sha256(raw).hexdigest(),
                    _parse_elf64=mock.Mock(return_value=(bytes(8 * len(thunks)), symbols, entries)),
                ):
                    if error:
                        with self.assertRaisesRegex(SystemExit, error):
                            extract(path)
                    else:
                        self.assertEqual(
                            [(link["function"], link["callee"]) for link in extract(path)[3]], thunks
                        )
