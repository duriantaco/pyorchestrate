"""Session operations shared by the CLI and future clients."""

from datetime import datetime, timezone
from pathlib import Path
import os
import re
import shutil
import subprocess
from uuid import uuid4

from .errors import OrchestrateError
from .state import Session, SessionStore
from .tmux import Tmux
from .workspace import prepare


AGENTS = ("codex", "claude", "opencode")
SESSION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}")


def state_home() -> Path:
    if directory := os.environ.get("STAGEHANDS_HOME"):
        return Path(directory).expanduser().resolve()
    default = Path.home() / ".local" / "state"
    return (Path(os.environ.get("XDG_STATE_HOME") or default) / "stagehands").resolve()


def resolve_command(path: Path, argv: tuple[str, ...]) -> tuple[str, ...]:
    executable = argv[0]
    if "/" in executable:
        executable = str(path / executable)
    search_path = os.pathsep.join(str(path / item) for item in os.get_exec_path())
    if resolved := shutil.which(executable, path=search_path):
        return (resolved, *argv[1:])
    raise OrchestrateError(f"Executable not found: {argv[0]}")


class SessionManager:
    def __init__(self, home: Path):
        home = home.expanduser().resolve()
        self.store = SessionStore(home)
        self.tmux = Tmux(home)

    def _find(self, reference: str) -> Session:
        for session in self.store.sessions():
            if reference in (session.name, session.id):
                return session
        raise OrchestrateError(f"Unknown session: {reference}")

    def _view(self, session: Session) -> dict:
        status, exit_code = self.tmux.snapshot(session.id)
        return {**session.metadata(), "status": status, "exit_code": exit_code}

    def new(
        self,
        name: str,
        repo: Path,
        *,
        in_place: bool = False,
        base: str | None = None,
        agent: str | None = None,
        command: tuple[str, ...] = (),
        prompt: str | None = None,
        context_files: tuple[str, ...] = (),
        task: str | None = None,
        role: str | None = None,
    ) -> dict:
        if not SESSION_NAME.fullmatch(name):
            raise OrchestrateError(
                "Use 1–48 letters, digits, hyphens or underscores for a session name. "
                "Start it with a letter or digit."
            )
        if agent is not None and (agent not in AGENTS or command):
            raise OrchestrateError("Choose one supported agent or a custom command.")
        if prompt is not None and agent is None:
            raise OrchestrateError("--prompt requires --agent.")
        argv = command or (agent or os.environ.get("SHELL") or "/bin/sh",)
        first_argv = argv
        if prompt is not None:
            first_argv = (*argv, f"--prompt={prompt}") if agent == "opencode" else (*argv, "--", prompt)
        with self.store.locked():
            if any(name in (session.name, session.id) for session in self.store.sessions()):
                raise OrchestrateError(f"Session already exists: {name}")
            session_id = str(uuid4())
            workspace = prepare(repo, self.store.home, session_id, name, base, in_place)
            self.tmux.check()
            if agent is not None:
                resolve_command(workspace.path, argv)
            session = Session(
                id=session_id,
                name=name,
                workspace=workspace,
                agent=agent or ("command" if command else "shell"),
                argv=argv,
                created_at=datetime.now(timezone.utc).isoformat(),
                task=task,
                role=role,
            )
            self.store.write(session)
            try:
                workspace.create()
                for filename in context_files:
                    candidate = (workspace.path / filename).resolve()
                    if not candidate.is_relative_to(workspace.path) or not candidate.is_file():
                        raise OrchestrateError(f"Context file unavailable in workspace: {filename}")
                executable = resolve_command(workspace.path, first_argv)
                self.tmux.launch(session.id, workspace.path, executable)
            except (OrchestrateError, OSError, KeyboardInterrupt) as error:
                try:
                    self.tmux.stop(session.id)
                    workspace.remove()
                    self.store.delete(session)
                except (OrchestrateError, OSError) as cleanup_error:
                    raise OrchestrateError(
                        f"Could not create session {name}. {error}\n"
                        f"Cleanup failed. {cleanup_error}\n"
                        f"Session record kept. Run 'stagehands remove {name}' after fixing the error."
                    ) from error
                raise
            return self._view(session)

    def list(self, references: list[str] | None = None) -> list[dict]:
        with self.store.locked():
            sessions = self.store.sessions()
            if references:
                by_reference = {session.id: session for session in sessions}
                by_reference.update({session.name: session for session in sessions})
                try:
                    sessions = list(dict.fromkeys(by_reference[key] for key in references))
                except KeyError as error:
                    raise OrchestrateError(f"Unknown session: {error.args[0]}") from error
            return [self._view(session) for session in sessions]

    def status(self, reference: str) -> dict:
        with self.store.locked():
            return self._view(self._find(reference))

    def start(self, reference: str) -> dict:
        with self.store.locked():
            session = self._find(reference)
            state, _ = self.tmux.snapshot(session.id)
            if state == "running":
                raise OrchestrateError(f"Session is already running: {session.name}")
            session.workspace.validate()
            argv = resolve_command(session.workspace.path, session.argv)
            self.tmux.stop(session.id)
            self.tmux.launch(session.id, session.workspace.path, argv)
            return self._view(session)

    def stop(self, reference: str) -> dict:
        with self.store.locked():
            session = self._find(reference)
            self.tmux.stop(session.id)
            return self._view(session)

    def remove(self, reference: str) -> None:
        with self.store.locked():
            session = self._find(reference)
            session.workspace.check_removable()
            self.tmux.stop(session.id)
            session.workspace.remove()
            self.store.delete(session)

    def gate(self, reference: str, base: str | None = None) -> int:
        with self.store.locked():
            workspace = self._find(reference).workspace
            workspace.validate()
        skylos = shutil.which("skylos")
        if skylos is None:
            raise OrchestrateError("Skylos is required for this command. Install it and add it to PATH.")
        args = ["--danger", "--secrets", "--quality", "--ai-defects", "--gate", "--no-upload"]
        revision = base if base is not None else workspace.base
        if revision:
            args.extend([f"--diff={revision}"])
        return subprocess.run([skylos, ".", *args], cwd=workspace.path).returncode

    def capture(self, reference: str, lines: int) -> str:
        with self.store.locked():
            return self.tmux.capture(self._find(reference).id, lines)

    def send(self, reference: str, message: str, *, enter: bool = True) -> None:
        with self.store.locked():
            self.tmux.send(self._find(reference).id, message, enter=enter)

    def attach(self, reference: str, *, shell: bool = False) -> None:
        with self.store.locked():
            session = self._find(reference)
        self.tmux.attach(session.id, shell=shell)
