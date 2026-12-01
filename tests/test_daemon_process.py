"""Verify daemon restart and recovery across real processes using inherited test connections."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import time
import unittest
from uuid import uuid4

from test_continuity import _CODEX_FIXTURE


# The test harness supplies connected peers without binding a listening socket.
# Each peer still uses the production Service protocol and command entry point.
_DAEMON = dedent("""
    import asyncio
    import fcntl
    import os
    import socket
    import sys

    from stagehands.client import MAX_FRAME
    from stagehands.daemon import Service
    from stagehands.runtime import home, private_directory

    async def daemon(control):
        directory = private_directory(home())
        with (directory / 'daemon.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            service = Service(directory)
            loop = asyncio.get_running_loop()
            connections = set()

            async def serve_peer(peer):
                peer.setblocking(False)
                reader, writer = await asyncio.open_connection(sock=peer, limit=MAX_FRAME)
                await service.handle_client(reader, writer)

            def accept_peer():
                try:
                    message, fds, _, _ = socket.recv_fds(control, 1, 1)
                except BlockingIOError:
                    return
                if not message:
                    service.stopping.set()
                    return
                (fd,) = fds
                peer = socket.socket(fileno=fd)
                control.sendall(b'A')
                task = asyncio.create_task(serve_peer(peer))
                connections.add(task)
                task.add_done_callback(connections.discard)

            loop.add_reader(control.fileno(), accept_peer)
            control.sendall(b'R')
            try:
                await service.stopping.wait()
            finally:
                loop.remove_reader(control.fileno())
                handlers = tuple(connections)
                for handler in handlers:
                    handler.cancel()
                await asyncio.gather(*handlers, return_exceptions=True)
                await service.close()

    os.umask(0o077)
    with socket.socket(fileno=int(sys.argv[1])) as control:
        control.setblocking(False)
        asyncio.run(daemon(control))
""")

_CLI = dedent("""
    import runpy
    import socket
    import sys

    from stagehands.client import Client

    fd = int(sys.argv.pop(1))

    def connect(self):
        connection = socket.socket(fileno=fd)
        connection.settimeout(10)
        return connection

    Client._connect = connect
    runpy.run_module('stagehands', run_name='__main__')
""")

_HOLD_PROMPT = "Keep this fixture turn running."


@unittest.skipUnless(
    shutil.which("git") and hasattr(socket, "send_fds") and hasattr(socket, "recv_fds"),
    "Git and Unix file descriptor passing are required",
)
class DaemonProcessTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="stagehands-process-"))
        root = Path(directory).resolve()
        self.home = root / "state"
        self.native_dir = root / "native fixture"
        self.repo = root / "project repo"
        self.log = root / "daemon.log"
        bin_dir = root / "bin"
        for path in (self.native_dir, self.repo, bin_dir):
            path.mkdir()
        executable = bin_dir / "codex"
        codex = _CODEX_FIXTURE.replace(
            "    time.sleep(0.08)\n",
            f"    if prompt == {_HOLD_PROMPT!r}:\n"
            "        sys.stdin.read()\n"
            "        break\n"
            "    time.sleep(0.08)\n",
        )
        executable.write_text(codex, encoding="utf-8")
        executable.chmod(0o700)
        self.env = dict(
            os.environ,
            PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            STAGEHANDS_HOME=str(self.home),
            CODEX_HOME=str(self.native_dir),
        )
        (self.repo / "readme.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "init", "-qb", "main"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "readme.txt"], check=True)
        subprocess.run([
            "git", "-C", str(self.repo), "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "initial",
        ], check=True)
        self.process = None
        self.control = None
        self.addCleanup(self.close_daemon)
        self.start_daemon()
        self.call("repo", "add", "cli", str(self.repo))

    def start_daemon(self):
        control, peer = socket.socketpair()
        self.control = control
        control.settimeout(15)
        with peer, self.log.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-c", _DAEMON, str(peer.fileno())],
                env=self.env, pass_fds=(peer.fileno(),),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
            )
        self.assertEqual(control.recv(1), b"R", self.log.read_text())
        self.assertEqual(self.call("daemon", "status")["pid"], self.process.pid)

    def close_daemon(self):
        if self.control is not None:
            self.control.close()
            self.control = None
        if self.process is not None:
            try:
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=8)
            finally:
                self.process = None

    def call(self, *args, text=None):
        connection, peer = socket.socketpair()
        with connection:
            with peer:
                socket.send_fds(self.control, [b"C"], [peer.fileno()])
                # Wait until the daemon installs the transferred fd before closing our
                # copy; on macOS closing an in-flight SCM_RIGHTS socket early can race
                # with XNU unp_gc and surface as EOF / BrokenPipeError.
                self.assertEqual(self.control.recv(1), b"A", self.log.read_text())
            result = subprocess.run(
                [sys.executable, "-c", _CLI, str(connection.fileno()), *args, "--json"],
                pass_fds=(connection.fileno(),), env=self.env,
                input=text, capture_output=True, text=True, timeout=20,
            )
        self.assertEqual(result.returncode, 0, result.stderr + self.log.read_text())
        return json.loads(result.stdout)

    def wait_event(self, selector, kind, turn_id, *, after=0):
        deadline = time.monotonic() + 12
        seen = []
        while time.monotonic() < deadline:
            events = self.call("watch", selector, "--after", str(after))
            if events:
                after = events[-1]["seq"]
                seen.extend(events)
            if any(event["event"] == kind and event["turn_id"] == turn_id for event in events):
                return seen
            time.sleep(0.025)
        self.fail(f"{selector} did not emit {kind} for {turn_id}: {seen}")

    def open_role(self, selector, prompt):
        session = self.call("up", selector, "--repo", "cli", "--provider", "codex", "--prompt", prompt)
        self.wait_event(selector, "turn.completed", session["turn"]["id"])
        return session

    def test_daemon_restart_preserves_dirty_worktrees_and_exact_provider_history(self):
        roles = ("alpha/implementer", "beta/implementer")
        markers = {selector: uuid4().hex for selector in roles}
        original = {}
        for selector in roles:
            session = self.open_role(selector, markers[selector])
            path = Path(session["worktree"]["path"])
            (path / "scratch.txt").write_text(selector, encoding="utf-8")
            self.assertIn("scratch.txt", self.call("down", selector)["changes"]["untracked"])
            events = self.call("watch", selector)
            original[selector] = (session["native_id"], path, events[-1]["seq"])
        self.assertNotEqual(original[roles[0]][0], original[roles[1]][0])
        self.assertNotEqual(original[roles[0]][1], original[roles[1]][1])

        original_pid = self.process.pid
        self.assertEqual(self.call("daemon", "stop")["state"], "stopped")
        self.assertEqual(self.process.wait(timeout=8), 0, self.log.read_text())
        self.close_daemon()
        self.start_daemon()
        self.assertNotEqual(self.process.pid, original_pid)
        self.call("task", "rename", "alpha", "renamed")

        for before, after in ((roles[1], roles[1]), (roles[0], "renamed/implementer")):
            native_id, path, cursor = original[before]
            self.assertEqual(self.call("inspect", after)["state"], "stopped")
            session = self.call("resume", after, "--detach")
            self.assertEqual(session["native_id"], native_id)
            self.assertEqual(Path(session["worktree"]["path"]), path)
            self.assertEqual((path / "scratch.txt").read_text(), before)
            turn = self.call("send", after, "--stdin", text="Recall the marker.")
            events = self.wait_event(after, "turn.completed", turn["id"], after=cursor)
            self.assertEqual([event["seq"] for event in events], sorted({event["seq"] for event in events}))
            self.assertTrue(all(event["seq"] > cursor for event in events))
            self.assertTrue(any(event["event"] == "session.resumed" for event in events))
            replies = [event["payload"]["delta"] for event in events if "delta" in event["payload"]]
            self.assertEqual(replies, ["Remembered " + markers[before]])

    def test_kill_marks_active_turn_interrupted_without_replaying_it(self):
        role = "alpha/implementer"
        session = self.open_role(role, "marker")
        turn = self.call("send", role, "--stdin", text=_HOLD_PROMPT)
        self.wait_event(role, "turn.started", turn["id"])
        self.process.kill()
        self.process.wait(timeout=8)
        self.close_daemon()
        self.start_daemon()

        inspected = self.call("inspect", role)
        self.assertEqual(inspected["state"], "recoverable")
        self.assertEqual(inspected["native_id"], session["native_id"])
        interrupted = [
            event for event in self.call("watch", role)
            if event["event"] == "turn.interrupted" and event["turn_id"] == turn["id"]
        ]
        self.assertEqual(len(interrupted), 1)
        self.call("resume", role, "--detach")
        recall = self.call("send", role, "--stdin", text="Recall the marker.")
        self.wait_event(role, "turn.completed", recall["id"])
        provider = json.loads((self.native_dir / f"{session['native_id']}.json").read_text())
        self.assertEqual(provider["messages"], ["marker", _HOLD_PROMPT, "Recall the marker."])
