import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from stagehands.errors import OrchestrateError
from stagehands.sessions import SessionManager
from stagehands.team import load_team


ROOT = Path(__file__).resolve().parents[1]


class CliTestCase(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve()
        self.home = self.root / "state"
        self.checkout = self.root / "checkout with spaces"
        self.checkout.mkdir()
        self.env = dict(os.environ, STAGEHANDS_HOME=str(self.home))
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)

    def cli(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, "-m", "stagehands.prototype", *args],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=10,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.checkout), *args],
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout

    def init_repo(self):
        self.git("init", "-b", "main")
        (self.checkout / "tracked.txt").write_text("original\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Initial")


class CliTests(CliTestCase):
    def test_help_exposes_session_commands(self):
        output = self.cli("--help").stdout
        for command in ("new", "list", "status", "attach", "send", "capture", "start", "stop",
                        "remove", "team", "board", "gate"):
            with self.subTest(command=command):
                self.assertIn(command, output)

    def test_team_plan_reads_assignments_without_a_tmux_server(self):
        manifest = self.root / "team.toml"
        manifest.write_text(
            "repo = 'checkout with spaces'\nbase = 'main'\ninstructions = ['AGENTS.md']\n"
            "setup = 'scripts/setup-dev.sh'\n"
            "[[agents]]\nname = 'tests'\nagent = 'claude'\nrole = 'Test engineer'\n"
            "task = 'Test empty results.'\n"
            "skills = ['.agents/skills/testing/SKILL.md']\n",
            encoding="utf-8",
        )
        output = self.cli("team", str(manifest), "--plan").stdout
        for value in (
            str(self.checkout), "scripts/setup-dev.sh", "tests  [claude]",
            "Test engineer", "Test empty results.", "SKILL.md",
        ):
            self.assertIn(value, output)
        assignment = load_team(manifest).agents[0]
        self.assertIn("Your role is Test engineer.", assignment.prompt)
        self.assertIn("run ./scripts/setup-dev.sh before starting your task", assignment.prompt)
        self.assertIn("scripts/setup-dev.sh", assignment.context_files)
        self.assertFalse(self.home.exists())


@unittest.skipUnless(shutil.which("git"), "git is required for worktree tests")
class ManagedWorktreeTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.init_repo()
        self.tmux = self.enterContext(patch("stagehands.sessions.Tmux", autospec=True)).return_value
        self.tmux.snapshot.return_value = ("running", None)
        self.manager = SessionManager(self.home)

    def test_worktree_stop_start_and_remove(self):
        command = (sys.executable, "-c", "print('hello')")
        session = self.manager.new(
            "sandbox", self.checkout, base="main", command=command,
            role="Test engineer", task="Check empty results.",
        )
        workspace = Path(session["path"])
        self.assertNotEqual(workspace, self.checkout)
        self.assertEqual((workspace / "tracked.txt").read_text(encoding="utf-8"), "original\n")
        self.assertEqual(self.git("branch", "--show-current").strip(), "main")
        self.tmux.launch.assert_called_once_with(session["id"], workspace, command)

        self.tmux.snapshot.return_value = ("stopped", None)
        self.manager.stop(session["name"])
        self.assertTrue(workspace.is_dir())
        self.manager.start(session["name"])
        self.assertEqual(self.tmux.launch.call_count, 2)
        saved = self.manager.status(session["name"])
        self.assertEqual(saved["role"], "Test engineer")
        self.assertEqual(saved["task"], "Check empty results.")

        self.manager.remove(session["name"])
        self.assertFalse(workspace.exists())
        self.assertEqual(self.manager.list(), [])

    def test_launch_failure_removes_worktree_and_record(self):
        self.tmux.launch.side_effect = OrchestrateError("tmux launch failed")
        initial_worktrees = self.git("worktree", "list", "--porcelain")

        with self.assertRaisesRegex(OrchestrateError, "tmux launch failed"):
            self.manager.new("failed", self.checkout, command=(sys.executable, "--version"))

        session_id, workspace, _ = self.tmux.launch.call_args.args
        self.tmux.stop.assert_called_once_with(session_id)
        self.assertFalse(workspace.exists())
        self.assertEqual(self.git("worktree", "list", "--porcelain"), initial_worktrees)
        self.assertEqual(self.manager.list(), [])

    def test_remove_keeps_a_session_with_uncommitted_files_running(self):
        session = self.manager.new("dirty", self.checkout, command=(sys.executable, "--version"))
        workspace = Path(session["path"])
        (workspace / "untracked.txt").write_text("agent work", encoding="utf-8")

        with self.assertRaisesRegex(OrchestrateError, "modified or untracked"):
            self.manager.remove(session["name"])

        self.tmux.stop.assert_not_called()
        self.assertEqual(self.manager.status(session["name"])["status"], "running")
        self.assertTrue((workspace / "untracked.txt").exists())

    def test_gate_uses_workspace_and_propagates_skylos_verdict(self):
        session = self.manager.new("gated", self.checkout, command=(sys.executable, "--version"))
        scanner = self.root / "skylos"
        scanner.write_text(
            '#!/bin/sh\npwd -P\nprintf "%s\\n" "$@"\nexit 2\n', encoding="utf-8"
        )
        scanner.chmod(0o700)
        self.env["PATH"] = os.pathsep.join((str(self.root), self.env["PATH"]))

        result = self.cli("gate", session["name"], ok=False)

        self.assertEqual(result.returncode, 2)
        self.assertEqual(Path(result.stdout.splitlines()[0]), Path(session["path"]))
        self.assertIn(f"--diff={session['base']}", result.stdout.splitlines())
        self.assertIn("--gate", result.stdout.splitlines())
        self.assertIn("--no-upload", result.stdout.splitlines())


