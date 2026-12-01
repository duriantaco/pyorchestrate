"""Lightweight terminal and desktop notifications for operator attention events."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import suppress
import os
import shutil
import subprocess
import sys


def _clean(value: str, limit: int = 160) -> str:
    text = "".join(ch for ch in str(value) if ch.isprintable()).strip()
    return text[: limit - 1] + "…" if len(text) > limit else text


def notifications_enabled() -> bool:
    setting = os.environ.get("STAGEHANDS_NOTIFY", "on").strip().lower()
    return setting not in ("0", "false", "off", "no", "none")


class NotificationTracker:
    """Detect state transitions that merit an operator notification."""

    def __init__(self) -> None:
        self._initialized = False
        self._states: dict[str, tuple[str | None, str | None]] = {}

    def observe(self, rows: Iterable[dict]) -> list[tuple[str, str]]:
        current: dict[str, tuple[str | None, str | None]] = {}
        alerts: list[tuple[str, str]] = []
        for row in rows:
            selector = row.get("selector")
            if not isinstance(selector, str) or not selector:
                continue
            state = row.get("state")
            attention = row.get("attention")
            current[selector] = (state, attention)
            if not self._initialized:
                continue
            prev_state, prev_attention = self._states.get(selector, (None, None))
            if attention and attention != prev_attention:
                alerts.append((f"stagehands: {selector}", str(attention)))
            elif prev_state == "working" and state == "idle" and not attention:
                alerts.append((f"stagehands: {selector}", "Turn finished"))
        self._states = current
        self._initialized = True
        return alerts


def _applescript_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def notify(title: str, body: str, *, enabled: bool = True, stream=None) -> bool:
    """Emit a terminal OSC 9 / bell alert and optional macOS desktop notification."""
    if not enabled or not notifications_enabled():
        return False
    clean_title = _clean(title, 100)
    clean_body = _clean(body, 200)
    if not clean_title and not clean_body:
        return False

    sent = False
    target = stream if stream is not None else sys.stdout
    if target is not None:
        try:
            is_tty = stream is not None or target.isatty()
        except (AttributeError, OSError, ValueError):
            is_tty = False
        if is_tty:
            message = f"{clean_title} — {clean_body}" if clean_title and clean_body else (clean_title or clean_body)
            osc = f"\x1b]9;{message}\x07"
            if os.environ.get("TMUX"):
                # Wrap OSC 9 in tmux DCS passthrough + fallback bell.
                osc = f"\x1bPtmux;\x1b{osc}\x1b\\\x07"
            with suppress(OSError, ValueError):
                target.write(osc)
                target.flush()
                sent = True

    mode = os.environ.get("STAGEHANDS_NOTIFY", "on").strip().lower()
    if sys.platform == "darwin" and mode != "bell" and shutil.which("osascript"):
        script = f"display notification {_applescript_quote(clean_body)} with title {_applescript_quote(clean_title)}"
        with suppress(OSError):
            subprocess.Popen(
                ["osascript", "-e", script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            sent = True
    return sent
