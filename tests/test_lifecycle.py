import asyncio
from contextlib import closing
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from stagehands.daemon import Service
from stagehands.errors import OrchestrateError
from stagehands.lifecycle import run_command
from stagehands.store import Store, _MIGRATIONS
from test_continuity import _CODEX_FIXTURE


@unittest.skipUnless(shutil.which("git"), "Git is required to create workspace fixtures")
class WorkspaceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = root / "repo"
        self.home = root / "state"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run([
            "git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "initial",
        ], check=True)
        self.store = self.open_store()
        self.store.add_repo("app", self.repo)
        self.store.new_task("task")

    def open_store(self):
        store = Store(self.home)
        self.addCleanup(store.close)
        return store

    async def test_setup_retries_on_the_same_worktree_and_is_shared(self):
        original = self.store.add_role("task/original", "codex", "app", worktree="existing")
        original_checkout = self.store.ensure_worktree(original)
        self.store.configure_repo_commands("app", setup="printf partial > setup; exit 7", run="pwd")
        self.assertIsNone(self.store.workspace_command(original_checkout, "setup"))

        builder = self.store.add_role("task/builder", "codex", "app")
        reviewer = self.store.add_role("task/reviewer", "claude", checkout_of="task/builder", access="read")
        checkout = self.store.ensure_worktree(builder)
        shared = self.store.ensure_worktree(reviewer)
        self.assertEqual(checkout["id"], shared["id"])
        path = Path(checkout["path"])
        result = await run_command(self.store.workspace_command(checkout, "setup"), path)
        self.assertEqual(result["exit_code"], 7)
        self.assertEqual((path / "setup").read_text(), "partial")

        reopened = self.open_store()
        reopened.configure_repo_commands("app", setup="printf complete > setup")
        self.assertEqual(reopened.configure_repo_commands("app")["run"], "pwd")
        result = await run_command(reopened.workspace_command(shared, "setup"), path)
        self.assertEqual(result["exit_code"], 0)
        reopened.mark_workspace_setup_complete(shared["id"])
        self.assertIsNone(reopened.workspace_command(checkout, "setup"))
        self.assertEqual((path / "setup").read_text(), "complete")
        self.assertEqual(
            (await run_command(reopened.workspace_command(checkout, "run"), path))["output"].strip(), str(path),
        )
        self.assertIsNone(reopened.configure_repo_commands("app", setup="")["setup"])
        self.assertEqual(reopened.repo_commands("app")["run"], "pwd")

    def test_archive_preserves_dirty_checkout_history_and_automation_setting(self):
        role = self.store.add_role("task/builder", "codex", "app")
        checkout = self.store.ensure_worktree(role)
        marker = Path(checkout["path"]) / "dirty.txt"
        marker.write_text("preserve me", encoding="utf-8")
        with self.store.db:
            self.store.db.execute("UPDATE tasks SET automation_paused=1 WHERE label='task'")
        self.store.set_task_archived("task", archived=True)

        reopened = self.open_store()
        self.assertEqual(reopened.tasks(), [])
        self.assertEqual(reopened.roles("task"), [])
        self.assertEqual(reopened.tasks(include_archived=True)[0]["lifecycle"], "archived")
        self.assertEqual(reopened.roles("task", include_archived=True)[0]["id"], role["id"])
        self.assertEqual(reopened.role("task/builder")["task_lifecycle"], "archived")
        with self.assertRaisesRegex(OrchestrateError, "archived"):
            reopened.ensure_worktree(role)
        with self.assertRaisesRegex(OrchestrateError, "archived"):
            reopened.add_role("task/another", "codex", "app")
        reopened.set_task_archived("task", archived=True)
        restored = reopened.set_task_archived("task", archived=False)
        self.assertEqual(restored["automation_paused"], 1)
        self.assertEqual(reopened.ensure_worktree(role)["id"], checkout["id"])
        self.assertEqual(marker.read_text(encoding="utf-8"), "preserve me")
        self.assertEqual([entry["event"] for entry in reopened.events() if entry["event"].startswith("task.")], [
            "task.created", "task.archived", "task.restored",
        ])

    async def test_daemon_retries_setup_then_restores_the_exact_session(self):
        history = self.repo.parent / "native"
        bin_dir = self.repo.parent / "bin"
        history.mkdir()
        bin_dir.mkdir()
        codex = bin_dir / "codex"
        codex.write_text(_CODEX_FIXTURE, encoding="utf-8")
        codex.chmod(0o700)
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "CODEX_HOME": str(history),
        }))
        service = Service(self.home)
        self.addAsyncCleanup(service.close)
        dispatch = service.dispatch
        selector = {"selector": "task/builder"}
        await dispatch("repo.commands", {"alias": "app", "setup": "touch attempted; exit 7", "run": "cat prepared"})
        await dispatch("role.add", {**selector, "provider": "codex", "repo": "app"})
        with self.assertRaisesRegex(OrchestrateError, "Workspace setup exited 7"):
            await dispatch("session.up", selector)
        failed = await dispatch("session.inspect", selector)
        checkout = Path(failed["worktree"]["path"])
        self.assertTrue((checkout / "attempted").exists())
        self.assertIsNone(failed["session_id"])

        await dispatch("repo.commands", {"alias": "app", "setup": "printf . >> prepared"})
        started = await dispatch("session.up", selector)
        self.assertEqual(started["worktree"]["path"], str(checkout))
        self.assertEqual((await dispatch("role.run", selector))["output"], ".")
        self.assertIn(started["session_id"], service.providers)

        archived = await dispatch("task.archive", {"label": "task"})
        self.assertEqual(archived["lifecycle"], "archived")
        self.assertNotIn(started["session_id"], service.providers)
        self.assertEqual(await dispatch("ps", {}), [])
        self.assertEqual(await dispatch("task.list", {}), [])
        self.assertEqual(await dispatch("task.list", {"include_archived": True}), [archived])
        for operation in ("session.up", "session.resume", "role.run"):
            with self.subTest(operation=operation), self.assertRaisesRegex(OrchestrateError, "archived"):
                await dispatch(operation, selector)

        await dispatch("task.restore", {"label": "task"})
        self.assertEqual((await dispatch("ps", {}))[0]["state"], "stopped")
        resumed = await dispatch("session.resume", selector)
        self.assertEqual(resumed["session_id"], started["session_id"])
        self.assertEqual(resumed["native_id"], started["native_id"])
        self.assertEqual((checkout / "prepared").read_text(encoding="utf-8"), ".")


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_output_is_bounded_and_nonzero_exit_is_reported(self):
        with TemporaryDirectory() as root:
            python = shlex.quote(sys.executable)
            result = await run_command(
                f"{python} -c 'import sys; print(\"x\" * 90000, flush=True); print(\"end\", file=sys.stderr); sys.exit(3)'",
                Path(root),
            )
            self.assertEqual(result["exit_code"], 3)
            self.assertTrue(result["output"].startswith("[Earlier output truncated]\n"))
            self.assertTrue(result["output"].endswith("end\n"))

    async def test_timeout_stops_the_command_group(self):
        with TemporaryDirectory() as root:
            path = Path(root)
            result = await run_command("(sleep .4; touch late) & wait", path, timeout=.05)
            self.assertIsNone(result["exit_code"])
            self.assertTrue(result["timed_out"])
            await asyncio.sleep(.5)
            self.assertFalse((path / "late").exists())


class LifecycleMigrationTests(unittest.TestCase):
    def test_saved_workspace_uses_no_retroactive_setup_after_migration(self):
        with TemporaryDirectory() as root:
            home = Path(root)
            with closing(sqlite3.connect(home / "state.sqlite3")) as db:
                version = 7
                for migration in _MIGRATIONS[:version]:
                    db.executescript(migration)
                db.executescript(f"""
                PRAGMA user_version = {version};
                INSERT INTO repositories VALUES ('repo', 'app', '/old', '/old/.git', NULL, NULL);
                INSERT INTO tasks(id, label) VALUES ('task', 'saved');
                INSERT INTO task_worktrees VALUES ('checkout', 'task', 'repo', 'feature', 'base', '/tree', 1, 1);
                """)
            store = Store(home)
            try:
                store.configure_repo_commands("app", setup="true")
                self.assertIsNone(store.workspace_command({"id": "checkout", "path": "/tree"}, "setup"))
                self.assertEqual(store.tasks()[0]["label"], "saved")
            finally:
                store.close()
