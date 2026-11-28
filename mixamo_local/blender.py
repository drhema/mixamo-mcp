"""Generate and inspect character files in an isolated Blender process."""

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


TEMPLATE_VERSION = "1.0"
PROPORTIONS = {
    "head_size": (0.8, 1.2),
    "torso_length": (0.85, 1.2),
    "arm_length": (0.85, 1.2),
    "leg_length": (0.85, 1.25),
    "limb_thickness": (0.8, 1.35),
}
COLORS = {"body_color": "#F4BE87", "shirt_color": "#197E82", "shorts_color": "#26364E"}
_FBX_SIGNATURE = b"Kaydara FBX Binary  \x00\x1a\x00"


class BlenderError(RuntimeError):
    """The local Blender executable failed to produce or validate an asset."""


def template_schema():
    properties = {
        key: {"type": "number", "minimum": low, "maximum": high, "default": 1.0}
        for key, (low, high) in PROPORTIONS.items()
    }
    properties.update({
        key: {"type": "string", "pattern": "^#[0-9A-Fa-f]{6}$", "default": value}
        for key, value in COLORS.items()
    })
    return {"id": "stickman", "version": TEMPLATE_VERSION, "type": "object",
            "properties": properties, "additionalProperties": False}


def normalize_settings(settings):
    if not isinstance(settings, dict):
        raise ValueError("Stickman settings must be a JSON object.")
    extra = settings.keys() - PROPORTIONS.keys() - COLORS.keys()
    if extra:
        raise ValueError("Unknown stickman settings: " + ", ".join(sorted(extra)))
    result = {}
    for key, (low, high) in PROPORTIONS.items():
        value = settings.get(key, 1.0)
        if type(value) not in (float, int) or not low <= value <= high or not math.isfinite(value):
            raise ValueError(f"{key} must be a finite number from {low} to {high}.")
        result[key] = float(value)
    for key, default in COLORS.items():
        value = settings.get(key, default)
        if not isinstance(value, str) or re.fullmatch("#[0-9a-fA-F]{6}", value) is None:
            raise ValueError(f"{key} must be a six-digit hex color such as #197E82.")
        result[key] = value.upper()
    return result


def blender_executable():
    configured = os.environ.get("BLENDER_BIN")
    candidates = [configured] if configured else [
        "/Applications/Blender.app/Contents/MacOS/Blender", shutil.which("blender")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(Path(candidate).resolve())
    raise BlenderError("Install Blender or set BLENDER_BIN to the executable path.")


def _run(request):
    worker = Path(__file__).with_name("blender_worker.py")
    with tempfile.TemporaryDirectory(prefix="mixamo-blender-") as temporary:
        directory = Path(temporary)
        payload = directory / "request.json"
        result_file = directory / "result.json"
        payload.write_text(json.dumps(request), encoding="utf-8")
        command = [blender_executable(), "--background", "--factory-startup", "--disable-autoexec",
                   "--offline-mode", "--threads", "2", "--python-exit-code", "3", "--python",
                   str(worker), "--", str(payload), str(result_file)]
        # bpy only needs local OS configuration. Authentication belongs to the service process.
        child_env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "PATH", "LANG", "LC_ALL",
                                                       "SYSTEMROOT", "TEMP", "TMP") if key in os.environ}
        try:
            process = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     cwd=directory, env=child_env, timeout=180, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise BlenderError("Could not complete the Blender operation: " + str(exc)) from exc
        if not result_file.is_file():
            raise BlenderError(f"Blender exited with status {process.returncode} before producing a result.")
        report = json.loads(result_file.read_text(encoding="utf-8"))
        if process.returncode or "error" in report:
            raise BlenderError(report.get("error", f"Blender exited with status {process.returncode}."))
        return report


def build_stickman(name, settings, output_dir):
    settings = normalize_settings(settings)
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ValueError("Character name must contain 1–120 characters.")
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    # The worker writes complete files into staging before exposing either to API clients.
    with tempfile.TemporaryDirectory(dir=directory, prefix=".stickman-") as temporary:
        report = _run({"operation": "build", "directory": temporary, "name": name.strip(),
                       "settings": settings, "version": TEMPLATE_VERSION})
        for suffix in ("blend", "fbx"):
            filename = f"character.{suffix}"
            destination = directory / filename
            (Path(temporary) / filename).replace(destination)
            report[f"{suffix}_path"] = str(destination)
        return report


def validate_fbx(path, *, require_mesh=True, require_animation=False):
    file = Path(path).resolve()
    try:
        with file.open("rb") as stream:
            if stream.read(len(_FBX_SIGNATURE)) != _FBX_SIGNATURE:
                raise BlenderError("The downloaded file is not a binary FBX.")
    except OSError as exc:
        raise BlenderError("Could not read the FBX file.") from exc
    return _run({"operation": "validate", "path": str(file), "require_mesh": require_mesh,
                 "require_animation": require_animation})
