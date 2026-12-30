import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))  # pr_dupes imports its sibling pr_labels
_spec = importlib.util.spec_from_file_location("pr_dupes", ROOT / "tools/pr_dupes.py")
pd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pd)


def pr(n, files, title="t"):
    return {"number": n, "title": title, "files": files}


class FetchOpen(unittest.TestCase):
    def test_refuses_open_pr_listing_only_above_limit(self):
        listing = [{"number": number, "title": "test", "changedFiles": 0, "files": []}
                   for number in range(1, 1002)]
        for count in (999, 1000, 1001):
            with self.subTest(count=count), patch.object(
                pd, "_gh", return_value=json.dumps(listing[:count])
            ) as gh:
                if count <= 1000:
                    self.assertEqual(len(pd.fetch_open("example/repo")), count)
                else:
                    with self.assertRaisesRegex(SystemExit, "listing exceeds 1000"):
                        pd.fetch_open("example/repo")
                gh.assert_called_once_with([
                    "pr", "list", "-R", "example/repo", "--state", "open", "--limit", "1001",
                    "--json", "number,title,files,changedFiles",
                ])

    def test_paginates_truncated_lists_and_rejects_incomplete_results(self):
        listing = [{"number": 12, "title": "test", "changedFiles": 2, "files": [{"path": "a"}]}]
        first, second = [{"filename": "a"}], [{"filename": "b"}]
        for pages in ([first, second], [first], [first, first]):
            with self.subTest(pages=pages), patch.object(
                pd, "_gh", side_effect=[json.dumps(listing), json.dumps(pages)]
            ) as gh:
                if pages == [first, second]:
                    self.assertEqual(pd.fetch_open("example/repo"), [pr(12, ["a", "b"], "test")])
                else:
                    with self.assertRaisesRegex(SystemExit, "incomplete or duplicate"):
                        pd.fetch_open("example/repo")
                self.assertEqual(gh.call_args.args[0], [
                    "api", "--paginate", "--slurp", "repos/example/repo/pulls/12/files?per_page=100",
                ])


class PaginateHost(unittest.TestCase):
    def test_host_prefixed_repo_uses_hostname_for_pages(self):
        listing = [{"number": 12, "title": "test", "changedFiles": 2, "files": [{"path": "a"}]}]
        pages = [{"filename": "a"}, {"filename": "b"}]
        with patch.object(pd, "_gh", side_effect=[json.dumps(listing), json.dumps([pages])]) as gh:
            self.assertEqual(pd.fetch_open("ghe.example/example/repo"), [pr(12, ["a", "b"], "test")])
            self.assertEqual(gh.call_args.args[0], [
                "api", "--hostname", "ghe.example", "--paginate", "--slurp",
                "repos/example/repo/pulls/12/files?per_page=100",
            ])


class Pairs(unittest.TestCase):
    def test_identical_sets_are_found(self):
        pairs = pd.find_pairs([pr(1, ["a", "b"]), pr(2, ["b", "a"])])
        self.assertEqual([(p["a"], p["b"], p["ratio"]) for p in pairs], [(1, 2, 1.0)])

    def test_threshold_is_strictly_above(self):
        # 3 shared of 5 total = 0.6 exactly: not a candidate; 4 of 5 = 0.8 is.
        self.assertEqual(pd.find_pairs([pr(1, ["a", "b", "c", "d"]), pr(2, ["a", "b", "c", "e"])]), [])
        got = pd.find_pairs([pr(1, ["a", "b", "c", "d", "x"]), pr(2, ["a", "b", "c", "d", "y"])])
        self.assertEqual(len(got), 1)

    def test_filtered_paths_do_not_count(self):
        pairs = pd.find_pairs([pr(1, ["HANDOFF.md", "reports/a.json", "x"]),
                               pr(2, ["HANDOFF.md", "reports/a.json", "y"])])
        self.assertEqual(pairs, [])

    def test_only_filtered_files_never_match(self):
        self.assertEqual(pd.find_pairs([pr(1, ["HANDOFF.md"]), pr(2, ["HANDOFF.md"])]), [])

    def test_sorted_best_first_and_stable(self):
        pairs = pd.find_pairs([pr(1, ["a", "b", "c", "d", "x"]), pr(2, ["a", "b", "c", "d", "y"]),
                               pr(3, ["a", "b", "c", "d", "x"])])
        self.assertEqual([(p["a"], p["b"]) for p in pairs], [(1, 3), (1, 2), (2, 3)])


class Render(unittest.TestCase):
    def test_table_escapes_title(self):
        pairs = pd.find_pairs([pr(1, ["a"], "x | y\n@bob"), pr(2, ["a"], "z")])
        md = pd.render(pairs, 20)
        self.assertIn("x \\| y @\u200bbob", md)
        self.assertEqual(md.count("\n| 100%"), 1)

    def test_top_limits_rows(self):
        pairs = pd.find_pairs([pr(i, ["a"]) for i in range(1, 6)])
        self.assertEqual(len(pairs), 10)
        self.assertEqual(pd.render(pairs, 3).count("\n| 100%"), 3)


if __name__ == "__main__":
    unittest.main()
