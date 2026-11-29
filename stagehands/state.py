"""Persist session identities independently of the tmux server."""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import fcntl
import json
import os
import tempfile
from typing import Iterator

from .errors import OrchestrateError
from .workspace import Workspace


@dataclass(frozen=True)
class Session:
    id: str
    name: str
    workspace: Workspace
    agent: str
    argv: tuple[str, ...]
    created_at: str
    task: str | None = None
    role: str | None = None

    def metadata(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "repo": str(self.workspace.repo),
            "path": str(self.workspace.path),
            "branch": self.workspace.branch,
            "base": self.workspace.base,
            "agent": self.agent,
            "created_at": self.created_at,
            "task": self.task,
            "role": self.role,
        }

    @classmethod
    def from_record(cls, data: dict) -> "Session":
        return cls(
            id=data["id"],
            name=data["name"],
            workspace=Workspace(
                repo=Path(data["repo"]),
                path=Path(data["path"]),
                branch=data["branch"],
                base=data["base"],
            ),
            agent=data["agent"],
            argv=tuple(data["argv"]),
            created_at=data["created_at"],
            task=data.get("task"),
            role=data.get("role"),
        )


class SessionStore:
    def __init__(self, home: Path):
        self.home = home
        self.records = home / "sessions"

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.records.mkdir(mode=0o700, exist_ok=True)
        with (self.home / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def sessions(self) -> list[Session]:
        sessions = []
        for path in sorted(self.records.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data["id"] != path.stem:
                    raise ValueError("session ID does not match filename")
                sessions.append(Session.from_record(data))
            except (KeyError, TypeError, ValueError) as error:
                raise OrchestrateError(f"Invalid session record {path}: {error}") from error
        return sorted(sessions, key=lambda session: session.created_at)

    def write(self, session: Session) -> None:
        data = {**session.metadata(), "argv": session.argv}
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.records, delete=False
        ) as record:
            temporary = Path(record.name)
            try:
                json.dump(data, record, ensure_ascii=False)
                record.write("\n")
                record.flush()
                os.fsync(record.fileno())
                os.replace(temporary, self.records / f"{session.id}.json")
            finally:
                temporary.unlink(missing_ok=True)

    def delete(self, session: Session) -> None:
        (self.records / f"{session.id}.json").unlink()
