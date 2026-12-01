#!/bin/sh
# Install stagehands into an isolated virtual environment (PEP 668 safe)
# and expose it on ~/.local/bin/stagehands.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/duriantaco/stagehands/main/install.sh | sh
#   ./install.sh                    # install from a local git clone
#   STAGEHANDS_EDITABLE=1 ./install.sh

set -eu

REPO_URL="https://github.com/duriantaco/stagehands.git"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
VENV_DIR="${STAGEHANDS_VENV:-$DATA_HOME/stagehands/venv}"
BIN_DIR="${STAGEHANDS_BIN_DIR:-$HOME/.local/bin}"

say() {
    printf '%s\n' "$*"
}

err() {
    printf 'stagehands installer: %s\n' "$*" >&2
    exit 1
}

find_python() {
    for candidate in "${STAGEHANDS_PYTHON:-}" python3 python3.14 python3.13 python3.12 python3.11; do
        [ -n "$candidate" ] || continue
        if command -v "$candidate" >/dev/null 2>&1; then
            if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
                command -v "$candidate"
                return 0
            fi
        fi
    done
    return 1
}

PYTHON="$(find_python || true)"
if [ -z "$PYTHON" ]; then
    err "Python 3.11 or newer is required. Install Python 3.11+ (e.g. 'brew install python') and re-run."
fi

# Determine package source: local checkout if run inside the repo, otherwise GitHub.
SCRIPT_DIR=""
if [ -n "${0:-}" ] && [ -f "$0" ]; then
    SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
fi

if [ -n "${STAGEHANDS_INSTALL_SPEC:-}" ]; then
    INSTALL_SPEC="$STAGEHANDS_INSTALL_SPEC"
elif [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/pyproject.toml" ] && [ -d "$SCRIPT_DIR/stagehands" ]; then
    INSTALL_SPEC="$SCRIPT_DIR"
else
    if ! command -v git >/dev/null 2>&1; then
        err "Git is required to install stagehands from source."
    fi
    INSTALL_SPEC="git+$REPO_URL"
fi

say "Using Python: $PYTHON"
say "Installing stagehands into $VENV_DIR..."

mkdir -p "$(dirname "$VENV_DIR")" "$BIN_DIR"
if [ ! -x "$VENV_DIR/bin/python" ]; then
    "$PYTHON" -m venv "$VENV_DIR"
fi

if [ "${STAGEHANDS_EDITABLE:-0}" = "1" ] && [ -d "$INSTALL_SPEC" ]; then
    "$VENV_DIR/bin/python" -m pip install --upgrade --quiet -e "$INSTALL_SPEC"
else
    "$VENV_DIR/bin/python" -m pip install --upgrade --force-reinstall --quiet "$INSTALL_SPEC"
fi

ln -sf "$VENV_DIR/bin/stagehands" "$BIN_DIR/stagehands"
say "Linked $BIN_DIR/stagehands"

case ":${PATH:-}:" in
    *":$BIN_DIR:"*) ;;
    *)
        SHELL_NAME="$(basename "${SHELL:-sh}")"
        RC_FILE="~/.profile"
        if [ "$SHELL_NAME" = "zsh" ]; then
            RC_FILE="~/.zshrc"
        elif [ "$SHELL_NAME" = "bash" ]; then
            RC_FILE="~/.bashrc"
        fi
        say ""
        say "Warning: $BIN_DIR is not on your PATH."
        say "Add it by running:"
        say "  echo 'export PATH=\"$BIN_DIR:\$PATH\"' >> $RC_FILE && source $RC_FILE"
        ;;
esac

say ""
if ! command -v tmux >/dev/null 2>&1 && [ -r /dev/tty ] && [ -w /dev/tty ]; then
    "$BIN_DIR/stagehands" doctor --fix </dev/tty >/dev/tty 2>&1 || "$BIN_DIR/stagehands" doctor || true
else
    "$BIN_DIR/stagehands" doctor || true
fi

say ""
say "Done! Start the daemon and try it in any Git repo:"
say "  stagehands daemon start"
say "  stagehands quick 'Inspect this repo and summarize the architecture.' --board"
