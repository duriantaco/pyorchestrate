"""Codex app-server over a private stdio JSON-RPC connection."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
import json
import logging
import os
from pathlib import Path
from uuid import UUID

from .. import VERSION
from ..errors import HistoryUnavailable, OrchestrateError

NoticeHandler = Callable[[str, dict], Awaitable[None]]
RequestHandler = Callable[[int | str, str, dict], Awaitable[dict]]
_LOG = logging.getLogger(__name__)
_RPC_TIMEOUT = 45
_MAX_FRAME_BYTES = 16 * 1024 * 1024
_HANDOFF_TOOL = {
    "type": "function",
    "name": "stagehands_handoff",
    "description": "Send a result to an explicitly linked role in the current stagehands task.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "target": {"type": "string", "description": "The recipient as TASK/ROLE."},
            "message": {"type": "string", "description": "The result or work to hand over."},
            "request_id": {"type": "string", "description": "Optional idempotency key."},
            "evidence": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Source repo alias for files or diff. Defaults to the primary repo."},
                    "diff": {"type": "boolean", "description": "Include the source worktree diff."},
                    "files": {"type": "array", "items": {"type": "string"}, "description": "Source-relative files."},
                    "test_result": {"type": "string"},
                    "ci_url": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        "required": ["target", "message"],
        "additionalProperties": False,
    },
}
_SPAWN_SUBAGENT_TOOL = {
    "type": "function",
    "name": "stagehands_spawn_subagent",
    "description": "Spawn a collaborating subagent role in the current task, auto-link it, and start it.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Short role name for the subagent (e.g. 'researcher', 'tester')."},
            "prompt": {"type": "string", "description": "Task instructions for the subagent."},
            "provider": {"type": "string", "enum": ["codex", "claude", "gemini"], "description": "Optional provider override."},
            "model": {"type": "string", "description": "Optional model override."},
            "checkout": {"type": "string", "enum": ["new", "shared_read"], "description": "Isolated worktree ('new') or read-only view of your checkout ('shared_read')."},
            "handoff_to": {"type": "string", "description": "Role or TASK/ROLE the subagent should pass results to (defaults to you)."},
            "wake": {"type": "string", "enum": ["on-handoff", "manual"], "description": "Whether the subagent's handoff wakes its recipient automatically."},
        },
        "required": ["name", "prompt"],
        "additionalProperties": False,
    },
}
_TEAM_STATUS_TOOL = {
    "type": "function",
    "name": "stagehands_team_status",
    "description": "Inspect the roles, states, and active handoff routes in the current stagehands task.",
    "inputSchema": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
}
_COLLAB_TOOLS = [_HANDOFF_TOOL, _SPAWN_SUBAGENT_TOOL, _TEAM_STATUS_TOOL]


class CodexRPCError(OrchestrateError):
    def __init__(self, method: str, error: dict):
        self.code = error.get("code")
        self.detail = str(error.get("message", "Unspecified provider error"))
        super().__init__(f"Codex {method}: {self.detail}")


def native_argv(
    cwd: Path, profile: str | None, native_id: str, *, access: str = "write", model: str | None = None
) -> list[str]:
    try:
        UUID(native_id)
    except ValueError as error:
        raise OrchestrateError(f"The saved Codex conversation ID is invalid: {native_id}") from error
    args = ["codex", "resume", "--cd", str(cwd)]
    if profile:
        args.extend(("--profile", profile))
    if model:
        args.extend(("--model", model))
    if access == "read":
        args.extend(("--sandbox", "read-only", "--ask-for-approval", "never"))
    return [*args, "--", native_id]


def config_directory() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


class Codex:
    def __init__(
        self,
        cwd: Path,
        profile: str | None,
        on_notice: NoticeHandler,
        on_request: RequestHandler,
        *,
        access: str = "write",
        config_dir: Path | None = None,
        allow_handoff: bool = False,
        model: str | None = None,
    ):
        self.cwd = cwd.resolve(strict=True)
        self.profile = profile
        self.on_notice = on_notice
        self.on_request = on_request
        self.access = access
        self.config_dir = config_dir
        self.allow_handoff = allow_handoff
        self.model = model
        self.resolved_model: str | None = None
        self._native_id: str | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._read_task: asyncio.Task | None = None
        self._notice_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._closing = False
        self._pending: dict[int, asyncio.Future] = {}
        self._incoming: dict[int | str, asyncio.Task] = {}
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._notices: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=4)

    @property
    def alive(self) -> bool:
        return (
            self._process is not None
            and self._process.returncode is None
            and self._read_task is not None
            and not self._read_task.done()
            and not self._closing
        )

    async def open(self) -> None:
        if self._process is not None:
            raise OrchestrateError("A Codex app-server process has already been opened.")
        args = ["codex"]
        if self.profile:
            args.extend(("--profile", self.profile))
        args.extend(("app-server", "--listen", "stdio://"))
        env = dict(os.environ, CODEX_HOME=str(self.config_dir)) if self.config_dir is not None else None
        try:
            self._process = await asyncio.create_subprocess_exec(
                *args,
                cwd=self.cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=_MAX_FRAME_BYTES,
            )
        except FileNotFoundError as error:
            raise OrchestrateError("Codex is required. Install the codex CLI and add it to PATH.") from error
        except OSError as error:
            raise OrchestrateError(f"Unable to start Codex app-server in {self.cwd}: {error}") from error

        self._read_task = asyncio.create_task(self._read_stdout())
        self._notice_task = asyncio.create_task(self._deliver_notices())
        self._stderr_task = asyncio.create_task(self._read_stderr())
        try:
            initialize = {"clientInfo": {"name": "stagehands", "version": VERSION}}
            if self.allow_handoff:
                initialize["capabilities"] = {"experimentalApi": True}
            await self._rpc("initialize", initialize)
            await self._write({"method": "initialized"})
        except OrchestrateError as error:
            await self.close()
            if self.profile and "--profile only applies" in str(error):
                raise OrchestrateError(
                    f"Codex app-server cannot use the saved profile {self.profile!r} "
                    "with this installed version. The native Codex CLI supports this profile."
                ) from error
            raise
        except BaseException:
            await self.close()
            raise

    async def start(self, _label: str) -> str:
        params = {"cwd": str(self.cwd), "ephemeral": False, **self._access_params()}
        if self.model:
            params["model"] = self.model
        if self.allow_handoff:
            params["dynamicTools"] = list(_COLLAB_TOOLS)
        result = await self._rpc("thread/start", params)
        thread = self._check_thread(result)
        self._check_access(result)
        self._native_id = thread["id"]
        self._record_model(result)
        return self._native_id

    async def name(self, native_id: str, label: str) -> None:
        await self._rpc("thread/name/set", {"threadId": native_id, "name": label})

    async def read(self, native_id: str) -> dict:
        result = await self._history_rpc("thread/read", {"threadId": native_id}, native_id)
        return self._check_thread(result, native_id)

    async def resume(self, native_id: str) -> str:
        # Check the saved checkout before passing cwd to resume. The cwd field
        # on resume can override the working directory of an existing thread.
        await self.read(native_id)
        # Codex records dynamic tools in the rollout on thread/start. The
        # installed app-server schema does not add new tools on thread/resume.
        result = await self._history_rpc(
            "thread/resume",
            {
                "threadId": native_id,
                "cwd": str(self.cwd),
                "excludeTurns": True,
                **self._access_params(),
                **({"model": self.model} if self.model else {}),
            },
            native_id,
        )
        thread = self._check_thread(result, native_id)
        self._check_access(result)
        self._native_id = thread["id"]
        self._record_model(result)
        return self._native_id

    async def turn(self, native_id: str, prompt: str) -> str:
        selected = self.model
        params = {"threadId": native_id, "input": [{"type": "text", "text": prompt}]}
        if selected:
            params["model"] = selected
        result = await self._rpc("turn/start", params)
        turn = result.get("turn")
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]:
            raise OrchestrateError("Codex accepted a turn without returning its ID.")
        if selected:
            self.resolved_model = selected
        return turn["id"]

    def _record_model(self, result: dict) -> None:
        model = result.get("model")
        if isinstance(model, str) and model:
            self.resolved_model = model

    async def interrupt(self, native_id: str, turn_id: str) -> None:
        await self._rpc("turn/interrupt", {"threadId": native_id, "turnId": turn_id})

    async def close(self) -> None:
        process = self._process
        if process is None or self._closing:
            return
        self._closing = True
        if process.stdin is not None:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except asyncio.TimeoutError:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        except asyncio.CancelledError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            raise
        finally:
            tasks = (*self._incoming.values(), self._read_task, self._notice_task, self._stderr_task)
            current = asyncio.current_task()
            workers = [task for task in tasks if task is not None and task is not current]
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            self._fail_pending(OrchestrateError("Codex app-server was closed."))

    def _access_params(self) -> dict:
        if self.access == "read":
            return {"sandbox": "read-only", "approvalPolicy": "never"}
        return {}

    def _check_access(self, result: dict) -> None:
        if self.access != "read":
            return
        sandbox = result.get("sandbox")
        if not isinstance(sandbox, dict) or sandbox.get("type") != "readOnly" or result.get(
            "approvalPolicy"
        ) != "never":
            raise OrchestrateError("Codex did not confirm the requested read-only sandbox and approval policy.")

    def _check_thread(self, result: dict, native_id: str | None = None) -> dict:
        thread = result.get("thread")
        if not isinstance(thread, dict) or not isinstance(thread.get("id"), str) or not thread["id"]:
            raise OrchestrateError("Codex did not return a conversation ID.")
        if native_id is not None and thread["id"] != native_id:
            raise HistoryUnavailable(f"History unavailable: requested {native_id}, Codex returned {thread['id']}.")
        if thread.get("ephemeral"):
            raise OrchestrateError(f"Codex returned an ephemeral conversation: {thread['id']}.")
        cwd_value = thread.get("cwd")
        if not isinstance(cwd_value, str) or Path(cwd_value).resolve() != self.cwd:
            raise HistoryUnavailable(
                f"History unavailable: Codex conversation {thread['id']} belongs to "
                f"{cwd_value or 'an unspecified directory'}, expected {self.cwd}."
            )
        return thread

    async def _history_rpc(self, method: str, args: dict, native_id: str) -> dict:
        try:
            return await self._rpc(method, args)
        except CodexRPCError as error:
            unavailable = (
                "not found", "no rollout", "not materialized", "does not exist",
                "unknown thread", "thread not loaded:", "no thread found",
                "unable to locate", "cannot find",
            )
            if error.code != -32601 and any(message in error.detail.lower() for message in unavailable):
                profile = self.profile or "default"
                raise HistoryUnavailable(
                    f"History unavailable: Codex conversation {native_id} in {self.cwd} "
                    f"(profile {profile}). {error.detail}"
                ) from error
            raise

    async def _rpc(self, method: str, params: dict) -> dict:
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write({"method": method, "id": request_id, "params": params})
            reply = await asyncio.wait_for(future, _RPC_TIMEOUT)
        except asyncio.TimeoutError as error:
            raise OrchestrateError(f"Codex did not acknowledge {method} within {_RPC_TIMEOUT} seconds.") from error
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
        if isinstance(reply.get("error"), dict):
            raise CodexRPCError(method, reply["error"])
        result = reply.get("result")
        if not isinstance(result, dict):
            raise OrchestrateError(f"Codex returned an invalid {method} result.")
        return result

    async def _write(self, message: dict) -> None:
        process = self._process
        if not self.alive or process is None or process.stdin is None:
            raise OrchestrateError("Codex app-server is disconnected.")
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        async with self._write_lock:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except OSError as error:
                raise OrchestrateError("Codex app-server disconnected during a request.") from error

    async def _read_stdout(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        problem = "Codex app-server closed its output."
        try:
            while line := await process.stdout.readline():
                try:
                    frame = json.loads(line)
                    if not isinstance(frame, dict):
                        raise ValueError("frame is not an object")
                    self._route(frame)
                except (UnicodeError, ValueError) as error:
                    problem = f"Codex app-server emitted an invalid JSON-RPC frame: {error}"
                    break
        except (OSError, ValueError) as error:
            problem = f"Could not read Codex app-server output: {error}"
        finally:
            if self._stderr_tail:
                problem += f" {self._stderr_tail[-1]}"
            self._fail_pending(OrchestrateError(problem))
            if not self._closing:
                for task in self._incoming.values():
                    task.cancel()
                self._notices.put_nowait(
                    ("provider/exited", {"message": problem, "returncode": process.returncode})
                )

    def _route(self, frame: dict) -> None:
        method = frame.get("method")
        request_id = frame.get("id")
        if isinstance(method, str):
            params = frame.get("params", {})
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise ValueError(f"invalid params for {method}")
            if request_id is None:
                if method == "serverRequest/resolved":
                    resolved_id = params.get("requestId")
                    if isinstance(resolved_id, (str, int)) and resolved_id in self._incoming:
                        self._incoming[resolved_id].cancel()
                self._notices.put_nowait((method, params))
            elif isinstance(request_id, (int, str)) and request_id not in self._incoming:
                task = asyncio.create_task(self._answer(request_id, method, params))
                self._incoming[request_id] = task
            else:
                raise ValueError("invalid or repeated server request ID")
        elif isinstance(request_id, int):
            future = self._pending.get(request_id)
            if future is not None and not future.done():
                future.set_result(frame)
        else:
            raise ValueError("unknown frame type")

    async def _answer(self, request_id: int | str, method: str, params: dict) -> None:
        try:
            try:
                if method == "item/tool/call":
                    result = await self._dynamic_tool(request_id, params)
                else:
                    result = await self.on_request(request_id, method, params)
                reply = {"id": request_id, "result": result}
            except OrchestrateError as error:
                reply = {"id": request_id, "error": {"code": -32000, "message": str(error)}}
            except Exception:
                _LOG.exception("Error handling Codex server request %s", method)
                reply = {
                    "id": request_id,
                    "error": {"code": -32603, "message": "Could not handle the provider request."},
                }
            await self._write(reply)
        except OrchestrateError:
            _LOG.debug("Codex disconnected before a server request could be answered.")
        finally:
            self._incoming.pop(request_id, None)

    async def _dynamic_tool(self, request_id: int | str, params: dict) -> dict:
        try:
            if not self.allow_handoff:
                raise OrchestrateError("Agent collaboration tools are disabled for this conversation.")
            if params.get("namespace") is not None:
                raise OrchestrateError("The requested dynamic tool is unavailable.")
            if self._native_id is None or params.get("threadId") != self._native_id:
                raise OrchestrateError("The dynamic tool call does not match the managed Codex conversation.")
            tool_name = params.get("tool")
            args = params.get("arguments")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise OrchestrateError("Tool arguments must be an object.")
            if tool_name == _HANDOFF_TOOL["name"]:
                if args.keys() - _HANDOFF_TOOL["inputSchema"]["properties"].keys():
                    raise OrchestrateError("Handoff arguments must match the tool schema.")
                payload = dict(args)
                payload.setdefault("request_id", params.get("callId"))
                for key in ("target", "message", "request_id"):
                    if not isinstance(payload.get(key), str) or not payload[key].strip():
                        raise OrchestrateError(f"Handoff {key} must be nonempty text.")
                if "evidence" in payload and not isinstance(payload["evidence"], dict):
                    raise OrchestrateError("Handoff evidence must be an object.")
                result = await self.on_request(request_id, "stagehands/handoff", payload)
            elif tool_name == _SPAWN_SUBAGENT_TOOL["name"]:
                if args.keys() - _SPAWN_SUBAGENT_TOOL["inputSchema"]["properties"].keys():
                    raise OrchestrateError("Subagent arguments must match the tool schema.")
                result = await self.on_request(request_id, "stagehands/spawn_subagent", dict(args))
            elif tool_name == _TEAM_STATUS_TOOL["name"]:
                if args:
                    raise OrchestrateError("stagehands_team_status takes no arguments.")
                result = await self.on_request(request_id, "stagehands/team_status", {})
            else:
                raise OrchestrateError("The requested dynamic tool is unavailable.")
            text = json.dumps(result, ensure_ascii=True, separators=(",", ":"))
        except OrchestrateError as error:
            return {"success": False, "contentItems": [{"type": "inputText", "text": str(error)}]}
        return {"success": True, "contentItems": [{"type": "inputText", "text": text}]}

    async def _deliver_notices(self) -> None:
        while not self._closing:
            method, params = await self._notices.get()
            try:
                await self.on_notice(method, params)
            except Exception:
                _LOG.exception("Error handling Codex notification %s", method)
            if method == "provider/exited":
                await self.close()
                break

    async def _read_stderr(self) -> None:
        process = self._process
        assert process is not None and process.stderr is not None
        while data := await process.stderr.read(4096):
            for line in data.decode("utf-8", errors="replace").splitlines():
                if line.strip():
                    self._stderr_tail.append(line.strip()[:600])

    def _fail_pending(self, error: OrchestrateError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
