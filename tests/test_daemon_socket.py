"""Exercise the real Unix daemon lifecycle on hosts that allow socket binding."""

from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from uuid import uuid4

from stagehands.runtime import socket_path
from test_continuity import _CODEX_FIXTURE


class UnixDaemonTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="stagehands-test-", dir="/tmp"))
        self.root = Path(directory).resolve()
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(self.root / "probe"))
            except OSError as error:
                if (
                    error.errno in (errno.EACCES, errno.EPERM)
                    and os.environ.get("STAGEHANDS_REQUIRE_UNIX_SOCKET") != "1"
                ):
                    self.skipTest(f"environment blocks Unix socket binding: {error}")
                raise
        self.state = self.root / "state"
        self.env = dict(os.environ, STAGEHANDS_HOME=str(self.state))
        installed = shutil.which("stagehands")
        self.command = [installed] if installed else [sys.executable, "-m", "stagehands"]
        self.addCleanup(self.call, "daemon", "stop")

    def call(self, *args, text=None):
        result = subprocess.run(
            [*self.command, *args, "--json"], env=self.env, input=text,
            capture_output=True, text=True, timeout=55,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_concurrent_start_and_orderly_restart(self):
        with ExitStack() as processes:
            starters = [
                processes.enter_context(subprocess.Popen(
                    [*self.command, "daemon", "start", "--json"], env=self.env, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ))
                for _ in range(2)
            ]
            pids = set()
            for starter in starters:
                stdout, stderr = starter.communicate(timeout=15)
                self.assertEqual(starter.returncode, 0, stderr)
                pids.add(json.loads(stdout)["pid"])
        self.assertEqual(len(pids), 1)
        endpoint = socket_path(self.state)
        self.assertEqual(stat.S_IMODE(endpoint.lstat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(endpoint.parent.lstat().st_mode), 0o700)
        self.assertEqual(self.call("daemon", "stop")["state"], "stopped")
        self.assertEqual(self.call("daemon", "status")["state"], "stopped")
        self.assertNotIn(self.call("daemon", "start")["pid"], pids)

    def wait_for_turn(self, role, turn, after=0):
        chunks = []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for event in self.call("watch", role, "--after", str(after)):
                self.assertGreater(event["seq"], after)
                after = event["seq"]
                if event["turn_id"] != turn:
                    continue
                if event["event"] == "item.agent_message.delta":
                    chunks.append(event["payload"]["delta"])
                if event["event"] == "turn.completed":
                    return "".join(chunks), after
                self.assertNotIn(event["event"], ("turn.failed", "turn.interrupted"), event)
            time.sleep(0.05)
        self.fail(f"{role} turn {turn} did not finish")

    @unittest.skipUnless(shutil.which("git"), "Git is required for worktree setup")
    def test_installed_cli_continuity_over_named_unix_socket(self):
        repo = self.root / "test repo"
        provider_home = self.root / "provider data"
        bin_dir = self.root / "bin"
        for path in (repo, provider_home, bin_dir):
            path.mkdir()
        executable = bin_dir / "codex"
        executable.write_text(_CODEX_FIXTURE, encoding="utf-8")
        executable.chmod(0o700)
        self.env["CODEX_HOME"] = str(provider_home)
        self.env["PATH"] = os.pathsep.join((str(bin_dir), self.env.get("PATH", "")))

        subprocess.run(["git", "init", "-qb", "main", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "Initial"],
            check=True,
        )
        self.call("repo", "add", "cli", str(repo))
        self.assertEqual(self.call("ps"), [])
        first_pid = self.call("daemon", "status")["pid"]
        names = ["alpha/implementer", "beta/implementer"]
        original = {}
        for name in names:
            phrase = uuid4().hex
            session = self.call("up", name, "--repo", "cli", "--provider", "codex", "--prompt", phrase)
            output, cursor = self.wait_for_turn(name, session["turn"]["id"])
            self.assertEqual(output, "Remembered " + phrase)
            self.call("down", name)
            original[name] = (session, output, cursor)

        self.call("daemon", "stop")
        self.assertNotEqual(self.call("daemon", "start")["pid"], first_pid)
        self.call("task", "rename", "alpha", "renamed")
        renamed = ["renamed/implementer", names[1]]
        self.assertEqual({row["state"] for row in self.call("ps")}, {"stopped"})
        for first, current in zip(reversed(names), reversed(renamed)):
            session, output, cursor = original[first]
            resumed = self.call("resume", current, "--detach")
            self.assertEqual(resumed["native_id"], session["native_id"])
            self.assertEqual(resumed["worktree"]["path"], session["worktree"]["path"])
            turn = self.call("send", current, "--stdin", "--request-id", "recall", text="Recall.")
            duplicate = self.call("send", current, "--stdin", "--request-id", "recall", text="Recall.")
            self.assertEqual(duplicate["id"], turn["id"])
            recalled, _ = self.wait_for_turn(current, turn["id"], cursor)
            self.assertEqual(recalled, output)
