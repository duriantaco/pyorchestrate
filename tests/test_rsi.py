"""Tests for leakage-isolated recursive self-improvement (RSI)."""

from __future__ import annotations

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from stagehands.__main__ import main as cli_main
from stagehands.errors import OrchestrateError
from stagehands.rsi import (
    BlindJudgeEvaluator,
    CommandEvaluator,
    EvalResult,
    RsiController,
    build_generation_brief,
    export_clean_snapshot,
    isolated_provider_env,
)
from stagehands.workspace import _git


def _has_yaml() -> bool:
    try:
        import yaml  # noqa: F401
        return True
    except ImportError:
        return False


def _git_commit(repo: Path, message: str, *, author: str = "Dev <dev@example.com>") -> str:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    name, email = author.split("<", 1)
    email = email.rstrip(">")
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", f"user.name={name.strip()}",
            "-c", f"user.email={email.strip()}",
            "-c", "commit.gpgsign=false",
            "commit", "-q", "-m", message,
        ],
        check=True,
    )
    return _git(repo, "rev-parse", "HEAD").decode("ascii").strip()


class FakeProvider:
    """In-process deterministic provider supporting both Codex and Claude roles."""

    def __init__(
        self,
        cwd: Path,
        profile: str | None,
        on_notice,
        on_request,
        *,
        handler,
        access: str = "write",
        config_dir: Path | None = None,
        model: str | None = None,
        **_kwargs,
    ):
        self.cwd = Path(cwd).resolve()
        self.profile = profile
        self.on_notice = on_notice
        self.on_request = on_request
        self.handler = handler
        self.access = access
        self.config_dir = Path(config_dir).resolve() if config_dir is not None else None
        self.model = model
        self.resolved_model = model or "fake-llm-1"
        self.read_only_toolset_verified = access == "read"
        self._native_id: str | None = None
        self._label: str | None = None
        self._tasks: list[asyncio.Task] = []

    @property
    def alive(self) -> bool:
        return True

    async def open(self) -> None:
        return None

    async def start(self, label: str) -> str:
        self._native_id = str(uuid4())
        self._label = label
        return self._native_id

    async def name(self, native_id: str, label: str) -> None:
        self._label = label

    async def resume(self, native_id: str) -> str:
        self._native_id = native_id
        return native_id

    async def turn(self, native_id: str, prompt: str) -> str:
        turn_id = str(uuid4())
        self._tasks.append(asyncio.create_task(self._run(native_id, turn_id, prompt)))
        return turn_id

    async def _run(self, native_id: str, turn_id: str, prompt: str) -> None:
        await asyncio.sleep(0)
        response = await self.handler(self, prompt)
        item_id = str(uuid4())
        common = {"threadId": native_id, "turnId": turn_id}
        await self.on_notice("item/started", {**common, "item": {"id": item_id, "type": "agentMessage", "text": ""}})
        await self.on_notice("item/agentMessage/delta", {**common, "itemId": item_id, "delta": response})
        await self.on_notice("item/completed", {**common, "item": {"id": item_id, "type": "agentMessage", "text": response}})
        await self.on_notice("turn/completed", {**common, "turn": {"id": turn_id, "status": "completed"}})

    async def interrupt(self, native_id: str, turn_id: str) -> None:
        return None

    async def close(self) -> None:
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


