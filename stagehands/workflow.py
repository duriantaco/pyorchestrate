"""Read and write reusable agent workflows."""

from dataclasses import dataclass
import json
from pathlib import Path

from .errors import OrchestrateError
from .providers import PROVIDERS


DEFAULT_PATH = Path("stagehands.yaml")


@dataclass(frozen=True)
class WorkflowAgent:
    name: str
    provider: str
    repo: str
    prompt: str
    expected_outcome: str
    extra_repos: tuple[str, ...] = ()
    access: str = "write"
    checkout_of: str | None = None
    model: str | None = None
    base: str | None = None
    branch: str | None = None

    @property
    def assignment(self) -> str:
        return f"{self.prompt}\n\nExpected outcome:\n{self.expected_outcome}"


@dataclass(frozen=True)
class WorkflowHandoff:
    source: str
    target: str
    wake: str


@dataclass(frozen=True)
class Workflow:
    task: str
    agents: tuple[WorkflowAgent, ...]
    handoffs: tuple[WorkflowHandoff, ...]

    def as_payload(self) -> dict:
        return {
            "task": self.task,
            "agents": {
                agent.name: {
                    "provider": agent.provider, "repo": agent.repo, "prompt": agent.prompt,
                    "expected_outcome": agent.expected_outcome,
                    **({"extra_repos": list(agent.extra_repos)} if agent.extra_repos else {}),
                    **({"access": agent.access} if agent.access != "write" else {}),
                    **({"checkout_of": agent.checkout_of} if agent.checkout_of is not None else {}),
                    **({"model": agent.model} if agent.model is not None else {}),
                    **({"base": agent.base} if agent.base is not None else {}),
                    **({"branch": agent.branch} if agent.branch is not None else {}),
                }
                for agent in self.agents
            },
            "handoffs": [
                {"from": link.source, "to": link.target, "wake": link.wake} for link in self.handoffs
            ],
        }


