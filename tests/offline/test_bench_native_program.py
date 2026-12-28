import importlib.util
from pathlib import Path
import unittest
spec=importlib.util.spec_from_file_location('bench',Path(__file__).resolve().parents[2]/'tools/bench_native_program.py');mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
class ReviewRegressionTests(unittest.TestCase):
 def test_counts(self):
  self.assertEqual(mod.validated_counts({(234,1192)}),(234,1192))
  for v in [set(),{(1,1),(2,1)}]:
   with self.assertRaises(ValueError):mod.validated_counts(v)
 def test_baseline_and_candidate(self):
  a={'writes':234,'bytes':1192};b={'writes':14,'bytes':1192};mod.validate_counts(a,b,234)
  for c,n in [(b,14),({**b,'writes':15},234),({**b,'bytes':1},234)]:
   with self.assertRaises(ValueError):mod.validate_counts(a,c,n)
 def test_oracle(self):
  rows=[f'{subchannel}:{seed}:Ok(()):[00]\n'.encode() for subchannel in range(10)
        for seed in (0, 1, 3735928559, 4294967295)]
  a=b''.join(rows);mod.validate_oracle({'baseline':a,'candidate':a})
  missing=b''.join(rows[:-1])
  duplicate=missing+rows[0]
  for b,c in [(a,b''),(b'',b''),(missing,missing),(duplicate,duplicate)]:
   with self.assertRaises(ValueError):mod.validate_oracle({'baseline':b,'candidate':c})
