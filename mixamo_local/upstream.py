"""Mixamo's site protocol. Authentication is confined to the first-party API origin."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx


API = "https://www.mixamo.com/api/v1"
FPS = (24, 30, 60)
FBX_MAGIC = b"Kaydara FBX Binary  \x00\x1a\x00"
MAX_DOWNLOAD = 1024 * 1024 * 1024


class UpstreamError(Exception):
    def __init__(self, code, message, status_code=502, *, retryable=False,
                 retry_after=None, ambiguous=False):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after
        self.ambiguous = ambiguous


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise UpstreamError("invalid_id", "Use a Mixamo product or job ID.", 422)
    return value


def _protocol():
    return UpstreamError("upstream_protocol_error", "Mixamo returned an unexpected response.")


def _uncertain():
    return UpstreamError("export_uncertain", "Mixamo may have accepted the export. Check its existing job before resubmitting.", 503, ambiguous=True)


def _retry_after(response):
    value = response.headers.get("Retry-After")
    if value:
        try:
            if value.strip().isdigit():
                return float(int(value))
            when = parsedate_to_datetime(value)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def _check_status(response, *, submission=False, download=False):
    status = response.status_code
    if 200 <= status < 300:
        return
    if download and status in {401, 403, 404, 410}:
        raise UpstreamError("download_expired", "Mixamo's download link is no longer available. Refresh the export status.", 410, retryable=True)
    if status in {401, 403}:
        raise UpstreamError("auth_required", "Renew the Mixamo session token locally.", 401)
    if status == 404:
        raise UpstreamError("not_found", "Mixamo could not find this resource.", 404)
    if status == 429:
        raise UpstreamError("rate_limited", "Mixamo requested a delay.", 429, retryable=True, retry_after=_retry_after(response))
    if status >= 500 or status == 408:
        if submission:
            raise _uncertain()
        raise UpstreamError("upstream_unavailable", "Mixamo is temporarily unavailable.", 503, retryable=True, retry_after=_retry_after(response))
    raise UpstreamError("upstream_rejected", f"Mixamo rejected this request (HTTP {status}).", 502)


def _item(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not isinstance(raw.get("name"), str):
        raise _protocol()
    return {"id": raw["id"], "name": raw["name"], "type": raw.get("type"),
            "description": raw.get("description") or "",
            "preview_url": raw.get("thumbnail_animated") or raw.get("thumbnail"),
            "thumbnail_url": raw.get("thumbnail")}


def _percent(label, native_value):
    if type(native_value) not in (int, float) or not -1 <= native_value <= 1:
        raise _protocol()
    return {"label": label, "type": "number", "unit": "percent", "min": 0, "max": 100,
            "default": round((native_value + 1) * 50, 8)}


def _controls(product):
    details = product.get("details")
    if not isinstance(details, dict) or not isinstance(details.get("gms_hash"), dict):
        raise UpstreamError("unsupported_motion", "Mixamo did not return an individual animation for this ID.", 422)
    clip = details["gms_hash"]
    if "model-id" not in clip or not isinstance(clip.get("params"), list):
        raise _protocol()
    controls = {"arm_space": _percent("Character Arm-Space", clip.get("arm-space", 0)),
                "mirror": {"label": "Mirror", "type": "boolean", "default": bool(clip.get("mirror"))}}
    if details.get("supports_inplace"):
        controls["in_place"] = {"label": "In Place", "type": "boolean", "default": bool(clip.get("inplace"))}
    if details.get("default_frame_length"):
        low, high = (-50, 150) if details.get("loopable") else (0, 100)
        controls["trim"] = {"label": "Trim", "type": "range", "unit": "percent", "min": low,
                            "max": high, "default": clip.get("trim", [0, 100])}
    param_keys = []
    for row in clip["params"]:
        if not isinstance(row, list) or len(row) < 2 or not isinstance(row[0], str):
            raise _protocol()
        label = row[0]
        slug = re.sub(r"[^a-z0-9]+", "_", label.split("[")[0].lower()).strip("_") or "parameter"
        key = slug
        # The service addresses motion sliders by position. Distinct controls may share a display label.
        while key in controls:
            key = f"{key}_{len(param_keys) + 1}"
        controls[key] = _percent(label, row[1])
        param_keys.append(key)
    return controls, param_keys


def _check_settings(controls, values):
    if not isinstance(values, dict):
        raise UpstreamError("invalid_settings", "Provide animation settings as an object.", 422)
    for key, value in values.items():
        control = controls.get(key)
        if not control:
            allowed = ", ".join(controls) or "(none)"
            raise UpstreamError("invalid_settings", f"Unsupported animation setting {key!r}. Available settings: {allowed}.", 422)
        if control["type"] == "boolean":
            valid = type(value) is bool
            expected = "true or false"
        else:
            low, high = control["min"], control["max"]
            if control["type"] == "range":
                valid = (isinstance(value, list) and len(value) == 2 and
                         all(type(v) in (int, float) and low <= v <= high and int(v) == v for v in value) and value[0] < value[1])
                expected = f"two increasing integer percentages between {low} and {high}"
            else:
                valid = type(value) in (int, float) and low <= value <= high
                expected = f"a number between {low} and {high}"
        if not valid:
            raise UpstreamError("invalid_settings", f"{key} requires {expected}.", 422)


def _download_origin(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        approved_host = (host in {"mixamo.com", "www.mixamo.com"} or host.endswith(".cloudfront.net")
                         or re.fullmatch(r"(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com", host))
        if (parts.scheme == "https" and approved_host and parts.username is None
                and parts.password is None and parts.port in (None, 443)):
            return
    except (TypeError, ValueError):
        pass
    raise UpstreamError("download_invalid", "Mixamo returned an unexpected download destination.")


class MixamoClient:
    def __init__(self, token: str = "", *, transport=None):
        self._token = token.strip()
        self._api = httpx.Client(base_url=API + "/", transport=transport, trust_env=False,
                                 timeout=httpx.Timeout(30, connect=10))
        # The signed URL authorizes the download. Use an entirely separate client and cookie jar.
        self._files = httpx.Client(transport=transport, trust_env=False,
                                   timeout=httpx.Timeout(60, connect=10))

    def close(self):
        self._api.close()
        self._files.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _json(self, method, path, **kwargs):
        headers = {"X-Api-Key": "mixamo2", "Accept": "application/json"}
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        submission = method == "POST"
        try:
            response = self._api.request(method, path, headers=headers, **kwargs)
        except httpx.TransportError:
            if submission:
                raise _uncertain() from None
            raise UpstreamError("upstream_unavailable", "Could not reach Mixamo.", 503, retryable=True) from None
        _check_status(response, submission=submission)
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise (_uncertain() if submission else _protocol())
        return data

    def primary_character(self):
        data = self._json("GET", "characters/primary")
        key = data.get("primary_character_id")
        if key:
            return {"id": _id(key), "name": data.get("primary_character_name"), "source": data.get("primary_character_source")}
        return None

    def session(self):
        if not self._token:
            raise UpstreamError("auth_required", "Enter your Mixamo session token locally.", 401)
        # Catalog pages are public and cannot establish the validity of the token.
        return {"authenticated": True, "primary_character": self.primary_character()}

    def search(self, kind, query="", page=1):
        if kind not in ("character", "motion"):
            raise ValueError("kind must be character or motion")
        product_type = {"character": "Character", "motion": "Motion"}[kind]
        data = self._json("GET", "products", params={"type": product_type, "query": query,
                          "page": page, "limit": 96, "order": ""})
        rows, pagination = data.get("results"), data.get("pagination")
        if not isinstance(rows, list) or not isinstance(pagination, dict):
            raise _protocol()
        if not all(isinstance(row, dict) for row in rows):
            raise _protocol()
        return {"results": [_item(row) for row in rows if row.get("type") == product_type],
                "pagination": pagination}

    def character(self, character_id):
        _id(character_id)
        # Single-product responses for real catalog characters can be mislabelled as Motion.
        # Match the ID against the paginated, type-filtered character catalog instead.
        page = 1
        while True:
            data = self.search("character", page=page)
            for item in data["results"]:
                if item["id"] == character_id:
                    return item
            pages = data["pagination"].get("num_pages")
            if type(pages) is not int or pages < 0:
                raise _protocol()
            if page >= pages:
                raise UpstreamError("not_found", "This ID is not in the Mixamo character catalog.", 404)
            page += 1

    def _motion(self, motion_id, character_id):
        params = {"similar": 0}
        if character_id is not None:
            params["character_id"] = _id(character_id)
        data = self._json("GET", f"products/{_id(motion_id)}", params=params)
        if data.get("id") != motion_id:
            raise _protocol()
        if data.get("type") != "Motion":
            raise UpstreamError("unsupported_motion", "Select an individual motion.", 422)
        return data

    def settings(self, motion_id, character_id=None):
        product = self._motion(motion_id, character_id)
        controls, _ = _controls(product)
        return {"motion_id": motion_id, "character_id": character_id, "name": product["name"],
                "scope": "character" if character_id else "motion", "controls": controls,
                "output": {"format": "fbx_binary", "fps": list(FPS), "skin": [True, False],
                           "defaults": {"format": "fbx_binary", "fps": 30, "skin": True}}}

    def validate_settings(self, motion_id, character_id, settings):
        _check_settings(self.settings(motion_id, character_id)["controls"], settings)

    def start_export(self, character_id, motion_id, settings, *, skin=True, fps=30, character_name=None):
        if not self._token:
            raise UpstreamError("auth_required", "Enter your Mixamo session token locally.", 401)
        _id(character_id)
        if type(skin) is not bool or type(fps) is not int or fps not in FPS:
            raise UpstreamError("invalid_settings", "Select a boolean skin setting and 24, 30, or 60 FPS.", 422)
        if motion_id is None:
            _check_settings({}, settings)
            if not skin:
                raise UpstreamError("invalid_settings", "A character-only export requires skin.", 422)
            payload = {"character_id": character_id, "product_name": character_name or character_id,
                       "type": "Character", "gms_hash": None,
                       "preferences": {"format": "fbx7_2019", "mesh": "t-pose"}}
        else:
            product = self._motion(motion_id, character_id)
            controls, ordered_keys = _controls(product)
            _check_settings(controls, settings)
            clip = product["details"]["gms_hash"]
            native = [(settings[k] / 50 - 1) if k in settings else row[1]
                      for k, row in zip(ordered_keys, clip["params"])]
            # Mirror the site's slider conversion and clip layout, preserving upstream parameter order.
            gms = {"model-id": clip["model-id"], "overdrive": 0,
                   "params": ",".join(format(v, ".12g") for v in native),
                   "arm-space": (settings["arm_space"] / 50 - 1) if "arm_space" in settings else clip.get("arm-space", 0),
                   "mirror": settings.get("mirror", clip.get("mirror", False)),
                   "trim": settings.get("trim", clip.get("trim", [0, 100])),
                   "inplace": settings.get("in_place", clip.get("inplace", False))}
            payload = {"character_id": character_id, "type": "Motion", "product_name": product["name"],
                       "gms_hash": [gms], "preferences": {"format": "fbx7_2019", "skin": str(skin).lower(),
                                                          "fps": str(fps), "reducekf": "0"}}
        result = self._json("POST", "animations/export", json=payload)
        try:
            monitor_id = _id(result.get("uuid"))
        except UpstreamError:
            raise _uncertain() from None
        return {"uuid": monitor_id}

    def monitor(self, monitor_id):
        try:
            data = self._json("GET", f"characters/{_id(monitor_id)}/monitor")
        except UpstreamError as exc:
            if exc.code == "not_found":
                return {"status": "none", "url": None}
            raise
        status = data.get("status")
        if status not in {"processing", "completed", "failed", "queued", "pending"}:
            raise _protocol()
        result = data.get("job_result")
        url = result if status == "completed" and isinstance(result, str) else None
        if status == "completed" and not url:
            raise _protocol()
        if url:
            _download_origin(url)
        return {"status": "processing" if status in {"pending", "queued"} else status, "url": url,
                # Report only identifiers actually supplied by Mixamo. A poll path alone
                # cannot identify the command that created a previously completed export.
                "job_id": data.get("job_id"), "character_id": data.get("character_id"),
                "motion_id": data.get("motion_id"), "uuid": data.get("uuid")}

    def download(self, url, target: Path):
        """Stream a signed FBX to a caller-owned temporary path. Blender performs full validation."""
        target = Path(target)
        try:
            for _ in range(6):
                _download_origin(url)
                with self._files.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        if not response.headers.get("location"):
                            raise _protocol()
                        url = urljoin(url, response.headers["location"])
                        continue
                    _check_status(response, download=True)
                    length = response.headers.get("content-length")
                    if length is not None and (not length.isdigit() or int(length) > MAX_DOWNLOAD):
                        raise UpstreamError("download_invalid", "Mixamo reported an invalid FBX file size.")
                    received = 0
                    head = bytearray()
                    with target.open("wb") as out:
                        for chunk in response.iter_bytes(chunk_size=256 * 1024):
                            received += len(chunk)
                            if received > MAX_DOWNLOAD:
                                raise UpstreamError("download_invalid", "The FBX exceeds the download size limit.")
                            head.extend(chunk[:max(0, len(FBX_MAGIC) - len(head))])
                            if len(head) == len(FBX_MAGIC) and head != FBX_MAGIC:
                                raise UpstreamError("download_invalid", "Mixamo returned a file other than a binary FBX.")
                            out.write(chunk)
                    if received < len(FBX_MAGIC) + 4 or head != FBX_MAGIC:
                        raise UpstreamError("download_invalid", "Mixamo returned an incomplete FBX.")
                    if length and response.headers.get("content-encoding", "identity") == "identity" and received != int(length):
                        raise UpstreamError("download_incomplete", "The FBX download was interrupted.", 502, retryable=True)
                    return
            raise UpstreamError("download_invalid", "Too many redirects while downloading the FBX.")
        except httpx.HTTPError:
            target.unlink(missing_ok=True)
            raise UpstreamError("download_incomplete", "The FBX download was interrupted.", 502, retryable=True) from None
        except (OSError, UpstreamError, ValueError):
            target.unlink(missing_ok=True)
            raise
