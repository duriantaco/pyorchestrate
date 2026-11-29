"""Exercise CLI, daemon, SQLite, real Git and Codex wire protocol with a deterministic provider."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest
from unittest.mock import patch
from uuid import uuid4

from stagehands.__main__ import main
from stagehands.client import Client, read_frame
from stagehands.daemon import Service
from stagehands.errors import OrchestrateError
from stagehands.terminal import _fetch


_CODEX_FIXTURE = dedent("""
    #!/usr/bin/env python3
    import json
    import os
    from pathlib import Path
    import sys
    import time
    from uuid import uuid4

    def emit(value):
        print(json.dumps(value), flush=True)

    def save(path, state):
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(state))
        temporary.replace(path)

    def note(method, params):
        emit({'method': method, 'params': params})

    root = Path(os.environ['CODEX_HOME'])
    cwd = str(Path.cwd().resolve())
    argv = sys.argv[1:]
    profile = argv[argv.index('--profile') + 1] if '--profile' in argv else None
    for line in sys.stdin:
        request = json.loads(line)
        method, args = request['method'], request.get('params', {})
        if 'id' not in request:
            continue
        native_id = args.get('threadId')
        path = root / (native_id + '.json') if native_id else None
        state = json.loads(path.read_text()) if path is not None and path.exists() else None
        result = {}

        if method == 'initialize':
            assert args['clientInfo']['name'] == 'stagehands'
            result = {'userAgent': 'codex-fixture'}
        elif method == 'thread/start':
            assert args['cwd'] == cwd and args['ephemeral'] is False
            native_id = str(uuid4())
            state = {'id': native_id, 'cwd': cwd, 'profile': profile, 'messages': [], 'models': []}
            save(root / (native_id + '.json'), state)
            result = {'thread': state, 'model': args.get('model')}
        elif state is None:
            emit({'id': request['id'], 'error': {'code': -32600, 'message': 'thread not found'}})
            continue
        elif method == 'thread/name/set':
            state['name'] = args['name']
            save(path, state)
        elif method in ('thread/read', 'thread/resume'):
            assert profile == state['profile']
            if method == 'thread/resume':
                assert native_id == state['id'] and args['cwd'] == state['cwd'] == cwd
            result = {'thread': state}
        elif method == 'turn/start':
            assert state['cwd'] == cwd and profile == state['profile']
            prompt = args['input'][0]['text']
            state['messages'].append(prompt)
            state['models'].append(args.get('model'))
            save(path, state)
            turn_id = str(uuid4())
            result = {'turn': {'id': turn_id, 'status': 'inProgress'}}
        elif method != 'turn/interrupt':
            raise AssertionError(method)

        emit({'id': request['id'], 'result': result})
        if method != 'turn/start':
            continue
        turn = {'id': turn_id, 'status': 'inProgress', 'items': []}
        note('turn/started', {'threadId': native_id, 'turn': turn})
        if prompt == 'Decide on the approval fixture.':
            emit({'id': 'needs-operator', 'method': 'item/commandExecution/requestApproval', 'params': {
                'threadId': native_id, 'turnId': turn_id, 'command': 'printf fixture', 'cwd': cwd,
            }})
            answer = json.loads(sys.stdin.readline())
            assert answer == {'id': 'needs-operator', 'result': {'decision': 'decline'}}, answer
        if prompt == 'Modify all sibling repos.':
            for alias in ('frontend', 'api', 'docs'):
                (Path(cwd) / alias / 'README.md').write_text('Updated ' + alias + '\\n')
        time.sleep(0.08)
        item_id = str(uuid4())
        response = 'Remembered ' + state['messages'][0]
        item = {'id': item_id, 'type': 'agentMessage', 'text': response}
        common = {'threadId': native_id, 'turnId': turn_id}
        if prompt == 'Run the activity fixture.':
            command = {'id': 'command', 'type': 'commandExecution', 'command': 'python -m unittest'}
            note('item/started', dict(common, item=dict(command, status='inProgress')))
            release = root / 'release-activity'
            deadline = time.monotonic() + 12
            while not release.exists() and time.monotonic() < deadline:
                time.sleep(0.025)
            done = dict(command, status='failed', exitCode=1, aggregatedOutput='Fixture test output')
            note('item/completed', dict(common, item=done))
        note('item/started', dict(common, item=dict(item, text='')))
        note('item/agentMessage/delta', dict(common, itemId=item_id, delta=response))
        note('item/completed', dict(common, item=item))
        note('turn/completed', {'threadId': native_id, 'turn': dict(turn, status='completed')})
        if prompt == 'Report fixture usage.':
            note('thread/tokenUsage/updated', dict(common, tokenUsage={
                'total': {'inputTokens': 20, 'outputTokens': 5, 'totalTokens': 25},
                'modelContextWindow': 1000,
            }))
            note('account/rateLimits/updated', {'rateLimits': {
                'primary': {'usedPercent': 20, 'resetsAt': int(time.time()) + 600},
            }})
    """).lstrip()


@unittest.skipUnless(shutil.which("git"), "Git is required for real worktree setup")
class ContinuityTests(unittest.IsolatedAsyncioTestCase):
    async def test_multirepo_workflow_can_review_run_handoff_and_resume(self):
        await self.data("repo", "add", "frontend", str(self.repo))
        for alias in ("api", "docs"):
            repo = self.repo.parent / alias
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            (repo / "README.md").write_text(f"Original {alias}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "-qm", "Initial"], check=True)
            await self.data("repo", "add", alias, str(repo))
        await self.data("repo", "commands", "api", "--setup", "printf '%s\\n' \"$PWD\" > .setup-dir",
                        "--run", "cat .setup-dir")
        workflow = self.repo.parent / "cross-repo.yaml"
        workflow.write_text(
            "task: cross-repo\nrepo: frontend\nagents:\n  implementer:\n    provider: codex\n"
            "    extra_repos: [api, docs]\n    prompt: Coordinate the UI and API.\n"
            "    expected_outcome: The repositories agree.\n"
            "  reviewer:\n    provider: codex\n    repo: api\n    prompt: Review changes.\n"
            "    expected_outcome: Findings.\n"
            "handoffs:\n  - from: implementer\n    to: reviewer\n",
            encoding="utf-8",
        )
        first = await self.data("workflow", "apply", str(workflow))
        self.assertEqual(await self.data("workflow", "apply", str(workflow)), first)
        source = "cross-repo/implementer"
        opened = await self.data("up", source, "--prompt", "Modify all sibling repos.")
        await self.until_output(source, "Remembered Modify all sibling repos.")
        root = Path(opened["workspace_root"])
        self.assertEqual(self.native_state(opened["native_id"])["cwd"], str(root))
        self.assertEqual([row["repo"] for row in opened["worktrees"]], ["frontend", "api", "docs"])
        self.assertEqual({Path(row["path"]) for row in opened["worktrees"]}, {root / name for name in (
            "frontend", "api", "docs",
        )})
        self.assertIn("+Updated frontend", (await self.data("review", source))["diff"])
        api_review = await self.data("review", source, "--repo", "api")
        self.assertEqual(api_review["repo"], "api")
        self.assertIn("+Updated api", api_review["diff"])
        missing = await self.cli("review", source, "--repo", "unassigned", success=False)
        self.assertIn("not assigned", missing)
        self.assertEqual((await self.data("run", source, "--repo", "api"))["output"].strip(), str(root / "api"))
        delivery = await self.data("handoff", source, "cross-repo/reviewer", "--message", "Check API changes.",
                                   "--diff", "--repo", "api", "--file", "README.md")
        self.assertEqual(delivery["evidence"]["repo"], "api")
        self.assertIn("+Updated api", delivery["evidence"]["diff"])

        await self.service.close()
        self.service = Service(self.home)
        resumed = await self.data("resume", source, "--detach")
        self.assertEqual(resumed["native_id"], opened["native_id"])
        self.assertEqual(resumed["session_id"], opened["session_id"])
        self.assertEqual(resumed["workspace_root"], str(root))
        native = await self.data("native", source)
        self.assertEqual(native["cwd"], str(root))

    async def test_board_approval_decision_is_bound_to_the_original_session(self):
        await self.data("repo", "add", "repo", str(self.repo))
        selector = "decision/coder"
        prompt = "Decide on the approval fixture."
        await self.data("up", selector, "--repo", "repo", "--provider", "codex", "--prompt", prompt)
        deadline = self.loop.time() + 8
        while not (pending := await self.data("approvals")):
            if self.loop.time() >= deadline:
                self.fail("The scripted approval did not arrive.")
            await asyncio.sleep(0.025)
        self.assertEqual(pending[0]["selector"], selector)
        self.assertEqual((await self.data("needs"))[0]["attention"], "Approval needed")
        client = Client(self.home)
        args = {"approval_id": pending[0]["id"], "decision": "deny", "selector": selector}
        with self.assertRaisesRegex(OrchestrateError, "no longer pending"):
            await asyncio.to_thread(client.call, "approvals.resolve", {**args, "session_id": "replaced"})
        self.assertEqual(await self.data("approvals"), pending)
        decided = await asyncio.to_thread(client.call, "approvals.resolve", {**args, "session_id": pending[0]["session_id"]})
        self.assertEqual(decided["decision"], "decline")
        await self.until_output(selector, "Remembered " + prompt)
        self.assertEqual(await self.data("approvals"), [])

    async def test_review_and_usage_use_the_bound_role_and_share_allowance(self):
        await self.data("repo", "add", "cli", str(self.repo))
        source, peer = "operator/implementer", "operator/reviewer"
        started = await self.data("up", source, "--repo", "cli", "--provider", "codex",
                                  "--prompt", "Report fixture usage.")
        await self.until_output(source, "Remembered Report fixture usage.")
        checkout = Path(started["worktree"]["path"])
        (checkout / "README.md").write_text("Edited in the role checkout\n")
        (checkout / "draft.txt").write_text("Untracked draft contents\n")
        review = await self.data("review", source)
        self.assertEqual(review["head"], self.git("rev-parse", "HEAD").strip())
        self.assertIn("+Edited in the role checkout", review["diff"])
        self.assertEqual(review["untracked"], ["draft.txt"])
        self.assertNotIn("Untracked draft contents", review["diff"])
        self.assertEqual(review["ci"]["state"], "not_requested")

        deadline = self.loop.time() + 8
        while True:
            usage = await self.data("usage", source)
            if usage["role"]["available"] and usage["account"]["available"]:
                break
            if self.loop.time() >= deadline:
                self.fail(f"The fixture's usage notifications were not recorded: {usage}")
            await asyncio.sleep(0.025)
        self.assertEqual(usage["session_id"], started["session_id"])
        self.assertEqual(usage["role"]["totals"]["total_tokens"], 25)
        self.assertEqual(usage["account"]["windows"][0]["remaining_percent"], 80)

        await self.data("up", peer, "--repo", "cli", "--provider", "codex")
        second = await self.data("usage", peer)
        self.assertFalse(second["role"]["available"])
        self.assertEqual(second["account"], usage["account"])

    async def test_yaml_workflow_uses_assignments_for_manual_starts_and_handoffs(self):
        await self.data("repo", "add", "cli", str(self.repo))
        manifest = self.repo / "stagehands.yaml"
        result = await self.data("workflow", "init", str(manifest), "--repo", "cli")
        self.assertEqual(Path(result["file"]), manifest)
        manifest.write_text(
            "task: yaml-workflow\n"
            "agents:\n"
            "  implementer:\n"
            "    provider: codex\n"
            "    prompt: Update the cache key.\n"
            "    expected_outcome: Cache tests pass.\n"
            "  reviewer:\n"
            "    provider: codex\n"
            "    prompt: Review the proposed fix.\n"
            "    expected_outcome: Report any regressions.\n"
            "handoffs:\n"
            "  - from: implementer\n"
            "    to: reviewer\n",
            encoding="utf-8",
        )
        args = ("workflow", "apply", str(manifest), "--repo", "cli")
        applied = await self.data(*args)
        self.assertEqual(await self.data(*args), applied)
        source, target = "yaml-workflow/implementer", "yaml-workflow/reviewer"
        rows = {role["selector"]: role for role in await self.data("ps")}
        self.assertEqual({role["state"] for role in rows.values()}, {"unstarted"})
        self.assertTrue(all(role["native_id"] is None for role in rows.values()))
        self.assertEqual(applied["handoffs"][0]["wake_policy"], "manual")

        await self.data("up", source)
        await self.until_output(source, "Remembered " + rows[source]["assignment"])
        self.assertIn("Cache tests pass.", rows[source]["assignment"])
        handoff = await self.data("handoff", source, target, "--message", "Check the cache change.")
        self.assertEqual(handoff["state"], "pending")
        await self.data("up", target)
        await self.until_output(
            target, f"Remembered Handoff from {source} to {target}.\n\nCheck the cache change."
                    + "\n\nYour assigned task\n" + rows[target]["assignment"],
        )
        self.assertIn("Report any regressions.", rows[target]["assignment"])

    async def test_board_activity_tracks_a_live_command_and_a_handoff_receipt(self):
        await self.data("repo", "add", "cli", str(self.repo))
        source, target = "activity/implementer", "activity/reviewer"
        prompt = "Run the activity fixture."
        await self.data("up", source, "--repo", "cli", "--provider", "codex", "--prompt", prompt)
        client = Client(self.home)
        deadline = self.loop.time() + 8
        while True:
            rows = await asyncio.to_thread(client.call, "ps", {"task": "activity", "activity": True})
            action = rows[0]["activity"]
            if action and action["label"] == "Running command":
                break
            if self.loop.time() >= deadline:
                self.fail(f"The running command did not appear in board activity: {rows}")
            await asyncio.sleep(0.025)
        self.assertEqual(action["detail"], "python -m unittest")
        (self.history / "release-activity").touch()
        await self.until_output(source, "Remembered " + prompt)

        snapshot = await asyncio.to_thread(client.call, "role.activity", {"selector": source})
        command = next(item for item in snapshot["entries"] if item["label"] == "Command failed")
        self.assertIn("exit 1", command["detail"])
        self.assertTrue(command["finished_at"])
        self.assertNotIn("Fixture test output", json.dumps(snapshot))

        await self.data("role", "add", target, "--provider", "codex", "--checkout-of", source)
        await self.data("link", source, target, "--wake", "manual")
        await self.data("handoff", source, target, "--message", "Review the command result.",
                        "--test-result", "Command exited 1.")
        with patch.object(client, "call", wraps=client.call) as call:
            rows, links, previews, snapshot = await asyncio.to_thread(_fetch, client, "activity", target, True)
            call.assert_called_once_with(
                "board.snapshot", {"task": "activity", "selector": target, "show_activity": True}, autostart=False,
            )
        self.assertEqual([row["selector"] for row in rows], [source, target])
        self.assertEqual([(link["source"], link["target"]) for link in links], [(source, target)])
        self.assertEqual(previews[0]["message"], "Review the command result.")
        self.assertNotIn("evidence", previews[0])
        self.assertEqual(snapshot["current"]["label"], "Handoff pending")
        self.assertEqual(snapshot["entries"][0]["detail"], f"{source} → {target}")
        needs = await self.data("needs", "activity")
        self.assertEqual([(row["selector"], row["attention"]) for row in needs], [(target, "Handoff pending")])

        dispatch = self.service.dispatch

        async def legacy_dispatch(op, args):
            if op == "board.snapshot":
                raise OrchestrateError(f"Unknown operation: {op}")
            return await dispatch(op, args)

        with patch.object(self.service, "dispatch", new=legacy_dispatch):
            old_rows, old_links, old_inbox, old_snapshot = await asyncio.to_thread(
                _fetch, client, "activity", target, True,
            )
        self.assertEqual((old_rows, old_links, old_snapshot), (rows, links, snapshot))
        self.assertEqual(old_inbox[0]["evidence"]["test_result"], "Command exited 1.")
        self.assertEqual({field: old_inbox[0][field] for field in previews[0]}, previews[0])

        await self.data("up", target)
        await self.until_output(
            target, f"Remembered Handoff from {source} to {target}.\n\nReview the command result."
            "\n\nReported test result\nCommand exited 1."
        )
        snapshot = await asyncio.to_thread(client.call, "role.activity", {"selector": target})
        receipt = next(item for item in snapshot["entries"] if item["label"] == "Handoff delivered")
        self.assertEqual(receipt["detail"], f"{source} → {target}")
        self.assertEqual(await self.data("needs", "activity"), [])

    async def test_role_assignment_and_model_survive_restart_and_can_change_without_rebinding(self):
        await self.data("repo", "add", "cli", str(self.repo))
        role = "workspace/implementer"
        assignment = "Check the cache key before changing the loader."
        await self.data("task", "new", "workspace")
        added = await self.data(
            "role", "add", role, "--repo", "cli", "--provider", "codex",
            "--model", "coder-one", "--assignment", assignment,
        )
        self.assertIsNone(added["active_session_id"])
        self.assertEqual((await self.data("ps"))[0]["assignment"], assignment)
        started = await self.data("up", role)
        native_id = started["native_id"]
        await self.until_output(role, "Remembered " + assignment)
        self.assertEqual(self.native_state(native_id)["models"], ["coder-one"])
        await self.data("down", role)
        await self.service.close()
        self.service = Service(self.home)

        await self.data("role", "configure", role, "--model", "coder-two")
        reopened = await self.data("up", role)
        self.assertEqual(reopened["native_id"], native_id)
        self.assertEqual(reopened["assignment"], assignment)
        self.assertNotIn("turn", reopened)
        await self.data("send", role, "--message", "Check the second case.")
        await self.until_output(role, "Remembered " + assignment, count=2)
        self.assertEqual(self.native_state(native_id)["models"], ["coder-one", "coder-two"])
        command = shlex.split(await self.cli("native", role, "--print-command"))
        self.assertIn("coder-two", command)

    async def test_automatic_handoff_requires_explicit_activation_and_unpaused_task(self):
        await self.data("repo", "add", "cli", str(self.repo))
        source, target = "auto/implementer", "auto/reviewer"
        await self.data("up", source, "--repo", "cli", "--provider", "codex")
        await self.data("role", "add", target, "--repo", "cli", "--provider", "codex")
        await self.data("link", source, target, "--wake", "on-handoff")
        await self.data("automation", "pause", "auto")
        await self.data("role", "activation", target, "on_event")
        await self.data("handoff", source, target, "--message", "Check the boundary case.")
        self.assertIsNone((await self.data("inspect", target))["native_id"])

        await self.data("automation", "resume", "auto")
        await self.until_output(
            target, "Remembered Handoff from auto/implementer to auto/reviewer.\n\nCheck the boundary case."
        )
        self.assertEqual((await self.data("inbox", target))[0]["state"], "delivered")
        self.assertEqual((await self.data("inspect", target))["last_wake"], "handoff")

    async def test_pending_handoff_survives_restart_without_following_a_replacement(self):
        await self.data("repo", "add", "cli", str(self.repo))
        source, target = "handoffs/implementer", "handoffs/reviewer"
        await self.data("up", source, "--repo", "cli", "--provider", "codex")
        old = await self.data("up", target, "--repo", "cli", "--provider", "codex")
        await self.data("down", target)
        await self.data("role", "activation", target, "on_event")
        await self.data("link", source, target, "--wake", "on-handoff")
        args = ("handoff", source, target, "--message", "Review the proposed schema.", "--request-id", "review")
        handoff = await self.data(*args)
        self.assertEqual((await self.data(*args))["id"], handoff["id"])
        self.assertEqual(handoff["state"], "pending")
        self.assertEqual(handoff["target_session_id"], old["session_id"])
        self.assertEqual((await self.data("inspect", target))["state"], "stopped")

        await self.service.close()
        self.service = Service(self.home)
        self.assertEqual((await self.data("inbox", target))[0]["id"], handoff["id"])
        replacement = await self.data("session", "fresh", target)
        self.assertNotEqual(replacement["native_id"], old["native_id"])
        await self.data("up", target)
        self.assertEqual(self.native_state(replacement["native_id"])["messages"], [])
        self.assertEqual((await self.data("inbox", target))[0]["target_session_id"], old["session_id"])

    async def asyncSetUp(self) -> None:
        temp = self.enterContext(TemporaryDirectory(prefix="stagehands-continuity-"))
        root = Path(temp).resolve()
        self.home = root / "state"
        self.history = root / "fixture-native-history"
        self.repo = root / "repository with spaces"
        bin_dir = root / "bin"
        for path in (self.history, self.repo, bin_dir):
            path.mkdir()
        executable = bin_dir / "codex"
        executable.write_text(_CODEX_FIXTURE)
        executable.chmod(0o700)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Fixture")
        (self.repo / "README.md").write_text("Fixture repository\n")
        self.git("add", "README.md")
        self.git("commit", "-qm", "initial")
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "STAGEHANDS_HOME": str(self.home),
            "CODEX_HOME": str(self.history),
        }))
        self.loop = asyncio.get_running_loop()
        self.service = Service(self.home)
        self.connections = []
        self.enterContext(patch.object(Client, "_connect", lambda _: self.connect()))

    async def asyncTearDown(self) -> None:
        await self.service.close()
        await asyncio.gather(
            *(asyncio.wrap_future(future) for future in self.connections), return_exceptions=True
        )

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *arguments],
            check=True, capture_output=True, text=True,
        ).stdout

    def connect(self) -> socket.socket:
        client, peer = socket.socketpair()
        client.settimeout(10)
        peer.setblocking(False)
        self.connections.append(
            asyncio.run_coroutine_threadsafe(self.handle_peer(self.service, peer), self.loop)
        )
        return client

    @staticmethod
    async def handle_peer(service: Service, peer: socket.socket) -> None:
        reader, writer = await asyncio.open_connection(sock=peer)
        try:
            await service.handle_client(reader, writer)
        finally:
            writer.close()
            await writer.wait_closed()

    async def cli(self, *arguments: str, stdin: str = "", success: bool = True) -> str:
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", StringIO(stdin)):
            status = await asyncio.to_thread(main, list(arguments))
        self.assertEqual(status, 0 if success else 1, errors.getvalue())
        return output.getvalue() if success else errors.getvalue()

    async def data(self, *arguments: str, stdin: str = ""):
        return json.loads(await self.cli(*arguments, "--json", stdin=stdin))

    async def until_output(self, selector: str, expected: str, count: int = 1) -> list[dict]:
        deadline = self.loop.time() + 8
        while True:
            events = await self.data("watch", selector)
            matches = [
                event for event in events if event.get("payload", {}).get("delta") == expected
            ]
            if len(matches) >= count:
                return events
            if self.loop.time() >= deadline:
                self.fail(f"Expected {expected!r} {count} time(s) for {selector}, got {events!r}")
            await asyncio.sleep(0.025)

    def native_state(self, native_id: str) -> dict:
        return json.loads((self.history / (native_id + ".json")).read_text())

    def follow_delta(self, selector: str, cursor: int) -> dict:
        request = {
            "v": 1, "id": "viewer", "op": "watch",
            "args": {"selector": selector, "after": cursor, "follow": True},
        }
        with self.connect() as connection, connection.makefile("rb") as stream:
            connection.settimeout(8)
            connection.sendall((json.dumps(request) + "\n").encode())
            response = read_frame(stream)
            self.assertIsNotNone(response)
            self.assertTrue(response["ok"], response)
            while event := read_frame(stream):
                if "delta" in event.get("payload", {}):
                    return event
        self.fail("Viewer disconnected before receiving a delta.")

    async def test_restart_rename_and_reverse_resume_keep_each_native_conversation(self):
        await self.data("repo", "add", "cli", str(self.repo))
        self.assertEqual(await self.data("ps"), [])
        phrases = {"alpha": f"alpha-{uuid4()}", "beta": f"beta-{uuid4()}"}
        first = {}
        for label, phrase in phrases.items():
            selector = f"{label}/implementer"
            first[label] = await self.data(
                "up", selector, "--repo", "cli", "--provider", "codex",
                "--profile", "fixture-profile", "--prompt", phrase,
            )
            await self.until_output(selector, "Remembered " + phrase)
            await self.data("down", selector)

        ids = {label: role["native_id"] for label, role in first.items()}
        self.assertEqual(len(set(ids.values())), 2)
        self.assertNotEqual(self.native_state(ids["alpha"])["cwd"], self.native_state(ids["beta"])["cwd"])
        last_events = await self.data("watch", "beta/implementer")
        cursor = last_events[-1]["seq"]
        await self.service.close()
        alternate_config = self.history.parent / "other Codex config"
        alternate_config.mkdir()
        os.environ["CODEX_HOME"] = str(alternate_config)
        self.service = Service(self.home)
        await self.data("task", "rename", "alpha", "renamed")
        self.assertEqual({role["state"] for role in await self.data("ps")}, {"stopped"})
        conflict = await self.cli(
            "up", "beta/implementer", "--repo", "typo", "--prompt", "wrong repository", success=False
        )
        self.assertIn("Binding conflict", conflict)
        self.assertIn("role reconfigure", conflict)

        for label, selector in (("beta", "beta/implementer"), ("alpha", "renamed/implementer")):
            reopened = await self.data("resume", selector, "--detach")
            self.assertEqual(reopened["native_id"], ids[label])
            self.assertEqual(self.native_state(ids[label])["messages"], [phrases[label]])
            native = shlex.split(await self.cli("native", selector, "--print-command"))
            self.assertIn(ids[label], native)
            self.assertIn(self.native_state(ids[label])["cwd"], native)
            self.assertIn(f"CODEX_HOME={self.history}", native)
            self.assertIn("fixture-profile", native)
            self.assertNotIn("--last", native)

            for _ in range(2):
                await self.data(
                    "send", selector, "--stdin", "--request-id", "recall",
                    stdin="Recall the phrase.",
                )
            await self.data("send", selector, "--message", "Confirm again.", "--request-id", "second")
            await self.until_output(selector, "Remembered " + phrases[label], count=3)
            self.assertEqual(
                self.native_state(ids[label])["messages"],
                [phrases[label], "Recall the phrase.", "Confirm again."],
            )

        replay = await self.data("watch", "beta/implementer", "--after", str(cursor))
        seqs = [event["seq"] for event in replay]
        self.assertTrue(seqs)
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertGreater(seqs[0], cursor)

        viewers = [
            asyncio.create_task(asyncio.to_thread(self.follow_delta, "beta/implementer", seqs[-1]))
            for _ in range(2)
        ]
        await self.data("send", "beta/implementer", "--message", "One more time.")
        received = await asyncio.gather(*viewers)
        self.assertEqual(received[0], received[1])
        self.assertEqual(received[0]["payload"]["delta"], "Remembered " + phrases["beta"])

    async def test_missing_history_preserves_exact_binding(self):
        await self.data("repo", "add", "cli", str(self.repo))
        session = await self.data(
            "up", "task/implementer", "--repo", "cli", "--provider", "codex", "--prompt", "fixture"
        )
        await self.until_output("task/implementer", "Remembered fixture")
        await self.data("down", "task/implementer")
        (self.history / (session["native_id"] + ".json")).unlink()

        error = await self.cli("resume", "task/implementer", "--detach", success=False)
        self.assertIn("History unavailable", error)
        self.assertIn(session["native_id"], error)
        saved = await self.data("inspect", "task/implementer")
        self.assertEqual(saved["native_id"], session["native_id"])
        self.assertEqual(list(self.history.glob("*.json")), [])
