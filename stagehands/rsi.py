"""Leakage-isolated recursive self-improvement (RSI) engine for stagehands.

Separates the system into three strictly firewalled layers:
  - Frozen trusted core: this controller, snapshot exporter, evaluators, and lineage ledger.
  - Mutable method repository (versioned as Git commits M_0, M_1, ...): contains the
    stagehands workflow manifest plus prompts, rubrics, and helper scripts.
    Generation k executes M_k's own workflow to propose M'_{k+1}; if promoted,
    Generation k+1 executes M_{k+1}'s new workflow to propose M'_{k+2}.
  - Three-zone evaluation firewall:
      Zone A (dev): detailed diagnostics visible to the next generation.
      Zone B (blind gate): runs on stripped single-commit snapshots in isolated
          provider/state directories; exposes ONLY a 1-bit promotion decision back
          to the improver lineage (full details stay in private operator audit logs).
      Zone C (sealed audit): never executed during optimization steps and never
          fed back to the improver.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from uuid import uuid4

from .daemon import Service
from .errors import OrchestrateError
from .runtime import private_directory
from .store import _check_label
from .workflow import DEFAULT_PATH, Workflow, load_workflow_text
from .workspace import _GIT_LOCAL_ENV, _git


DEFAULT_REPO_ALIAS = "method"
DEFAULT_BLIND_RUBRIC = (
    "Compare candidate_a and candidate_b solely on technical quality, clarity, and "
    "generalizability as an improvement method. Ignore formatting quirks and do not "
    "guess which is newer. End your response with exactly one line: "
    "'WINNER: A', 'WINNER: B', or 'WINNER: TIE'."
)
_DIFF_LIMIT = 64 * 1024
_SUMMARY_LIMIT = 4096
_STRIP_ENV_KEYS = frozenset({
    "STAGEHANDS_HOME",
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    *_GIT_LOCAL_ENV,
})
_CODEX_AUTH_FILES = ("auth.json", "config.toml")
_CLAUDE_AUTH_FILES = (".credentials.json",)
_WINNER_RE = re.compile(r"(?im)^\s*WINNER\s*:\s*(A|B|TIE)\b")
_FIXED_GIT_DATE = "2000-01-01T00:00:00Z"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _truncate(text: str, limit: int = _SUMMARY_LIMIT) -> str:
    cleaned = "".join(ch for ch in text if ch.isprintable() or ch in "\n\t").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _resolve_commit(repo: Path, rev: str) -> str:
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode("ascii").strip()


def _extract_archive(repo: Path, commit: str, destination: Path) -> str:
    """Extract tracked files of an exact commit into destination without any .git metadata."""
    sha = _resolve_commit(repo, commit)
    archive = _git(repo, "archive", "--format=tar", sha)
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
        root = destination.resolve()
        for member in bundle.getmembers():
            if member.issym() or member.islnk() or member.isdev():
                continue
            target = (root / member.name).resolve()
            if not target.is_relative_to(root):
                raise OrchestrateError(f"Unsafe path in archive: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = bundle.extractfile(member)
                if extracted is not None:
                    with extracted, target.open("wb") as sink:
                        shutil.copyfileobj(extracted, sink)
                    os.chmod(target, member.mode & 0o777)
    return sha


def export_clean_snapshot(repo: Path, commit: str, destination: Path) -> Path:
    """Export an exact commit as a standalone single-commit Git repo with zero lineage.

    Prevents worktree/.git leakage: no shared .git common dir, no branch names,
    no commit history, no reflogs, and anonymized commit metadata.
    """
    destination = destination.expanduser().resolve()
    if destination.exists():
        raise OrchestrateError(f"Snapshot destination already exists: {destination}")
    _extract_archive(repo, commit, destination)
    _init_anonymized_git_repo(destination)
    return destination


def _init_anonymized_git_repo(directory: Path) -> None:
    env = {
        key: value for key, value in os.environ.items()
        if key not in _GIT_LOCAL_ENV
    }
    env.update(
        GIT_AUTHOR_NAME="Snapshot",
        GIT_AUTHOR_EMAIL="snapshot@invalid",
        GIT_AUTHOR_DATE=_FIXED_GIT_DATE,
        GIT_COMMITTER_NAME="Snapshot",
        GIT_COMMITTER_EMAIL="snapshot@invalid",
        GIT_COMMITTER_DATE=_FIXED_GIT_DATE,
    )
    for args in (
        ("init", "-q", "-b", "main"),
        ("add", "-A"),
        ("-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "Snapshot"),
    ):
        result = subprocess.run(["git", "-C", str(directory), *args], env=env, capture_output=True)
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise OrchestrateError(detail or f"Failed to initialize clean snapshot in {directory}.")


def _copy_allowlisted_files(source_dir: Path, target_dir: Path, filenames: tuple[str, ...]) -> None:
    try:
        if not source_dir.is_dir():
            return
    except OSError:
        return
    for name in filenames:
        candidate = source_dir / name
        try:
            if candidate.is_file() and not candidate.is_symlink():
                dest = target_dir / name
                shutil.copy2(candidate, dest)
                with suppress(OSError):
                    os.chmod(dest, 0o600)
        except OSError:
            continue


def isolated_provider_env(
    sandbox_root: Path,
    *,
    copy_auth: bool = True,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Create isolated STAGEHANDS_HOME, CODEX_HOME, and CLAUDE_CONFIG_DIR directories.

    Never copies transcripts, session histories, SQLite state, or memory files.
    """
    source_env = dict(os.environ if base_env is None else base_env)
    sandbox_root = sandbox_root.expanduser().resolve()
    private_directory(sandbox_root)
    stagehands_home = private_directory(sandbox_root / "stagehands_home")
    codex_home = private_directory(sandbox_root / "codex_home")
    claude_dir = private_directory(sandbox_root / "claude_config")

    if copy_auth:
        host_codex = Path(source_env.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        host_claude = Path(source_env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
        _copy_allowlisted_files(host_codex, codex_home, _CODEX_AUTH_FILES)
        _copy_allowlisted_files(host_claude, claude_dir, _CLAUDE_AUTH_FILES)

    env = {
        key: value for key, value in source_env.items()
        if key not in _STRIP_ENV_KEYS and not key.startswith("RSI_")
    }
    env["STAGEHANDS_HOME"] = str(stagehands_home)
    env["CODEX_HOME"] = str(codex_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_dir)
    return env


def anonymized_snapshot_diff(tree_a: Path, tree_b: Path) -> str:
    """Compute a bounded diff between two clean extracted trees with anonymized paths."""
    env = {key: value for key, value in os.environ.items() if key not in _GIT_LOCAL_ENV}
    result = subprocess.run(
        [
            "git", "diff", "--no-index", "--no-ext-diff", "--no-textconv",
            "--no-color", "--", str(tree_a), str(tree_b),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    # git diff --no-index exits 0 (no diff) or 1 (diff found); >1 indicates error.
    if result.returncode not in (0, 1):
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise OrchestrateError(detail or "Unable to compute anonymized snapshot diff.")
    raw = result.stdout.decode("utf-8", errors="replace")
    raw = raw.replace(str(tree_a), "candidate_a").replace(str(tree_b), "candidate_b")
    if len(raw) > _DIFF_LIMIT:
        return raw[: _DIFF_LIMIT - 25] + "\n[Diff truncated]\n"
    return raw


def _parse_eval_output(output: str, exit_code: int | None, timed_out: bool) -> EvalResult:
    """Parse structured JSON evaluation output if present, else fall back to exit code."""
    if timed_out:
        return EvalResult(
            passed=False, score=0.0, summary=_truncate(output or "Evaluation command timed out."),
            exit_code=None, timed_out=True,
        )
    text = output.strip()
    parsed = None
    if text:
        candidates = [text]
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines and lines[-1] != text:
            candidates.append(lines[-1])
        for blob in candidates:
            if blob.startswith("{") and blob.endswith("}"):
                try:
                    data = json.loads(blob)
                except ValueError:
                    continue
                if isinstance(data, dict) and ("passed" in data or "score" in data):
                    parsed = data
                    break
    if parsed is not None:
        passed_raw = parsed.get("passed")
        score_raw = parsed.get("score")
        passed = bool(passed_raw) if isinstance(passed_raw, bool) else (exit_code == 0)
        if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool):
            score = float(score_raw)
        else:
            score = 1.0 if passed else 0.0
        summary_raw = parsed.get("summary")
        summary = _truncate(str(summary_raw)) if summary_raw is not None else _truncate(text)
        return EvalResult(passed=passed, score=score, summary=summary, exit_code=exit_code, timed_out=False)

    passed = exit_code == 0
    return EvalResult(
        passed=passed,
        score=1.0 if passed else 0.0,
        summary=_truncate(text or ("Passed" if passed else f"Exited with status {exit_code}")),
        exit_code=exit_code,
        timed_out=False,
    )


def _parse_winner(response: str) -> str:
    matches = _WINNER_RE.findall(response or "")
    if not matches:
        return "TIE"
    return matches[-1].upper()


@dataclass(frozen=True)
class EvalResult:
    passed: bool
    score: float
    summary: str
    exit_code: int | None = None
    timed_out: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class BlindJudgeVerdict:
    winner: str  # "candidate", "baseline", or "tie"
    presented_order: dict[str, str]  # {"A": "candidate"|"baseline", "B": ...}
    raw_response: str

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class RsiConfig:
    name: str
    method_repo: str
    baseline_commit: str
    active_commit: str
    repo_alias: str = DEFAULT_REPO_ALIAS
    workflow_file: str = str(DEFAULT_PATH)
    entry_role: str | None = None
    proposer_role: str | None = None
    dev_command: str | None = None
    blind_command: str | None = None
    audit_command: str | None = None
    blind_judge: dict | None = None
    min_margin: float = 0.0
    require_dev_pass: bool = True
    blind_budget: int | None = None
    command_timeout: float = 120.0
    turn_timeout: float = 300.0
    active_dev_score: float | None = None
    active_blind_score: float | None = None
    generation: int = 0
    blind_queries_used: int = 0
    created_at: str = ""

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> RsiConfig:
        return cls(**data)


class CommandEvaluator:
    """Evaluates a pinned commit in a stripped single-commit snapshot with scrubbed env."""

    async def evaluate(
        self,
        repo: Path,
        commit: str,
        command: str,
        *,
        timeout: float = 120.0,
    ) -> EvalResult:
        with TemporaryDirectory(prefix="stagehands-rsi-eval-") as temp:
            root = Path(temp).resolve()
            snapshot = export_clean_snapshot(repo, commit, root / "snapshot")
            env = isolated_provider_env(root / "sandbox", copy_auth=False)
            env["RSI_SNAPSHOT_DIR"] = str(snapshot)
            result = await _run_command_with_env(command, snapshot, env=env, timeout=timeout)
            return _parse_eval_output(result["output"], result["exit_code"], result["timed_out"])


async def _run_command_with_env(
    command: str, checkout: Path, *, env: dict[str, str], timeout: float
) -> dict:
    """Run a shell command in checkout with an explicit scrubbed environment."""
    # Temporarily pass env directly to create_subprocess_exec without mutating os.environ.
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    read_fd, write_fd = os.pipe()
    tail = bytearray()
    output_limit = 64 * 1024

    async def capture() -> bool:
        truncated = False
        while chunk := await reader.read(8192):
            tail.extend(chunk)
            if len(tail) > output_limit:
                del tail[:-output_limit]
                truncated = True
        return truncated

    try:
        with os.fdopen(read_fd, "rb") as source, os.fdopen(write_fd, "wb") as sink:
            transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), source)
            try:
                process = await asyncio.create_subprocess_exec(
                    "/bin/sh", "-c", command,
                    cwd=checkout,
                    env=env,
                    start_new_session=True,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=sink,
                    stderr=asyncio.subprocess.STDOUT,
                )
                sink.close()
                capture_task = asyncio.create_task(capture())
                timed_out = False
                try:
                    async with asyncio.timeout(timeout):
                        await process.wait()
                        await asyncio.shield(capture_task)
                except TimeoutError:
                    timed_out = True
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, 9)
                    transport.close()
                    await process.wait()
                except BaseException:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, 9)
                    capture_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await capture_task
                    await process.wait()
                    raise
                truncated = await capture_task
            finally:
                transport.close()
    except OSError as error:
        raise OrchestrateError(f"Could not run evaluation command in {checkout}: {error}") from error

    output = tail.decode("utf-8", errors="replace")
    if truncated:
        output = "[Earlier output truncated]\n" + output
    return {"exit_code": None if timed_out else process.returncode, "output": output, "timed_out": timed_out}


