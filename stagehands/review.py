"""Inspect the current checkout and its pull request without changing either."""

import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import subprocess
from tempfile import TemporaryFile
import time

from .errors import OrchestrateError
from .workspace import _GIT_LOCAL_ENV


_DIFF_LIMIT = 128 * 1024
_DIFF_TIMEOUT = 8
_GH_TIMEOUT = 8
_PR_FIELDS = "number,title,url,state,headRefOid,statusCheckRollup"
_TERMINAL_CONTROLS = {
    code: f"\\x{code:02x}" for code in (*range(32), *range(127, 160)) if code not in (9, 10)
}


def _environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _GIT_LOCAL_ENV}


def _patch(path: Path, args: tuple[str, ...], budget: int, deadline: float) -> tuple[bytes, bool]:
    env = _environment()
    with TemporaryFile() as stderr:
        try:
            with subprocess.Popen(
                ["git", "--no-optional-locks", "-C", str(path), "diff", "--no-ext-diff",
                 "--no-textconv", "--no-color", "--ignore-submodules=none", "--submodule=short",
                 *args, "--"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr,
            ) as process, DefaultSelector() as selector:
                assert process.stdout is not None
                selector.register(process.stdout, EVENT_READ)
                data = bytearray()
                try:
                    while len(data) <= budget:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise OrchestrateError("Git diff timed out.")
                        chunk = os.read(process.stdout.fileno(), min(65536, budget + 1 - len(data)))
                        if not chunk:
                            break
                        data.extend(chunk)
                    if len(data) > budget:
                        return bytes(data[:budget]), True
                    if process.wait(timeout=max(0, deadline - time.monotonic())):
                        stderr.seek(0)
                        detail = stderr.read(1024).decode(errors="replace").strip().translate(_TERMINAL_CONTROLS)
                        raise OrchestrateError(detail or "Unable to read worktree diff.")
                finally:
                    if process.poll() is None:
                        process.kill()
        except subprocess.TimeoutExpired as error:
            raise OrchestrateError("Git diff timed out.") from error
        except OSError as error:
            raise OrchestrateError(f"Unable to read worktree diff: {error}") from error
    return bytes(data), False


def _diff(changes: dict) -> tuple[str, bool]:
    path = Path(changes["path"])
    head = changes["head"]
    base = changes["base"] or head
    sections = (
        ("Committed changes", changes["committed"], (base, head)),
        ("Staged changes", changes["staged"], ("--cached", head)),
        ("Unstaged changes", changes["unstaged"], ()),
    )
    patches = []
    budget = _DIFF_LIMIT
    deadline = time.monotonic() + _DIFF_TIMEOUT
    truncated = False
    for title, files, args in sections:
        if not files:
            continue
        prefix = f"\n{title}\n".encode() if patches else f"{title}\n".encode()
        if budget <= len(prefix):
            truncated = True
            break
        patch, truncated = _patch(path, args, budget - len(prefix), deadline)
        if patch:
            patches.append(prefix + patch)
            budget -= len(prefix) + len(patch)
        if truncated:
            break
    return b"".join(patches).decode(errors="replace").translate(_TERMINAL_CONTROLS), truncated


def _ci(state: str, reason: str | None = None) -> dict:
    return {"state": state, "reason": reason, "pr": None, "checks": []}


def _github_status(changes: dict) -> dict:
    if not changes["branch"]:
        return _ci("unavailable", "This checkout has a detached HEAD.")
    env = _environment()
    for key in ("GH_REPO", "GH_DEBUG", "DEBUG", "GH_FORCE_TTY"):
        env.pop(key, None)
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1")
    try:
        result = subprocess.run(
            ["gh", "pr", "view", "--json", _PR_FIELDS], cwd=changes["path"], env=env,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=_GH_TIMEOUT,
        )
    except FileNotFoundError:
        return _ci("unavailable", "GitHub CLI (gh) is unavailable.")
    except subprocess.TimeoutExpired:
        return _ci("unavailable", "GitHub PR lookup timed out.")
    except OSError:
        return _ci("unavailable", "GitHub CLI could not start.")
    if result.returncode:
        error = result.stderr.decode(errors="replace").lower()
        if "no pull requests found" in error:
            return _ci("no_pr", "GitHub has no pull request for this branch.")
        if result.returncode == 4 or "gh auth login" in error:
            return _ci("unavailable", "Sign in to GitHub CLI with gh auth login.")
        return _ci("unavailable", "GitHub PR lookup failed. Check gh access and the checkout remote.")
    try:
        payload = json.loads(result.stdout)
        pr = {
            "number": payload["number"], "title": payload["title"], "url": payload["url"],
            "state": payload["state"], "head": payload["headRefOid"],
        }
        rollup = payload["statusCheckRollup"] or []
        checks = [
            {
                "name": row.get("name") or row.get("context") or "Unnamed check",
                "state": row.get("conclusion") or row.get("status") or row.get("state") or "UNKNOWN",
                "url": row.get("detailsUrl") or row.get("targetUrl"),
            }
            for row in rollup if isinstance(row, dict)
        ]
        if type(pr["number"]) is not int or not all(isinstance(pr[key], str) and pr[key] for key in (
            "title", "url", "state", "head",
        )) or not isinstance(rollup, list):
            raise ValueError("Invalid PR response shape")
    except (KeyError, TypeError, ValueError):
        return _ci("unavailable", "GitHub CLI returned an invalid pull request response.")
    state = "current" if changes["head"] == pr["head"] else "stale"
    return {**_ci(state), "pr": pr, "checks": checks}


def inspect_review(changes: dict | None, *, include_ci: bool = False) -> dict:
    """Read a bounded patch from the status returned by Store.worktree_changes."""
    if changes is None:
        raise OrchestrateError("This role has no checkout yet. Start it to review its changes.")
    diff, truncated = _diff(changes)
    ci = _github_status(changes) if include_ci else _ci("not_requested")
    return {**changes, "diff": diff, "truncated": truncated, "ci": ci}


def _one_line(value: str) -> str:
    # Git paths may contain bytes that the terminal's UTF-8 encoder cannot print.
    line = " ".join(str(value).splitlines()).encode("utf-8", errors="backslashreplace").decode("utf-8")
    return line.translate(_TERMINAL_CONTROLS)


def review_summary(review: dict) -> list[str]:
    """Describe the review snapshot for the CLI and board."""
    branch = _one_line(review["branch"]) if review["branch"] else "detached HEAD"
    lines = [f"{branch} · HEAD {review['head']}"]
    if review["base"]:
        lines.append(f"Base {review['base']}")
    lines.append(
        f"{len(review['committed'])} committed, {len(review['staged'])} staged, "
        f"{len(review['unstaged'])} unstaged, {len(review['untracked'])} untracked"
    )
    untracked = review["untracked"]
    if untracked:
        lines.append("Untracked files. Stage them to include their contents in the diff.")
        lines.extend(f"  {_one_line(path)}" for path in untracked[:20])
        if len(untracked) > 20:
            lines.append(f"  {len(untracked) - 20} more")
    if review["truncated"]:
        lines.append("Diff preview is truncated.")

    ci = review["ci"]
    if pr := ci["pr"]:
        lines.append(f"PR #{pr['number']} · {_one_line(pr['state'])} · {_one_line(pr['title'])}")
        lines.append(_one_line(pr["url"]))
        lines.append(f"PR checks for commit {_one_line(pr['head'])}")
        if ci["state"] == "stale":
            lines.append("The PR checks are for a different commit than local HEAD.")
        if review["dirty"]:
            lines.append("Local uncommitted changes are outside these checks.")
        if ci["checks"]:
            lines.extend(f"  {_one_line(check['state'])} · {_one_line(check['name'])}" for check in ci["checks"])
        else:
            lines.append("GitHub reported no checks for this commit.")
    elif ci["reason"]:
        lines.append(ci["reason"])
    return lines
