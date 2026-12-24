import datetime
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("fingerprint", ROOT / "tools/fingerprint.py")
fp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fp)

LOG_A = (
    "cargo fmt\tclippy\t2026-12-17T16:19:46.9751532Z error[E0425]: cannot find value `x` in this scope\n"
    "cargo fmt\tclippy\t2026-12-17T16:19:46.9751533Z   --> /home/runner/work/nvdriver/nvdriver/src/a.rs:123:45\n"
    "cargo fmt\tclippy\t2026-12-17T16:19:46.9751534Z test foo::bar ... ok\n"
    "cargo fmt\tclippy\t2026-12-17T16:19:46.9751535Z test result: FAILED. 3 passed; 2 failed; 0 ignored\n"
    "cargo fmt\tclippy\t2026-12-17T16:19:46.9751536Z ##[error]Process completed with exit code 101.\n"
)
# same failure: other timestamps, runner path, counts, line numbers, exit code, sha
LOG_B = (
    "cargo fmt\tclippy\t2026-12-18T01:02:03.1Z error[E0425]: cannot find value `x` in this scope\n"
    "cargo fmt\tclippy\t2026-12-18T01:02:03.2Z   --> /tmp/other/checkout/src/a.rs:9:1\n"
    "cargo fmt\tclippy\t2026-12-18T01:02:03.3Z test foo::bar ... ok\n"
    "cargo fmt\tclippy\t2026-12-18T01:02:03.4Z test result: FAILED. 40 passed; 7 failed; 1 ignored\n"
    "cargo fmt\tclippy\t2026-12-18T01:02:03.5Z ##[error]Process completed with exit code 2.\n"
)
LOG_OTHER = LOG_A.replace("cannot find value `x`", "mismatched types")


class Fingerprint(unittest.TestCase):
    def test_same_failure_other_numbers_paths_shas(self):
        self.assertEqual(fp.fingerprint(LOG_A, ["j"]), fp.fingerprint(LOG_B, ["j"]))

    def test_sha_and_hex_are_masked(self):
        a = "error: module built for 6.8.0 deadbeef1234 at 0xffff8800aabb\n"
        b = "error: module built for 6.11.4 cafe00112299 at 0x1000\n"
        self.assertEqual(fp.fingerprint(a), fp.fingerprint(b))

    def test_different_error_differs(self):
        self.assertNotEqual(fp.fingerprint(LOG_A, ["j"]), fp.fingerprint(LOG_OTHER, ["j"]))

    def test_different_job_differs_and_order_does_not_matter(self):
        self.assertNotEqual(fp.fingerprint(LOG_A, ["x"]), fp.fingerprint(LOG_A, ["y"]))
        self.assertEqual(fp.fingerprint(LOG_A, ["x", "y"]), fp.fingerprint(LOG_A, ["y", "x"]))

    def test_ok_lines_and_zero_failed_are_not_errors(self):
        log = "test a::error_path ... ok\ntest result: ok. 2 passed; 0 failed\n"
        self.assertEqual(fp.error_lines(log), [])

    def test_ten_errors_is_not_zero_errors(self):
        self.assertEqual(fp.error_lines("error: 0 errors found\nerror: 00 errors found\n"), [])
        log = "=== 2 failed, 10 errors in 3.1s ===\nerror: build stopped after 2,000 errors\n"
        self.assertEqual(fp.error_lines(log), ["=== 2 failed, 10 errors in 3.1s ===",
                                               "error: build stopped after 2,000 errors"])

    def test_unittest_progress_dots_do_not_matter(self):
        self.assertEqual(fp.fingerprint("..x: final state 'failed'\n"),
                         fp.fingerprint("........x: final state 'failed'\n"))

    def test_digit_free_abbreviated_sha_is_masked(self):
        self.assertEqual(fp.fingerprint("error: revision deadbee failed\n"),
                         fp.fingerprint("error: revision abcdefa failed\n"))

    def test_runner_exit_line_alone_falls_back_to_the_log_tail(self):
        a = "lint\tstep\tbad input A\nlint\tstep\t##[error]Process completed with exit code 1.\n"
        b = "lint\tstep\tbad input B\nlint\tstep\t##[error]Process completed with exit code 1.\n"
        self.assertEqual(fp.error_lines(a), [])
        self.assertNotEqual(fp.fingerprint(a), fp.fingerprint(b))
        self.assertIn("bad input A", fp.excerpt(a))

    def test_title_fallback_skips_the_runner_exit_line(self):
        log = "lint\tstep\tbad input A\nlint\tstep\t##[error]Process completed with exit code 1.\n"
        self.assertTrue(fp.title(log).endswith("bad input A"), fp.title(log))

    def test_log_without_error_lines_still_fingerprints(self):
        self.assertEqual(len(fp.fingerprint("one\ntwo\n")), 16)


