"""Durable local state owned by the daemon."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .errors import OrchestrateError
from .lifecycle import DEFAULT_TIMEOUTS, copy_worktree_includes, load_repo_config, validate_timeout
from .providers import PROVIDERS
from .workspace import Workspace, _git, _git_path, _worktrees, prepare


_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_UNSET = object()

_MIGRATIONS = (
    """
    CREATE TABLE repositories (
        id TEXT PRIMARY KEY,
        alias TEXT NOT NULL UNIQUE,
        path TEXT NOT NULL,
        canonical_git_common_dir TEXT NOT NULL UNIQUE,
        remote_url TEXT,
        github_repo_id TEXT
    );
    CREATE TABLE tasks (
        id TEXT PRIMARY KEY,
        label TEXT NOT NULL UNIQUE,
        lifecycle TEXT NOT NULL DEFAULT 'active',
        automation_paused INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE task_worktrees (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        repo_id TEXT NOT NULL REFERENCES repositories(id),
        branch TEXT,
        base_ref TEXT,
        path TEXT NOT NULL,
        managed INTEGER NOT NULL,
        provisioned INTEGER NOT NULL,
        UNIQUE (task_id, path)
    );
    CREATE TABLE roles (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        name TEXT NOT NULL,
        provider TEXT NOT NULL CHECK (provider IN ('codex', 'claude')),
        profile TEXT,
        trigger_mode TEXT NOT NULL DEFAULT 'manual'
            CHECK (trigger_mode IN ('manual', 'on_event', 'disabled')),
        suspended INTEGER NOT NULL DEFAULT 0,
        active_session_id TEXT REFERENCES sessions(id),
        repo_id TEXT NOT NULL REFERENCES repositories(id),
        checkout_mode TEXT NOT NULL CHECK (checkout_mode IN ('new', 'existing', 'shared')),
        checkout_path TEXT,
        checkout_role_id TEXT REFERENCES roles(id),
        access TEXT NOT NULL CHECK (access IN ('read', 'write')),
        UNIQUE (task_id, name)
    );
    CREATE TABLE role_worktrees (
        role_id TEXT NOT NULL REFERENCES roles(id),
        worktree_id TEXT NOT NULL REFERENCES task_worktrees(id),
        access TEXT NOT NULL CHECK (access IN ('read', 'write')),
        is_primary INTEGER NOT NULL,
        PRIMARY KEY (role_id, worktree_id)
    );
    CREATE UNIQUE INDEX role_primary_worktree ON role_worktrees(role_id) WHERE is_primary = 1;
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        role_id TEXT NOT NULL REFERENCES roles(id),
        provider TEXT NOT NULL,
        profile TEXT,
        native_id TEXT,
        native_cwd TEXT NOT NULL,
        display_label TEXT NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        replaced_at TEXT,
        last_wake TEXT,
        failure TEXT
    );
    CREATE TABLE turns (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        request_id TEXT NOT NULL,
        provider_turn_id TEXT,
        origin TEXT NOT NULL,
        state TEXT NOT NULL,
        text TEXT NOT NULL,
        actor_id TEXT NOT NULL DEFAULT 'operator',
        created_at TEXT NOT NULL,
        finished_at TEXT,
        UNIQUE (session_id, request_id)
    );
    CREATE TABLE links (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        source_role_id TEXT NOT NULL REFERENCES roles(id),
        target_role_id TEXT NOT NULL REFERENCES roles(id),
        event_type TEXT NOT NULL,
        wake_policy TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        UNIQUE (source_role_id, target_role_id, event_type)
    );
    CREATE TABLE handoffs (
        id TEXT PRIMARY KEY,
        link_id TEXT NOT NULL REFERENCES links(id),
        source_session_id TEXT NOT NULL REFERENCES sessions(id),
        target_role_id TEXT NOT NULL REFERENCES roles(id),
        target_session_id TEXT REFERENCES sessions(id),
        request_id TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        message TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        state TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (link_id, request_id)
    );
    CREATE INDEX handoffs_recipient ON handoffs(target_role_id, created_at);
    CREATE TABLE events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT REFERENCES tasks(id),
        session_id TEXT REFERENCES sessions(id),
        turn_id TEXT REFERENCES turns(id),
        actor_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        timestamp TEXT NOT NULL
    );
    CREATE INDEX events_session_sequence ON events(session_id, sequence);
    """,
    """
    CREATE UNIQUE INDEX sessions_unique_native_binding ON sessions(provider, native_id)
        WHERE replaced_at IS NULL AND native_id IS NOT NULL;
    """,
    "ALTER TABLE sessions ADD COLUMN native_config_dir TEXT;\n",
    "ALTER TABLE sessions ADD COLUMN native_materialized INTEGER NOT NULL DEFAULT 1;\n",
    "ALTER TABLE handoffs ADD COLUMN allow_auto INTEGER NOT NULL DEFAULT 1;\n",
    """ALTER TABLE turns ADD COLUMN handoff_id TEXT REFERENCES handoffs(id);
    CREATE UNIQUE INDEX turns_handoff ON turns(handoff_id) WHERE handoff_id IS NOT NULL;
    """,
    """ALTER TABLE roles ADD COLUMN assignment TEXT;
    ALTER TABLE roles ADD COLUMN model TEXT;
    """,
    """
    CREATE TABLE repository_commands (
        repo_id TEXT PRIMARY KEY REFERENCES repositories(id),
        setup TEXT,
        run TEXT
    );
    ALTER TABLE task_worktrees ADD COLUMN setup_pending INTEGER NOT NULL DEFAULT 0;
    """,
    """
    CREATE TABLE role_extra_repos (
        role_id TEXT NOT NULL REFERENCES roles(id),
        repo_id TEXT NOT NULL REFERENCES repositories(id),
        position INTEGER NOT NULL,
        PRIMARY KEY (role_id, repo_id),
        UNIQUE (role_id, position)
    );
    """,
    "ALTER TABLE roles ADD COLUMN base_ref TEXT;\n",
    """ALTER TABLE roles ADD COLUMN branch_name TEXT;
    ALTER TABLE repository_commands ADD COLUMN teardown TEXT;
    ALTER TABLE repository_commands ADD COLUMN setup_timeout INTEGER;
    ALTER TABLE repository_commands ADD COLUMN run_timeout INTEGER;
    ALTER TABLE repository_commands ADD COLUMN teardown_timeout INTEGER;
    """,
    """CREATE TABLE roles_v11 (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        name TEXT NOT NULL,
        provider TEXT NOT NULL CHECK (provider IN ('codex', 'claude', 'gemini')),
        profile TEXT,
        trigger_mode TEXT NOT NULL DEFAULT 'manual'
            CHECK (trigger_mode IN ('manual', 'on_event', 'disabled')),
        suspended INTEGER NOT NULL DEFAULT 0,
        active_session_id TEXT REFERENCES sessions(id),
        repo_id TEXT NOT NULL REFERENCES repositories(id),
        checkout_mode TEXT NOT NULL CHECK (checkout_mode IN ('new', 'existing', 'shared')),
        checkout_path TEXT,
        checkout_role_id TEXT REFERENCES roles(id),
        access TEXT NOT NULL CHECK (access IN ('read', 'write')),
        assignment TEXT,
        model TEXT,
        base_ref TEXT,
        branch_name TEXT,
        UNIQUE (task_id, name)
    );
    INSERT INTO roles_v11 (
        id, task_id, name, provider, profile, trigger_mode, suspended, active_session_id,
        repo_id, checkout_mode, checkout_path, checkout_role_id, access, assignment,
        model, base_ref, branch_name
    ) SELECT
        id, task_id, name, provider, profile, trigger_mode, suspended, active_session_id,
        repo_id, checkout_mode, checkout_path, checkout_role_id, access, assignment,
        model, base_ref, branch_name
    FROM roles;
    DROP TABLE roles;
    ALTER TABLE roles_v11 RENAME TO roles;
    """,
)

_ROLE_SELECT = """
    SELECT roles.*, tasks.label AS task_label, tasks.automation_paused, tasks.lifecycle AS task_lifecycle,
        tasks.label || '/' || roles.name AS selector,
        repositories.alias AS repo, repositories.alias AS repo_alias,
        repositories.path AS repo_path,
        checked_task.label || '/' || checked_out.name AS checkout_of,
        task_worktrees.id AS worktree_id, task_worktrees.path AS worktree_path,
        task_worktrees.branch AS worktree_branch, task_worktrees.base_ref AS worktree_base,
        role_worktrees.access AS worktree_access,
        (SELECT json_group_array(alias) FROM (
            SELECT extras.alias FROM role_extra_repos
            JOIN repositories AS extras ON extras.id = role_extra_repos.repo_id
            WHERE role_extra_repos.role_id = roles.id ORDER BY role_extra_repos.position
        )) AS extra_repos
    FROM roles
    JOIN tasks ON tasks.id = roles.task_id
    JOIN repositories ON repositories.id = roles.repo_id
    LEFT JOIN roles AS checked_out ON checked_out.id = roles.checkout_role_id
    LEFT JOIN tasks AS checked_task ON checked_task.id = checked_out.task_id
    LEFT JOIN role_worktrees ON role_worktrees.role_id = roles.id AND role_worktrees.is_primary = 1
    LEFT JOIN task_worktrees ON task_worktrees.id = role_worktrees.worktree_id
