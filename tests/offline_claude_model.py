"""Exercise the native Claude binary against a scripted loopback Messages API.

The fixture reuses the public Messages streaming schema and derives recall
from the transcript provided by Claude: https://platform.claude.com/docs/en/build-with-claude/streaming
"""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4


TOOL_PROMPT = "Run the harmless stagehands test tool."
HOLD_PROMPT = "Hold this stagehands turn open."
_TAG = re.compile(r"\bCONTINUITY-[0-9a-f]{16}\b")
_REMEMBER = "Remember the exact tag"
_RECALL = "reply with only the exact tag I asked you to remember"
_MAX_REQUEST = 2 * 1024 * 1024
_USAGE = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 0,
          "cache_read_input_tokens": 0}


def _user_blocks(message: dict) -> list[dict]:
    content = message["content"]
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content


def _reply(body: dict) -> tuple[dict, str]:
    """Derive each reply from the current Messages request alone."""
    turns = [_user_blocks(message) for message in body["messages"] if message["role"] == "user"]
    messages = ["\n".join(block["text"] for block in turn if block["type"] == "text") for turn in turns]
    latest = messages[-1]
    tool_result = next((block for block in turns[-1] if block["type"] == "tool_result"
                        and block["tool_use_id"].startswith("toolu_stagehands_")), None)
    if tool_result is not None:
        text = "TOOL_DENIED" if tool_result.get("is_error") else "TOOL_APPROVED"
    elif TOOL_PROMPT in latest:
        return {"type": "tool_use", "id": f"toolu_stagehands_{uuid4().hex}", "name": "Bash", "input": {
            "command": "printf 'stagehands tool fixture\\n' > stagehands-approval-fixture.txt",
            "description": "Write a harmless fixture file in the temporary worktree",
        }}, "tool_use"
    elif HOLD_PROMPT in latest:
        text = "FIXTURE_TURN_OPEN"
    elif _REMEMBER in latest and len(_TAG.findall(latest)) == 1:
        text = "READY"
    elif _RECALL in latest and not _TAG.search(latest):
        tags = {tag for message in messages[:-1] if _REMEMBER in message for tag in _TAG.findall(message)}
        text = tags.pop() if len(tags) == 1 else "EXPECTED_ONE_TAG_IN_HISTORY"
    else:
        text = "Offline fixture"
    return {"type": "text", "text": text}, "end_turn"


def _events(message: dict) -> list[bytes]:
    block = message["content"][0]
    if block["type"] == "text":
        first = {**block, "text": ""}
        delta = {"type": "text_delta", "text": block["text"]}
    else:
        first = {**block, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
    events = [
        {"type": "message_start", "message": {
            **message, "content": [], "stop_reason": None, "usage": {**_USAGE, "output_tokens": 0},
        }},
        {"type": "content_block_start", "index": 0, "content_block": first},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
         "usage": {"output_tokens": _USAGE["output_tokens"]}},
        {"type": "message_stop"},
    ]
    return [f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events]


class _MessagesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args) -> None:
        return

    def _respond(self, status: int, content_type: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, status: int, payload: dict) -> None:
        self._respond(status, "application/json", json.dumps(payload).encode())

    def _error(self, status: int, message: str) -> None:
        self.close_connection = True
        self._json(status, {"type": "error", "error": {"type": "invalid_request_error", "message": message}})

    def do_GET(self) -> None:
        if urlsplit(self.path).path == "/v1/models":
            self._json(200, {"data": [], "has_more": False, "first_id": None, "last_id": None})
        else:
            self._error(404, "unknown fixture route")

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path not in ("/v1/messages", "/v1/messages/count_tokens"):
            self._error(404, "unknown fixture route")
            return
        if self.headers.get("Content-Encoding", "identity") != "identity":
            self._error(415, "compressed fixture requests are unsupported")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= _MAX_REQUEST:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if path.endswith("/count_tokens"):
                self._json(200, {"input_tokens": _USAGE["input_tokens"]})
                return
            block, stop_reason = _reply(body)
            message = {"id": f"msg_{uuid4().hex}", "role": "assistant", "type": "message",
                       "model": body["model"], "content": [block], "stop_reason": stop_reason,
                       "stop_sequence": None, "usage": _USAGE}
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            self._error(400, "invalid fixture request")
            return
        if body.get("stream"):
            events = _events(message)
            if block.get("text") == "FIXTURE_TURN_OPEN":
                self._hold(events)
            else:
                self._respond(200, "text/event-stream", b"".join(events))
        else:
            self._json(200, message)

    def _hold(self, events: list[bytes]) -> None:
        payload = b"".join(events)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(b"".join(events[:3]))
            self.wfile.flush()
            time.sleep(30)
            self.wfile.write(b"".join(events[3:]))
        except (BrokenPipeError, ConnectionResetError):
            pass


@contextmanager
def offline_claude_model(root: Path):
    """Provide isolated Claude config and environment for a loopback model."""
    home = (root / "claude-fixture").resolve()
    home.mkdir(mode=0o700)
    with ThreadingHTTPServer(("127.0.0.1", 0), _MessagesHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {
                "CLAUDE_CONFIG_DIR": str(home),
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_address[1]}",
                "ANTHROPIC_API_KEY": "stagehands-offline-fixture",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }
        finally:
            server.shutdown()
            thread.join()


def main() -> int:
    arguments = sys.argv[1:]
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    if not arguments:
        script = Path(__file__).resolve().parents[1] / "examples" / "verify_codex.py"
        arguments = [sys.executable, str(script), "--provider", "claude"]
    with tempfile.TemporaryDirectory(prefix="stagehands-claude-fixture-") as directory:
        with offline_claude_model(Path(directory)) as overrides:
            env = {**os.environ, **overrides}
            for variable in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                             "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
                env.pop(variable, None)
            print("Using the installed Claude CLI and a scripted loopback model endpoint.", flush=True)
            return subprocess.call(arguments, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
