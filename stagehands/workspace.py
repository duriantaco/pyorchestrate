import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import OrchestrateError


# A caller running inside a Git hook can inherit pointers to a different checkout.
_GIT_LOCAL_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_INTERNAL_SUPER_PREFIX",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
)


def _git(repo: Path, *args: str) -> bytes:
    env = os.environ.copy()
    for key in _GIT_LOCAL_ENV:
        env.pop(key, None)
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], env=env, capture_output=True
        )
    except FileNotFoundError as error:
        raise OrchestrateError("Git is required to manage worktrees.") from error
    if result.returncode:
        detail = os.fsdecode(result.stderr).strip()
        raise OrchestrateError(detail or f"git {args[0]} failed in {repo}")
    return result.stdout


def _worktrees(repo: Path) -> tuple[Path, ...]:
    output = _git(repo, "worktree", "list", "--porcelain", "-z")
    prefix = b"worktree "
    return tuple(
        Path(os.fsdecode(field[len(prefix) :]))
        for field in output.split(b"\0")
        if field.startswith(prefix)
    )


def _git_path(repo: Path, option: str) -> Path:
    output = _git(repo, "rev-parse", "--path-format=absolute", option)
    return Path(os.fsdecode(output).removesuffix("\n")).resolve()


@dataclass(frozen=True)
class Workspace:
    repo: Path
    path: Path
    branch: str | None
    base: str | None

    def create(self, *, reuse_branch: bool = False) -> None:
        if self.branch is None:
            self.validate()
            return
        if self.path.exists() or self.path.is_symlink():
            raise OrchestrateError(f"Worktree path already exists: {self.path}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        assert self.base is not None
        if reuse_branch:
            ref = f"refs/heads/{self.branch}"
            saved = _git(self.repo, "for-each-ref", "--format=%(refname)", ref).splitlines()
            if ref.encode() in saved:
                commit = _git(self.repo, "rev-parse", "--verify", ref).decode("ascii").strip()
                if commit != self.base:
                    raise OrchestrateError(f"Reserved worktree branch {self.branch} changed since it was saved.")
                _git(self.repo, "worktree", "add", "--", str(self.path), self.branch)
                return
        _git(self.repo, "worktree", "add", "-b", self.branch, "--", str(self.path), self.base)

    def validate(self) -> None:
        if not self.path.is_dir():
            raise OrchestrateError(f"Workspace directory is missing: {self.path}")
        if self.branch is not None:
            if not self._registered():
                raise OrchestrateError(f"Worktree is no longer registered: {self.path}")
            self._validate_checkout()

    def check_removable(self) -> None:
        if self._registered_for_removal() and self.path.is_dir():
            changes = _git(
                self.path,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=none",
            )
            if changes:
                raise OrchestrateError(
                    f"Worktree contains modified or untracked files: {self.path}. "
                    "Commit, stash, or move them before removing the session."
                )

    def remove(self, *, force: bool = False, delete_branch: bool = False) -> bool:
        """Remove a managed Git worktree and optionally delete its branch.

        Returns True when the branch was deleted.
        """
        if self._registered_for_removal():
            if not force:
                self.check_removable()
                _git(self.repo, "worktree", "remove", "--", str(self.path))
            else:
                _git(self.repo, "worktree", "remove", "--force", "--", str(self.path))
        elif self.branch is not None and self.path.exists():
            if not force:
                raise OrchestrateError(f"Directory is not a registered worktree: {self.path}")
            _git(self.repo, "worktree", "prune")
        else:
            if self.branch is not None:
                _git(self.repo, "worktree", "prune")

        if not delete_branch or self.branch is None:
            return False
        ref = f"refs/heads/{self.branch}"
        existing = _git(self.repo, "for-each-ref", "--format=%(refname)", ref).splitlines()
        if ref.encode() not in existing:
            return False
        flag = "-D" if force else "-d"
        try:
            _git(self.repo, "branch", flag, "--", self.branch)
            return True
        except OrchestrateError:
            if force:
                raise
            return False

    def _registered(self) -> bool:
        return self.path in _worktrees(self.repo)[1:]

    def _validate_checkout(self) -> None:
        if (
            self.path.is_symlink()
            or _git_path(self.path, "--show-toplevel") != self.path
            or _git_path(self.path, "--git-common-dir")
            != _git_path(self.repo, "--git-common-dir")
        ):
            raise OrchestrateError(f"Directory is no longer the managed worktree: {self.path}")

    def _registered_for_removal(self) -> bool:
        if self.branch is None:
            return False
        present = self.path.exists() or self.path.is_symlink()
        if not self._registered():
            if present:
                raise OrchestrateError(f"Directory is not a registered worktree: {self.path}")
            return False
        if present:
            self._validate_checkout()
        return True


def prepare(
    repo: Path,
    home: Path,
    session_id: str,
    name: str,
    base: str | None,
    in_place: bool,
    *,
    branch_name: str | None = None,
) -> Workspace:
    source = repo.expanduser().resolve()
    if not source.is_dir():
        raise OrchestrateError(f"Workspace directory does not exist: {source}")
    if in_place:
        if base is not None:
            raise OrchestrateError("--base requires a Git worktree.")
        if branch_name is not None:
            raise OrchestrateError("--branch requires a Git worktree.")
        return Workspace(repo=source, path=source, branch=None, base=None)

    try:
        projects = _worktrees(source)
    except OrchestrateError as error:
        raise OrchestrateError(f"Cannot identify a Git repository in {source}. {error}") from error
    if not projects:
        raise OrchestrateError(f"No Git worktree found in {source}.")

    revision = "HEAD" if base is None else base
    try:
        commit = _git(source, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    except OrchestrateError as error:
        raise OrchestrateError(f"Cannot resolve {revision!r} to a commit in {source}.") from error

    branch = branch_name if branch_name is not None else f"stagehands/{name}-{session_id}"
    try:
        _git(source, "check-ref-format", f"refs/heads/{branch}")
    except OrchestrateError as error:
        raise OrchestrateError(f"Invalid Git branch name {branch!r}.") from error
    return Workspace(
        repo=projects[0].resolve(),
        path=home.expanduser().resolve() / "worktrees" / session_id,
        branch=branch,
        base=commit.decode("ascii").strip(),
    )
