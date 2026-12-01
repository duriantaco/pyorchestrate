"""Run and resume Gemini CLI conversations via its headless stream-json mode."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import shutil
from uuid import uuid4

from ..errors import HistoryUnavailable, OrchestrateError
from .codex import NoticeHandler, RequestHandler


_LOG = logging.getLogger(__name__)
_MAX_FRAME = 16 * 1024 * 1024
_EDIT_TOOLS = frozenset({"write_file", "replace", "edit", "edit_file", "save_file", "delete_file"})
_SHELL_TOOLS = frozenset({"run_shell_command", "shell", "bash", "execute_command"})
_READ_TOOLS = frozenset({"read_file", "read_many_files", "glob", "grep", "search_file_content", "list_directory"})


def config_directory() -> Path:
    return Path(os.environ.get("GEMINI_CLI_HOME") or Path.home() / ".gemini").expanduser().resolve()


def _require_profile(profile: str | None) -> None:
    if profile is not None:
        raise OrchestrateError(
            f"Gemini CLI cannot select the named profile {profile!r}. "
            "Use a separate configuration directory through GEMINI_CLI_HOME."
        )


def _approval_mode(access: str) -> str:
    if access == "read":
        return "plan"
    configured = os.environ.get("STAGEHANDS_GEMINI_APPROVAL_MODE", "yolo").strip().lower()
    if configured in ("yolo", "auto_edit", "plan", "default"):
        return configured
    return "yolo"


def native_argv(
    cwd: Path, profile: str | None, native_id: str, *, access: str = "write", model: str | None = None,
) -> list[str]:
    if not isinstance(native_id, str) or not native_id.strip() or native_id.startswith("-"):
        raise OrchestrateError(f"The saved Gemini CLI conversation ID is invalid: {native_id}")
    _require_profile(profile)
    args = ["gemini", "--resume", native_id]
    if access == "read":
        args.extend(("--approval-mode", "plan"))
    if model:
        args.extend(("--model", model))
    return args


def _preview(value: object, limit: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    snippet = "".join(character if character.isprintable() else " " for character in value[:limit]).strip()
    return snippet + "…" if snippet and len(value) > limit else snippet


def _tool_item(cwd: Path, frame: dict) -> dict:
    tool_id = str(frame.get("tool_id") or frame.get("id") or uuid4().hex)
    name = str(frame.get("tool_name") or frame.get("name") or "tool")
    params = frame.get("parameters") or frame.get("args") or frame.get("input")
    params = params if isinstance(params, dict) else {}
    item: dict = {"id": tool_id, "type": "toolCall", "name": _preview(name, 80), "status": "inProgress"}
    lower = name.lower()
    if lower in _SHELL_TOOLS:
        item["type"] = "commandExecution"
        command = _preview(params.get("command") or params.get("cmd") or params.get("description"))
        if command:
            item["command"] = command
    elif lower in _EDIT_TOOLS or lower in _READ_TOOLS:
        raw_path = params.get("file_path") or params.get("path") or params.get("absolute_path") or params.get("target")
        path = ""
        if isinstance(raw_path, str) and raw_path:
            display = Path(raw_path)
            if display.is_absolute():
                display = display.relative_to(cwd) if display.is_relative_to(cwd) else Path("…", display.name)
            path = _preview(str(display))
        if lower in _EDIT_TOOLS:
            item.update(type="fileChange", changes=[{"path": path}] if path else [])
        elif path:
            item["path"] = path
    return item


@dataclass
class _Output:
    initialized: bool = False
    result: dict | None = None
    streamed_text: list[str] = field(default_factory=list)
    tools: dict[str, dict] = field(default_factory=dict)

    def text(self) -> str:
        return "".join(self.streamed_text)

    def failure(self) -> str | None:
        if self.result is None:
            return None
        status = self.result.get("status")
        if status in (None, "success", "ok") and not self.result.get("error"):
            return None
        error = self.result.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)
        if isinstance(error, str) and error:
            return error
        return f"Gemini CLI reported status {status!r}."


class Gemini:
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
        self.read_only_toolset_verified = access == "read"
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
            raise OrchestrateError("A Gemini CLI conversation is already open.")
        _require_profile(self.profile)
        if shutil.which("gemini") is None:
            raise OrchestrateError(
                "Gemini CLI is required. Install it (e.g. 'npm install -g @google/gemini-cli') and add 'gemini' to PATH."
            )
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
        if not isinstance(native_id, str) or not native_id.strip():
            raise HistoryUnavailable("Gemini CLI conversation ID is empty.")
        return {"id": native_id, "cwd": str(self.cwd)}

    async def resume(self, native_id: str) -> str:
        self._require_open()
        if not isinstance(native_id, str) or not native_id.strip() or native_id.startswith("-"):
            raise HistoryUnavailable(f"Invalid Gemini CLI conversation ID: {native_id!r}")
        self._native_id = native_id
        return native_id

    async def turn(self, native_id: str, prompt: str) -> str:
        self._require_binding(native_id)
        if self._task is not None and not self._task.done():
            raise OrchestrateError(f"Gemini CLI already has a turn in progress for {native_id}.")
        first = self._allow_reserved
        turn_id = str(uuid4())
        self._turn_id = turn_id
        self._interrupted = False
        self._task = asyncio.create_task(self._run_turn(native_id, turn_id, prompt, first, self.model))
        return turn_id

    async def interrupt(self, native_id: str, turn_id: str) -> None:
        self._require_binding(native_id)
        if self._turn_id != turn_id or self._task is None or self._task.done():
            raise OrchestrateError(f"No active Gemini CLI turn {turn_id}.")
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
            raise OrchestrateError("Gemini CLI is not open.")

    def _require_binding(self, native_id: str) -> None:
        self._require_open()
        if native_id != self._native_id:
            raise OrchestrateError(f"Gemini CLI is not bound to conversation {native_id}.")

    async def _run_turn(
        self, native_id: str, turn_id: str, prompt: str, first: bool, model: str | None,
    ) -> None:
        status, error = "failed", None
        output = _Output()
        params = {"threadId": native_id, "turnId": turn_id}
        try:
            args = [
                "gemini", "-p", prompt,
                "--output-format", "stream-json",
                "--approval-mode", _approval_mode(self.access),
            ]
            if not first:
                args.extend(("--resume", native_id))
            if model:
                args.extend(("--model", model))
            code, stderr = await self._collect(args, params, output)
            if self._interrupted or code in (143, -15, 130, -2):
                status = "interrupted"
            elif code == 0 and output.initialized and not output.failure():
                status = "completed"
            else:
                error = output.failure() or stderr or f"Gemini CLI exited {code} without completing the turn."
        except (HistoryUnavailable, OrchestrateError, OSError, ValueError) as exc:
            error = str(exc)
            if self._interrupted:
                status = "interrupted"
        except Exception:
            _LOG.exception("Gemini CLI turn failed")
            error = "Unexpected error running the Gemini CLI turn."
        if output.initialized:
            await self.on_notice(
                "item/completed",
                {**params, "item": {"id": turn_id, "type": "agentMessage", "text": output.text()}},
            )
        result = {"id": turn_id, "status": status}
        if error and status == "failed":
            result["error"] = error
        await self.on_notice("turn/completed", {**params, "turn": result})

    async def _collect(self, args: list[str], params: dict, output: _Output) -> tuple[int, str]:
        env = dict(os.environ)
        env["GEMINI_CLI_HOME"] = str(self.config_dir)
        if self._label and "/" in self._label:
            task_name, role_name = self._label.split("/", 1)
            env.update(STAGEHANDS_SELECTOR=self._label, STAGEHANDS_TASK=task_name, STAGEHANDS_ROLE=role_name)
        process = await asyncio.create_subprocess_exec(
            *args, cwd=self.cwd, env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=_MAX_FRAME,
        )
        assert process.stdout is not None and process.stderr is not None
        self._process = process
        if self._interrupted:
            self._signal_turn()
        stderr = asyncio.create_task(self._stderr_tail(process.stderr))
        try:
            while line := await process.stdout.readline():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    frame = json.loads(stripped)
                except (UnicodeError, json.JSONDecodeError):
                    # Ignore non-JSON preamble lines emitted by extensions/startup.
                    continue
                if isinstance(frame, dict):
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
        kind = frame.get("type")
        if kind == "init":
            reported = frame.get("session_id")
            if isinstance(reported, str) and reported.strip():
                real_id = reported.strip()
                if not self._allow_reserved and real_id != params["threadId"]:
                    raise HistoryUnavailable(
                        f"Gemini CLI opened {real_id} while resuming exact conversation {params['threadId']}."
                    )
                previous_id = params["threadId"]
                if not output.initialized:
                    model = frame.get("model")
                    self.resolved_model = model if isinstance(model, str) and model else None
                    await self.on_notice(
                        "session/materialized",
                        {"threadId": previous_id, "nativeId": real_id, "cwd": str(self.cwd)},
                    )
                    self._native_id = real_id
                    params["threadId"] = real_id
                    self._allow_reserved = False
                    output.initialized = True
                    await self.on_notice("turn/started", {**params, "turn": {"id": params["turnId"]}})
            return

        if not output.initialized:
            return

        if kind == "message":
            role = frame.get("role")
            content = frame.get("content")
            if role == "assistant" and isinstance(content, str) and content:
                output.streamed_text.append(content)
                await self.on_notice(
                    "item/agentMessage/delta",
                    {**params, "itemId": params["turnId"], "delta": content},
                )
        elif kind == "tool_use":
            item = _tool_item(self.cwd, frame)
            output.tools[item["id"]] = item
            await self.on_notice("item/started", {**params, "item": item})
        elif kind == "tool_result":
            tool_id = str(frame.get("tool_id") or frame.get("id") or "")
            item = output.tools.get(tool_id)
            if item and item["status"] == "inProgress":
                status = "failed" if frame.get("status") == "error" or frame.get("is_error") else "completed"
                updated = {**item, "status": status}
                output.tools[tool_id] = updated
                await self.on_notice("item/completed", {**params, "item": updated})
        elif kind == "result":
            output.result = frame
            stats = frame.get("stats")
            if isinstance(stats, dict):
                await self.on_notice("turn/usage", {**params, "stats": stats})

    def _signal_turn(self) -> None:
        if self._process is not None and self._process.returncode is None:
            with suppress(ProcessLookupError):
                self._process.terminate()

    @staticmethod
    async def _stderr_tail(stream: asyncio.StreamReader) -> str:
        tail = b""
        while data := await stream.read(4096):
            tail = (tail + data)[-4096:]
        return tail.decode("utf-8", errors="replace").strip()
