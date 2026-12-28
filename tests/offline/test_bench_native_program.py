import importlib.util
from pathlib import Path
import unittest
spec=importlib.util.spec_from_file_location('bench',Path(__file__).resolve().parents[2]/'tools/bench_native_program.py');mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
class ReviewRegressionTests(unittest.TestCase):
 def test_timing_rows_require_all_batches(self):
  row='1.5,234,1192\n'
  self.assertEqual(mod.parse_timing_rows(row*11,'baseline'),[[1.5,234,1192]]*11)
  for count in (0,10,12):
   with self.subTest(count=count),self.assertRaisesRegex(ValueError,'baseline: expected 11 timing rows'):
    mod.parse_timing_rows(row*count,'baseline')

 def test_timing_rows_reject_invalid_durations(self):
  for duration in ('-1','NaN','inf','-inf'):
   with self.subTest(duration=duration),self.assertRaisesRegex(ValueError,'finite and nonnegative'):
    mod.parse_timing_rows(f'{duration},234,1192\n'*11,'baseline')
  self.assertEqual(mod.parse_timing_rows('0,234,1192\n'*11,'baseline')[0][0],0.0)

 def test_timing_rows_reject_negative_counters(self):
  for writes,size in ((-1,1192),(234,-1)):
   with self.subTest(writes=writes,size=size),self.assertRaisesRegex(ValueError,'counts must be nonnegative'):
    mod.parse_timing_rows(f'1,{writes},{size}\n'*11,'baseline')

 def test_counts(self):
  self.assertEqual(mod.validated_counts({(234,1192)}),(234,1192))
  for v in [set(),{(1,1),(2,1)}]:
   with self.assertRaises(ValueError):mod.validated_counts(v)
 def test_baseline_and_candidate(self):
  a={'writes':234,'bytes':1192};b={'writes':14,'bytes':1192};mod.validate_counts(a,b,234)
  for c,n in [(b,14),({**b,'writes':15},234),({**b,'bytes':1},234)]:
   with self.assertRaises(ValueError):mod.validate_counts(a,c,n)
 def test_oracle(self):
  a=b'x\n'*40;mod.validate_oracle({'baseline':a,'candidate':a})
  for b,c in [(a,b''),(b'',b'')]:
   with self.assertRaises(ValueError):mod.validate_oracle({'baseline':b,'candidate':c})
