"""Route Claude's MCP permission prompts to the active turn's operator."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import os
from pathlib import Path
from secrets import compare_digest, token_hex
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .. import VERSION
from ..errors import OrchestrateError


PERMISSION_METHOD = "claude/permission/request"
_SERVER = "stagehands"
_TOOL = "permission_prompt"
_SOCKET_ENV = "STAGEHANDS_CLAUDE_PERMISSION_SOCKET"
_TOKEN_ENV = "STAGEHANDS_CLAUDE_PERMISSION_TOKEN"
_MAX_FRAME = 1024 * 1024
_MCP_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
_TOOL_SCHEMA = {
    "name": _TOOL,
    "description": "Ask the operator to decide an outstanding Claude Code permission prompt.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "tool_name": {"type": "string"},
            "input": {"type": "object"},
            "tool_use_id": {"type": "string"},
        },
        "required": ["tool_name", "input"],
    },
}


def _frame(payload: dict) -> bytes:
    return (json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode()


def _valid_prompt(prompt: object) -> bool:
    return (
        isinstance(prompt, dict)
        and isinstance(prompt.get("tool_name"), str)
        and bool(prompt["tool_name"])
        and isinstance(prompt.get("input"), dict)
        and ("tool_use_id" not in prompt or (
            isinstance(prompt["tool_use_id"], str) and bool(prompt["tool_use_id"])
        ))
    )


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass


class PermissionBridge:
    """Own the private permission socket for exactly one Claude turn."""

    def __init__(self, on_request: Callable[[str, str, dict], Awaitable[dict]]):
        self._on_request = on_request
        self._directory = None
        self._server = None
        self._clients: set[asyncio.Task] = set()
        self._token = token_hex(32)
        self._closing = False
        self.argv: tuple[str, ...] = ()

    async def __aenter__(self) -> PermissionBridge:
        self._closing = False
        self._directory = TemporaryDirectory(prefix="stagehands-claude-", dir="/tmp")
        directory = Path(self._directory.name)
        path = directory / "permission.sock"
        config = directory / "mcp.json"
        try:
            self._server = await asyncio.start_unix_server(
                self._connected, path=path, start_serving=False, limit=_MAX_FRAME,
            )
            path.chmod(0o600)
            fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"mcpServers": {_SERVER: {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": ["-P", "-m", "stagehands.providers.claude_permissions"],
                    "env": {_SOCKET_ENV: str(path), _TOKEN_ENV: self._token},
                }}}, file)
            await self._server.start_serving()
        except BaseException as error:
            await self.__aexit__(None, None, None)
            if isinstance(error, OSError):
                raise OrchestrateError(f"Cannot start the Claude permission bridge: {error}") from error
            raise
        self.argv = ("--mcp-config", str(config), "--permission-prompt-tool", f"mcp__{_SERVER}__{_TOOL}")
        return self

    async def __aexit__(self, *_exception) -> None:
        self._closing = True
        if self._server is not None:
            self._server.close()
        clients = tuple(self._clients)
        for client in clients:
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None
        self.argv = ()

    def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing:
            writer.close()
            return
        task = asyncio.create_task(self._receive(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)

    async def _decision(self, prompt: dict) -> bool:
        wire_id = prompt.get("tool_use_id") or uuid4().hex
        result = await self._on_request(wire_id, PERMISSION_METHOD, prompt)
        return isinstance(result, dict) and result.get("decision") == "accept"

    async def _receive(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        pending = ()
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), timeout=10))
            if not isinstance(request, dict):
                return
            received = request.get("token")
            prompt = request.get("prompt")
            if (
                not isinstance(received, str)
                or not received.isascii()
                or not compare_digest(received, self._token)
                or not _valid_prompt(prompt)
            ):
                return
            approval = asyncio.create_task(self._decision(prompt))
            disconnect = asyncio.create_task(reader.read(1))
            pending = (approval, disconnect)
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                return
            try:
                approved = approval.result()
            except Exception:
                approved = False
            writer.write(_frame({"approved": approved}))
            await writer.drain()
        except (TimeoutError, ValueError, OSError):
            pass
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await _close(writer)


async def _ask_operator(prompt: dict) -> bool:
    path, token = os.environ.get(_SOCKET_ENV), os.environ.get(_TOKEN_ENV)
    if not path or not token or not _valid_prompt(prompt):
        return False
    request = _frame({"token": token, "prompt": prompt})
    if len(request) > _MAX_FRAME:
        return False
    try:
        reader, writer = await asyncio.open_unix_connection(path, limit=_MAX_FRAME)
        try:
            writer.write(request)
            await writer.drain()
            result = json.loads(await reader.readline())
            return isinstance(result, dict) and result.get("approved") is True
        finally:
            await _close(writer)
    except (ValueError, OSError):
        return False


def _send(request_id: int | str | None, **fields) -> None:
    sys.stdout.buffer.write(_frame({"jsonrpc": "2.0", "id": request_id, **fields}))
    sys.stdout.buffer.flush()


async def _call(request_id: int | str, arguments: dict) -> None:
    if await _ask_operator(arguments):
        decision = {"behavior": "allow"}
    else:
        decision = {"behavior": "deny", "message": "Permission was not granted by the operator."}
    # Claude requires one text content block containing JSON and no structuredContent.
    _send(request_id, result={"content": [{"type": "text", "text": json.dumps(decision)}]})


async def _stdio() -> None:
    reader = asyncio.StreamReader(limit=_MAX_FRAME)
    pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer,
    )
    calls: dict[int | str, asyncio.Task] = {}
    try:
        while line := await reader.readline():
            try:
                request = json.loads(line)
            except ValueError:
                _send(None, error={"code": -32700, "message": "Invalid JSON"})
                continue
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                _send(None, error={"code": -32600, "message": "Invalid request"})
                continue
            method, request_id = request.get("method"), request.get("id")
            params = request.get("params", {})
            if request_id is None:
                if method == "notifications/cancelled" and isinstance(params, dict):
                    cancelled = params.get("requestId")
                    if type(cancelled) in (str, int) and cancelled in calls:
                        calls[cancelled].cancel()
                continue
            if type(request_id) not in (str, int) or not isinstance(params, dict):
                _send(None, error={"code": -32600, "message": "Invalid request"})
                continue
            if method == "initialize":
                version = params.get("protocolVersion")
                if not isinstance(version, str) or version not in _MCP_VERSIONS:
                    version = "2025-11-25"
                _send(request_id, result={
                    "protocolVersion": version, "capabilities": {"tools": {}},
                    "serverInfo": {"name": _SERVER, "version": VERSION},
                })
            elif method == "ping":
                _send(request_id, result={})
            elif method == "tools/list":
                _send(request_id, result={"tools": [_TOOL_SCHEMA]})
            elif method == "tools/call":
                if params.get("name") != _TOOL or request_id in calls:
                    _send(request_id, error={"code": -32602, "message": "Invalid permission tool call"})
                    continue
                task = asyncio.create_task(_call(request_id, params.get("arguments")))
                calls[request_id] = task
                task.add_done_callback(lambda task, key=request_id: _call_done(calls, key, task))
            else:
                _send(request_id, error={"code": -32601, "message": "Unknown method"})
    except (OSError, ValueError):
        pass
    finally:
        active = tuple(calls.values())
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        pipe.close()


def _call_done(calls: dict, request_id: int | str, task: asyncio.Task) -> None:
    calls.pop(request_id, None)
    if not task.cancelled():
        task.exception()


if __name__ == "__main__":
    asyncio.run(_stdio())
