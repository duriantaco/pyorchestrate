import argparse
import json
from pathlib import Path
import shutil
import sys

from .board import show_board
from .errors import OrchestrateError
from .sessions import AGENTS, SessionManager, state_home
from .team import load_team


def add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")


def positive_int(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="stagehands", description="Run coding agents in tmux.")
    commands = parser.add_subparsers(dest="action", required=True)

    new = commands.add_parser(
        "new", help="Create a workspace and launch a detached session.",
        usage="stagehands new NAME [options] [-- COMMAND [ARG ...]]",
    )
    new.add_argument("name")
    new.add_argument("--repo", type=Path, default=Path("."), help="Repository or directory to use.")
    new.add_argument("--base", help="Git ref to branch from. Defaults to HEAD.")
    new.add_argument("--in-place", action="store_true", help="Run in the supplied directory.")
    new.add_argument("--agent", choices=AGENTS, help="Launch the selected agent CLI.")
    new.add_argument("--prompt", help="Give the agent an initial prompt.")
    add_json_flag(new)

    list_sessions = commands.add_parser("list", aliases=["ls"], help="List saved sessions.")
    add_json_flag(list_sessions)

    for action, help_text in (
        ("status", "Show a session and its agent process status."),
        ("start", "Launch a fresh process in an existing workspace."),
        ("stop", "Close a session's tmux windows and keep its workspace."),
    ):
        operation = commands.add_parser(action, help=help_text)
        operation.add_argument("session", metavar="NAME_OR_ID")
        add_json_flag(operation)

    attach = commands.add_parser("attach", help="Open the agent terminal.")
    attach.add_argument("session", metavar="NAME_OR_ID")
    attach.add_argument("--shell", action="store_true", help="Open a companion shell.")

    capture = commands.add_parser("capture", aliases=["logs"], help="Read the agent terminal.")
    capture.add_argument("session", metavar="NAME_OR_ID")
    capture.add_argument("--lines", type=positive_int, default=80, help="Maximum lines to print.")

    send = commands.add_parser("send", help="Paste text into the agent terminal.")
    send.add_argument("session", metavar="NAME_OR_ID")
    send.add_argument("--no-enter", action="store_true", help="Paste without pressing Enter.")
    send.add_argument("text", help="Text to paste. Use '-' to read from stdin.")

    remove = commands.add_parser("remove", help="Stop a session and remove its managed worktree.")
    remove.add_argument("session", metavar="NAME_OR_ID")

    gate = commands.add_parser("gate", help="Run the local Skylos gate in a workspace.")
    gate.add_argument("session", metavar="NAME_OR_ID")
    gate.add_argument("--base", help="Compare against this Git ref instead of the saved base.")

    board = commands.add_parser("board", help="View a tiled tmux preview of agent terminals.")
    board.add_argument("sessions", metavar="NAME_OR_ID", nargs="*")

    team = commands.add_parser("team", help="Launch the agents in a TOML manifest.")
    team.add_argument("manifest", type=Path)
    view = team.add_mutually_exclusive_group()
    view.add_argument("--plan", action="store_true", help="Show assignments without launching.")
    view.add_argument("--board", action="store_true", help="Open the board after launching.")
    return parser


def print_session(session: dict, as_json: bool, *, show_task: bool = False) -> None:
    if as_json:
        print(json.dumps(session))
        return
    status = session["status"]
    if session["exit_code"] is not None:
        status += f" ({session['exit_code']})"
    branch = f" [{session['branch']}]" if session["branch"] else ""
    print(f"{session['name']}\t{session['agent']}\t{status}\t{session['path']}{branch}")
    if show_task:
        if session["role"]:
            print(f"Role  {session['role']}")
        if session["task"]:
            print(session["task"])


def run_team(manager: SessionManager, manifest: Path, plan: bool, board: bool) -> None:
    team = load_team(manifest)
    if plan:
        print(f"Repository  {team.repo}\nBase  {team.base or 'HEAD'}")
        if team.setup:
            print(f"Workspace setup  {team.setup}")
        for assignment in team.agents:
            print(f"\n{assignment.name}  [{assignment.agent}]")
            if assignment.role:
                print(f"Role  {assignment.role}")
            print(assignment.task)
            for filename in assignment.context_files:
                if filename != team.setup:
                    print(f"  {filename}")
        return
    if board and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise OrchestrateError("--board requires an interactive terminal.")
    for provider in dict.fromkeys(assignment.agent for assignment in team.agents):
        if shutil.which(provider) is None:
            raise OrchestrateError(f"Executable not found: {provider}")

    active = {session["name"] for session in manager.list()}
    conflicts = [assignment.name for assignment in team.agents if assignment.name in active]
    if conflicts:
        raise OrchestrateError(f"Sessions already exist: {', '.join(conflicts)}")

    started = []
    for assignment in team.agents:
        try:
            session = manager.new(
                assignment.name,
                team.repo,
                base=team.base,
                agent=assignment.agent,
                prompt=assignment.prompt,
                context_files=assignment.context_files,
                task=assignment.task,
                role=assignment.role,
            )
        except (OrchestrateError, OSError) as error:
            raise OrchestrateError(f"Could not launch {assignment.name}. {error}") from error
        started.append(session)
        print_session(session, False)
    if board:
        show_board(manager.store.home, started)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command: tuple[str, ...] = ()
    parser = build_parser()
    if args and args[0] == "new" and "--" in args:
        separator = args.index("--")
        command = tuple(args[separator + 1 :])
        args = args[:separator]
        if not command:
            parser.error("expected a command after --")
    options = parser.parse_args(args)

    try:
        home = state_home()
        manager = SessionManager(home)
        action = options.action
        if action == "new":
            session = manager.new(
                options.name,
                options.repo,
                in_place=options.in_place,
                base=options.base,
                agent=options.agent,
                command=command,
                prompt=options.prompt,
                task=options.prompt,
            )
            print_session(session, options.json)
        elif action in ("list", "ls"):
            sessions = manager.list()
            if options.json:
                print(json.dumps(sessions))
            elif not sessions:
                print("No sessions.")
            else:
                for session in sessions:
                    print_session(session, False)
        elif action == "attach":
            manager.attach(options.session, shell=options.shell)
        elif action in ("capture", "logs"):
            sys.stdout.write(manager.capture(options.session, options.lines))
        elif action == "send":
            message = sys.stdin.read() if options.text == "-" else options.text
            manager.send(options.session, message, enter=not options.no_enter)
        elif action == "remove":
            manager.remove(options.session)
            print(f"Removed session {options.session}.")
        elif action == "gate":
            return manager.gate(options.session, options.base)
        elif action == "board":
            show_board(home, manager.list(options.sessions))
        elif action == "team":
            run_team(manager, options.manifest, options.plan, options.board)
        else:
            operation = {"status": manager.status, "start": manager.start, "stop": manager.stop}
            print_session(operation[action](options.session), options.json, show_task=action == "status")
    except BrokenPipeError:
        return 1
    except (OrchestrateError, OSError) as error:
        print(f"stagehands: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
