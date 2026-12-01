"""Resume Claude Code conversations by UUID via its headless CLI."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import shutil
from uuid import UUID, uuid4

from ..errors import HistoryUnavailable, OrchestrateError
from .claude_permissions import PermissionBridge, READ_ONLY_COLLAB_MCP_TOOLS
from .codex import NoticeHandler, RequestHandler


_LOG = logging.getLogger(__name__)
_READ_TOOLS = frozenset({"Read", "Glob", "Grep"})
_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
_MAX_FRAME = 16 * 1024 * 1024


def config_directory() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser().resolve()


def _require_uuid(native_id: str) -> None:
    try:
        parsed = UUID(native_id)
    except (ValueError, AttributeError, TypeError):
        raise OrchestrateError(f"The saved Claude Code conversation ID is invalid: {native_id}") from None
    if str(parsed) != native_id:
        raise OrchestrateError(f"The saved Claude Code conversation ID must be a canonical UUID: {native_id}")


def _require_profile(profile: str | None) -> None:
    if profile is not None:
        raise OrchestrateError(
            f"Claude Code cannot select the named profile {profile!r}. "
            "Use a Claude configuration directory through CLAUDE_CONFIG_DIR."
        )


def _read_flags(access: str, *, include_empty_mcp: bool = True) -> tuple[str, ...]:
    if access != "read":
        return ()
    base = (
        "--restricted", "--disable-slash-commands", "--tools", ",".join(sorted(_READ_TOOLS)),
        "--permission-mode", "dontAsk",
    )
    if not include_empty_mcp:
        return base
    return (*base, "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}')


def native_argv(
    cwd: Path, profile: str | None, native_id: str, *, access: str = "write", model: str | None = None,
) -> list[str]:
    _require_uuid(native_id)
    _require_profile(profile)
    args = ["claude", "--resume", native_id, *_read_flags(access)]
    if model:
        args.extend(("--model", model))
    return args


@dataclass
class _Output:
    initialized: bool = False
    result: dict | None = None
    streamed_text: list[str] = field(default_factory=list)
    assistant_text: list[str] = field(default_factory=list)
    tools: dict[str, dict] = field(default_factory=dict)

    def text(self) -> str:
        if self.streamed_text:
            return "".join(self.streamed_text)
        result = self.result or {}
        final = result.get("result")
        return final if isinstance(final, str) else "".join(self.assistant_text)

    def failure(self) -> str | None:
        if self.result is None:
            return None
        if self.result.get("subtype") == "success" and not self.result.get("is_error"):
            return None
        errors = self.result.get("errors")
        if isinstance(errors, list):
            details = "\n".join(error for error in errors if isinstance(error, str))
            if details:
                return details
        result = self.result.get("result")
        return result if isinstance(result, str) else str(self.result.get("subtype", "unknown error"))


def _preview(value: object, limit: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    snippet = "".join(character if character.isprintable() else " " for character in value[:limit]).strip()
    return snippet + "…" if snippet and len(value) > limit else snippet


def _tool_item(cwd: Path, block: dict) -> dict:
    name = block["name"]
    inputs = block.get("input")
    inputs = inputs if isinstance(inputs, dict) else {}
    item = {"id": block["id"], "type": "toolCall", "name": _preview(name, 80), "status": "inProgress"}
    if name == "Bash":
        item["type"] = "commandExecution"
        if command := _preview(inputs.get("command")) or _preview(inputs.get("description")):
            item["command"] = command
    elif name in _READ_TOOLS or name in _EDIT_TOOLS:
        path_value = inputs.get("file_path") or inputs.get("notebook_path") or inputs.get("path")
        path = ""
        if isinstance(path_value, str) and path_value:
            display_path = Path(path_value)
            if display_path.is_absolute():
                display_path = display_path.relative_to(cwd) if display_path.is_relative_to(cwd) else Path("…", display_path.name)
            path = _preview(str(display_path))
        if name in _EDIT_TOOLS:
            item.update(type="fileChange", changes=[{"path": path}] if path else [])
        elif path:
            item["path"] = path
    return item


def _tool_status(block: dict, metadata: dict) -> str:
    if metadata.get("interrupted") is True:
        return "interrupted"
    if metadata.get("backgroundTaskId") or metadata.get("detachedToolCall") is True:
        return "backgrounded"
    if block.get("is_error") is True:
        return "failed"
    return "completed"


class Claude:
    def __init__(
        self,
        cwd: Path,
        profile: str | None,
        on_notice: NoticeHandler,
        on_request: RequestHandler,
        *,
        access: str = "write",
        config_dir: Path | None = None,
        allow_reserved: bool = False,
        allow_handoff: bool = False,
        model: str | None = None,
    ):
        self.cwd = cwd.resolve(strict=True)
        self.profile = profile
        self.on_notice = on_notice
        self.on_request = on_request
        self.access = access
        self.config_dir = config_dir.resolve() if config_dir is not None else config_directory()
        self.model = model
        self.resolved_model: str | None = None
        self.read_only_toolset_verified = False
        self._allow_reserved = allow_reserved
        self.allow_handoff = allow_handoff
        self._opened = False
        self._native_id: str | None = None
        self._label: str | None = None
        self._turn_id: str | None = None
        self._task: asyncio.Task | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._interrupted = False

    @property
    def alive(self) -> bool:
        return self._opened

    async def open(self) -> None:
        if self._opened:
            raise OrchestrateError("A Claude Code conversation is already open.")
        _require_profile(self.profile)
        if shutil.which("claude") is None:
            raise OrchestrateError("Claude Code is required. Install the claude CLI and add it to PATH.")
        self._opened = True

    async def start(self, label: str) -> str:
        self._require_open()
        self._native_id = str(uuid4())
        self._allow_reserved = True
        self._label = label
        return self._native_id

    async def name(self, native_id: str, label: str) -> None:
        self._require_binding(native_id)
        self._label = label

    async def read(self, native_id: str) -> dict:
        self._require_open()
        transcript = await asyncio.to_thread(self._transcript, native_id)
        if transcript is None:
            raise self._missing(native_id)
        return {"id": native_id, "cwd": str(self.cwd), "path": str(transcript)}

    async def resume(self, native_id: str) -> str:
        self._require_open()
        transcript = await asyncio.to_thread(self._transcript, native_id)
        if transcript is None and not self._allow_reserved:
            raise self._missing(native_id)
        if transcript is not None:
            self._allow_reserved = False
        self._native_id = native_id
        return native_id

    async def turn(self, native_id: str, prompt: str) -> str:
        first = await asyncio.to_thread(self._transcript, native_id) is None
        self._require_binding(native_id)
        if self._task is not None and not self._task.done():
            raise OrchestrateError(f"Claude Code already has a turn in progress for {native_id}.")
        if first and not self._allow_reserved:
            raise self._missing(native_id)
        turn_id = str(uuid4())
        self._turn_id = turn_id
        self._interrupted = False
        self._task = asyncio.create_task(self._run_turn(native_id, turn_id, prompt, first, self.model))
        return turn_id

    async def interrupt(self, native_id: str, turn_id: str) -> None:
        self._require_binding(native_id)
        if self._turn_id != turn_id or self._task is None or self._task.done():
            raise OrchestrateError(f"No active Claude Code turn {turn_id}.")
        self._interrupted = True
        self._signal_turn()

    async def close(self) -> None:
        self._opened = False
        if self._task is None or self._task.done():
            return
        self._interrupted = True
        self._signal_turn()
        try:
            await asyncio.wait_for(asyncio.shield(self._task), 5)
        except TimeoutError:
            if self._process is not None and self._process.returncode is None:
                with suppress(ProcessLookupError):
                    self._process.kill()
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _require_open(self) -> None:
        if not self._opened:
            raise OrchestrateError("Claude Code is not open.")

    def _require_binding(self, native_id: str) -> None:
        self._require_open()
        if native_id != self._native_id:
            raise OrchestrateError(f"Claude Code is not bound to conversation {native_id}.")

    def _missing(self, native_id: str) -> HistoryUnavailable:
        return HistoryUnavailable(
            f"No Claude Code transcript for {native_id} was found in {self.config_dir / 'projects'}."
        )

    def _transcript(self, native_id: str) -> Path | None:
        _require_uuid(native_id)
        # Claude hashes the names of long project paths. Match the exact UUID
        # and validate the recorded cwd instead of reconstructing the hash.
        projects = self.config_dir / "projects"
        try:
            paths = list(projects.glob(f"*/{native_id}.jsonl"))
            if not paths:
                return None
            if len(paths) != 1 or paths[0].is_symlink() or paths[0].parent.is_symlink() or not paths[0].is_file():
                raise HistoryUnavailable(f"Claude Code transcript location is ambiguous for {native_id}.")
            path = paths[0]
            cwd = self._transcript_cwd(path, native_id)
        except OSError as error:
            raise HistoryUnavailable(f"Could not read Claude Code transcript for {native_id}: {error}") from error
        if cwd != self.cwd:
            raise HistoryUnavailable(
                f"Claude Code transcript {path} records checkout {cwd or '(unknown)'}. Expected {self.cwd}."
            )
        return path

    @staticmethod
    def _transcript_cwd(path: Path, native_id: str) -> Path | None:
        cwd = None
        with path.open("rb") as stream:
            while line := stream.readline(_MAX_FRAME + 1):
                if len(line) > _MAX_FRAME:
                    raise HistoryUnavailable(f"Claude Code transcript record exceeds the parser limit: {path}.")
                try:
                    frame = json.loads(line)
                except (UnicodeError, json.JSONDecodeError):
                    if not line.endswith(b"\n"):
                        break
                    raise HistoryUnavailable(f"Invalid JSON record in Claude Code transcript: {path}.") from None
                if not isinstance(frame, dict):
                    continue
                recorded_cwd = frame.get("cwd")
                if not isinstance(recorded_cwd, str) or not Path(recorded_cwd).is_absolute():
                    continue
                if frame.get("sessionId") != native_id:
                    continue
                if (cwd is None and frame.get("type") in ("user", "assistant")) or frame.get("type") == "relocated":
                    cwd = Path(recorded_cwd).resolve()
        return cwd

    @asynccontextmanager
    async def _permission_flags(self) -> AsyncIterator[tuple[str, ...]]:
        if self.access == "read":
            if self.allow_handoff:
                async with PermissionBridge(
                    self.on_request, allow_permissions=False, allow_handoff=True,
                ) as bridge:
                    yield (*_read_flags(self.access, include_empty_mcp=False), *bridge.argv, "--permission-prompts", "none")
            else:
                yield (*_read_flags(self.access), "--permission-prompts", "none")
        else:
            async with PermissionBridge(
                self.on_request, allow_permissions=True, allow_handoff=self.allow_handoff,
            ) as bridge:
                yield ("--permission-mode", "manual", *bridge.argv)

    async def _run_turn(
        self, native_id: str, turn_id: str, prompt: str, first: bool, model: str | None,
    ) -> None:
        status, error = "failed", None
        output = _Output()
        params = {"threadId": native_id, "turnId": turn_id}
        try:
            async with self._permission_flags() as permission_args:
                args = [
                    "claude", "-p", "--verbose", "--output-format", "stream-json",
                    "--include-partial-messages", "--session-id" if first else "--resume", native_id,
                    *permission_args,
                ]
                if self._label:
                    args.extend(("--name", self._label))
                if model:
                    args.extend(("--model", model))
                code, stderr = await self._collect(args, prompt, params, output)
                if self._interrupted or code in (143, -15, 130, -2):
                    status = "interrupted"
                elif code == 0 and output.initialized and output.result and not output.failure():
                    status = "completed"
                else:
                    error = output.failure() or stderr or f"Claude Code exited {code} without completing the turn."
        except (HistoryUnavailable, OrchestrateError, OSError, ValueError) as exc:
            error = str(exc)
            if self._interrupted:
                status = "interrupted"
        except Exception:
            _LOG.exception("Claude Code turn failed")
            error = "Unexpected error running the Claude Code turn."
        if output.initialized:
            await self.on_notice(
                "item/completed", {**params, "item": {"id": turn_id, "type": "agentMessage", "text": output.text()}},
            )
        result = {"id": turn_id, "status": status}
        if error and status == "failed":
            result["error"] = error
        await self.on_notice("turn/completed", {**params, "turn": result})

    async def _collect(
        self, args: list[str], prompt: str, params: dict, output: _Output,
    ) -> tuple[int, str]:
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(self.config_dir))
        if self._label and "/" in self._label:
            task_name, role_name = self._label.split("/", 1)
            env.update(STAGEHANDS_SELECTOR=self._label, STAGEHANDS_TASK=task_name, STAGEHANDS_ROLE=role_name)
        process = await asyncio.create_subprocess_exec(
            *args, cwd=self.cwd, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=_MAX_FRAME,
        )
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        self._process = process
        if self._interrupted:
            self._signal_turn()
        stderr = asyncio.create_task(self._stderr_tail(process.stderr))
        try:
            try:
                process.stdin.write(prompt.encode("utf-8"))
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()
            while line := await process.stdout.readline():
                try:
                    frame = json.loads(line)
                except (UnicodeError, json.JSONDecodeError) as error:
                    raise OrchestrateError("Claude Code emitted an invalid stream-json frame.") from error
                if not isinstance(frame, dict):
                    raise OrchestrateError("Claude Code emitted a non-object stream-json frame.")
                await self._consume(frame, params, output)
            code = await process.wait()
            return code, await stderr
        finally:
            if process.returncode is None:
                self._signal_turn()
                try:
                    await asyncio.wait_for(process.wait(), 4)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            stderr.cancel()
            await asyncio.gather(stderr, return_exceptions=True)
            self._process = None

    async def _consume(self, frame: dict, params: dict, output: _Output) -> None:
        kind, subtype = frame.get("type"), frame.get("subtype")
        native_id = params["threadId"]
        reported = frame.get("session_id")
        parent_id = frame.get("parent_tool_use_id")
        if parent_id is not None:
            if reported == native_id and output.initialized and kind in ("assistant", "user"):
                await self._consume_message(frame, params, output)
            return
        if reported is not None and reported != native_id:
            raise HistoryUnavailable(f"Claude Code opened {reported} while resuming exact conversation {native_id}.")
        if kind == "system" and subtype == "init":
            reported_cwd = frame.get("cwd")
            if reported != native_id or not isinstance(reported_cwd, str) or Path(reported_cwd).resolve() != self.cwd:
                raise HistoryUnavailable(
                    f"Claude Code did not confirm conversation {native_id} and checkout {self.cwd} at startup."
                )
            if self.access == "read":
                tools = frame.get("tools")
                allowed_tools = _READ_TOOLS | (READ_ONLY_COLLAB_MCP_TOOLS if self.allow_handoff else set())
                if not isinstance(tools, list) or any(
                    not isinstance(tool, str) or tool not in allowed_tools for tool in tools
                ):
                    raise OrchestrateError("Claude Code did not confirm the restricted read-only tool set.")
                self.read_only_toolset_verified = True
            if not output.initialized:
                output.initialized = True
                self._allow_reserved = False
                model = frame.get("model")
                self.resolved_model = model if isinstance(model, str) and model else None
                await self.on_notice("session/materialized", {**params, "cwd": str(self.cwd)})
                await self.on_notice("turn/started", {**params, "turn": {"id": params["turnId"]}})
            return
        if kind == "result":
            output.result = frame
            if output.initialized:
                await self.on_notice("turn/usage", {
                    **params, "usage": frame.get("usage"), "modelUsage": frame.get("modelUsage"),
                    "total_cost_usd": frame.get("total_cost_usd"),
                })
            return
        if kind == "rate_limit_event":
            await self.on_notice("account/rate_limit_event", frame)
            return
        if not output.initialized:
            return
        if kind == "stream_event":
            event = frame.get("event")
            delta = event.get("delta") if isinstance(event, dict) else None
            text = delta.get("text") if isinstance(delta, dict) and delta.get("type") == "text_delta" else None
            if isinstance(text, str) and text:
                output.streamed_text.append(text)
                await self.on_notice("item/agentMessage/delta", {**params, "itemId": params["turnId"], "delta": text})
        elif kind in ("assistant", "user"):
            await self._consume_message(frame, params, output)

    async def _consume_message(self, frame: dict, params: dict, output: _Output) -> None:
        kind = frame.get("type")
        message = frame.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return
        if kind == "assistant":
            parent_id = frame.get("parent_tool_use_id")
            if parent_id is None:
                output.assistant_text.extend(
                    block["text"] for block in content if isinstance(block, dict) and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                )
            # The complete tool-use block arrives before dispatch, with its input assembled.
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tool_id, name = block.get("id"), block.get("name")
                if not isinstance(tool_id, str) or not tool_id or tool_id in output.tools:
                    continue
                if not isinstance(name, str) or not name:
                    continue
                item = _tool_item(self.cwd, block)
                if isinstance(parent_id, str):
                    item["parentToolUseId"] = parent_id
                output.tools[tool_id] = item
                await self.on_notice("item/started", {**params, "item": item})
        elif kind == "user":
            results = [block for block in content if isinstance(block, dict) and block.get("type") == "tool_result"]
            metadata = frame.get("tool_use_result")
            # The frame-level metadata cannot be attributed when a frame contains multiple results.
            if not isinstance(metadata, dict) or len(results) != 1:
                metadata = {}
            for block in results:
                tool_id = block.get("tool_use_id")
                item = output.tools.get(tool_id) if isinstance(tool_id, str) else None
                if not item or item["status"] != "inProgress":
                    continue
                item = {**item, "status": _tool_status(block, metadata)}
                exit_code = metadata.get("exitCode")
                if item["type"] == "commandExecution" and type(exit_code) is int:
                    item["exitCode"] = exit_code
                output.tools[tool_id] = item
                await self.on_notice("item/completed", {**params, "item": item})

    def _signal_turn(self) -> None:
        if self._process is not None and self._process.returncode is None:
            # Claude's documented SIGTERM behavior preserves an unfinished turn
            # without causing it to restart automatically on native resume.
            with suppress(ProcessLookupError):
                self._process.terminate()

    @staticmethod
    async def _stderr_tail(stream: asyncio.StreamReader) -> str:
        tail = b""
        while data := await stream.read(4096):
            tail = (tail + data)[-4096:]
        return tail.decode("utf-8", errors="replace").strip()
