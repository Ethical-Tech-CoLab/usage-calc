import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from usagecalc.github_history import _year_windows
from usagecalc.personal import (merge_portfolio, normalize_github_remote,
                                scan_checkouts)


class RemoteTest(unittest.TestCase):
    def test_normalizes_https_and_ssh(self):
        self.assertEqual(
            normalize_github_remote("https://github.com/Owner/Repo.git"),
            "Owner/Repo")
        self.assertEqual(
            normalize_github_remote("git@github.com:Owner/Repo.git"),
            "Owner/Repo")

    def test_rejects_non_github_remote(self):
        self.assertIsNone(normalize_github_remote(
            "https://dev.azure.com/org/project/_git/repo"))

    @mock.patch("usagecalc.personal._git")
    def test_scan_finds_normal_git_directory(self, git):
        git.side_effect = [
            "https://github.com/example/repo.git",
            "main",
        ]
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "repo"))
            os.mkdir(os.path.join(root, "repo", ".git"))
            rows = scan_checkouts([root])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["github"], "example/repo")


class WindowTest(unittest.TestCase):
    def test_windows_cover_creation_through_now_without_crossing_years(self):
        now = dt.datetime(2026, 9, 6, tzinfo=dt.timezone.utc)
        rows = list(_year_windows("2024-06-01T00:00:00Z", now=now))
        self.assertEqual(rows[0][0].date(), dt.date(2024, 6, 1))
        self.assertEqual(rows[-1][1], now)
        self.assertEqual([r[0].year for r in rows], [2024, 2025, 2026])
        self.assertTrue(all(a.year == b.year for a, b in rows))


class PortfolioTest(unittest.TestCase):
    def test_includes_checkout_without_session_or_github_contribution(self):
        local = {
            "workspaces": [],
            "checkouts": {"rows": [{
                "kind": "github", "name": "org/checkout-only", "head": "main",
            }]},
        }
        github = {"accounts": [{"login": "personal", "repositories": []}]}
        rows = merge_portfolio(local, github)
        self.assertEqual([r["name"] for r in rows], ["org/checkout-only"])
        self.assertTrue(rows[0]["local_checkout"])
        self.assertFalse(rows[0]["github_visible"])

    def test_keeps_local_only_repository_as_unknown_github_visibility(self):
        local = {
            "workspaces": [{
                "kind": "github", "name": "work/private", "requests": 12,
                "tokens": 50, "usd": 1.25, "sessions": 1,
                "first_usage": "2026-01-01T00:00:00Z",
                "last_usage": "2026-01-02T00:00:00Z",
                "local_checkout": True,
            }],
            "checkouts": {"rows": []},
        }
        github = {"accounts": [{
            "login": "personal", "repositories": [],
        }]}
        rows = merge_portfolio(local, github)
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["github_visible"])
        self.assertIsNone(rows[0]["private"])
        self.assertEqual(rows[0]["copilot_requests"], 12)

    def test_joins_github_and_local_evidence_case_insensitively(self):
        local = {
            "workspaces": [{
                "kind": "github", "name": "Owner/Repo", "requests": 4,
                "tokens": 20, "usd": .5, "sessions": 1,
                "first_usage": "2026-01-01T00:00:00Z",
                "last_usage": "2026-01-02T00:00:00Z",
                "local_checkout": True,
            }],
            "checkouts": {"rows": []},
        }
        github = {"accounts": [{
            "login": "owner",
            "repositories": [{
                "nameWithOwner": "owner/repo", "url": "https://github.com/owner/repo",
                "isPrivate": False, "scope": "personal", "account": "owner",
                "commits": 3, "issues": 0, "pull_requests": 1, "reviews": 0,
            }],
        }]}
        rows = merge_portfolio(local, github)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["commits"], 3)
        self.assertEqual(rows[0]["copilot_requests"], 4)


if __name__ == "__main__":
    unittest.main()
