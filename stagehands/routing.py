"""Durable handoff routing independent of provider startup."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryFile
from urllib.parse import urlsplit
from uuid import uuid4

from .errors import OrchestrateError
from .store import Store, _now
from .workspace import _GIT_LOCAL_ENV, _git


_DIFF_LIMIT = 24 * 1024
_EVIDENCE_LIMIT = 64 * 1024
_STATES = {"pending", "queued", "delivered", "failed", "uncertain", "cancelled"}
_LINK_QUERY = """
    SELECT links.*, tasks.label AS task,
        tasks.label || '/' || source.name AS source,
        tasks.label || '/' || target.name AS target
    FROM links
    JOIN tasks ON tasks.id = links.task_id
    JOIN roles AS source ON source.id = links.source_role_id
    JOIN roles AS target ON target.id = links.target_role_id
"""
_HANDOFF_QUERY = """
    SELECT handoffs.*, links.task_id, links.source_role_id,
        links.enabled, links.event_type, links.wake_policy, tasks.label AS task,
        tasks.label || '/' || source.name AS source,
        tasks.label || '/' || target.name AS target
    FROM handoffs
    JOIN links ON links.id = handoffs.link_id
    JOIN tasks ON tasks.id = links.task_id
    JOIN roles AS source ON source.id = links.source_role_id
    JOIN roles AS target ON target.id = links.target_role_id