def _service_kwargs(
    sandbox: Path,
    *,
    provider_factory: Callable | None = None,
    provider_factories: dict[str, Callable] | None = None,
) -> dict:
    config_dirs = {
        "codex": sandbox / "codex_home",
        "claude": sandbox / "claude_config",
    }
    kwargs: dict = {"config_dirs": config_dirs}
    if provider_factories is not None:
        kwargs["provider_factories"] = provider_factories
    elif provider_factory is not None:
        kwargs["provider_factories"] = {"codex": provider_factory, "claude": provider_factory}
    return kwargs


async def _wait_for_task_completion(service: Service, task_label: str, *, timeout: float) -> dict[str, str]:
    """Wait until all roles and queued/running turns in a task finish, returning final outputs."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        roles = service.store.roles(task_label)
        role_ids = {role["id"] for role in roles}
        sessions = [
            service._session(role["active_session_id"])
            for role in roles
            if role["active_session_id"]
        ]
        session_ids = [session["id"] for session in sessions if session is not None]

        active_workers = [
            worker for sid, worker in list(service.turn_workers.items())
            if sid in session_ids and not worker.done()
        ]
        pending_turns = 0
        if session_ids:
            placeholders = ", ".join("?" for _ in session_ids)
            row = service.db.execute(
                f"SELECT COUNT(*) AS count FROM turns WHERE session_id IN ({placeholders}) "
                "AND state IN ('queued', 'submitting', 'running')",
                tuple(session_ids),
            ).fetchone()
            pending_turns = row["count"] if row else 0

        # Check if any eligible automatic handoff is still waiting to wake.
        pending_auto_handoffs = 0
        if role_ids:
            placeholders = ", ".join("?" for _ in role_ids)
            rows = service.db.execute(
                f"SELECT id FROM handoffs WHERE target_role_id IN ({placeholders}) AND state='pending'",
                tuple(role_ids),
            ).fetchall()
            for row in rows:
                if service.routing.eligibility(row["id"])["available"]:
                    pending_auto_handoffs += 1

        if not active_workers and pending_turns == 0 and pending_auto_handoffs == 0:
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise OrchestrateError(f"Timed out waiting for task {task_label!r} to finish.")
        await asyncio.sleep(min(0.05, remaining))

    outputs: dict[str, str] = {}
    for role in service.store.roles(task_label):
        sid = role["active_session_id"]
        if not sid:
            outputs[role["name"]] = ""
            continue
        events = service.store.events(after=0, session_id=sid, limit=1000)
        chunks: list[str] = []
        for event in events:
            if event["event"] == "item.agent_message.delta":
                delta = event["payload"].get("delta")
                if isinstance(delta, str):
                    chunks.append(delta)
            elif event["event"] == "item.completed":
                item = event["payload"].get("item", {})
                if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                    chunks.append(item["text"])
        outputs[role["name"]] = "".join(chunks)
    return outputs


class BlindJudgeEvaluator:
    """Anonymized read-only A/B LLM judge running in an isolated stagehands Service."""

    async def compare(
        self,
        repo: Path,
        baseline_commit: str,
        candidate_commit: str,
        judge_config: dict,
        *,
        provider_factory: Callable | None = None,
        rng: secrets.SystemRandom | None = None,
        timeout: float = 180.0,
    ) -> BlindJudgeVerdict:
        provider = judge_config.get("provider", "codex")
        if provider not in ("codex", "claude"):
            raise OrchestrateError("Blind judge provider must be codex or claude.")
        model = judge_config.get("model")
        rubric = judge_config.get("rubric") or DEFAULT_BLIND_RUBRIC

        chooser = rng or secrets.SystemRandom()
        candidate_first = bool(chooser.choice([True, False]))
        if candidate_first:
            order = {"A": "candidate", "B": "baseline"}
            commit_a, commit_b = candidate_commit, baseline_commit
        else:
            order = {"A": "baseline", "B": "candidate"}
            commit_a, commit_b = baseline_commit, candidate_commit

        with TemporaryDirectory(prefix="stagehands-rsi-judge-") as temp:
            root = Path(temp).resolve()
            sandbox = root / "sandbox"
            isolated_provider_env(sandbox, copy_auth=provider_factory is None)
            workspace = root / "blind_workspace"
            tree_a = workspace / "candidate_a"
            tree_b = workspace / "candidate_b"
            _extract_archive(repo, commit_a, tree_a)
            _extract_archive(repo, commit_b, tree_b)
            diff_text = anonymized_snapshot_diff(tree_a, tree_b)
            _init_anonymized_git_repo(workspace)

            service = Service(
                sandbox / "stagehands_home",
                **_service_kwargs(sandbox, provider_factory=provider_factory),
            )
            try:
                service.store.add_repo("blind", workspace)
                task_label = f"blind-{uuid4().hex[:8]}"
                service.store.new_task(task_label)
                selector = f"{task_label}/judge"
                service.store.add_role(
                    selector,
                    provider,
                    "blind",
                    access="read",
                    worktree="existing",
                    model=model,
                )
                prompt = (
                    "You are performing a blind A/B evaluation of two anonymized method snapshots.\n"
                    "Both snapshots are located in your read-only workspace under `candidate_a/` "
                    "and `candidate_b/`.\n\n"
                    f"Rubric:\n{rubric}\n\n"
                    "Anonymized diff (candidate_a -> candidate_b):\n"
                    f"```diff\n{diff_text or '(no textual difference)'}\n```\n\n"
                    "Respond with a brief technical assessment and end with a final line containing "
                    "exactly one of: WINNER: A, WINNER: B, or WINNER: TIE."
                )
                await service.up(selector, prompt=prompt)
                outputs = await _wait_for_task_completion(service, task_label, timeout=timeout)
                raw = outputs.get("judge", "")
            finally:
                await service.close()

        letter = _parse_winner(raw)
        winner = order[letter] if letter in ("A", "B") else "tie"
        return BlindJudgeVerdict(winner=winner, presented_order=order, raw_response=_truncate(raw))


def build_generation_brief(
    *,
    generation: int,
    active_commit: str,
    workflow_file: str,
    sanitized_lineage: list[dict],
    latest_dev: EvalResult | None,
) -> str:
    """Build the Generation k brief using ONLY Zone A diagnostics and 1-bit lineage history.

    Enforces the information firewall by construction: never accepts or formats Zone B
    failure logs, per-case blind scores, blind judge rationales, or Zone C audit results.
    """
    lines = [
        f"=== Recursive Self-Improvement Generation {generation} ===",
        f"Active method revision: {active_commit[:12]}",
        f"Method workflow file: {workflow_file}",
        "",
        "Goal: Propose an improvement to this method repository (prompts, workflow topology in "
        f"{workflow_file}, rubrics, or supporting scripts) that improves both task performance "
        "and how future generations make improvements.",
        "Make your edits directly in your checkout so they can be captured as a candidate revision.",
    ]
    if sanitized_lineage:
        lines.append("")
        lines.append("Recent generation outcomes (Zone B blind gate exposes promoted/rejected only):")
        for entry in sanitized_lineage[-8:]:
            gen = entry.get("generation")
            outcome = "PROMOTED" if entry.get("promoted") else "REJECTED"
            reason = entry.get("reason") or ("passed" if entry.get("promoted") else "rejected")
            dev_score = entry.get("dev_score")
            dev_part = f", dev_score={dev_score:.4f}" if isinstance(dev_score, (int, float)) else ""
            lines.append(f"  - gen-{gen}: {outcome} ({reason}{dev_part})")
    if latest_dev is not None:
        lines.append("")
        lines.append("Latest Zone A (dev suite) diagnostics:")
        lines.append(f"  passed={latest_dev.passed}  score={latest_dev.score:.4f}")
        if latest_dev.summary:
            lines.append(f"  summary:\n{latest_dev.summary}")
    return "\n".join(lines)


def _load_workflow_from_commit(repo: Path, commit: str, workflow_file: str, repo_alias: str) -> Workflow:
    try:
        raw = _git(repo, "show", f"{commit}:{workflow_file}").decode("utf-8")
    except (OrchestrateError, UnicodeDecodeError) as error:
        raise OrchestrateError(
            f"Could not read {workflow_file!r} at commit {commit[:12]}: {error}"
        ) from error
    try:
        return load_workflow_text(raw, repo=repo_alias)
    except OrchestrateError as error:
        raise OrchestrateError(f"Invalid workflow {workflow_file!r} at {commit[:12]}: {error}") from error


def _select_roles(workflow: Workflow, entry_role: str | None, proposer_role: str | None) -> tuple[str, str]:
    names = [agent.name for agent in workflow.agents]
    entry = entry_role or names[0]
    if entry not in names:
        raise OrchestrateError(f"Entry role {entry!r} is not declared in the workflow ({', '.join(names)}).")
    if proposer_role is not None:
        if proposer_role not in names:
            raise OrchestrateError(f"Proposer role {proposer_role!r} is not declared in the workflow.")
        proposer = proposer_role
    else:
        writers = [agent.name for agent in workflow.agents if agent.access == "write"]
        proposer = writers[-1] if writers else entry
    return entry, proposer


def _generation_workflow_payload(
    workflow: Workflow,
    *,
    task_label: str,
    repo_alias: str,
    active_commit: str,
    entry_role: str,
    brief: str,
) -> dict:
    payload = workflow.as_payload()
    payload["task"] = task_label
    for name, entry in payload["agents"].items():
        if entry["repo"] == repo_alias and "checkout_of" not in entry:
            entry["base"] = active_commit
        if name == entry_role:
            entry["prompt"] = f"{brief}\n\n{entry['prompt']}"
    return payload


def _capture_candidate_commit(worktree_path: Path, base_commit: str, generation: int) -> str:
    """Commit any working-tree edits in the proposer worktree and return the resulting HEAD SHA."""
    status = _git(worktree_path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status:
        _git(worktree_path, "add", "-A")
        env = {key: value for key, value in os.environ.items() if key not in _GIT_LOCAL_ENV}
        env.update(
            GIT_AUTHOR_NAME="stagehands-rsi",
            GIT_AUTHOR_EMAIL="rsi@invalid",
            GIT_COMMITTER_NAME="stagehands-rsi",
            GIT_COMMITTER_EMAIL="rsi@invalid",
        )
        result = subprocess.run(
            [
                "git", "-C", str(worktree_path), "-c", "commit.gpgsign=false",
                "commit", "-q", "-m", f"RSI candidate gen-{generation}",
            ],
            env=env,
            capture_output=True,
        )
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise OrchestrateError(detail or "Failed to commit candidate changes.")
    return _resolve_commit(worktree_path, "HEAD")


def _update_git_ref(repo: Path, ref: str, commit: str) -> None:
    _git(repo, "update-ref", ref, commit)


class RsiController:
    """Outer frozen controller managing leakage-isolated recursive self-improvement."""

    def __init__(
        self,
        state_home: Path,
        *,
        command_evaluator: CommandEvaluator | None = None,
        blind_judge_evaluator: BlindJudgeEvaluator | None = None,
    ):
        self.state_home = state_home.expanduser().resolve()
        self.root = private_directory(self.state_home / "rsi")
        self.command_evaluator = command_evaluator or CommandEvaluator()
        self.blind_judge_evaluator = blind_judge_evaluator or BlindJudgeEvaluator()

    def _exp_dir(self, name: str) -> Path:
        _check_label(name, "RSI experiment name")
        return self.root / name

    def _config_path(self, name: str) -> Path:
        return self._exp_dir(name) / "config.json"

    def _lineage_path(self, name: str) -> Path:
        return self._exp_dir(name) / "lineage.jsonl"

    def _private_audit_path(self, name: str) -> Path:
        return self._exp_dir(name) / "private" / "blind_audit.jsonl"

    def _save_config(self, config: RsiConfig) -> None:
        exp_dir = private_directory(self._exp_dir(config.name))
        private_directory(exp_dir / "private")
        path = self._config_path(config.name)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(config.as_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)

    def load_config(self, name: str) -> RsiConfig:
        path = self._config_path(name)
        if not path.is_file():
            raise OrchestrateError(f"Unknown RSI experiment: {name}")
        return RsiConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list_experiments(self) -> list[dict]:
        experiments = []
        for entry in sorted(self.root.iterdir()):
            config_file = entry / "config.json"
            if entry.is_dir() and config_file.is_file():
                config = RsiConfig.from_dict(json.loads(config_file.read_text(encoding="utf-8")))
                experiments.append(self._status_dict(config))
        return experiments

    def lineage(self, name: str) -> list[dict]:
        self.load_config(name)
        path = self._lineage_path(name)
        if not path.is_file():
            return []
        entries = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
        return entries

    def _append_jsonl(self, path: Path, record: dict) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n")

    def _status_dict(self, config: RsiConfig) -> dict:
        entries = self.lineage(config.name)
        promoted_count = sum(1 for entry in entries if entry.get("promoted"))
        remaining = (
            max(0, config.blind_budget - config.blind_queries_used)
            if config.blind_budget is not None else None
        )
        return {
            "name": config.name,
            "method_repo": config.method_repo,
            "workflow_file": config.workflow_file,
            "baseline_commit": config.baseline_commit,
            "active_commit": config.active_commit,
            "generation": config.generation,
            "promoted_count": promoted_count,
            "active_dev_score": config.active_dev_score,
            "blind_queries_used": config.blind_queries_used,
            "blind_budget": config.blind_budget,
            "blind_budget_remaining": remaining,
            "has_dev_suite": config.dev_command is not None,
            "has_blind_suite": config.blind_command is not None,
            "has_blind_judge": config.blind_judge is not None,
            "has_audit_suite": config.audit_command is not None,
        }

    def status(self, name: str) -> dict:
        return self._status_dict(self.load_config(name))

    async def init_experiment(
        self,
        name: str,
        method_repo: Path,
        *,
        repo_alias: str = DEFAULT_REPO_ALIAS,
        workflow_file: str = str(DEFAULT_PATH),
        entry_role: str | None = None,
        proposer_role: str | None = None,
        dev_command: str | None = None,
        blind_command: str | None = None,
        audit_command: str | None = None,
        blind_judge: dict | None = None,
        min_margin: float = 0.0,
        require_dev_pass: bool = True,
        blind_budget: int | None = None,
        command_timeout: float = 120.0,
        turn_timeout: float = 300.0,
    ) -> dict:
        _check_label(name, "RSI experiment name")
        _check_label(repo_alias, "repository alias")
        if self._config_path(name).exists():
            raise OrchestrateError(f"RSI experiment already exists: {name}")
        if blind_budget is not None and blind_budget < 1:
            raise OrchestrateError("Blind budget must be a positive integer.")
        if blind_judge is not None:
            provider = blind_judge.get("provider")
            if provider not in ("codex", "claude"):
                raise OrchestrateError("Blind judge provider must be codex or claude.")

        repo = method_repo.expanduser().resolve()
        if not repo.is_dir():
            raise OrchestrateError(f"Method repository directory is missing: {repo}")
        baseline_commit = _resolve_commit(repo, "HEAD")
        workflow = _load_workflow_from_commit(repo, baseline_commit, workflow_file, repo_alias)
        _select_roles(workflow, entry_role, proposer_role)

        _update_git_ref(repo, f"refs/stagehands/rsi/{name}/baseline", baseline_commit)
        _update_git_ref(repo, f"refs/stagehands/rsi/{name}/active", baseline_commit)

        active_dev_score = None
        if dev_command:
            dev_res = await self.command_evaluator.evaluate(repo, baseline_commit, dev_command, timeout=command_timeout)
            active_dev_score = dev_res.score

        config = RsiConfig(
            name=name,
            method_repo=str(repo),
            baseline_commit=baseline_commit,
            active_commit=baseline_commit,
            repo_alias=repo_alias,
            workflow_file=workflow_file,
            entry_role=entry_role,
            proposer_role=proposer_role,
            dev_command=dev_command,
            blind_command=blind_command,
            audit_command=audit_command,
            blind_judge=blind_judge,
            min_margin=min_margin,
            require_dev_pass=require_dev_pass,
            blind_budget=blind_budget,
            command_timeout=command_timeout,
            turn_timeout=turn_timeout,
            active_dev_score=active_dev_score,
            created_at=_now(),
        )
        self._save_config(config)
        return self._status_dict(config)

    async def step(
        self,
        name: str,
        *,
        generations: int = 1,
        provider_factory: Callable | None = None,
        judge_provider_factory: Callable | None = None,
        rng: secrets.SystemRandom | None = None,
    ) -> list[dict]:
        if generations < 1:
            raise OrchestrateError("Generations must be at least 1.")
        results = []
        for _ in range(generations):
            results.append(
                await self._run_one_generation(
                    name,
                    provider_factory=provider_factory,
                    judge_provider_factory=judge_provider_factory,
                    rng=rng,
                )
            )
        return results

    async def _run_one_generation(
        self,
        name: str,
        *,
        provider_factory: Callable | None,
        judge_provider_factory: Callable | None,
        rng: secrets.SystemRandom | None,
    ) -> dict:
        config = self.load_config(name)
        has_blind_gate = config.blind_command is not None or config.blind_judge is not None
        if (
            has_blind_gate
            and config.blind_budget is not None
            and config.blind_queries_used >= config.blind_budget
        ):
            raise OrchestrateError(
                f"Blind evaluation budget exhausted for {name!r} "
                f"({config.blind_queries_used}/{config.blind_budget})."
            )

        repo = Path(config.method_repo)
        parent_commit = config.active_commit
        generation = config.generation + 1

        # 1. Load M_k's OWN workflow directly from active_commit (true recursion).
        workflow = _load_workflow_from_commit(repo, parent_commit, config.workflow_file, config.repo_alias)
        entry_role, proposer_role = _select_roles(workflow, config.entry_role, config.proposer_role)

        # 2. Build firewalled brief (Zone A dev diagnostics + 1-bit past promotion outcomes ONLY).
        prior_lineage = self.lineage(name)
        latest_dev = None
        if config.dev_command:
            latest_dev = await self.command_evaluator.evaluate(
                repo, parent_commit, config.dev_command, timeout=config.command_timeout
            )
        brief = build_generation_brief(
            generation=generation,
            active_commit=parent_commit,
            workflow_file=config.workflow_file,
            sanitized_lineage=prior_lineage,
            latest_dev=latest_dev,
        )

        # 3. Execute Generation k in an isolated per-generation Service & provider sandbox.
        task_label = f"rsi-{config.name}-gen-{generation}"
        payload = _generation_workflow_payload(
            workflow,
            task_label=task_label,
            repo_alias=config.repo_alias,
            active_commit=parent_commit,
            entry_role=entry_role,
            brief=brief,
        )

        run_root = private_directory(self._exp_dir(name) / "runs" / f"gen-{generation}")
        sandbox = run_root / "sandbox"
        isolated_provider_env(sandbox, copy_auth=provider_factory is None)

        service = Service(
            run_root / "stagehands_home",
            **_service_kwargs(sandbox, provider_factory=provider_factory),
        )
        try:
            service.store.add_repo(config.repo_alias, repo)
            await service.dispatch("workflow.apply", payload)
            await service.up(f"{task_label}/{entry_role}")
            await _wait_for_task_completion(service, task_label, timeout=config.turn_timeout)
            proposer_row = service.store.role(f"{task_label}/{proposer_role}")
            proposer_worktree = service.store.worktree(proposer_row["id"])
            if proposer_worktree is None or not proposer_worktree["provisioned"]:
                raise OrchestrateError(f"Proposer role {proposer_role!r} never provisioned a worktree.")
            candidate_commit = _capture_candidate_commit(Path(proposer_worktree["path"]), parent_commit, generation)
            await service._task_archive(task_label, archived=True)
        finally:
            await service.close()

        # 4. Validate candidate & run Zone A (dev) and Zone B (blind gate).
        dev_result: EvalResult | None = None
        blind_result: EvalResult | None = None
        judge_verdict: BlindJudgeVerdict | None = None
        promoted = False
        reason = "rejected"
        blind_queried = False

        if candidate_commit == parent_commit:
            reason = "no_changes"
        else:
            _update_git_ref(repo, f"refs/stagehands/rsi/{name}/gen-{generation}", candidate_commit)
            # Ensure the proposed method still defines a valid workflow before spending blind budget.
            try:
                candidate_wf = _load_workflow_from_commit(
                    repo, candidate_commit, config.workflow_file, config.repo_alias
                )
                _select_roles(candidate_wf, config.entry_role, config.proposer_role)
            except OrchestrateError as error:
                dev_result = EvalResult(passed=False, score=0.0, summary=f"Invalid workflow: {error}")
                reason = "invalid_workflow"
            else:
                if config.dev_command:
                    dev_result = await self.command_evaluator.evaluate(
                        repo, candidate_commit, config.dev_command, timeout=config.command_timeout
                    )
                if dev_result is not None and config.require_dev_pass and not dev_result.passed:
                    reason = "dev_failed"
                else:
                    # Cross into Zone B (blind gate).
                    gate_checks: list[bool] = []
                    if config.blind_command:
                        if config.active_blind_score is None:
                            baseline_blind = await self.command_evaluator.evaluate(
                                repo, parent_commit, config.blind_command, timeout=config.command_timeout
                            )
                            config.active_blind_score = baseline_blind.score
                        blind_result = await self.command_evaluator.evaluate(
                            repo, candidate_commit, config.blind_command, timeout=config.command_timeout
                        )
                        blind_queried = True
                        gate_checks.append(
                            blind_result.passed
                            and (blind_result.score >= config.active_blind_score + config.min_margin)
                        )
                    if config.blind_judge:
                        judge_verdict = await self.blind_judge_evaluator.compare(
                            repo,
                            parent_commit,
                            candidate_commit,
                            config.blind_judge,
                            provider_factory=judge_provider_factory,
                            rng=rng,
                            timeout=config.turn_timeout,
                        )
                        blind_queried = True
                        gate_checks.append(judge_verdict.winner == "candidate")

                    if blind_queried:
                        config.blind_queries_used += 1

                    if gate_checks:
                        promoted = all(gate_checks)
                        reason = "blind_passed" if promoted else "blind_rejected"
                    else:
                        promoted = dev_result.passed if dev_result is not None else True
                        reason = "dev_passed" if promoted else "dev_failed"

        if promoted:
            config.active_commit = candidate_commit
            _update_git_ref(repo, f"refs/stagehands/rsi/{name}/active", candidate_commit)
            if dev_result is not None:
                config.active_dev_score = dev_result.score
            if blind_result is not None:
                config.active_blind_score = blind_result.score

        config.generation = generation
        self._save_config(config)

        # 5. Record SANITIZED lineage (safe for future generations: ZERO Zone B details).
        sanitized_entry = {
            "generation": generation,
            "timestamp": _now(),
            "parent_commit": parent_commit,
            "candidate_commit": candidate_commit,
            "promoted": promoted,
            "reason": reason,
            "dev_passed": dev_result.passed if dev_result is not None else None,
            "dev_score": dev_result.score if dev_result is not None else None,
            "dev_summary": dev_result.summary if dev_result is not None else None,
            "blind_queried": blind_queried,
        }
        self._append_jsonl(self._lineage_path(name), sanitized_entry)

        # 6. Record PRIVATE operator-only blind audit log (NEVER read by build_generation_brief).
        if blind_queried:
            private_entry = {
                "generation": generation,
                "timestamp": _now(),
                "parent_commit": parent_commit,
                "candidate_commit": candidate_commit,
                "promoted": promoted,
                "blind_command_result": blind_result.as_dict() if blind_result is not None else None,
                "blind_judge_verdict": judge_verdict.as_dict() if judge_verdict is not None else None,
            }
            self._append_jsonl(self._private_audit_path(name), private_entry)

        return sanitized_entry

    async def audit(self, name: str, *, compare_baseline: bool = False) -> dict:
        """Run Zone C (sealed audit suite) on clean snapshots without modifying lineage."""
        config = self.load_config(name)
        if not config.audit_command:
            raise OrchestrateError(f"No Zone C audit command configured for {name!r}.")
        repo = Path(config.method_repo)
        active_eval = await self.command_evaluator.evaluate(
            repo, config.active_commit, config.audit_command, timeout=config.command_timeout
        )
        result = {
            "name": config.name,
            "generation": config.generation,
            "active_commit": config.active_commit,
            "active": active_eval.as_dict(),
        }
        if compare_baseline:
            baseline_eval = await self.command_evaluator.evaluate(
                repo, config.baseline_commit, config.audit_command, timeout=config.command_timeout
            )
            result["baseline_commit"] = config.baseline_commit
            result["baseline"] = baseline_eval.as_dict()
            result["score_delta"] = active_eval.score - baseline_eval.score
        return result
