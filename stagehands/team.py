"""Load named agent assignments and their repository context from TOML."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import tomllib
from shlex import quote

from .errors import OrchestrateError
from .sessions import AGENTS, SESSION_NAME


@dataclass(frozen=True)
class Assignment:
    name: str
    agent: str
    task: str
    prompt: str
    context_files: tuple[str, ...]
    role: str | None


@dataclass(frozen=True)
class Team:
    repo: Path
    base: str | None
    agents: tuple[Assignment, ...]
    setup: str | None


def _check_fields(data: dict, allowed: set[str], location: str) -> None:
    unknown = data.keys() - allowed
    if unknown:
        raise OrchestrateError(f"Unknown field in {location}: {', '.join(sorted(unknown))}")


def _required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise OrchestrateError(f"{field} must be a non-empty string.")
    return value


def _context_paths(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise OrchestrateError(f"{field} must be an array of repository-relative file paths.")

    paths = []
    for item in value:
        filename = _required_text(item, field)
        path = PurePosixPath(filename)
        if path.is_absolute() or not path.parts or ".." in path.parts or not filename.isprintable():
            raise OrchestrateError(f"{field} must use paths inside the repository: {filename!r}")
        paths.append(str(path))
    return tuple(paths)


def _assignment(
    data: object, index: int, instructions: tuple[str, ...], setup: str | None
) -> Assignment:
    label = f"agents[{index}]"
    if not isinstance(data, dict):
        raise OrchestrateError(f"{label} must be a table.")
    _check_fields(data, {"name", "agent", "role", "task", "skills"}, label)
    name = _required_text(data.get("name"), f"{label}.name")
    if not SESSION_NAME.fullmatch(name):
        raise OrchestrateError(
            f"{label}.name must start with a letter or digit and use up to 48 "
            "letters, digits, hyphens or underscores."
        )
    agent = _required_text(data.get("agent"), f"{label}.agent")
    if agent not in AGENTS:
        raise OrchestrateError(f"{label}.agent must be one of {', '.join(AGENTS)}.")
    role = _required_text(data["role"], f"{label}.role").strip() if "role" in data else None
    if role is not None and not role.isprintable():
        raise OrchestrateError(f"{label}.role must be a single line of text.")
    task = _required_text(data.get("task"), f"{label}.task").strip()
    skills = _context_paths(data.get("skills", []), f"{label}.skills")

    sections = [f"Your Stagehands session is named {name}."]
    if role:
        sections.append(f"Your role is {role}.")
    if instructions:
        files = "\n".join(f"- {path}" for path in instructions)
        sections.append(f"Read and follow these repository instructions first:\n{files}")
    if skills:
        files = "\n".join(f"- {path}" for path in skills)
        sections.append(f"Read and use these repo skills for the task:\n{files}")
    context_files = (*instructions, *skills)
    if setup:
        sections.append(
            f"From the worktree root, run {quote('./' + setup)} before starting your task. "
            "Report any setup failure before proceeding."
        )
        context_files = (*context_files, setup)
    sections.append(f"Your task:\n{task}")
    return Assignment(name, agent, task, "\n\n".join(sections), context_files, role)


def load_team(path: Path) -> Team:
    """Read and validate a team manifest before starting any agents."""
    path = path.expanduser().resolve()
    try:
        with path.open("rb") as manifest:
            data = tomllib.load(manifest)
    except (OSError, ValueError) as error:
        raise OrchestrateError(f"Could not load {path}: {error}") from error

    _check_fields(data, {"repo", "base", "instructions", "setup", "agents"}, "team manifest")
    repo_value = _required_text(data.get("repo", "."), "repo")
    repo = (path.parent / Path(repo_value).expanduser()).resolve()
    base = _required_text(data["base"], "base") if "base" in data else None
    instructions = _context_paths(data.get("instructions", []), "instructions")
    setup = _context_paths([data["setup"]], "setup")[0] if "setup" in data else None
    entries = data.get("agents")
    if not isinstance(entries, list) or not entries:
        raise OrchestrateError("Add at least one [[agents]] entry to the team manifest.")

    agents = []
    names = set()
    for index, entry in enumerate(entries, start=1):
        assignment = _assignment(entry, index, instructions, setup)
        if assignment.name in names:
            raise OrchestrateError(f"Duplicate agent name: {assignment.name}")
        names.add(assignment.name)
        agents.append(assignment)
    return Team(repo, base, tuple(agents), setup)