"""


def _text(value, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise OrchestrateError(f"{field} must be non-empty text.")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as error:
        raise OrchestrateError(f"{field} must contain valid UTF-8 text.") from error
    if size > limit:
        raise OrchestrateError(f"{field} exceeds {limit} bytes.")
    return value


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _read_diff(path: Path, base: str) -> tuple[str, bool]:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_LOCAL_ENV}
    with TemporaryFile() as errors:
        try:
            with subprocess.Popen(
                ["git", "-C", str(path), "diff", "--no-ext-diff", "--no-textconv", base, "--"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
            ) as process:
                assert process.stdout is not None
                data = process.stdout.read(_DIFF_LIMIT + 1)
                truncated = len(data) > _DIFF_LIMIT
                if truncated:
                    process.kill()
                elif process.wait():
                    errors.seek(0)
                    detail = errors.read(1024).decode(errors="replace").strip()
                    raise OrchestrateError(detail or "Unable to read source worktree diff.")
        except OSError as error:
            raise OrchestrateError(f"Unable to read source worktree diff: {error}") from error
    return data[:_DIFF_LIMIT].decode(errors="replace"), truncated


class Routing:
    def __init__(self, store: Store):
        self.store = store
        self.db = store.db

    @contextmanager
    def _write(self):
        if self.db.in_transaction:
            yield
        else:
            with self.db:
                yield

    def _task(self, label: str) -> dict:
        _text(label, "Task", 64)
        row = self.db.execute("SELECT * FROM tasks WHERE label=?", (label,)).fetchone()
        if row is None:
            raise OrchestrateError(f"Unknown task: {label}")
        return dict(row)

    def _pair(self, source: str, target: str, event_type: str) -> tuple[dict, dict]:
        if event_type != "handoff":
            raise OrchestrateError("Links currently support handoff events.")
        sender = self.store.role(_text(source, "Source role", 129))
        recipient = self.store.role(_text(target, "Target role", 129))
        if sender["task_id"] != recipient["task_id"]:
            raise OrchestrateError("A link requires two roles in the same task.")
        if sender["id"] == recipient["id"]:
            raise OrchestrateError("A role cannot link to itself.")
        return sender, recipient

    @staticmethod
    def _link_row(row) -> dict:
        return {**dict(row), "enabled": bool(row["enabled"])}

    def _route(self, source: dict, target: dict, event_type: str):
        return self.db.execute(
            _LINK_QUERY + " WHERE links.source_role_id=? AND links.target_role_id=? AND links.event_type=?",
            (source["id"], target["id"], event_type),
        ).fetchone()

    def link(self, source, target, event_type="handoff", wake_policy="manual") -> dict:
        sender, recipient = self._pair(source, target, event_type)
        if wake_policy not in ("manual", "on-handoff"):
            raise OrchestrateError("Wake policy must be manual or on-handoff.")
        old = self._route(sender, recipient, event_type)
        if old is not None and old["enabled"] and old["wake_policy"] == wake_policy:
            return self._link_row(old)
        link_id = old["id"] if old is not None else uuid4().hex
        with self._write():
            self.db.execute(
                "INSERT INTO links (id,task_id,source_role_id,target_role_id,event_type,wake_policy) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(source_role_id,target_role_id,event_type) "
                "DO UPDATE SET wake_policy=excluded.wake_policy, enabled=1",
                (link_id, sender["task_id"], sender["id"], recipient["id"], event_type, wake_policy),
            )
            self.store.event("link.enabled", task_id=sender["task_id"], payload={
                "id": link_id, "source": source, "target": target, "wake_policy": wake_policy,
            })
        return self._link_row(self._route(sender, recipient, event_type))

    def unlink(self, source, target, event_type="handoff") -> dict:
        sender, recipient = self._pair(source, target, event_type)
        old = self._route(sender, recipient, event_type)
        if old is None:
            raise OrchestrateError(f"No handoff link from {source} to {target}.")
        if old["enabled"]:
            with self._write():
                self.db.execute("UPDATE links SET enabled=0 WHERE id=?", (old["id"],))
                self.store.event("link.disabled", task_id=sender["task_id"], payload={
                    "id": old["id"], "source": source, "target": target,
                })
        return self._link_row(self._route(sender, recipient, event_type))

    def links(self, task=None) -> list[dict]:
        query, params = _LINK_QUERY, ()
        if task is not None:
            query += " WHERE links.task_id=?"
            params = (self._task(task)["id"],)
        return [self._link_row(row) for row in self.db.execute(
            query + " ORDER BY task, source, target, event_type", params,
        )]

    def _evidence(self, sender: dict, evidence: dict | None) -> dict:
        if evidence is None:
            return {}
        if not isinstance(evidence, dict) or set(evidence) - {"repo", "diff", "files", "test_result", "ci_url"}:
            raise OrchestrateError("Evidence accepts repo, diff, files, test_result, and ci_url.")
        requested_diff = evidence.get("diff", False)
        files = evidence.get("files", [])
        if type(requested_diff) is not bool or not isinstance(files, list) or len(files) > 32:
            raise OrchestrateError("Evidence accepts a boolean diff and up to 32 file references.")
        result = {}
        repo = evidence.get("repo")
        if "repo" in evidence:
            if not isinstance(repo, str) or repo not in (sender["repo"], *sender["extra_repos"]):
                raise OrchestrateError("Choose a repository assigned to the source role.")
            if not requested_diff and not files:
                raise OrchestrateError("Select a repository when attaching a diff or files.")
        if requested_diff or files:
            checkout = self.store.worktree(sender["id"], repo=repo)
            if checkout is None or not checkout["provisioned"]:
                raise OrchestrateError("The source role has no available worktree for this evidence.")
            root = Path(checkout["path"])
            self.store._verify_checkout(checkout["repo_path"], root)
            result.update(repo=checkout["repo"], worktree_id=checkout["id"])
            if files:
                result["files"] = [self._file_ref(root, value) for value in files]
            if requested_diff:
                base = checkout["base_ref"] or "HEAD"
                head = _git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
                diff, truncated = _read_diff(root, base)
                result.update(diff=diff, diff_truncated=truncated, base=base, head=head)
        if "test_result" in evidence:
            result["test_result"] = _text(evidence["test_result"], "Test result", 8192)
        if "ci_url" in evidence:
            url = _text(evidence["ci_url"], "CI URL", 2048)
            try:
                parsed = urlsplit(url)
                valid = (
                    parsed.scheme in ("https", "http") and bool(parsed.hostname)
                    and parsed.username is None and parsed.password is None
                    and all(not char.isspace() and char.isprintable() for char in url)
                )
            except ValueError:
                valid = False
            if not valid:
                raise OrchestrateError("CI URL must be an HTTP(S) URL without credentials.")
            result["ci_url"] = url
        if len(_json(result).encode()) > _EVIDENCE_LIMIT:
            raise OrchestrateError("Handoff evidence exceeds 64 KiB after encoding.")
        return result

    @staticmethod
    def _file_ref(root: Path, value: str) -> str:
        value = _text(value, "File reference", 1024)
        relative = Path(value)
        if (
            relative.is_absolute() or not relative.parts or ".." in relative.parts
            or any(part.lower() == ".git" for part in relative.parts)
            or any(not char.isprintable() for char in value)
        ):
            raise OrchestrateError("File references must stay within the source checkout.")
        try:
            safe = (root / relative).resolve().is_relative_to(root)
        except (OSError, RuntimeError):
            safe = False
        if not safe:
            raise OrchestrateError("File references must stay within the source checkout.")
        return relative.as_posix()

    @staticmethod
    def _handoff_row(row) -> dict:
        result = dict(row)
        result["evidence"] = json.loads(result.pop("evidence_json"))
        result["enabled"] = bool(result["enabled"])
        result["allow_auto"] = bool(result["allow_auto"])
        return result

    def get(self, handoff_id: str) -> dict:
        row = self.db.execute(_HANDOFF_QUERY + " WHERE handoffs.id=?", (handoff_id,)).fetchone()
        if row is None:
            raise OrchestrateError(f"Unknown handoff: {handoff_id}")
        return self._handoff_row(row)

    def handoff(
        self, source, target, message, request_id=None, evidence=None,
        actor_id="operator", allow_auto=True,
    ) -> dict:
        sender, recipient = self._pair(source, target, "handoff")
        link = self._route(sender, recipient, "handoff")
        if link is None or not link["enabled"]:
            raise OrchestrateError(f"No enabled handoff link from {source} to {target}.")
        source_session_id = sender["active_session_id"]
        if source_session_id is None:
            raise OrchestrateError(f"Source role {source} has no conversation. Start it before sending a handoff.")
        message = _text(message, "Handoff message", 8192)
        actor_id = _text(actor_id, "Actor ID", 128)
        if type(allow_auto) is not bool:
            raise OrchestrateError("Handoff automatic delivery must be a boolean.")
        selected = self._evidence(sender, evidence)
        evidence_json = _json(selected)
        if request_id is None:
            material = _json([source_session_id, actor_id, message, selected, allow_auto])
            request_id = "content-" + sha256(material.encode()).hexdigest()
        else:
            request_id = _text(request_id, "Request ID", 128)
        existing = self.db.execute(
            _HANDOFF_QUERY + " WHERE handoffs.link_id=? AND handoffs.request_id=?",
            (link["id"], request_id),
        ).fetchone()
        if existing is not None:
            if (
                existing["source_session_id"] != source_session_id or existing["actor_id"] != actor_id
                or existing["message"] != message or existing["evidence_json"] != evidence_json
                or bool(existing["allow_auto"]) != allow_auto
            ):
                raise OrchestrateError("This handoff request ID is already bound to different content.")
            return self._handoff_row(existing)
        handoff_id = uuid4().hex
        with self._write():
            self.db.execute(
                "INSERT INTO handoffs (id,link_id,source_session_id,target_role_id,target_session_id,"
                "request_id,actor_id,message,evidence_json,state,created_at,allow_auto) "
                "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
                (handoff_id, link["id"], source_session_id, recipient["id"],
                 recipient["active_session_id"], request_id, actor_id, message, evidence_json, _now(), allow_auto),
            )
            self.store.event(
                "handoff.created", task_id=sender["task_id"], session_id=source_session_id, actor_id=actor_id,
                payload={"id": handoff_id, "source": source, "target": target, "request_id": request_id},
            )
        return self.get(handoff_id)

    def inbox(self, selector) -> list[dict]:
        role = self.store.role(_text(selector, "Target role", 129))
        return [self._handoff_row(row) for row in self.db.execute(
            _HANDOFF_QUERY + " WHERE handoffs.target_role_id=? ORDER BY handoffs.created_at, handoffs.rowid",
            (role["id"],),
        )]

    def board_inbox(self, role_ids: list[str]) -> list[dict]:
        # The board shows at most two messages. Keep full evidence in inbox().
        query = (
            "SELECT actor_id, source_role_id, source, target, state, "
            "substr(message, 1, 512) AS message, created_at FROM (" + _HANDOFF_QUERY
            + " WHERE handoffs.target_role_id=? ORDER BY handoffs.created_at DESC, handoffs.rowid LIMIT 2)"
        )
        entries = [dict(row) for role_id in role_ids for row in self.db.execute(query, (role_id,))]
        return sorted(entries, key=lambda entry: entry["created_at"], reverse=True)[:2]

    def activity_inbox(self, role_id: str, session_id: str | None, *, pending_only: bool) -> list[dict]:
        pending = " AND state IN ('pending','queued') AND enabled=1" if pending_only else ""
        return [dict(row) for row in self.db.execute(
            "SELECT id, source, target, state, created_at, target_session_id, enabled FROM (" + _HANDOFF_QUERY + ") "
            "WHERE target_role_id=? AND (target_session_id IS NULL OR target_session_id=?)"
            + pending + " ORDER BY created_at DESC LIMIT 12",
            (role_id, session_id),
        )]

    def has_incoming_link(self, role_id: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM links WHERE target_role_id=? AND enabled=1 LIMIT 1", (role_id,),
        ).fetchone() is not None

    def pending(self, role_id, session_id, handoff_id=None) -> list[dict]:
        role = self.store._role_by_id(role_id)
        if session_id is None or session_id != role["active_session_id"] or role["trigger_mode"] == "disabled":
            return []
        query = _HANDOFF_QUERY + (
            " WHERE handoffs.target_role_id=? AND handoffs.state='pending' AND links.enabled=1 "
            "AND (handoffs.target_session_id IS NULL OR handoffs.target_session_id=?)"
        )
        params = (role_id, session_id)
        if handoff_id is not None:
            query += " AND handoffs.id=?"
            params += (handoff_id,)
        return [self._handoff_row(row) for row in self.db.execute(
            query + " ORDER BY handoffs.created_at, handoffs.rowid", params,
        )]

    def bind(self, handoff_id, session_id) -> dict:
        row = self.get(handoff_id)
        role = self.store._role_by_id(row["target_role_id"])
        if (
            not session_id or session_id != role["active_session_id"] or role["suspended"]
            or role["trigger_mode"] == "disabled" or not row["enabled"] or row["state"] != "pending"
            or row["target_session_id"] not in (None, session_id)
        ):
            raise OrchestrateError("Handoff is no longer pending for this enabled link and exact conversation.")
        if row["target_session_id"] is None:
            with self._write():
                self.db.execute("UPDATE handoffs SET target_session_id=? WHERE id=?", (session_id, handoff_id))
                self.store.event(
                    "handoff.bound", task_id=row["task_id"], session_id=session_id, actor_id=row["actor_id"],
                    payload={"id": handoff_id, "target": row["target"]},
                )
        return self.get(handoff_id)

    def mark(self, handoff_id, state) -> dict:
        if not isinstance(state, str) or state not in _STATES:
            raise OrchestrateError(f"Unknown handoff state: {state}")
        row = self.get(handoff_id)
        if row["state"] != state:
            if state in ("queued", "delivered") and row["target_session_id"] is None:
                raise OrchestrateError("Bind this handoff to its exact target conversation first.")
            with self._write():
                self.db.execute("UPDATE handoffs SET state=? WHERE id=?", (state, handoff_id))
                self.store.event(
                    f"handoff.{state}", task_id=row["task_id"], session_id=row["target_session_id"],
                    actor_id=row["actor_id"],
                    payload={"id": handoff_id, "source": row["source"], "target": row["target"]},
                )
        return self.get(handoff_id)

    def eligibility(self, handoff_id, session_id=None) -> dict:
        row = self.get(handoff_id)
        target = self.store._role_by_id(row["target_role_id"])
        active = target["active_session_id"]
        guards = (
            (row["state"] not in ("pending", "queued"), f"Handoff is {row['state']}."),
            (not row["enabled"], "The link is disabled."),
            (row["wake_policy"] != "on-handoff", "The link uses manual wake."),
            (not row["allow_auto"], "This handoff stays manual to prevent cascading wakeups."),
            (target["task_lifecycle"] == "archived", "The recipient's task is archived."),
            (target["automation_paused"], "Task automation is paused."),
            (target["trigger_mode"] == "disabled", "The recipient is disabled."),
            (target["suspended"], "The recipient is stopped."),
            (target["trigger_mode"] != "on_event", "The recipient uses manual activation."),
            (row["target_session_id"] not in (None, active), "The handoff is pinned to a different conversation."),
            (session_id is not None and session_id != active, "The requested conversation is no longer active."),
        )
        for blocked, reason in guards:
            if blocked:
                return {"available": False, "reason": reason, "target": target}
        return {"available": True, "reason": None, "target": target}

    def pause(self, task, paused) -> dict:
        if type(paused) is not bool:
            raise OrchestrateError("Automation pause must be a boolean.")
        row = self._task(task)
        if bool(row["automation_paused"]) != paused:
            with self._write():
                self.db.execute("UPDATE tasks SET automation_paused=? WHERE id=?", (paused, row["id"]))
                self.store.event(
                    "automation.paused" if paused else "automation.resumed", task_id=row["id"],
                    payload={"task": task, "paused": paused},
                )
        return {**row, "automation_paused": paused}

    def activation(self, selector, mode) -> dict:
        if mode not in ("manual", "on_event", "disabled"):
            raise OrchestrateError("Activation mode must be manual, on_event, or disabled.")
        role = self.store.role(_text(selector, "Role", 129))
        if role["trigger_mode"] != mode:
            with self._write():
                self.db.execute("UPDATE roles SET trigger_mode=? WHERE id=?", (mode, role["id"]))
                self.store.event("role.activation", task_id=role["task_id"], payload={
                    "role_id": role["id"], "selector": selector, "mode": mode,
                })
        return self.store._role_by_id(role["id"])
