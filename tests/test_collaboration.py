import asyncio
import curses
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from stagehands.__main__ import execute, parser
from stagehands.daemon import Service
from stagehands.errors import OrchestrateError
from stagehands.providers.claude_permissions import (
    PermissionBridge,
    SPAWN_METHOD,
    TEAM_STATUS_METHOD,
)
from stagehands.terminal import _choose_model, _display_assignment, _format_links


def _git_init(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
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


class _CollabProvider:
    """In-process provider that executes real stagehands collaboration requests."""

    def __init__(
        self, cwd: Path, profile, on_notice, on_request, *, behavior, access="write",
        config_dir=None, model=None, **_kwargs,
    ):
        self.cwd = Path(cwd).resolve()
        self.on_notice = on_notice
        self.on_request = on_request
        self.behavior = behavior
        self.access = access
        self.model = model
        self.resolved_model = model or "fake-collab"
        self.read_only_toolset_verified = access == "read"
        self._native_id = None
        self._label = None
        self._tasks: list[asyncio.Task] = []

    @property
    def alive(self) -> bool:
        return True

    async def open(self):
        return None

    async def start(self, label: str) -> str:
        self._label = label
        self._native_id = str(uuid4())
        return self._native_id

    async def name(self, native_id: str, label: str) -> None:
        self._label = label

    async def read(self, native_id: str) -> dict:
        return {"id": native_id, "cwd": str(self.cwd)}

    async def resume(self, native_id: str) -> str:
        self._native_id = native_id
        return native_id

    async def turn(self, native_id: str, prompt: str) -> str:
        turn_id = str(uuid4())
        task = asyncio.create_task(self._run(native_id, turn_id, prompt))
        self._tasks.append(task)
        return turn_id

    async def _run(self, native_id: str, turn_id: str, prompt: str) -> None:
        params = {"threadId": native_id, "turnId": turn_id}
        await self.on_notice("session/materialized", {**params, "cwd": str(self.cwd)})
        reply = await self.behavior(self, prompt)
        await self.on_notice("item/agentMessage/delta", {**params, "itemId": turn_id, "delta": reply})
        await self.on_notice("item/completed", {**params, "item": {"id": turn_id, "type": "agentMessage", "text": reply}})
        await self.on_notice("turn/completed", {**params, "turn": {"id": turn_id, "status": "completed"}})

    async def interrupt(self, native_id: str, turn_id: str) -> None:
        pass

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


@unittest.skipUnless(shutil.which("git"), "Git is required")
class AgentCollaborationAndSubagentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = root
        self.repo = root / "repo"
        self.home = root / "state"
        _git_init(self.repo)

    async def _wait_for_text(self, service: Service, selector: str, needle: str, timeout: float = 5.0) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            events = await service.dispatch("session.history", {"selector": selector})
            text = "".join(
                e["payload"].get("delta", "") for e in events if e["event"] == "item.agent_message.delta"
            )
            if needle in text:
                return text
            await asyncio.sleep(0.03)
        self.fail(f"{selector} never emitted {needle!r}")

    async def test_lead_spawns_subagent_which_passes_diff_to_reviewer_which_replies_to_lead(self):
        """Full end-to-end 3-agent multi-hop workflow:
        lead -> spawns subagent 'fixer' (handoff_to='collab/reviewer')
        -> fixer edits app.py and calls stagehands_handoff(target='collab/reviewer', diff=True)
        -> reviewer auto-wakes, inspects diff, and calls stagehands_handoff(target='collab/lead')
        -> lead auto-wakes and receives reviewer's verdict!
        """
        transcript = []

        async def behavior(provider: _CollabProvider, prompt: str) -> str:
            label = provider._label
            transcript.append((label, prompt))
            if label == "collab/lead" and "LGTM from reviewer" not in prompt:
                status = await provider.on_request("t1", "stagehands/team_status", {})
                assert any(r["selector"] == "collab/reviewer" for r in status["roles"])
                spawned = await provider.on_request("s1", "stagehands/spawn_subagent", {
                    "name": "fixer",
                    "provider": "claude",
                    "prompt": "Update VALUE to 42 in app.py.",
                    "handoff_to": "reviewer",
                    "wake": "on-handoff",
                })
                return f"Spawned {spawned['selector']} routed to {spawned['handoff_to']}"
            if label == "collab/fixer":
                (provider.cwd / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
                await provider.on_request("h1", "stagehands/handoff", {
                    "target": "collab/reviewer",
                    "message": "Updated VALUE to 42, ready for review.",
                    "evidence": {"diff": True},
                })
                return "Fixer completed edit and handed off to reviewer."
            if label == "collab/reviewer":
                assert "VALUE = 42" in prompt
                await provider.on_request("h2", "stagehands/handoff", {
                    "target": "collab/lead",
                    "message": "LGTM from reviewer: VALUE=42 verified.",
                })
                return "Reviewer approved and handed off to lead."
            if label == "collab/lead" and "LGTM from reviewer" in prompt:
                return "FINAL_COLLAB_SUCCESS"
            return "ok"

        factory = lambda *a, **kw: _CollabProvider(*a, behavior=behavior, **kw)
        service = Service(
            self.home,
            provider_factories={"codex": factory, "claude": factory, "gemini": factory},
        )
        self.addAsyncCleanup(service.close)

        await service.dispatch("repo.add", {"alias": "app", "path": str(self.repo)})
        await service.dispatch("task.new", {"label": "collab"})
        await service.dispatch("role.add", {"selector": "collab/lead", "provider": "codex", "repo": "app"})
        await service.dispatch("role.add", {"selector": "collab/reviewer", "provider": "gemini", "repo": "app"})
        await service.dispatch("link", {"source": "collab/reviewer", "target": "collab/lead", "wake_policy": "on-handoff"})
        await service.dispatch("role.activation", {"selector": "collab/lead", "mode": "on_event"})

        await service.dispatch("session.up", {"selector": "collab/lead", "prompt": "Coordinate the fix."})

        # Wait for the full 3-hop chain to finish back at collab/lead!
        lead_text = await self._wait_for_text(service, "collab/lead", "FINAL_COLLAB_SUCCESS")
        self.assertIn("Spawned collab/fixer routed to collab/reviewer", lead_text)
        self.assertIn("FINAL_COLLAB_SUCCESS", lead_text)

        # Verify all 3 roles exist and subagent event was recorded
        selectors = [r["selector"] for r in await service.dispatch("ps", {"task": "collab"})]
        self.assertEqual(sorted(selectors), ["collab/fixer", "collab/lead", "collab/reviewer"])
        events = service.store.events()
        self.assertTrue(any(e["event"] == "role.spawned_by_agent" for e in events))

    async def test_read_only_parent_cannot_escalate_subagent_to_write(self):
        factory = lambda *a, **kw: _CollabProvider(*a, behavior=lambda _p, _m: asyncio.sleep(0, result="done"), **kw)
        service = Service(self.home, provider_factories={"codex": factory, "claude": factory, "gemini": factory})
        self.addAsyncCleanup(service.close)
        await service.dispatch("repo.add", {"alias": "app", "path": str(self.repo)})
        await service.dispatch("task.new", {"label": "sec"})
        await service.dispatch("role.add", {"selector": "sec/reader", "provider": "codex", "repo": "app", "access": "read"})
        await service.dispatch("role.spawn_subagent", {
            "parent": "sec/reader", "name": "helper", "prompt": "Inspect files.", "checkout": "new",
        })
        helper = service.store.role("sec/helper")
        self.assertEqual(helper["access"], "read")

    async def test_broadcast_prompts_multiple_roles_at_once(self):
        seen = []

        async def behavior(provider: _CollabProvider, prompt: str) -> str:
            seen.append((provider._label, prompt))
            return f"ACK:{provider._label}"

        factory = lambda *a, **kw: _CollabProvider(*a, behavior=behavior, **kw)
        service = Service(self.home, provider_factories={"codex": factory, "claude": factory, "gemini": factory})
        self.addAsyncCleanup(service.close)
        await service.dispatch("repo.add", {"alias": "app", "path": str(self.repo)})
        await service.dispatch("task.new", {"label": "race"})
        await service.dispatch("role.add", {"selector": "race/claude-1", "provider": "claude", "repo": "app"})
        await service.dispatch("role.add", {"selector": "race/gemini-1", "provider": "gemini", "repo": "app"})

        res = await service.dispatch("task.broadcast", {"task": "race", "text": "Compare solutions."})
        self.assertEqual(len(res), 2)
        await self._wait_for_text(service, "race/claude-1", "ACK:race/claude-1")
        await self._wait_for_text(service, "race/gemini-1", "ACK:race/gemini-1")

    async def test_claude_bridge_routes_spawn_subagent_and_team_status(self):
        calls = []

        async def on_request(wire_id, method, params):
            calls.append((method, params))
            if method == SPAWN_METHOD:
                return {"selector": "t/sub", "state": "working"}
            if method == TEAM_STATUS_METHOD:
                return {"self": "t/lead", "roles": []}
            return {}

        bridge = PermissionBridge(on_request, allow_permissions=True, allow_handoff=True)

        async def send_frame(payload: dict) -> dict:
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
            return json.loads(bytes(written))

        spawn_res = await send_frame({
            "token": bridge._token,
            "method": SPAWN_METHOD,
            "params": {"name": "sub", "prompt": "Help out"},
        })
        self.assertTrue(spawn_res["ok"])
        self.assertEqual(spawn_res["result"]["selector"], "t/sub")

        status_res = await send_frame({
            "token": bridge._token,
            "method": TEAM_STATUS_METHOD,
            "params": {},
        })
        self.assertTrue(status_res["ok"])
        self.assertEqual(status_res["result"]["self"], "t/lead")


class SpawnModesAndModelPickerTests(unittest.TestCase):
    def test_spawn_review_mode_wires_shared_readonly_checkout_and_bidirectional_links(self):
        with TemporaryDirectory() as root:
            repo = Path(root).resolve() / "myrepo"
            _git_init(repo)
            client = Mock()
            client.call.side_effect = [
                {"alias": "myrepo", "path": str(repo)},  # repo.ensure
                [],  # task.list
                {"id": "t1", "label": "revtask"},  # task.new
                {"selector": "revtask/impl", "provider": "codex", "model": "gpt-5.3-codex", "state": "unstarted"},
                {"selector": "revtask/rev", "provider": "claude", "model": "sonnet", "state": "unstarted"},
                {"source": "revtask/impl", "target": "revtask/rev", "wake_policy": "on-handoff"},
                {"source": "revtask/rev", "target": "revtask/impl", "wake_policy": "on-handoff"},
                {},  # activation impl
                {},  # activation rev
                {"selector": "revtask/impl", "provider": "codex", "model": "gpt-5.3-codex", "state": "working"},
            ]
            args = parser().parse_args([
                "spawn", "--path", str(repo), "--task", "revtask",
                "--mode", "review",
                "--agents", "impl:codex:gpt-5.3-codex,rev:claude:sonnet",
                "--prompt", "Fix auth validation.",
                "--start", "--json",
            ])
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                execute(client, args)
            out = json.loads(stdout.getvalue())
            self.assertEqual(out["mode"], "review")
            self.assertEqual(len(out["links"]), 2)
            # Second role uses shared read-only checkout of impl
            rev_add = client.call.call_args_list[4].args[1]
            self.assertEqual(rev_add["checkout_of"], "revtask/impl")
            self.assertEqual(rev_add["access"], "read")
            self.assertEqual(rev_add["model"], "sonnet")

    def test_choose_model_picker_selects_preset_or_default(self):
        with patch("stagehands.terminal.curses.has_colors", return_value=False):
            # Default Enter picks Provider default -> None
            self.assertIsNone(_choose_model(Screen([10]), "claude"))
            # Down once picks first preset ('sonnet')
            self.assertEqual(_choose_model(Screen([curses.KEY_DOWN, 10]), "claude"), "sonnet")
            self.assertEqual(_choose_model(Screen([curses.KEY_DOWN, 10]), "gemini"), "gemini-2.5-pro")

    def test_format_links_collapses_bidirectional_routes_and_display_assignment_strips_footer(self):
        links = [
            {"source": "asdf/1", "target": "asdf/test", "wake_policy": "on-handoff"},
            {"source": "asdf/test", "target": "asdf/1", "wake_policy": "on-handoff"},
            {"source": "asdf/test", "target": "asdf/rev", "wake_policy": "manual"},
        ]
        self.assertEqual(_format_links(links), ["1 ↔ test  on-handoff", "test → rev  manual"])
        self.assertEqual(
            _display_assignment("Fix login bug.\n\n[Stagehands collaboration]\nYou are asdf/test..."),
            "Fix login bug.",
        )


if __name__ == "__main__":
    unittest.main()