class Sanitize(unittest.TestCase):
    def test_secret_shapes_are_redacted(self):
        for s in ("ghp_" + "a" * 36, "github_pat_" + "B" * 30, "AKIA" + "A" * 16,
                  "xoxb-1234567890-abcdef", "Bearer abcdefgh12345678",
                  "GITHUB_TOKEN=abc123", "password: hunter2", "x" * 45):
            out = fp.sanitize("log " + s + " end")
            self.assertNotIn(s.split("=")[-1].split(": ")[-1], out, s)
            self.assertIn("[redacted]", out, s)

    def test_quoted_json_keys_are_redacted(self):
        for line, secret in (('{"password": "hunter two"}', "hunter"),
                             ("{'api_key': 'abc def'}", "abc"),
                             ('"GITHUB_TOKEN":"abc123"', "abc123")):
            self.assertNotIn(secret, fp.sanitize(line), line)

    def test_escaped_quotes_inside_a_quoted_value_are_consumed(self):
        for line, rest in (('password="abc\\"restsecret"', "restsecret"),
                           ("token='abc\\'restsecret' end", "restsecret"),
                           ('{"api_key": "x\\"restsecret y"}', "restsecret")):
            self.assertNotIn(rest, fp.sanitize(line), line)

    def test_title_fallback_ignores_blank_timestamped_lines(self):
        log = ("lint\tstep\tbad input A\nlint\tstep\t2026-12-17T10:00:00.1Z \n"
               "lint\tstep\t##[error]Process completed with exit code 1.\n")
        self.assertTrue(fp.title(log).endswith("bad input A"), fp.title(log))

    def test_title_does_not_leak_a_quoted_secret_from_the_fallback_line(self):
        log = 'lint\tstep\t{"password": "hunter2"}\nlint\tstep\t##[error]Process completed with exit code 1.\n'
        self.assertNotIn("hunter2", fp.title(log))

    def test_private_key_block_is_cut(self):
        out = fp.sanitize("-----BEGIN RSA PRIVATE KEY----- MIIE...")
        self.assertEqual(out, "[redacted]")

    def test_mentions_and_fences_neutralized(self):
        out = fp.sanitize("ping @octocat ``` break out")
        self.assertNotIn("@octocat", out)
        self.assertNotIn("```", out)

    def test_excerpt_is_at_most_50_lines_and_capped_width(self):
        log = "\n".join(f"error number {i} " + "y" * 500 for i in range(200))
        ex = fp.excerpt(log).splitlines()
        self.assertEqual(len(ex), 50)
        self.assertTrue(all(len(x) <= fp.MAX_LINE for x in ex))

    def test_body_contains_marker_and_no_raw_mention(self):
        b = fp.body("abc123", "https://x/run/1", "f" * 40, ["j"], "error: @evil ```\n")
        self.assertIn("<!-- build-failure-fingerprint: abc123 -->", b)
        self.assertNotIn("@evil", b)
        self.assertEqual(b.count("```"), 2)

    def test_title_is_sanitized(self):
        self.assertNotIn("@evil", fp.title("error: @evil did it"))


class RateLimit(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 17, 12, 0, tzinfo=datetime.timezone.utc)

    def test_fifth_new_issue_allowed_sixth_not(self):
        recent = ["2026-12-17T10:00:00Z"] * 4
        self.assertTrue(fp.may_open_new(recent, self.NOW))
        self.assertFalse(fp.may_open_new(recent + ["2026-12-17T11:00:00Z"], self.NOW))

    def test_old_issues_do_not_count(self):
        old = ["2026-12-16T11:59:00Z"] * 9
        self.assertTrue(fp.may_open_new(old, self.NOW))


if __name__ == "__main__":
    unittest.main()
