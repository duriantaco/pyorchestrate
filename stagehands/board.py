"""Show named agent terminals together in a tiled tmux overview."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from uuid import uuid4

from .errors import OrchestrateError
from .tmux import Tmux


def show_board(home: Path, sessions: list[dict]) -> None:
    if not sessions:
        raise OrchestrateError("Create a session before opening the board.")
    if not os.isatty(0) or not os.isatty(1):
        raise OrchestrateError("The board requires an interactive terminal.")
    tmux = Tmux(home)
    tmux.check()
    prefix = ["tmux", "-L", f"{tmux.socket_name}-board"]
    name = f"board-{uuid4().hex}"
    project = Path(__file__).resolve().parent.parent
    directory = str(project).replace("#", "##")
    size = os.get_terminal_size()
    popup = shlex.join(
        ("env", f"STAGEHANDS_HOME={home}", sys.executable, "-m", "stagehands.prototype", "attach")
    ).replace("#", "##") + " '#{@stagehands-board-agent}'"

    def run(*args: str) -> str:
        result = subprocess.run([*prefix, *args], capture_output=True, text=True)
        if result.returncode or result.stderr.strip():
            raise OrchestrateError(result.stderr.strip() or "Could not update the tmux board.")
        return result.stdout.strip()

    try:
        for index, session in enumerate(sessions):
            task = (session["task"] or "").splitlines()
            heading = " · ".join(filter(None, (session["role"], task[0] if task else "")))
            heading = "".join(character for character in heading[:240] if character.isprintable())
            command = "exec " + shlex.join(
                (sys.executable, "-m", "stagehands.board", str(home), session["id"], heading)
            )
            process = ("-c", directory, "--", "/bin/sh", "-c", command)
            if index == 0:
                pane = run(
                    "-f", os.devnull, "new-session", "-dP", "-F", "#{pane_id}",
                    "-s", name, "-n", "agents", "-x", str(size.columns),
                    "-y", str(max(1, size.lines - 1)), *process,
                )
                if not pane.startswith("%"):
                    raise OrchestrateError("tmux did not create the board.")
                run("set-option", "-w", "-t", pane, "pane-border-status", "top")
                run("set-option", "-w", "-t", pane, "pane-border-format", " #{pane_title} ")
                run("set-option", "-t", pane, "status-left", " Agents ")
                run("set-option", "-t", pane, "status-right", " C-b Enter open  C-b d close ")
                run(
                    "bind-key", "-T", "prefix", "Enter", "display-popup",
                    "-E", "-w", "95%", "-h", "95%", "-d", directory, popup,
                )
            else:
                pane = run("split-window", "-dP", "-F", "#{pane_id}", "-t", pane, *process)
                run("select-layout", "-t", f"={name}:", "tiled")
            run("select-pane", "-t", pane, "-T", f"{session['name']} · {session['agent']}")
            run("set-option", "-p", "-t", pane, "@stagehands-board-agent", session["id"])
        env = os.environ.copy()
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        result = subprocess.run([*prefix, "attach-session", "-t", f"={name}"], env=env)
        if result.returncode:
            raise OrchestrateError(f"tmux board exited with status {result.returncode}.")
    finally:
        subprocess.run([*prefix, "kill-session", "-t", f"={name}"], capture_output=True)


def preview(home: Path, session_id: str, heading: str) -> None:
    tmux = Tmux(home)
    previous = None
    while True:
        size = shutil.get_terminal_size()
        try:
            output = tmux.capture(session_id, max(1, size.lines - 1 - bool(heading)))
        except OrchestrateError:
            output = "Terminal unavailable."
        lines = output.splitlines()
        if heading:
            lines.insert(0, heading)
        rows = [row[: max(1, size.columns - 1)] for row in lines]
        screen = (size, "\n".join(rows))
        if screen != previous:
            sys.stdout.write("\x1b[2J\x1b[H" + screen[1])
            sys.stdout.flush()
            previous = screen
        time.sleep(0.5)


if __name__ == "__main__":
    try:
        preview(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
    except KeyboardInterrupt:
        pass
