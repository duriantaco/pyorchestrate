"""Exercise the real Codex binaries against a scripted loopback Responses API.

The SSE shape follows the Codex 0.172.0 test helpers in
https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/tests/common/responses.rs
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
from urllib.parse import urlsplit
from uuid import uuid4


_TAG = re.compile(r"\bCONTINUITY-[0-9a-f]{16}\b")
_REMEMBER = "Remember the exact tag"
_RECALL = "reply with only the exact tag I asked you to remember"
_MAX_REQUEST = 2 * 1024 * 1024


def _reply(body: dict) -> str:
    """Derive each reply solely from the current request's user messages."""
    messages = [
        "\n".join(
            part["text"] for part in item["content"]
            if part.get("type") == "input_text" and isinstance(part.get("text"), str)
        )
        for item in body["input"]
        if item.get("type") == "message" and item.get("role") == "user"
    ]
    latest = messages[-1]
    if latest.startswith(_REMEMBER) and len(_TAG.findall(latest)) == 1:
        return "READY"
    if _RECALL in latest and not _TAG.search(latest):
        tags = {
            tag for message in messages[:-1]
            if message.startswith(_REMEMBER)
            for tag in _TAG.findall(message)
        }
        if len(tags) == 1:
            return tags.pop()
        return "EXPECTED_ONE_TAG_IN_HISTORY"
    raise ValueError("fixture received an unexpected current prompt")


def _events(reply: str) -> bytes:
    response_id = f"resp_{uuid4().hex}"
    item = {"type": "message", "role": "assistant", "id": f"msg_{uuid4().hex}"}
    events = [
        {"type": "response.created", "response": {"id": response_id}},
        {"type": "response.output_item.added", "item": {**item, "content": []}},
        {
            "type": "response.output_text.delta", "item_id": item["id"],
            "output_index": 0, "content_index": 0, "delta": reply,
        },
        {
            "type": "response.output_item.done",
            "item": {**item, "content": [{"type": "output_text", "text": reply}]},
        },
        {
            "type": "response.completed",
            "response": {
                "id": response_id,
                "usage": {
                    "input_tokens": 0, "input_tokens_details": None, "output_tokens": 0,
                    "output_tokens_details": None, "total_tokens": 0,
                },
            },
        },
    ]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


class _ResponsesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args) -> None:
        # Request and response bodies stay inside the test process.
        return

    def _respond(self, status: int, content_type: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, status: int, message: str) -> None:
        self.close_connection = True
        self._respond(status, "application/json", json.dumps({"error": {"message": message}}).encode())

    def do_GET(self) -> None:
        if urlsplit(self.path).path == "/v1/models":
            self._respond(200, "application/json", b'{"models":[]}')
        else:
            self._error(404, "unknown fixture route")

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/v1/responses":
            self._error(404, "unknown fixture route")
            return
        if self.headers.get("Content-Encoding", "identity") != "identity":
            self._error(415, "compressed fixture requests are unsupported")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= _MAX_REQUEST:
                raise ValueError
            reply = _reply(json.loads(self.rfile.read(size)))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            self._error(400, "invalid fixture request")
            return
        self._respond(200, "text/event-stream", _events(reply))


@contextmanager
def offline_codex_model(root: Path):
    """Provide a private Codex state directory configured for a loopback model."""
    home = (root / "codex-fixture").resolve()
    home.mkdir(mode=0o700)
    with ThreadingHTTPServer(("127.0.0.1", 0), _ResponsesHandler) as server:
        port = server.server_address[1]
        (home / "config.toml").write_text(
            'model = "gpt-5.2"\n'
            'model_provider = "stagehands_fixture"\n'
            'approval_policy = "never"\n'
            'check_for_update_on_startup = false\n'
            '\n[model_providers.stagehands_fixture]\n'
            'name = "stagehands offline test fixture"\n'
            f'base_url = "http://127.0.0.1:{port}/v1"\n'
            'wire_api = "responses"\n'
            'requires_openai_auth = false\n'
            'supports_websockets = false\n'
            'request_max_retries = 0\n'
            'stream_max_retries = 0\n'
            '\n[features]\n'
            'enable_request_compression = false\n',
            encoding="utf-8",
        )
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            yield home
        finally:
            server.shutdown()
            server_thread.join()


def main() -> int:
    """Run the ordinary acceptance script with a scripted model endpoint."""
    script = Path(__file__).resolve().parents[1] / "examples" / "verify_codex.py"
    with tempfile.TemporaryDirectory(prefix="stagehands-codex-fixture-") as directory:
        with offline_codex_model(Path(directory)) as home:
            env = {**os.environ, "CODEX_HOME": str(home)}
            for variable in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_ACCESS_TOKEN"):
                env.pop(variable, None)
            print("Using the installed Codex CLI and a scripted loopback model endpoint.", flush=True)
            return subprocess.call([sys.executable, str(script)], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
