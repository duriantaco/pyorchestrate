import asyncio
from collections.abc import Iterable, Mapping
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal

from .errors import OrchestrateError
from .workspace import _GIT_LOCAL_ENV


_OUTPUT_LIMIT = 64 * 1024
DEFAULT_TIMEOUTS = {"setup": 300, "run": 120, "teardown": 60}
_MAX_TIMEOUT = 3600
_REPO_CONFIG_NAMES = (".stagehands.yaml", ".stagehands/config.yaml")
_WORKTREE_INCLUDE = ".worktreeinclude"
_MAX_INCLUDE_FILES = 256
_MAX_INCLUDE_BYTES = 16 * 1024 * 1024


def validate_timeout(value: object, action: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= _MAX_TIMEOUT:
        raise OrchestrateError(
            f"Workspace {action} timeout must be an integer between 1 and {_MAX_TIMEOUT} seconds."
        )
    return value


def _safe_repo_file(repo_root: Path, relative: str) -> Path | None:
    root = repo_root.resolve()
    candidate = root / relative
    if not candidate.exists():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None
    return resolved


def load_repo_config(repo_root: Path) -> dict:
    """Read optional repo-committed lifecycle defaults from the main checkout."""
    config_path = None
    for name in _REPO_CONFIG_NAMES:
        config_path = _safe_repo_file(repo_root, name)
        if config_path is not None:
            break
    if config_path is None:
        return {}
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as error:
        raise OrchestrateError(f"Could not read {config_path}: {error}") from error
    if not text.strip():
        return {}
    try:
        import yaml
    except ImportError:
        stripped = text.lstrip()
        if stripped.startswith("{"):
            try:
                data = json.loads(text)
            except ValueError as error:
                raise OrchestrateError(f"Invalid repository config {config_path}: {error}") from error
        else:
            return {}
    else:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as error:
            raise OrchestrateError(f"Invalid repository config {config_path}: {error}") from error
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise OrchestrateError(f"Repository config {config_path} must be a mapping.")
    allowed = {"setup", "run", "teardown", "setup_timeout", "run_timeout", "teardown_timeout", "worktree_include"}
    unknown = set(data) - allowed
    if unknown:
        raise OrchestrateError(
            f"Unknown field in {config_path.name}: {', '.join(sorted(map(str, unknown)))}."
        )
    parsed: dict = {}
    for action in ("setup", "run", "teardown"):
        if action in data:
            value = data[action]
            if value is not None and (not isinstance(value, str) or "\0" in value or len(value) > 8192):
                raise OrchestrateError(f"{config_path.name}: {action} must be a shell command up to 8192 chars.")
            parsed[action] = value if value and value.strip() else None
        timeout_key = f"{action}_timeout"
        if timeout_key in data:
            parsed[timeout_key] = validate_timeout(data[timeout_key], action)
    if "worktree_include" in data:
        patterns = data["worktree_include"]
        if patterns is None:
            parsed["worktree_include"] = []
        elif isinstance(patterns, list) and all(isinstance(item, str) for item in patterns):
            parsed["worktree_include"] = [item.strip() for item in patterns if item.strip()]
        else:
            raise OrchestrateError(f"{config_path.name}: worktree_include must be a list of path patterns.")
    return parsed


def _parse_include_patterns(repo_root: Path, extra_patterns: Iterable[str] = ()) -> list[str]:
    patterns: list[str] = []
    include_file = _safe_repo_file(repo_root, _WORKTREE_INCLUDE)
    if include_file is not None:
        try:
            lines = include_file.read_text(encoding="utf-8").splitlines()
        except OSError as error:
            raise OrchestrateError(f"Could not read {include_file}: {error}") from error
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                patterns.append(stripped)
    for pattern in extra_patterns:
        stripped = pattern.strip()
        if stripped and not stripped.startswith("#"):
            patterns.append(stripped)
    return list(dict.fromkeys(patterns))


def _valid_include_pattern(pattern: str) -> bool:
    if "\0" in pattern or pattern.startswith(("/", "\\")):
        return False
    parts = Path(pattern).parts
    if not parts or ".." in parts or any(part.lower() == ".git" for part in parts):
        return False
    return True


def copy_worktree_includes(
    repo_root: Path, worktree_path: Path, *, extra_patterns: Iterable[str] = ()
) -> list[str]:
    """Copy gitignored local files listed in .worktreeinclude into a fresh worktree."""
    root = repo_root.resolve()
    dest_root = worktree_path.resolve()
    if root == dest_root:
        return []
    patterns = _parse_include_patterns(root, extra_patterns)
    if not patterns:
        return []

    copied: list[str] = []
    seen: set[Path] = set()
    total_bytes = 0
    for pattern in patterns:
        if not _valid_include_pattern(pattern):
            raise OrchestrateError(f"Unsafe .worktreeinclude pattern: {pattern!r}")
        for match in sorted(root.glob(pattern)):
            if match.is_symlink():
                continue
            try:
                resolved = match.resolve(strict=True)
            except OSError:
                continue
            if not resolved.is_relative_to(root):
                continue
            relative = resolved.relative_to(root)
            if any(part.lower() == ".git" for part in relative.parts):
                continue
            if not resolved.is_file() or relative in seen:
                continue
            seen.add(relative)
            target = dest_root / relative
            # Never overwrite tracked files already checked out in the worktree.
            if target.exists() or target.is_symlink():
                continue
            if len(copied) >= _MAX_INCLUDE_FILES:
                raise OrchestrateError(f".worktreeinclude matched more than {_MAX_INCLUDE_FILES} files.")
            size = resolved.stat().st_size
            if total_bytes + size > _MAX_INCLUDE_BYTES:
                raise OrchestrateError(
                    f".worktreeinclude files exceed the {_MAX_INCLUDE_BYTES // (1024 * 1024)} MiB safety limit."
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.parent.resolve().is_relative_to(dest_root):
                raise OrchestrateError(f"Refusing to copy outside worktree: {relative.as_posix()}")
            shutil.copy2(resolved, target)
            total_bytes += size
            copied.append(relative.as_posix())
    return copied


def workspace_env(role: Mapping[str, object], worktree: Mapping[str, object]) -> dict[str, str]:
    """Standard STAGEHANDS_* environment variables for lifecycle scripts."""
    return {
        "STAGEHANDS_ROOT_PATH": str(worktree.get("repo_path") or ""),
        "STAGEHANDS_WORKTREE_PATH": str(worktree.get("path") or ""),
        "STAGEHANDS_REPO_ALIAS": str(worktree.get("repo") or ""),
        "STAGEHANDS_TASK": str(role.get("task_label") or ""),
        "STAGEHANDS_ROLE": str(role.get("name") or ""),
        "STAGEHANDS_SELECTOR": str(role.get("selector") or ""),
        "STAGEHANDS_BRANCH": str(worktree.get("branch") or ""),
    }


async def _capture(reader: asyncio.StreamReader, tail: bytearray) -> bool:
    truncated = False
    while chunk := await reader.read(8192):
        tail.extend(chunk)
        if len(tail) > _OUTPUT_LIMIT:
            del tail[:-_OUTPUT_LIMIT]
            truncated = True
    return truncated


def _terminate(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


async def run_command(
    command: str,
    checkout: Path,
    *,
    timeout: float = 60,
    env: Mapping[str, str] | None = None,
) -> dict:
    """Run a foreground shell command with bounded output and elapsed time."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    read_fd, write_fd = os.pipe()
    tail = bytearray()
    run_env = {key: value for key, value in os.environ.items() if key not in _GIT_LOCAL_ENV}
    if env:
        run_env.update(env)
    try:
        with os.fdopen(read_fd, "rb") as source, os.fdopen(write_fd, "wb") as sink:
            transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), source)
            try:
                process = await asyncio.create_subprocess_exec(
                    "/bin/sh", "-c", command, cwd=checkout, env=run_env, start_new_session=True,
                    stdin=asyncio.subprocess.DEVNULL, stdout=sink, stderr=asyncio.subprocess.STDOUT,
                )
                sink.close()
                capture = asyncio.create_task(_capture(reader, tail))
                timed_out = False
                try:
                    async with asyncio.timeout(timeout):
                        await process.wait()
                        await asyncio.shield(capture)
                except TimeoutError:
                    timed_out = True
                    _terminate(process)
                    transport.close()
                    await process.wait()
                except BaseException:
                    _terminate(process)
                    capture.cancel()
                    with suppress(asyncio.CancelledError):
                        await capture
                    await process.wait()
                    raise
                truncated = await capture
            finally:
                transport.close()
    except OSError as error:
        raise OrchestrateError(f"Could not run workspace command in {checkout}: {error}") from error

    output = tail.decode("utf-8", errors="replace")
    if truncated:
        output = "[Earlier output truncated]\n" + output
    return {"exit_code": None if timed_out else process.returncode, "output": output, "timed_out": timed_out}
