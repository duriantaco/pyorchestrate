from hashlib import sha256
import os
from pathlib import Path
import stat

from .errors import OrchestrateError


def home() -> Path:
    override = os.environ.get("STAGEHANDS_HOME")
    if override:
        return Path(override).expanduser().resolve()
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return (state / "stagehands").expanduser().resolve()


def socket_path(state: Path) -> Path:
    path = state / "run" / "daemon.sock"
    if len(os.fsencode(path)) <= 100:
        return path
    digest = sha256(os.fsencode(state)).hexdigest()[:20]
    return Path("/tmp") / f"stagehands-{os.getuid()}-{digest}" / "daemon.sock"


def private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise OrchestrateError(f"State directory must be owned by you with mode 0700: {path}")
    return path
