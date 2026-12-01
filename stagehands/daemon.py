"""Own local providers and the durable event stream over a private Unix socket."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import stat
import sys
from uuid import uuid4

from . import VERSION
from .activity import EVENT_KINDS, project
from .client import MAX_FRAME, PROTOCOL
from .errors import HistoryUnavailable, OrchestrateError
from .lifecycle import run_command, validate_timeout, workspace_env
from .providers import codex
from .review import inspect_review
from .routing import Routing
from .runtime import home, private_directory, socket_path
from .store import Store
from .usage import account_usage_update, role_usage_update, summarize_account, summarize_role
from .workflow import WorkflowAgent, parse_workflow
from .workspace import Workspace


TURN_EVENTS = {
    "item/started": "item.started",
    "item/agentMessage/delta": "item.agent_message.delta",
    "item/completed": "item.completed",
}
APPROVAL_METHODS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "claude/permission/request",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def identifier() -> str:
    return uuid4().hex


def provider_module(provider: str):
    if provider == "claude":
        from .providers import claude
        return claude
    if provider == "gemini":
        from .providers import gemini
        return gemini
    return codex


class Service:
    def __init__(
        self,
        directory: Path,
        *,
        provider_factory: Callable = codex.Codex,
        provider_factories: dict[str, Callable] | None = None,
        config_dirs: dict[str, Path] | None = None,
    ):
        self.store = Store(directory)
        self.db = self.store.db
        self.routing = Routing(self.store)
        self.provider_factory = provider_factory
        self.provider_factories = dict(provider_factories or {})
        self.config_dirs = {key: Path(value).expanduser().resolve() for key, value in (config_dirs or {}).items()}
        self.providers = {}
        self.turn_workers: dict[str, asyncio.Task] = {}
        self.turn_results: dict[str, asyncio.Future[str]] = {}
        self.active_turns: dict[str, str] = {}
        self.pending_notices: dict[str, list[tuple[str, dict]]] = defaultdict(list)
        self.releasing: set[str] = set()
        self.streamed_items: dict[str, set[str]] = defaultdict(set)
        self.role_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.workspace_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.task_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.approvals: dict[str, tuple[dict, asyncio.Future[str]]] = {}
        self.changed = asyncio.Event()
        self.stopping = asyncio.Event()
        self.closed = False
        self._recover()

    def _row(self, sql: str, *args) -> dict | None:
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row is not None else None

    def _session(self, session_id: str | None) -> dict | None:
        return self._row("SELECT * FROM sessions WHERE id = ?", session_id) if session_id else None

    def _turn(self, turn_id: str) -> dict:
        row = self._row("SELECT * FROM turns WHERE id = ?", turn_id)
        if row is None:
            raise OrchestrateError(f"Unknown turn: {turn_id}")
        return row

    def _event(self, kind: str, *, role: dict, session=None, turn=None, payload=None, actor_id="operator") -> dict:
        event = self.store.event(
            kind, task_id=role["task_id"], session_id=session, turn_id=turn,
            payload=payload, actor_id=actor_id,
        )
        self._wake_viewers()
        return event

    def _wake_viewers(self) -> None:
        self.changed.set()
        self.changed = asyncio.Event()

    def _recover(self) -> None:
        with self.db:
            rows = self.db.execute(
                "SELECT t.id turn_id, t.session_id, t.handoff_id, r.task_id FROM turns t "
                "JOIN sessions s ON s.id=t.session_id JOIN roles r ON r.id=s.role_id "
                "WHERE t.state IN ('submitting','running')"
            ).fetchall()
            for row in rows:
                self.db.execute(
                    "UPDATE turns SET state='interrupted', finished_at=? WHERE id=?", (now(), row["turn_id"])
                )
                if row["handoff_id"]:
                    self.db.execute(
                        "UPDATE handoffs SET state='uncertain' WHERE id=? AND state='queued'",
                        (row["handoff_id"],),
                    )
                self.store.event(
                    "turn.interrupted", task_id=row["task_id"], session_id=row["session_id"],
                    turn_id=row["turn_id"], payload={"reason": "daemon restarted; turn was not retried"},
                )
            self.db.execute(
                "UPDATE sessions SET state='recoverable' "
                "WHERE state IN ('working','waiting','idle','opening') AND native_id IS NOT NULL"
            )
            self.db.execute(
                "UPDATE sessions SET state='history_unavailable', failure=? "
                "WHERE state='opening' AND native_id IS NULL",
                ("Daemon stopped before the provider returned a native conversation ID.",),
            )

    def _view(self, role: dict, *, details: bool = False) -> dict:
        session = self._session(role.get("active_session_id"))
        active_provider = self.providers.get(session["id"]) if session else None
        view = {
            "selector": role["selector"],
            "task_label": role["task_label"],
            "repo": role.get("repo"),
            "extra_repos": role.get("extra_repos", []),
            "provider": role["provider"],
            "profile": role.get("profile"),
            "model": role.get("model"),
            "effective_model": getattr(active_provider, "resolved_model", None),
            "assignment": role.get("assignment"),
            "activation": role["trigger_mode"],
            "checkout_of": role.get("checkout_of"),
            "access": role["access"],
            "state": "disabled" if role["trigger_mode"] == "disabled" else (
                "stopped" if role["suspended"] else session["state"] if session else "unstarted"
            ),
            "last_wake": session["last_wake"] if session else None,
            "role_id": role["id"],
            "session_id": session["id"] if session else None,
            "native_id": session["native_id"] if session else None,
        }
        if details:
            worktree = self.store.worktree(role["id"])
            try:
                changes = self.store.worktree_changes(role["id"])
            except OrchestrateError as error:
                changes = {"error": str(error)}
            enforcement = None
            if role["access"] == "read" and active_provider:
                if role["provider"] == "codex":
                    enforcement = "codex-read-only"
                elif role["provider"] == "gemini":
                    enforcement = "gemini-plan-mode"
                elif active_provider.read_only_toolset_verified:
                    enforcement = "claude-read-tools-only"
            view.update(
                role=role,
                session=session,
                worktree=worktree,
                changes=changes,
                access_enforced=enforcement,
                history_error=session["failure"] if session and session["state"] == "history_unavailable" else None,
            )
            if view["extra_repos"]:
                view["worktrees"] = self.store.worktrees(role["id"])
                view["workspace_root"] = session["native_cwd"] if session else None
                if worktree and session is None:
                    try:
                        view["workspace_root"] = self.store.role_cwd(role, worktree)
                    except OrchestrateError as error:
                        view["workspace_error"] = str(error)
        return view

    @staticmethod
    def _enabled(role: dict) -> None:
        if role["task_lifecycle"] == "archived":
            raise OrchestrateError(f"Task is archived. Run 'stagehands task restore {role['task_label']}'.")
        if role["trigger_mode"] == "disabled":
            raise OrchestrateError(f"Role is disabled: {role['selector']}")

    @staticmethod
    def _history_unavailable(role: dict, session: dict, message: str) -> HistoryUnavailable:
        provider = session["provider"]
        config_dir = session.get("native_config_dir") or str(provider_module(provider).config_directory())
        return HistoryUnavailable(
            f"History unavailable for {role['selector']}. {provider} ID "
            f"{session['native_id'] or '(not recorded)'}, checkout {session['native_cwd']}, "
            f"profile {session['profile'] or '(default)'}, provider state {config_dir}. {message} "
            f"Use 'stagehands session relink {role['selector']} --native-id NATIVE_ID' or "
            f"'stagehands session fresh {role['selector']}' to choose a replacement."
        )

    def _provider_config_dir(self, provider: str) -> Path:
        if provider in self.config_dirs:
            return self.config_dirs[provider]
        return provider_module(provider).config_directory()

    def _add_session(self, role: dict, worktree: dict, *, native_id: str | None = None) -> dict:
        session_id = identifier()
        old_id = role["active_session_id"]
        cwd = self.store.role_cwd(role, worktree)
        with self.db:
            self.db.execute(
                "INSERT INTO sessions "
                "(id,role_id,provider,profile,native_id,native_cwd,display_label,state,created_at,"
                "native_config_dir,native_materialized) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session_id, role["id"], role["provider"], role["profile"], native_id,
                    cwd, role["selector"], "recoverable" if native_id else "new", now(),
                    str(self._provider_config_dir(role["provider"])),
                    int(role["provider"] == "codex" or native_id is not None),
                ),
            )
            if old_id:
                self.db.execute(
                    "UPDATE sessions SET replaced_at=?, state='replaced' WHERE id=?", (now(), old_id)
                )
            self.db.execute("UPDATE roles SET active_session_id=? WHERE id=?", (session_id, role["id"]))
            self._event(
                "session.bound", role=role, session=session_id,
                payload={"native_id": native_id, "replaces": old_id, "cwd": cwd},
            )
        session = self._session(session_id)
        assert session is not None
        return session

    def _make_provider(self, role: dict, session: dict, access: str, *, managed: bool = True):
        module = provider_module(session["provider"])

        async def notice(method, params):
            if managed and self.providers.get(session["id"]) is provider:
                await self._notice(role, session["id"], method, params)

        async def request(wire_id, method, params):
            if not managed or self.providers.get(session["id"]) is not provider:
                raise OrchestrateError("Provider request is no longer active")
            if method == "stagehands/handoff":
                actor = self.store._role_by_id(role["id"])
                turn_id = self.active_turns.get(session["id"])
                if actor["active_session_id"] != session["id"] or not turn_id:
                    raise OrchestrateError("Handoffs require the source role's current managed turn.")
                result = await self.handoff(
                    actor["selector"], params.get("target"), params.get("message"),
                    request_id=params.get("request_id") or str(wire_id), evidence=params.get("evidence"),
                    actor_id=actor["id"], allow_auto=self._auto_handoff_allowed(actor),
                )
                return {key: result[key] for key in ("id", "target", "state")}
            if method == "stagehands/spawn_subagent":
                actor = self.store._role_by_id(role["id"])
                turn_id = self.active_turns.get(session["id"])
                if actor["active_session_id"] != session["id"] or not turn_id:
                    raise OrchestrateError("Spawning a subagent requires an active managed turn.")
                return await self.spawn_subagent(
                    actor["selector"],
                    name=params.get("name"),
                    prompt=params.get("prompt"),
                    provider=params.get("provider"),
                    model=params.get("model"),
                    checkout=params.get("checkout", "new"),
                    handoff_to=params.get("handoff_to"),
                    wake=params.get("wake", "on-handoff"),
                    actor_id=actor["id"],
                )
            if method == "stagehands/team_status":
                actor = self.store._role_by_id(role["id"])
                return self.team_status(actor["selector"])
            return await self._request_approval(role, session["id"], wire_id, method, params)

        saved_config = session.get("native_config_dir")
        factory = self.provider_factories.get(session["provider"])
        if factory is None:
            if session["provider"] == "codex":
                factory = self.provider_factory
            elif session["provider"] == "claude":
                factory = module.Claude
            else:
                factory = module.Gemini
        options = {"allow_handoff": managed} if session["provider"] == "codex" else {
            "allow_reserved": session.get("native_materialized") == 0,
            "allow_handoff": managed,
        }
        provider = factory(
            Path(session["native_cwd"]), session["profile"], notice, request, access=access,
            config_dir=Path(saved_config) if saved_config else self._provider_config_dir(session["provider"]),
            model=role.get("model"),
            **options,
        )
        if managed:
            self.providers[session["id"]] = provider
        return provider

    def _available_native_id(self, provider: str, native_id: str, session_id: str) -> None:
        existing = self._row(
            "SELECT role_id FROM sessions WHERE provider=? AND native_id=? "
            "AND replaced_at IS NULL AND id<>?",
            provider, native_id, session_id,
        )
        if existing:
            owner = self.store._role_by_id(existing["role_id"])["selector"]
            raise OrchestrateError(f"Native conversation {native_id} is already managed by {owner}.")

    async def _open(self, role: dict, session: dict, worktree: dict, origin: str) -> dict:
        session_id = session["id"]
        if session_id in self.providers:
            return session
        if session["state"] == "history_unavailable" and not session["native_id"]:
            raise self._history_unavailable(role, session, session["failure"] or "")
        if self.store.role_cwd(role, worktree) != session["native_cwd"]:
            raise self._history_unavailable(role, session, "The registered worktree has changed.")

        provider = self._make_provider(role, session, worktree["access"])
        creating = False
        try:
            await provider.open()
            if session["native_id"]:
                native_id = await provider.resume(session["native_id"])
                if native_id != session["native_id"]:
                    raise HistoryUnavailable(f"Provider returned unexpected conversation ID {native_id}.")
            else:
                creating = True
                with self.db:
                    self.db.execute("UPDATE sessions SET state='opening' WHERE id=?", (session_id,))
                native_id = await provider.start(role["selector"])
            if self.providers.get(session_id) is not provider:
                raise OrchestrateError("Provider disconnected before the conversation finished opening.")
            self._available_native_id(session["provider"], native_id, session_id)
        except (OrchestrateError, OSError, asyncio.CancelledError) as error:
            self.providers.pop(session_id, None)
            await provider.close()
            missing = creating or isinstance(error, HistoryUnavailable)
            with self.db:
                self.db.execute(
                    "UPDATE sessions SET state=?, failure=? WHERE id=?",
                    (
                        "history_unavailable" if missing else "recoverable" if session["native_id"] else "new",
                        str(error), session_id,
                    ),
                )
                self._event(
                    "session.open_failed", role=role, session=session_id,
                    payload={"reason": str(error), "history_unavailable": missing},
                )
            if missing and not isinstance(error, asyncio.CancelledError):
                raise self._history_unavailable(role, session, str(error)) from error
            raise

        role = self.store._role_by_id(role["id"])
        with self.db:
            self.db.execute(
                "UPDATE sessions SET native_id=?, state='idle', last_wake=?, failure=NULL, "
                "native_config_dir=COALESCE(native_config_dir, ?) WHERE id=?",
                (native_id, origin, str(self._provider_config_dir(session["provider"])), session_id),
            )
            self.db.execute("UPDATE roles SET suspended=0 WHERE id=?", (role["id"],))
            self._event(
                "session.started" if creating else "session.resumed",
                role=role, session=session_id, payload={"native_id": native_id, "origin": origin},
            )
        if creating or session["display_label"] != role["selector"]:
            try:
                await provider.name(native_id, role["selector"])
                with self.db:
                    self.db.execute(
                        "UPDATE sessions SET display_label=? WHERE id=?", (role["selector"], session_id)
                    )
            except OrchestrateError as error:
                with self.db:
                    self._event(
                        "provider.warning", role=role, session=session_id,
                        payload={"reason": f"Could not name native conversation: {error}"},
                    )
        result = self._session(session_id)
        assert result is not None
        return result

    async def _prepare_worktrees(self, role: dict, session: dict | None = None) -> dict:
        try:
            worktrees = self.store.ensure_worktrees(role)
        except OrchestrateError as error:
            if session and session["native_id"]:
                with self.db:
                    self.db.execute(
                        "UPDATE sessions SET state='history_unavailable', failure=? WHERE id=?",
                        (str(error), session["id"]),
                    )
                raise self._history_unavailable(role, session, str(error)) from error
            raise
        for worktree in worktrees:
            await self._setup_workspace(role, worktree)
        return worktrees[0]

    def _role_checkout(self, role: dict, repo: str | None) -> dict | None:
        if repo is not None and repo not in (role["repo"], *role["extra_repos"]):
            raise OrchestrateError(f"Repository {repo!r} is not assigned to {role['selector']}.")
        return self.store.worktree(role["id"], repo=repo)

    async def _setup_workspace(self, role: dict, worktree: dict) -> None:
        async with self.workspace_locks[worktree["id"]]:
            self._enabled(self.store._role_by_id(role["id"]))
            command = self.store.workspace_command(worktree, "setup")
            if command is None:
                return
            timeout = self.store.workspace_timeout(worktree, "setup")
            result = await run_command(
                command, Path(worktree["path"]), timeout=timeout, env=workspace_env(role, worktree),
            )
            if result["exit_code"] != 0:
                outcome = "timed out" if result["timed_out"] else f"exited {result['exit_code']}"
                output = "".join(c for c in result["output"] if c.isprintable() or c in "\n\t").strip()
                detail = f"\n{output}" if output else ""
                raise OrchestrateError(f"Workspace setup {outcome} for {role['selector']} ({worktree['repo']}).{detail}")
            self.store.mark_workspace_setup_complete(worktree["id"])
            self._enabled(self.store._role_by_id(role["id"]))

    async def _run_workspace(self, selector: str, repo: str | None = None, timeout: int | None = None) -> dict:
        if timeout is not None:
            validate_timeout(timeout, "run")
        role = self.store.role(selector)
        async with self.role_locks[role["id"]]:
            role = self.store._role_by_id(role["id"])
            self._enabled(role)
            worktree = self._role_checkout(role, repo)
            if worktree is None:
                raise OrchestrateError(f"Start {selector} before running its workspace command.")
            await self._setup_workspace(role, worktree)
            async with self.workspace_locks[worktree["id"]]:
                command = self.store.workspace_command(worktree, "run")
                if command is None:
                    raise OrchestrateError(f"No run command configured for {worktree['repo']}.")
                resolved_timeout = float(timeout) if timeout is not None else self.store.workspace_timeout(worktree, "run")
                return await run_command(
                    command, Path(worktree["path"]), timeout=resolved_timeout, env=workspace_env(role, worktree),
                )

    async def _cleanup_worktrees(
        self, role: dict, worktrees: list[dict], *, force: bool = False, delete_branch: bool = True,
    ) -> dict:
        """Validate, run teardown hooks, remove Git worktrees, and optionally delete branches."""
        workspaces: list[tuple[dict, Workspace]] = []
        for wt in worktrees:
            ws = Workspace(
                repo=Path(wt["repo_path"]),
                path=Path(wt["path"]),
                branch=wt["branch"],
                base=wt["base_ref"],
            )
            if not force and wt["provisioned"] and Path(wt["path"]).is_dir():
                ws.check_removable()
            workspaces.append((wt, ws))

        teardown_results = []
        for wt, _ws in workspaces:
            if not wt["provisioned"] or not Path(wt["path"]).is_dir():
                continue
            try:
                command = self.store.workspace_command(wt, "teardown")
            except OrchestrateError:
                if force:
                    continue
                raise
            if command is None:
                continue
            timeout = self.store.workspace_timeout(wt, "teardown")
            result = await run_command(
                command, Path(wt["path"]), timeout=timeout, env=workspace_env(role, wt),
            )
            teardown_results.append({"repo": wt["repo"], **result})
            if result["exit_code"] != 0 and not force:
                outcome = "timed out" if result["timed_out"] else f"exited {result['exit_code']}"
                output = "".join(c for c in result["output"] if c.isprintable() or c in "\n\t").strip()
                detail = f"\n{output}" if output else ""
                raise OrchestrateError(
                    f"Workspace teardown {outcome} for {role['selector']} ({wt['repo']}).{detail}"
                )

        removed_worktrees = []
        deleted_branches = []
        workspaces_root = (self.store.home / "workspaces").resolve()
        for wt, ws in workspaces:
            branch_deleted = await asyncio.to_thread(
                ws.remove, force=force, delete_branch=delete_branch,
            )
            removed_worktrees.append(wt["path"])
            if branch_deleted and wt["branch"]:
                deleted_branches.append(wt["branch"])
            parent = Path(wt["path"]).parent
            if parent.is_dir() and parent.resolve().is_relative_to(workspaces_root) and parent.resolve() != workspaces_root:
                try:
                    parent.rmdir()
                except OSError:
                    pass
        return {
            "removed_worktrees": removed_worktrees,
            "deleted_branches": deleted_branches,
            "teardown": teardown_results,
        }

    @staticmethod
    def _binding_conflict(role: dict, **given) -> None:
        conflicts = [
            f"{name} is saved as {role.get(name)!r} but {value!r} was supplied"
            for name, value in given.items()
            if value is not None and value != role.get(name)
        ]
        if conflicts:
            raise OrchestrateError(
                f"Binding conflict for {role['selector']}. {'; '.join(conflicts)}. "
                f"Use 'stagehands role reconfigure {role['selector']}' explicitly."
            )

    @staticmethod
    def _checkout_matches(role: dict, worktree: str) -> bool:
        if worktree == "new":
            return role["checkout_mode"] == "new"
        if role["checkout_mode"] != "existing":
            return False
        requested = role["repo_path"] if worktree == "existing" else worktree
        return str(Path(requested).expanduser().resolve()) == role["checkout_path"]

    async def up(
        self, selector: str, repo: str | None = None, provider: str | None = None,
        profile: str | None = None, worktree: str | None = None,
        prompt: str | None = None, model: str | None = None, assignment: str | None = None,
        *, resume: bool = False,
        request_id: str | None = None, automatic_handoff: str | None = None,
        extra_repos: list[str] | None = None, base_ref: str | None = None,
        branch_name: str | None = None,
    ) -> dict:
        role = self.store.find_role(selector)
        if role is None:
            if resume or repo is None or provider is None:
                raise OrchestrateError(
                    f"Unknown role: {selector}. Create it with --repo and --provider or 'role add'."
                )
            label = selector.split("/", 1)[0]
            with self.store.write():
                if not self._row("SELECT id FROM tasks WHERE label=?", label):
                    self.store.new_task(label)
                role = self.store.add_role(
                    selector, provider, repo, profile, worktree=worktree or "new", model=model,
                    assignment=assignment if assignment is not None else prompt, extra_repos=extra_repos,
                    base_ref=base_ref, branch_name=branch_name,
                )
            model = assignment = None  # The saved configuration has already been validated.
        async with self.role_locks[role["id"]]:
            role = self.store._role_by_id(role["id"])
            self._enabled(role)
            self._binding_conflict(
                role, repo=repo, provider=provider, profile=profile, extra_repos=extra_repos,
                base_ref=base_ref, branch_name=branch_name,
            )
            if any(value is not None and role[key] != value for key, value in (
                ("model", model), ("assignment", assignment),
            )):
                raise OrchestrateError(
                    f"{selector} has a saved model or assignment. "
                    f"Use 'stagehands role configure {selector}' to change it."
                )
            if worktree is not None and not self._checkout_matches(role, worktree):
                raise OrchestrateError(
                    f"Checkout is already bound for {selector}. Run 'stagehands inspect {selector}' "
                    "or explicitly reconfigure the role."
                )
            session = self._session(role["active_session_id"])
            if automatic_handoff:
                decision = self.routing.eligibility(automatic_handoff, role["active_session_id"])
                if not decision["available"] or decision["target"]["id"] != role["id"]:
                    return self._view(role, details=True)
            if resume and (session is None or session["native_id"] is None):
                if session and session["state"] == "history_unavailable":
                    raise self._history_unavailable(role, session, session["failure"] or "")
                raise OrchestrateError(f"No native conversation recorded for {selector}. Run 'stagehands up {selector}'.")
            worktree_record = await self._prepare_worktrees(role, session)
            if session is None:
                session = self._add_session(role, worktree_record)
            wake = "handoff" if automatic_handoff else "resume" if resume else "up"
            session = await self._open(role, session, worktree_record, wake)
            role = self.store._role_by_id(role["id"])
            result = self._view(role, details=True)
            if prompt is not None:
                result["turn"] = self._enqueue(role, session, prompt, request_id, "operator")
            if not resume:
                result["handoffs"] = self._queue_handoffs(role, session, automatic_handoff)
                if (
                    not automatic_handoff and not result["handoffs"] and prompt is None
                    and role.get("assignment")
                    and not self._row("SELECT id FROM turns WHERE session_id=? LIMIT 1", session["id"])
                ):
                    result["turn"] = self._enqueue(role, session, role["assignment"], None, "assignment")
                self._start_worker(role, session)
            return result

    def _enqueue(
        self, role: dict, session: dict, text: str, request_id: str | None, origin: str,
        *, actor_id: str = "operator", handoff_id: str | None = None,
    ) -> dict:
        if not isinstance(text, str) or not text.strip():
            raise OrchestrateError("A message must contain text.")
        request_id = request_id or identifier()
        if request_id.startswith("handoff:") and handoff_id is None:
            raise OrchestrateError("Request IDs beginning with 'handoff:' are reserved.")
        existing = self._row(
            "SELECT t.* FROM turns t JOIN sessions s ON t.session_id=s.id "
            "WHERE s.role_id=? AND t.request_id=? ORDER BY t.created_at LIMIT 1",
            role["id"], request_id,
        )
        if existing:
            if existing["text"] != text:
                raise OrchestrateError(f"Request ID {request_id!r} is already bound to different text.")
            return existing
        turn_id = identifier()
        with self.db:
            self.db.execute(
                "INSERT INTO turns (id,session_id,request_id,origin,state,text,actor_id,created_at,handoff_id) "
                "VALUES (?,?,?,?,'queued',?,?,?,?)",
                (turn_id, session["id"], request_id, origin, text, actor_id, now(), handoff_id),
            )
            self._event(
                "turn.queued", role=role, session=session["id"], turn=turn_id,
                payload={"origin": origin, "request_id": request_id, "text": text, "handoff_id": handoff_id},
                actor_id=actor_id,
            )
        return self._turn(turn_id)

    @staticmethod
    def _max_auto_hops() -> int:
        raw = os.environ.get("STAGEHANDS_MAX_AUTO_HOPS", "8").strip()
        if raw.isdecimal() and int(raw) >= 1:
            return min(32, int(raw))
        return 8

    @staticmethod
    def _max_task_roles() -> int:
        raw = os.environ.get("STAGEHANDS_MAX_TASK_ROLES", "12").strip()
        if raw.isdecimal() and int(raw) >= 1:
            return min(32, int(raw))
        return 12

    def _auto_handoff_allowed(self, actor: dict) -> bool:
        """Allow multi-hop agent collaboration up to a bounded hop budget per operator wave."""
        row = self._row(
            """SELECT COUNT(*) AS hops FROM turns t
            JOIN sessions s ON s.id = t.session_id
            JOIN roles r ON r.id = s.role_id
            WHERE r.task_id = ? AND t.origin = 'handoff-automatic'
              AND t.rowid > COALESCE((
                  SELECT MAX(t2.rowid) FROM turns t2
                  JOIN sessions s2 ON s2.id = t2.session_id
                  JOIN roles r2 ON r2.id = s2.role_id
                  WHERE r2.task_id = ? AND t2.origin IN ('operator', 'assignment')
              ), 0)""",
            actor["task_id"], actor["task_id"],
        )
        hops = int(row["hops"]) if row else 0
        return hops < self._max_auto_hops()

    def team_status(self, selector: str) -> dict:
        role = self.store.role(selector)
        task_label = role["task_label"]
        peers = self._list_roles(task_label, activity=False)
        links = [
            {"source": link["source"], "target": link["target"], "wake_policy": link["wake_policy"]}
            for link in self.routing.links(task_label)
            if link["enabled"]
        ]
        return {
            "self": role["selector"],
            "task": task_label,
            "roles": [
                {
                    "selector": row["selector"],
                    "provider": row["provider"],
                    "model": row.get("model") or row.get("effective_model"),
                    "access": row["access"],
                    "state": row["state"],
                    "repo": row.get("repo"),
                }
                for row in peers
            ],
            "links": links,
        }

    async def spawn_subagent(
        self,
        parent: str,
        *,
        name: str | None,
        prompt: str | None,
        provider: str | None = None,
        model: str | None = None,
        checkout: str = "new",
        handoff_to: str | None = None,
        wake: str = "on-handoff",
        actor_id: str = "operator",
    ) -> dict:
        parent_role = self.store.role(parent)
        self._enabled(parent_role)
        if parent_role["automation_paused"]:
            raise OrchestrateError(f"Task {parent_role['task_label']!r} automation is paused.")
        if not isinstance(name, str) or not name.strip():
            raise OrchestrateError("Subagent requires a non-empty role name.")
        if not isinstance(prompt, str) or not prompt.strip():
            raise OrchestrateError("Subagent requires a non-empty prompt.")
        if checkout not in ("new", "shared_read"):
            raise OrchestrateError("Subagent checkout must be 'new' or 'shared_read'.")
        if wake not in ("manual", "on-handoff"):
            raise OrchestrateError("Subagent wake policy must be 'manual' or 'on-handoff'.")

        task_label = parent_role["task_label"]
        existing_roles = self.store.roles(task_label)
        if len(existing_roles) >= self._max_task_roles():
            raise OrchestrateError(
                f"Task {task_label!r} reached the maximum of {self._max_task_roles()} roles."
            )

        sub_selector = f"{task_label}/{name.strip()}"
        chosen_provider = provider or parent_role["provider"]
        target_selector = parent_role["selector"]
        if handoff_to:
            target_selector = handoff_to.strip()
            if "/" not in target_selector:
                target_selector = f"{task_label}/{target_selector}"
            target_role = self.store.role(target_selector)
            if target_role["task_id"] != parent_role["task_id"]:
                raise OrchestrateError("Subagent handoff_to target must belong to the same task.")

        # Never allow privilege escalation from a read-only parent.
        access = "read" if parent_role["access"] == "read" or checkout == "shared_read" else "write"
        checkout_of = parent_role["selector"] if checkout == "shared_read" else None
        repo = None if checkout_of else parent_role["repo"]

        collab_note = (
            f"\n\n[Stagehands collaboration]\n"
            f"You are subagent {sub_selector}, spawned by {parent_role['selector']}.\n"
            f"When your work is ready, hand off your findings/changes to {target_selector} "
            f"using the stagehands_handoff tool (target={target_selector!r}, include diff=true if you edited files)."
        )
        full_assignment = prompt.strip() + collab_note

        with self.store.write():
            self.store.add_role(
                sub_selector,
                chosen_provider,
                repo=repo,
                checkout_of=checkout_of,
                access=access,
                worktree="new",
                assignment=full_assignment,
                model=model,
            )
            self.routing.link(parent_role["selector"], sub_selector, wake_policy="on-handoff")
            self.routing.activation(sub_selector, "on_event")
            self.routing.link(sub_selector, target_selector, wake_policy=wake)
            if wake == "on-handoff":
                target_row = self.store.role(target_selector)
                if target_row["trigger_mode"] == "manual":
                    self.routing.activation(target_selector, "on_event")
            self._event(
                "role.spawned_by_agent",
                role=parent_role,
                session=parent_role.get("active_session_id"),
                payload={
                    "parent": parent_role["selector"],
                    "subagent": sub_selector,
                    "provider": chosen_provider,
                    "handoff_to": target_selector,
                    "checkout": checkout,
                },
                actor_id=actor_id,
            )
        self._wake_viewers()
        started = await self.up(sub_selector)
        return {
            "selector": sub_selector,
            "parent": parent_role["selector"],
            "provider": chosen_provider,
            "model": started.get("model"),
            "checkout": checkout,
            "handoff_to": target_selector,
            "state": started.get("state"),
        }

    async def broadcast(self, text: str, *, task: str | None = None, selectors: list[str] | None = None) -> list[dict]:
        if not isinstance(text, str) or not text.strip():
            raise OrchestrateError("Broadcast message must contain text.")
        if selectors:
            targets = [self.store.role(sel) for sel in selectors]
        else:
            targets = self.store.roles(task)
        if not targets:
            raise OrchestrateError("No roles available to broadcast to.")
        results = []
        for role in targets:
            if role["trigger_mode"] == "disabled":
                continue
            sel = role["selector"]
            view = self._view(role)
            if view["state"] in ("unstarted", "recoverable", "stopped"):
                res = await self.up(sel, prompt=text)
                results.append({"selector": sel, "action": "up", "state": res.get("state")})
            else:
                turn = await self.send(sel, text)
                results.append({"selector": sel, "action": "send", "turn_id": turn["id"]})
        return results

    def _handoff_prompt(self, row: dict, assignment: str | None, recipient_role: dict | None = None) -> str:
        evidence = row["evidence"]
        sections = [f"Handoff from {row['source']} to {row['target']}.", row["message"]]
        if assignment:
            sections.append("Your assigned task\n" + assignment)
        if evidence.get("repo"):
            sections.append(f"Source repository {evidence['repo']}")
        if evidence.get("diff"):
            sections.append("Selected Git diff:\n" + evidence["diff"])
        if evidence.get("files"):
            sections.append("Selected file references:\n" + "\n".join(evidence["files"]))
        if evidence.get("test_result"):
            sections.append("Reported test result\n" + evidence["test_result"])
        if evidence.get("ci_url"):
            sections.append("CI evidence URL\n" + evidence["ci_url"])
        if recipient_role is not None:
            outgoing = [
                link["target"] for link in self.routing.links(recipient_role["task_label"])
                if link["enabled"] and link["source"] == recipient_role["selector"]
            ]
            if outgoing:
                sections.append(
                    "Stagehands collaboration routes: you can call stagehands_handoff to pass results to "
                    + ", ".join(outgoing)
                    + "."
                )
        return "\n\n".join(sections)

    def _queue_handoffs(self, role: dict, session: dict, automatic_handoff: str | None) -> list[dict]:
        ids = []
        session_id = session["id"]
        if automatic_handoff:
            if not self.routing.eligibility(automatic_handoff, session_id)["available"]:
                return ids
        else:
            # Explicit up also releases pending automatic turns for this exact conversation.
            with self.db:
                self.db.execute(
                    "UPDATE turns SET origin='handoff' WHERE session_id=? AND state='queued' "
                    "AND origin='handoff-automatic'",
                    (session_id,),
                )
        for row in self.routing.pending(role["id"], session_id, automatic_handoff):
            row = self.routing.bind(row["id"], session_id)
            turn = self._enqueue(
                role, session, self._handoff_prompt(row, role.get("assignment"), role), f"handoff:{row['id']}",
                "handoff-automatic" if automatic_handoff else "handoff",
                actor_id=row["actor_id"], handoff_id=row["id"],
            )
            self.routing.mark(row["id"], "queued")
            ids.append({"id": row["id"], "turn_id": turn["id"]})
        if ids:
            self._wake_viewers()
        return ids

    async def handoff(
        self, source: str, target: str, message: str, request_id: str | None = None,
        evidence: dict | None = None, *, actor_id: str = "operator", allow_auto: bool = True,
    ) -> dict:
        row = self.routing.handoff(
            source, target, message, request_id=request_id, evidence=evidence,
            actor_id=actor_id, allow_auto=allow_auto,
        )
        self._wake_viewers()
        error = await self._wake_handoff(row["id"])
        result = self.routing.get(row["id"])
        if error:
            result["wake_error"] = error
        return result

    async def _wake_handoff(self, handoff_id: str) -> str | None:
        decision = self.routing.eligibility(handoff_id)
        if not decision["available"]:
            return None
        try:
            await self.up(decision["target"]["selector"], automatic_handoff=handoff_id)
        except (OrchestrateError, OSError) as error:
            return str(error)
        return None

    def _start_worker(self, role: dict, session: dict) -> None:
        session_id = session["id"]
        worker = self.turn_workers.get(session_id)
        if worker is None or worker.done():
            self.turn_workers[session_id] = asyncio.create_task(self._drain(role, session))

    async def send(self, selector: str, text: str, request_id: str | None = None, queue: bool = False) -> dict:
        if request_id and request_id.startswith("handoff:"):
            raise OrchestrateError("Request IDs beginning with 'handoff:' are reserved.")
        role = self.store.role(selector)
        async with self.role_locks[role["id"]]:
            role = self.store._role_by_id(role["id"])
            self._enabled(role)
            session = self._session(role["active_session_id"])
            if not session or session["native_id"] is None:
                raise OrchestrateError(f"No native conversation recorded. Run 'stagehands up {selector}'.")
            if request_id:
                previous = self._row(
                    "SELECT t.* FROM turns t JOIN sessions s ON t.session_id=s.id "
                    "WHERE s.role_id=? AND t.request_id=? ORDER BY t.created_at LIMIT 1",
                    role["id"], request_id,
                )
                if previous is not None:
                    if previous["text"] != text:
                        raise OrchestrateError(f"Request ID {request_id!r} is already bound to different text.")
                    return previous
            if role["suspended"] and not queue:
                raise OrchestrateError(
                    f"{selector} is stopped. Pass --queue or run 'stagehands up {selector}'."
                )
            if not role["suspended"]:
                worktree = await self._prepare_worktrees(role, session)
                session = await self._open(role, session, worktree, "send")
            turn = self._enqueue(role, session, text, request_id, "operator")
            if not role["suspended"]:
                self._start_worker(role, session)
            return turn

    async def _drain(self, role: dict, session: dict) -> None:
        session_id = session["id"]
        provider = self.providers.get(session_id)
        while (
            provider is not None and self.providers.get(session_id) is provider
            and session_id not in self.releasing and not self.stopping.is_set()
        ):
            role = self.store._role_by_id(role["id"])
            if role["suspended"] or role["trigger_mode"] == "disabled" or role["task_lifecycle"] == "archived":
                return
            turn = self._next_turn(session_id)
            if turn is None:
                return
            turn_id = turn["id"]
            self.active_turns[session_id] = turn_id
            result = asyncio.get_running_loop().create_future()
            self.turn_results[turn_id] = result
            with self.db:
                self.db.execute("UPDATE turns SET state='submitting' WHERE id=?", (turn_id,))
                self.db.execute("UPDATE sessions SET state='working' WHERE id=?", (session_id,))
                self._event("turn.submitting", role=role, session=session_id, turn=turn_id)
            try:
                current_session = self._session(session_id) or session
                provider.model = role.get("model")
                native_turn = await provider.turn(current_session["native_id"], turn["text"])
                self._started(role, session_id, turn_id, native_turn)
                for method, params in self.pending_notices.pop(turn_id, ()):
                    await self._notice(role, session_id, method, params)
                outcome = await result
                self._finish(role, session_id, turn_id, outcome)
            except asyncio.CancelledError:
                self._finish(role, session_id, turn_id, "interrupted", "Provider ownership was released.")
                raise
            except (OrchestrateError, OSError) as error:
                self._finish(role, session_id, turn_id, "failed", str(error))
            finally:
                self.active_turns.pop(session_id, None)
                self.turn_results.pop(turn_id, None)
                self.pending_notices.pop(turn_id, None)
                self.streamed_items.pop(turn_id, None)

    def _next_turn(self, session_id: str) -> dict | None:
        for row in self.db.execute(
            "SELECT turns.*, links.enabled AS link_enabled FROM turns "
            "LEFT JOIN handoffs ON handoffs.id=turns.handoff_id LEFT JOIN links ON links.id=handoffs.link_id "
            "WHERE turns.session_id=? AND turns.state='queued' ORDER BY turns.rowid",
            (session_id,),
        ):
            if row["handoff_id"] and not row["link_enabled"]:
                continue
            if row["origin"] == "handoff-automatic" and not self.routing.eligibility(
                row["handoff_id"], session_id
            )["available"]:
                continue
            return dict(row)
        return None

    def _started(self, role: dict, session_id: str, turn_id: str, provider_id: str) -> None:
        with self.db:
            changed = self.db.execute(
                "UPDATE turns SET provider_turn_id=?, state='running' WHERE id=? AND state='submitting'",
                (provider_id, turn_id),
            )
            if changed.rowcount:
                row = self._turn(turn_id)
                if row["handoff_id"]:
                    self.db.execute("UPDATE handoffs SET state='delivered' WHERE id=?", (row["handoff_id"],))
                    self._event(
                        "handoff.delivered", role=role, session=session_id, turn=turn_id,
                        payload={"handoff_id": row["handoff_id"]},
                    )
                self._event(
                    "turn.started", role=role, session=session_id, turn=turn_id,
                    payload={"provider_turn_id": provider_id},
                )

    def _finish(self, role: dict, session_id: str, turn_id: str, state: str, reason=None) -> None:
        with self.db:
            changed = self.db.execute(
                "UPDATE turns SET state=?, finished_at=? WHERE id=? AND state IN ('submitting','running')",
                (state, now(), turn_id),
            )
            if changed.rowcount:
                row = self._turn(turn_id)
                if row["handoff_id"]:
                    self.db.execute(
                        "UPDATE handoffs SET state=? WHERE id=? AND state='queued'",
                        ("failed" if state == "failed" else "uncertain", row["handoff_id"]),
                    )
                self.db.execute(
                    "UPDATE sessions SET state=? WHERE id=? AND state IN ('working','waiting')",
                    ("idle" if session_id in self.providers else "recoverable", session_id),
                )
                self._event(
                    f"turn.{state}", role=role, session=session_id, turn=turn_id,
                    payload={"reason": reason} if reason else {},
                )

    async def _notice(self, role: dict, session_id: str, method: str, params: dict) -> None:
        if method in ("account/rateLimits/updated", "account/rate_limit_event"):
            update = account_usage_update(role["provider"], params)
            if update and self._session(session_id):
                with self.db:
                    self._event("usage.account", role=role, session=session_id, payload=update)
            return
        if method == "session/materialized":
            session = self._session(session_id)
            if session and session["native_id"] == params.get("threadId"):
                real_id = params.get("nativeId") or session["native_id"]
                if real_id != session["native_id"]:
                    self._available_native_id(session["provider"], real_id, session_id)
                with self.db:
                    changed = self.db.execute(
                        "UPDATE sessions SET native_id=?, native_materialized=1 WHERE id=? AND native_materialized=0",
                        (real_id, session_id),
                    )
                    if changed.rowcount:
                        self._event("session.materialized", role=role, session=session_id, payload=params)
            return
        if method == "provider/exited":
            self.providers.pop(session_id, None)
            session = self._session(session_id)
            with self.db:
                if session and session["native_id"]:
                    self.db.execute(
                        "UPDATE sessions SET state='recoverable', failure=? WHERE id=?",
                        (params.get("message"), session_id),
                    )
                self._event("provider.exited", role=role, session=session_id, payload=params)
            turn_id = self.active_turns.get(session_id)
            if turn_id:
                self._finish(role, session_id, turn_id, "interrupted", params.get("message"))
                future = self.turn_results.get(turn_id)
                if future is not None and not future.done():
                    future.set_result("interrupted")
            return

        usage = method in ("thread/tokenUsage/updated", "turn/usage")
        turn_id = self.active_turns.get(session_id)
        if not turn_id and not usage:
            return
        session = self._session(session_id)
        if not session or params.get("threadId") != session["native_id"]:
            return
        provider_turn = params.get("turn", {})
        provider_id = provider_turn.get("id") or params.get("turnId")
        if not isinstance(provider_id, str):
            return
        turn = self._turn(turn_id) if turn_id else None
        if turn and not turn["provider_turn_id"]:
            self.pending_notices[turn_id].append((method, params))
            return
        if usage:
            if not turn or provider_id != turn["provider_turn_id"]:
                turn = self._row("SELECT id FROM turns WHERE session_id=? AND provider_turn_id=?", session_id, provider_id)
            if turn and (update := role_usage_update(role["provider"], params)):
                with self.db:
                    self._event("usage.role", role=role, session=session_id, turn=turn["id"], payload=update)
            return
        if provider_id != turn["provider_turn_id"]:
            return
        if method == "turn/completed":
            future = self.turn_results.get(turn_id)
            if future is not None and not future.done():
                status = provider_turn.get("status")
                outcome = {"completed": "completed", "interrupted": "interrupted"}.get(status, "failed")
                if outcome == "failed":
                    self._finish(role, session_id, turn_id, outcome, provider_turn.get("error"))
                future.set_result(outcome)
        elif method in TURN_EVENTS:
            if method == "item/agentMessage/delta":
                self.streamed_items[turn_id].add(params.get("itemId"))
            if method == "item/completed":
                item = params.get("item", {})
                if item.get("id") in self.streamed_items[turn_id]:
                    params = {**params, "item": {key: value for key, value in item.items() if key != "text"}}
            with self.db:
                self._event(TURN_EVENTS[method], role=role, session=session_id, turn=turn_id, payload=params)

    async def _request_approval(
        self, role: dict, session_id: str, wire_id, method: str, params: dict,
    ) -> dict:
        if method not in APPROVAL_METHODS:
            raise OrchestrateError(f"Unsupported provider request: {method}")
        role = self.store._role_by_id(role["id"])
        approval_id = identifier()
        info = {
            "id": approval_id, "selector": role["selector"], "session_id": session_id,
            "provider_request_id": wire_id, "method": method, "details": params,
        }
        decision = asyncio.get_running_loop().create_future()
        self.approvals[approval_id] = (info, decision)
        turn_id = self.active_turns.get(session_id)
        with self.db:
            self.db.execute("UPDATE sessions SET state='waiting' WHERE id=?", (session_id,))
            self._event("approval.requested", role=role, session=session_id, turn=turn_id, payload=info)
        try:
            value = await decision
            with self.db:
                self._event(
                    "approval.resolved", role=role, session=session_id, turn=turn_id,
                    payload={"id": approval_id, "decision": value, "provider_request_id": wire_id},
                )
            return {"decision": value}
        finally:
            self.approvals.pop(approval_id, None)
            if not any(info["session_id"] == session_id for info, _ in self.approvals.values()):
                with self.db:
                    self.db.execute(
                        "UPDATE sessions SET state='working' WHERE id=? AND state='waiting'", (session_id,)
                    )

    async def interrupt(self, selector: str) -> dict:
        role = self.store.role(selector)
        session_id = role["active_session_id"]
        provider = self.providers.get(session_id)
        turn_id = self.active_turns.get(session_id)
        if not provider or not turn_id:
            raise OrchestrateError(f"No active turn for {selector}.")
        turn = self._turn(turn_id)
        session = self._session(session_id)
        assert session is not None
        if not turn["provider_turn_id"]:
            raise OrchestrateError("The provider is still acknowledging the turn. Try again or run 'down'.")
        await provider.interrupt(session["native_id"], turn["provider_turn_id"])
        return {"selector": selector, "turn_id": turn_id, "state": "interrupt_requested"}

    async def _release(self, session: dict | None) -> None:
        if session is None:
            return
        session_id = session["id"]
        provider = self.providers.get(session_id)
        worker = self.turn_workers.pop(session_id, None)
        self.releasing.add(session_id)
        try:
            if worker is not None and not worker.done() and provider is not None:
                turn_id = self.active_turns.get(session_id)
                if turn_id:
                    native_turn = self._turn(turn_id)["provider_turn_id"]
                    if native_turn:
                        try:
                            await asyncio.wait_for(provider.interrupt(session["native_id"], native_turn), 2)
                            await asyncio.wait_for(asyncio.shield(worker), 2)
                        except (OrchestrateError, OSError, asyncio.TimeoutError):
                            pass
            self.providers.pop(session_id, None)
            if worker is not None and not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if provider is not None:
                await provider.close()
        finally:
            self.releasing.discard(session_id)

    async def down(self, selector: str) -> dict:
        role = self.store.role(selector)
        async with self.role_locks[role["id"]]:
            return await self._down_locked(self.store._role_by_id(role["id"]))

    async def _down_locked(self, role: dict, *, suspend: bool = True) -> dict:
        session = self._session(role["active_session_id"])
        if suspend:
            with self.db:
                self.db.execute("UPDATE roles SET suspended=1 WHERE id=?", (role["id"],))
        await self._release(session)
        with self.db:
            if session and session["state"] != "history_unavailable":
                self.db.execute("UPDATE sessions SET state='stopped' WHERE id=?", (session["id"],))
            self._event("role.stopped", role=role, session=role["active_session_id"])
        return self._view(self.store._role_by_id(role["id"]), details=True)

    async def _task_archive(self, label: str, *, archived: bool) -> dict:
        task = self.store.task(label)
        async with self.task_locks[task["id"]]:
            result = self.store.set_task_archived(label, archived=archived)
            self._wake_viewers()
            if archived:
                for role in self.store.roles(label, include_archived=True):
                    async with self.role_locks[role["id"]]:
                        current = self.store._role_by_id(role["id"])
                        if current["active_session_id"] in self.providers:
                            await self._down_locked(current, suspend=False)
            return result

    async def remove_role(self, selector: str, *, force: bool = False, keep_branch: bool = False) -> dict:
        role = self.store.role(selector)
        async with self.role_locks[role["id"]]:
            role = self.store._role_by_id(role["id"])
            dependents = [
                r["selector"] for r in self.db.execute(
                    """SELECT tasks.label || '/' || roles.name AS selector
                    FROM roles JOIN tasks ON tasks.id = roles.task_id
                    WHERE roles.checkout_role_id = ? ORDER BY selector""",
                    (role["id"],),
                )
            ]
            if dependents:
                raise OrchestrateError(
                    f"Cannot remove {role['selector']} while other roles share its checkout: "
                    f"{', '.join(dependents)}. Remove them first."
                )
            exclusive = self.store.exclusive_managed_worktrees(role["id"])
            # Pre-validate dirty worktrees BEFORE stopping or releasing the provider!
            if not force:
                for wt in exclusive:
                    if wt["provisioned"] and Path(wt["path"]).is_dir():
                        Workspace(
                            repo=Path(wt["repo_path"]), path=Path(wt["path"]),
                            branch=wt["branch"], base=wt["base_ref"],
                        ).check_removable()
            await self._release(self._session(role["active_session_id"]))
            cleanup = await self._cleanup_worktrees(
                role, exclusive, force=force, delete_branch=not keep_branch,
            )
            self.store.delete_role_records(role["id"])
            self._wake_viewers()
            return {"selector": selector, "removed": True, **cleanup}

    async def delete_task(self, label: str, *, force: bool = False, keep_branch: bool = False) -> dict:
        task = self.store.task(label)
        async with self.task_locks[task["id"]]:
            roles = self.store.roles(label, include_archived=True)
            worktrees = self.store.task_managed_worktrees(task["id"])
            if not force:
                for wt in worktrees:
                    if wt["provisioned"] and Path(wt["path"]).is_dir():
                        Workspace(
                            repo=Path(wt["repo_path"]), path=Path(wt["path"]),
                            branch=wt["branch"], base=wt["base_ref"],
                        ).check_removable()
            for role in roles:
                async with self.role_locks[role["id"]]:
                    current = self.store._role_by_id(role["id"])
                    await self._release(self._session(current["active_session_id"]))
            context_role = roles[0] if roles else {
                "task_label": label, "name": "", "selector": label,
            }
            cleanup = await self._cleanup_worktrees(
                context_role, worktrees, force=force, delete_branch=not keep_branch,
            )
            self.store.delete_task_records(label)
            self._wake_viewers()
            return {
                "label": label, "deleted": True, "removed_roles": [r["selector"] for r in roles],
                **cleanup,
            }

    async def fresh(self, selector: str) -> dict:
        role = self.store.role(selector)
        async with self.role_locks[role["id"]]:
            role = self.store._role_by_id(role["id"])
            self._enabled(role)
            worktree = await self._prepare_worktrees(role)
            await self._release(self._session(role["active_session_id"]))
            session = self._add_session(role, worktree)
            await self._open(role, session, worktree, "fresh")
            return self._view(self.store._role_by_id(role["id"]), details=True)

    async def import_session(self, selector: str, native_id: str, *, relink: bool = False) -> dict:
        role = self.store.role(selector)
        if not isinstance(native_id, str) or not native_id.strip():
            raise OrchestrateError("Pass the exact native conversation ID.")
        async with self.role_locks[role["id"]]:
            role = self.store._role_by_id(role["id"])
            self._enabled(role)
            old = self._session(role["active_session_id"])
            if old is not None and not relink:
                raise OrchestrateError(f"{selector} has a native binding. Use 'session relink' explicitly.")
            if old and old["native_id"] == native_id:
                raise OrchestrateError("That conversation is already bound to this role. Use 'resume'.")
            self._available_native_id(role["provider"], native_id, "")
            worktree = await self._prepare_worktrees(role)
            check = {
                "id": identifier(), "provider": role["provider"], "native_id": native_id,
                "native_cwd": self.store.role_cwd(role, worktree), "profile": role["profile"],
            }
            validation = self._make_provider(role, check, worktree["access"], managed=False)
            try:
                await validation.open()
                if await validation.resume(native_id) != native_id:
                    raise HistoryUnavailable("Provider returned a different native conversation ID.")
            except HistoryUnavailable as error:
                raise self._history_unavailable(role, check, str(error)) from error
            finally:
                await validation.close()
            await self._release(old)
            self._available_native_id(role["provider"], native_id, "")
            self._add_session(role, worktree, native_id=native_id)
            return self._view(self.store._role_by_id(role["id"]), details=True)

    async def native(self, selector: str, release: bool = False) -> dict:
        role = self.store.role(selector)
        async with self.role_locks[role["id"]]:
            role = self.store._role_by_id(role["id"])
            session = self._session(role["active_session_id"])
            if session is None or not session["native_id"]:
                raise OrchestrateError(f"No native conversation recorded for {selector}.")
            if not session["native_materialized"]:
                raise OrchestrateError(
                    f"Native ID {session['native_id']} is reserved for {selector}. "
                    "Send its first turn to create native history."
                )
            module = provider_module(session["provider"])
            worktree = self.store.worktree(role["id"])
            cwd = Path(session["native_cwd"])
            if role["extra_repos"]:
                checkouts = self.store.worktrees(role["id"])
                if len(checkouts) != len(role["extra_repos"]) + 1 or any(not row["provisioned"] for row in checkouts):
                    raise self._history_unavailable(role, session, "The saved workspace is incomplete.")
                for checkout in checkouts:
                    self.store._verify_checkout(checkout["repo_path"], Path(checkout["path"]))
                if cwd != Path(self.store.role_cwd(role, worktree)):
                    raise self._history_unavailable(role, session, "The saved workspace root has changed.")
            argv = module.native_argv(
                cwd, session["profile"], session["native_id"],
                access=worktree["access"] if worktree else "write",
                model=role.get("model"),
            )
            if release:
                await self._down_locked(role)
            config_dir = session["native_config_dir"] or str(module.config_directory())
            config_name = {
                "codex": "CODEX_HOME",
                "claude": "CLAUDE_CONFIG_DIR",
                "gemini": "GEMINI_CLI_HOME",
            }[session["provider"]]
            env = {config_name: config_dir}
            native_command = shlex.join(["env", f"{config_name}={config_dir}", *argv])
            return {
                "native_id": session["native_id"], "cwd": str(cwd), "argv": argv, "env": env,
                "released": release, "command": f"cd -- {shlex.quote(str(cwd))} && {native_command}",
            }

    def _reconfigure(self, selector: str, **binding) -> dict:
        role = self.store.role(selector)
        if role["active_session_id"] or self.store.worktree(role["id"]):
            raise OrchestrateError(
                "This role has a worktree or conversation binding. Create a distinct role to change its binding."
            )
        if any(value is not None for value in binding.values()):
            update = getattr(self.store, "reconfigure_role", None)
            if update is None:
                raise OrchestrateError("Use 'role add' to create a role with the desired binding.")
            return update(selector, **binding)
        return role

    def _apply_workflow(self, data: dict) -> dict:
        workflow = parse_workflow(data)
        automatic = {link.target for link in workflow.handoffs if link.wake == "on-handoff"}
        ordered: list[WorkflowAgent] = []
        placed: set[str] = set()
        remaining = list(workflow.agents)
        while remaining:
            progressed = False
            next_remaining = []
            for agent in remaining:
                if agent.checkout_of is None or agent.checkout_of in placed:
                    ordered.append(agent)
                    placed.add(agent.name)
                    progressed = True
                else:
                    next_remaining.append(agent)
            if not progressed:
                raise OrchestrateError("Workflow checkout_of dependencies cannot be ordered.")
            remaining = next_remaining

        roles_by_name: dict[str, dict] = {}
        links = []
        with self.store.write():
            task = self._row("SELECT lifecycle FROM tasks WHERE label=?", workflow.task)
            if task is None:
                self.store.new_task(workflow.task)
            elif task["lifecycle"] == "archived":
                raise OrchestrateError(f"Task is archived. Run 'stagehands task restore {workflow.task}'.")
            for agent in ordered:
                selector = f"{workflow.task}/{agent.name}"
                role = self.store.find_role(selector)
                if role is None:
                    checkout_of = f"{workflow.task}/{agent.checkout_of}" if agent.checkout_of else None
                    role = self.store.add_role(
                        selector, agent.provider, agent.repo, checkout_of=checkout_of,
                        access=agent.access, assignment=agent.assignment, model=agent.model,
                        extra_repos=list(agent.extra_repos), base_ref=agent.base,
                        branch_name=agent.branch,
                    )
                    if agent.name in automatic:
                        role = self.routing.activation(selector, "on_event")
                else:
                    self._check_workflow_role(role, agent, agent.name in automatic)
                roles_by_name[agent.name] = role
            existing = {
                (link["source"], link["target"]): link for link in self.routing.links(workflow.task)
            }
            for link in workflow.handoffs:
                source, target = f"{workflow.task}/{link.source}", f"{workflow.task}/{link.target}"
                saved = existing.get((source, target))
                if saved is None:
                    saved = self.routing.link(source, target, wake_policy=link.wake)
                elif not saved["enabled"] or saved["wake_policy"] != link.wake:
                    raise OrchestrateError(f"Workflow handoff {source} → {target} conflicts with the saved link.")
                links.append(saved)
        roles = [roles_by_name[agent.name] for agent in workflow.agents]
        self._wake_viewers()
        return {"task": workflow.task, "roles": roles, "handoffs": links}

    @staticmethod
    def _check_workflow_role(role: dict, agent: WorkflowAgent, automatic: bool) -> None:
        expected = {
            "provider": agent.provider, "repo": agent.repo,
            "extra_repos": list(agent.extra_repos),
            "checkout_mode": "shared" if agent.checkout_of else "new",
            "checkout_of": f"{role['task_label']}/{agent.checkout_of}" if agent.checkout_of else None,
            "access": agent.access,
            "model": agent.model,
            "base_ref": agent.base,
            "branch_name": agent.branch,
            "assignment": agent.assignment,
        }
        if automatic:
            expected["trigger_mode"] = "on_event"
        conflicts = [field for field, value in expected.items() if role[field] != value]
        if conflicts:
            fields = ", ".join(conflicts)
            raise OrchestrateError(f"Workflow role {role['selector']} conflicts with saved settings ({fields}).")

    async def dispatch(self, op: str, args: dict):
        if op == "daemon.status":
            return {"running": True, "pid": os.getpid(), "version": VERSION}
        if op == "daemon.stop":
            self.stopping.set()
            return {"stopping": True}
        if op == "repo.add":
            return self.store.add_repo(args["alias"], Path(args["path"]))
        if op == "repo.ensure":
            return self.store.ensure_repo(Path(args["path"]), alias=args.get("alias"))
        if op == "repo.remove":
            return self.store.remove_repo(args["alias"])
        if op == "repo.list":
            return self.store.repos()
        if op == "repo.commands":
            return self.store.configure_repo_commands(**args)
        if op == "task.new":
            return self.store.new_task(args["label"])
        if op == "task.rename":
            return self.store.rename_task(args["old"], args["new"])
        if op == "task.list":
            return self.store.tasks(include_archived=args.get("include_archived", False))
        if op in ("task.archive", "task.restore"):
            return await self._task_archive(args["label"], archived=op == "task.archive")
        if op == "task.delete":
            return await self.delete_task(
                args["label"],
                force=bool(args.get("force", False)),
                keep_branch=bool(args.get("keep_branch", False)),
            )
        if op == "workflow.apply":
            return self._apply_workflow(args)
        if op == "role.add":
            return self.store.add_role(**args)
        if op == "role.remove":
            return await self.remove_role(
                args["selector"],
                force=bool(args.get("force", False)),
                keep_branch=bool(args.get("keep_branch", False)),
            )
        if op == "role.spawn_subagent":
            return await self.spawn_subagent(**args)
        if op == "team.status":
            return self.team_status(args["selector"])
        if op == "task.broadcast":
            return await self.broadcast(
                args["text"], task=args.get("task"), selectors=args.get("selectors"),
            )
        if op == "role.reconfigure":
            return self._reconfigure(**args)
        if op == "role.configure":
            result = self.store.configure_role(**args)
            self._wake_viewers()
            return result
        if op == "role.activation":
            result = self.routing.activation(args["selector"], args["mode"])
            self._wake_viewers()
            return result
        if op in ("link", "unlink"):
            operation = self.routing.link if op == "link" else self.routing.unlink
            result = operation(**args)
            self._wake_viewers()
            return result
        if op == "links":
            return self.routing.links(args.get("task"))
        if op == "inbox":
            return self.routing.inbox(args["selector"])
        if op == "handoff":
            return await self.handoff(
                args["source"], args["target"], args["message"],
                request_id=args.get("request_id"), evidence=args.get("evidence"),
            )
        if op in ("automation.pause", "automation.resume"):
            paused = op == "automation.pause"
            result = self.routing.pause(args["task"], paused)
            self._wake_viewers()
            if not paused:
                handoff_ids = [row["id"] for row in self.db.execute(
                    "SELECT handoffs.id FROM handoffs JOIN links ON links.id=handoffs.link_id "
                    "WHERE links.task_id=? AND handoffs.state IN ('pending','queued') ORDER BY handoffs.rowid",
                    (result["id"],),
                )]
                for handoff_id in handoff_ids:
                    await self._wake_handoff(handoff_id)
            return result
        if op == "ps":
            return self._list_roles(args.get("task"), activity=args.get("activity", False))
        if op == "roles.needs":
            return [row for row in self._list_roles(args.get("task"), activity=True) if row["attention"]]
        if op == "board.snapshot":
            return self._board_snapshot(args.get("task"), args.get("selector"), args.get("show_activity", False))
        if op == "role.activity":
            return self._activity(self._view(self.store.role(args["selector"])), timeline=True)
        if op == "role.review":
            role = self.store.role(args["selector"])
            checkout = self._role_checkout(role, args.get("repo"))

            def review():
                changes = Store.describe_checkout(checkout["repo_path"], checkout) if checkout else None
                report = inspect_review(changes, include_ci=args.get("include_ci", False))
                return {**report, "repo": checkout["repo"]}

            return await asyncio.to_thread(review)
        if op == "role.run":
            return await self._run_workspace(**args)
        if op == "role.usage":
            return self._usage(self.store.role(args["selector"]))
        if op == "session.up":
            return await self.up(**args)
        if op == "session.resume":
            return await self.up(**args, resume=True)
        if op == "session.down":
            return await self.down(**args)
        if op == "session.send":
            return await self.send(**args)
        if op == "session.interrupt":
            return await self.interrupt(**args)
        if op == "session.fresh":
            return await self.fresh(**args)
        if op in ("session.import", "session.relink"):
            return await self.import_session(**args, relink=op == "session.relink")
        if op == "session.native":
            return await self.native(**args)
        if op == "session.inspect":
            role = self.store.role(args["selector"])
            return {
                **self._view(role, details=True),
                "session_history": [
                    dict(row) for row in self.db.execute(
                        "SELECT * FROM sessions WHERE role_id=? AND replaced_at IS NOT NULL "
                        "ORDER BY created_at", (role["id"],)
                    )
                ],
            }
        if op == "session.history":
            return self.history(**args)
        if op == "approvals.list":
            pending = []
            for info, decision in self.approvals.values():
                if decision.done():
                    continue
                session = self._session(info["session_id"])
                if session:
                    role = self.store._role_by_id(session["role_id"])
                    if role["active_session_id"] == session["id"]:
                        pending.append({**info, "selector": role["selector"]})
            return pending
        if op == "approvals.resolve":
            approval_id = args["approval_id"]
            entry = self.approvals.get(approval_id)
            decision = {"approve": "accept", "deny": "decline", "accept": "accept", "decline": "decline"}.get(
                args["decision"]
            )
            if entry is None or entry[1].done():
                raise OrchestrateError(f"No pending approval: {approval_id}")
            if decision is None:
                raise OrchestrateError("Choose approve or deny.")
            if "selector" in args or "session_id" in args:
                selector, session_id = args.get("selector"), args.get("session_id")
                if not isinstance(selector, str) or not isinstance(session_id, str) or not session_id:
                    raise OrchestrateError("An approval decision requires the selected role and session ID together.")
                role = self.store.role(selector)
                self._enabled(role)
                if entry[0]["session_id"] != session_id or role["active_session_id"] != session_id:
                    raise OrchestrateError("That approval is no longer pending for this role and session.")
            entry[1].set_result(decision)
            return {"id": approval_id, "decision": decision}
        raise OrchestrateError(f"Unknown operation: {op}")

    def _list_roles(self, task: str | None, *, activity: bool) -> list[dict]:
        rows = [self._view(role) for role in self.store.roles(task)]
        if activity:
            approvals = {info["session_id"] for info, decision in self.approvals.values() if not decision.done()}
            for row in rows:
                row["activity"] = self._activity(row)["current"]
                row["attention"] = self._attention(row, row["session_id"] in approvals)
        return rows

    def _attention(self, row: dict, awaiting_approval: bool) -> str | None:
        if awaiting_approval:
            return "Approval needed"
        if row["state"] == "history_unavailable":
            return "Native history unavailable"
        if row["state"] == "recoverable":
            session = self._session(row["session_id"])
            if session["failure"]:
                return "Provider disconnected"
        if row["state"] in ("idle", "recoverable") and row["session_id"]:
            last = self._row(
                "SELECT state FROM turns WHERE session_id=? AND finished_at IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                row["session_id"],
            )
            if last and last["state"] == "failed":
                return "Last turn failed"
        if (row["activity"] or {}).get("label") == "Handoff pending":
            return "Handoff pending"
        return None

    def _usage(self, role: dict) -> dict:
        provider = role["provider"]
        session = self._session(role["active_session_id"])
        per_role, per_account = [], []
        if session:
            if provider == "codex":
                per_role = self.store.recent_activity(session["id"], ("usage.role",), 1)
            else:
                rows = self.db.execute(
                    "SELECT * FROM events WHERE session_id=? AND kind='usage.role' ORDER BY sequence",
                    (session["id"],),
                )
                per_role = self.store._event_rows(rows)
            if session["native_config_dir"]:
                rows = self.db.execute(
                    "SELECT events.* FROM events JOIN sessions ON sessions.id=events.session_id "
                    "WHERE kind='usage.account' AND sessions.provider=? AND sessions.native_config_dir=? "
                    "AND sessions.profile IS ? ORDER BY sequence DESC LIMIT 200",
                    (provider, session["native_config_dir"], session["profile"]),
                )
                per_account = self.store._event_rows(reversed(rows.fetchall()))
        return {
            "selector": role["selector"], "session_id": session["id"] if session else None,
            "role": summarize_role(provider, per_role), "account": summarize_account(provider, per_account),
        }

    def _board_snapshot(self, task: str | None, selector: str | None, show_activity: bool) -> dict:
        rows = self._list_roles(task, activity=True)
        roles = {row["selector"]: row for row in rows}
        links = [link for link in self.routing.links(task or None) if link["enabled"]] if roles else []
        targets = list(dict.fromkeys([selector, *(link["target"] for link in links)]))
        inbox = self.routing.board_inbox([roles[target]["role_id"] for target in targets[:12] if target in roles])
        activity = None
        if show_activity and selector in roles:
            activity = {"selector": selector, **self._activity(roles[selector], timeline=True)}
        return {"rows": rows, "links": links, "inbox": inbox, "activity": activity}

    def _activity(self, row: dict, *, timeline: bool = False) -> dict:
        session_id = row["session_id"]
        busy = row["state"] in ("working", "opening", "waiting")
        events = []
        if session_id and (timeline or busy):
            events = self.store.recent_activity(session_id, EVENT_KINDS, 160 if timeline else 40)
        inbox = []
        if timeline or not busy:
            inbox = self.routing.activity_inbox(row["role_id"], session_id, pending_only=not timeline)
        incoming = row["state"] in ("idle", "unstarted") and self.routing.has_incoming_link(row["role_id"])
        result = project(events, role=row, inbox=inbox, has_incoming_link=incoming)
        return {
            "current": asdict(result.current) if result.current else None,
            "entries": [asdict(entry) for entry in result.entries] if timeline else [],
        }

    def history(
        self, selector: str, after: int = 0, limit: int = 1000, session_id: str | None = None,
    ) -> list[dict]:
        if type(after) is not int or not 0 <= after <= 2**63 - 1:
            raise OrchestrateError("An event cursor must be a nonnegative integer.")
        if type(limit) is not int or limit < 1:
            raise OrchestrateError("The history limit must be a positive integer.")
        role = self.store.role(selector)
        target = session_id or role["active_session_id"]
        if target is None:
            return []
        session = self._session(target)
        if not session or session["role_id"] != role["id"]:
            raise OrchestrateError(f"Session does not belong to {selector}: {target}")
        return self.store.events(after=after, session_id=target, limit=min(limit, 1000))

    async def _watch(
        self, args: dict, send: Callable[[dict], Awaitable[None]], reader: asyncio.StreamReader,
    ) -> None:
        cursor = args.get("after", 0)
        selector = args.get("selector")
        session_id = None
        if selector:
            session_id = self.store.role(selector)["active_session_id"]
            if not session_id:
                raise OrchestrateError(f"No session recorded for {selector}. Run 'stagehands up {selector}'.")
        disconnected = asyncio.create_task(reader.read(1))
        try:
            while not disconnected.done() and not self.stopping.is_set():
                signal_change = self.changed
                batch = self.store.events(after=cursor, session_id=session_id, limit=200)
                for event in batch:
                    await send(event)
                    cursor = event["seq"]
                if batch:
                    continue
                if not args.get("follow"):
                    return
                next_event = asyncio.create_task(signal_change.wait())
                try:
                    await asyncio.wait((next_event, disconnected), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    next_event.cancel()
        finally:
            disconnected.cancel()

    @staticmethod
    def _request(line: bytes) -> tuple[str, str, dict]:
        try:
            request = json.loads(line)
        except (ValueError, UnicodeError) as error:
            raise OrchestrateError("Expected a newline-delimited JSON request.") from error
        if not isinstance(request, dict) or type(request.get("v")) is not int or request["v"] != PROTOCOL:
            raise OrchestrateError("Unsupported protocol version. Send v=1.")
        request_id, op, args = request.get("id"), request.get("op"), request.get("args", {})
        if not isinstance(request_id, str) or not isinstance(op, str) or not isinstance(args, dict):
            raise OrchestrateError("A request needs a string id, an operation name, and an args object.")
        return request_id, op, args

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_id = None

        async def send(message: dict) -> None:
            writer.write(json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode() + b"\n")
            await writer.drain()

        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not line:
                return
            request_id, op, args = self._request(line)
            if op == "watch":
                cursor = args.get("after", 0)
                if type(cursor) is not int or not 0 <= cursor <= 2**63 - 1:
                    raise OrchestrateError("An event cursor must be a nonnegative integer.")
                if args.get("selector") and not self.store.role(args["selector"])["active_session_id"]:
                    raise OrchestrateError(f"No session recorded for {args['selector']}.")
                await send({"v": 1, "id": request_id, "ok": True, "result": {"after": cursor}})
                await self._watch(args, send, reader)
            else:
                result = await self.dispatch(op, args)
                self._wake_viewers()
                await send({"v": 1, "id": request_id, "ok": True, "result": result})
        except (ConnectionError, asyncio.TimeoutError):
            pass
        except (OrchestrateError, OSError, ValueError, KeyError, TypeError, sqlite3.IntegrityError) as error:
            code = "history_unavailable" if isinstance(error, HistoryUnavailable) else "operation_failed"
            try:
                await send({
                    "v": 1, "id": request_id, "ok": False,
                    "error": {"message": str(error), "code": code},
                })
            except ConnectionError:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.stopping.set()
        self._wake_viewers()
        for role in self.store.roles(include_archived=True):
            session = self._session(role["active_session_id"])
            if session and session["id"] in self.providers:
                await self._release(session)
                with self.db:
                    self.db.execute(
                        "UPDATE sessions SET state='recoverable' "
                        "WHERE id=? AND native_id IS NOT NULL AND state IN ('idle','working','waiting')",
                        (session["id"],),
                    )
                    self._event("session.disconnected", role=role, session=session["id"])
        self.store.close()


async def serve(directory: Path) -> None:
    private_directory(directory)
    path = socket_path(directory)
    private_directory(path.parent)
    lock_fd = os.open(directory / "daemon.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            previous = path.lstat()
        except FileNotFoundError:
            previous = None
        if previous is not None:
            if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.getuid():
                raise OrchestrateError(f"Refusing to remove an unexpected socket path: {path}")
            path.unlink()

        service = Service(directory)
        listener = None
        clients = set()

        def connected(reader, writer):
            task = asyncio.create_task(service.handle_client(reader, writer))
            clients.add(task)
            task.add_done_callback(clients.discard)

        try:
            listener = await asyncio.start_unix_server(
                connected, path=path, limit=MAX_FRAME, start_serving=False
            )
            path.chmod(0o600)
            loop = asyncio.get_running_loop()
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(signum, service.stopping.set)
            await listener.start_serving()
            await service.stopping.wait()
        finally:
            if listener is not None:
                listener.close()
                await listener.wait_closed()
                path.unlink(missing_ok=True)
            for client in clients.copy():
                client.cancel()
            if clients:
                await asyncio.gather(*clients, return_exceptions=True)
            await service.close()


def main() -> int:
    os.umask(0o077)
    try:
        asyncio.run(serve(home()))
    except (OrchestrateError, OSError) as error:
        print(f"stagehands daemon: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
