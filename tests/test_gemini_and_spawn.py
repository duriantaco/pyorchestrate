import asyncio
from contextlib import closing
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from stagehands.__main__ import _parse_agent_specs, execute, parser
from stagehands.daemon import Service
from stagehands.errors import OrchestrateError
from stagehands.store import Store, _MIGRATIONS
from stagehands.terminal import _resolve_max_panes
from stagehands.usage import role_usage_update, summarize_role
from stagehands.workflow import load_workflow_text


_GEMINI_FIXTURE = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
prompt = ""
resume = None
model = "gemini-2.5-pro"
approval = None
i = 0
while i < len(args):
    if args[i] == "-p" and i + 1 < len(args):
        prompt = args[i + 1]; i += 2
    elif args[i] == "--resume" and i + 1 < len(args):
        resume = args[i + 1]; i += 2
    elif args[i] == "--model" and i + 1 < len(args):
        model = args[i + 1]; i += 2
    elif args[i] == "--approval-mode" and i + 1 < len(args):
        approval = args[i + 1]; i += 2
    else:
        i += 1

log = Path(os.environ["GEMINI_CLI_HOME"]) / "invocations.jsonl"
existing = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
session_id = resume or f"gem-session-{{len(existing) + 1:04d}}"
with log.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{"resume": resume, "model": model, "approval": approval, "prompt": prompt}}) + "\\n")

def emit(obj):
    print(json.dumps(obj), flush=True)

