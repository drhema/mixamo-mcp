"""Local REST and file adapter for MCP. The model never chooses a network origin."""

import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path

import httpx

from .config import DEFAULT_PORT, MAX_UPLOAD, data_dir
from .upstream import FBX_MAGIC, MAX_DOWNLOAD


_ID = r"[A-Za-z0-9_-]{1,128}"
_GET = re.compile(
    rf"/v1/(?:session|catalog/characters|templates/stickman|animations(?:/{_ID}/settings)?"
    rf"|characters(?:/{_ID})?|jobs/{_ID})"
)
_POST = re.compile(rf"/v1/(?:characters/from-(?:catalog|template)|exports|jobs/{_ID}/(?:resume|cancel))")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_SECRET_FIELDS = {"token", "accesstoken", "refreshtoken", "password", "authorization",
                  "apikey", "xapikey", "localkey", "cookie", "setcookie"}
_LOCAL_PATH = r"/(?:Users|Volumes|private|tmp|var|opt|etc|Applications|usr|Library|home|root)(?:/|\b)"


class ClientError(Exception):
    def __init__(self, code, message, status_code=400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def safe_id(value):
    if not isinstance(value, str) or not re.fullmatch(_ID, value):
        raise ClientError("invalid_id", "Use a character, animation or job ID.")
    return value


def read_local_key() -> str:
    """Read the current service-owned credential, including after a service restart."""
    try:
        fd = os.open(data_dir() / "local.key", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError
        with os.fdopen(fd, "rb") as handle:
            key = handle.read(1025).decode("ascii").strip()
        if not re.fullmatch(r"[!-~]{1,1024}", key):
            raise ValueError
        return key
    except (OSError, ValueError):
        raise ClientError("local_key_unavailable", "Start mixamo-local serve using the same MIXAMO_DATA_DIR as MCP.", 503) from None


def _relative(path, formats):
    if (not isinstance(path, str) or not path or len(path) > 1024 or not path.isprintable()
            or any(c in path for c in ("\\", ":", "\x00")) or path.startswith(("/", "~"))
            or any(part in ("", ".", "..") for part in path.split("/"))):
        raise ClientError("invalid_path", "Use a relative filename within the configured folder.")
    if Path(path).suffix.lower() not in formats:
        raise ClientError("invalid_format", "Expected a file ending in " + ", ".join(sorted(formats)) + ".")
    return path.split("/")


@contextmanager
def _folder(root, subdirs, *, create):
    # A directory descriptor anchors each subsequent lookup. A replaced component
    # cannot redirect a later open/link through a symlink outside the configured root.
    fd = None
    try:
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root, _DIR_FLAGS)
        for part in subdirs:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except FileNotFoundError:
        raise ClientError("file_not_found", "The requested file or configured folder is missing.", 404) from None
    except OSError:
        raise ClientError("file_access_error", "Use an accessible regular file and directories without symlinks.") from None
    finally:
        if fd is not None:
            os.close(fd)


def _clean(value, key):
    """Avoid reflecting credentials, signed addresses or raw service exceptions to an MCP host."""
    if isinstance(value, dict):
        return {_clean(k, key): _clean(v, key) for k, v in value.items()
                if re.sub("[^a-z0-9]", "", k.lower()) not in _SECRET_FIELDS}
    if isinstance(value, list):
        return [_clean(v, key) for v in value]
    if isinstance(value, str):
        value = value.replace(key, "[redacted]")
        value = re.sub(r"(?i)\bbearer\s+[a-z0-9.%_~+/=-]+", "Bearer [redacted]", value)
        value = re.sub(r"(?i)\b(access[_-]token|refresh[_-]token|x-api-key|password|cookie)\s*[:=]\s*[^,;\s]+",
                       r"\1=[redacted]", value)
        value = re.sub(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+", "[redacted]", value)
        value = re.sub(r"(?i)https?://[^\s<>\"']+\?[^\s<>\"']+", "[redacted URL]", value)
        # Filesystem errors from Blender can arrive inside a successful GET /jobs
        # response. Tool clients need the operation's status, not the user's home path.
        value = re.sub(rf"""(["']){_LOCAL_PATH}[^"'\n]*\1""", "[local path]", value)
        value = re.sub(rf"(?<![\w:/]){_LOCAL_PATH}[^\n]*", "[local path]", value)
        value = re.sub(r"(?i)file://[^\n]*", "[local file]", value)
    return value


def _checked(response, key):
    if response.is_success:
        return
    # The REST service's error envelope includes a safe, actionable job or field error.
    # Proxies, redirects, HTML and arbitrary response bodies have no place in tool output.
    detail = None
    if response.headers.get("content-type", "").partition(";")[0] == "application/json":
        try:
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                body.extend(chunk)
                if len(body) > 65536:
                    break
            if len(body) <= 65536:
                detail = json.loads(body).get("error")
        except (ValueError, TypeError, AttributeError):
            pass
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):
        code = detail.get("code")
        if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) and key not in code:
            raise ClientError(code, _clean(detail["message"], key)[:1500], response.status_code)
    raise ClientError("rest_error", f"The local service returned HTTP {response.status_code}.", response.status_code)


