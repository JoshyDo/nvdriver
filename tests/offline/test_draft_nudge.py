import importlib.util
import unittest
from datetime import datetime, timezone
from pathlib import Path
from subprocess import TimeoutExpired

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("draft_nudge", ROOT / "tools/draft_nudge.py")
dn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dn)

NOW = datetime(2027, 2, 1, tzinfo=timezone.utc)


def pr(n, updated="2027-01-01T00:00:00Z", draft=True, labels=()):
    return {"number": n, "author": "alice", "isDraft": draft, "updatedAt": updated, "labels": list(labels)}


class Fake:
    """In-memory GitHub: PRs plus their comment lists."""

    def __init__(self, prs, comments=None):
        self.prs = prs
        self.cm = comments or {}
        self.posted, self.unlabeled, self.labeled, self.finished = [], [], [], []

    def fetch(self, repo):
        return [dict(p) for p in self.prs]

    def comments(self, repo, n):
        return self.cm.get(n, [])

    def post(self, repo, n, days):
        self.posted.append(n)
        self.cm.setdefault(n, []).append(
            {"user": "bot", "created_at": "2027-01-20T00:00:00Z", "body": dn.COMMENT.format(days=days)})
        for p in self.prs:
            if p["number"] == n:
                p["labels"].append(dn.LABEL)

    def unlabel(self, repo, n):
        self.unlabeled.append(n)

    def label(self, repo, n):
        self.labeled.append(n)

    def finish(self, repo, comment_id, body):
        self.finished.append(comment_id)

    def run(self, dry=False, limit=20):
        return dn.run("o/r", 21, limit, dry, now=NOW, fetch=self.fetch,
                      fetch_comments=self.comments, do_post=self.post, do_unlabel=self.unlabel,
                      do_label=self.label, do_finish=self.finish)


class Nudge(unittest.TestCase):
    def test_fresh_draft_skipped(self):
        f = Fake([pr(1, "2027-01-25T00:00:00Z")])
        f.run()
        self.assertEqual(f.posted, [])

    def test_old_draft_nudged_once(self):
        f = Fake([pr(1)])
        f.run()
        self.assertEqual(f.posted, [1])
        f.run()  # second run: label and marker present
        self.assertEqual(f.posted, [1])

    def test_marker_without_label_skipped(self):
        f = Fake([pr(1)], {1: [{"user": "bot", "created_at": "2027-01-02T00:00:00Z", "body": dn.MARKER}]})
        f.run()
        self.assertEqual(f.posted, [])

    def test_pending_comment_recovers_missing_label_without_duplicate(self):
        c = [{"id": 123, "user": "github-actions[bot]", "created_at": "2027-01-02T00:00:00Z",
              "body": dn.MARKER + "\n" + dn.PENDING}]
        f = Fake([pr(1, "2027-01-31T00:00:00Z")], {1: c})
        f.run()
        self.assertEqual((f.labeled, f.finished, f.posted), ([1], [123], []))

    def test_closed_draft_pending_comment_is_not_processed(self):
        comment = {"id": 123, "user": "github-actions[bot]", "created_at": "2027-01-02T00:00:00Z",
                   "body": dn.MARKER + "\n" + dn.PENDING}
        for labels in ([], [dn.LABEL]):
            with self.subTest(labels=labels):
                f = Fake([pr(1, labels=labels)], {1: [comment]})
                snapshots = iter([f.prs, []])
                f.fetch = lambda repo: next(snapshots)
                f.run()
                self.assertEqual((f.labeled, f.finished, f.posted, f.unlabeled), ([], [], [], []))

    def test_exempt_label_and_ready_pr_skipped(self):
        f = Fake([pr(1, labels=["keep-open"]), pr(2, draft=False)])
        f.run()
        self.assertEqual(f.posted, [])

    def test_exactly_21_days_counts(self):
        f = Fake([pr(1, "2027-01-11T00:00:00Z"), pr(2, "2027-01-11T00:00:01Z")])
        f.run()
        self.assertEqual(f.posted, [1])

    def test_limit_20_oldest_first(self):
        prs = [pr(i, f"2027-01-{1 + i % 9:02d}T00:00:00Z") for i in range(1, 22)]
        f = Fake(prs)
        f.run()
        self.assertEqual(len(f.posted), 20)
        picked = {p["updatedAt"] for p in dn.select(prs, NOW, 21, 20)}
        self.assertEqual(max(picked), "2027-01-09T00:00:00Z")

    def test_dry_run_changes_nothing(self):
        f = Fake([pr(1), pr(2, draft=False, labels=["draft-stale"])])
        f.run(dry=True)
        self.assertEqual((f.posted, f.unlabeled), ([], []))

    def test_label_removed_when_ready(self):
        f = Fake([pr(1, draft=False, labels=["draft-stale"])])
        f.run()
        self.assertEqual(f.unlabeled, [1])

    def test_label_removed_when_author_answers(self):
        c = [{"user": "bot", "created_at": "2027-01-10T00:00:00Z", "body": dn.MARKER},
             {"user": "alice", "created_at": "2027-01-11T00:00:00Z", "body": "still on it"}]
        f = Fake([pr(1, "2027-01-11T00:00:00Z", labels=["draft-stale"])], {1: c})
        f.run()
        self.assertEqual(f.unlabeled, [1])

    def test_label_kept_when_nobody_answered(self):
        c = [{"user": "bot", "created_at": "2027-01-10T00:00:00Z", "body": dn.MARKER}]
        f = Fake([pr(1, labels=["draft-stale"])], {1: c})
        f.run()
        self.assertEqual(f.unlabeled, [])

    def test_other_user_does_not_count_as_author_reply(self):
        c = [{"user": "bot", "created_at": "2027-01-10T00:00:00Z", "body": dn.MARKER},
             {"user": "bob", "created_at": "2027-01-11T00:00:00Z", "body": "still on it"}]
        f = Fake([pr(1, labels=["draft-stale"])], {1: c})
        f.run()
        self.assertEqual(f.unlabeled, [])

    def test_selected_prs_no_longer_open_drafts_are_skipped(self):
        f = Fake([pr(1), pr(2), pr(3)])
        snapshots = iter([f.prs, [pr(1, draft=False), pr(3)]])
        f.fetch = lambda repo: next(snapshots)
        f.run()
        self.assertEqual(f.posted, [3])

    def test_ready_draft_does_not_consume_limit(self):
        f = Fake([pr(1), pr(2), pr(3)])
        snapshots = iter([f.prs, [pr(1, draft=False), pr(2), pr(3)]])
        f.fetch = lambda repo: next(snapshots)
        f.run(limit=1)
        self.assertEqual(f.posted, [2])

    def test_completed_pending_nudge_skips_later_unlabeled_draft_at_limit(self):
        comment = {"id": 123, "user": "github-actions[bot]", "created_at": "2027-01-02T00:00:00Z",
                   "body": dn.MARKER + "\n" + dn.PENDING}
        f = Fake([pr(1), pr(2)], {1: [comment]})
        comments = f.comments

        def fetch_comments(repo, number):
            if number == 2:
                raise TimeoutExpired("fake comments", 120)
            return comments(repo, number)

        f.comments = fetch_comments
        self.assertEqual(f.run(limit=1), 0)
        self.assertEqual((f.labeled, f.finished, f.posted), ([1], [123], []))

    def test_never_closes(self):
        src = (ROOT / "tools/draft_nudge.py").read_text()
        for word in ("close", "pr\", \"edit"):
            self.assertNotIn("--" + word, src)
            self.assertNotIn('"state": "closed"', src)


if __name__ == "__main__":
    unittest.main()
