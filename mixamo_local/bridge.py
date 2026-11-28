"""Durable handoff between the single local worker and one explicitly bound Chrome tab."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field


class BridgeWait(Exception):
    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state = state
        self.message = message


class BridgeError(Exception):
    pass


class Event(BaseModel):
    revision: int
    kind: Literal["character", "uploaded", "armed", "downloaded", "pause", "failed"]
    character: str = Field("", max_length=200)
    character_uuid: str | None = Field(None, max_length=64)
    state: Literal["browser_required", "auth_required", "needs_markers"] = "browser_required"
    message: str = Field("", max_length=500)


class ChromeBridge:
    def __init__(self, state_dir: Path, *, downloads_dir: Path | None = None,
                 validate_backup: Callable[[Path], None] | None = None):
        self.root = Path(state_dir).resolve() / "chrome-bridge"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.downloads = Path(downloads_dir or (Path.home() / "Downloads")).resolve()
        self.validate_backup = validate_backup
        self.lock = threading.Condition(threading.RLock())
        self.validating = set()
        self.seen = 0.0
        self.binding = None
        self.active_file = self.root / "active.json"
        self.router = APIRouter()
        self.router.add_api_route("/next", self._next, methods=["GET"])
        self.router.add_api_route("/{key}/source", self._source, methods=["GET"])
        self.router.add_api_route("/{key}/event", self._event, methods=["POST"])
        self.router.add_api_route("/{key}/manual-file", self._manual_file, methods=["PUT"])

    @staticmethod
    def _key(job_id):
        return hashlib.sha256(str(job_id).encode()).hexdigest()

    def _read(self, path):
        return json.loads(path.read_text()) if path.exists() else None

    @staticmethod
    def _write(path, value):
        tmp = path.with_suffix(".new")
        tmp.write_text(json.dumps(value))
        tmp.replace(path)

    def _save(self, op):
        self._write(self.root / (op["key"] + ".json"), op)
        self.lock.notify_all()

    def _active(self):
        pointer = self._read(self.active_file)
        if not pointer:
            return None
        op = self._read(self.root / (pointer["key"] + ".json"))
        if not op or op["phase"] in {"done", "failed"}:
            self.active_file.unlink(missing_ok=True)
            return None
        return op

    def _browser(self, request):
        client = request.headers.get("X-Bridge-Client", "")
        try:
            uuid.UUID(client)
        except ValueError:
            raise HTTPException(400, "A Chrome tab binding is required.")
        if self.binding and client != self.binding and time.monotonic() - self.seen < 35:
            raise HTTPException(409, "Another Chrome tab is connected. Disconnect it first.")
        self.binding = client
        self.seen = time.monotonic()

    def status(self):
        with self.lock:
            op = self._active()
            return {"connected": bool(self.seen and time.monotonic() - self.seen < 35),
                    "active_job_id": op["job_id"] if op else None}

    def ready(self, job_id):
        with self.lock:
            op = self._read(self.root / (self._key(job_id) + ".json"))
            return bool(op and (op["phase"] in {"check_backup", "check_result", "done", "failed"}
                                or op.get("notice")))

    def cancel(self, job_id):
        with self.lock:
            op = self._active()
            if op and op["key"] == self._key(job_id):
                self._finish(op, "failed", "The local job was cancelled. Check the connected tab before starting another job.")
                return True
            return False

    def upload(self, job_id, source: Path, character_name: str, destination: Path, validate,
               *, character_key=None):
        return self._run(job_id, source, character_name, destination, validate, character_key, {})

    def export(self, job_id, source: Path, character_name: str, destination: Path, validate,
               *, animation_id=None, animation_name=None, settings=None, fps=30, with_skin=True,
               character_key=None):
        options = dict(animation_id=animation_id, animation_name=animation_name,
                       settings=settings or {}, fps=fps, with_skin=with_skin)
        return self._run(job_id, source, character_name, destination, validate, character_key, options)

    def _run(self, job_id, source, name, destination, validate, character_key, options):
        key = self._key(job_id)
        path = self.root / (key + ".json")
        with self.lock:
            op = self._read(path)
            active = self._active()
            if active and active["key"] != key and (not op or op["phase"] not in {"done", "failed"}):
                raise BridgeWait("browser_required", f"Finish Chrome job {active['job_id']} first.")
            if not op:
                source = Path(source).resolve(strict=True)
                stem = "mx-" + self._key(character_key or source)[:20]
                op = dict(key=key, job_id=str(job_id), source=str(source), stem=stem,
                          name=name, upload_name=stem + source.suffix.lower(), options=options,
                          phase="inspect", revision=0, download_id=uuid.uuid4().hex,
                          notice=False, message="", wait_state="browser_required")
                self._save(op)
            if not active and op["phase"] not in {"done", "failed"}:
                self._write(self.active_file, {"key": key})

        # The app's worker can re-enter a short wait without occupying a request thread.
        deadline = time.monotonic() + 2
        while True:
            with self.lock:
                op = self._read(path)
                if op["phase"] == "failed":
                    raise BridgeError(op["message"])
                if op["phase"] == "done":
                    return op.get("character_uuid")
                needs_validation = op["phase"] in {"check_backup", "check_result"}
                if needs_validation and key not in self.validating:
                    self.validating.add(key)
                else:
                    connected = self.status()["connected"]
                    if op.get("notice") or time.monotonic() >= deadline or not connected:
                        op["notice"] = False
                        self._save(op)
                        default = ("Open signed-in Mixamo in Chrome and connect its tab using the local extension."
                                   if not connected else "Chrome is processing this job in the connected Mixamo tab.")
                        raise BridgeWait(op["wait_state"], op["message"] or default)
                    self.lock.wait(timeout=max(0, deadline - time.monotonic()))
                    continue
            # Blender validation can take seconds. Status, cancellation and heartbeats must remain live.
            try:
                self._validate_file(op, Path(destination), validate)
            except Exception as exc:
                with self.lock:
                    current = self._read(path)
                    if current["revision"] == op["revision"]:
                        self._finish(current, "failed", f"Chrome FBX validation failed: {exc}")
                raise BridgeError(current["message"] or "Chrome validation stopped.") from exc
            finally:
                with self.lock:
                    self.validating.discard(key)
                    self.lock.notify_all()

    def _validate_file(self, op, destination, validate):
        backup = op["phase"] == "check_backup"
        download = self._download_file(op)
        staged = self.root / (op["download_id"] + ".fbx")
        if backup:
            if self.validate_backup is None:
                raise BridgeError("Configure a rigged-character validator before switching characters.")
            validate = self.validate_backup
            destination = self.root / "backups" / (op["download_id"] + ".fbx")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Always copy then validate prior to replacement. Chrome's original download stays recoverable.
        tmp = destination.parent / (".bridge-" + op["download_id"] + ".fbx")
        try:
            shutil.copyfile(staged if staged.exists() else download, tmp)
            validate(tmp)
            with self.lock:
                live = self._active()
                if not live or live["key"] != op["key"] or live["revision"] != op["revision"]:
                    raise BridgeError("The browser job changed during FBX validation.")
                os.replace(tmp, destination)
                if backup:
                    op["backup"] = str(destination)
                    op["download_id"] = uuid.uuid4().hex
                    self._phase(op, "upload")
                else:
                    self._finish(op, "done", "")
                staged.unlink(missing_ok=True)
        finally:
            tmp.unlink(missing_ok=True)

    def _download_file(self, op):
        expected = self.downloads / "mixamo-local" / (op["download_id"] + ".fbx")
        if expected.resolve() != expected:
            raise BridgeError("Unexpected symlink in the Chrome downloads folder.")
        return expected

    def _phase(self, op, phase):
        old_pause = bool(op.get("message"))
        op.update(phase=phase, revision=op["revision"] + 1, message="", notice=old_pause,
                  phase_started=time.time(), wait_state="browser_required")
        self._save(op)

    def _finish(self, op, phase, message):
        self._phase(op, phase)
        op["message"] = message
        self._save(op)
        pointer = self._read(self.active_file)
        if pointer and pointer["key"] == op["key"]:
            self.active_file.unlink(missing_ok=True)

    def _next(self, request: Request):
        with self.lock:
            self._browser(request)
            op = self._active()
            if not op or op["phase"] in {"check_backup", "check_result", "done", "failed"}:
                return {"command": None}
            fields = ("key", "phase", "revision", "stem", "name", "upload_name", "options",
                      "previous", "previous_uuid", "actual", "character_uuid", "download_id", "submitted_at", "phase_started")
            return {"command": {k: op.get(k) for k in fields}}

    def _current(self, request, key):
        self._browser(request)
        op = self._active()
        if not op or op["key"] != key:
            raise HTTPException(409, "Job is no longer active.")
        return op

    def _source(self, key: str, request: Request):
        with self.lock:
            op = self._current(request, key)
            if op["phase"] != "upload" or not op.get("backup"):
                raise HTTPException(409, "Previous character backup has not been validated.")
            # Recording dispatch before returning the stream prevents an uncertain upload
            # from being resubmitted automatically after Chrome loses session storage.
            if op.get("submitted_at"):
                raise HTTPException(409, "This upload file was already dispatched to Chrome.")
            op["submitted_at"] = int(time.time() * 1000)
            self._save(op)
            return FileResponse(op["source"], filename=op["upload_name"], media_type="application/octet-stream")

    def _event(self, key: str, event: Event, request: Request):
        with self.lock:
            op = self._current(request, key)
            if event.revision != op["revision"]:
                raise HTTPException(409, "Stale browser action.")
            phase = op["phase"]
            if event.kind == "failed":
                self._finish(op, "failed", event.message or "Chrome could not finish this operation.")
            elif event.kind == "pause":
                if op["message"] != event.message or op["wait_state"] != event.state:
                    op.update(notice=True, message=event.message, wait_state=event.state)
                    self._save(op)
            elif event.kind == "character" and phase == "inspect" and event.character:
                op["previous"] = event.character
                op["previous_uuid"] = event.character_uuid
                if event.character.casefold() == op["stem"].casefold():
                    op["actual"] = event.character
                    self._set_identity(op, event.character_uuid)
                    self._phase(op, "result")
                else:
                    self._phase(op, "backup")
            elif event.kind == "uploaded" and phase == "upload" and event.character and op.get("backup"):
                op["actual"] = event.character
                self._set_identity(op, event.character_uuid)
                self._phase(op, "result")
            elif event.kind == "armed" and phase in {"backup", "result"}:
                self._phase(op, "wait_" + phase)
            elif event.kind == "downloaded" and phase in {"wait_backup", "wait_result"}:
                if not self._download_file(op).is_file():
                    raise HTTPException(409, "Chrome file is not in the configured downloads directory.")
                self._phase(op, phase.replace("wait_", "check_"))
            else:
                raise HTTPException(409, "Browser action does not match the current phase.")
            return {"ok": True, "revision": op["revision"]}

    @staticmethod
    def _set_identity(op, candidate):
        if candidate:
            try:
                op["character_uuid"] = str(uuid.UUID(candidate))
            except ValueError:
                raise HTTPException(422, "Invalid character identity.")

    async def _manual_file(self, key: str, request: Request, revision: int):
        with self.lock:
            op = self._current(request, key)
            if op["phase"] not in {"wait_backup", "wait_result"} or op["revision"] != revision:
                raise HTTPException(409, "No matching download awaits confirmation.")
            target = self.root / (op["download_id"] + ".fbx")
        tmp = self.root / (uuid.uuid4().hex + ".part")
        try:
            size = 0
            with tmp.open("xb") as out:
                async for block in request.stream():
                    size += len(block)
                    if size > 512 * 1024 * 1024:
                        raise HTTPException(413, "FBX exceeds 512 MiB.")
                    out.write(block)
            with tmp.open("rb") as data:
                if data.read(23) != b"Kaydara FBX Binary  \x00\x1a\x00":
                    raise HTTPException(422, "Expected a binary FBX download.")
            with self.lock:
                op = self._current(request, key)
                if op["revision"] != revision:
                    raise HTTPException(409, "Stale browser action.")
                tmp.replace(target)
                self._phase(op, op["phase"].replace("wait_", "check_"))
            return {"ok": True}
        finally:
            tmp.unlink(missing_ok=True)
