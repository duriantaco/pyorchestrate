"""Verify an explicit handoff using the installed CLI and real provider binaries."""

import json
import os
from pathlib import Path
import runpy
import tempfile
import time
from unittest.mock import patch

import offline_claude_model as claude_fixture
from offline_codex_model import offline_codex_model


EXAMPLE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "examples" / "verify_codex.py"))
run, wait_turn = EXAMPLE["run"], EXAMPLE["wait_turn"]
_SOURCE_TAG = "CONTINUITY-0123456789abcdef"
_MESSAGE = "Review the uncommitted schema change and verify the version marker."
_BEFORE = "schema_version=1\n"
_AFTER = "schema_version=2\n"
_READY = "The reviewer received the exact uncommitted schema diff."


def verify(root: Path, provider_env: dict) -> None:
    env = {**os.environ, **provider_env, "STAGEHANDS_HOME": str(root / "state")}
    for variable in (
        "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_ACCESS_TOKEN", "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ):
        env.pop(variable, None)

    def cli(*args: str):
        return json.loads(run(["stagehands", *args, "--json"], env))

    try:
        for name in ("cli", "cloud"):
            repo = root / f"{name} repository"
            run(["git", "init", "-qb", "main", str(repo)], env)
            (repo / "schema.txt").write_text(_BEFORE, encoding="utf-8")
            run(["git", "-C", str(repo), "add", "schema.txt"], env)
            run([
                "git", "-C", str(repo), "-c", "user.name=Offline fixture",
                "-c", "user.email=offline@example.invalid", "-c", "commit.gpgsign=false",
                "commit", "-qm", "Initial schema",
            ], env)
            cli("repo", "add", name, str(repo))

        source, cloud, reviewer = (f"schema-change/{role}" for role in ("cli-dev", "cloud-dev", "reviewer"))
        cli("task", "new", "schema-change")
        cli("role", "add", source, "--provider", "codex", "--repo", "cli", "--worktree", "new")
        cli("role", "add", cloud, "--provider", "claude", "--repo", "cloud", "--worktree", "new")
        cli("role", "add", reviewer, "--provider", "claude", "--checkout-of", source, "--access", "read")
        assert {role["state"] for role in cli("ps")} == {"unstarted"}

        row = cli("up", source, "--prompt", f"Remember the exact tag {_SOURCE_TAG}. Reply only READY.")
        assert wait_turn(cli, source, row["turn"]["id"]) == "READY"
        checkout = Path(row["worktree"]["path"])
        native_id = row["native_id"]
        (checkout / "schema.txt").write_text(_AFTER, encoding="utf-8")
        assert cli("inspect", reviewer)["native_id"] is None
        assert cli("inspect", cloud)["native_id"] is None
        print("Codex is active in the CLI worktree. Both Claude roles remain unstarted.", flush=True)

        cli("link", source, reviewer, "--on", "handoff", "--wake", "manual")
        handoff_args = (
            "handoff", source, reviewer, "--message", _MESSAGE, "--diff",
            "--request-id", "schema-review",
        )
        first = cli(*handoff_args)
        duplicate = cli(*handoff_args)
        assert first["id"] == duplicate["id"]
        inbox = cli("inbox", reviewer)
        assert len(inbox) == 1 and inbox[0]["id"] == first["id"], inbox
        assert inbox[0]["message"] == _MESSAGE
        assert cli("inspect", reviewer)["state"] == "unstarted"
        assert cli("inspect", cloud)["state"] == "unstarted"
        print("The manual handoff waits in the reviewer inbox without waking either Claude role.", flush=True)

        cli("down", source)
        cli("daemon", "stop")
        started = cli("resume", source, "--detach")
        assert started["native_id"] == native_id
        assert [item["id"] for item in cli("inbox", reviewer)] == [first["id"]]

        target = cli("up", reviewer)
        assert target["native_id"] and target["native_id"] != native_id
        assert target["worktree"]["path"] == str(checkout)
        offered = None
        deadline = time.monotonic() + 12
        while offered is None and time.monotonic() < deadline:
            events = cli("watch", reviewer)
            offered = next((event["turn_id"] for event in events if event["event"] == "turn.queued"), None)
            if offered is None:
                time.sleep(0.08)
        assert offered, events
        assert wait_turn(cli, reviewer, offered) == _READY
        assert cli("inspect", reviewer)["access_enforced"] == "claude-read-tools-only"
        assert cli("inspect", source)["native_id"] == native_id
        assert cli("inspect", cloud)["native_id"] is None
        assert (checkout / "schema.txt").read_text(encoding="utf-8") == _AFTER
        print("Claude reviewed the shared checkout using the handed-off diff and read-only tools.", flush=True)
        print("The unrelated cloud role remained unstarted. The Codex conversation ID stayed the same.", flush=True)
    finally:
        cli("daemon", "stop")


def main() -> None:
    ordinary_reply = claude_fixture._reply

    def review_reply(body: dict) -> tuple[dict, str]:
        messages = [
            block.get("text", "") for message in body["messages"] if message["role"] == "user"
            for block in claude_fixture._user_blocks(message) if block["type"] == "text"
        ]
        text = "\n".join(messages)
        if _MESSAGE not in text:
            return ordinary_reply(body)
        match = "-" + _BEFORE.strip() in text and "+" + _AFTER.strip() in text and _SOURCE_TAG not in text
        reply = _READY if match else "The handoff did not preserve the expected scoped evidence."
        return {"type": "text", "text": reply}, "end_turn"

    with tempfile.TemporaryDirectory(prefix="stagehands-handoff-", dir="/tmp") as name:
        root = Path(name).resolve()
        with patch.object(claude_fixture, "_reply", review_reply):
            with offline_codex_model(root) as codex_home, claude_fixture.offline_claude_model(root) as claude_env:
                verify(root, {**claude_env, "CODEX_HOME": str(codex_home)})


if __name__ == "__main__":
    main()