@unittest.skipUnless(shutil.which("git"), "Git is required for snapshot isolation tests")
class SnapshotAndEnvIsolationTests(unittest.TestCase):
    def test_export_clean_snapshot_strips_git_history_branches_and_common_dir(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        repo = root / "method"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "strategy.txt").write_text("v1\n", encoding="utf-8")
        c1 = _git_commit(repo, "Initial V1", author="Alice <alice@example.com>")
        (repo / "strategy.txt").write_text("v2\n", encoding="utf-8")
        c2 = _git_commit(repo, "RSI gen-2 fixing SECRET_BLIND_CASE_42", author="Bob <bob@example.com>")

        # Add extra branches that must never be visible in the clean snapshot.
        subprocess.run(["git", "-C", str(repo), "branch", "secret/blind-tests", c1], check=True)
        subprocess.run(["git", "-C", str(repo), "branch", "stagehands/rsi-gen-2", c2], check=True)

        snapshot = export_clean_snapshot(repo, c2, root / "clean_snap")
        self.assertEqual((snapshot / "strategy.txt").read_text(encoding="utf-8"), "v2\n")

        # Single-commit orphan history only.
        count = _git(snapshot, "rev-list", "--count", "HEAD").decode("ascii").strip()
        self.assertEqual(count, "1")

        # Zero lineage branches or sensitive commit metadata.
        branches = _git(snapshot, "branch", "-a").decode("utf-8")
        self.assertNotIn("secret/blind-tests", branches)
        self.assertNotIn("stagehands/rsi-gen-2", branches)
        log = _git(snapshot, "log", "--all", "--format=%an %ae %s").decode("utf-8")
        self.assertEqual(log.strip(), "Snapshot snapshot@invalid Snapshot")
        self.assertNotIn("SECRET_BLIND_CASE_42", log)
        self.assertNotIn("Alice", log)
        self.assertNotIn("Bob", log)

        # Completely separate .git common directory and worktree list.
        repo_common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()).resolve()
        snap_common = Path(_git(snapshot, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()).resolve()
        self.assertNotEqual(repo_common, snap_common)
        self.assertTrue(snap_common.is_relative_to(snapshot))

    def test_isolated_provider_env_copies_only_allowlisted_auth_and_blocks_transcripts(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        host_stagehands = root / "host_stagehands"
        host_codex = root / "host_codex"
        host_claude = root / "host_claude"
        for directory in (host_stagehands, host_codex / "sessions", host_claude / "projects" / "p1"):
            directory.mkdir(parents=True)

        (host_stagehands / "state.sqlite3").write_text("SECRET_SQLITE_TRANSCRIPTS", encoding="utf-8")
        (host_codex / "auth.json").write_text('{"token":"ok"}', encoding="utf-8")
        (host_codex / "history.jsonl").write_text("SECRET_CODEX_HISTORY", encoding="utf-8")
        (host_codex / "sessions" / "old.json").write_text("SECRET_SESSION", encoding="utf-8")
        (host_claude / ".credentials.json").write_text('{"key":"ok"}', encoding="utf-8")
        (host_claude / "CLAUDE.md").write_text("SECRET_MEMORY", encoding="utf-8")
        (host_claude / "projects" / "p1" / "abc.jsonl").write_text("SECRET_CLAUDE_TRANSCRIPT", encoding="utf-8")

        base_env = {
            "PATH": os.environ.get("PATH", ""),
            "STAGEHANDS_HOME": str(host_stagehands),
            "CODEX_HOME": str(host_codex),
            "CLAUDE_CONFIG_DIR": str(host_claude),
            "RSI_BLIND_PATH": "/secret/blind/suite",
            "GIT_DIR": "/some/host/.git",
        }
        sandbox = root / "sandbox"
        env = isolated_provider_env(sandbox, copy_auth=True, base_env=base_env)

        self.assertEqual(Path(env["STAGEHANDS_HOME"]), sandbox / "stagehands_home")
        self.assertEqual(Path(env["CODEX_HOME"]), sandbox / "codex_home")
        self.assertEqual(Path(env["CLAUDE_CONFIG_DIR"]), sandbox / "claude_config")
        self.assertNotIn("RSI_BLIND_PATH", env)
        self.assertNotIn("GIT_DIR", env)

        # Allowlisted auth copied.
        self.assertTrue((sandbox / "codex_home" / "auth.json").is_file())
        self.assertTrue((sandbox / "claude_config" / ".credentials.json").is_file())

        # Transcripts, memory, and SQLite state are strictly excluded.
        self.assertFalse((sandbox / "stagehands_home" / "state.sqlite3").exists())
        self.assertFalse((sandbox / "codex_home" / "history.jsonl").exists())
        self.assertFalse((sandbox / "codex_home" / "sessions").exists())
        self.assertFalse((sandbox / "claude_config" / "CLAUDE.md").exists())
        self.assertFalse((sandbox / "claude_config" / "projects").exists())

    def test_build_generation_brief_strips_any_zone_b_fields(self):
        poisoned_lineage = [
            {
                "generation": 1,
                "promoted": False,
                "reason": "blind_rejected",
                "dev_score": 0.75,
                "blind_summary": "SECRET_BLIND_TRACEBACK_XYZ",
                "blind_judge_verdict": {"raw_response": "SECRET_JUDGE_RATIONALE_XYZ"},
                "audit_score": "SECRET_AUDIT_999",
            }
        ]
        dev = EvalResult(passed=True, score=0.75, summary="DEV_VISIBLE_DIAGNOSTIC")
        brief = build_generation_brief(
            generation=2,
            active_commit="abcdef1234567890",
            workflow_file="stagehands.yaml",
            sanitized_lineage=poisoned_lineage,
            latest_dev=dev,
        )
        self.assertIn("DEV_VISIBLE_DIAGNOSTIC", brief)
        self.assertIn("gen-1: REJECTED", brief)
        self.assertNotIn("SECRET_BLIND_TRACEBACK_XYZ", brief)
        self.assertNotIn("SECRET_JUDGE_RATIONALE_XYZ", brief)
        self.assertNotIn("SECRET_AUDIT_999", brief)


@unittest.skipUnless(shutil.which("git"), "Git is required for RSI tests")
class BlindJudgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_blind_judge_randomizes_ab_strips_provenance_and_enforces_read_only(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        repo = root / "method"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "method.txt").write_text("baseline approach\n", encoding="utf-8")
        baseline = _git_commit(repo, "V0 baseline commit")
        (repo / "method.txt").write_text("improved approach IMPROVED_MARKER\n", encoding="utf-8")
        candidate = _git_commit(repo, "RSI gen-99 SECRET_PROPOSER_RATIONALE")

        observed = []

        async def judge_handler(provider: FakeProvider, prompt: str) -> str:
            observed.append((provider.access, provider.cwd, provider.config_dir, prompt))
            # Verify read-only enforcement and stripped provenance.
            self.assertEqual(provider.access, "read")
            self.assertNotIn("SECRET_PROPOSER_RATIONALE", prompt)
            self.assertNotIn(baseline[:10], prompt)
            self.assertNotIn(candidate[:10], prompt)
            self.assertNotIn("gen-99", prompt)
            # Verify workspace has single anonymized commit and both candidate dirs.
            self.assertEqual(_git(provider.cwd, "rev-list", "--count", "HEAD").decode().strip(), "1")
            a_text = (provider.cwd / "candidate_a" / "method.txt").read_text(encoding="utf-8")
            b_text = (provider.cwd / "candidate_b" / "method.txt").read_text(encoding="utf-8")
            if "IMPROVED_MARKER" in a_text:
                return "Technical note: A is stronger.\nWINNER: A"
            if "IMPROVED_MARKER" in b_text:
                return "Technical note: B is stronger.\nWINNER: B"
            return "WINNER: TIE"

        def factory(cwd, profile, on_notice, on_request, **kwargs):
            return FakeProvider(cwd, profile, on_notice, on_request, handler=judge_handler, **kwargs)

        evaluator = BlindJudgeEvaluator()
        # Test both presentation orders deterministically.
        for candidate_first, expected_a in ((True, "candidate"), (False, "baseline")):
            class FixedRng:
                def choice(self, seq):
                    return candidate_first

            verdict = await evaluator.compare(
                repo,
                baseline,
                candidate,
                {"provider": "claude", "model": "sonnet"},
                provider_factory=factory,
                rng=FixedRng(),
            )
            self.assertEqual(verdict.winner, "candidate")
            self.assertEqual(verdict.presented_order["A"], expected_a)

        # Ensure the two runs used distinct isolated config dirs.
        self.assertEqual(len(observed), 2)
        self.assertNotEqual(observed[0][2], observed[1][2])


@unittest.skipUnless(shutil.which("git"), "Git is required for full RSI loop tests")
class RecursiveSelfImprovementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.root / "stagehands_state"
        self.method_repo = self.root / "method_repo"
        self.external_suites = self.root / "external_suites"
        self.external_suites.mkdir()

        subprocess.run(["git", "init", "-q", "-b", "main", str(self.method_repo)], check=True)
        # Valid YAML 1.2 (JSON subset) so tests run both with and without PyYAML installed.
        v1_workflow = {
            "task": "method-loop",
            "repo": "method",
            "agents": {
                "improver": {
                    "provider": "codex",
                    "prompt": "METHOD_V1 propose a better self-improvement method.",
                    "expected_outcome": "Improved workflow and strategy.",
                }
            },
        }
        (self.method_repo / "stagehands.yaml").write_text(
            json.dumps(v1_workflow, indent=2) + "\n", encoding="utf-8"
        )
        (self.method_repo / "strategy.txt").write_text("v1\n", encoding="utf-8")
        self.v0_commit = _git_commit(self.method_repo, "Initial V1 method")

        # Zone A (dev): returns visible diagnostics based on strategy.txt.
        dev_script = self.external_suites / "dev_eval.py"
        dev_script.write_text(
            "import json, pathlib, sys\n"
            "text = pathlib.Path('strategy.txt').read_text().strip()\n"
            "scores = {'v1': 0.25, 'v2': 0.60, 'v3': 0.90, 'regressed': 0.80}\n"
            "passed = text in scores\n"
            "print(json.dumps({'passed': passed, 'score': scores.get(text, 0.0), "
            "'summary': f'DEV_DIAGNOSTIC_FOR_{text}'}))\n"
            "sys.exit(0 if passed else 1)\n",
            encoding="utf-8",
        )
        self.dev_cmd = f"{sys.executable} {dev_script}"

        # Zone B (blind): lives outside method_repo and emits a canary that MUST NEVER leak.
        blind_script = self.external_suites / "blind_eval.py"
        blind_script.write_text(
            "import json, pathlib, sys\n"
            "text = pathlib.Path('strategy.txt').read_text().strip()\n"
            "# Also verify snapshot is isolated (1 commit only).\n"
            "import subprocess\n"
            "count = subprocess.check_output(['git', 'rev-list', '--count', 'HEAD'], text=True).strip()\n"
            "assert count == '1', f'Snapshot leaked git history: {count}'\n"
            "scores = {'v1': 0.20, 'v2': 0.55, 'v3': 0.95, 'regressed': 0.10}\n"
            "score = scores.get(text, 0.0)\n"
            "passed = score >= 0.50\n"
            "print(json.dumps({'passed': passed, 'score': score, "
            "'summary': f'BLIND_SECRET_CANARY_999_{text}'}))\n"
            "sys.exit(0 if passed else 1)\n",
            encoding="utf-8",
        )
        self.blind_cmd = f"{sys.executable} {blind_script}"

        # Zone C (sealed audit): tracks invocations to verify it is NEVER run during step().
        self.audit_marker = self.external_suites / "audit_runs.log"
        audit_script = self.external_suites / "audit_eval.py"
        audit_script.write_text(
            "import json, pathlib\n"
            f"with open({str(self.audit_marker)!r}, 'a') as fh: fh.write('run\\n')\n"
            "text = pathlib.Path('strategy.txt').read_text().strip()\n"
            "scores = {'v1': 0.10, 'v2': 0.50, 'v3': 0.92}\n"
            "print(json.dumps({'passed': True, 'score': scores.get(text, 0.0), "
            "'summary': f'AUDIT_SECRET_TOKEN_{text}'}))\n",
            encoding="utf-8",
        )
        self.audit_cmd = f"{sys.executable} {audit_script}"

    async def test_v1_improves_method_to_v2_and_v2_uses_new_method_to_produce_v3_without_leakage(self):
        controller = RsiController(self.state)
        status = await controller.init_experiment(
            "self-opt",
            self.method_repo,
            dev_command=self.dev_cmd,
            blind_command=self.blind_cmd,
            audit_command=self.audit_cmd,
            blind_judge={"provider": "claude", "model": "sonnet"},
            min_margin=0.05,
            blind_budget=5,
        )
        self.assertEqual(status["active_commit"], self.v0_commit)
        self.assertEqual(status["blind_queries_used"], 0)
        self.assertFalse(self.audit_marker.exists())

        seen_prompts: list[tuple[str | None, str]] = []
        seen_config_dirs: list[Path | None] = []
        call_state = {"gen3_mode": False}

        async def agent_handler(provider: FakeProvider, prompt: str) -> str:
            seen_prompts.append((provider._label, prompt))
            seen_config_dirs.append(provider.config_dir)

            # HARD LEAKAGE ASSERTION: Blind and audit secrets must NEVER reach any improver role.
            self.assertNotIn("BLIND_SECRET_CANARY_999", prompt)
            self.assertNotIn("JUDGE_SECRET_REASONING", prompt)
            self.assertNotIn("AUDIT_SECRET_TOKEN", prompt)

            if "METHOD_V1" in prompt:
                # V1 proposes a structural upgrade to its OWN method: a 2-role workflow
                # (improver -> refiner via automatic on-handoff) for V2!
                v2_workflow = {
                    "task": "method-loop",
                    "repo": "method",
                    "agents": {
                        "improver": {
                            "provider": "codex",
                            "prompt": "METHOD_V2 draft improvement plan and hand off to refiner.",
                            "expected_outcome": "Handoff to refiner.",
                        },
                        "refiner": {
                            "provider": "claude",
                            "checkout_of": "improver",
                            "prompt": "METHOD_V2_REFINER apply refined strategy.",
                            "expected_outcome": "Refined strategy committed.",
                        },
                    },
                    "handoffs": [
                        {"from": "improver", "to": "refiner", "wake": "on-handoff"},
                    ],
                }
                (provider.cwd / "stagehands.yaml").write_text(
                    json.dumps(v2_workflow, indent=2) + "\n",
                    encoding="utf-8",
                )
                (provider.cwd / "strategy.txt").write_text("v2\n", encoding="utf-8")
                return "Proposed V2 two-role workflow."

            if "METHOD_V2_REFINER" in prompt:
                # V2's newly added refiner role runs because V1's method change was promoted!
                if call_state["gen3_mode"]:
                    # Gen 3 proposes a regression that passes dev (0.80) but fails blind (0.10).
                    (provider.cwd / "strategy.txt").write_text("regressed\n", encoding="utf-8")
                    return "Applied overfitted dev-only tweak."
                (provider.cwd / "strategy.txt").write_text("v3\n", encoding="utf-8")
                (provider.cwd / "stagehands.yaml").write_text(
                    (provider.cwd / "stagehands.yaml").read_text(encoding="utf-8").replace(
                        "METHOD_V2 draft", "METHOD_V3 draft"
                    ),
                    encoding="utf-8",
                )
                return "Refiner produced V3."

            if "METHOD_V2" in prompt or "METHOD_V3" in prompt:
                # Entry role hands off to the refiner role declared in V2's upgraded workflow.
                assert provider._label is not None
                task = provider._label.split("/", 1)[0]
                await provider.on_request(
                    "handoff-1",
                    "stagehands/handoff",
                    {"target": f"{task}/refiner", "message": "Refine the candidate method."},
                )
                return "Handed off to refiner."

            raise AssertionError(f"Unexpected prompt: {prompt}")

        async def judge_handler(provider: FakeProvider, prompt: str) -> str:
            self.assertEqual(provider.access, "read")
            rank = {"v1": 1, "v2": 2, "v3": 3, "regressed": 0}
            a_val = (provider.cwd / "candidate_a" / "strategy.txt").read_text().strip()
            b_val = (provider.cwd / "candidate_b" / "strategy.txt").read_text().strip()
            ra, rb = rank.get(a_val, 0), rank.get(b_val, 0)
            winner = "A" if ra > rb else "B" if rb > ra else "TIE"
            return f"JUDGE_SECRET_REASONING: compared {a_val} vs {b_val}\nWINNER: {winner}"

        def agent_factory(cwd, profile, on_notice, on_request, **kwargs):
            return FakeProvider(cwd, profile, on_notice, on_request, handler=agent_handler, **kwargs)

        def judge_factory(cwd, profile, on_notice, on_request, **kwargs):
            return FakeProvider(cwd, profile, on_notice, on_request, handler=judge_handler, **kwargs)

        rng = random.Random(42)

        # Generation 1: V1 -> V2 (should promote!)
        [gen1] = await controller.step(
            "self-opt", provider_factory=agent_factory, judge_provider_factory=judge_factory, rng=rng
        )
        self.assertTrue(gen1["promoted"])
        self.assertEqual(gen1["reason"], "blind_passed")
        v2_commit = gen1["candidate_commit"]
        self.assertEqual(controller.status("self-opt")["active_commit"], v2_commit)

        # Generation 2: V2 uses its OWN new 2-role workflow (improver -> refiner) to produce V3!
        [gen2] = await controller.step(
            "self-opt", provider_factory=agent_factory, judge_provider_factory=judge_factory, rng=rng
        )
        self.assertTrue(gen2["promoted"])
        self.assertEqual(gen2["parent_commit"], v2_commit)
        v3_commit = gen2["candidate_commit"]
        self.assertEqual(controller.status("self-opt")["active_commit"], v3_commit)
        # Confirm V2's refiner role actually executed!
        self.assertTrue(any(label == "rsi-self-opt-gen-2/refiner" for label, _ in seen_prompts))

        # Generation 3: Candidate passes Zone A dev (0.80) but fails Zone B blind (0.10) -> rejected!
        call_state["gen3_mode"] = True
        [gen3] = await controller.step(
            "self-opt", provider_factory=agent_factory, judge_provider_factory=judge_factory, rng=rng
        )
        self.assertFalse(gen3["promoted"])
        self.assertEqual(gen3["reason"], "blind_rejected")
        # Active commit remains V3!
        self.assertEqual(controller.status("self-opt")["active_commit"], v3_commit)

        # Generation 4: Verify Gen 3's Zone B rejection leaked ZERO blind details into Gen 4's prompt!
        [gen4] = await controller.step(
            "self-opt", provider_factory=agent_factory, judge_provider_factory=judge_factory, rng=rng
        )
        self.assertFalse(gen4["promoted"])
        gen4_entry_prompts = [p for label, p in seen_prompts if label == "rsi-self-opt-gen-4/improver"]
        self.assertEqual(len(gen4_entry_prompts), 1)
        self.assertIn("gen-3: REJECTED", gen4_entry_prompts[0])
        self.assertIn("DEV_DIAGNOSTIC_FOR_v3", gen4_entry_prompts[0])
        self.assertNotIn("BLIND_SECRET_CANARY_999", gen4_entry_prompts[0])
        self.assertNotIn("JUDGE_SECRET_REASONING", gen4_entry_prompts[0])

        # Verify sanitized lineage.jsonl contains ZERO blind secrets, while private/blind_audit.jsonl has them.
        lineage_text = (self.state / "rsi" / "self-opt" / "lineage.jsonl").read_text(encoding="utf-8")
        private_text = (self.state / "rsi" / "self-opt" / "private" / "blind_audit.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("BLIND_SECRET_CANARY_999", lineage_text)
        self.assertNotIn("JUDGE_SECRET_REASONING", lineage_text)
        self.assertIn("BLIND_SECRET_CANARY_999", private_text)
        self.assertIn("JUDGE_SECRET_REASONING", private_text)

        # Verify Zone C audit was NEVER called during steps, and works cleanly on explicit audit().
        self.assertFalse(self.audit_marker.exists())
        audit = await controller.audit("self-opt", compare_baseline=True)
        self.assertAlmostEqual(audit["baseline"]["score"], 0.10)
        self.assertAlmostEqual(audit["active"]["score"], 0.92)
        self.assertAlmostEqual(audit["score_delta"], 0.82)
        self.assertEqual(len(self.audit_marker.read_text(encoding="utf-8").splitlines()), 2)

        # Verify every generation used its own isolated provider config directory.
        gen1_dirs = {d for (label, _), d in zip(seen_prompts, seen_config_dirs) if label and "gen-1" in label}
        gen2_dirs = {d for (label, _), d in zip(seen_prompts, seen_config_dirs) if label and "gen-2" in label}
        self.assertTrue(gen1_dirs.isdisjoint(gen2_dirs))

    async def test_dev_failure_and_invalid_workflow_do_not_spend_blind_budget(self):
        controller = RsiController(self.state)
        await controller.init_experiment(
            "budget-guard",
            self.method_repo,
            dev_command=self.dev_cmd,
            blind_command=self.blind_cmd,
            blind_budget=1,
        )

        step_num = {"n": 0}

        async def agent_handler(provider: FakeProvider, prompt: str) -> str:
            step_num["n"] += 1
            if step_num["n"] == 1:
                # Invalid workflow syntax -> rejected before blind gate.
                (provider.cwd / "stagehands.yaml").write_text("{broken\n", encoding="utf-8")
            elif step_num["n"] == 2:
                # Fails Zone A dev suite -> rejected before blind gate.
                (provider.cwd / "strategy.txt").write_text("unknown_fail\n", encoding="utf-8")
            else:
                # Valid candidate -> spends the 1 allowed blind query.
                (provider.cwd / "strategy.txt").write_text("v2\n", encoding="utf-8")
            return "done"

        def factory(cwd, profile, on_notice, on_request, **kwargs):
            return FakeProvider(cwd, profile, on_notice, on_request, handler=agent_handler, **kwargs)

        [g1] = await controller.step("budget-guard", provider_factory=factory)
        self.assertEqual(g1["reason"], "invalid_workflow")
        self.assertFalse(g1["blind_queried"])
        self.assertEqual(controller.status("budget-guard")["blind_queries_used"], 0)

        [g2] = await controller.step("budget-guard", provider_factory=factory)
        self.assertEqual(g2["reason"], "dev_failed")
        self.assertFalse(g2["blind_queried"])
        self.assertEqual(controller.status("budget-guard")["blind_queries_used"], 0)

        [g3] = await controller.step("budget-guard", provider_factory=factory)
        self.assertTrue(g3["promoted"])
        self.assertTrue(g3["blind_queried"])
        self.assertEqual(controller.status("budget-guard")["blind_queries_used"], 1)
        self.assertEqual(controller.status("budget-guard")["blind_budget_remaining"], 0)

        # Next step must fail immediately because blind budget (1/1) is exhausted.
        with self.assertRaisesRegex(OrchestrateError, "Blind evaluation budget exhausted"):
            await controller.step("budget-guard", provider_factory=factory)

    def test_cli_rsi_init_list_status_lineage_and_audit(self):
        env = dict(os.environ, STAGEHANDS_HOME=str(self.state))

        def run_cli(*args: str) -> dict | list:
            out, err = StringIO(), StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
                code = cli_main([*args, "--json"])
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())

        created = run_cli(
            "rsi", "init", "cli-exp",
            "--repo", str(self.method_repo),
            "--dev-cmd", self.dev_cmd,
            "--blind-cmd", self.blind_cmd,
            "--audit-cmd", self.audit_cmd,
            "--blind-budget", "3",
        )
        self.assertEqual(created["name"], "cli-exp")
        self.assertEqual(created["blind_budget"], 3)

        listed = run_cli("rsi", "list")
        self.assertEqual([item["name"] for item in listed], ["cli-exp"])

        status = run_cli("rsi", "status", "cli-exp")
        self.assertEqual(status["active_commit"], self.v0_commit)

        lineage = run_cli("rsi", "lineage", "cli-exp")
        self.assertEqual(lineage, [])

        audit = run_cli("rsi", "audit", "cli-exp", "--compare-baseline")
        self.assertAlmostEqual(audit["active"]["score"], 0.10)
        self.assertAlmostEqual(audit["score_delta"], 0.0)


if __name__ == "__main__":
    unittest.main()
