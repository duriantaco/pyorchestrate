"""Installed command for the local stagehands daemon."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile

from . import VERSION
from .client import Client, DaemonUnavailable
from .errors import OrchestrateError
from .providers import PROVIDERS, PROVIDER_MODELS
from .runtime import home, socket_path
from .setup import doctor_warnings, ensure_tmux, format_doctor, tmux_install_hint
from .workflow import DEFAULT_PATH, load_workflow, write_template


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="stagehands", description="Manage coding agents and their native conversations."
    )
    root.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    root.add_argument("--json", action="store_true", help="Print JSON.")
    fmt = argparse.ArgumentParser(add_help=False)
    fmt.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON.")
    commands = root.add_subparsers(dest="command", required=True)

    def group(name: str, help_text: str):
        category = commands.add_parser(name, help=help_text)
        return category.add_subparsers(dest="action", required=True)

    daemon = group("daemon", "Manage the local daemon.")
    for name in ("start", "stop", "status"):
        daemon.add_parser(name, parents=[fmt])

    repo = group("repo", "Register Git repositories without starting agents.")
    add = repo.add_parser("add", parents=[fmt])
    add.add_argument("alias")
    add.add_argument("path", type=Path)
    repo.add_parser("list", parents=[fmt])
    repo.add_parser("remove", parents=[fmt], help="Unregister an unused repository.").add_argument("alias")
    commands_config = repo.add_parser("commands", parents=[fmt], help="Show or set commands for a repository.")
    commands_config.add_argument("alias")
    commands_config.add_argument("--setup", help="Shell command for new worktrees. An empty value clears it.")
    commands_config.add_argument("--run", help="Shell command to run on demand. An empty value clears it.")
    commands_config.add_argument("--teardown", help="Shell command run before deleting a worktree. Empty clears it.")
    commands_config.add_argument("--setup-timeout", type=int, help="Timeout in seconds for setup commands.")
    commands_config.add_argument("--run-timeout", type=int, help="Timeout in seconds for run commands.")
    commands_config.add_argument("--teardown-timeout", type=int, help="Timeout in seconds for teardown commands.")

    task = group("task", "Manage persistent tasks.")
    task.add_parser("new", parents=[fmt]).add_argument("label")
    rename = task.add_parser("rename", parents=[fmt])
    rename.add_argument("old")
    rename.add_argument("new")
    listing = task.add_parser("list", parents=[fmt])
    listing.add_argument("--all", dest="include_archived", action="store_true", help="Include archived tasks.")
    for name, help_text in (
        ("archive", "Stop a task's roles and keep its worktrees and history."),
        ("restore", "Bring an archived task back to the board."),
    ):
        task.add_parser(name, parents=[fmt], help=help_text).add_argument("label")
    task_delete = task.add_parser(
        "delete", parents=[fmt], help="Stop a task's roles, clean up managed worktrees, and delete the task.",
    )
    task_delete.add_argument("label")
    task_delete.add_argument("--force", action="store_true", help="Remove even with dirty worktrees or unmerged branches.")
    task_delete.add_argument("--keep-branch", action="store_true", help="Preserve managed Git branches.")

    workflow = group("workflow", "Generate and apply reusable YAML workflows.")
    for name, help_text in (
        ("init", "Write a starter YAML workflow."),
        ("apply", "Set up the task, roles, and handoff links from YAML."),
    ):
        entry = workflow.add_parser(name, parents=[fmt], help=help_text)
        entry.add_argument("file", type=Path, nargs="?", default=DEFAULT_PATH, help="YAML file (default: %(default)s).")
        entry.add_argument("--repo", help="Default registered repository alias.")

    role = group("role", "Define agents without starting them.")
    for name in ("add", "reconfigure"):
        entry = role.add_parser(name, parents=[fmt])
        entry.add_argument("selector", metavar="TASK/ROLE")
        entry.add_argument("--provider", choices=PROVIDERS, required=name == "add")
        entry.add_argument("--repo", help="Registered repository alias.")
        repo_extras = entry if name == "add" else entry.add_mutually_exclusive_group()
        repo_extras.add_argument("--extra-repo", dest="extra_repos", action="append",
                                 help="Select extra repos for this role. Repeat for each alias.")
        if name == "reconfigure":
            repo_extras.add_argument("--clear-extra-repos", dest="extra_repos", action="store_const", const=[],
                                     help="Remove extra repo assignments before a worktree or session is bound.")
        entry.add_argument("--profile", help="Provider configuration profile.")
        entry.add_argument("--worktree", help="new, existing, or a registered checkout path.")
        entry.add_argument("--checkout-of", metavar="TASK/ROLE")
        entry.add_argument("--access", choices=("read", "write"))
        entry.add_argument("--base", dest="base_ref", help="Pin a new managed worktree to this Git revision.")
        entry.add_argument("--branch", dest="branch_name", help="Custom Git branch name for a new managed worktree.")
        if name == "add":
            entry.add_argument("--model", help="Native model ID or alias for this role.")
            entry.add_argument("--assignment", help="Task to submit when the role first starts.")
    role_remove = role.add_parser(
        "remove", parents=[fmt], help="Stop a role, clean up its exclusive managed worktrees, and delete it.",
    )
    role_remove.add_argument("selector", metavar="TASK/ROLE")
    role_remove.add_argument("--force", action="store_true", help="Remove even with dirty worktrees or unmerged branches.")
    role_remove.add_argument("--keep-branch", action="store_true", help="Preserve managed Git branches.")
    configure = role.add_parser("configure", parents=[fmt], help="Set the role's model or assignment.")
    configure.add_argument("selector", metavar="TASK/ROLE")
    configure.add_argument("--model", help="Native model ID or alias. An empty value clears this override.")
    configure.add_argument("--assignment", help="Saved role task. An empty value clears it.")
    activation = role.add_parser("activation", parents=[fmt], help="Choose how a role can wake.")
    activation.add_argument("selector", metavar="TASK/ROLE")
    activation.add_argument("mode", choices=("manual", "on_event", "disabled"))

    quick = commands.add_parser(
        "quick", aliases=["add"], parents=[fmt],
        help="Auto-register the current repo and spin up an isolated agent in one command.",
    )
    quick.add_argument("prompt", nargs="?", help="Optional initial prompt for the agent.")
    quick.add_argument("--path", type=Path, default=Path("."), help="Path inside a Git repository (default: .).")
    quick.add_argument("--task", help="Task label (auto-generated if omitted).")
    quick.add_argument("--role", default="agent", help="Role name (default: agent).")
    quick.add_argument("--provider", choices=PROVIDERS, help="Agent provider (auto-detected if omitted).")
    quick.add_argument("--model", help="Native model ID or alias.")
    quick.add_argument("--branch", dest="branch_name", help="Custom Git branch name for the worktree.")
    quick.add_argument("--base", dest="base_ref", help="Git revision to branch from.")
    quick.add_argument("--worktree", default="new", help="new (default), existing, or a registered worktree path.")
    quick.add_argument("--board", dest="open_board", action="store_true", help="Open the tmux board after starting.")
    quick.add_argument("--follow", action="store_true", help="Follow output after starting.")

    spawn = commands.add_parser(
        "spawn", parents=[fmt],
        help="Interactively or directly spin up N agents (and tmux panes) with your chosen providers, models, and collaboration mode.",
    )
    spawn.add_argument("--path", type=Path, default=Path("."), help="Path inside a Git repository (default: .).")
    spawn.add_argument("--task", help="Task label (auto-generated or prompted if omitted).")
    spawn.add_argument("--mode", choices=("parallel", "review", "pipeline", "team"), default=None,
                       help="Collaboration mode: parallel (separate), review (builder + read-only reviewer), pipeline (1->2->3), or team (hub + dynamic subagents).")
    spawn.add_argument("--agents", help="Comma-separated providers or role:provider[:model] specs (e.g. claude:sonnet,codex,gemini or impl:codex,rev:claude).")
    spawn.add_argument("--count", "-n", type=int, help="Number of agents / tmux panes to create.")
    spawn.add_argument("--provider", choices=PROVIDERS, help="Provider to use with --count.")
    spawn.add_argument("--model", help="Optional default model for spawned roles.")
    spawn.add_argument("--prompt", help="Shared prompt (parallel) or lead agent prompt (review/pipeline/team).")
    spawn.add_argument("--wake", choices=("on-handoff", "manual"), default="on-handoff",
                       help="Wake policy for auto-wired links (default: on-handoff).")
    spawn.add_argument("--worktree", default="new", help="new (default) or existing.")
    spawn.add_argument("--start", action="store_true", help="Start spawned agents immediately.")
    spawn.add_argument("--board", dest="open_board", action="store_true", help="Open the tmux board after spawning.")
    spawn.add_argument("--panes", type=int, help="Number of visible tmux panes on the board (0-16).")

    subagent = commands.add_parser(
        "subagent", parents=[fmt],
        help="Spawn a collaborating subagent under an existing role, auto-link it, and start it.",
    )
    subagent.add_argument("parent", metavar="TASK/PARENT", help="Spawning parent role (or defaults to $STAGEHANDS_SELECTOR).")
    subagent.add_argument("name", help="Short role name for the new subagent.")
    subagent.add_argument("--prompt", required=True, help="Task instructions for the subagent.")
    subagent.add_argument("--provider", choices=PROVIDERS, help="Optional provider override.")
    subagent.add_argument("--model", help="Optional model override.")
    subagent.add_argument("--checkout", choices=("new", "shared_read"), default="new",
                          help="Isolated worktree ('new') or read-only view of parent ('shared_read').")
    subagent.add_argument("--handoff-to", dest="handoff_to",
                          help="Role or TASK/ROLE the subagent should pass results to (defaults to parent).")
    subagent.add_argument("--wake", choices=("on-handoff", "manual"), default="on-handoff")

    commands.add_parser(
        "team-status", parents=[fmt], help="Show roles and enabled handoff links for a role's task.",
    ).add_argument("selector", metavar="TASK/ROLE")

    broadcast = commands.add_parser(
        "broadcast", parents=[fmt], help="Send one prompt to all roles in a task (or selected roles).",
    )
    broadcast.add_argument("--task", help="Limit broadcast to this task.")
    broadcast.add_argument("--message", required=True, help="Prompt text to broadcast.")
    broadcast.add_argument("selectors", metavar="TASK/ROLE", nargs="*", help="Optional specific roles.")

    up = commands.add_parser("up", parents=[fmt], help="Open the picker or start selected roles.")
    up.add_argument("selectors", metavar="TASK/ROLE", nargs="*")
    up.add_argument("--repo", help="Registered repo alias for a new role (auto-detects current repo if omitted).")
    up.add_argument("--extra-repo", dest="extra_repos", action="append",
                    help="Add a managed repo worktree for a new role. May be repeated.")
    up.add_argument("--provider", choices=PROVIDERS)
    up.add_argument("--profile")
    up.add_argument("--worktree", help="new, existing, or a registered checkout path.")
    up.add_argument("--base", dest="base_ref", help="Pin a new managed worktree to this Git revision.")
    up.add_argument("--branch", dest="branch_name", help="Custom Git branch name for a new managed worktree.")
    up.add_argument("--model", help="Native model ID or alias when creating a role.")
    up.add_argument("--assignment", help="Save a task when creating a role.")
    up.add_argument("--prompt", help="Start a turn with this prompt.")
    up.add_argument("--follow", action="store_true", help="Follow output after starting.")

    for name, help_text in (
        ("down", "Stop the role and preserve its workspace and conversation."),
        ("resume", "Reopen the role's exact saved conversation."),
        ("inspect", "Show the saved role, conversation and checkout."),
        ("interrupt", "Cancel the active turn and retain the conversation."),
        ("history", "Read local conversation events."),
        ("native", "Print a command that reopens the exact conversation directly."),
    ):
        entry = commands.add_parser(name, parents=[fmt], help=help_text)
        entry.add_argument("selector", metavar="TASK/ROLE")
        if name == "resume":
            entry.add_argument("--follow", action="store_true", help="Follow live output.")
            entry.add_argument("--detach", action="store_true", help="Return after reopening.")
        elif name == "native":
            entry.add_argument("--print-command", action="store_true", help="Print only the shell command.")
            entry.add_argument("--release", action="store_true", help="Release managed write ownership.")
        elif name == "history":
            entry.add_argument("--after", type=cursor, default=0)
            entry.add_argument("--session-id", help="Read a previously bound session.")

    send = commands.add_parser("send", parents=[fmt], help="Send a message to one conversation.")
    send.add_argument("selector", metavar="TASK/ROLE")
    source = send.add_mutually_exclusive_group(required=True)
    source.add_argument("--stdin", action="store_true")
    source.add_argument("--message")
    send.add_argument("--request-id")
    send.add_argument("--queue", action="store_true", help="Queue if the role is stopped.")

    watch = commands.add_parser("watch", parents=[fmt], help="Read or follow durable events.")
    watch.add_argument("selector", metavar="TASK/ROLE")
    watch.add_argument("--follow", action="store_true")
    watch.add_argument("--after", type=cursor, default=0)
    watch.add_argument("--jsonl", action="store_true", help="Write one JSON event per line.")

    ps = commands.add_parser("ps", parents=[fmt], help="List task roles and their state.")
    ps.add_argument("--watch", action="store_true")
    ps.add_argument("--jsonl", action="store_true")
    needs = commands.add_parser("needs", parents=[fmt], help="List roles with pending decisions or failures.")
    needs.add_argument("task", nargs="?", help="Limit results to this task.")
    for name, help_text in (
        ("review", "Show the role's diff and optionally read GitHub PR checks."),
        ("usage", "Show provider-reported role usage and account allowance."),
        ("run", "Run the repository's saved command in the role's checkout."),
    ):
        entry = commands.add_parser(name, parents=[fmt], help=help_text)
        entry.add_argument("selector", metavar="TASK/ROLE")
        if name == "review":
            entry.add_argument("--ci", dest="include_ci", action="store_true", help="Read PR checks using GitHub CLI.")
        if name in ("review", "run"):
            entry.add_argument("--repo", help="Select a repository alias (defaults to the primary repo).")
        if name == "run":
            entry.add_argument("--timeout", type=int, help="Override the command timeout in seconds.")
    board_view = commands.add_parser("board", aliases=["tui"], help="Open the interactive tmux orchestrator.")
    board_view.add_argument("task", nargs="?", help="Show roles for this task.")
    board_view.add_argument("--detach", action="store_true", help="Create the board and print the attach command.")
    board_view.add_argument("--panes", type=int, help="Maximum visible role panes to tile in tmux (0-16, default 6).")
    doctor_cmd = commands.add_parser("doctor", parents=[fmt], help="Check local tools and Unix socket support.")
    doctor_cmd.add_argument("--fix", action="store_true", help="Offer to install missing dependencies (such as tmux).")
    doctor_cmd.add_argument("--yes", action="store_true", help="Confirm dependency installation without prompting.")
    commands.add_parser("approvals", parents=[fmt], help="List pending operator decisions.")
    for name in ("approve", "deny"):
        commands.add_parser(name, parents=[fmt], help=f"{name.capitalize()} a provider request.").add_argument("id")

    for name in ("link", "unlink"):
        entry = commands.add_parser(name, parents=[fmt], help=f"{name.capitalize()} a directed handoff route.")
        entry.add_argument("source", metavar="SOURCE")
        entry.add_argument("target", metavar="TARGET")
        entry.add_argument("--on", dest="event_type", choices=("handoff",), default="handoff")
        if name == "link":
            entry.add_argument("--wake", dest="wake_policy", choices=("manual", "on-handoff"), default="manual")
    commands.add_parser("links", parents=[fmt], help="List explicit directed routes.").add_argument("task", nargs="?")
    handoff = commands.add_parser("handoff", parents=[fmt], help="Send a message over an enabled route.")
    handoff.add_argument("source", metavar="SOURCE")
    handoff.add_argument("target", metavar="TARGET")
    handoff.add_argument("--message", required=True)
    handoff.add_argument("--request-id")
    handoff.add_argument("--diff", action="store_true", help="Include the source checkout's Git diff.")
    handoff.add_argument("--repo", help="Select the source repo for attached files or diff.")
    handoff.add_argument("--file", dest="files", action="append", default=[], help="Add a source-relative file reference.")
    handoff.add_argument("--test-result")
    handoff.add_argument("--ci-url")
    commands.add_parser("inbox", parents=[fmt], help="Read handoffs without opening an agent.").add_argument(
        "selector", metavar="TASK/ROLE"
    )
    automation = group("automation", "Control automatic wakeups across a task.")
    for name in ("pause", "resume"):
        automation.add_parser(name, parents=[fmt]).add_argument("task")

    sessions = group("session", "Manage exact provider conversation bindings.")
    for name in ("fresh", "import", "relink"):
        entry = sessions.add_parser(name, parents=[fmt])
        entry.add_argument("selector", metavar="TASK/ROLE")
        if name != "fresh":
            entry.add_argument("--native-id", required=True)

    rsi = group("rsi", "Run leakage-isolated recursive self-improvement experiments.")
    rsi_init = rsi.add_parser("init", parents=[fmt], help="Create a new RSI experiment for a method repository.")
    rsi_init.add_argument("name", help="Experiment name.")
    rsi_init.add_argument("--repo", type=Path, required=True, help="Path to the mutable method Git repository.")
    rsi_init.add_argument("--repo-alias", default="method", help="Repository alias used in the workflow manifest.")
    rsi_init.add_argument("--workflow", dest="workflow_file", default=str(DEFAULT_PATH),
                          help="Workflow YAML path inside the method repository.")
    rsi_init.add_argument("--entry-role", help="Role name that starts each generation.")
    rsi_init.add_argument("--proposer-role", help="Role name whose checkout produces candidate commits.")
    rsi_init.add_argument("--dev-cmd", dest="dev_command", help="Zone A dev suite command (diagnostics visible).")
    rsi_init.add_argument("--blind-cmd", dest="blind_command",
                          help="Zone B deterministic blind gate command (1-bit feedback only).")
    rsi_init.add_argument("--audit-cmd", dest="audit_command",
                          help="Zone C sealed audit command (never run during steps).")
    rsi_init.add_argument("--blind-judge-provider", choices=("codex", "claude"),
                          help="Enable Zone B anonymized A/B LLM judge using this provider.")
    rsi_init.add_argument("--blind-judge-model", help="Optional model override for the blind A/B judge.")
    rsi_init.add_argument("--blind-judge-rubric", help="Custom rubric for the blind A/B judge.")
    rsi_init.add_argument("--min-margin", type=float, default=0.0,
                          help="Minimum Zone B score improvement over active commit to promote.")
    rsi_init.add_argument("--allow-dev-fail", dest="require_dev_pass", action="store_false",
                          help="Run Zone B blind gate even if Zone A dev suite fails.")
    rsi_init.add_argument("--blind-budget", type=int, help="Maximum Zone B blind gate evaluations allowed.")

    rsi_step = rsi.add_parser("step", parents=[fmt], help="Run one or more recursive self-improvement generations.")
    rsi_step.add_argument("name", help="Experiment name.")
    rsi_step.add_argument("--generations", type=int, default=1, help="Number of generations to run.")

    rsi.add_parser("status", parents=[fmt], help="Show active method revision and blind budget.").add_argument("name")
    rsi.add_parser("lineage", parents=[fmt], help="Show sanitized generation lineage.").add_argument("name")
    rsi_audit = rsi.add_parser("audit", parents=[fmt], help="Run Zone C sealed audit suite.")
    rsi_audit.add_argument("name", help="Experiment name.")
    rsi_audit.add_argument("--compare-baseline", action="store_true",
                           help="Also evaluate the initial V0 baseline commit.")
    rsi.add_parser("list", parents=[fmt], help="List configured RSI experiments.")

    return root


def cursor(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a nonnegative event sequence") from None
    if not 0 <= number <= 2**63 - 1:
        raise argparse.ArgumentTypeError("expected a nonnegative event sequence")
    return number


def as_json(data, *, indent: int | None = None) -> None:
    print(json.dumps(data, ensure_ascii=True, indent=indent), flush=True)


def render_table(rows: list[dict]) -> None:
    columns = (
        ("REPO", "repo"), ("TASK/ROLE", "selector"), ("PROVIDER", "provider"), ("MODEL", "model"),
        ("STATE", "state"), ("LAST WAKE", "last_wake"),
    )
    table = [[label for label, _ in columns]]
    for row in rows:
        model_display = row.get("model") or row.get("effective_model") or "native default"
        table.append([str(model_display if key == "model" else row.get(key) or "-") for _, key in columns])
    widths = [max(map(len, col)) for col in zip(*table)]
    for row in table:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())
    if not rows:
        print("No roles registered.")


def show_event(event: dict) -> None:
    kind = event.get("event", event.get("kind", "event"))
    payload = event.get("payload") or {}
    delta = payload.get("delta")
    if isinstance(delta, str):
        print(printable(delta), end="", flush=True)
    else:
        message = ""
        if kind == "turn.queued":
            message = str(payload.get("text", ""))
        elif kind == "item.completed" and isinstance(payload.get("item"), dict):
            item = payload["item"]
            if item.get("type") == "agentMessage":
                message = item.get("text", "")
        elif kind == "approval.requested":
            message = f"Decision needed for {payload.get('id', '')}"
        elif "reason" in payload:
            message = str(payload["reason"])
        if kind.endswith((".completed", ".failed", ".interrupted")):
            print()
        print(f"[{event.get('seq', event.get('sequence', '?'))}] {kind}", flush=True)
        if message:
            print(printable(message), flush=True)


def printable(text: str) -> str:
    return "".join(character for character in text if character.isprintable() or character in "\n\t")


def show(data, json_output: bool = False) -> None:
    if json_output:
        as_json(data)
    elif isinstance(data, dict) and "selector" in data:
        print(f"{data['selector']}  {data.get('provider', '')}  {data.get('state', '')}")
        if data.get("model"):
            print(f"Model  {printable(data['model'])}")
        if data.get("assignment"):
            print(f"Assignment  {printable(data['assignment'])}")
        if data.get("native_id"):
            print(f"Native conversation  {data['native_id']}")
        worktree = data.get("worktree") or {}
        if data.get("workspace_root"):
            print(f"Workspace  {data['workspace_root']}")
            for checkout in data["worktrees"]:
                print(f"  {checkout['repo']}  {checkout['path']}")
        elif worktree.get("path"):
            branch_info = f"  [{worktree['branch']}]" if worktree.get("branch") else ""
            print(f"Worktree  {worktree['path']}{branch_info}")
        changes = data.get("changes")
        remainder = {k: v for k, v in data.items() if k in ("turn", "access_enforced", "history_error")}
        if changes:
            remainder["changes"] = changes
        if remainder:
            as_json(remainder, indent=2)
    else:
        as_json(data, indent=2)


def choose(label: str, options: list[str]) -> str:
    for number, option in enumerate(options, start=1):
        print(f"  {number}. {option}")
    while True:
        value = input(f"{label} [1-{len(options)}] (1) ").strip() or "1"
        if value.isascii() and value.isdecimal() and len(value) < 12:
            index = int(value) - 1
            if 0 <= index < len(options):
                return options[index]
        print("Enter one of the listed numbers.", file=sys.stderr)


def _choose_model_cli(provider: str) -> str | None:
    options = ["provider default", *PROVIDER_MODELS.get(provider, ()), "custom model ID"]
    picked = choose(f"Model ({provider})", options)
    if picked == "provider default":
        return None
    if picked == "custom model ID":
        return input(f"Custom {provider} model ID ").strip() or None
    return picked


def picker(client: Client) -> tuple[str, dict]:
    if not sys.stdin.isatty():
        raise OrchestrateError("The picker requires a terminal. Pass TASK/ROLE to stagehands up.")
    options = ["Create a role", *(row["selector"] for row in client.call("ps"))]
    existing = choose("Role", options)
    if existing != options[0]:
        return existing, {}
    repos = client.call("repo.list")
    if not repos:
        name = input("Repository alias ").strip()
        path = input("Path to Git repository ").strip()
        client.call("repo.add", {"alias": name, "path": str(Path(path).expanduser().resolve())})
        repos = [{"alias": name}]
    task = input("Task (existing or new) ").strip()
    role = input("Role name (implementer) ").strip() or "implementer"
    provider = choose("Provider", list(PROVIDERS))
    repo = choose("Repository", [row["alias"] for row in repos])
    checkout = choose("Checkout", ["new", "existing", "registered path"])
    if checkout == "registered path":
        checkout = str(Path(input("Worktree path ").strip()).expanduser().resolve())
    model = _choose_model_cli(provider)
    prompt = input("Assignment (optional) ").strip()
    fields = {"repo": repo, "provider": provider, "worktree": checkout}
    if model:
        fields["model"] = model
    selector = f"{task}/{role}"
    equivalent = ["stagehands", "up", selector]
    for key, value in fields.items():
        equivalent.extend((f"--{key}", value))
    if prompt:
        fields["assignment"] = prompt
        equivalent.extend(("--assignment", prompt))
    print(shlex.join(equivalent))
    return selector, fields


def doctor(client: Client) -> dict:
    tools = {}
    for name in ("git", "codex", "claude", "gemini", "tmux", "gh", "skylos"):
        exe = shutil.which(name)
        version = None
        if exe:
            try:
                result = subprocess.run(
                    [exe, "-V" if name == "tmux" else "--version"], capture_output=True, text=True, timeout=5
                )
                if result.returncode == 0:
                    version = result.stdout.splitlines()[0] if result.stdout else None
            except (OSError, subprocess.TimeoutExpired):
                pass
        tools[name] = {"path": exe, "version": version}
    try:
        with tempfile.TemporaryDirectory(prefix="stagehands-", dir="/tmp") as directory:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.bind(os.fspath(Path(directory) / "probe"))
        socket_support = {"available": True}
    except OSError as error:
        socket_support = {"available": False, "error": str(error)}
    try:
        daemon = client.call("daemon.status", autostart=False)
    except DaemonUnavailable:
        daemon = {"state": "stopped"}
    report = {
        "version": VERSION, "state_path": str(client.state), "socket": str(client.path),
        "unix_socket": socket_support, "daemon": daemon, "tools": tools,
    }
    report["warnings"] = doctor_warnings(report)
    return report


def _detect_provider(explicit: str | None) -> str:
    if explicit:
        return explicit
    default = os.environ.get("STAGEHANDS_DEFAULT_PROVIDER", "").strip().lower()
    if default in PROVIDERS:
        return default
    for candidate in ("claude", "codex", "gemini"):
        if shutil.which(candidate):
            return candidate
    raise OrchestrateError(
        "No supported provider CLI (claude, codex, or gemini) was found on PATH. Install one or pass --provider."
    )


def _parse_agent_specs(raw: str) -> list[dict]:
    """Parse 'claude,codex,gemini', 'claude:sonnet,codex:gpt-5.4', or 'impl:codex:gpt-5.3-codex,rev:claude:opus'."""
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise OrchestrateError("Pass at least one provider in --agents (e.g. --agents claude,codex,gemini).")
    specs: list[dict] = []
    counts: dict[str, int] = {}
    used_names: set[str] = set()
    for item in items:
        parts = [piece.strip() for piece in item.split(":")]
        model = None
        if len(parts) == 1:
            provider = parts[0]
            counts[provider] = counts.get(provider, 0) + 1
            name = f"{provider}-{counts[provider]}"
        elif len(parts) == 2:
            if parts[0] in PROVIDERS:
                provider, model = parts[0], parts[1] or None
                counts[provider] = counts.get(provider, 0) + 1
                name = f"{provider}-{counts[provider]}"
            else:
                name, provider = parts[0], parts[1]
        elif len(parts) == 3:
            name, provider, model = parts[0], parts[1], parts[2] or None
        else:
            raise OrchestrateError(
                f"Invalid agent spec {item!r}. Use provider, provider:model, role:provider, or role:provider:model."
            )
        if provider not in PROVIDERS:
            raise OrchestrateError(f"Unknown provider {provider!r} in --agents. Choose {', '.join(PROVIDERS)}.")
        if not name or name in used_names:
            raise OrchestrateError(f"Duplicate or empty role name {name!r} in --agents.")
        used_names.add(name)
        specs.append({"name": name, "provider": provider, "model": model, "assignment": None})
    return specs


def _spawn_wizard(repo_alias: str, default_task: str | None) -> tuple[str, str, str, list[dict], bool, bool]:
    if not sys.stdin.isatty():
        raise OrchestrateError(
            "Interactive spawn requires a terminal. Pass --agents (e.g. --agents claude,codex,gemini) or --count."
        )
    suggested_task = default_task or _quick_task_label(repo_alias, None)
    task_label = input(f"Task name ({suggested_task}) ").strip() or suggested_task

    mode_options = [
        "team      — Coordinator + collaborating agents (can hand off & spawn subagents)",
        "review    — Builder + read-only reviewer(s) on the same live checkout",
        "pipeline  — Chained handoffs (Agent 1 → Agent 2 → Agent 3)",
        "parallel  — Independent worktrees (agents work separately)",
    ]
    mode = choose("How should the agents work?", mode_options).split(" ", 1)[0]
    wake = "on-handoff"
    if mode != "parallel":
        wake = choose("Handoff wake mode", ["on-handoff (automatic relay)", "manual (wait for your U key)"]).split(" ", 1)[0]

    min_count = 2 if mode in ("review", "pipeline") else 1
    default_count = 2
    while True:
        raw_count = input(f"How many agents / tmux panes? [{min_count}-16] ({default_count}) ").strip() or str(default_count)
        if raw_count.isascii() and raw_count.isdecimal() and min_count <= int(raw_count) <= 16:
            count = int(raw_count)
            break
        print(f"Enter a number between {min_count} and 16.", file=sys.stderr)

    provider_labels = [
        f"{p} ({'installed' if shutil.which(p) else 'not on PATH'})" for p in PROVIDERS
    ]
    default_role_names = {
        "team": ("lead", "worker", "reviewer", "tester"),
        "review": ("implementer", "reviewer", "auditor"),
        "pipeline": ("planner", "implementer", "reviewer", "tester"),
        "parallel": (),
    }[mode]

    roles: list[dict] = []
    used: set[str] = set()
    for idx in range(1, count + 1):
        print(f"\nAgent {idx}/{count}:")
        picked = choose("Provider", provider_labels)
        provider = picked.split(" ", 1)[0]
        model = _choose_model_cli(provider)
        suggested_role = (
            default_role_names[idx - 1]
            if idx - 1 < len(default_role_names) and default_role_names[idx - 1] not in used
            else f"{provider}-{idx}"
        )
        while True:
            role_name = input(f"Role name ({suggested_role}) ").strip() or suggested_role
            if role_name not in used:
                used.add(role_name)
                break
            print(f"Role name {role_name!r} is already used in this task.", file=sys.stderr)
        roles.append({"name": role_name, "provider": provider, "model": model, "assignment": None})

    if mode == "parallel":
        prompt_style = choose("Prompting", [
            "One shared prompt for all agents",
            "Separate prompt per agent",
            "Skip for now (prompt inside board with S)",
        ])
        if prompt_style.startswith("One shared"):
            shared = input("Shared prompt: ").strip() or None
            for role in roles:
                role["assignment"] = shared
        elif prompt_style.startswith("Separate"):
            for role in roles:
                role["assignment"] = input(f"Prompt for {role['name']} (optional): ").strip() or None
    else:
        lead_prompt = input(f"\nInitial prompt for {roles[0]['name']} (optional): ").strip() or None
        roles[0]["assignment"] = lead_prompt
        for role in roles[1:]:
            extra = input(f"Standing instructions for {role['name']} (optional): ").strip() or None
            role["assignment"] = extra

    start_now = (input("\nStart now? [Y/n] ").strip().lower() or "y") in ("y", "yes")
    open_board = (input("Open tmux board now? [Y/n] ").strip().lower() or "y") in ("y", "yes")
    return task_label, mode, wake, roles, start_now, open_board


def _wire_spawn_collaboration(
    client: Client,
    task_label: str,
    repo_alias: str,
    mode: str,
    wake: str,
    role_specs: list[dict],
    worktree: str,
    start_now: bool,
) -> tuple[list[dict], list[dict]]:
    """Create roles, checkouts, collaboration links, and optionally start entry roles."""
    selectors = [f"{task_label}/{spec['name']}" for spec in role_specs]
    links_to_create: list[tuple[str, str]] = []
    if mode == "review" and len(selectors) >= 2:
        lead = selectors[0]
        for reviewer in selectors[1:]:
            links_to_create.append((lead, reviewer))
            links_to_create.append((reviewer, lead))
    elif mode == "pipeline" and len(selectors) >= 2:
        for src, dst in zip(selectors, selectors[1:]):
            links_to_create.append((src, dst))
    elif mode == "team" and len(selectors) >= 2:
        lead = selectors[0]
        for member in selectors[1:]:
            links_to_create.append((lead, member))
            links_to_create.append((member, lead))
        for src, dst in zip(selectors[1:], selectors[2:]):
            links_to_create.append((src, dst))

    outgoing_by_role: dict[str, list[str]] = {sel: [] for sel in selectors}
    for src, dst in links_to_create:
        outgoing_by_role[src].append(dst)

    created = []
    for index, (spec, selector) in enumerate(zip(role_specs, selectors)):
        add_payload: dict = {"selector": selector, "provider": spec["provider"]}
        if mode == "review" and index > 0:
            add_payload["checkout_of"] = selectors[0]
            add_payload["access"] = "read"
        else:
            add_payload["repo"] = repo_alias
            add_payload["worktree"] = worktree
        if spec.get("model"):
            add_payload["model"] = spec["model"]

        assignment = spec.get("assignment")
        peers = outgoing_by_role[selector]
        if mode != "parallel":
            hints = [f"You are {selector} in stagehands task {task_label!r} (mode: {mode})."]
            if peers:
                hints.append(
                    "Linked teammates you can hand off to via stagehands_handoff: " + ", ".join(peers) + "."
                )
            if mode == "team" and index == 0:
                hints.append(
                    "You can delegate to teammates via stagehands_handoff or dynamically create new specialists "
                    "using stagehands_spawn_subagent (and set handoff_to so subagents pass work to other agents)."
                )
            elif mode == "review" and index > 0:
                hints.append(
                    f"You have read-only access to {selectors[0]}'s live checkout. Inspect the changes and "
                    f"hand off clear findings back to {selectors[0]} via stagehands_handoff."
                )
            elif mode == "review" and index == 0 and peers:
                hints.append(
                    f"When your implementation is ready, hand it off to {peers[0]} via stagehands_handoff."
                )
            collab_footer = "\n".join(hints)
            assignment = f"{assignment}\n\n[Stagehands collaboration]\n{collab_footer}" if assignment else collab_footer
        if assignment:
            add_payload["assignment"] = assignment

        created.append(client.call("role.add", add_payload))

    created_links = []
    wake_targets: set[str] = set()
    for src, dst in links_to_create:
        created_links.append(client.call("link", {"source": src, "target": dst, "wake_policy": wake}))
        if wake == "on-handoff":
            wake_targets.add(dst)
    for target in sorted(wake_targets):
        client.call("role.activation", {"selector": target, "mode": "on_event"})

    if start_now:
        # In parallel mode start everyone; in linked auto-wake modes start the entry role(s) so downstream waits for handoffs.
        to_start = selectors if (mode == "parallel" or wake == "manual") else [selectors[0]]
        started_map = {sel: client.call("session.up", {"selector": sel}) for sel in to_start}
        created = [started_map.get(row["selector"], row) for row in created]

    return created, created_links


def _quick_task_label(repo_alias: str, branch_name: str | None) -> str:
    if branch_name:
        cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", branch_name).strip("-_")
        if cleaned and cleaned[0].isalnum():
            return cleaned[:64]
    suffix = secrets.token_hex(2)
    base = repo_alias[:59]
    return f"{base}-{suffix}"


def present_events(client: Client, args: dict, *, jsonl: bool) -> None:
    for event in client.watch(args):
        if jsonl:
            as_json(event)
        else:
            show_event(event)


def execute(client: Client, args: argparse.Namespace) -> int | None:
    fields = vars(args)
    cmd = args.command
    action = fields.get("action")
    json_output = args.json
    if cmd in ("board", "tui"):
        from .terminal import board

        board(args.task, detach=args.detach, max_panes=args.panes)
        return
    if cmd == "doctor":
        if args.fix and not shutil.which("tmux"):
            ensure_tmux(interactive=not args.yes, auto_install=args.yes)
        report = doctor(client)
        if json_output:
            as_json(report)
        else:
            for line in format_doctor(report):
                print(line)
        return
    if cmd == "daemon":
        if action == "start":
            result = client.start()
        elif action == "stop":
            result = client.stop()
        else:
            try:
                result = client.call(f"daemon.{action}", autostart=False)
            except DaemonUnavailable:
                result = {"state": "stopped"}
        show(result, json_output)
        return
    if cmd == "rsi":
        import asyncio
        from .rsi import RsiController

        controller = RsiController(client.state)
        if action == "list":
            result = controller.list_experiments()
            if json_output:
                as_json(result)
            elif not result:
                print("No RSI experiments configured.")
            else:
                for row in result:
                    print(
                        f"{row['name']}  gen={row['generation']}  active={row['active_commit'][:12]}  "
                        f"promoted={row['promoted_count']}  blind_queries={row['blind_queries_used']}"
                    )
            return
        if action == "init":
            blind_judge = None
            if args.blind_judge_provider:
                blind_judge = {
                    "provider": args.blind_judge_provider,
                    "model": args.blind_judge_model,
                    "rubric": args.blind_judge_rubric,
                }
            result = asyncio.run(controller.init_experiment(
                args.name,
                args.repo,
                repo_alias=args.repo_alias,
                workflow_file=args.workflow_file,
                entry_role=args.entry_role,
                proposer_role=args.proposer_role,
                dev_command=args.dev_command,
                blind_command=args.blind_command,
                audit_command=args.audit_command,
                blind_judge=blind_judge,
                min_margin=args.min_margin,
                require_dev_pass=args.require_dev_pass,
                blind_budget=args.blind_budget,
            ))
            show(result, json_output)
            return
        if action == "step":
            results = asyncio.run(controller.step(args.name, generations=args.generations))
            if json_output:
                as_json(results[0] if len(results) == 1 else results)
            else:
                for entry in results:
                    verdict = "PROMOTED" if entry["promoted"] else "REJECTED"
                    print(
                        f"gen-{entry['generation']}  {verdict}  ({entry['reason']})  "
                        f"{entry['parent_commit'][:12]} -> {entry['candidate_commit'][:12]}"
                    )
            return
        if action == "status":
            show(controller.status(args.name), json_output)
            return
        if action == "lineage":
            entries = controller.lineage(args.name)
            if json_output:
                as_json(entries)
            elif not entries:
                print("No generations recorded yet.")
            else:
                for entry in entries:
                    verdict = "PROMOTED" if entry["promoted"] else "REJECTED"
                    print(
                        f"gen-{entry['generation']}  {verdict}  ({entry['reason']})  "
                        f"{entry['candidate_commit'][:12]}"
                    )
            return
        if action == "audit":
            result = asyncio.run(controller.audit(args.name, compare_baseline=args.compare_baseline))
            show(result, json_output)
            return
    if cmd == "workflow":
        path = args.file.expanduser()
        if action == "init":
            result = write_template(path, repo=args.repo)
            if json_output:
                as_json({"file": str(result)})
            else:
                print(f"Created {result}")
            return
        workflow = load_workflow(path, repo=args.repo)
        result = client.call("workflow.apply", workflow.as_payload())
        if json_output:
            as_json(result)
        else:
            print(f"Workflow {result['task']}")
            for agent in result["roles"]:
                repos = ", ".join([agent["repo"], *agent.get("extra_repos", [])])
                print(f"  {agent['selector']}  {agent['provider']}  {repos}")
            for link in result["handoffs"]:
                print(f"  {link['source']} → {link['target']}  {link['wake_policy']}")
            print(f"Open the board with stagehands board {result['task']}.")
        return
    if cmd == "ps":
        rows = client.call("ps")
        if args.watch and args.json and not args.jsonl:
            raise OrchestrateError("Use --jsonl for a live stream.")
        if args.jsonl:
            as_json({"v": 1, "event": "ps.snapshot", "roles": rows})
        elif json_output:
            as_json(rows)
        else:
            render_table(rows)
        if args.watch:
            for event in client.watch({"follow": True, "after": 0}):
                if args.jsonl:
                    as_json(event)
                    continue
                if not event.get("event", "").startswith(("session.", "turn.", "approval.", "role.", "task.")):
                    continue
                current = client.call("ps")
                if current != rows:
                    rows = current
                    render_table(rows)
        return
    if cmd == "watch":
        if json_output and not args.follow:
            as_json(list(client.watch({"selector": args.selector, "after": args.after, "follow": False})))
        elif json_output:
            raise OrchestrateError("Use --jsonl for a live stream.")
        else:
            present_events(
                client, {"selector": args.selector, "after": args.after, "follow": args.follow},
                jsonl=args.jsonl,
            )
        return
    if cmd == "needs":
        rows = client.call("roles.needs", {"task": args.task})
        if json_output:
            as_json(rows)
        elif rows:
            for row in rows:
                print(f"{row['selector']}  {row['attention']}")
        else:
            print("No roles need attention.")
        return
    if cmd == "spawn":
        repo_path = args.path.expanduser().resolve()
        repo = client.call("repo.ensure", {"path": str(repo_path)})
        start_now = args.start
        open_board = args.open_board
        mode = args.mode or "parallel"
        wake = args.wake
        if args.agents:
            if args.count is not None:
                raise OrchestrateError("Use either --agents or --count, not both.")
            task_label = args.task or _quick_task_label(repo["alias"], None)
            role_specs = _parse_agent_specs(args.agents)
            for spec in role_specs:
                if not spec.get("model") and args.model:
                    spec["model"] = args.model
        elif args.count is not None:
            if not 1 <= args.count <= 16:
                raise OrchestrateError("--count must be between 1 and 16.")
            provider = _detect_provider(args.provider)
            task_label = args.task or _quick_task_label(repo["alias"], None)
            role_specs = [
                {"name": f"{provider}-{i}", "provider": provider, "model": args.model, "assignment": None}
                for i in range(1, args.count + 1)
            ]
        else:
            if json_output:
                raise OrchestrateError("Pass --agents or --count when using --json with spawn.")
            task_label, mode, wake, role_specs, start_now, open_board = _spawn_wizard(repo["alias"], args.task)

        if args.prompt:
            if mode == "parallel":
                for spec in role_specs:
                    spec["assignment"] = args.prompt
            elif role_specs:
                role_specs[0]["assignment"] = args.prompt

        existing_tasks = {entry["label"] for entry in client.call("task.list", {"include_archived": True})}
        if task_label not in existing_tasks:
            client.call("task.new", {"label": task_label})

        created, created_links = _wire_spawn_collaboration(
            client, task_label, repo["alias"], mode, wake, role_specs, args.worktree, start_now,
        )

        summary = {
            "task": task_label, "repo": repo["alias"], "mode": mode, "wake": wake,
            "roles": created, "links": created_links, "started": start_now,
        }
        if json_output:
            as_json(summary)
        else:
            print(f"Spawned {len(created)} role(s) in task {task_label} (repo {repo['alias']}, mode {mode}):")
            for item in created:
                model_label = item.get("model") or "default"
                print(f"  {item['selector']}  {item['provider']} ({model_label})  {item.get('state', 'unstarted')}")
            for link in created_links:
                print(f"  link {link['source']} → {link['target']}  ({link['wake_policy']})")
            if not open_board:
                panes_flag = f" --panes {args.panes or len(created)}" if len(created) > 6 or args.panes is not None else ""
                print(f"Open the board with: stagehands board {task_label}{panes_flag}")
        if open_board:
            from .terminal import board

            pane_count = args.panes if args.panes is not None else len(created)
            try:
                board(task_label, max_panes=pane_count)
            except OrchestrateError as error:
                if not shutil.which("tmux"):
                    print(f"stagehands: warning: {error}", file=sys.stderr)
                    return
                raise
        return
    if cmd == "subagent":
        payload = {
            "parent": args.parent,
            "name": args.name,
            "prompt": args.prompt,
            "checkout": args.checkout,
            "wake": args.wake,
        }
        for key in ("provider", "model", "handoff_to"):
            if fields.get(key) is not None:
                payload[key] = fields[key]
        result = client.call("role.spawn_subagent", payload)
        show(result, json_output)
        return
    if cmd == "team-status":
        result = client.call("team.status", {"selector": args.selector})
        if json_output:
            as_json(result)
        else:
            print(f"Task {result['task']} (self: {result['self']})")
            for row in result["roles"]:
                print(f"  {row['selector']}  {row['provider']}  {row['access']}  {row['state']}")
            for link in result["links"]:
                print(f"  {link['source']} → {link['target']}  ({link['wake_policy']})")
        return
    if cmd == "broadcast":
        payload = {"text": args.message}
        if args.task:
            payload["task"] = args.task
        if args.selectors:
            payload["selectors"] = args.selectors
        result = client.call("task.broadcast", payload)
        if json_output:
            as_json(result)
        else:
            for item in result:
                print(f"{item['selector']}  {item['action']}")
        return
    if cmd in ("quick", "add"):
        repo_path = args.path.expanduser().resolve()
        repo = client.call("repo.ensure", {"path": str(repo_path)})
        provider = _detect_provider(args.provider)
        task_label = args.task or _quick_task_label(repo["alias"], args.branch_name)
        selector = f"{task_label}/{args.role}"
        up_payload = {
            "selector": selector,
            "repo": repo["alias"],
            "provider": provider,
            "worktree": args.worktree,
        }
        for key in ("prompt", "model", "base_ref", "branch_name"):
            if fields.get(key) is not None:
                up_payload[key] = fields[key]
        result = client.call("session.up", up_payload)
        if json_output:
            as_json(result)
        else:
            show(result)
            print(f"Open the board with stagehands board {task_label}.")
        if args.open_board:
            from .terminal import board

            try:
                board(task_label)
            except OrchestrateError as error:
                if not shutil.which("tmux"):
                    print(f"stagehands: warning: {error}", file=sys.stderr)
                    print(
                        f"Your agent is running. Follow it with: stagehands watch {selector} --follow",
                        file=sys.stderr,
                    )
                    return
                raise
        elif args.follow:
            present_events(client, {"selector": selector, "follow": True}, jsonl=json_output)
        return
    if cmd == "up":
        selectors = args.selectors
        overrides = {
            key: fields[key] for key in ("repo", "extra_repos", "provider", "profile", "worktree",
                                        "prompt", "model", "assignment", "base_ref", "branch_name")
            if fields[key] is not None
        }
        if not selectors:
            if overrides or json_output:
                raise OrchestrateError("Pass TASK/ROLE to use flags or JSON with up.")
            selector, overrides = picker(client)
            selectors = [selector]
        if len(selectors) > 1 and (overrides or args.follow):
            raise OrchestrateError("Use per-role options with one role at a time.")
        if len(selectors) == 1 and "repo" not in overrides and "provider" in overrides:
            existing = {row["selector"] for row in client.call("ps")}
            if selectors[0] not in existing:
                try:
                    ensured = client.call("repo.ensure", {"path": str(Path.cwd().resolve())})
                    overrides["repo"] = ensured["alias"]
                except OrchestrateError:
                    pass
        results = [client.call("session.up", {"selector": selector, **overrides}) for selector in selectors]
        if json_output:
            as_json(results[0] if len(results) == 1 else results)
        else:
            for result in results:
                show(result)
        if args.follow:
            present_events(client, {"selector": selectors[0], "follow": True}, jsonl=json_output)
        return

    payload = {key: value for key, value in fields.items() if key not in ("command", "action", "json")
               and value is not None}
    if cmd == "repo" and action == "add":
        payload["path"] = str(args.path.expanduser().resolve())
    if cmd in ("repo", "task", "role", "session", "automation"):
        op = f"{cmd}.{action}"
    elif cmd in ("review", "usage", "run"):
        op = f"role.{cmd}"
    elif cmd in ("link", "unlink", "links", "handoff", "inbox"):
        op = cmd
        if cmd == "handoff":
            payload["evidence"] = {key: payload.pop(key) for key in ("diff", "repo", "files", "test_result", "ci_url")
                                   if key in payload}
    elif cmd == "approvals":
        op = "approvals.list"
    elif cmd in ("approve", "deny"):
        op, payload = "approvals.resolve", {"approval_id": args.id, "decision": cmd}
    else:
        op = f"session.{cmd}"
    if cmd == "send":
        payload["text"] = sys.stdin.read() if args.stdin else args.message
        payload.pop("stdin", None)
        payload.pop("message", None)
    for local in ("print_command", "follow", "detach"):
        payload.pop(local, None)
    result = client.call(op, payload)
    if cmd == "run":
        if json_output:
            as_json(result)
        else:
            if result["output"]:
                print(printable(result["output"]), end="" if result["output"].endswith("\n") else "\n")
            status = "timed out" if result["timed_out"] else f"exit {result['exit_code']}"
            print(f"{args.selector}  {status}")
        code = result["exit_code"]
        return 124 if result["timed_out"] else 128 - code if code < 0 else code
    if cmd == "review" and not json_output:
        from .review import review_summary

        for line in review_summary(result):
            print(printable(line))
        if result.get("diff"):
            print()
            print(printable(result["diff"]), end="" if result["diff"].endswith("\n") else "\n")
    elif cmd == "usage" and not json_output:
        from .usage import usage_summary

        for line in usage_summary(result):
            print(printable(line))
    elif cmd == "native" and not json_output:
        print(result["command"])
    elif cmd == "history" and not json_output:
        for event in result:
            show_event(event)
    elif cmd == "inspect" and not json_output:
        as_json(result, indent=2)
    else:
        show(result, json_output)
    if cmd == "resume" and (args.follow or (sys.stdout.isatty() and not args.detach and not json_output)):
        present_events(client, {"selector": args.selector, "follow": True}, jsonl=json_output)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments and sys.stdin.isatty() and sys.stdout.isatty():
        arguments = ["board"]
    args = parser().parse_args(arguments)
    try:
        return execute(Client(home()), args) or 0
    except (OrchestrateError, OSError, EOFError) as error:
        print(f"stagehands: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
