"""Run and inspect interactive agent processes on an isolated tmux server."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from .errors import OrchestrateError


_SERVER_CONFIG = """\
set-option -g history-limit 10000
set-option -gw remain-on-exit on
set-option -gw automatic-rename off
"""
_PANE_FORMAT = (
    "#{pane_id}\t#{window_id}\t#{@stagehands-agent-pane}\t#{@stagehands-shell-pane}\t"
    "#{pane_dead}\t#{pane_dead_status}\t#{pane_dead_signal}"
)


@dataclass(frozen=True)
class _Pane:
    target: str
    window: str
    dead: bool
    exit_code: int | None


class Tmux:
    def __init__(self, home: Path):
        self.home = home.resolve()
        digest = hashlib.sha256(os.fsencode(self.home)).hexdigest()[:24]
        self.socket_name = f"stagehands-{digest}"
        self._tmux = ["tmux", "-L", self.socket_name]

    def check(self) -> None:
        if shutil.which("tmux") is None:
            raise OrchestrateError("tmux is required. Install it and make sure it is on PATH.")

    def launch(self, id: str, path: Path, argv: tuple[str, ...]) -> None:
        name = self._name(id)
        # tmux expands its own formatting sequences in working directories.
        cwd = str(path).replace("#", "##")
        # The explicit shell avoids each user's default shell syntax. Quoting
        # also keeps standalone semicolons out of tmux's command parser.
        command = "exec " + shlex.join(argv)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.home, prefix="tmux-"
        ) as config:
            config.write(_SERVER_CONFIG)
            config.flush()
            result = self._run(
                "-f", config.name, "new-session", "-dP", "-F", "#{pane_id}",
                "-s", name, "-n", "agent", "-c", cwd, "--", "/bin/sh", "-c", command,
            )
        agent = self._created_pane(result)
        try:
            # set-option takes a pane target even for session options.
            self._run("set-option", "-t", agent, "@stagehands-agent-pane", agent)
            result = self._run(
                "new-window", "-dP", "-F", "#{pane_id}", "-t", f"={name}:",
                "-n", "shell", "-c", cwd,
            )
            shell = self._created_pane(result)
            self._run("set-option", "-t", shell, "@stagehands-shell-pane", shell)
        except OrchestrateError:
            self.stop(id)
            raise

    def snapshot(self, id: str) -> tuple[str, int | None]:
        pane = self._pane(id)
        if pane is None:
            return "stopped", None
        if pane.dead:
            return "exited", pane.exit_code
        return "running", None

    def stop(self, id: str) -> None:
        self._run("kill-session", "-t", f"={self._name(id)}", allow_missing=True)

    def capture(self, id: str, lines: int) -> str:
        if lines < 1:
            raise OrchestrateError("The number of lines must be at least one.")
        pane = self._require_pane(id)
        output = self._run("capture-pane", "-p", "-t", pane.target, "-S", f"-{lines}").stdout
        rows = output.rstrip("\n").split("\n")
        if pane.dead and rows[-1].startswith("Pane is dead ("):
            # tmux draws its exit notice at the bottom of the pane.
            notice = rows.pop()
            while rows and not rows[-1]:
                rows.pop()
            rows.append(notice)
        return "\n".join(rows[-lines:]) + ("\n" if rows[-1] else "")

    def send(self, id: str, text: str, enter: bool = True) -> None:
        pane = self._require_pane(id)
        if pane.dead:
            raise OrchestrateError("The agent has exited. Start the session first.")
        if text:
            buffer = f"stagehands-{uuid.uuid4().hex}"
            self._run("load-buffer", "-b", buffer, "-", input=text)
            try:
                self._run("paste-buffer", "-dpr", "-b", buffer, "-t", pane.target)
            except OrchestrateError:
                self._run("delete-buffer", "-b", buffer, allow_missing=True)
                raise
        if enter:
            self._run("send-keys", "-t", pane.target, "Enter")

    def attach(self, id: str, shell: bool = False) -> None:
        if not os.isatty(0) or not os.isatty(1):
            raise OrchestrateError("Attaching requires an interactive terminal.")
        pane = self._require_pane(id, shell=shell)
        if shell and pane.dead:
            self._run("respawn-pane", "-t", pane.target)

        env = os.environ.copy()
        current = env.get("TMUX", "").rsplit(",", 2)
        socket_path = self._run(
            "display-message", "-p", "-t", pane.target, "#{socket_path}"
        ).stdout.rstrip("\n")
        # The colon and dot tell tmux to use this specific pane and window.
        target = f"={self._name(id)}:{pane.window}.{pane.target}"
        if len(current) == 3 and current[0] == socket_path:
            self._run("switch-client", "-t", target)
            return
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        try:
            result = subprocess.run(
                [*self._tmux, "attach-session", "-t", target], env=env, check=False
            )
        except OSError as exc:
            raise OrchestrateError(f"Could not attach to tmux: {exc}") from exc
        if result.returncode:
            raise OrchestrateError(f"tmux attach exited with status {result.returncode}.")

    @staticmethod
    def _name(id: str) -> str:
        return f"stagehands-{id}"

    @staticmethod
    def _created_pane(result: subprocess.CompletedProcess[str]) -> str:
        pane = result.stdout.strip()
        if not (pane.startswith("%") and pane[1:].isdecimal()):
            raise OrchestrateError(result.stderr.strip() or "tmux did not create a terminal pane.")
        return pane

    def _require_pane(self, id: str, shell: bool = False) -> _Pane:
        pane = self._pane(id, shell=shell)
        if pane is None:
            raise OrchestrateError("The terminal is unavailable. Start the session first.")
        return pane

    def _pane(self, id: str, shell: bool = False) -> _Pane | None:
        result = self._run(
            "list-panes", "-s", "-t", f"={self._name(id)}:", "-F", _PANE_FORMAT,
            allow_missing=True,
        )
        for row in result.stdout.splitlines():
            target, window, agent_id, shell_id, dead, exit_status, exit_signal = row.split("\t")
            if target != (shell_id if shell else agent_id):
                continue
            exit_code = int(exit_status) if exit_status.isdecimal() else None
            if exit_signal.isdecimal():
                exit_code = 128 + int(exit_signal)
            elif exit_signal:
                signum = getattr(signal, "SIG" + exit_signal.removeprefix("SIG").upper(), None)
                if isinstance(signum, signal.Signals):
                    exit_code = 128 + signum
            return _Pane(target, window, dead == "1", exit_code)
        return None

    def _run(
        self, *args: str, input: str | None = None, allow_missing: bool = False
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                [*self._tmux, *args],
                input=input,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except FileNotFoundError as exc:
            raise OrchestrateError("tmux is required. Install it and make sure it is on PATH.") from exc
        except (OSError, ValueError) as exc:
            raise OrchestrateError(f"Could not run tmux: {exc}") from exc
        message = result.stderr.strip()
        missing = message.startswith(
            ("can't find session", "can't find window", "no buffer ", "no server running", "no sessions")
        ) or (
            message.startswith("error connecting to ")
            and message.endswith(("(No such file or directory)", "(Connection refused)"))
        )
        if result.returncode and not (allow_missing and missing):
            raise OrchestrateError(message or f"tmux exited with status {result.returncode}.")
        return result
