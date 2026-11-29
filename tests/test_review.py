"""Exercise checkout review against a real worktree and a scripted GitHub response."""

import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from stagehands.errors import OrchestrateError
from stagehands.review import inspect_review, review_summary
from stagehands.store import Store
from stagehands.workspace import _git


@unittest.skipUnless(shutil.which("git"), "Git is required to provision review worktrees")
class ReviewTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        repository = root / "repo"
        repository.mkdir()
        _git(repository, "init", "-q", "-b", "main")
        for config, value in (("user.name", "Tester"), ("user.email", "test@example.com")):
            _git(repository, "config", config, value)
        (repository / "app.txt").write_text("start\n", encoding="utf-8")
        _git(repository, "add", "app.txt")
        _git(repository, "commit", "-qm", "Initial")
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.store.add_repo("app", repository)
        self.store.new_task("ship")
        self.role = self.store.add_role("ship/coder", "codex", "app")
        checkout = self.store.ensure_worktree(self.role)
        self.path = Path(checkout["path"])
        self.base = checkout["base_ref"]

    def changes(self):
        return self.store.worktree_changes(self.role["id"])

    def test_committed_staged_unstaged_and_untracked_are_visible(self):
        app = self.path / "app.txt"
        app.write_text("commit\n", encoding="utf-8")
        _git(self.path, "add", "app.txt")
        _git(self.path, "commit", "-qm", "Change")
        app.write_text("staged\n", encoding="utf-8")
        _git(self.path, "add", "app.txt")
        app.write_text("commit\n\x1b[2J\n", encoding="utf-8")
        (self.path / "notes.txt").write_text("untracked content\n", encoding="utf-8")

        with patch("stagehands.review._github_status") as lookup:
            report = inspect_review(self.changes())
        lookup.assert_not_called()
        self.assertEqual(report["base"], self.base)
        self.assertEqual(report["head"], _git(self.path, "rev-parse", "HEAD").decode().strip())
        self.assertTrue(report["dirty"])
        self.assertEqual(report["untracked"], ["notes.txt"])
        self.assertEqual(report["ci"]["state"], "not_requested")
        for line in ("Committed changes", "+commit", "Staged changes", "+staged", "Unstaged changes", "-staged"):
            self.assertIn(line, report["diff"])
        self.assertNotIn("\x1b", report["diff"])
        self.assertNotIn("untracked content", report["diff"])
        self.assertIn("  notes.txt", review_summary(report))

    def test_preview_truncates_large_diff(self):
        (self.path / "app.txt").write_text("hello\n" * 1000, encoding="utf-8")
        with patch("stagehands.review._DIFF_LIMIT", 200):
            report = inspect_review(self.changes())
        self.assertTrue(report["truncated"])
        self.assertLessEqual(len(report["diff"].encode()), 200)
        self.assertIn("Diff preview is truncated.", review_summary(report))

    def test_check_results_are_labeled_with_the_pr_revision(self):
        changes = self.changes()
        changes["dirty"] = True
        for revision, state in ((changes["head"], "current"), ("f" * 40, "stale")):
            with self.subTest(state=state):
                payload = {
                    "number": 7, "title": "Fix checkout", "url": "https://github.com/org/repo/pull/7",
                    "state": "OPEN", "headRefOid": revision, "statusCheckRollup": [
                        {"name": "Build", "conclusion": "FAILURE", "status": "COMPLETED"},
                        {"context": "Test", "state": "PENDING"},
                    ],
                }
                output = subprocess.CompletedProcess([], 0, stdout=json.dumps(payload).encode(), stderr=b"")
                with patch("stagehands.review.subprocess.run", return_value=output) as gh:
                    report = inspect_review(changes, include_ci=True)
                self.assertEqual(gh.call_args.args[0][:3], ["gh", "pr", "view"])
                self.assertEqual(gh.call_args.kwargs["cwd"], str(self.path))
                self.assertEqual(report["ci"]["state"], state)
                self.assertEqual(report["ci"]["pr"]["head"], revision)
                lines = review_summary(report)
                self.assertIn(f"PR checks for commit {revision}", lines)
                self.assertIn("  FAILURE · Build", lines)
                self.assertIn("  PENDING · Test", lines)
                self.assertIn("Local uncommitted changes are outside these checks.", lines)
                self.assertEqual("The PR checks are for a different commit than local HEAD." in lines, state == "stale")

    def test_no_pr_and_missing_cli_are_distinct(self):
        changes = self.changes()
        no_pr = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"no pull requests found for branch")
        with patch("stagehands.review.subprocess.run", return_value=no_pr):
            report = inspect_review(changes, include_ci=True)
        self.assertEqual(report["ci"]["state"], "no_pr")
        with patch("stagehands.review.subprocess.run", side_effect=FileNotFoundError):
            report = inspect_review(changes, include_ci=True)
        self.assertEqual(report["ci"]["state"], "unavailable")
        self.assertIn("GitHub CLI (gh) is unavailable.", review_summary(report))
        with self.assertRaisesRegex(OrchestrateError, "no checkout"):
            inspect_review(None)
