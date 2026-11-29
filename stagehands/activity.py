"""Project durable agent events into a compact activity timeline."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone


@dataclass(frozen=True)
class ActivityEntry:
    timestamp: str
    label: str
    detail: str = ""
    status: str = "info"
    finished_at: str = ""
    duration_seconds: float | None = None

    def elapsed(self, now: datetime | None = None) -> float | None:
        if self.duration_seconds is not None:
            return self.duration_seconds
        finished = _datetime(self.finished_at)
        if self.status in ("running", "waiting") and finished is None:
            finished = now or datetime.now(timezone.utc)
        return _duration(_datetime(self.timestamp), finished)


@dataclass(frozen=True)
class Activity:
    entries: tuple[ActivityEntry, ...]
    current: ActivityEntry | None


def _datetime(value: str) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def _duration(started: datetime | None, finished: datetime | None) -> float | None:
    if started is None or finished is None:
        return None
    return max(0.0, (finished - started).total_seconds())


def format_elapsed(seconds: float | None) -> str:
    if seconds is None:
        return ""
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _text(value, limit: int = 180) -> str:
    if not isinstance(value, str):
        return ""
    clean = "".join(char for char in value[:limit + 1] if char.isprintable() or char.isspace())
    clean = " ".join(clean.split())
    return clean[:limit - 1] + "…" if len(value) > limit else clean


def _record(value) -> dict:
    return value if isinstance(value, dict) else {}


def _paths(changes) -> str:
    if not isinstance(changes, list):
        return ""
    paths = [_text(_record(change).get("path"), 90) for change in changes[:2]]
    return ", ".join(filter(None, paths)) + (f" +{len(changes) - 2} more" if len(changes) > 2 else "")


_NAMED_TOOLS = {"mcpToolCall", "dynamicToolCall", "collabAgentToolCall", "toolCall"}
_OTHER_TOOLS = {
    "webSearch": "Web search", "imageView": "Image view", "imageGeneration": "Image generation",
    "contextCompaction": "Context compaction", "sleep": "Sleep",
}
_RUNNING_LABELS = {
    "File change": "Editing files", "Web search": "Searching the web", "Image view": "Viewing image",
    "Image generation": "Generating image", "Context compaction": "Compacting context", "Sleep": "Sleeping",
}


def _tool(item: dict, completed: bool, stamp: str, started: ActivityEntry | None) -> ActivityEntry | None:
    kind = item.get("type")
    status = item.get("status")
    exit_code = item.get("exitCode")
    if kind == "commandExecution":
        name = "Command"
        detail = _text(item.get("command")) or _text(item.get("description"))
        if started and not detail:
            detail = started.detail
        if type(exit_code) is int:
            detail = " · ".join(filter(None, (detail, f"exit {exit_code}")))
    elif kind == "fileChange":
        name, detail = "File change", _paths(item.get("changes"))
    elif isinstance(kind, str) and kind in _NAMED_TOOLS:
        name = "Tool"
        tool = _text(item.get("tool") or item.get("name"), 80)
        server = _text(item.get("server"), 40)
        path = _text(item.get("path"), 90)
        detail = " · ".join(filter(None, ("/".join(filter(None, (server, tool))), path)))
    elif isinstance(kind, str) and kind in _OTHER_TOOLS:
        name, detail = _OTHER_TOOLS[kind], _text(item.get("path"))
    else:
        return None
    if not completed:
        return ActivityEntry(stamp, _RUNNING_LABELS.get(name, f"Running {name.lower()}"), detail, "running")
    if status in ("interrupted", "cancelled"):
        outcome, label = "interrupted", f"{name} interrupted"
    elif status == "backgrounded":
        outcome, label = "info", f"{name} moved to background"
    elif status in ("failed", "declined") or item.get("success") is False or type(exit_code) is int and exit_code != 0:
        outcome, label = "failed", f"{name} declined" if status == "declined" else f"{name} failed"
    else:
        outcome, label = "completed", f"{name} finished"
    duration = item.get("durationMs")
    duration = duration / 1000 if type(duration) is int and duration >= 0 else None
    return ActivityEntry(
        started.timestamp if started else stamp, label, detail or (started.detail if started else ""), outcome,
        finished_at=stamp if started else "", duration_seconds=duration,
    )


def _handoff_detail(handoff: dict) -> str:
    source = _text(handoff.get("source"), 90)
    target = _text(handoff.get("target"), 90)
    return " → ".join(filter(None, (source, target)))


_HANDOFF_STATES = {
    "created": ("Handoff sent", "info"), "queued": ("Handoff queued", "info"),
    "delivered": ("Handoff delivered", "completed"), "pending": ("Handoff pending again", "info"),
    "failed": ("Handoff failed", "failed"), "uncertain": ("Handoff delivery uncertain", "info"),
    "cancelled": ("Handoff cancelled", "interrupted"),
}
_HANDOFF_EVENTS = {f"handoff.{state}": value for state, value in _HANDOFF_STATES.items()}
_TURN_OUTCOMES = ("turn.completed", "turn.failed", "turn.interrupted")
_APPROVAL_LABELS = {"approve": "Approved", "accept": "Approved", "deny": "Denied", "decline": "Denied"}
EVENT_KINDS = (
    "item.started", "item.completed", "turn.queued", "turn.submitting", "turn.started", *_TURN_OUTCOMES,
    "approval.requested", "approval.resolved", "provider.exited", *_HANDOFF_EVENTS,
)


def project(
    events: Iterable[dict], *, role: dict | None = None, inbox: Iterable[dict] = (),
    has_incoming_link: bool = False,
) -> Activity:
    """Summarize events in sequence order, optionally adding the role's current inbox."""
    entries: list[ActivityEntry] = []
    item_rows: dict[tuple[str | None, str], int] = {}
    active_approvals: dict[tuple[str | None, str], int] = {}
    turn = None
    current_turn = None
    incoming = {entry["id"]: entry for entry in inbox if isinstance(entry.get("id"), str)}
    received = set()
    for event in events:
        kind, payload = event.get("event", ""), _record(event.get("payload"))
        stamp, turn_id = event.get("timestamp") or "", event.get("turn_id")
        if kind in ("item.started", "item.completed"):
            item = _record(payload.get("item"))
            item_id = item.get("id")
            key = (turn_id, item_id) if isinstance(item_id, str) else None
            position = item_rows.get(key) if key else None
            started = entries[position] if position is not None else None
            completed = kind == "item.completed"
            if started and (not completed or started.status != "running"):
                continue
            entry = _tool(item, completed, stamp, started)
            if entry is None:
                continue
            if position is None:
                if key:
                    item_rows[key] = len(entries)
                entries.append(entry)
            else:
                entries[position] = entry
        elif kind in ("turn.submitting", "turn.started"):
            turn = turn_id
            current_turn = ActivityEntry(stamp, "Working" if kind == "turn.started" else "Starting turn", status="running")
            if kind == "turn.started":
                entries.append(ActivityEntry(stamp, "Turn started"))
        elif kind in _TURN_OUTCOMES:
            outcome = kind.removeprefix("turn.")
            reason = _text(payload.get("reason"))
            duration = _duration(_datetime(current_turn.timestamp), _datetime(stamp)) if turn == turn_id and current_turn else None
            entries.append(ActivityEntry(stamp, f"Turn {outcome}", reason, outcome, duration_seconds=duration))
            for (item_turn, _), position in item_rows.items():
                if item_turn == turn_id and entries[position].status == "running":
                    entries[position] = replace(entries[position], label="Tool result unavailable", status="info", finished_at=stamp)
            for key in [key for key in active_approvals if key[0] == turn_id]:
                position = active_approvals.pop(key)
                entries[position] = replace(entries[position], label="Unresolved approval", status="info", finished_at=stamp)
            if turn == turn_id:
                turn, current_turn = None, None
        elif kind == "turn.queued":
            entries.append(ActivityEntry(stamp, "Handoff prompt queued" if payload.get("handoff_id") else "Prompt queued"))
        elif kind == "approval.requested":
            approval = payload.get("id")
            if isinstance(approval, str):
                active_approvals[(turn_id, approval)] = len(entries)
            entries.append(ActivityEntry(stamp, "Waiting for approval", status="waiting"))
        elif kind == "approval.resolved":
            approval = payload.get("id")
            position = active_approvals.pop((turn_id, approval), None) if isinstance(approval, str) else None
            label = _APPROVAL_LABELS.get(_text(payload.get("decision")), "Approval resolved")
            if position is None:
                entries.append(ActivityEntry(stamp, label))
            else:
                entries[position] = replace(entries[position], label=label, status="info", finished_at=stamp)
        elif isinstance(kind, str) and kind in _HANDOFF_EVENTS:
            label, status = _HANDOFF_EVENTS[kind]
            identity = payload.get("handoff_id") or payload.get("id")
            handoff = incoming.get(identity, {}) if isinstance(identity, str) else {}
            detail = _handoff_detail({**handoff, **payload})
            if kind == "handoff.created":
                if handoff:
                    label = "Handoff received in inbox"
                    received.add(identity)
                else:
                    actor = "Operator" if event.get("actor_id", "operator") == "operator" else "Agent"
                    label = f"{actor} sent handoff"
            entries.append(ActivityEntry(stamp, label, detail, status))
        elif kind == "provider.exited":
            entries.append(ActivityEntry(stamp, "Provider exited", _text(payload.get("message")), "failed"))

    active_items = (position for position in item_rows.values() if entries[position].status == "running")
    working_position = max(active_items, default=None)
    state = role.get("state") if role is not None else (
        "working" if current_turn or working_position is not None else "idle"
    )
    current = None
    if state == "waiting" or role is None and active_approvals:
        position = max(active_approvals.values(), default=None)
        current = entries[position] if position is not None else ActivityEntry("", "Waiting for approval", status="waiting")
    elif state in ("working", "opening"):
        current = entries[working_position] if working_position is not None else current_turn
        if current is None:
            current = ActivityEntry("", "Working" if state == "working" else "Opening session", status="running")
    elif state in ("idle", "unstarted", "stopped", "recoverable"):
        session_id = (role or {}).get("session_id")
        pending = max(
            (entry for entry in incoming.values() if entry.get("state") in ("pending", "queued")
             and entry.get("enabled", True) and entry.get("target_session_id") in (None, session_id)),
            key=lambda entry: entry.get("created_at") or "", default=None,
        )
        if pending is not None:
            current = ActivityEntry(pending.get("created_at") or "", "Handoff pending", _handoff_detail(pending), "waiting")
        elif state in ("idle", "unstarted") and has_incoming_link:
            current = ActivityEntry("", "Waiting for handoff", status="waiting")
    entries.extend(ActivityEntry(entry.get("created_at") or "", "Handoff received in inbox", _handoff_detail(entry))
                   for identity, entry in incoming.items() if identity not in received)
    entries.sort(key=lambda entry: entry.timestamp)
    return Activity(tuple(entries), current)
