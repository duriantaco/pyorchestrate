import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from stagehands.providers.claude import Claude, _Output


class ClaudeActivityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name).resolve()
        self.notices = []
        self.usage_notices = []
        self.claude = Claude(self.cwd, None, self.notice, None)
        self.params = {"threadId": str(uuid4()), "turnId": str(uuid4())}
        self.output = _Output()
        await self.consume(type="system", subtype="init", cwd=str(self.cwd))

    async def notice(self, method, params):
        if "item" in params:
            self.notices.append((method, params["item"]))
        elif method in ("turn/usage", "account/rate_limit_event"):
            self.usage_notices.append((method, params))

    async def consume(self, **frame):
        frame.setdefault("session_id", self.params["threadId"])
        await self.claude._consume(frame, self.params, self.output)

    async def test_usage_and_rate_limit_frames_are_forwarded(self):
        self.output = _Output()
        info = {"status": "rejected", "rateLimitType": "five_hour"}
        await self.consume(type="rate_limit_event", rate_limit_info=info)
        await self.consume(type="system", subtype="init", cwd=str(self.cwd))
        usage = {"input_tokens": 10, "output_tokens": 3}
        await self.consume(type="result", subtype="success", usage=usage, total_cost_usd=0.012)

        limit, result = self.usage_notices
        self.assertEqual((limit[0], limit[1]["rate_limit_info"]), ("account/rate_limit_event", info))
        self.assertEqual(result, ("turn/usage", {
            **self.params, "usage": usage, "modelUsage": None, "total_cost_usd": 0.012,
        }))

    async def test_tool_request_and_result_share_id_and_are_emitted_once(self):
        call = {"type": "tool_use", "id": "toolu_test", "name": "Bash", "input": {"command": "python -m unittest"}}
        await self.consume(type="stream_event", event={"type": "content_block_start", "content_block": call})
        await self.consume(type="stream_event", event={"type": "content_block_stop"})
        message = {"content": [call]}
        await self.consume(type="assistant", message=message)
        await self.consume(type="assistant", message=message)
        result = {"type": "tool_result", "tool_use_id": "toolu_test", "is_error": True, "content": "private output"}
        await self.consume(type="user", message={"content": [result]}, tool_use_result={"exitCode": 1})
        await self.consume(type="user", message={"content": [result]})

        common = {"type": "commandExecution", "id": "toolu_test", "name": "Bash", "command": "python -m unittest"}
        self.assertEqual(self.notices, [
            ("item/started", {**common, "status": "inProgress"}),
            ("item/completed", {**common, "status": "failed", "exitCode": 1}),
        ])

    async def test_paths_and_background_status_are_visible_without_tool_contents(self):
        edit = {"type": "tool_use", "id": "edit", "name": "Edit", "input": {
            "file_path": str(self.cwd / "two  spaces.py"), "new_string": "private text",
        }}
        shell = {"type": "tool_use", "id": "cmd", "name": "Bash", "input": {"command": "x" * 500}}
        await self.consume(type="assistant", message={"content": [edit, shell]})
        await self.consume(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "cmd"}]},
                           tool_use_result={"backgroundTaskId": "task_1"})

        self.assertEqual(self.notices[0][1]["changes"], [{"path": "two  spaces.py"}])
        self.assertEqual(self.notices[1][1]["command"], "x" * 240 + "…")
        self.assertEqual(self.notices[2][1]["status"], "backgrounded")
        self.assertNotIn("exitCode", self.notices[2][1])
        self.assertNotIn("private text", repr(self.notices))

    async def test_nested_tool_activity_does_not_change_conversation_text(self):
        read = {"type": "tool_use", "id": "read", "name": "Read", "input": {"file_path": "settings.toml"}}
        message = {"content": [{"type": "text", "text": "nested reply"}, read]}
        await self.consume(type="assistant", message=message, parent_tool_use_id="agent_1", session_id=str(uuid4()))
        await self.consume(type="assistant", message=message, parent_tool_use_id="agent_1")
        await self.consume(type="assistant", message={"content": [{"type": "text", "text": "main reply"}]})

        self.assertEqual(self.notices, [("item/started", {
            "id": "read", "type": "toolCall", "name": "Read", "path": "settings.toml",
            "status": "inProgress", "parentToolUseId": "agent_1",
        })])
        self.assertEqual(self.output.text(), "main reply")
