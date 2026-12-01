import asyncio
import curses
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch
from uuid import uuid4

from stagehands.__main__ import execute, parser
from stagehands.board_input import Cancelled
from stagehands.daemon import Service
from stagehands.errors import OrchestrateError
from stagehands.lifecycle import copy_worktree_includes, load_repo_config
from stagehands.notifications import NotificationTracker, notify
from stagehands.providers.claude import Claude, _Output
from stagehands.providers.claude_permissions import HANDOFF_MCP_TOOL, HANDOFF_METHOD, PermissionBridge
from stagehands.setup import detect_tmux_installer, doctor_warnings, ensure_tmux, format_doctor, tmux_install_hint
from stagehands.store import Store
from stagehands.terminal import _delete_action, _filter_rows, _role_action
from stagehands.workflow import load_workflow_text
from test_continuity import _CODEX_FIXTURE


def _git_init(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run([
        "git", "-C", str(repo),
        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false",
        "commit", "-qm", "initial",
    ], check=True)


class Screen:
    def __init__(self, keys):
        self.keys = iter(keys)
        self.lines = []

    def getmaxyx(self):
        return 24, 60

    def getch(self):
        return next(self.keys)

    def addnstr(self, row, column, text, width, attributes):
        self.lines.append(text)

    def erase(self):
        pass

    def refresh(self):
        pass


@unittest.skipUnless(shutil.which("git"), "Git is required")
class WorktreeLifecycleAndCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = root
        self.repo = root / "my-app"
        self.home = root / "state"
        _git_init(self.repo)
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        codex = self.bin_dir / "codex"
        codex.write_text(_CODEX_FIXTURE, encoding="utf-8")
        codex.chmod(0o700)
        self.codex_home = root / "codex_home"
        self.codex_home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "CODEX_HOME": str(self.codex_home),
        }))

    async def test_worktreeinclude_repo_config_env_vars_and_custom_branch(self):
        # Create gitignored local files and .worktreeinclude + .stagehands.yaml
        (self.repo / ".gitignore").write_text(".env.local\nsecrets/*.key\n", encoding="utf-8")
        (self.repo / ".env.local").write_text("API_KEY=secret123\n", encoding="utf-8")
        (self.repo / "secrets").mkdir()
        (self.repo / "secrets" / "dev.key").write_text("KEYDATA\n", encoding="utf-8")
        (self.repo / ".worktreeinclude").write_text("# local secrets\n.env.local\nREADME.md\n", encoding="utf-8")
        (self.repo / ".stagehands.yaml").write_text(
            "setup: |\n"
            "  printf '%s|%s|%s|%s|%s' \"$STAGEHANDS_ROOT_PATH\" \"$STAGEHANDS_WORKTREE_PATH\" "
            "\"$STAGEHANDS_REPO_ALIAS\" \"$STAGEHANDS_SELECTOR\" \"$STAGEHANDS_BRANCH\" > setup_env.txt\n"
            "run: cat setup_env.txt\n"
            "teardown: printf '%s' \"$STAGEHANDS_BRANCH\" > \"$STAGEHANDS_ROOT_PATH/.teardown_marker\"\n"
            "setup_timeout: 180\n"
            "run_timeout: 90\n"
            "worktree_include:\n"
            "  - secrets/*.key\n",
            encoding="utf-8",
        )
        # Modify README.md in main repo (uncommitted) to ensure tracked file isn't overwritten in worktree
        (self.repo / "README.md").write_text("modified-in-root\n", encoding="utf-8")

        service = Service(self.home)
        self.addAsyncCleanup(service.close)
        await service.dispatch("repo.add", {"alias": "app", "path": str(self.repo)})
        await service.dispatch("task.new", {"label": "feat"})
        await service.dispatch("role.add", {
            "selector": "feat/dev",
            "provider": "codex",
            "repo": "app",
            "branch_name": "feat/clean-branch",
        })
        started = await service.dispatch("session.up", {"selector": "feat/dev"})
        wt_path = Path(started["worktree"]["path"])
        self.assertEqual(started["worktree"]["branch"], "feat/clean-branch")

        # Verify .worktreeinclude & .stagehands.yaml worktree_include copied files without overwriting tracked README.md
        self.assertEqual((wt_path / ".env.local").read_text(encoding="utf-8"), "API_KEY=secret123\n")
        self.assertEqual((wt_path / "secrets" / "dev.key").read_text(encoding="utf-8"), "KEYDATA\n")
        self.assertEqual((wt_path / "README.md").read_text(encoding="utf-8"), "hello\n")

        # Verify STAGEHANDS_* env vars were passed to setup and run works from .stagehands.yaml
        run_res = await service.dispatch("role.run", {"selector": "feat/dev"})
        self.assertEqual(run_res["exit_code"], 0)
        self.assertEqual(
            run_res["output"],
            f"{self.repo}|{wt_path}|app|feat/dev|feat/clean-branch",
        )

        # Verify workspace.files_copied audit event was recorded
        events = service.store.events()
        copied_events = [e for e in events if e["event"] == "workspace.files_copied"]
        self.assertEqual(len(copied_events), 1)
        self.assertEqual(sorted(copied_events[0]["payload"]["files"]), [".env.local", "secrets/dev.key"])

        # Dirty worktree blocks removal without force (and keeps role + provider intact)
        with self.assertRaisesRegex(OrchestrateError, "modified or untracked"):
            await service.dispatch("role.remove", {"selector": "feat/dev"})
        self.assertIsNotNone(service.store.find_role("feat/dev"))

        # Remove with force runs teardown, deletes worktree & branch, and allows repo.remove
        removed = await service.dispatch("role.remove", {"selector": "feat/dev", "force": True})
        self.assertTrue(removed["removed"])
        self.assertFalse(wt_path.exists())
        self.assertIn("feat/clean-branch", removed["deleted_branches"])
        self.assertEqual((self.repo / ".teardown_marker").read_text(encoding="utf-8"), "feat/clean-branch")

        branches = subprocess.run(
            ["git", "-C", str(self.repo), "branch", "--list", "feat/clean-branch"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(branches, "")

        # Delete task and remove repo cleanly
        deleted = await service.dispatch("task.delete", {"label": "feat"})
        self.assertTrue(deleted["deleted"])
        repo_removed = await service.dispatch("repo.remove", {"alias": "app"})
        self.assertTrue(repo_removed["removed"])
        self.assertEqual(service.store.repos(), [])

    async def test_task_delete_and_shared_checkout_guards(self):
        service = Service(self.home)
        self.addAsyncCleanup(service.close)
        await service.dispatch("repo.add", {"alias": "app", "path": str(self.repo)})
        await service.dispatch("task.new", {"label": "sprint"})
        await service.dispatch("role.add", {
            "selector": "sprint/impl", "provider": "codex", "repo": "app", "branch_name": "sprint/impl",
        })
        await service.dispatch("role.add", {
            "selector": "sprint/rev", "provider": "codex", "checkout_of": "sprint/impl", "access": "read",
        })
        started = await service.dispatch("session.up", {"selector": "sprint/impl"})
        wt_path = Path(started["worktree"]["path"])

        # Cannot remove repo while roles exist
        with self.assertRaisesRegex(OrchestrateError, "still used by roles"):
            await service.dispatch("repo.remove", {"alias": "app"})

        # Cannot remove impl while rev shares its checkout
        with self.assertRaisesRegex(OrchestrateError, "share its checkout"):
            await service.dispatch("role.remove", {"selector": "sprint/impl"})

        # task.delete cleans up both roles + worktree, respecting keep_branch
        deleted = await service.dispatch("task.delete", {"label": "sprint", "keep_branch": True})
        self.assertEqual(sorted(deleted["removed_roles"]), ["sprint/impl", "sprint/rev"])
        self.assertFalse(wt_path.exists())
        self.assertEqual(deleted["deleted_branches"], [])
        branches = subprocess.run(
            ["git", "-C", str(self.repo), "branch", "--list", "sprint/impl"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertIn("sprint/impl", branches)

    def test_worktreeinclude_rejects_traversal_patterns(self):
        dest = self.root / "wt"
        dest.mkdir()
        (self.repo / ".worktreeinclude").write_text("../outside.txt\n", encoding="utf-8")
        with self.assertRaisesRegex(OrchestrateError, "Unsafe .worktreeinclude pattern"):
            copy_worktree_includes(self.repo, dest)

    def test_workflow_yaml_supports_custom_branch(self):
        workflow = load_workflow_text(json.dumps({
            "task": "release",
            "repo": "app",
            "agents": {
                "builder": {
                    "provider": "codex",
                    "branch": "release/v1",
                    "prompt": "Prepare release.",
                    "expected_outcome": "Release ready.",
                }
            },
        }))
        self.assertEqual(workflow.agents[0].branch, "release/v1")
        self.assertEqual(workflow.as_payload()["agents"]["builder"]["branch"], "release/v1")

        with self.assertRaisesRegex(OrchestrateError, "branch cannot be combined with checkout_of"):
            load_workflow_text(json.dumps({
                "task": "release",
                "repo": "app",
                "agents": {
                    "builder": {"provider": "codex", "prompt": "Build.", "expected_outcome": "Built."},
                    "reviewer": {
                        "provider": "claude", "checkout_of": "builder", "branch": "nope",
                        "prompt": "Review.", "expected_outcome": "Reviewed.",
                    },
                },
            }))


class ClaudeHandoffParityTests(unittest.IsolatedAsyncioTestCase):
    async def test_permission_bridge_routes_handoffs_and_rejects_bad_tokens_in_process(self):
        received = []

        async def on_request(wire_id, method, params):
            received.append((method, params))
            if params.get("target") == "task/missing":
                raise OrchestrateError("No handoff link to task/missing.")
            return {"id": "h-123", "target": params["target"], "state": "pending"}

        bridge = PermissionBridge(on_request, allow_permissions=True, allow_handoff=True)

        async def send_frame(payload: dict) -> bytes:
            reader = asyncio.StreamReader()
            reader.feed_data((json.dumps(payload) + "\n").encode())
            written = bytearray()

            class FakeWriter:
                def write(self, data):
                    written.extend(data)

                async def drain(self):
                    pass

                def close(self):
                    pass

                async def wait_closed(self):
                    pass

            await bridge._receive(reader, FakeWriter())
            return bytes(written)

        # Bad token gets no response
        self.assertEqual(await send_frame({"token": "wrong", "method": HANDOFF_METHOD, "params": {}}), b"")

        # Valid handoff succeeds
        raw = await send_frame({
            "token": bridge._token,
            "method": HANDOFF_METHOD,
            "params": {"target": "task/reviewer", "message": "Please review.", "evidence": {"diff": True}},
        })
        self.assertEqual(json.loads(raw), {"ok": True, "result": {"id": "h-123", "target": "task/reviewer", "state": "pending"}})
        self.assertEqual(received[0], (HANDOFF_METHOD, {
            "target": "task/reviewer", "message": "Please review.", "evidence": {"diff": True},
        }))

        # Daemon error propagates cleanly
        err_raw = await send_frame({
            "token": bridge._token,
            "method": HANDOFF_METHOD,
            "params": {"target": "task/missing", "message": "Oops"},
        })
        self.assertEqual(json.loads(err_raw), {"ok": False, "error": "No handoff link to task/missing."})

        # Disabled handoff is rejected
        no_handoff = PermissionBridge(on_request, allow_permissions=True, allow_handoff=False)
        reader = asyncio.StreamReader()
        reader.feed_data((json.dumps({
            "token": no_handoff._token,
            "method": HANDOFF_METHOD,
            "params": {"target": "task/reviewer", "message": "Blocked"},
        }) + "\n").encode())
        written = bytearray()

        class FakeWriter:
            def write(self, data):
                written.extend(data)

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        await no_handoff._receive(reader, FakeWriter())
        self.assertFalse(json.loads(bytes(written))["ok"])

    async def test_permission_bridge_exposes_and_routes_stagehands_handoff_mcp(self):
        received = []

        async def on_request(wire_id, method, params):
            received.append((method, params))
            if params.get("target") == "task/missing":
                raise OrchestrateError("No handoff link to task/missing.")
            return {"id": "h-123", "target": params["target"], "state": "pending"}

        try:
            bridge = PermissionBridge(on_request, allow_permissions=True, allow_handoff=True)
            await bridge.__aenter__()
        except OrchestrateError as exc:
            if "Operation not permitted" in str(exc) or "Permission denied" in str(exc):
                self.skipTest(f"Unix socket blocked in sandbox: {exc}")
            raise
        try:
            config_path = Path(bridge.argv[1])
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            server = cfg["mcpServers"]["stagehands"]
            repo_root = str(Path(__file__).resolve().parents[1])
            proc = await asyncio.create_subprocess_exec(
                server["command"], *server["args"],
                env={**os.environ, "PYTHONPATH": repo_root, **server["env"]},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            assert proc.stdin and proc.stdout

            async def rpc(req_id, method, params=None):
                frame = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}) + "\n"
                proc.stdin.write(frame.encode())
                await proc.stdin.drain()
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=5)
                return json.loads(line)

            init = await rpc(1, "initialize", {"protocolVersion": "2025-11-25"})
            self.assertEqual(init["result"]["serverInfo"]["name"], "stagehands")

            listed = await rpc(2, "tools/list")
            names = [t["name"] for t in listed["result"]["tools"]]
            self.assertEqual(
                names,
                ["permission_prompt", "stagehands_handoff", "stagehands_team_status", "stagehands_spawn_subagent"],
            )

            # Verify live Unix socket connect is permitted before asserting end-to-end socket RPC
            can_connect = True
            try:
                r, w = await asyncio.open_unix_connection(server["env"]["STAGEHANDS_CLAUDE_PERMISSION_SOCKET"])
                w.close()
                await w.wait_closed()
            except OSError:
                can_connect = False

            if can_connect:
                ok_res = await rpc(3, "tools/call", {
                    "name": "stagehands_handoff",
                    "arguments": {"target": "task/reviewer", "message": "Please review.", "evidence": {"diff": True}},
                })
                self.assertFalse(ok_res["result"].get("isError", False))
                payload = json.loads(ok_res["result"]["content"][0]["text"])
                self.assertEqual(payload, {"id": "h-123", "target": "task/reviewer", "state": "pending"})

                err_res = await rpc(4, "tools/call", {
                    "name": "stagehands_handoff",
                    "arguments": {"target": "task/missing", "message": "Oops"},
                })
                self.assertTrue(err_res["result"]["isError"])
                self.assertIn("No handoff link", err_res["result"]["content"][0]["text"])
                self.assertEqual(received[0][0], HANDOFF_METHOD)
                self.assertEqual(received[0][1]["target"], "task/reviewer")

            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5)
        finally:
            await bridge.__aexit__(None, None, None)

    async def test_claude_read_only_allows_handoff_mcp_only_when_enabled(self):
        with TemporaryDirectory() as root:
            cwd = Path(root).resolve()
            notices = []

            async def notice(method, params):
                notices.append((method, params))

            tid = str(uuid4())
            params = {"threadId": tid, "turnId": str(uuid4())}

            # With allow_handoff=True, Read + handoff MCP tool pass verification
            claude_ro = Claude(cwd, None, notice, None, access="read", allow_handoff=True)
            await claude_ro._consume(
                {"type": "system", "subtype": "init", "session_id": tid, "cwd": str(cwd),
                 "tools": ["Read", "Glob", "Grep", HANDOFF_MCP_TOOL]},
                params, _Output(),
            )
            self.assertTrue(claude_ro.read_only_toolset_verified)

            # Still rejects Bash or Edit even when allow_handoff=True
            with self.assertRaisesRegex(OrchestrateError, "restricted read-only tool set"):
                await claude_ro._consume(
                    {"type": "system", "subtype": "init", "session_id": tid, "cwd": str(cwd),
                     "tools": ["Read", "Bash", HANDOFF_MCP_TOOL]},
                    params, _Output(),
                )

            # With allow_handoff=False, rejects MCP handoff tool too
            claude_strict = Claude(cwd, None, notice, None, access="read", allow_handoff=False)
            with self.assertRaisesRegex(OrchestrateError, "restricted read-only tool set"):
                await claude_strict._consume(
                    {"type": "system", "subtype": "init", "session_id": tid, "cwd": str(cwd),
                     "tools": ["Read", HANDOFF_MCP_TOOL]},
                    params, _Output(),
                )


class QuickstartAndCliTests(unittest.TestCase):
    def test_quick_auto_registers_repo_and_starts_agent(self):
        with TemporaryDirectory() as root:
            repo = Path(root).resolve() / "checkout-service"
            _git_init(repo)
            client = Mock()
            client.call.side_effect = [
                {"alias": "checkout-service", "path": str(repo)},
                {
                    "selector": "fix-bug/agent",
                    "provider": "codex",
                    "state": "working",
                    "worktree": {"path": str(repo / "wt"), "branch": "fix/bug"},
                },
            ]
            args = parser().parse_args([
                "quick", "Fix the bug",
                "--path", str(repo),
                "--provider", "codex",
                "--branch", "fix/bug",
                "--json",
            ])
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                execute(client, args)
            self.assertEqual(client.call.call_args_list[0], call("repo.ensure", {"path": str(repo)}))
            self.assertEqual(client.call.call_args_list[1], call("session.up", {
                "selector": "fix-bug/agent",
                "repo": "checkout-service",
                "provider": "codex",
                "worktree": "new",
                "prompt": "Fix the bug",
                "branch_name": "fix/bug",
            }))
            output = json.loads(stdout.getvalue())
            self.assertEqual(output["selector"], "fix-bug/agent")

    def test_up_auto_detects_repo_for_new_role_when_omitted(self):
        with TemporaryDirectory() as root:
            repo = Path(root).resolve() / "demo"
            _git_init(repo)
            client = Mock()
            client.call.side_effect = [
                [],  # ps
                {"alias": "demo", "path": str(repo)},  # repo.ensure
                {"selector": "t1/dev", "provider": "codex", "state": "idle"},  # session.up
            ]
            args = parser().parse_args(["up", "t1/dev", "--provider", "codex", "--branch", "t1/dev", "--json"])
            with patch("pathlib.Path.cwd", return_value=repo), patch("sys.stdout", io.StringIO()):
                execute(client, args)
            self.assertEqual(client.call.call_args_list[1], call("repo.ensure", {"path": str(repo)}))
            self.assertEqual(client.call.call_args_list[2], call("session.up", {
                "selector": "t1/dev",
                "repo": "demo",
                "provider": "codex",
                "branch_name": "t1/dev",
            }))


class NotificationsAndBoardErgonomicsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("stagehands.terminal.curses.has_colors", return_value=False))

    def test_notification_tracker_fires_only_on_transitions(self):
        tracker = NotificationTracker()
        # Baseline does not fire
        self.assertEqual(tracker.observe([
            {"selector": "t/a", "state": "working", "attention": None},
            {"selector": "t/b", "state": "waiting", "attention": "Approval needed"},
        ]), [])
        # Unchanged does not fire
        self.assertEqual(tracker.observe([
            {"selector": "t/a", "state": "working", "attention": None},
            {"selector": "t/b", "state": "waiting", "attention": "Approval needed"},
        ]), [])
        # Working -> idle and new attention fire
        alerts = tracker.observe([
            {"selector": "t/a", "state": "idle", "attention": None},
            {"selector": "t/b", "state": "idle", "attention": "Last turn failed"},
        ])
        self.assertEqual(alerts, [
            ("stagehands: t/a", "Turn finished"),
            ("stagehands: t/b", "Last turn failed"),
        ])

    def test_notify_writes_osc9_and_respects_mute(self):
        buf = io.StringIO()
        with patch.dict(os.environ, {"STAGEHANDS_NOTIFY": "bell"}, clear=False):
            os.environ.pop("TMUX", None)
            self.assertTrue(notify("stagehands: t/a", "Approval needed", stream=buf))
            self.assertIn("\x1b]9;stagehands: t/a — Approval needed\x07", buf.getvalue())
        buf2 = io.StringIO()
        with patch.dict(os.environ, {"STAGEHANDS_NOTIFY": "off"}):
            self.assertFalse(notify("stagehands: t/a", "Approval needed", stream=buf2))
            self.assertEqual(buf2.getvalue(), "")

    def test_filter_rows_supports_needs_and_search_query(self):
        rows = [
            {"selector": "api/dev", "repo": "backend", "provider": "codex", "state": "working", "attention": None},
            {"selector": "web/rev", "repo": "frontend", "provider": "claude", "state": "waiting", "attention": "Approval needed"},
        ]
        self.assertEqual(len(_filter_rows(rows, needs_only=True)), 1)
        self.assertEqual(_filter_rows(rows, query="claude")[0]["selector"], "web/rev")
        self.assertEqual(_filter_rows(rows, query="backend")[0]["selector"], "api/dev")
        self.assertEqual(_filter_rows(rows, needs_only=True, query="backend"), [])

    def test_role_action_interrupt_and_delete_action_dialog(self):
        client = Mock()
        row = {"selector": "feat/dev", "task_label": "feat", "state": "working"}
        perform = _role_action(Screen([]), client, row, ord("c"))
        self.assertEqual(perform(), "Interrupted dev.")
        client.call.assert_called_once_with("session.interrupt", {"selector": "feat/dev"})

        # Default enter on delete dialog cancels safely
        with self.assertRaises(Cancelled):
            _delete_action(Screen([10]), client, row)

        # Selecting "Remove role ... (force)" calls role.remove with force=True
        client.reset_mock()
        perform_del = _delete_action(Screen([curses.KEY_DOWN, curses.KEY_DOWN, 10]), client, row)
        self.assertEqual(perform_del(), "Removed feat/dev.")
        client.call.assert_called_once_with("role.remove", {"selector": "feat/dev", "force": True})

        # Selecting "Delete task ..." calls task.delete with force=False
        client.reset_mock()
        perform_task_del = _delete_action(Screen([curses.KEY_DOWN, curses.KEY_DOWN, curses.KEY_DOWN, 10]), client, row)
        self.assertEqual(perform_task_del(), "Deleted task feat.")
        client.call.assert_called_once_with("task.delete", {"label": "feat", "force": False})


