"""Exercise Claude controls using the installed CLI and an offline Messages fixture."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
import time

from offline_claude_model import HOLD_PROMPT, TOOL_PROMPT


EXAMPLE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "examples" / "verify_codex.py"))
run, wait_turn = EXAMPLE["run"], EXAMPLE["wait_turn"]


def until(predicate, *, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.08)
    raise AssertionError("Timed out waiting for Claude control event")


def stop_viewer(viewer):
    if viewer.poll() is None:
        viewer.terminate()
    try:
        viewer.wait(timeout=6)
    except subprocess.TimeoutExpired:
        viewer.kill()
        viewer.wait()


def verify(root: Path):
    env = dict(os.environ, STAGEHANDS_HOME=str(root / "state"))
    repository = root / "test repository"
    run(["git", "init", "-qb", "main", str(repository)], env)
    run(
        ["git", "-C", str(repository), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "Initial"], env,
    )

    def cli(*args, text=None):
        return json.loads(run(["stagehands", *args, "--json"], env, text=text))

    role = "controls/implementer"
    try:
        cli("repo", "add", "test", str(repository))
        session = cli("up", role, "--repo", "test", "--provider", "claude")
        native_id = session["native_id"]
        marker = Path(session["worktree"]["path"]) / "stagehands-approval-fixture.txt"
        first = cli("send", role, "--stdin", text="Start the workspace controls fixture.")
        wait_turn(cli, role, first["id"])
        after = cli("watch", role)[-1]["seq"]

        with ExitStack() as stack:
            viewers = []
            for _ in range(2):
                viewer = stack.enter_context(subprocess.Popen(
                    ["stagehands", "watch", role, "--follow", "--jsonl", "--after", str(after)],
                    env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ))
                stack.callback(stop_viewer, viewer)
                viewers.append(viewer)
            for decision, expected in (("deny", "TOOL_DENIED"), ("approve", "TOOL_APPROVED")):
                turn = cli("send", role, "--stdin", text=TOOL_PROMPT)
                approval = until(lambda: next(iter(cli("approvals")), None))
                assert approval["method"] == "claude/permission/request"
                assert cli("inspect", role)["state"] == "waiting"
                cli(decision, approval["id"])
                assert expected in wait_turn(cli, role, turn["id"])
                assert marker.exists() == (decision == "approve")
                print(f"Claude permission {decision} passed through the operator.", flush=True)

            turn = cli("send", role, "--stdin", text=HOLD_PROMPT)
            until(lambda: any(
                event["turn_id"] == turn["id"] and event["payload"].get("delta") == "FIXTURE_TURN_OPEN"
                for event in cli("watch", role, "--after", str(after))
            ))
            for viewer in viewers:
                viewer.send_signal(signal.SIGINT)
            for viewer in viewers:
                stdout, stderr = viewer.communicate(timeout=6)
                assert viewer.returncode == 130, stderr
                watched = [json.loads(line) for line in stdout.splitlines()]
                sequence = [event["seq"] for event in watched]
                assert sequence == sorted(set(sequence))
                assert any(event["event"] == "approval.resolved" for event in watched)
            assert cli("inspect", role)["state"] == "working"
            cli("interrupt", role)
            until(lambda: any(
                event["turn_id"] == turn["id"] and event["event"] == "turn.interrupted"
                for event in cli("watch", role, "--after", str(after))
            ))
            assert cli("inspect", role)["native_id"] == native_id
            print("Two viewers detached without stopping Claude; interrupt preserved its ID.", flush=True)

        assert cli("down", role)["state"] == "stopped"
        paths = list(Path(env["CLAUDE_CONFIG_DIR"]).glob(f"projects/*/{native_id}.jsonl"))
        assert len(paths) == 1, paths
        paths[0].unlink()
        failed = subprocess.run(
            ["stagehands", "resume", role, "--detach"], env=env,
            capture_output=True, text=True, timeout=20,
        )
        assert failed.returncode and "History unavailable" in failed.stderr and native_id in failed.stderr
        assert cli("inspect", role)["native_id"] == native_id
        replacement = cli("session", "fresh", role)
        assert replacement["native_id"] != native_id
        print("Missing native history preserved the old ID until explicit replacement.", flush=True)
    finally:
        cli("daemon", "stop")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="stagehands-controls-", dir="/tmp") as directory:
        verify(Path(directory).resolve())
