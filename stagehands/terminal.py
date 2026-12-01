"""Interactive tmux workspace for the local orchestration daemon."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import curses
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import textwrap
import time

from .activity import ActivityEntry, format_elapsed
from .board_input import Cancelled as _Cancelled, edit as _input
from .client import Client, RequestFailed
from .errors import OrchestrateError
from .notifications import NotificationTracker, notify as _notify
from .providers import PROVIDERS, PROVIDER_MODELS
from .review import review_summary
from .runtime import home
from .setup import ensure_tmux
from .usage import usage_summary


_MODULE_DIR = Path(__file__).resolve().parent.parent
_DIM = 1
_CYAN = 2
_GREEN = 3
_AMBER = 4


def _short(selector: str) -> str:
    return selector.rsplit("/", 1)[-1]


def _model(row: dict) -> str:
    return row.get("model") or row.get("effective_model") or "provider default"


def _clean(text: str) -> str:
    return "".join(character if character.isprintable() or character in "\n\t" else "?" for character in text)


def _wrap(text: str, width: int) -> list[str]:
    return [
        piece
        for line in _clean(text).expandtabs(4).split("\n")
        for piece in (textwrap.wrap(line, max(width, 1), replace_whitespace=False) or [""])
    ]


def _draw(screen, row: int, value: str, *, column: int = 1, color: int = 0, attrs: int = 0) -> None:
    height, width = screen.getmaxyx()
    if 0 <= row < height and column < width - 1:
        with suppress(curses.error):
            screen.addnstr(row, column, _clean(value).replace("\n", " "), width - column - 1,
                           attrs | (curses.color_pair(color) if color and curses.has_colors() else 0))


def _style(screen) -> None:
    with suppress(curses.error):
        curses.curs_set(0)
        curses.set_escdelay(30)
    screen.keypad(True)
    screen.timeout(120)
    if curses.has_colors():
        curses.start_color()
        with suppress(curses.error):
            curses.use_default_colors()
            for pair, foreground in (
                (_DIM, 249 if curses.COLORS >= 256 else curses.COLOR_WHITE),
                (_CYAN, curses.COLOR_CYAN), (_GREEN, curses.COLOR_GREEN), (_AMBER, curses.COLOR_YELLOW),
            ):
                curses.init_pair(pair, foreground, -1)


def _choose(screen, label: str, values: list[str], initial: str | None = None) -> str:
    if not values:
        raise OrchestrateError("There are no available choices.")
    selected = values.index(initial) if initial in values else 0
    while True:
        screen.erase()
        height, width = screen.getmaxyx()
        visible = max(1, height - 7)
        start = max(0, selected - visible + 1)
        _draw(screen, 0, "stagehands / select", color=_CYAN, attrs=curses.A_BOLD)
        for offset, line in enumerate(_wrap(label, width - 3)[:2], start=2):
            _draw(screen, offset, line)
        for offset, value in enumerate(values[start:start + visible]):
            active = (start + offset == selected)
            _draw(screen, 5 + offset, ("› " if active else "  ") + value,
                  attrs=curses.A_REVERSE if active else 0)
        _draw(screen, height - 1, "↑↓ choose  Enter save  Esc cancel", color=_DIM)
        screen.refresh()
        key = screen.getch()
        if key in (curses.KEY_DOWN, ord("j")):
            selected = (selected + 1) % len(values)
        elif key in (curses.KEY_UP, ord("k")):
            selected = (selected - 1) % len(values)
        elif key in (10, 13, curses.KEY_ENTER):
            return values[selected]
        elif key == 27:
            raise _Cancelled()


class _Tmux:
    def __init__(self, state: Path, task: str | None):
        digest = sha256(os.fsencode(state)).hexdigest()[:16]
        self.state = state
        self.prefix = ["tmux", "-L", f"stagehands-{digest}"]
        self.session = f"workspace-{sha256((task or '').encode()).hexdigest()[:10]}"

    def run(self, *args: str, required: bool = True) -> str:
        try:
            result = subprocess.run(
                [*self.prefix, *args], capture_output=True, text=True, timeout=8, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OrchestrateError(f"Could not run tmux: {exc}") from exc
        if required and result.returncode:
            raise OrchestrateError(result.stderr.strip() or f"tmux exited with status {result.returncode}.")
        return result.stdout.strip()

    def session_id(self) -> str | None:
        sessions = self.run("list-sessions", "-F", "#{session_name}\t#{session_id}", required=False)
        for line in sessions.splitlines():
            name, _, identifier = line.partition("\t")
            if name == self.session and identifier.startswith("$"):
                return identifier
        return None

    def command(self, mode: str, arguments: list[str]) -> str:
        return "exec " + shlex.join([
            "env", f"STAGEHANDS_HOME={self.state}", sys.executable,
            "-m", "stagehands.terminal", mode, *arguments,
        ])

    def shell(self, mode: str, arguments: list[str]) -> tuple[str, ...]:
        return ("-c", str(_MODULE_DIR).replace("#", "##"), "--", "/bin/sh", "-c", self.command(mode, arguments))

    def configure(self, pane: str, task: str | None) -> None:
        session = self.run("display-message", "-p", "-t", pane, "#{session_id}")
        for option, value in (
            ("status-left", f" stagehands  /  {task or 'all tasks'} "),
            ("status-left-length", "50"), ("status-right", " Ctrl+b d  detach  "),
            ("status-style", "fg=colour252,bg=colour234"), ("mouse", "on"),
        ):
            self.run("set-option", "-t", session, option, value)
        for option, value in (
            ("pane-border-status", "top"), ("pane-border-format", " #{pane_title} "),
            ("pane-border-style", "fg=colour244"), ("pane-active-border-style", "fg=colour81"),
            ("allow-rename", "off"), ("automatic-rename", "off"),
        ):
            self.run("set-option", "-w", "-t", pane, option, value)
        self.run("select-pane", "-t", pane, "-T", "Orchestrator")

    def tile(self, control: str, rows: list[dict], selected: int, *, max_panes: int = 6) -> dict[str, str]:
        current = self.run("list-panes", "-t", control, "-F", "#{pane_id}\t#{@stagehands-role}")
        for line in current.splitlines():
            pane, _, role = line.partition("\t")
            if role and pane != control:
                self.run("kill-pane", "-t", pane)
        if not rows or max_panes <= 0:
            return {}
        size = self.run("display-message", "-p", "-t", control, "#{window_width} #{window_height}")
        width, height = map(int, size.split())
        right = width - min(48, max(29, width * 34 // 100))
        columns = min(4, max_panes, len(rows), max(1, right // 30))
        capacity = min(max_panes, max(1, (height - 1) // 8) * columns)
        start = min(max(0, selected // capacity * capacity), max(0, len(rows) - capacity))
        visible = rows[start:start + capacity]
        columns = min(columns, len(visible))
        groups = [visible[index::columns] for index in range(columns)]
        panes = {}

        def split(row: dict, anchor: str, direction: str, percent: int) -> str:
            selector = row["selector"]
            pane = self.run(
                "split-window", direction, "-dP", "-F", "#{pane_id}", "-t", anchor, "-p", str(percent),
                *self.shell("role", [selector]),
            )
            if not pane.startswith("%"):
                raise OrchestrateError("tmux did not create a role pane.")
            self.run("set-option", "-p", "-t", pane, "@stagehands-role", selector)
            self.run("select-pane", "-t", pane, "-T", f"{_short(selector)} · {row['provider']}")
            panes[selector] = pane
            return pane

        anchors = [split(groups[0][0], control, "-h", max(35, min(82, right * 100 // width)))]
        for index, group in enumerate(groups[1:], start=1):
            remaining = columns - index + 1
            anchors.append(split(group[0], anchors[-1], "-h", 100 * (remaining - 1) // remaining))
        for index, group in enumerate(groups):
            pane = anchors[index]
            for item, row in enumerate(group[1:], start=1):
                remaining = len(group) - item + 1
                pane = split(row, pane, "-v", 100 * (remaining - 1) // remaining)
        return panes

    def open_window(self, pane: str, title: str, cwd: Path, command: str | None = None) -> None:
        session = self.run("display-message", "-p", "-t", pane, "#{session_id}")
        directory = str(cwd).replace("#", "##")
        args = ["new-window", "-t", session, "-n", title[:24], "-c", directory]
        if command:
            args.extend(("--", "/bin/sh", "-c", command))
        self.run(*args)

    def set_task_header(self, pane: str, task: str | None) -> None:
        session = self.run("display-message", "-p", "-t", pane, "#{session_id}", required=False)
        if session:
            self.run("set-option", "-t", session, "status-left", f" stagehands  /  {task or 'all tasks'} ", required=False)

    def attach(self, session: str) -> None:
        args = [*self.prefix, "attach-session", "-t", session]
        env = os.environ.copy()
        original = env.pop("TMUX", "").split(",", 1)[0]
        active_socket = self.run("display-message", "-p", "-t", session, "#{socket_path}")
        if original == active_socket:
            self.run("switch-client", "-t", session)
            return
        env.pop("TMUX_PANE", None)
        if subprocess.run(args, check=False, env=env).returncode:
            raise OrchestrateError("Could not attach to the tmux workspace.")


def _resolve_max_panes(max_panes: int | None = None) -> int:
    if max_panes is not None:
        if max_panes < 0 or max_panes > 16:
            raise OrchestrateError("Pane count must be between 0 and 16.")
        return max_panes
    raw = os.environ.get("STAGEHANDS_MAX_PANES", "").strip()
    if raw.isdecimal():
        return min(16, max(0, int(raw)))
    return 6


def board(task: str | None = None, *, detach: bool = False, max_panes: int | None = None) -> None:
    """Open, or reattach to, a persistent interactive workspace."""
    ensure_tmux(interactive=not detach)
    resolved_panes = _resolve_max_panes(max_panes)
    if not detach and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise OrchestrateError("The terminal workspace needs a terminal. Use --detach to start it in the background.")
    state = home()
    Client(state).call("ps")
    tmux = _Tmux(state, task)
    if tmux.session_id() is None:
        size = shutil.get_terminal_size((152, 42))
        try:
            pane = tmux.run(
                "-f", os.devnull, "new-session", "-dP", "-F", "#{pane_id}", "-s", tmux.session, "-n", "workspace",
                "-x", str(size.columns), "-y", str(size.lines),
                *tmux.shell("control", [task or "", "--panes", str(resolved_panes)]),
            )
        except OrchestrateError:
            if tmux.session_id() is None:
                raise
        else:
            if not pane.startswith("%"):
                raise OrchestrateError("tmux did not create the orchestrator pane.")
            tmux.configure(pane, task)
    session = tmux.session_id()
    if session is None:
        raise OrchestrateError("The tmux workspace exited before it was ready.")
    if detach:
        print(shlex.join([*tmux.prefix, "attach-session", "-t", session]))
    else:
        tmux.attach(session)


def _fetch(client: Client, task: str | None, selector: str | None, show_activity: bool):
    args = {"task": task, "selector": selector, "show_activity": show_activity}
    try:
        snapshot = client.call("board.snapshot", args, autostart=False)
    except RequestFailed as error:
        if str(error) != "Unknown operation: board.snapshot":
            raise
        return _fetch_legacy(client, task, selector, show_activity)
    return snapshot["rows"], snapshot["links"], snapshot["inbox"], snapshot["activity"]


def _fetch_legacy(client: Client, task: str | None, selector: str | None, show_activity: bool):
    rows = [
        row for row in client.call("ps", {"task": task, "activity": True}, autostart=False)
        if not task or row["task_label"] == task
    ]
    names = {row["selector"] for row in rows}
    links = [
        row for row in client.call("links", autostart=False)
        if row["enabled"] and row["source"] in names and row["target"] in names
    ]
    targets = list(dict.fromkeys([selector, *(row["target"] for row in links)]))
    inbox = [
        entry
        for target in targets[:12] if target in names
        for entry in client.call("inbox", {"selector": target}, autostart=False)
    ]
    activity = None
    if show_activity and selector in names:
        try:
            activity = client.call("role.activity", {"selector": selector}, autostart=False)
        except RequestFailed as error:
            hint = str(error)
            if hint == "Unknown operation: role.activity":
                hint = "Restart the daemon to enable Activity."
            activity = {"error": hint}
        activity["selector"] = selector
    return rows, links, sorted(inbox, key=lambda entry: entry["created_at"], reverse=True), activity


def _actor(entry: dict) -> str:
    if entry.get("actor_id") == entry.get("source_role_id") and entry.get("actor_id"):
        return "AGENT"
    return "OPERATOR" if entry.get("actor_id") == "operator" else "ROUTER"


_ROLE_HELP = (
    ("U", "Start or resume the role"),
    ("S", "Send a prompt"),
    ("H", "Send a handoff to another role in this task"),
    ("C", "Interrupt the active turn"),
    ("E", "Edit the role's model and assignment"),
    ("D", "Stop the role and keep its conversation"),
    ("W", "Set when the role can wake"),
)
_BOARD_HELP = (
    ("↑ ↓", "Select a role (or use J and K)"),
    ("N", "Create a role (with optional custom branch or shared checkout)"),
    ("A", "Open Activity for the selected role"),
    ("P", "Review and decide the selected role's pending approvals"),
    ("R", "Review the selected role's diff and load PR checks"),
    ("B / !", "Run the repository's saved test/run command"),
    ("O", "Open a companion shell in the role's worktree"),
    ("V", "Release and open the native CLI in a new tmux window"),
    ("T", "Toggle the Needs you filter"),
    ("/", "Search and filter roles by name, repo, provider, or state"),
    ("M / Tab", "Switch task view (all tasks or a single task)"),
    ("I", "Show the selected role's usage and account allowance"),
    ("F", "Mute or unmute desktop and terminal notifications"),
    ("X", "Archive the selected task and keep its worktrees"),
    ("Z", "Delete the selected role or task (cleaning worktrees)"),
    ("L", "Link the selected role to a recipient"),
    ("H", "Send a handoff with an optional Git diff"),
    ("Shift+S", "Broadcast one prompt to all visible roles"),
    ("Enter", "Focus the selected role's pane"),
    ("G", "Show the selected role's pane"),
    ("Q", "Detach from the workspace"),
    *_ROLE_HELP,
)


def _show_help(screen, shortcuts) -> None:
    offset = 0
    while True:
        height, width = screen.getmaxyx()
        lines = []
        for key, description in shortcuts:
            lines.extend(_wrap(f"{key:<7}{description}", width - 2))
        lines.extend(("", "While editing", "Enter saves. Esc cancels.",
                      "Ctrl+N adds a line to a prompt, assignment or handoff."))
        visible = max(1, height - 4)
        offset = min(offset, max(0, len(lines) - visible))
        screen.erase()
        _draw(screen, 0, "stagehands / shortcuts", color=_CYAN, attrs=curses.A_BOLD)
        for y, line in enumerate(lines[offset:offset + visible], start=2):
            _draw(screen, y, line)
        _draw(screen, height - 1, "↑↓ scroll   Esc or ? close", color=_CYAN)
        screen.refresh()
        key = screen.getch()
        if key in (27, ord("?"), 10, 13, curses.KEY_ENTER):
            return
        if key in (curses.KEY_DOWN, ord("j"), curses.KEY_NPAGE):
            offset += visible if key == curses.KEY_NPAGE else 1
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE):
            offset = max(0, offset - (visible if key == curses.KEY_PPAGE else 1))


def _activity_label(entry: dict) -> str:
    elapsed = format_elapsed(ActivityEntry(**entry).elapsed()) if entry["status"] in ("running", "waiting") else ""
    label = f"{entry['label']}  {elapsed}" if elapsed else entry["label"]
    return f"{label}  ·  {entry['detail']}" if entry.get("detail") else label


def _activity_view(screen, row: dict, snapshot: dict, scroll: int) -> int:
    height, width = screen.getmaxyx()
    screen.erase()
    _draw(screen, 0, "stagehands / Activity", color=_CYAN, attrs=curses.A_BOLD)
    _draw(screen, 1, f"{row['selector']}  /  {row['repo'] or '—'}", color=_DIM)
    current = None if snapshot.get("error") else snapshot.get("current") or row.get("activity")
    _draw(screen, 2, _activity_label(current) if current else row["state"], color=_CYAN)
    colors = {"running": _CYAN, "waiting": _AMBER, "failed": _AMBER, "completed": _GREEN}
    content = []
    for entry in snapshot.get("entries", []):
        stamp = entry.get("timestamp")
        try:
            clock = datetime.fromisoformat(stamp).astimezone().strftime("%H:%M:%S")
        except (TypeError, ValueError, OverflowError):
            clock = "        "
        color = colors.get(entry["status"], _DIM)
        elapsed = format_elapsed(ActivityEntry(**entry).elapsed())
        label = f"{clock}  {entry['label']}"
        content.append((f"{label}  {elapsed}" if elapsed else label, color))
        content.extend((f"  {line}", 0) for line in _wrap(entry.get("detail") or "", width - 4) if line)
    if not content:
        message = snapshot.get("error") or ("No activity yet." if snapshot else "Loading activity…")
        content = [(line, _DIM) for line in _wrap(message, width - 2)]
    room = max(0, height - 5)
    max_scroll = max(0, len(content) - room)
    bottom = len(content) - min(scroll, max_scroll)
    for y, (line, color) in enumerate(content[max(0, bottom - room):bottom], start=4):
        _draw(screen, y, line, color=color)
    _draw(screen, height - 1, "↑↓ scroll   End live   Esc back", color=_CYAN)
    screen.refresh()
    return max_scroll


def _operator_panel(
    screen, client: Client, workers: ThreadPoolExecutor, selector: str, mode: str, *, repo: str | None = None,
) -> None:
    review = mode == "review"
    request = {"selector": selector}
    if repo is not None:
        request["repo"] = repo
    loading = workers.submit(client.call, f"role.{mode}", request, autostart=False)
    result = None
    lines = []
    error, offset, last_width = "", 0, 0
    while True:
        if loading is not None and loading.done():
            try:
                result = loading.result()
                error = ""
            except (OSError, OrchestrateError) as exc:
                result, error = None, str(exc)
            loading, last_width = None, 0
        height, width = screen.getmaxyx()
        content_width = max(1, width - 2)
        visible = max(1, height - 4)
        if width != last_width:
            summary = (review_summary(result) if review else usage_summary(result)) if result else [error or "Loading…"]
            lines = [(line, 0) for item in summary for line in _wrap(item, content_width)]
            if review and result and result.get("diff"):
                lines.append(("", 0))
                for line in _clean(result["diff"]).expandtabs(4).splitlines():
                    color = _GREEN if line.startswith("+") else _AMBER if line.startswith("-") else 0
                    lines.extend((line[i:i + content_width], color) for i in range(0, max(1, len(line)), content_width))
            last_width = width
        maximum = max(0, len(lines) - visible)
        offset = min(offset, maximum)
        screen.erase()
        _draw(screen, 0, f"stagehands / {mode.capitalize()}", color=_CYAN, attrs=curses.A_BOLD)
        _draw(screen, 1, f"{selector}  /  {repo}" if repo is not None else selector, color=_DIM)
        for y, (line, color) in enumerate(lines[offset:offset + visible], start=3):
            _draw(screen, y, line, color=color)
        extra = "   C PR checks" if review else ""
        _draw(screen, height - 1, "↑↓ scroll   R refresh" + extra + "   Esc back", color=_CYAN)
        screen.refresh()
        key = screen.getch()
        if key in (27, ord("q")):
            if loading is not None:
                loading.cancel()
            return
        if key in (ord("r"), ord("c")) and (key == ord("r") or review) and loading is None:
            args = dict(request)
            if review:
                args["include_ci"] = key == ord("c")
            loading = workers.submit(client.call, f"role.{mode}", args, autostart=False)
            result, error, last_width, offset = None, "", 0, 0
        elif key in (curses.KEY_DOWN, ord("j"), curses.KEY_NPAGE):
            offset += visible if key == curses.KEY_NPAGE else 1
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE):
            offset = max(0, offset - (visible if key == curses.KEY_PPAGE else 1))
        elif key in (curses.KEY_HOME, curses.KEY_END):
            offset = 0 if key == curses.KEY_HOME else maximum


def _run_panel(
    screen, client: Client, workers: ThreadPoolExecutor, selector: str, *, repo: str | None = None,
) -> None:
    request = {"selector": selector}
    if repo is not None:
        request["repo"] = repo
    loading = workers.submit(client.call, "role.run", request, autostart=False)
    result = None
    lines: list[tuple[str, int]] = []
    error, offset, last_width = "", 0, 0
    while True:
        if loading is not None and loading.done():
            try:
                result = loading.result()
                error = ""
            except (OSError, OrchestrateError) as exc:
                result, error = None, str(exc)
            loading, last_width = None, 0
        height, width = screen.getmaxyx()
        content_width = max(1, width - 2)
        visible = max(1, height - 4)
        if width != last_width:
            if result is not None:
                status = "Timed out" if result.get("timed_out") else f"Exit code {result.get('exit_code')}"
                status_color = _GREEN if result.get("exit_code") == 0 else _AMBER
                lines = [(status, status_color), ("", 0)]
                output = result.get("output") or "(no output)"
                for line in _clean(output).expandtabs(4).splitlines():
                    lines.extend((line[i:i + content_width], 0) for i in range(0, max(1, len(line)), content_width))
            else:
                lines = [(line, _AMBER if error else _DIM) for line in _wrap(error or "Running command…", content_width)]
            last_width = width
        maximum = max(0, len(lines) - visible)
        offset = min(offset, maximum)
        screen.erase()
        _draw(screen, 0, "stagehands / Run", color=_CYAN, attrs=curses.A_BOLD)
        _draw(screen, 1, f"{selector}  /  {repo}" if repo is not None else selector, color=_DIM)
        for y, (line, color) in enumerate(lines[offset:offset + visible], start=3):
            _draw(screen, y, line, color=color)
        _draw(screen, height - 1, "↑↓ scroll   R re-run   Esc back", color=_CYAN)
        screen.refresh()
        key = screen.getch()
        if key in (27, ord("q")):
            if loading is not None:
                loading.cancel()
            return
        if key == ord("r") and loading is None:
            loading = workers.submit(client.call, "role.run", dict(request), autostart=False)
            result, error, last_width, offset = None, "", 0, 0
        elif key in (curses.KEY_DOWN, ord("j"), curses.KEY_NPAGE):
            offset += visible if key == curses.KEY_NPAGE else 1
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE):
            offset = max(0, offset - (visible if key == curses.KEY_PPAGE else 1))
        elif key in (curses.KEY_HOME, curses.KEY_END):
            offset = 0 if key == curses.KEY_HOME else maximum


def _filter_rows(rows: list[dict], *, needs_only: bool = False, query: str = "") -> list[dict]:
    filtered = [row for row in rows if row.get("attention")] if needs_only else list(rows)
    needle = query.strip().casefold()
    if not needle:
        return filtered
    return [
        row for row in filtered
        if needle in " ".join(
            str(row.get(field) or "")
            for field in ("selector", "repo", "provider", "model", "state", "attention")
        ).casefold()
    ]


def _display_assignment(text: str | None) -> str:
    if not text:
        return ""
    marker = "\n\n[Stagehands collaboration]\n"
    if marker in text:
        head = text.split(marker, 1)[0].strip()
        if head:
            return head
    return text.strip()


def _format_links(links: list[dict]) -> list[str]:
    """Collapse matching bidirectional routes into 'A ↔ B  policy' for compact display."""
    by_pair = {(link["source"], link["target"]): link for link in links}
    seen: set[tuple[str, str]] = set()
    rendered: list[str] = []
    for link in links:
        pair = (link["source"], link["target"])
        if pair in seen:
            continue
        reverse = (link["target"], link["source"])
        other = by_pair.get(reverse)
        if other is not None and other["wake_policy"] == link["wake_policy"]:
            seen.add(pair)
            seen.add(reverse)
            rendered.append(f"{_short(link['source'])} ↔ {_short(link['target'])}  {link['wake_policy']}")
        else:
            seen.add(pair)
            rendered.append(f"{_short(link['source'])} → {_short(link['target'])}  {link['wake_policy']}")
    return rendered


def _controller_view(
    screen, task, rows, selected, links, inbox, tiled, message,
    *, needs_only=False, search_query="", notifications_on=True,
):
    height, width = screen.getmaxyx()
    compact = height < 29
    screen.erase()
    notify_badge = "" if notifications_on else "   [muted]"
    _draw(screen, 0, "stagehands" + notify_badge, color=_CYAN, attrs=curses.A_BOLD)
    header = f"{task or 'All tasks'}  /  {len(rows)} roles"
    if search_query:
        header += f"  /  /{search_query}"
    _draw(screen, 1, header, color=_DIM)
    _draw(screen, 3, "NEEDS YOU" if needs_only else "ROLES", color=_CYAN, attrs=curses.A_BOLD)
    stride = 1 if compact else 2
    max_rows = max(1, min(len(rows), (height - (17 if compact else 24)) // stride))
    offset = max(0, selected - max_rows + 1)
    y = 4
    for index, row in enumerate(rows[offset:offset + max_rows], start=offset):
        active = index == selected
        label = _short(row["selector"]) if task else row["selector"]
        state = row.get("attention") or row["state"]
        label = label[:max(1, width - len(state) - 7)]
        _draw(screen, y, ("› " if active else "  ") + label + "  " + state,
              attrs=curses.A_REVERSE if active else 0)
        if not compact:
            detail = _activity_label(row["activity"]) if row.get("activity") else f"{row['provider']}  /  {_model(row)}"
            _draw(screen, y + 1, f"  {detail}", color=_DIM)
        y += stride
    if not rows:
        _draw(screen, y, "No roles need attention." if needs_only else "N  create a role")
        y += 1
    else:
        row = rows[selected]
        if not compact:
            y += 1
        title = f"{row['provider']} / {_model(row)}" if compact else f"ASSIGNMENT   repo {row.get('repo') or '—'}"
        _draw(screen, y, title, color=_CYAN, attrs=curses.A_BOLD)
        if compact and row.get("activity"):
            y += 1
            _draw(screen, y, _activity_label(row["activity"]), color=_DIM)
        shown_assignment = _display_assignment(row.get("assignment")) or "No assignment. E to configure."
        for line in _wrap(shown_assignment, width - 3)[:stride]:
            y += 1
            _draw(screen, y, line)
        y += stride
        _draw(screen, y, "LINKS", color=_CYAN, attrs=curses.A_BOLD)
        formatted_links = _format_links(links)
        link_slots = max(stride, min(2, max(1, height - y - 7)))
        for text in formatted_links[:link_slots] or [None]:
            y += 1
            _draw(screen, y, text if text else "No links. L to configure.", color=_DIM if not text else 0)
        if len(formatted_links) > link_slots:
            y += 1
            _draw(screen, y, f"+{len(formatted_links) - link_slots} more", color=_DIM)
        y += stride
        _draw(screen, y, "HANDOFFS", color=_CYAN, attrs=curses.A_BOLD)
        for entry in inbox[:stride] or [None]:
            y += 1
            if entry:
                _draw(screen, y, f"{_actor(entry)} {_short(entry['source'])} → {_short(entry['target'])}",
                      color=_GREEN if entry["state"] == "delivered" else _AMBER)
                y += 1
                _draw(screen, y, f"{entry['state']}  {entry['message']}")
            else:
                _draw(screen, y, "No handoffs yet.", color=_DIM)
    if rows and len(tiled) < len(rows):
        _draw(screen, height - 5, f"{len(tiled)} panes on this page   G show selected", color=_DIM)
    _draw(screen, height - 4, message, color=_AMBER)
    if width < 58:
        _draw(screen, height - 3, "↑↓ sel U up S send H handoff", color=_CYAN)
        _draw(screen, height - 2, "N new E edit L link P approve", color=_CYAN)
        _draw(screen, height - 1, "A act R diff B run Z del ? help", color=_CYAN)
    else:
        _draw(screen, height - 3, "↑↓ select  P approve  N new  E edit  L link  M task  / find", color=_CYAN)
        _draw(screen, height - 2, "U start  S prompt  C cancel  D stop  H handoff  O shell  V cli", color=_CYAN)
        _draw(screen, height - 1, "? help  A activity  R review  B run  T needs  I usage  Z del", color=_CYAN)
    screen.refresh()


def _choose_model(screen, provider: str, current: str | None = None) -> str | None:
    presets = list(PROVIDER_MODELS.get(provider, ()))
    if current and current not in presets:
        presets.insert(0, current)
    options = ["Provider default", *presets, "Custom model ID…"]
    initial = current if current in options else "Provider default"
    picked = _choose(screen, f"Model for {provider}", options, initial)
    if picked == "Provider default":
        return None
    if picked == "Custom model ID…":
        return _input(screen, f"Custom {provider} model identifier", current or "") or None
    return picked


def _new_role(screen, client: Client, task: str | None, rows: list[dict]):
    task = task or _input(screen, "Task name")
    selector = f"{task}/{_input(screen, 'Role name')}"
    provider = _choose(screen, "Agent provider", list(PROVIDERS))
    model = _choose_model(screen, provider)
    assignment = _input(screen, "What should this role do?", multiline=True) or None
    choices = ["New worktree", "Repository checkout", "Registered worktree path"]
    peers = [row["selector"] for row in rows if row["task_label"] == task]
    if peers:
        choices.append("Share another role's checkout")
    checkout = _choose(screen, "Checkout", choices)
    args = {"selector": selector, "provider": provider, "model": model, "assignment": assignment}
    if checkout == choices[-1] and peers:
        args["checkout_of"] = _choose(screen, "Source role", peers)
        args["access"] = _choose(screen, "Access for shared checkout", ["read", "write"])
    else:
        repositories = client.call("repo.list")
        aliases = [row["alias"] for row in repositories]
        repo = _choose(screen, "Repository", [*aliases, "Register a repository"])
        if repo not in aliases:
            repo = _input(screen, "Repository alias")
            path = _input(screen, "Local Git repository path")
            client.call("repo.add", {"alias": repo, "path": str(Path(path).expanduser().resolve())})
        args["repo"] = repo
        args["worktree"] = "new"
        if checkout == "Repository checkout":
            args["worktree"] = "existing"
        elif checkout == "Registered worktree path":
            args["worktree"] = str(Path(_input(screen, "Registered Git worktree path")).expanduser().resolve())
        else:
            branch = _input(screen, "Custom Git branch name (blank for automatic)")
            if branch:
                args["branch_name"] = branch
    if task not in {entry["label"] for entry in client.call("task.list")}:
        client.call("task.new", {"label": task})
    client.call("role.add", args)
    return selector


def _role_action(screen, client: Client, row: dict, key: int):
    selector = row["selector"]
    arguments = {"selector": selector}
    if key == ord("e"):
        arguments["model"] = _choose_model(screen, row.get("provider", "codex"), row.get("model"))
        arguments["assignment"] = _input(screen, "Assignment", row.get("assignment") or "", multiline=True) or None
        operation, done = "role.configure", "Role settings saved."
    elif key == ord("w"):
        arguments["mode"] = _choose(screen, "Role activation", ["manual", "on_event", "disabled"],
                                    row.get("activation"))
        operation, done = "role.activation", f"Activation set to {arguments['mode']}."
    elif key == ord("u"):
        operation, done = "session.up", f"{_short(selector)} opened."
    elif key == ord("d"):
        operation, done = "session.down", f"{_short(selector)} stopped."
    elif key == ord("c"):
        operation, done = "session.interrupt", f"Interrupted {_short(selector)}."
    else:
        prompt = _input(screen, f"Prompt for {_short(selector)}", multiline=True)
        if not prompt:
            raise _Cancelled()
        arguments["text"] = prompt
        if row["state"] in ("unstarted", "recoverable", "stopped"):
            arguments.pop("text")
            arguments["prompt"] = prompt
            operation = "session.up"
        else:
            operation = "session.send"
        done = f"Prompt sent to {_short(selector)}."
    def perform():
        client.call(operation, arguments)
        return done

    return perform


def _handoff_action(screen, client: Client, row: dict, peers: list[str]):
    if not peers:
        raise OrchestrateError("No other roles in this task to hand off to.")
    source = row["selector"]
    target = _choose(screen, f"Recipient of {source}", peers)
    arguments: dict = {
        "source": source,
        "target": target,
        "message": _input(screen, f"Handoff message for {_short(target)}", multiline=True),
    }
    attach_diff = _choose(screen, "Attach source Git diff?", ["No", "Yes"]) == "Yes"
    evidence: dict = {"diff": attach_diff}
    if attach_diff and row.get("extra_repos"):
        evidence["repo"] = _choose(
            screen, "Repository for the attached diff", [row["repo"], *row["extra_repos"]],
        )
    arguments["evidence"] = evidence
    return lambda: (client.call("handoff", arguments), f"Handoff sent to {_short(target)}.")[1]


def _delete_action(screen, client: Client, row: dict):
    selector = row["selector"]
    label = row["task_label"]
    options = [
        "Cancel",
        f"Remove role {selector}",
        f"Remove role {selector} (force dirty/unmerged)",
        f"Delete task {label}",
        f"Delete task {label} (force dirty/unmerged)",
    ]
    choice = _choose(screen, f"Delete {selector} or task {label}?", options)
    if choice == "Cancel":
        raise _Cancelled()
    force = "(force" in choice
    if choice.startswith("Remove role"):
        def perform():
            client.call("role.remove", {"selector": selector, "force": force})
            return f"Removed {selector}."
    else:
        def perform():
            client.call("task.delete", {"label": label, "force": force})
            return f"Deleted task {label}."
    return perform


def _approval_title(approval: dict) -> str:
    method = approval["method"]
    if method == "claude/permission/request":
        return f"Claude permission for {approval['details'].get('tool_name') or 'tool'}"
    return {
        "item/commandExecution/requestApproval": "Codex command execution",
        "item/fileChange/requestApproval": "Codex file change",
    }.get(method, method)


def _approval_decision(screen, approval: dict) -> str:
    body = json.dumps(approval["details"], indent=2, ensure_ascii=True)
    choices = ("Cancel", "Approve", "Deny")
    selected, offset, last_width = 0, 0, 0
    lines = []
    while True:
        height, width = screen.getmaxyx()
        if width != last_width:
            lines = _wrap(body, width - 2)
            last_width = width
        visible = max(0, height - 6)
        maximum = max(0, len(lines) - visible)
        offset = min(offset, maximum)
        screen.erase()
        _draw(screen, 0, "stagehands / Approval", color=_CYAN, attrs=curses.A_BOLD)
        _draw(screen, 1, f"{approval['selector']}  /  {approval['id'][:8]}", color=_DIM)
        _draw(screen, 2, _approval_title(approval), color=_AMBER)
        for y, line in enumerate(lines[offset:offset + visible], start=3):
            _draw(screen, y, line)
        can_review = visible > 0 and width >= 13
        last = min(offset + visible, len(lines))
        progress = f"Request details  {offset + 1}–{last}/{len(lines)}" if can_review else "Resize to review request"
        _draw(screen, height - 3, progress, color=_DIM)
        _draw(screen, height - 2, f"←→  {choices[selected]}", color=_CYAN, attrs=curses.A_REVERSE)
        _draw(screen, height - 1, "↑↓ scroll  Enter select  Esc cancel", color=_DIM)
        screen.refresh()
        key = screen.getch()
        if key == 27:
            raise _Cancelled()
        if key in (10, 13, curses.KEY_ENTER) and (selected == 0 or can_review):
            return choices[selected].lower()
        if key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            selected = (selected + (1 if key == curses.KEY_RIGHT else -1)) % len(choices)
        elif key in (curses.KEY_DOWN, ord("j"), curses.KEY_NPAGE):
            offset += visible if key == curses.KEY_NPAGE else 1
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE):
            offset = max(0, offset - (visible if key == curses.KEY_PPAGE else 1))
        elif key in (curses.KEY_HOME, curses.KEY_END):
            offset = 0 if key == curses.KEY_HOME else maximum


def _approval_action(screen, client: Client, row: dict):
    selector, session_id = row["selector"], row.get("session_id")
    approvals = [
        approval for approval in client.call("approvals.list", autostart=False)
        if approval["selector"] == selector and approval["session_id"] == session_id
    ]
    if not approvals:
        raise OrchestrateError(f"No pending approvals for {selector}.")
    approval = approvals[0]
    if len(approvals) > 1:
        labels = [f"{index}. {_approval_title(entry)}" for index, entry in enumerate(approvals, start=1)]
        label = _choose(screen, f"Pending approvals for {selector}", labels)
        approval = approvals[labels.index(label)]
    decision = _approval_decision(screen, approval)
    if decision == "cancel":
        raise _Cancelled()
    arguments = {
        "approval_id": approval["id"], "decision": decision,
        "selector": selector, "session_id": session_id,
    }

    def perform():
        client.call("approvals.resolve", arguments, autostart=False)
        return "Request approved." if decision == "approve" else "Request denied."

    return perform


def _controller(screen, task: str | None, *, max_panes: int = 6) -> None:
    _style(screen)
    client = Client(home())
    tmux = _Tmux(client.state, task)
    pane = os.environ.get("TMUX_PANE", "")
    rows, all_rows, links, inbox, tiled = [], [], [], [], {}
    needs_only = False
    search_query = ""
    notifications_on = True
    tracker = NotificationTracker()
    selected, refresh_at = 0, 0.0
    message, tiled_roles = "", ()
    show_activity, activity, scroll = False, None, 0
    workers = ThreadPoolExecutor(max_workers=2)
    fetching = action = None

    def select_rows(previous):
        nonlocal rows, selected
        rows = _filter_rows(all_rows, needs_only=needs_only, query=search_query)
        names = [row["selector"] for row in rows]
        selected = names.index(previous) if previous in names else min(selected, max(0, len(rows) - 1))

    try:
        while True:
            now = time.monotonic()
            if action is not None and action.done():
                try:
                    message = action.result()
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
                action, refresh_at = None, 0
            if fetching is not None and fetching.done():
                previous = rows[selected]["selector"] if rows else None
                try:
                    all_rows, links, inbox, activity = fetching.result()
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
                    activity = {"selector": previous, "error": message}
                else:
                    for alert_title, alert_body in tracker.observe(all_rows):
                        _notify(alert_title, alert_body, enabled=notifications_on)
                    select_rows(previous)
                    all_roles = tuple(row["selector"] for row in all_rows)
                    if all_roles != tiled_roles and pane:
                        try:
                            focused = all_rows.index(rows[selected]) if rows else 0
                            tiled = tmux.tile(pane, all_rows, focused, max_panes=max_panes)
                        except (OSError, OrchestrateError, ValueError) as exc:
                            message = str(exc)
                        tiled_roles = all_roles
                fetching = None
            if fetching is None and now >= refresh_at:
                fetching = workers.submit(
                    _fetch, client, task, rows[selected]["selector"] if rows else None, show_activity,
                )
                refresh_at = now + 0.6
            if show_activity and rows:
                row = rows[selected]
                snapshot = activity if activity and activity["selector"] == row["selector"] else {}
                maximum = _activity_view(screen, row, snapshot, scroll)
                scroll = min(scroll, maximum)
                key = screen.getch()
                if key in (27, ord("a")):
                    show_activity, scroll = False, 0
                elif key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE):
                    step = max(1, screen.getmaxyx()[0] - 5) if key == curses.KEY_PPAGE else 1
                    scroll = min(scroll + step, maximum)
                elif key in (curses.KEY_DOWN, ord("j"), curses.KEY_NPAGE):
                    step = max(1, screen.getmaxyx()[0] - 5) if key == curses.KEY_NPAGE else 1
                    scroll = max(0, scroll - step)
                elif key == curses.KEY_END:
                    scroll = 0
                elif key == curses.KEY_HOME:
                    scroll = maximum
                elif key == ord("?"):
                    _show_help(screen, _BOARD_HELP)
                continue
            _controller_view(
                screen, task, rows, selected, links, inbox, tiled, message,
                needs_only=needs_only, search_query=search_query, notifications_on=notifications_on,
            )
            key = screen.getch()
            if key == ord("?"):
                _show_help(screen, _BOARD_HELP)
                continue
            if key == ord("a") and rows:
                show_activity, refresh_at = True, 0
                continue
            if key == ord("t"):
                previous = rows[selected]["selector"] if rows else None
                needs_only = not needs_only
                select_rows(previous)
                continue
            if key == ord("f"):
                notifications_on = not notifications_on
                message = "Notifications enabled." if notifications_on else "Notifications muted."
                continue
            if key == ord("/"):
                previous = rows[selected]["selector"] if rows else None
                try:
                    search_query = _input(screen, "Filter roles (blank to clear)", search_query)
                    select_rows(previous)
                except _Cancelled:
                    pass
                continue
            if key in (ord("m"), 9):
                try:
                    tasks = [entry["label"] for entry in client.call("task.list", autostart=False)]
                    options = ["All tasks", *tasks]
                    picked = _choose(screen, "Switch task view", options, task or "All tasks")
                    task = None if picked == "All tasks" else picked
                    tiled_roles = ()
                    if pane:
                        tmux.set_task_header(pane, task)
                    message, refresh_at = f"Viewing {picked}.", 0
                except _Cancelled:
                    pass
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
                continue
            if key in (ord("r"), ord("i")) and rows:
                row = rows[selected]
                mode = "review" if key == ord("r") else "usage"
                repo = None
                if mode == "review" and row.get("extra_repos"):
                    try:
                        repo = _choose(screen, "Repository to review", [row["repo"], *row["extra_repos"]])
                    except _Cancelled:
                        continue
                _operator_panel(screen, client, workers, row["selector"], mode, repo=repo)
                refresh_at = 0
                continue
            if key in (ord("b"), ord("!")) and rows:
                row = rows[selected]
                repo = None
                if row.get("extra_repos"):
                    try:
                        repo = _choose(screen, "Repository to run", [row["repo"], *row["extra_repos"]])
                    except _Cancelled:
                        continue
                _run_panel(screen, client, workers, row["selector"], repo=repo)
                refresh_at = 0
                continue
            if key == ord("o") and rows and pane:
                row = rows[selected]
                try:
                    details = client.call("session.inspect", {"selector": row["selector"]}, autostart=False)
                    wt = details.get("worktree") or {}
                    target_dir = details.get("workspace_root") or wt.get("path")
                    if not target_dir:
                        raise OrchestrateError(f"Start {row['selector']} first to open a shell in its worktree.")
                    tmux.open_window(pane, f"sh:{_short(row['selector'])}", Path(target_dir))
                    message = f"Opened shell for {_short(row['selector'])}."
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
                continue
            if key == ord("v") and rows and pane:
                row = rows[selected]
                try:
                    decision = _choose(
                        screen, f"Release {row['selector']} and open native CLI in tmux?", ["Cancel", "Open native CLI"],
                    )
                    if decision == "Open native CLI":
                        native_info = client.call(
                            "session.native", {"selector": row["selector"], "release": True}, autostart=False,
                        )
                        tmux.open_window(
                            pane, f"cli:{_short(row['selector'])}",
                            Path(native_info["cwd"]), native_info["command"],
                        )
                        message, refresh_at = f"Opened native CLI for {_short(row['selector'])}.", 0
                except _Cancelled:
                    pass
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
                continue
            if key == ord("q"):
                if session := tmux.session_id():
                    tmux.run("detach-client", "-s", session, required=False)
                continue
            if key in (curses.KEY_DOWN, ord("j")) and rows:
                selected = (selected + 1) % len(rows)
            elif key in (curses.KEY_UP, ord("k")) and rows:
                selected = (selected - 1) % len(rows)
            elif key in (ord("g"), 10, 13, curses.KEY_ENTER) and rows and pane:
                selector = rows[selected]["selector"]
                try:
                    if key == ord("g") or selector not in tiled:
                        tiled = tmux.tile(pane, all_rows, all_rows.index(rows[selected]), max_panes=max_panes)
                    if key != ord("g") and selector in tiled:
                        tmux.run("select-pane", "-t", tiled[selector])
                except OrchestrateError as exc:
                    message = str(exc)
            elif action is None:
                try:
                    if key == ord("n"):
                        selector = _new_role(screen, client, task, all_rows)
                        message, refresh_at = f"Created {selector}.", 0
                    elif rows and key == ord("x"):
                        label = rows[selected]["task_label"]
                        decision = _choose(screen, f"Archive {label} and stop its roles?", ["Cancel", "Archive"])
                        if decision == "Archive":
                            action = workers.submit(
                                lambda: (client.call("task.archive", {"label": label}), f"Archived {label}.")[1]
                            )
                            message = "Working…"
                    elif rows and key == ord("z"):
                        perform = _delete_action(screen, client, rows[selected])
                        action, message = workers.submit(perform), "Working…"
                    elif rows and key == ord("S"):
                        prompt = _input(screen, f"Broadcast prompt to {len(rows)} visible role(s)", multiline=True)
                        if prompt:
                            targets = [entry["selector"] for entry in rows]
                            action = workers.submit(
                                lambda: (
                                    client.call("task.broadcast", {"selectors": targets, "text": prompt}),
                                    f"Broadcast sent to {len(targets)} role(s).",
                                )[1]
                            )
                            message = "Working…"
                    elif rows and key in map(ord, "eusdwc"):
                        perform = _role_action(screen, client, rows[selected], key)
                        action, message = workers.submit(perform), "Working…"
                    elif rows and key == ord("p"):
                        perform = _approval_action(screen, client, rows[selected])
                        action, message = workers.submit(perform), "Working…"
                    elif rows and key in (ord("l"), ord("h")):
                        row = rows[selected]
                        source = row["selector"]
                        peers = [
                            peer["selector"] for peer in all_rows
                            if peer["selector"] != source and peer["task_label"] == row["task_label"]
                        ]
                        if key == ord("l"):
                            target = _choose(screen, f"Recipient of {source}", peers)
                            arguments = {
                                "source": source,
                                "target": target,
                                "wake_policy": _choose(screen, "Wake policy", ["manual", "on-handoff"]),
                            }
                            action = workers.submit(lambda: (client.call("link", arguments), "Handoff route saved.")[1])
                        else:
                            perform = _handoff_action(screen, client, row, peers)
                            action = workers.submit(perform)
                        message = "Working…"
                except _Cancelled:
                    pass
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
    finally:
        workers.shutdown(wait=False, cancel_futures=True)


class _Transcript:
    def __init__(self):
        self.entries: deque[list[str]] = deque(maxlen=32)
        self.cursor = 0
        self.session_id = None

    def feed(self, session_id: str, events: list[dict]) -> None:
        if session_id != self.session_id:
            self.entries.clear()
            self.cursor = 0
            self.session_id = session_id
        for event in events:
            self.cursor = event["seq"]
            kind, payload = event["event"], event.get("payload") or {}
            if kind == "turn.queued":
                heading = "Handoff received" if payload.get("handoff_id") else "Prompt"
                self.entries.append([heading, payload.get("text") or ""])
            elif kind == "item.agent_message.delta":
                identity = str(event["turn_id"]) + ":" + str(payload.get("itemId"))
                delta = payload.get("delta") or ""
                if self.entries and self.entries[-1][0] == identity:
                    self.entries[-1][1] = (self.entries[-1][1] + delta)[-12000:]
                else:
                    self.entries.append([identity, delta[-12000:]])
            elif kind == "item.completed":
                item = payload.get("item") or {}
                if item.get("type") == "agentMessage" and item.get("text"):
                    self.entries.append(["Reply", item["text"][-12000:]])
            elif kind == "handoff.created":
                sender = "OPERATOR" if event.get("actor_id") == "operator" else "AGENT"
                self.entries.append([f"{sender} handoff", f"{payload.get('source')} → {payload.get('target')}"])
            elif kind == "handoff.delivered":
                self.entries.append(["Handoff delivered", ""])
            elif kind in ("turn.failed", "turn.interrupted", "approval.requested"):
                self.entries.append([kind.replace(".", " ").capitalize(), str(payload.get("reason") or "")])

    def lines(self, width: int) -> list[tuple[str, int]]:
        result = []
        for title, content in self.entries:
            result.append(("Reply" if ":" in title else title, _CYAN))
            result.extend((line, 0) for line in _wrap(content, width))
            result.append(("", 0))
        return result


def _role_view(screen, row, inbox, transcript, scroll, message):
    height, width = screen.getmaxyx()
    screen.erase()
    _draw(screen, 0, f"{_short(row['selector'])}   {row['state'].upper()}", color=_CYAN, attrs=curses.A_BOLD)
    access = "   READ ONLY" if row.get("access") == "read" else ""
    _draw(screen, 1, f"{row['provider']}  /  {_model(row)}{access}", color=_DIM)
    compact = height < 16
    shown_assignment = _display_assignment(row.get("assignment")) or "No assignment"
    assignment = _wrap(shown_assignment, width - 3)[:1 if compact else 2]
    top = 2 if compact else 4
    if not compact:
        _draw(screen, 2, f"Repo  {row.get('repo') or '—'}   Wake  {row.get('activation') or 'manual'}", color=_DIM)
    for line in assignment:
        _draw(screen, top, line)
        top += 1
    if not compact:
        top += 1
    if inbox:
        entry = inbox[0]
        _draw(screen, top, f"{_actor(entry)} {_short(entry['source'])} → {_short(entry['target'])}   {entry['state']}",
              color=_GREEN if entry["state"] == "delivered" else _AMBER)
        top += 1 if compact else 2
    room = max(0, height - top - 2)
    content = transcript.lines(width - 3)
    bottom = max(0, len(content) - scroll)
    for offset, (line, color) in enumerate(content[max(0, bottom - room):bottom]):
        _draw(screen, top + offset, line, color=color)
    _draw(screen, height - 2, message, color=_AMBER)
    _draw(screen, height - 1, "? help  U start  S prompt  H handoff  C cancel  D stop", color=_CYAN)
    screen.refresh()


def _role(screen, selector: str) -> None:
    _style(screen)
    client = Client(home())
    transcript = _Transcript()
    row = {"selector": selector, "state": "connecting", "provider": "…"}
    inbox, message, scroll, refresh_at = [], "", 0, 0.0
    workers = ThreadPoolExecutor(max_workers=2)
    fetching = action = None

    def fetch():
        rows = client.call("ps", autostart=False)
        current = next((entry for entry in rows if entry["selector"] == selector), None)
        if current is None:
            raise OrchestrateError(f"Role is unavailable: {selector}")
        session_id = current["session_id"]
        messages = client.call("session.history", {
            "selector": selector, "after": transcript.cursor if transcript.session_id == session_id else 0,
            "session_id": session_id, "limit": 160,
        }, autostart=False) if session_id else []
        return current, client.call("inbox", {"selector": selector}, autostart=False), messages

    try:
        while True:
            now = time.monotonic()
            if fetching is not None and fetching.done():
                try:
                    row, entries, events = fetching.result()
                    inbox = entries[::-1]
                    transcript.feed(row["session_id"], events)
                except (OSError, RequestFailed, OrchestrateError) as exc:
                    message = str(exc)
                fetching = None
            if fetching is None and now >= refresh_at:
                fetching = workers.submit(fetch)
                refresh_at = now + 0.55
            if action is not None and action.done():
                try:
                    message = action.result()
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
                action = None
            _role_view(screen, row, inbox, transcript, scroll, message)
            key = screen.getch()
            if key == ord("?"):
                _show_help(screen, (("↑ ↓", "Scroll the conversation"), *_ROLE_HELP))
            elif key == curses.KEY_UP:
                scroll = min(scroll + 1, max(0, len(transcript.lines(screen.getmaxyx()[1] - 3)) - 1))
            elif key == curses.KEY_DOWN:
                scroll = max(0, scroll - 1)
            elif action is None and key == ord("h"):
                try:
                    task_label = row.get("task_label") or selector.split("/", 1)[0]
                    peers = [
                        peer["selector"] for peer in client.call("ps", {"task": task_label}, autostart=False)
                        if peer["selector"] != selector
                    ]
                    perform = _handoff_action(screen, client, row, peers)
                    action, message = workers.submit(perform), "Working…"
                except _Cancelled:
                    pass
                except (OSError, OrchestrateError) as exc:
                    message = str(exc)
            elif action is None and key in map(ord, "eusdwc"):
                try:
                    perform = _role_action(screen, client, row, key)
                    action, message = workers.submit(perform), "Working…"
                except _Cancelled:
                    pass
    finally:
        workers.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="stagehands.terminal")
    parser.add_argument("mode", choices=("control", "role"))
    parser.add_argument("target")
    parser.add_argument("--panes", type=int, default=None)
    arguments = parser.parse_args()
    try:
        if arguments.mode == "control":
            curses.wrapper(_controller, arguments.target or None, max_panes=_resolve_max_panes(arguments.panes))
        else:
            curses.wrapper(_role, arguments.target)
    except KeyboardInterrupt:
        pass