@unittest.skipUnless(shutil.which("tmux"), "tmux is required for integration tests")
class CliIntegrationTests(CliTestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix="stagehands-socket-", dir="/tmp") as directory:
            with socket.socket(socket.AF_UNIX) as listener:
                try:
                    listener.bind(str(Path(directory) / "socket"))
                except PermissionError as error:
                    raise unittest.SkipTest("environment blocks tmux Unix sockets") from error

    def session(self, name, command, *flags):
        self.addCleanup(self.cli, "stop", name, ok=False)
        result = self.cli(
            "new", name, "--repo", str(self.checkout), "--json", *flags,
            "--", sys.executable, "-u", "-c", command,
        )
        return json.loads(result.stdout)

    def status(self, name):
        return json.loads(self.cli("status", name, "--json").stdout)

    def wait_for(self, read, matches):
        deadline = time.monotonic() + 5
        value = read()
        while not matches(value) and time.monotonic() < deadline:
            time.sleep(0.05)
            value = read()
        self.assertTrue(matches(value), f"Unexpected final value: {value!r}")
        return value

    def test_detached_sessions_capture_input_and_stop_independently(self):
        command = (
            "import sys\n"
            "print('ready')\n"
            "print(repr(sys.stdin.readline().rstrip('\\n')))\n"
            "sys.stdin.read()\n"
        )
        first = self.session("first", command, "--in-place")
        second = self.session("second", command, "--in-place")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(Path(first["path"]), self.checkout)
        self.assertEqual(first["status"], "running")
        sessions = json.loads(self.cli("list", "--json").stdout)
        self.assertEqual({session["name"] for session in sessions}, {"first", "second"})

        def capture():
            return self.cli("capture", "first").stdout

        self.wait_for(capture, lambda output: "ready" in output)
        message = "literal $HOME; quote ' x"
        self.cli("send", "first", "--", message)
        self.wait_for(capture, lambda output: repr(message) in output)

        self.cli("stop", "first")
        self.assertEqual(self.status("first")["status"], "stopped")
        self.assertEqual(self.status("second")["status"], "running")
        self.cli("start", "first")
        self.assertEqual(self.status("first")["status"], "running")

    def test_fast_exit_preserves_exit_code_and_terminal_output(self):
        self.session("failure", "print('before exit')\nraise SystemExit(7)", "--in-place")
        status = self.wait_for(lambda: self.status("failure"), lambda value: value["status"] == "exited")
        self.assertEqual(status["exit_code"], 7)
        self.assertIn("before exit", self.cli("capture", "failure", "--lines", "10").stdout)

    @unittest.skipUnless(shutil.which("git"), "git is required for worktree tests")
    def test_worktree_is_preserved_when_stopped_and_removed_explicitly(self):
        self.init_repo()
        session = self.session(
            "isolated", "import os, sys\nprint(os.getcwd())\nsys.stdin.read()", "--base", "main"
        )
        workspace = Path(session["path"])
        self.assertNotEqual(workspace, self.checkout)
        self.assertEqual((workspace / "tracked.txt").read_text(encoding="utf-8"), "original\n")
        self.assertTrue(session["branch"])
        self.assertEqual(self.git("branch", "--show-current").strip(), "main")
        self.wait_for(lambda: self.cli("capture", "isolated").stdout, lambda output: workspace.name in output)

        self.cli("stop", "isolated")
        self.assertTrue(workspace.is_dir())
        self.cli("remove", "isolated")
        self.assertFalse(workspace.exists())
        self.assertNotIn(str(workspace), self.git("worktree", "list", "--porcelain"))
        self.assertEqual(json.loads(self.cli("list", "--json").stdout), [])


if __name__ == "__main__":
    unittest.main()
