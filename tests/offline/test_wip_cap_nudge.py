"""Offline unit tests for tools/wip_cap_nudge.py (#4365)."""
import unittest

from tools.wip_cap_nudge import run, select_targets


class WipCapNudgeTests(unittest.TestCase):
    def test_select_targets_ignores_drafts_and_at_or_below_cap(self):
        prs = [
            {"number": 1, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 2, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
            {"number": 3, "author": "alice", "isDraft": True, "createdAt": "2026-12-28T03:00:00Z"},
            {"number": 4, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 5, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
            {"number": 6, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T03:00:00Z"},
        ]
        targets = select_targets(prs, cap=2, limit=10)
        self.assertEqual(targets, [("bob", 3, 6, [6, 5, 4])])

    def test_run_skips_author_with_existing_marker_and_respects_dry(self):
        prs = [
            {"number": 10, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 11, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
            {"number": 20, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 21, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
        ]
        posted = []

        def check_marker(_repo, pr_num):
            return pr_num == 10

        def do_post(_repo, pr_num, count, cap):
            posted.append((pr_num, count, cap))

        n_dry = run(
            "nvdriver/nvdriver",
            cap=1,
            limit=10,
            dry=True,
            fetch=lambda _r: prs,
            check_marker=check_marker,
            do_post=do_post,
        )
        self.assertEqual(n_dry, 1)
        self.assertEqual(posted, [])

        n_live = run(
            "nvdriver/nvdriver",
            cap=1,
            limit=10,
            dry=False,
            fetch=lambda _r: prs,
            check_marker=check_marker,
            do_post=do_post,
        )
        self.assertEqual(n_live, 1)
        self.assertEqual(posted, [(21, 2, 1)])


if __name__ == "__main__":
    unittest.main()
