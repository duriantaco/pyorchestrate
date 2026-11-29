"""Show six sample agents in a throwaway repository without using model accounts."""

import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent.parent
WORKER = """\
import sys
import textwrap

provider = sys.argv[1]
prompt = sys.argv[-1].removeprefix("--prompt=")
task = prompt.rsplit("\\n\\nYour task:\\n", 1)[-1]
print(f"{provider} demo agent")
print(textwrap.fill(task, width=23))
print("Ready for follow-ups.")
for line in sys.stdin:
    print("Received " + textwrap.fill(line.rstrip(), width=14))
"""


def demo(root: Path, plan: bool) -> None:
    repo = root / "repo"
    repo.mkdir()
    manifest = repo / "team.toml"
    manifest.write_bytes((ROOT / "examples" / "team.toml").read_bytes())
    bin_dir = root / "bin"
    bin_dir.mkdir()
    env = dict(os.environ, STAGEHANDS_HOME=str(root / "state"))
    env["PATH"] = os.pathsep.join((str(bin_dir), os.environ.get("PATH", os.defpath)))

    def cli(*args: str) -> None:
        subprocess.run(
            [sys.executable, "-m", "stagehands.prototype", *args], cwd=ROOT, env=env, check=True
        )

    if plan:
        cli("team", str(manifest), "--plan")
        return

    (repo / "AGENTS.md").write_text("Keep changes scoped to the assigned task.\n", encoding="utf-8")
    skill = repo / ".agents" / "skills" / "testing" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# Testing\n\nCover boundaries and empty results.\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        [
            "git", "-C", str(repo), "-c", "user.name=Stagehands Demo",
            "-c", "user.email=demo@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "-qm", "Initial demo repository",
        ],
        check=True,
    )

    worker = root / "worker.py"
    worker.write_text(WORKER, encoding="utf-8")
    for provider in ("codex", "claude", "opencode"):
        command = shlex.join((sys.executable, "-u", str(worker), provider))
        launcher = bin_dir / provider
        launcher.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        launcher.chmod(0o700)

    try:
        cli("team", str(manifest))
        cli("send", "tests", "--", "Include an empty result.")
        cli("board", "api", "tests", "docs", "client", "review", "release")
    finally:
        for name in ("api", "tests", "docs", "client", "review", "release"):
            subprocess.run(
                [sys.executable, "-m", "stagehands.prototype", "stop", name],
                cwd=ROOT, env=env, capture_output=True,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true", help="Show the six assignments without tmux.")
    options = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="stagehands-demo-") as folder:
            demo(Path(folder), options.plan)
    except subprocess.CalledProcessError as error:
        return error.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