"""

_WORKTREE_SELECT = """
    SELECT task_worktrees.*, role_worktrees.access, role_worktrees.is_primary,
        repositories.alias AS repo, repositories.path AS repo_path
    FROM task_worktrees
    JOIN role_worktrees ON task_worktrees.id = role_worktrees.worktree_id
    JOIN repositories ON repositories.id = task_worktrees.repo_id
    LEFT JOIN role_extra_repos ON role_extra_repos.role_id = role_worktrees.role_id
        AND role_extra_repos.repo_id = repositories.id
    WHERE role_worktrees.role_id = ?
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_label(label: str, kind: str) -> None:
    if not isinstance(label, str) or _LABEL.fullmatch(label) is None:
        raise OrchestrateError(
            f"Invalid {kind} {label!r}. Use 1–64 letters, digits, underscores or hyphens, "
            "starting with a letter or digit."
        )


def _split_role(selector: str) -> tuple[str, str]:
    parts = selector.split("/")
    if len(parts) != 2:
        raise OrchestrateError(f"Expected a TASK/ROLE selector, got {selector!r}.")
    task, role = parts
    _check_label(task, "task label")
    _check_label(role, "role name")
    return task, role


def _record(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def _role_record(row: sqlite3.Row) -> dict:
    role = dict(row)
    role["extra_repos"] = json.loads(role["extra_repos"])
    return role


def _role_assignment(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 8192 or any(
        not char.isprintable() and char not in "\n\t" for char in value
    ):
        raise OrchestrateError("An assignment must be text of at most 8192 characters.")
    return value.strip() or None


def _role_model(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 160 or (value and not value.isprintable()):
        raise OrchestrateError("Enter a provider model name or leave it empty to use the native default.")
    value = value.strip()
    if value.startswith("-"):
        raise OrchestrateError("A provider model name cannot begin with a hyphen.")
    return value or None


def _role_base_ref(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 256 or (value and not value.isprintable()):
        raise OrchestrateError("Enter a Git revision or leave base empty to use repository HEAD.")
    value = value.strip()
    if not value:
        return None
    if value.startswith("-") or "\0" in value:
        raise OrchestrateError("A Git base revision cannot begin with a hyphen.")
    return value


def _role_branch_name(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 200 or (value and not value.isprintable()):
        raise OrchestrateError("Enter a Git branch name or leave it empty for an automatic branch.")
    value = value.strip()
    if not value:
        return None
    if value.startswith("-") or "\0" in value or any(ch.isspace() for ch in value):
        raise OrchestrateError("A Git branch name cannot contain whitespace or begin with a hyphen.")
    return value


class Store:
    def __init__(self, home: Path):
        self.home = home.expanduser().resolve()
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.home / "state.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("PRAGMA foreign_keys = OFF")
            self._migrate()
            self.db.execute("PRAGMA foreign_keys = ON")
            violations = self.db.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise OrchestrateError("Database foreign key integrity check failed after migration.")
        except BaseException:
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def write(self):
        """Group writes while leaving commit or rollback to an outer caller."""
        if self.db.in_transaction:
            yield
        else:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                yield

    def _migrate(self) -> None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            installed = self.db.execute("PRAGMA user_version").fetchone()[0]
            if installed > len(_MIGRATIONS):
                raise OrchestrateError(f"Database schema {installed} requires a newer stagehands.")
            for version, sql in enumerate(_MIGRATIONS[installed:], start=installed + 1):
                statement = ""
                for line in sql.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        self.db.execute(statement)
                        statement = ""
                if statement.strip():
                    raise RuntimeError(f"Incomplete SQL in migration {version}")
                self.db.execute(f"PRAGMA user_version = {version}")

    def add_repo(self, alias: str, path: str | Path) -> dict:
        _check_label(alias, "repository alias")
        path = Path(path).expanduser().resolve()
        if not path.is_dir():
            raise OrchestrateError(f"Repository directory is missing: {path}")
        common = _git_path(path, "--git-common-dir")
        bare = _git(path, "rev-parse", "--is-bare-repository").strip() == b"true"
        checkout = common if bare else _git_path(path, "--show-toplevel")
        existing = self.db.execute(
            "SELECT * FROM repositories WHERE alias = ? OR canonical_git_common_dir = ?",
            (alias, str(common)),
        ).fetchall()
        for row in existing:
            if row["alias"] == alias and row["path"] == str(checkout):
                return dict(row)
            if row["alias"] == alias:
                raise OrchestrateError(f"Repository alias {alias!r} already points to {row['path']}.")
            raise OrchestrateError(f"This Git repository is already registered as {row['alias']!r}.")
        remotes = _git(checkout, "remote").splitlines()
        remote_url = (
            os.fsdecode(_git(checkout, "remote", "get-url", "origin")).removesuffix("\n")
            if b"origin" in remotes else None
        )
        repo = {
            "id": str(uuid4()),
            "alias": alias,
            "path": str(checkout),
            "canonical_git_common_dir": str(common),
            "remote_url": remote_url,
            "github_repo_id": None,
        }
        with self.db:
            self.db.execute(
                """INSERT INTO repositories
                (id, alias, path, canonical_git_common_dir, remote_url, github_repo_id)
                VALUES (:id, :alias, :path, :canonical_git_common_dir, :remote_url, :github_repo_id)""",
                repo,
            )
            self.event("repository.added", payload={"id": repo["id"], "alias": alias})
        return repo

    def repos(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM repositories ORDER BY alias")]

    def find_repo_by_path(self, path: str | Path) -> dict | None:
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            return None
        try:
            common = _git_path(resolved, "--git-common-dir")
        except OrchestrateError:
            return None
        row = self.db.execute(
            "SELECT * FROM repositories WHERE canonical_git_common_dir = ?", (str(common),)
        ).fetchone()
        return dict(row) if row is not None else None

    def ensure_repo(self, path: str | Path, alias: str | None = None) -> dict:
        """Return an already-registered repo for path, or register it automatically."""
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise OrchestrateError(f"Repository directory is missing: {resolved}")
        existing = self.find_repo_by_path(resolved)
        if existing is not None:
            if alias is not None and existing["alias"] != alias:
                raise OrchestrateError(
                    f"This Git repository is already registered as {existing['alias']!r}."
                )
            return existing
        common = _git_path(resolved, "--git-common-dir")
        bare = _git(resolved, "rev-parse", "--is-bare-repository").strip() == b"true"
        checkout = common if bare else _git_path(resolved, "--show-toplevel")
        if alias is not None:
            return self.add_repo(alias, checkout)
        raw = re.sub(r"[^A-Za-z0-9_-]+", "-", checkout.name).strip("-_") or "repo"
        if not raw[0].isalnum():
            raw = "r-" + raw
        base_alias = raw[:56]
        candidate = base_alias
        taken = {row["alias"].casefold() for row in self.repos()}
        suffix = 2
        while candidate.casefold() in taken:
            candidate = f"{base_alias}-{suffix}"
            suffix += 1
        return self.add_repo(candidate, checkout)

    def remove_repo(self, alias: str) -> dict:
        _check_label(alias, "repository alias")
        with self.write():
            row = self.db.execute("SELECT * FROM repositories WHERE alias = ?", (alias,)).fetchone()
            if row is None:
                raise OrchestrateError(f"Unknown repository: {alias}")
            repo = dict(row)
            bound_roles = [
                r["selector"] for r in self.db.execute(
                    """SELECT tasks.label || '/' || roles.name AS selector
                    FROM roles JOIN tasks ON tasks.id = roles.task_id
                    WHERE roles.repo_id = ?
                    UNION
                    SELECT tasks.label || '/' || roles.name AS selector
                    FROM role_extra_repos
                    JOIN roles ON roles.id = role_extra_repos.role_id
                    JOIN tasks ON tasks.id = roles.task_id
                    WHERE role_extra_repos.repo_id = ?
                    ORDER BY selector""",
                    (repo["id"], repo["id"]),
                )
            ]
            if bound_roles:
                raise OrchestrateError(
                    f"Repository {alias!r} is still used by roles: {', '.join(bound_roles)}. "
                    "Remove those roles or tasks first."
                )
            bound_worktrees = self.db.execute(
                "SELECT COUNT(*) FROM task_worktrees WHERE repo_id = ?", (repo["id"],)
            ).fetchone()[0]
            if bound_worktrees:
                raise OrchestrateError(
                    f"Repository {alias!r} still has {bound_worktrees} recorded worktree(s). Delete their tasks first."
                )
            self.db.execute("DELETE FROM repository_commands WHERE repo_id = ?", (repo["id"],))
            self.db.execute("DELETE FROM repositories WHERE id = ?", (repo["id"],))
            self.event("repository.removed", payload={"id": repo["id"], "alias": alias})
        return {"alias": alias, "id": repo["id"], "removed": True}

    def repo_commands(self, alias: str) -> dict:
        _check_label(alias, "repository alias")
        row = self.db.execute(
            """SELECT repositories.alias, repositories.path AS repo_path,
                repository_commands.setup, repository_commands.run, repository_commands.teardown,
                repository_commands.setup_timeout, repository_commands.run_timeout,
                repository_commands.teardown_timeout
            FROM repositories LEFT JOIN repository_commands ON repositories.id = repository_commands.repo_id
            WHERE repositories.alias = ?""",
            (alias,),
        ).fetchone()
        if row is None:
            raise OrchestrateError(f"Unknown repository: {alias}")
        result = dict(row)
        result.pop("repo_path", None)
        return result

    def _effective_repo_config(self, alias: str, repo_path: str) -> dict:
        local = self.repo_commands(alias)
        committed = load_repo_config(Path(repo_path)) if Path(repo_path).is_dir() else {}
        effective = {"alias": alias}
        for key in ("setup", "run", "teardown", "setup_timeout", "run_timeout", "teardown_timeout"):
            effective[key] = local[key] if local[key] is not None else committed.get(key)
        effective["worktree_include"] = committed.get("worktree_include", [])
        return effective

    def configure_repo_commands(
        self,
        alias: str,
        *,
        setup=_UNSET,
        run=_UNSET,
        teardown=_UNSET,
        setup_timeout=_UNSET,
        run_timeout=_UNSET,
        teardown_timeout=_UNSET,
    ) -> dict:
        with self.write():
            current = self.repo_commands(alias)
            commands = current.copy()
            for action, value in (("setup", setup), ("run", run), ("teardown", teardown)):
                if value is _UNSET:
                    continue
                if value is not None and (not isinstance(value, str) or "\0" in value or len(value) > 8192):
                    raise OrchestrateError(f"Workspace {action} must be a shell command of up to 8192 characters.")
                commands[action] = value if value and value.strip() else None
            for action, value in (
                ("setup", setup_timeout), ("run", run_timeout), ("teardown", teardown_timeout)
            ):
                if value is _UNSET:
                    continue
                commands[f"{action}_timeout"] = validate_timeout(value, action)
            if commands != current:
                self.db.execute(
                    """INSERT INTO repository_commands
                        (repo_id, setup, run, teardown, setup_timeout, run_timeout, teardown_timeout)
                    VALUES (
                        (SELECT id FROM repositories WHERE alias = :alias),
                        :setup, :run, :teardown, :setup_timeout, :run_timeout, :teardown_timeout
                    )
                    ON CONFLICT(repo_id) DO UPDATE SET
                        setup=excluded.setup, run=excluded.run, teardown=excluded.teardown,
                        setup_timeout=excluded.setup_timeout, run_timeout=excluded.run_timeout,
                        teardown_timeout=excluded.teardown_timeout""",
                    commands,
                )
                if current["setup"] and commands["setup"] is None:
                    self.db.execute(
                        """UPDATE task_worktrees SET setup_pending = 0
                        WHERE repo_id = (SELECT id FROM repositories WHERE alias = ?) AND setup_pending = 1""",
                        (alias,),
                    )
                self.event("repository.commands_configured", payload={
                    "alias": alias,
                    "setup": commands["setup"] is not None,
                    "run": commands["run"] is not None,
                    "teardown": commands["teardown"] is not None,
                })
        return commands

    def task(self, label: str) -> dict:
        _check_label(label, "task label")
        row = self.db.execute("SELECT * FROM tasks WHERE label = ?", (label,)).fetchone()
        if row is None:
            raise OrchestrateError(f"Unknown task: {label}")
        return dict(row)

    def tasks(self, *, include_archived: bool = False) -> list[dict]:
        scope = "" if include_archived else " WHERE lifecycle != 'archived'"
        return [dict(row) for row in self.db.execute("SELECT * FROM tasks" + scope + " ORDER BY label")]

    def set_task_archived(self, label: str, *, archived: bool) -> dict:
        lifecycle = "archived" if archived else "active"
        with self.write():
            task = self.task(label)
            if task["lifecycle"] != lifecycle:
                self.db.execute("UPDATE tasks SET lifecycle = ? WHERE id = ?", (lifecycle, task["id"]))
                self.event(
                    "task.archived" if archived else "task.restored", task_id=task["id"], payload={"label": label},
                )
                task["lifecycle"] = lifecycle
        return task

    def new_task(self, label: str) -> dict:
        _check_label(label, "task label")
        task = {"id": str(uuid4()), "label": label, "lifecycle": "active", "automation_paused": 0}
        with self.write():
            try:
                self.db.execute("INSERT INTO tasks (id, label) VALUES (?, ?)", (task["id"], label))
            except sqlite3.IntegrityError as error:
                raise OrchestrateError(f"Task already exists: {label}") from error
            self.event("task.created", task_id=task["id"], payload={"label": label})
        return task

    def rename_task(self, old: str, new: str) -> dict:
        _check_label(new, "task label")
        with self.db:
            try:
                row = self.db.execute(
                    "UPDATE tasks SET label = ? WHERE label = ? RETURNING *", (new, old)
                ).fetchone()
            except sqlite3.IntegrityError as error:
                raise OrchestrateError(f"Task already exists: {new}") from error
            if row is None:
                raise OrchestrateError(f"Unknown task: {old}")
            self.event("task.renamed", task_id=row["id"], payload={"old": old, "label": new})
        return dict(row)

    def add_role(
        self,
        selector: str,
        provider: str,
        repo: str | None = None,
        profile: str | None = None,
        checkout_of: str | None = None,
        access: str = "write",
        worktree: str = "new",
        *,
        assignment: str | None = None,
        model: str | None = None,
        extra_repos: list[str] | None = None,
        base_ref: str | None = None,
        branch_name: str | None = None,
    ) -> dict:
        assignment = _role_assignment(assignment)
        model = _role_model(model)
        base_ref = _role_base_ref(base_ref)
        branch_name = _role_branch_name(branch_name)
        task_label, name = _split_role(selector)
        task = self.db.execute("SELECT * FROM tasks WHERE label = ?", (task_label,)).fetchone()
        if task is None:
            raise OrchestrateError(f"Unknown task {task_label!r}. Use 'stagehands task new {task_label}'.")
        if task["lifecycle"] == "archived":
            raise OrchestrateError(f"Task {task_label!r} is archived. Restore it before adding roles.")
        task_id = task["id"]
        binding = self._role_binding(task_id, provider, repo, profile, checkout_of, access, worktree)
        if base_ref is not None and binding["checkout_mode"] != "new":
            raise OrchestrateError("A pinned base revision requires a new managed worktree.")
        if branch_name is not None and binding["checkout_mode"] != "new":
            raise OrchestrateError("A custom branch name requires a new managed worktree.")
        extras = self._extra_repositories(binding, extra_repos)
        role_id = str(uuid4())
        with self.write():
            try:
                self.db.execute(
                    """INSERT INTO roles
                    (id, task_id, name, provider, profile, repo_id, checkout_mode,
                     checkout_path, checkout_role_id, access, assignment, model, base_ref, branch_name)
                    VALUES (:id, :task_id, :name, :provider, :profile, :repo_id, :checkout_mode,
                            :checkout_path, :checkout_role_id, :access, :assignment, :model, :base_ref, :branch_name)""",
                    {**binding, "id": role_id, "task_id": task_id, "name": name,
                     "assignment": assignment, "model": model, "base_ref": base_ref, "branch_name": branch_name},
                )
            except sqlite3.IntegrityError as error:
                raise OrchestrateError(f"Role already exists: {selector}") from error
            self._save_extra_repositories(role_id, extras)
            self.event("role.created", task_id=task_id, payload={"id": role_id, "selector": selector})
        return self.role(selector)

    def configure_role(self, selector: str, *, assignment=_UNSET, model=_UNSET) -> dict:
        role = self.role(selector)
        assignment = role["assignment"] if assignment is _UNSET else _role_assignment(assignment)
        model = role["model"] if model is _UNSET else _role_model(model)
        if assignment == role["assignment"] and model == role["model"]:
            return role
        with self.db:
            self.db.execute("UPDATE roles SET assignment=?, model=? WHERE id=?", (assignment, model, role["id"]))
            self.event(
                "role.configured", task_id=role["task_id"], session_id=role["active_session_id"],
                payload={"id": role["id"], "selector": selector, "assignment": assignment, "model": model},
            )
        return self._role_by_id(role["id"])

    def _role_binding(
        self,
        task_id: str,
        provider: str,
        repo: str | None,
        profile: str | None,
        checkout_of: str | None,
        access: str,
        worktree: str,
    ) -> dict:
        if provider not in PROVIDERS:
            raise OrchestrateError(f"Unknown provider {provider!r}. Choose {', '.join(PROVIDERS)}.")
        if access not in ("read", "write"):
            raise OrchestrateError("Worktree access must be read or write.")
        if profile is not None and (not profile.strip() or "\0" in profile):
            raise OrchestrateError("Provider profile must be a nonempty string.")
        source = self.role(checkout_of) if checkout_of is not None else None
        if source is not None:
            if source["task_id"] != task_id:
                raise OrchestrateError("A shared checkout must belong to the same task.")
            if source["extra_repos"]:
                raise OrchestrateError("A multi-repo workspace cannot be shared with another role.")
            if repo is not None and repo != source["repo"]:
                raise OrchestrateError(f"{source['selector']} is bound to repository {source['repo']!r}.")
            if worktree != "new":
                raise OrchestrateError("Use one of --checkout-of and --worktree.")
            if source["access"] == "read" and access == "write":
                raise OrchestrateError("A read-only role cannot grant write access to its checkout.")
            repo_id, mode, path = source["repo_id"], "shared", None
        else:
            repository = self.db.execute(
                "SELECT * FROM repositories WHERE alias = ?", (repo,)
            ).fetchone()
            if repository is None:
                raise OrchestrateError(f"Unknown repository {repo!r}. Register it with 'stagehands repo add'.")
            repo_id = repository["id"]
            mode, path = "new", None
            if worktree != "new":
                mode = "existing"
                path = Path(repository["path"] if worktree == "existing" else worktree)
                if not path.expanduser().is_absolute():
                    raise OrchestrateError("Supply an absolute registered worktree path or --worktree existing.")
                path = path.expanduser().resolve()
                self._verify_checkout(repository["path"], path)
        return {
            "provider": provider, "profile": profile, "repo_id": repo_id, "checkout_mode": mode,
            "checkout_path": str(path) if path is not None else None,
            "checkout_role_id": source["id"] if source else None, "access": access,
        }

    def _extra_repositories(self, binding: dict, aliases: list[str] | None) -> list[str]:
        if aliases is None:
            return []
        if not isinstance(aliases, (list, tuple)):
            raise OrchestrateError("Extra repositories must be a list of registered aliases.")
        if not aliases:
            return []
        if binding["checkout_mode"] != "new":
            raise OrchestrateError("Extra repositories require new managed worktrees.")
        primary = self.db.execute("SELECT alias FROM repositories WHERE id = ?", (binding["repo_id"],)).fetchone()
        seen = {primary["alias"].casefold()}
        ids = []
        for alias in aliases:
            _check_label(alias, "repository alias")
            if alias.casefold() in seen:
                raise OrchestrateError(f"Repository alias {alias!r} duplicates a workspace directory.")
            row = self.db.execute("SELECT id FROM repositories WHERE alias = ?", (alias,)).fetchone()
            if row is None:
                raise OrchestrateError(f"Unknown repository {alias!r}. Register it with 'stagehands repo add'.")
            seen.add(alias.casefold())
            ids.append(row["id"])
        return ids

    def _save_extra_repositories(self, role_id: str, ids: list[str]) -> None:
        self.db.executemany(
            "INSERT INTO role_extra_repos (role_id, repo_id, position) VALUES (?, ?, ?)",
            ((role_id, repo_id, position) for position, repo_id in enumerate(ids, start=1)),
        )

    def reconfigure_role(
        self,
        selector: str,
        provider: str | None = None,
        repo: str | None = None,
        profile: str | None = None,
        checkout_of: str | None = None,
        access: str | None = None,
        worktree: str | None = None,
        extra_repos: list[str] | None = None,
        base_ref=_UNSET,
        branch_name=_UNSET,
    ) -> dict:
        role = self.role(selector)
        if role["active_session_id"] or self.worktree(role["id"]):
            raise OrchestrateError(f"{selector} has a saved binding. Define a new role for another checkout.")
        if checkout_of is None and worktree is None:
            checkout_of = role["checkout_of"]
            worktree = role["checkout_path"]
        if repo is None and checkout_of is None:
            repo = role["repo"]
        binding = self._role_binding(
            role["task_id"], provider if provider is not None else role["provider"], repo,
            profile if profile is not None else role["profile"],
            checkout_of, access if access is not None else role["access"],
            worktree if worktree is not None else "new",
        )
        resolved_base = role.get("base_ref") if base_ref is _UNSET else _role_base_ref(base_ref)
        resolved_branch = role.get("branch_name") if branch_name is _UNSET else _role_branch_name(branch_name)
        if resolved_base is not None and binding["checkout_mode"] != "new":
            raise OrchestrateError("A pinned base revision requires a new managed worktree.")
        if resolved_branch is not None and binding["checkout_mode"] != "new":
            raise OrchestrateError("A custom branch name requires a new managed worktree.")
        extras = self._extra_repositories(binding, role["extra_repos"] if extra_repos is None else extra_repos)
        parent = binding["checkout_role_id"]
        while parent is not None:
            if parent == role["id"]:
                raise OrchestrateError(f"{selector} cannot depend on its own checkout.")
            parent = self._role_by_id(parent)["checkout_role_id"]
        dependents = self.db.execute("SELECT * FROM roles WHERE checkout_role_id = ?", (role["id"],)).fetchall()
        for dependent in dependents:
            if extras or binding["repo_id"] != role["repo_id"] or (
                binding["access"] == "read" and dependent["access"] == "write"
            ):
                raise OrchestrateError(f"Reconfigure {dependent['name']} to use another checkout first.")
        with self.db:
            self.db.execute(
                """UPDATE roles SET provider = :provider, profile = :profile, repo_id = :repo_id,
                    checkout_mode = :checkout_mode, checkout_path = :checkout_path,
                    checkout_role_id = :checkout_role_id, access = :access, base_ref = :base_ref,
                    branch_name = :branch_name WHERE id = :id""",
                {**binding, "base_ref": resolved_base, "branch_name": resolved_branch, "id": role["id"]},
            )
            self.db.execute("DELETE FROM role_extra_repos WHERE role_id = ?", (role["id"],))
            self._save_extra_repositories(role["id"], extras)
            self.event("role.reconfigured", task_id=role["task_id"], payload={"id": role["id"]})
        return self.role(selector)

    def find_role(self, selector: str) -> dict | None:
        task, name = _split_role(selector)
        row = self.db.execute(
            _ROLE_SELECT + " WHERE tasks.label = ? AND roles.name = ?", (task, name)
        ).fetchone()
        return _role_record(row) if row is not None else None

    def role(self, selector: str) -> dict:
        role = self.find_role(selector)
        if role is None:
            raise OrchestrateError(f"Unknown role: {selector}")
        return role

    def roles(self, task: str | None = None, *, include_archived: bool = False) -> list[dict]:
        conditions = [] if include_archived else ["tasks.lifecycle != 'archived'"]
        parameters = ()
        if task:
            conditions.append("tasks.label = ?")
            parameters = (task,)
        scope = " WHERE " + " AND ".join(conditions) if conditions else ""
        query = _ROLE_SELECT + scope + " ORDER BY tasks.label, roles.name"
        return [_role_record(row) for row in self.db.execute(query, parameters)]

    def _role_by_id(self, role_id: str) -> dict:
        row = self.db.execute(_ROLE_SELECT + " WHERE roles.id = ?", (role_id,)).fetchone()
        if row is None:
            raise OrchestrateError(f"Unknown role ID: {role_id}")
        return _role_record(row)

    @staticmethod
    def _verify_checkout(repo: str, path: Path) -> None:
        registered = path in _worktrees(Path(repo))
        if not registered or not path.is_dir() or path.is_symlink():
            raise OrchestrateError(f"Saved checkout is unavailable or no longer registered: {path}")
        if _git_path(path, "--show-toplevel") != path or (
            _git_path(path, "--git-common-dir") != _git_path(Path(repo), "--git-common-dir")
        ):
            raise OrchestrateError(f"Saved path has a different Git checkout: {path}")

    def ensure_worktree(self, role: dict) -> dict:
        return self.ensure_worktrees(role)[0]

    def _workspace_root(self, role: dict) -> Path:
        root = self.home / "workspaces" / role["id"]
        try:
            valid = root.resolve() == root and (not root.exists() or root.is_dir())
        except (OSError, RuntimeError):
            valid = False
        if not valid:
            raise OrchestrateError(f"Saved workspace directory is unavailable: {root}")
        return root

    def role_cwd(self, role: dict, primary_worktree: dict) -> str:
        if role["extra_repos"]:
            return str(self._workspace_root(role))
        return primary_worktree["path"]

    def ensure_worktrees(self, role: dict) -> list[dict]:
        role = self._role_by_id(role["id"])
        if role["task_lifecycle"] == "archived":
            raise OrchestrateError(f"Task {role['task_label']!r} is archived. Restore it before opening roles.")
        worktrees = self.worktrees(role["id"])
        if role["extra_repos"]:
            root = self._workspace_root(role)
            aliases = [role["repo"], *role["extra_repos"]]
            if not worktrees:
                self._reserve_sibling_worktrees(role, root, aliases)
                worktrees = self.worktrees(role["id"])
            if [tree["repo"] for tree in worktrees] != aliases or any(
                Path(tree["path"]) != root / tree["repo"] for tree in worktrees
            ):
                raise OrchestrateError(f"Saved checkouts do not match the workspace for {role['selector']}.")
        elif not worktrees:
            self._reserve_worktree(role)
            worktrees = self.worktrees(role["id"])
        for worktree in worktrees:
            self._provision_worktree(role, worktree)
        return worktrees

    def _provision_worktree(self, role: dict, worktree: dict) -> None:
        path = Path(worktree["path"])
        repo = Path(worktree["repo_path"])
        if worktree["provisioned"]:
            self._verify_checkout(str(repo), path)
            return
        created = False
        if path not in _worktrees(repo):
            Workspace(repo=repo, path=path, branch=worktree["branch"], base=worktree["base_ref"]).create(
                reuse_branch=True,
            )
            created = True
        self._verify_checkout(str(repo), path)
        copied: list[str] = []
        if created and worktree["managed"]:
            committed = load_repo_config(repo) if repo.is_dir() else {}
            copied = copy_worktree_includes(
                repo, path, extra_patterns=committed.get("worktree_include", ()),
            )
        with self.write():
            self.db.execute("UPDATE task_worktrees SET provisioned = 1 WHERE id = ?", (worktree["id"],))
            self.event(
                "worktree.created", task_id=role["task_id"],
                payload={"id": worktree["id"], "path": str(path)},
            )
            if copied:
                self.event(
                    "workspace.files_copied", task_id=role["task_id"],
                    payload={"worktree_id": worktree["id"], "files": copied},
                )
        worktree["provisioned"] = 1

    def worktrees(self, role_id: str) -> list[dict]:
        return [dict(row) for row in self.db.execute(
            _WORKTREE_SELECT + " ORDER BY role_worktrees.is_primary DESC, role_extra_repos.position", (role_id,),
        )]

    def worktree(self, role_id: str, *, repo: str | None = None) -> dict | None:
        condition, params = ("role_worktrees.is_primary = 1", ()) if repo is None else ("repositories.alias = ?", (repo,))
        return _record(self.db.execute(
            _WORKTREE_SELECT + f" AND {condition}", (role_id, *params),
        ).fetchone())

    def _workspace_command_row(self, worktree: dict, action: str) -> tuple[sqlite3.Row, dict]:
        if action not in ("setup", "run", "teardown"):
            raise OrchestrateError(f"Unknown workspace action: {action}")
        row = self.db.execute(
            """SELECT task_worktrees.*, repositories.alias AS repo_alias, repositories.path AS repo_path,
                tasks.lifecycle,
                repository_commands.setup, repository_commands.run, repository_commands.teardown,
                repository_commands.setup_timeout, repository_commands.run_timeout,
                repository_commands.teardown_timeout
            FROM task_worktrees JOIN repositories ON task_worktrees.repo_id = repositories.id
            JOIN tasks ON tasks.id = task_worktrees.task_id
            LEFT JOIN repository_commands ON repositories.id = repository_commands.repo_id
            WHERE task_worktrees.id = ?""",
            (worktree["id"],),
        ).fetchone()
        if row is None or not row["provisioned"] or row["path"] != worktree["path"]:
            raise OrchestrateError("The workspace must be provisioned before running commands.")
        if action != "teardown" and row["lifecycle"] == "archived":
            raise OrchestrateError("Restore the archived task before running workspace commands.")
        committed = load_repo_config(Path(row["repo_path"])) if Path(row["repo_path"]).is_dir() else {}
        return row, committed

    def workspace_command(self, worktree: dict, action: str) -> str | None:
        row, committed = self._workspace_command_row(worktree, action)
        if action == "setup" and not row["setup_pending"]:
            return None
        command = row[action] if row[action] is not None else committed.get(action)
        if command:
            self._verify_checkout(row["repo_path"], Path(row["path"]))
        return command

    def workspace_timeout(self, worktree: dict, action: str) -> float:
        row, committed = self._workspace_command_row(worktree, action)
        key = f"{action}_timeout"
        value = row[key] if row[key] is not None else committed.get(key)
        return float(value if value is not None else DEFAULT_TIMEOUTS[action])

    def mark_workspace_setup_complete(self, worktree_id: str) -> None:
        with self.write():
            row = self.db.execute(
                """UPDATE task_worktrees SET setup_pending = 0 WHERE id = ? AND setup_pending = 1
                RETURNING task_id""",
                (worktree_id,),
            ).fetchone()
            if row is not None:
                self.event("workspace.setup_completed", task_id=row["task_id"], payload={"worktree_id": worktree_id})

    def worktree_changes(self, role_id: str, *, repo: str | None = None) -> dict | None:
        checkout = self.worktree(role_id, repo=repo)
        if checkout is None:
            return None
        return self.describe_checkout(checkout["repo_path"], checkout)

    @classmethod
    def describe_checkout(cls, repo_path: str, checkout: dict) -> dict:
        path = Path(checkout["path"])
        cls._verify_checkout(repo_path, path)
        branch = os.fsdecode(_git(path, "branch", "--show-current")).strip() or None
        head = _git(path, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
        changes = {
            "path": str(path), "branch": branch, "head": head, "base": checkout["base_ref"],
            "committed": [], "staged": [], "unstaged": [], "untracked": [],
        }
        if base := checkout["base_ref"]:
            entries = iter(_git(path, "diff", "--name-status", "--no-renames", "-z", base, head, "--").split(b"\0"))
            for status in entries:
                if status:
                    changes["committed"].append({"status": status.decode("ascii"), "path": os.fsdecode(next(entries))})

        entries = iter(_git(
            path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"
        ).split(b"\0"))
        for entry in entries:
            if not entry:
                continue
            index, worktree = entry[:2].decode("ascii")
            filename = os.fsdecode(entry[3:])
            if index == "?" and worktree == "?":
                changes["untracked"].append(filename)
                continue
            detail = {"path": filename}
            if index in "RC" or worktree in "RC":
                detail["from"] = os.fsdecode(next(entries))
            if index != " ":
                changes["staged"].append({**detail, "status": index})
            if worktree != " ":
                changes["unstaged"].append({**detail, "status": worktree})
        changes["dirty"] = bool(changes["staged"] or changes["unstaged"] or changes["untracked"])
        return changes

    def _reserve_worktree(self, role: dict) -> dict:
        mode = role["checkout_mode"]
        repo = Path(role["repo_path"])
        worktree_id = str(uuid4())
        managed, provisioned = 0, 1
        if mode == "shared":
            source = self._role_by_id(role["checkout_role_id"])
            worktree = self.ensure_worktree(source)
        elif mode == "existing":
            path = Path(role["checkout_path"])
            self._verify_checkout(str(repo), path)
            row = self.db.execute(
                "SELECT * FROM task_worktrees WHERE task_id = ? AND path = ?",
                (role["task_id"], str(path)),
            ).fetchone()
            branch = os.fsdecode(_git(path, "branch", "--show-current")).strip() or None
            base_ref = _git(path, "rev-parse", "HEAD").decode("ascii").strip()
            worktree = _record(row)
        else:
            prepared = prepare(
                repo, self.home, worktree_id, role["selector"],
                base=role.get("base_ref"), in_place=False, branch_name=role.get("branch_name"),
            )
            path, base_ref, branch = prepared.path, prepared.base, prepared.branch
            managed, provisioned = 1, 0
            worktree = None

        with self.db:
            if worktree is None:
                effective = self._effective_repo_config(role["repo"], role["repo_path"])
                setup_pending = int(bool(managed and effective["setup"]))
                worktree = {
                    "id": worktree_id, "task_id": role["task_id"], "repo_id": role["repo_id"],
                    "path": str(path), "branch": branch, "base_ref": base_ref,
                    "managed": managed, "provisioned": provisioned, "setup_pending": setup_pending,
                }
                self._insert_worktree(worktree)
            self.db.execute(
                "INSERT INTO role_worktrees (role_id, worktree_id, access, is_primary) VALUES (?, ?, ?, 1)",
                (role["id"], worktree["id"], role["access"]),
            )
        return {**worktree, "access": role["access"], "is_primary": 1}

    def _reserve_sibling_worktrees(self, role: dict, root: Path, aliases: list[str]) -> None:
        worktrees = []
        for index, alias in enumerate(aliases):
            repository = self.db.execute("SELECT * FROM repositories WHERE alias = ?", (alias,)).fetchone()
            worktree_id = str(uuid4())
            base = role.get("base_ref") if index == 0 else None
            branch_override = role.get("branch_name") or f"stagehands/{role['selector']}-{role['id']}"
            prepared = prepare(
                Path(repository["path"]), self.home, worktree_id, role["selector"],
                base=base, in_place=False, branch_name=branch_override,
            )
            effective = self._effective_repo_config(alias, repository["path"])
            worktrees.append({
                "id": worktree_id, "task_id": role["task_id"], "repo_id": repository["id"],
                "path": str(root / alias), "branch": prepared.branch,
                "base_ref": prepared.base, "managed": 1, "provisioned": 0,
                "setup_pending": int(bool(effective["setup"])),
            })
        with self.write():
            for index, tree in enumerate(worktrees):
                self._insert_worktree(tree)
                self.db.execute(
                    "INSERT INTO role_worktrees (role_id, worktree_id, access, is_primary) VALUES (?, ?, ?, ?)",
                    (role["id"], tree["id"], role["access"], int(index == 0)),
                )

    def exclusive_managed_worktrees(self, role_id: str) -> list[dict]:
        """Return managed worktrees referenced only by this role."""
        return [dict(row) for row in self.db.execute(
            """SELECT task_worktrees.*, repositories.alias AS repo, repositories.path AS repo_path
            FROM task_worktrees
            JOIN role_worktrees ON task_worktrees.id = role_worktrees.worktree_id
            JOIN repositories ON repositories.id = task_worktrees.repo_id
            WHERE role_worktrees.role_id = ? AND task_worktrees.managed = 1
              AND NOT EXISTS (
                  SELECT 1 FROM role_worktrees other
                  WHERE other.worktree_id = task_worktrees.id AND other.role_id != ?
              )""",
            (role_id, role_id),
        )]

    def task_managed_worktrees(self, task_id: str) -> list[dict]:
        """Return all managed worktrees belonging to a task."""
        return [dict(row) for row in self.db.execute(
            """SELECT task_worktrees.*, repositories.alias AS repo, repositories.path AS repo_path
            FROM task_worktrees
            JOIN repositories ON repositories.id = task_worktrees.repo_id
            WHERE task_worktrees.task_id = ? AND task_worktrees.managed = 1""",
            (task_id,),
        )]

    def delete_role_records(self, role_id: str) -> dict:
        role = self._role_by_id(role_id)
        dependents = [
            r["selector"] for r in self.db.execute(
                """SELECT tasks.label || '/' || roles.name AS selector
                FROM roles JOIN tasks ON tasks.id = roles.task_id
                WHERE roles.checkout_role_id = ? ORDER BY selector""",
                (role_id,),
            )
        ]
        if dependents:
            raise OrchestrateError(
                f"Cannot remove {role['selector']} while other roles share its checkout: "
                f"{', '.join(dependents)}. Remove them first."
            )
        session_ids = [
            row["id"] for row in self.db.execute("SELECT id FROM sessions WHERE role_id = ?", (role_id,))
        ]
        link_ids = [
            row["id"] for row in self.db.execute(
                "SELECT id FROM links WHERE source_role_id = ? OR target_role_id = ?", (role_id, role_id)
            )
        ]
        exclusive_wt_ids = [row["id"] for row in self.exclusive_managed_worktrees(role_id)]
        with self.write():
            self.db.execute("UPDATE roles SET active_session_id = NULL WHERE id = ?", (role_id,))
            if session_ids:
                placeholders = ",".join("?" for _ in session_ids)
                self.db.execute(
                    f"UPDATE events SET session_id = NULL, turn_id = NULL WHERE session_id IN ({placeholders})",
                    session_ids,
                )
                self.db.execute(
                    f"UPDATE turns SET handoff_id = NULL WHERE session_id IN ({placeholders})",
                    session_ids,
                )
                self.db.execute(
                    f"DELETE FROM turns WHERE session_id IN ({placeholders})",
                    session_ids,
                )
                self.db.execute(
                    f"DELETE FROM handoffs WHERE source_session_id IN ({placeholders}) "
                    f"OR target_session_id IN ({placeholders})",
                    [*session_ids, *session_ids],
                )
            if link_ids:
                placeholders = ",".join("?" for _ in link_ids)
                self.db.execute(
                    f"UPDATE turns SET handoff_id = NULL WHERE handoff_id IN "
                    f"(SELECT id FROM handoffs WHERE link_id IN ({placeholders}))",
                    link_ids,
                )
                self.db.execute(f"DELETE FROM handoffs WHERE link_id IN ({placeholders})", link_ids)
                self.db.execute(f"DELETE FROM links WHERE id IN ({placeholders})", link_ids)
            self.db.execute(
                "UPDATE turns SET handoff_id = NULL WHERE handoff_id IN "
                "(SELECT id FROM handoffs WHERE target_role_id = ?)",
                (role_id,),
            )
            self.db.execute("DELETE FROM handoffs WHERE target_role_id = ?", (role_id,))
            self.db.execute("DELETE FROM role_worktrees WHERE role_id = ?", (role_id,))
            self.db.execute("DELETE FROM role_extra_repos WHERE role_id = ?", (role_id,))
            self.db.execute("DELETE FROM sessions WHERE role_id = ?", (role_id,))
            self.db.execute("DELETE FROM roles WHERE id = ?", (role_id,))
            for wt_id in exclusive_wt_ids:
                self.db.execute("DELETE FROM task_worktrees WHERE id = ?", (wt_id,))
            self.db.execute(
                "DELETE FROM task_worktrees WHERE task_id = ? AND id NOT IN (SELECT worktree_id FROM role_worktrees)",
                (role["task_id"],),
            )
            self.event(
                "role.removed", task_id=role["task_id"],
                payload={"id": role_id, "selector": role["selector"]},
            )
        return role

    def delete_task_records(self, label: str) -> dict:
        task = self.task(label)
        task_id = task["id"]
        role_ids = [
            row["id"] for row in self.db.execute("SELECT id FROM roles WHERE task_id = ?", (task_id,))
        ]
        session_ids = [
            row["id"] for row in self.db.execute(
                "SELECT s.id FROM sessions s JOIN roles r ON r.id = s.role_id WHERE r.task_id = ?",
                (task_id,),
            )
        ]
        with self.write():
            self.db.execute(
                "UPDATE events SET task_id = NULL, session_id = NULL, turn_id = NULL WHERE task_id = ?",
                (task_id,),
            )
            if session_ids:
                placeholders = ",".join("?" for _ in session_ids)
                self.db.execute(
                    f"UPDATE events SET session_id = NULL, turn_id = NULL WHERE session_id IN ({placeholders})",
                    session_ids,
                )
            self.db.execute("UPDATE roles SET active_session_id = NULL, checkout_role_id = NULL WHERE task_id = ?", (task_id,))
            if session_ids:
                placeholders = ",".join("?" for _ in session_ids)
                self.db.execute(f"DELETE FROM turns WHERE session_id IN ({placeholders})", session_ids)
            self.db.execute(
                "DELETE FROM handoffs WHERE link_id IN (SELECT id FROM links WHERE task_id = ?)", (task_id,)
            )
            self.db.execute("DELETE FROM links WHERE task_id = ?", (task_id,))
            if role_ids:
                placeholders = ",".join("?" for _ in role_ids)
                self.db.execute(f"DELETE FROM role_worktrees WHERE role_id IN ({placeholders})", role_ids)
                self.db.execute(f"DELETE FROM role_extra_repos WHERE role_id IN ({placeholders})", role_ids)
                self.db.execute(f"DELETE FROM sessions WHERE role_id IN ({placeholders})", role_ids)
            self.db.execute("DELETE FROM roles WHERE task_id = ?", (task_id,))
            self.db.execute("DELETE FROM task_worktrees WHERE task_id = ?", (task_id,))
            self.db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            self.event("task.deleted", payload={"id": task_id, "label": label})
        return task

    def _insert_worktree(self, worktree: dict) -> None:
        self.db.execute(
            """INSERT INTO task_worktrees
            (id, task_id, repo_id, path, branch, base_ref, managed, provisioned, setup_pending)
            VALUES (:id, :task_id, :repo_id, :path, :branch, :base_ref, :managed, :provisioned, :setup_pending)""",
            worktree,
        )

    def event(
        self,
        kind: str,
        task_id: str | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
        actor_id: str = "operator",
        payload: dict | None = None,
    ) -> dict:
        now = _now()
        standalone = not self.db.in_transaction
        cursor = self.db.execute(
            """INSERT INTO events (task_id, session_id, turn_id, actor_id, kind, payload, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (task_id, session_id, turn_id, actor_id, kind, json.dumps(payload or {}), now),
        )
        if standalone:
            self.db.commit()
        return {
            "v": 1, "seq": cursor.lastrowid, "event": kind, "task_id": task_id,
            "session_id": session_id, "turn_id": turn_id, "actor_id": actor_id,
            "payload": payload or {}, "timestamp": now,
        }

    def events(self, after: int = 0, session_id: str | None = None, limit: int = 1000) -> list[dict]:
        query = "SELECT * FROM events WHERE sequence > ?"
        values: tuple = (after,)
        if session_id is not None:
            query += " AND session_id = ?"
            values += (session_id,)
        rows = self.db.execute(query + " ORDER BY sequence LIMIT ?", (*values, limit))
        return self._event_rows(rows)

    def recent_activity(
        self, session_id: str, kinds: tuple[str, ...], limit: int,
    ) -> list[dict]:
        placeholders = ", ".join("?" for _ in kinds)
        rows = self.db.execute(
            f"SELECT * FROM events WHERE session_id = ? AND kind IN ({placeholders}) "
            "AND (kind NOT IN ('item.started', 'item.completed') "
            "OR json_extract(payload, '$.item.type') NOT IN ('agentMessage', 'reasoning', 'userMessage')) "
            "ORDER BY sequence DESC LIMIT ?",
            (session_id, *kinds, limit),
        )
        return self._event_rows(reversed(rows.fetchall()))

    @staticmethod
    def _event_rows(rows) -> list[dict]:
        return [{
            "v": 1, "seq": row["sequence"], "event": row["kind"], "task_id": row["task_id"],
            "session_id": row["session_id"], "turn_id": row["turn_id"], "actor_id": row["actor_id"],
            "payload": json.loads(row["payload"]), "timestamp": row["timestamp"],
        } for row in rows]
