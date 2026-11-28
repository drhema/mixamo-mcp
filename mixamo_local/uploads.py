import re
import stat
import zipfile
from pathlib import Path, PurePosixPath

from .config import MAX_UPLOAD

BINARY_FBX = b"Kaydara FBX Binary  \x00\x1a\x00"


def safe_name(name):
    return bool(name and name.strip() and len(name) <= 120 and not any(ord(c) < 32 for c in name))


def verify_upload(path: Path, suffix: str):
    size = path.stat().st_size
    if size == 0 or size > MAX_UPLOAD:
        raise ValueError("Upload is empty or exceeds the 128 MiB limit.")
    with path.open("rb") as stream:
        head = stream.read(2 * 1024 * 1024)
    if suffix == ".fbx":
        if not (head.startswith(BINARY_FBX) or b"FBXHeaderExtension:" in head):
            raise ValueError("The file does not look like FBX.")
    elif suffix == ".obj":
        if not re.search(rb"(?m)^\s*v[ \t]+[-+.\d]", head):
            raise ValueError("No OBJ vertices found near the beginning of the file.")
    elif suffix == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                entries = archive.infolist()
                if len(entries) > 4096 or sum(e.file_size for e in entries) > 4 * MAX_UPLOAD:
                    raise ValueError("ZIP exceeds expanded limits.")
                models = []
                for e in entries:
                    name = PurePosixPath(e.filename.replace("\\", "/"))
                    if name.is_absolute() or ".." in name.parts or ":" in e.filename or e.flag_bits & 1 or stat.S_ISLNK(e.external_attr >> 16):
                        raise ValueError("ZIP contains an unsafe path, symlink, or encrypted member.")
                    if not e.is_dir() and name.suffix.lower() in {".fbx", ".obj"} and "__MACOSX" not in name.parts:
                        models.append(e)
                if len(models) != 1:
                    raise ValueError("ZIP must contain one OBJ or FBX character and its resources.")
                if archive.testzip() is not None:
                    raise ValueError("ZIP member checksum failed.")
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
            raise ValueError("Unsupported or corrupt ZIP.") from exc
    else:
        raise ValueError("Select an FBX, OBJ or ZIP file.")
