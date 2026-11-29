"""Run the live two-conversation continuity acceptance test with an installed provider."""

import argparse
import json
import os
from pathlib import Path
from secrets import token_hex
import subprocess
import tempfile
import time


def run(
    argv: list[str], env: dict, *, text: str | None = None, timeout: int = 120, cwd: Path | None = None
) -> str:
    result = subprocess.run(
        argv, env=env, input=text, text=True, capture_output=True, timeout=timeout, cwd=cwd
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"{argv[0]} exited {result.returncode}")
    return result.stdout


def wait_turn(cli, role: str, turn: str) -> str:
    after = 0
    chunks = []
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        for event in cli("watch", role, "--after", str(after)):
            after = event["seq"]
            if event["turn_id"] != turn:
                continue
            kind = event["event"]
            payload = event["payload"]
            if kind == "item.agent_message.delta":
                chunks.append(payload["delta"])
            elif kind == "item.completed":
                item = payload.get("item", {})
                if item.get("type") == "agentMessage" and item.get("text"):
                    chunks.append(item["text"])
            elif kind == "turn.completed":
                return "".join(chunks)
            elif kind in ("turn.failed", "turn.interrupted"):
                raise RuntimeError(f"{role} {kind}: {payload}")
        time.sleep(0.4)
    raise RuntimeError(f"Timed out waiting for {role} turn {turn}.")


RECALL = "Without using tools or reading files, reply with only the exact tag I asked you to remember."


def native_reply(native: dict, provider: str, env: dict) -> str:
    context = {**env, **native["env"]}
    session_id = native["native_id"]
    cwd = Path(native["cwd"])
    if provider == "claude":
        wire = run(
            ["claude", "--print", "--resume", session_id, "--verbose", "--output-format", "stream-json"],
            context, text=RECALL, cwd=cwd,
        )
        events = [json.loads(line) for line in wire.splitlines() if line.strip()]
        assert any(
            e.get("type") == "system" and e.get("subtype") == "init" and e.get("session_id") == session_id
            for e in events
        )
        return "".join(e["result"] for e in events if e.get("type") == "result" and not e.get("is_error"))
    wire = run(
        ["codex", "exec", "--json", "--sandbox", "read-only", "--cd", str(cwd),
         "resume", session_id, "-"],
        context, text=RECALL, cwd=cwd,
    )
    events = [json.loads(line) for line in wire.splitlines() if line.strip()]
    assert any(e.get("thread_id") == session_id for e in events)
    return "".join(
        e["item"]["text"] for e in events
        if e.get("type") == "item.completed" and e.get("item", {}).get("type") == "agent_message"
    )


def verify(root: Path, provider: str = "codex") -> None:
    env = dict(os.environ, STAGEHANDS_HOME=str(root / "state"))
    repo = root / "test repo"
    run(["git", "init", "-q", "-b", "main", str(repo)], env)
    run([
        "git", "-C", str(repo), "-c", "user.name=stagehands continuity test",
        "-c", "user.email=stagehands@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "--allow-empty", "-qm", "Initial checkout",
    ], env)

    def cli(*args: str, text: str | None = None):
        return json.loads(run(["stagehands", *args, "--json"], env, text=text))

    print("Starting an isolated daemon and testing two conversations.", flush=True)
    try:
        cli("daemon", "start")
        cli("repo", "add", "test", str(repo))
        left, right = ("alpha/implementer", "beta/implementer")
        tags = {role: f"CONTINUITY-{token_hex(8)}" for role in (left, right)}
        original = {}
        for role, tag in tags.items():
            prompt = f"Remember the exact tag {tag} for this conversation. Use no tools. Reply only READY."
            row = cli("up", role, "--repo", "test", "--provider", provider, "--prompt", prompt)
            original[role] = row
            wait_turn(cli, role, row["turn"]["id"])
            cli("down", role)
            print(f"{role} saved {row['native_id']}", flush=True)
        assert original[left]["native_id"] != original[right]["native_id"]

        cli("daemon", "stop")
        cli("daemon", "start")
        cli("task", "rename", "alpha", "alpha-renamed")
        for previous, current in ((right, right), (left, "alpha-renamed/implementer")):
            row = cli("resume", current, "--detach")
            assert row["native_id"] == original[previous]["native_id"]
            assert row["worktree"]["path"] == original[previous]["worktree"]["path"]
            turn = cli("send", current, "--stdin", "--request-id", "verify-recall", text=RECALL)
            answer = wait_turn(cli, current, turn["id"])
            assert tags[previous] in answer and all(t not in answer for p, t in tags.items() if p != previous)
            print(f"{current} recalled its own tag after restart.", flush=True)

            native = cli("native", current, "--release")
            assert native["native_id"] == row["native_id"]
            reply = native_reply(native, provider, env)
            assert tags[previous] in reply and all(t not in reply for p, t in tags.items() if p != previous)
            print(f"{current} recalled its tag from the native {provider} CLI.", flush=True)
    finally:
        subprocess.run(
            ["stagehands", "daemon", "stop"], env=env, capture_output=True, timeout=50
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("codex", "claude"), default="codex")
    options = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="stagehands-live-", dir="/tmp") as directory:
            verify(Path(directory).resolve(), options.provider)
    except (AssertionError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"Continuity test failed: {error or 'saved binding or recall did not match'}\n")


if __name__ == "__main__":
    main()