def _mapping(value: object, allowed: set[str], field: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise OrchestrateError(f"{field} must be a mapping with text keys.")
    unknown = value.keys() - allowed
    if unknown:
        raise OrchestrateError(f"Unknown field in {field}: {', '.join(sorted(unknown))}.")
    return value


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OrchestrateError(f"{field} must be non-empty text.")
    return value.strip()


def parse_workflow(data: object, *, repo: str | None = None) -> Workflow:
    """Validate manifest data from YAML or the local daemon protocol."""
    from .store import _check_label, _role_assignment, _role_base_ref, _role_branch_name, _role_model

    manifest = _mapping(data, {"task", "repo", "agents", "handoffs"}, "workflow")
    task = manifest.get("task")
    _check_label(task, "task label")
    default_repo = manifest.get("repo", repo)
    if default_repo is not None:
        _check_label(default_repo, "repository alias")

    entries = manifest.get("agents")
    if not isinstance(entries, dict) or not entries:
        raise OrchestrateError("Add at least one named role under agents.")

    raw_agents: dict[str, dict] = {}
    for name, entry in entries.items():
        _check_label(name, "role name")
        field = f"agents.{name}"
        entry = _mapping(
            entry,
            {"provider", "repo", "prompt", "expected_outcome", "extra_repos",
             "access", "checkout_of", "model", "base", "branch"},
            field,
        )
        provider = entry.get("provider")
        if provider not in PROVIDERS:
            raise OrchestrateError(f"{field}.provider must be one of: {', '.join(PROVIDERS)}.")
        access = entry.get("access", "write")
        if access not in ("read", "write"):
            raise OrchestrateError(f"{field}.access must be read or write.")
        checkout_of = entry.get("checkout_of")
        if checkout_of is not None:
            checkout_of = _text(checkout_of, f"{field}.checkout_of")
            if checkout_of not in entries:
                raise OrchestrateError(f"{field}.checkout_of must reference a role declared under agents.")
            if checkout_of == name:
                raise OrchestrateError(f"{field}.checkout_of cannot reference itself.")
        model = _role_model(entry.get("model"))
        base = _role_base_ref(entry.get("base"))
        branch = _role_branch_name(entry.get("branch"))
        extra_repos = entry.get("extra_repos", [])
        if not isinstance(extra_repos, list):
            raise OrchestrateError(f"{field}.extra_repos must be a list of repository aliases.")
        for alias in extra_repos:
            _check_label(alias, f"{field}.extra_repos alias")
        if checkout_of is not None:
            if extra_repos:
                raise OrchestrateError(f"{field}.extra_repos cannot be combined with checkout_of.")
            if base is not None:
                raise OrchestrateError(f"{field}.base cannot be combined with checkout_of.")
            if branch is not None:
                raise OrchestrateError(f"{field}.branch cannot be combined with checkout_of.")
        raw_agents[name] = {
            "provider": provider,
            "explicit_repo": entry.get("repo"),
            "prompt": _text(entry.get("prompt"), f"{field}.prompt"),
            "expected_outcome": _text(entry.get("expected_outcome"), f"{field}.expected_outcome"),
            "extra_repos": tuple(extra_repos),
            "access": access,
            "checkout_of": checkout_of,
            "model": model,
            "base": base,
            "branch": branch,
        }

    # Validate checkout_of graph (no cycles, no sharing from multi-repo or read->write escalation)
    # and resolve inherited repositories.
    resolved_repos: dict[str, str] = {}

    def resolve_repo(name: str, seen: set[str]) -> str:
        if name in resolved_repos:
            return resolved_repos[name]
        if name in seen:
            raise OrchestrateError(f"agents.{name}.checkout_of forms a cycle.")
        seen.add(name)
        info = raw_agents[name]
        parent_name = info["checkout_of"]
        if parent_name is not None:
            parent = raw_agents[parent_name]
            if parent["extra_repos"]:
                raise OrchestrateError(
                    f"agents.{name}.checkout_of cannot share multi-repo role {parent_name}."
                )
            if parent["access"] == "read" and info["access"] == "write":
                raise OrchestrateError(
                    f"agents.{name} cannot request write access to read-only role {parent_name}."
                )
            parent_repo = resolve_repo(parent_name, seen)
            explicit = info["explicit_repo"]
            if explicit is not None:
                _check_label(explicit, "repository alias")
                if explicit != parent_repo:
                    raise OrchestrateError(
                        f"agents.{name}.repo ({explicit}) must match {parent_name}.repo ({parent_repo})."
                    )
            resolved_repos[name] = parent_repo
            return parent_repo
        agent_repo = info["explicit_repo"] if info["explicit_repo"] is not None else default_repo
        if agent_repo is None:
            raise OrchestrateError(f"Set a repository alias for agents.{name} or pass --repo when loading the workflow.")
        _check_label(agent_repo, "repository alias")
        resolved_repos[name] = agent_repo
        return agent_repo

    agents = []
    for name, info in raw_agents.items():
        field = f"agents.{name}"
        agent_repo = resolve_repo(name, set())
        aliases = [agent_repo, *info["extra_repos"]]
        if len({alias.casefold() for alias in aliases}) != len(aliases):
            raise OrchestrateError(f"{field}.extra_repos must contain distinct aliases apart from the primary repo.")
        agent = WorkflowAgent(
            name, info["provider"], agent_repo, info["prompt"], info["expected_outcome"],
            info["extra_repos"], access=info["access"], checkout_of=info["checkout_of"],
            model=info["model"], base=info["base"], branch=info["branch"],
        )
        try:
            _role_assignment(agent.assignment)
        except OrchestrateError as error:
            raise OrchestrateError(f"{field}.prompt and expected_outcome are invalid together. {error}") from error
        agents.append(agent)

    handoffs = []
    routes = set()
    links = manifest.get("handoffs", [])
    if not isinstance(links, list):
        raise OrchestrateError("handoffs must be a list.")
    for index, link in enumerate(links, start=1):
        field = f"handoffs[{index}]"
        link = _mapping(link, {"from", "to", "wake"}, field)
        source = _text(link.get("from"), f"{field}.from")
        target = _text(link.get("to"), f"{field}.to")
        if source not in entries or target not in entries:
            raise OrchestrateError(f"{field} must reference two roles declared under agents.")
        if source == target:
            raise OrchestrateError(f"{field} must connect different roles.")
        if (source, target) in routes:
            raise OrchestrateError(f"Duplicate handoff from {source} to {target}.")
        wake = link.get("wake", "manual")
        if wake not in ("manual", "on-handoff"):
            raise OrchestrateError(f"{field}.wake must be manual or on-handoff.")
        routes.add((source, target))
        handoffs.append(WorkflowHandoff(source, target, wake))
    return Workflow(task, tuple(agents), tuple(handoffs))


def _load_json_workflow(text: str):
    def unique_pairs(pairs):
        mapping = {}
        for key, value in pairs:
            if key in mapping:
                raise OrchestrateError(f"Duplicate YAML key {key!r}.")
            mapping[key] = value
        return mapping

    return json.loads(text, object_pairs_hook=unique_pairs)


def load_workflow_text(text: str, *, repo: str | None = None) -> Workflow:
    """Parse YAML workflow text with duplicate-key protection."""
    try:
        import yaml
    except ImportError as error:
        stripped = text.lstrip()
        if stripped.startswith("{"):
            try:
                data = _load_json_workflow(text)
            except ValueError as json_error:
                raise OrchestrateError(f"Invalid workflow syntax: {json_error}") from json_error
            return parse_workflow(data, repo=repo)
        raise OrchestrateError("Install stagehands with its PyYAML dependency to load a workflow.") from error

    class UniqueKeyLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            if not isinstance(node, yaml.MappingNode):
                return super().construct_mapping(node, deep=deep)
            keys = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                line = key_node.start_mark.line + 1
                if not isinstance(key, str):
                    raise OrchestrateError(f"YAML keys must be text at line {line}.")
                if key in keys:
                    raise OrchestrateError(f"Duplicate YAML key {key!r} on line {line}.")
                keys.add(key)
            return super().construct_mapping(node, deep=deep)

    try:
        data = yaml.load(text, Loader=UniqueKeyLoader)
        return parse_workflow(data, repo=repo)
    except (ValueError, RecursionError, yaml.YAMLError, OrchestrateError) as error:
        raise OrchestrateError(str(error)) from error


def load_workflow(path: Path = DEFAULT_PATH, *, repo: str | None = None) -> Workflow:
    """Read a YAML workflow and validate its roles and links."""
    path = path.expanduser().absolute()
    try:
        text = path.read_text(encoding="utf-8")
        return load_workflow_text(text, repo=repo)
    except (OSError, OrchestrateError) as error:
        raise OrchestrateError(f"Could not load {path}: {error}") from error


_TEMPLATE = """\
task: example
{repo}

agents:
  implementer:
    provider: codex
    # extra_repos: [api, docs]  # Optional. Register each additional repo first.
    prompt: |
      Fix the issue and run the relevant tests.
    expected_outcome: A proposed fix and a summary of the test results.
  reviewer:
    provider: claude
    prompt: |
      Review the existing code and identify regression risks.
    expected_outcome: A list of risks with supporting file references.

# Roles start independently. Uncomment this section to add a handoff route.
# handoffs:
#   - from: implementer
#     to: reviewer
#     wake: manual
"""


def write_template(path: Path = DEFAULT_PATH, *, repo: str | None = None) -> Path:
    """Create an editable YAML example without replacing an existing file."""
    from .store import _check_label

    path = path.expanduser().absolute()
    repo_line = "# repo: app  # Use a registered alias or pass --repo when loading."
    if repo is not None:
        _check_label(repo, "repository alias")
        repo_line = f"repo: {json.dumps(repo)}"
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(_TEMPLATE.format(repo=repo_line))
    except FileExistsError as error:
        raise OrchestrateError(f"Workflow file already exists: {path}") from error
    except OSError as error:
        raise OrchestrateError(f"Could not create {path}: {error}") from error
    return path
