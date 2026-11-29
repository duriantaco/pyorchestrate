from contextlib import closing
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from stagehands.errors import OrchestrateError
from stagehands.store import Store
from stagehands.workspace import Workspace, _git


@unittest.skipUnless(shutil.which("git"), "Git is required to provision worktrees")
class MultiRepoStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = root / "state"
        self.store = self.enterContext(closing(Store(self.home)))
        self.paths = {}
        self.commits = {}
        for alias in ("web", "api", "docs"):
            repo = root / alias
            repo.mkdir()
            _git(repo, "init", "-qb", "main")
            (repo / "file.txt").write_text(f"{alias} source\n")
            _git(repo, "add", "file.txt")
            self.commits[alias] = self._commit(repo, f"Initial {alias}")
            self.paths[alias] = repo
            self.store.add_repo(alias, repo)
        self.store.new_task("feature")

    def _commit(self, repo, message):
        _git(repo, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
             "commit", "--allow-empty", "-qm", message)
        return _git(repo, "rev-parse", "HEAD").decode().strip()

    def test_only_one_role_provisions_sibling_worktrees_with_per_repo_setup(self):
        self.store.configure_repo_commands("api", setup="true")
        multi = self.store.add_role("feature/multi", "codex", "web", extra_repos=["docs", "api"])
        other = self.store.add_role("feature/single", "codex", "web")
        checkouts = self.store.ensure_worktrees(multi)
        root = Path(self.store.role_cwd(multi, checkouts[0]))
        self.assertEqual(multi["extra_repos"], ["docs", "api"])
        self.assertEqual([row["repo"] for row in checkouts], ["web", "docs", "api"])
        self.assertEqual(len({row["branch"] for row in checkouts}), 1)
        for tree in checkouts:
            alias = tree["repo"]
            self.assertEqual(Path(tree["path"]), root / alias)
            self.assertEqual(tree["repo_path"], str(self.paths[alias]))
            self.assertEqual(tree["base_ref"], self.commits[alias])
            self.assertEqual(self.store.worktree(multi["id"], repo=alias), tree)
        self.assertEqual(checkouts[0], self.store.worktree(multi["id"]))
        self.assertEqual(checkouts[2]["setup_pending"], 1)
        self.assertIsNone(self.store.workspace_command(checkouts[1], "setup"))
        self.assertEqual(self.store.workspace_command(checkouts[2], "setup"), "true")
        (root / "api" / "file.txt").write_text("Edit in task worktree\n")
        self.assertTrue(self.store.worktree_changes(multi["id"], repo="api")["dirty"])
        self.assertFalse(self.store.worktree_changes(multi["id"])["dirty"])
        self.assertEqual((self.paths["api"] / "file.txt").read_text(), "api source\n")
        legacy = self.store.ensure_worktree(other)
        self.assertEqual(self.store.role_cwd(other, legacy), legacy["path"])
        self.assertEqual(other["extra_repos"], [])

    def test_partial_provision_reuses_a_reserved_branch_and_original_bases_after_restart(self):
        role = self.store.add_role("feature/coder", "codex", "web", extra_repos=["api", "docs"])
        original = Workspace.create

        def fail_api(tree, **kwargs):
            if tree.path.name == "api":
                _git(tree.repo, "branch", tree.branch, tree.base)
                raise OrchestrateError("Simulated interrupted worktree creation")
            original(tree, **kwargs)

        with patch.object(Workspace, "create", fail_api), self.assertRaisesRegex(OrchestrateError, "interrupted"):
            self.store.ensure_worktrees(role)
        saved = self.store.worktrees(role["id"])
        self.assertEqual([tree["provisioned"] for tree in saved], [1, 0, 0])
        root = Path(self.store.role_cwd(role, saved[0]))
        (root / "web" / "file.txt").write_text("Keep this edit\n")
        self._commit(self.paths["api"], "Move source after reservation")
        self.store.rename_task("feature", "renamed")

        with closing(Store(self.home)) as reopened:
            current = reopened.role("renamed/coder")
            trees = reopened.ensure_worktrees(current)
            self.assertEqual(trees, [{**tree, "provisioned": 1} for tree in saved])
            self.assertEqual(Path(reopened.role_cwd(current, trees[0])), root)
        self.assertEqual((root / "web" / "file.txt").read_text(), "Keep this edit\n")
        self.assertEqual(_git(root / "api", "rev-parse", "HEAD").decode().strip(), self.commits["api"])

    def test_role_binding_validates_aliases_and_checkout_mode(self):
        for extras, worktree, message in (
            (["web"], "new", "duplicates"),
            (["api", "API"], "new", "duplicates"),
            (["unregistered"], "new", "Unknown repository"),
            (["api"], "existing", "managed worktrees"),
        ):
            with self.subTest(extras=extras, worktree=worktree), self.assertRaisesRegex(OrchestrateError, message):
                self.store.add_role("feature/coder", "codex", "web", extra_repos=extras, worktree=worktree)
        self.assertIsNone(self.store.find_role("feature/coder"))
        original = self.store.add_role("feature/coder", "codex", "web")
        added = self.store.reconfigure_role(original["selector"], extra_repos=["api"])
        self.assertEqual(added["extra_repos"], ["api"])
        with self.assertRaisesRegex(OrchestrateError, "cannot be shared"):
            self.store.add_role("feature/reviewer", "codex", checkout_of=original["selector"], access="read")
        cleared = self.store.reconfigure_role(original["selector"], extra_repos=[])
        self.assertEqual(cleared["extra_repos"], [])

    def test_provisioned_workspace_is_never_replaced_after_a_root_move(self):
        role = self.store.add_role("feature/coder", "codex", "web", extra_repos=["api"])
        checkout = self.store.ensure_worktree(role)
        root = Path(self.store.role_cwd(role, checkout))
        moved = root.with_name("moved")
        root.rename(moved)
        root.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(OrchestrateError, "workspace directory is unavailable"):
            self.store.ensure_worktrees(role)
        self.assertTrue(root.is_symlink())
        self.assertEqual(self.store.worktree(role["id"]), checkout)