class SetupAndDoctorTests(unittest.TestCase):
    def test_detect_tmux_installer_across_platforms(self):
        self.assertEqual(
            detect_tmux_installer(platform="darwin", which=lambda n: "/opt/homebrew/bin/brew" if n == "brew" else None),
            ("Homebrew", ["brew", "install", "tmux"]),
        )
        with patch("stagehands.setup._sudo_prefix", return_value=["sudo"]):
            self.assertEqual(
                detect_tmux_installer(platform="linux", which=lambda n: "/usr/bin/apt-get" if n == "apt-get" else None),
                ("apt", ["sudo", "apt-get", "install", "-y", "tmux"]),
            )
            self.assertEqual(
                detect_tmux_installer(platform="linux", which=lambda n: "/usr/bin/dnf" if n == "dnf" else None),
                ("dnf", ["sudo", "dnf", "install", "-y", "tmux"]),
            )
        self.assertIn("brew install tmux", tmux_install_hint(platform="darwin", which=lambda _: None))

    def test_doctor_warnings_and_formatting_flag_missing_tmux_and_providers(self):
        report = {
            "version": "0.2.0",
            "state_path": "/tmp/state",
            "daemon": {"state": "stopped"},
            "tools": {
                "git": {"path": "/usr/bin/git", "version": "git 2.40"},
                "codex": {"path": None, "version": None},
                "claude": {"path": "/usr/local/bin/claude", "version": "2.1.333"},
                "tmux": {"path": None, "version": None},
                "gh": {"path": None, "version": None},
            },
        }
        report["warnings"] = doctor_warnings(
            report, platform="darwin", which=lambda n: "/opt/homebrew/bin/brew" if n == "brew" else None,
        )
        components = [w["component"] for w in report["warnings"]]
        self.assertEqual(components, ["tmux", "gh", "daemon"])
        self.assertIn("brew install tmux", report["warnings"][0]["message"])
        rendered = "\n".join(format_doctor(report))
        self.assertIn("Warnings:", rendered)
        self.assertIn("[WARNING] tmux is not installed", rendered)

    def test_ensure_tmux_prompts_and_installs_or_warns_cleanly(self):
        with patch("stagehands.setup.shutil.which", return_value=None), \
             patch("stagehands.setup.detect_tmux_installer", return_value=("Homebrew", ["brew", "install", "tmux"])), \
             patch("stagehands.setup.sys.stdin") as stdin, \
             patch("stagehands.setup.sys.stdout") as stdout, \
             patch("stagehands.setup.install_tmux") as install_mock, \
             patch("builtins.input", return_value="y"):
            stdin.isatty.return_value = True
            stdout.isatty.return_value = True
            ensure_tmux(interactive=True)
            install_mock.assert_called_once()

        with patch("stagehands.setup.shutil.which", return_value=None), \
             patch("stagehands.setup.detect_tmux_installer", return_value=("Homebrew", ["brew", "install", "tmux"])), \
             patch("stagehands.setup.tmux_install_hint", return_value="Install it with: brew install tmux"), \
             patch("stagehands.setup.sys.stdin") as stdin, \
             patch("stagehands.setup.sys.stdout") as stdout, \
             patch("builtins.input", return_value="n"):
            stdin.isatty.return_value = True
            stdout.isatty.return_value = True
            with self.assertRaisesRegex(OrchestrateError, "brew install tmux"):
                ensure_tmux(interactive=True)


if __name__ == "__main__":
    unittest.main()
