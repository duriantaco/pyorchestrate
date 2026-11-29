"""Client for the versioned local daemon protocol."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time
from typing import BinaryIO, Iterator
from uuid import uuid4

from .errors import OrchestrateError
from .runtime import private_directory, socket_path


PROTOCOL = 1
MAX_FRAME = 8 * 1024 * 1024
MAX_REQUEST = 2 * 1024 * 1024


class DaemonUnavailable(OrchestrateError):
    """The client could not connect to the daemon socket."""


class RequestFailed(OrchestrateError):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


def read_frame(stream: BinaryIO) -> dict | None:
    line = stream.readline(MAX_FRAME + 1)
    if not line:
        return None
    if len(line) > MAX_FRAME or not line.endswith(b"\n"):
        raise OrchestrateError("Invalid daemon response frame.")
    try:
        data = json.loads(line)
    except (UnicodeError, ValueError) as error:
        raise OrchestrateError("Invalid JSON from the daemon.") from error
    if not isinstance(data, dict) or data.get("v") != PROTOCOL:
        raise OrchestrateError("Unsupported daemon protocol version.")
    return data


class Client:
    def __init__(self, state: Path):
        self.state = state
        self.path = socket_path(state)

    def _connect(self) -> socket.socket:
        try:
            directory = self.path.parent.lstat()
            endpoint = self.path.lstat()
        except FileNotFoundError as error:
            raise DaemonUnavailable(f"No stagehands daemon socket at {self.path}.") from error
        if (
            not stat.S_ISDIR(directory.st_mode)
            or not stat.S_ISSOCK(endpoint.st_mode)
            or directory.st_uid != os.getuid()
            or endpoint.st_uid != os.getuid()
            or (directory.st_mode | endpoint.st_mode) & 0o077
        ):
            raise OrchestrateError(f"Refusing an untrusted stagehands socket at {self.path}.")
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(10)
        try:
            connection.connect(os.fspath(self.path))
        except OSError as error:
            connection.close()
            raise DaemonUnavailable(f"Cannot connect to stagehands at {self.path}: {error}") from error
        return connection

    @contextmanager
    def _request(
        self, op: str, args: dict, *, autostart: bool
    ) -> Iterator[tuple[object, BinaryIO]]:
        try:
            connection = self._connect()
        except DaemonUnavailable:
            if not autostart:
                raise
            self.start()
            connection = self._connect()
        with connection, connection.makefile("rb") as incoming:
            request_id = uuid4().hex
            frame = json.dumps({"v": PROTOCOL, "id": request_id, "op": op, "args": args})
            encoded = (frame + "\n").encode("utf-8")
            if len(encoded) > MAX_REQUEST:
                raise OrchestrateError("Request is too large.")
            connection.sendall(encoded)
            connection.settimeout(90)
            response = read_frame(incoming)
            if response is None or response.get("id") != request_id:
                raise OrchestrateError("The daemon closed the request before acknowledging it.")
            if response.get("ok") is not True:
                error = response.get("error", {})
                raise RequestFailed(
                    error.get("message", "The daemon rejected the request."),
                    error.get("code", "request_failed"),
                )
            connection.settimeout(None)
            yield response.get("result"), incoming

    def call(self, op: str, args: dict | None = None, *, autostart: bool = True):
        with self._request(op, args or {}, autostart=autostart) as (result, _):
            return result

    def watch(self, args: dict) -> Iterator[dict]:
        with self._request("watch", args, autostart=True) as (_, incoming):
            while event := read_frame(incoming):
                if "seq" not in event:
                    raise OrchestrateError("Invalid event from daemon.")
                yield event
            if args.get("follow"):
                raise OrchestrateError("The event stream closed. Reconnect using the last event cursor.")

    def stop(self) -> dict:
        try:
            result = self.call("daemon.stop", autostart=False)
        except DaemonUnavailable:
            return {"state": "stopped"}
        lock_path = self.state / "daemon.lock"
        try:
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            return result
        with os.fdopen(lock_fd, "rb") as lock:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(0.05)
                else:
                    return {"state": "stopped"}
        raise OrchestrateError("The daemon is still releasing provider processes. Check daemon status.")

    def start(self) -> dict:
        try:
            return self.call("daemon.status", autostart=False)
        except DaemonUnavailable:
            pass
        private_directory(self.state)
        private_directory(self.path.parent)
        log_path = self.state / "daemon.log"
        log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(log_fd, "ab") as log:
            env = dict(os.environ, STAGEHANDS_HOME=os.fspath(self.state))
            for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
                if env.get(key):
                    env[key] = str(Path(env[key]).expanduser().resolve())
            process = subprocess.Popen(
                [sys.executable, "-m", "stagehands.daemon"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                cwd=Path(__file__).resolve().parents[1], env=env, start_new_session=True,
            )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                return self.call("daemon.status", autostart=False)
            except DaemonUnavailable:
                if process.poll() not in (None, 0):
                    break
                time.sleep(0.05)
        with log_path.open("rb") as log:
            log.seek(max(0, log_path.stat().st_size - 4096))
            lines = log.read().decode("utf-8", errors="replace").splitlines()
        detail = lines[-1] if lines else f"See {log_path}"
        raise DaemonUnavailable(f"Could not start stagehands. {detail}")