class LocalClient:
    def __init__(self, *, transport=None):
        port = os.environ.get("MIXAMO_API_PORT", str(DEFAULT_PORT))
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ClientError("invalid_config", "Set MIXAMO_API_PORT to a port between 1 and 65535.")
        self._http = httpx.Client(base_url=f"http://127.0.0.1:{int(port)}", trust_env=False,
                                  follow_redirects=False, transport=transport,
                                  timeout=httpx.Timeout(60.0, connect=5.0))
        base = Path.home() / "Documents" / "Mixamo"
        self._input = Path(os.environ.get("MIXAMO_INPUT_DIR", base / "input")).expanduser().absolute()
        self._output = Path(os.environ.get("MIXAMO_OUTPUT_DIR", base / "output")).expanduser().absolute()

    def close(self):
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def _response(self, method, route, idempotency_key=None, **kwargs):
        key = read_local_key()
        headers = {"X-API-Key": key, "Accept-Encoding": "identity"}
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not re.fullmatch(r"[!-~]{1,160}", idempotency_key):
                raise ClientError("invalid_idempotency_key", "Use 1–160 visible ASCII characters for the idempotency key.")
            headers["Idempotency-Key"] = idempotency_key
        try:
            with self._http.stream(method, route, headers=headers, **kwargs) as response:
                _checked(response, key)
                yield response, key
        except httpx.RequestError as exc:
            if method == "POST" and not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                raise ClientError("submission_unknown", "The reply was interrupted. Retry a creation request with the same idempotency key.", 503) from None
            raise ClientError("service_unavailable", "Check that mixamo-local serve is running on the configured loopback port.", 503) from None

    def _json(self, method, route, idempotency_key=None, **kwargs):
        with self._response(method, route, idempotency_key, **kwargs) as (response, key):
            response.read()
            try:
                data = response.json()
            except ValueError:
                raise ClientError("invalid_response", "Expected JSON from the local service.", 502) from None
            if not isinstance(data, (dict, list)):
                raise ClientError("invalid_response", "Unexpected JSON from the local service.", 502)
            return _clean(data, key)

    def get(self, route, params=None):
        if not isinstance(route, str) or not _GET.fullmatch(route):
            raise ClientError("invalid_route", "This read operation is unavailable.")
        return self._json("GET", route, params=params)

    def post(self, route, body=None, *, idempotency_key=None):
        if not isinstance(route, str) or not _POST.fullmatch(route):
            raise ClientError("invalid_route", "This write operation is unavailable.")
        return self._json("POST", route, idempotency_key, json=body)

    def upload(self, relative_path, name=None, *, idempotency_key=None):
        parts = _relative(relative_path, {".fbx", ".obj", ".zip"})
        with _folder(self._input, parts[:-1], create=False) as parent:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                os.close(fd)
                raise ClientError("invalid_input", "Choose a plain input file without links.")
            with os.fdopen(fd, "rb") as handle:
                if not 0 < info.st_size <= MAX_UPLOAD:
                    raise ClientError("invalid_size", "Choose a nonempty input file no larger than 128 MiB.", 413)
                return self._json("POST", "/v1/characters/upload", idempotency_key,
                                  data={"name": name} if name is not None else None,
                                  files={"file": (parts[-1], handle, "application/octet-stream")})

    def save_job_file(self, job_id, relative_path=None):
        safe_id(job_id)
        return self._save(f"/v1/jobs/{job_id}/file", relative_path if relative_path is not None else f"{job_id}.fbx", ".fbx")

    def save_character_file(self, character_id, kind="rig", relative_path=None):
        safe_id(character_id)
        if kind not in ("rig", "blend"):
            raise ClientError("invalid_kind", "Choose rig or blend.")
        suffix = ".fbx" if kind == "rig" else ".blend"
        return self._save(f"/v1/characters/{character_id}/{kind}",
                          relative_path if relative_path is not None else f"{character_id}{suffix}", suffix)

    def _save(self, route, relative_path, suffix):
        parts = _relative(relative_path, {suffix})
        with _folder(self._output, parts[:-1], create=True) as parent:
            try:
                os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ClientError("output_exists", "Choose an unused output filename.", 409)
            with self._response("GET", route) as (response, _):
                length = response.headers.get("content-length")
                if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > MAX_DOWNLOAD):
                    raise ClientError("invalid_output", "The service reported an invalid asset size.", 502)
                staging = ".mixamo-" + secrets.token_hex(16)
                fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                size = 0
                header = bytearray()
                try:
                    with os.fdopen(fd, "wb") as handle:
                        for chunk in response.iter_bytes(chunk_size=256 * 1024):
                            size += len(chunk)
                            if size > MAX_DOWNLOAD:
                                raise ClientError("invalid_output", "The asset exceeds the size limit.", 502)
                            header.extend(chunk[:max(0, len(FBX_MAGIC) - len(header))])
                            handle.write(chunk)
                        if length is not None and size != int(length):
                            raise ClientError("incomplete_output", "The asset download was interrupted.", 502)
                        magic = (FBX_MAGIC,) if suffix == ".fbx" else (b"BLENDER", b"\x28\xb5\x2f\xfd", b"\x1f\x8b")
                        if size < (len(FBX_MAGIC) + 4 if suffix == ".fbx" else 12) or not header.startswith(magic):
                            raise ClientError("invalid_output", "The service returned an unexpected asset format.", 502)
                        handle.flush()
                        os.fsync(handle.fileno())
                    # Publish after validation. Unlike replace(), link() cannot clobber a destination
                    # created by another client between checking the filename and completing the stream.
                    try:
                        os.link(staging, parts[-1], src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    except FileExistsError:
                        raise ClientError("output_exists", "Choose an unused output filename.", 409) from None
                finally:
                    os.unlink(staging, dir_fd=parent)
        return {"filename": relative_path, "bytes": size}
