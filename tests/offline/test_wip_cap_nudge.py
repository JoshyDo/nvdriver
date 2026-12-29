"""Offline unit tests for tools/wip_cap_nudge.py (#4365)."""
import json
import unittest
from unittest.mock import patch

from tools.wip_cap_nudge import (
    BOT_LOGIN,
    MARKER,
    author_already_nudged,
    has_bot_marker,
    open_prs,
    run,
    select_targets,
)


class WipCapNudgeTests(unittest.TestCase):
    def test_paginated_counts_group_login_case_variants(self):
        pages = (
            [(6, "ALICE", False), (5, "Bob", False), (4, "alice", True)],
            [(3, "alice", False), (2, "BOB", False), (1, "Alice", False)],
        )
        output = "\n".join(
            "\n".join(json.dumps({"number": number, "author": author, "isDraft": draft})
                      for number, author, draft in page)
            for page in pages
        )
        with patch("tools.wip_cap_nudge._gh", return_value=output) as gh:
            prs = open_prs("owner/repo")
        self.assertIn("--paginate", gh.call_args.args[0])
        self.assertEqual(select_targets(prs, cap=2), [("alice", 3, 6)])

    def test_select_targets_ignores_drafts_and_at_or_below_cap(self):
        prs = [
            {"number": 1, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 2, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
            {"number": 3, "author": "alice", "isDraft": True, "createdAt": "2026-12-28T03:00:00Z"},
            {"number": 4, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 5, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
            {"number": 6, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T03:00:00Z"},
        ]
        self.assertEqual(select_targets(prs, cap=2), [("bob", 3, 6)])

    def test_limit_applies_to_eligible_nudges_without_starving_lower_ranked_authors(self):
        prs = [
            {"number": 10, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 11, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
            {"number": 12, "author": "alice", "isDraft": False, "createdAt": "2026-12-28T03:00:00Z"},
            {"number": 20, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 21, "author": "bob", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
            {"number": 30, "author": "carol", "isDraft": False, "createdAt": "2026-12-28T01:00:00Z"},
            {"number": 31, "author": "carol", "isDraft": False, "createdAt": "2026-12-28T02:00:00Z"},
        ]
        posted = []

        def is_nudged(_repo, author):
            return author == "alice"

        def do_post(_repo, pr_num, count, cap):
            posted.append((pr_num, count, cap))

        n_dry = run(
            "nvdriver/nvdriver",
            cap=1,
            limit=1,
            dry=True,
            fetch=lambda _r: prs,
            is_nudged=is_nudged,
            do_post=do_post,
        )
        self.assertEqual(n_dry, 1)
        self.assertEqual(posted, [])

        # With limit=1 and highest-count author (alice) already nudged, bob is nudged (not starved)
        # and carol is deferred to the next run.
        n_live = run(
            "nvdriver/nvdriver",
            cap=1,
            limit=1,
            dry=False,
            fetch=lambda _r: prs,
            is_nudged=is_nudged,
            do_post=do_post,
        )
        self.assertEqual(n_live, 1)
        self.assertEqual(posted, [(21, 2, 1)])

    def test_bot_marker_requires_bot_author_and_incomplete_search_fails_closed(self):
        self.assertFalse(has_bot_marker([{"user": "someone-else", "body": f"quote {MARKER}"}]))
        self.assertTrue(has_bot_marker([{"user": BOT_LOGIN, "body": f"hello\n{MARKER}"}]))

        incomplete = json.dumps({"incomplete_results": True, "items": []})
        self.assertTrue(
            author_already_nudged(
                "nvdriver/nvdriver", "alice", gh_fn=lambda _args: incomplete
            )
        )

        empty = json.dumps({"incomplete_results": False, "items": []})
        self.assertFalse(
            author_already_nudged("nvdriver/nvdriver", "alice", gh_fn=lambda _args: empty)
        )

        found = json.dumps({"incomplete_results": False, "items": [{"number": 99}]})
        self.assertFalse(
            author_already_nudged(
                "nvdriver/nvdriver",
                "alice",
                gh_fn=lambda _args: found,
                fetch_comments=lambda _r, _n: [{"user": "human", "body": MARKER}],
            )
        )
        self.assertTrue(
            author_already_nudged(
                "nvdriver/nvdriver",
                "alice",
                gh_fn=lambda _args: found,
                fetch_comments=lambda _r, _n: [{"user": BOT_LOGIN, "body": MARKER}],
            )
        )


if __name__ == "__main__":
    unittest.main()