emit({{"type": "init", "session_id": session_id, "model": model}})
emit({{"type": "tool_use", "tool_id": "t1", "tool_name": "run_shell_command", "parameters": {{"command": "pytest -q"}}}})
emit({{"type": "tool_result", "tool_id": "t1", "status": "success", "output": "ok"}})
emit({{"type": "message", "role": "assistant", "content": f"Gemini handled: {{prompt}} (resumed={{resume is not None}})"}})
emit({{"type": "result", "status": "success", "stats": {{"input_tokens": 120, "output_tokens": 45, "cached": 30, "total_tokens": 165}}}})
"""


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


@unittest.skipUnless(shutil.which("git"), "Git is required")
class GeminiProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = root
        self.repo = root / "app"
        self.home = root / "state"
        self.gemini_home = root / "gemini_home"
        self.gemini_home.mkdir()
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        gemini = self.bin_dir / "gemini"
        gemini.write_text(_GEMINI_FIXTURE, encoding="utf-8")
        gemini.chmod(0o700)
        _git_init(self.repo)
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(self.bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "GEMINI_CLI_HOME": str(self.gemini_home),
        }))

    async def _wait_turn_done(self, service: Service, selector: str, turn_id: str) -> list[dict]:
        for _ in range(100):
            events = await service.dispatch("session.history", {"selector": selector})
            if any(e["turn_id"] == turn_id and e["event"] in ("turn.completed", "turn.failed", "turn.interrupted") for e in events):
                return events
            await asyncio.sleep(0.05)
        self.fail(f"Turn {turn_id} did not finish")

    async def test_gemini_materializes_real_id_resumes_tracks_activity_and_usage(self):
        service = Service(self.home)
        self.addAsyncCleanup(service.close)
        await service.dispatch("repo.add", {"alias": "app", "path": str(self.repo)})
        await service.dispatch("task.new", {"label": "gem"})
        await service.dispatch("role.add", {
            "selector": "gem/dev", "provider": "gemini", "repo": "app", "model": "gemini-2.5-pro",
        })
        await service.dispatch("role.add", {
            "selector": "gem/rev", "provider": "gemini", "checkout_of": "gem/dev", "access": "read",
        })

        # First turn creates real Gemini session ID 'gem-session-0001'
        started = await service.dispatch("session.up", {"selector": "gem/dev", "prompt": "First prompt"})
        first_turn = started["turn"]["id"]
        events = await self._wait_turn_done(service, "gem/dev", first_turn)
        self.assertTrue(any(e["event"] == "turn.completed" and e["turn_id"] == first_turn for e in events))

        inspected = await service.dispatch("session.inspect", {"selector": "gem/dev"})
        self.assertEqual(inspected["native_id"], "gem-session-0001")
        self.assertEqual(inspected["session"]["native_materialized"], 1)

        # Second turn passes --resume gem-session-0001
        second = await service.dispatch("session.send", {"selector": "gem/dev", "text": "Second prompt"})
        events2 = await self._wait_turn_done(service, "gem/dev", second["id"])
        deltas = "".join(
            e["payload"]["delta"] for e in events2
            if e["turn_id"] == second["id"] and e["event"] == "item.agent_message.delta"
        )
        self.assertIn("resumed=True", deltas)

        # Activity captured tool execution
        activity = await service.dispatch("role.activity", {"selector": "gem/dev"})
        self.assertTrue(any("pytest -q" in e["detail"] for e in activity["entries"]))

        # Usage sums both observed turns
        usage = await service.dispatch("role.usage", {"selector": "gem/dev"})
        self.assertTrue(usage["role"]["available"])
        self.assertEqual(usage["role"]["observed_turns"], 2)
        self.assertEqual(usage["role"]["totals"]["input_tokens"], 240)
        self.assertEqual(usage["role"]["totals"]["output_tokens"], 90)

        # Native release outputs GEMINI_CLI_HOME and gemini --resume
        native = await service.dispatch("session.native", {"selector": "gem/dev", "release": True})
        self.assertIn("GEMINI_CLI_HOME=", native["command"])
        self.assertIn("gemini --resume gem-session-0001", native["command"])

        # Read-only Gemini role uses plan approval mode
        rev = await service.dispatch("session.up", {"selector": "gem/rev", "prompt": "Audit code"})
        self.assertEqual(rev["access_enforced"], "gemini-plan-mode")
        await self._wait_turn_done(service, "gem/rev", rev["turn"]["id"])
        invocations = [
            json.loads(line)
            for line in (self.gemini_home / "invocations.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(invocations[0]["resume"], None)
        self.assertEqual(invocations[1]["resume"], "gem-session-0001")
        self.assertEqual(invocations[2]["approval"], "plan")

    def test_migration_v10_to_v11_preserves_rows_and_enables_gemini(self):
        with TemporaryDirectory() as root:
            home = Path(root)
            with closing(sqlite3.connect(home / "state.sqlite3")) as db:
                for migration in _MIGRATIONS[:10]:
                    db.executescript(migration)
                db.executescript("""
                    PRAGMA user_version = 10;
                    INSERT INTO repositories VALUES ('r1', 'app', '/repo', '/repo/.git', NULL, NULL);
                    INSERT INTO tasks(id, label) VALUES ('t1', 'legacy');
                    INSERT INTO roles(id, task_id, name, provider, repo_id, checkout_mode, access)
                        VALUES ('role1', 't1', 'dev', 'codex', 'r1', 'new', 'write');
                """)
            store = Store(home)
            try:
                self.assertEqual(store.role("legacy/dev")["provider"], "codex")
                gem = store.add_role("legacy/gem", "gemini", "app")
                self.assertEqual(gem["provider"], "gemini")
            finally:
                store.close()

    def test_workflow_yaml_accepts_gemini_provider(self):
        wf = load_workflow_text(json.dumps({
            "task": "trio",
            "repo": "app",
            "agents": {
                "researcher": {
                    "provider": "gemini",
                    "model": "gemini-2.5-pro",
                    "prompt": "Explore codebase.",
                    "expected_outcome": "Summary.",
                },
            },
        }))
        self.assertEqual(wf.agents[0].provider, "gemini")

    def test_gemini_usage_projection(self):
        update = role_usage_update("gemini", {"stats": {"input_tokens": 100, "output_tokens": 50, "cached": 20}})
        self.assertEqual(update["last"]["total_tokens"], 150)
        summary = summarize_role("gemini", [
            {"event": "usage.role", "turn_id": "t1", "timestamp": "2026-01-01T00:00:00Z", "payload": update},
        ])
        self.assertEqual(summary["totals"]["input_tokens"], 100)


class SpawnAndPaneConfigTests(unittest.TestCase):
    def test_parse_agent_specs_supports_providers_and_named_roles(self):
        self.assertEqual(
            [(s["name"], s["provider"], s["model"]) for s in _parse_agent_specs("claude,codex,gemini,claude:sonnet")],
            [
                ("claude-1", "claude", None),
                ("codex-1", "codex", None),
                ("gemini-1", "gemini", None),
                ("claude-2", "claude", "sonnet"),
            ],
        )
        self.assertEqual(
            [(s["name"], s["provider"], s["model"]) for s in _parse_agent_specs("impl:codex:gpt-5.3-codex,rev:claude,research:gemini")],
            [
                ("impl", "codex", "gpt-5.3-codex"),
                ("rev", "claude", None),
                ("research", "gemini", None),
            ],
        )
        with self.assertRaisesRegex(OrchestrateError, "Unknown provider"):
            _parse_agent_specs("unknown-cli")

    def test_spawn_agents_creates_multi_provider_squad(self):
        with TemporaryDirectory() as root:
            repo = Path(root).resolve() / "myrepo"
            _git_init(repo)
            client = Mock()
            client.call.side_effect = [
                {"alias": "myrepo", "path": str(repo)},  # repo.ensure
                [],  # task.list
                {"id": "t1", "label": "trio"},  # task.new
                {"selector": "trio/claude-1", "provider": "claude", "state": "unstarted"},
                {"selector": "trio/codex-1", "provider": "codex", "state": "unstarted"},
                {"selector": "trio/gemini-1", "provider": "gemini", "state": "unstarted"},
            ]
            args = parser().parse_args([
                "spawn", "--path", str(repo), "--task", "trio",
                "--agents", "claude,codex,gemini", "--json",
            ])
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                execute(client, args)
            out = json.loads(stdout.getvalue())
            self.assertEqual(out["task"], "trio")
            self.assertEqual([r["provider"] for r in out["roles"]], ["claude", "codex", "gemini"])
            self.assertEqual(client.call.call_args_list[3], call("role.add", {
                "selector": "trio/claude-1", "provider": "claude", "repo": "myrepo", "worktree": "new",
            }))

    def test_spawn_count_creates_n_roles_and_starts_them(self):
        with TemporaryDirectory() as root:
            repo = Path(root).resolve() / "myrepo"
            _git_init(repo)
            client = Mock()
            client.call.side_effect = [
                {"alias": "myrepo", "path": str(repo)},  # repo.ensure
                [],  # task.list
                {"id": "t1", "label": "swarm"},  # task.new
                {"selector": "swarm/gemini-1", "provider": "gemini"},
                {"selector": "swarm/gemini-2", "provider": "gemini"},
                {"selector": "swarm/gemini-1", "provider": "gemini", "state": "idle"},
                {"selector": "swarm/gemini-2", "provider": "gemini", "state": "idle"},
            ]
            args = parser().parse_args([
                "spawn", "--path", str(repo), "--task", "swarm",
                "--count", "2", "--provider", "gemini", "--start", "--json",
            ])
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                execute(client, args)
            out = json.loads(stdout.getvalue())
            self.assertTrue(out["started"])
            self.assertEqual([r["selector"] for r in out["roles"]], ["swarm/gemini-1", "swarm/gemini-2"])

    def test_resolve_max_panes_bounds_and_env(self):
        self.assertEqual(_resolve_max_panes(0), 0)
        self.assertEqual(_resolve_max_panes(8), 8)
        with self.assertRaises(OrchestrateError):
            _resolve_max_panes(17)
        with self.assertRaises(OrchestrateError):
            _resolve_max_panes(-1)
        with patch.dict(os.environ, {"STAGEHANDS_MAX_PANES": "10"}):
            self.assertEqual(_resolve_max_panes(None), 10)


if __name__ == "__main__":
    unittest.main()
