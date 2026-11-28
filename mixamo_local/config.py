import os
import secrets
from pathlib import Path

DEFAULT_PORT = 8765
MAX_UPLOAD = 128 * 1024 * 1024


def data_dir() -> Path:
    default = Path.home() / "Library" / "Application Support" / "Mixamo Local"
    root = Path(os.environ.get("MIXAMO_DATA_DIR", default)).expanduser()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root.resolve()


def local_key(root: Path) -> str:
    # A fully written hard link becomes visible atomically to concurrent CLI processes.
    path = root / "local.key"
    if not path.exists():
        pending = root / (".key-" + secrets.token_hex(8))
        try:
            fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(secrets.token_urlsafe(36))
            try:
                os.link(pending, path)
            except FileExistsError:
                pass
        finally:
            pending.unlink(missing_ok=True)
    return path.read_text().strip()
