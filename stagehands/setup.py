"""Environment detection, actionable warnings, and interactive dependency setup."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys

from .errors import OrchestrateError


def _sudo_prefix() -> list[str]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    return ["sudo"] if shutil.which("sudo") else []


def detect_tmux_installer(
    *, platform: str | None = None, which=shutil.which
) -> tuple[str, list[str]] | None:
    """Detect the host OS package manager and command to install tmux."""
    target = platform or sys.platform
    if target == "darwin":
        if which("brew"):
            return ("Homebrew", ["brew", "install", "tmux"])
        if which("port"):
            return ("MacPorts", [*_sudo_prefix(), "port", "install", "tmux"])
        return None
    if target.startswith("linux"):
        sudo = _sudo_prefix()
        for name, binary, args in (
            ("apt", "apt-get", [*sudo, "apt-get", "install", "-y", "tmux"]),
            ("dnf", "dnf", [*sudo, "dnf", "install", "-y", "tmux"]),
            ("pacman", "pacman", [*sudo, "pacman", "-S", "--noconfirm", "tmux"]),
            ("zypper", "zypper", [*sudo, "zypper", "install", "-y", "tmux"]),
            ("apk", "apk", [*sudo, "apk", "add", "tmux"]),
            ("Homebrew", "brew", ["brew", "install", "tmux"]),
        ):
            if which(binary):
                return (name, args)
    return None


def tmux_install_hint(*, platform: str | None = None, which=shutil.which) -> str:
    installer = detect_tmux_installer(platform=platform, which=which)
    if installer is not None:
        _, argv = installer
        return f"Install it with: {shlex.join(argv)}"
    if (platform or sys.platform) == "darwin":
        return "Install Homebrew (https://brew.sh) and run: brew install tmux"
    return "Install tmux using your system package manager and make sure it is on PATH."


def install_tmux(*, platform: str | None = None, which=shutil.which) -> list[str]:
    """Run the detected system package manager to install tmux."""
    installer = detect_tmux_installer(platform=platform, which=which)
    if installer is None:
        raise OrchestrateError(f"Could not detect a supported package manager. {tmux_install_hint(platform=platform, which=which)}")
    manager, argv = installer
    print(f"Installing tmux via {manager}: {shlex.join(argv)}", file=sys.stderr, flush=True)
    try:
        result = subprocess.run(argv, check=False)
    except OSError as exc:
        raise OrchestrateError(f"Could not run {argv[0]}: {exc}") from exc
    if result.returncode != 0:
        raise OrchestrateError(
            f"Installing tmux failed (exit {result.returncode}). Try running manually: {shlex.join(argv)}"
        )
    if not which("tmux"):
        raise OrchestrateError(
            "tmux installation finished, but 'tmux' is still not on PATH. Open a new shell or update PATH."
        )
    return argv


def ensure_tmux(*, interactive: bool = True, auto_install: bool = False) -> None:
    """Ensure tmux is installed, optionally offering to install it via the system package manager."""
    if shutil.which("tmux"):
        return
    hint = tmux_install_hint()
    installer = detect_tmux_installer()
    if auto_install:
        install_tmux()
        return
    if interactive and installer is not None and sys.stdin.isatty() and sys.stdout.isatty():
        _, argv = installer
        command = shlex.join(argv)
        print(
            "Warning: tmux is required for the stagehands terminal board, but it was not found on PATH.",
            file=sys.stderr,
        )
        try:
            answer = input(f"Install tmux now with '{command}'? [Y/n] ").strip().lower()
        except EOFError:
            answer = "n"
        if answer in ("", "y", "yes"):
            install_tmux()
            return
    raise OrchestrateError(
        f"The terminal workspace requires tmux. {hint} "
        "(Other CLI commands like 'stagehands ps' and 'stagehands watch --follow' work without tmux.)"
    )


def doctor_warnings(report: dict, *, platform: str | None = None, which=shutil.which) -> list[dict]:
    """Build actionable warnings from a doctor report."""
    tools = report.get("tools") or {}
    daemon = report.get("daemon") or {}
    warnings: list[dict] = []

    if not (tools.get("git") or {}).get("path"):
        warnings.append({
            "level": "error",
            "component": "git",
            "message": "git is missing. Install Git to manage worktrees and repositories.",
        })
    if not any((tools.get(name) or {}).get("path") for name in ("codex", "claude", "gemini")):
        warnings.append({
            "level": "error",
            "component": "providers",
            "message": "None of codex, claude, or gemini CLI was found on PATH. Install at least one provider CLI.",
        })
    if not (tools.get("tmux") or {}).get("path"):
        warnings.append({
            "level": "warning",
            "component": "tmux",
            "message": f"tmux is not installed (required for 'stagehands board'). {tmux_install_hint(platform=platform, which=which)}",
        })
    if not (tools.get("gh") or {}).get("path"):
        warnings.append({
            "level": "info",
            "component": "gh",
            "message": "GitHub CLI (gh) is not installed (optional; needed for PR checks in 'stagehands review --ci').",
        })
    if not daemon.get("running"):
        warnings.append({
            "level": "info",
            "component": "daemon",
            "message": "The local daemon is not running yet. Start it with: stagehands daemon start",
        })
    return warnings


def format_doctor(report: dict) -> list[str]:
    """Format a human-readable health check report with clear warnings."""
    daemon = report.get("daemon") or {}
    daemon_status = f"running (pid {daemon['pid']})" if daemon.get("running") else "stopped"
    lines = [
        f"stagehands {report.get('version', '')}",
        f"State   {report.get('state_path', '')}",
        f"Daemon  {daemon_status}",
        "",
        "Tools:",
    ]
    for name, info in (report.get("tools") or {}).items():
        path = info.get("path")
        version = info.get("version")
        if path:
            detail = f"{version} ({path})" if version else path
            lines.append(f"  ok       {name:<8} {detail}")
        else:
            tag = "missing" if name in ("git", "tmux") else "absent"
            lines.append(f"  {tag:<8} {name:<8} not found on PATH")
    warnings = report.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("Warnings:")
        for item in warnings:
            prefix = item.get("level", "warning").upper()
            lines.append(f"  [{prefix}] {item['message']}")
    return lines
