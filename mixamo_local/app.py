import hashlib
import json
import secrets
import shutil
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, File, Form, Header, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from swagger_ui_bundle import swagger_ui_path

from . import blender
from .config import MAX_UPLOAD, local_key
from .store import Conflict, digest, now, uid
from .uploads import safe_name, verify_upload
from .upstream import MixamoClient, UpstreamError
from .worker import Runtime


class Problem(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CatalogInput(Input):
    catalog_id: str = Field(min_length=1, max_length=128)


class TemplateInput(Input):
    name: str = Field(min_length=1, max_length=120)
    settings: dict[str, Any] = Field(default_factory=dict)


class ExportInput(Input):
    character_id: str
    animation_id: str | None = Field(default=None, min_length=1, max_length=128)
    settings: dict[str, Any] = Field(default_factory=dict)
    skin: bool = Field(default=True, strict=True)
    fps: Literal[24, 30, 60] = 30


class SessionInput(Input):
    token: SecretStr


Idem = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=160)]
KeyHeader = APIKeyHeader(name="X-API-Key", auto_error=False)


def error(status, code, message, headers=None):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


def character_view(row):
    return {"id": row["id"], "name": row["name"], "source": row["source"], "status": row["status"],
            "template_version": row["template_version"],
            "settings": json.loads(row["settings"]), "created_at": row["created_at"],
            "rig_url": f"/v1/characters/{row['id']}/rig" if row["rig_path"] else None,
            "blend_url": f"/v1/characters/{row['id']}/blend" if row["blend_path"] else None}


def job_view(row):
    url = f"/v1/jobs/{row['id']}"
    return {"job_id": row["id"], "character_id": row["character_id"], "kind": row["kind"], "status": row["status"],
            "stage": row["stage"], "status_url": url, "file_url": url + "/file" if row["artifact"] and row["status"] == "completed" else None,
            "code": row["code"], "message": row["message"], "retryable": bool(row["retryable"]),
            "created_at": row["created_at"], "updated_at": row["updated_at"]}


def create_app(root: Path):
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    runtime = Runtime(root)
    store = runtime.store
    key = local_key(root)

    @asynccontextmanager
    async def lifespan(app):
        runtime.start()
        try:
            yield
        finally:
            runtime.close()

    app = FastAPI(title="Mixamo Local", version=version("mixamo-local"), docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.runtime = runtime

    @app.middleware("http")
    async def local_only(request, call_next):
        host = request.headers.get("host", "").split(":")[0].lower()
        if host not in {"127.0.0.1", "localhost"}:
            return error(400, "invalid_host", "Use the local loopback address.")
        origin = request.headers.get("origin")
        if origin:
            same = origin == f"http://{request.headers.get('host')}"
            extension = origin == "chrome-extension://fafmlfejceojegdinibcflalpnbakfgc" and request.url.path.startswith("/v1/bridge/")
            if not (same or extension):
                return error(403, "invalid_origin", "This browser origin is not allowed.")
        if request.url.path.startswith("/v1/"):
            supplied = request.headers.get("x-api-key", "")
            if not secrets.compare_digest(supplied.encode(), key.encode()):
                return error(401, "invalid_local_key", "Supply the local X-API-Key header.")
        if request.url.path == "/v1/characters/upload" and request.method == "POST":
            length = request.headers.get("content-length", "")
            if not length.isdecimal():
                return error(411, "length_required", "Supply Content-Length on multipart uploads.")
            if int(length) > MAX_UPLOAD + 1024 * 1024:
                return error(413, "file_too_large", "The file limit is 128 MiB.")
        return await call_next(request)

    @app.exception_handler(Problem)
    async def on_problem(request, exc):
        return error(exc.status, exc.code, exc.message)

    @app.exception_handler(Conflict)
    async def on_conflict(request, exc):
        return error(409, "conflict", str(exc))

    @app.exception_handler(UpstreamError)
    async def on_upstream(request, exc):
        headers = {"Retry-After": str(int(exc.retry_after))} if exc.retry_after else None
        return error(exc.status_code, exc.code, str(exc), headers)

    @app.exception_handler(RequestValidationError)
    async def on_invalid(request, exc):
        # Validation errors may otherwise echo the caller's Adobe token or uploaded data.
        return error(422, "invalid_request", "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()))

    app.mount("/assets/docs", StaticFiles(directory=swagger_ui_path), name="swagger-assets")

    @app.get("/docs", include_in_schema=False)
    def docs():
        return get_swagger_ui_html(openapi_url="/openapi.json", title="Mixamo Local API",
                                   swagger_js_url="/assets/docs/swagger-ui-bundle.js", swagger_css_url="/assets/docs/swagger-ui.css",
                                   swagger_favicon_url="/assets/docs/favicon-32x32.png", swagger_ui_parameters={"validatorUrl": None})

    api = APIRouter(prefix="/v1", dependencies=[Depends(KeyHeader)])
    app.include_router(runtime.bridge.router, prefix="/v1/bridge", dependencies=[Depends(KeyHeader)])

    def existing(cid):
        row = store.character(cid)
        if not row:
            raise Problem(404, "character_not_found", "Unknown local character ID.")
        return row

    def find_job(jid):
        row = store.job(jid)
        if not row:
            raise Problem(404, "job_not_found", "Unknown job ID.")
        return row

    def queued(kind, body, cid, character, idem, fingerprint):
        row = store.enqueue(kind, body, cid, character, idem, digest([kind, fingerprint]))
        runtime.wake.set()
        return job_view(row)

    def session_info():
        return {"has_token": bool(runtime.token), "last_verified_at": runtime.authenticated_at,
                "chrome": runtime.bridge.status(), "catalog_access": "public"}

    @api.get("/session")
    def session():
        return session_info()

    @api.put("/session", include_in_schema=False)
    def set_session(body: SessionInput):
        token = body.token.get_secret_value().strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token or len(token) > 32768 or not token.isascii() or any(ord(c) <= 32 for c in token):
            raise Problem(422, "invalid_token", "Enter the current Mixamo session token.")
        with MixamoClient(token) as client:
            client.session()
        runtime.token = token
        runtime.authenticated_at = now()
        with store.connection() as db:
            db.execute("UPDATE jobs SET status='queued',code=NULL,message=NULL WHERE status='auth_required' AND stage!='browser'")
        runtime.wake.set()
        return session_info()

    @api.get("/catalog/characters")
    def catalog(q: str = Query("", max_length=200), page: int = Query(1, ge=1)):
        with MixamoClient(runtime.token) as client:
            return client.search("character", q, page)

    @api.get("/animations")
    def animations(q: str = Query("", max_length=200), page: int = Query(1, ge=1)):
        with MixamoClient(runtime.token) as client:
            return client.search("motion", q, page)

    @api.get("/animations/{motion}/settings")
    def controls(motion: str, character_id: str):
        char = existing(character_id)
        with MixamoClient(runtime.token) as client:
            return client.settings(motion, char["remote_id"])

    @api.get("/templates/stickman")
    def template():
        return blender.template_schema()

    @api.get("/characters")
    def characters():
        return [character_view(r) for r in store.characters()]

    @api.get("/characters/{cid}")
    def character(cid: str):
        return character_view(existing(cid))

    @api.post("/characters/from-catalog", status_code=202)
    def from_catalog(body: CatalogInput, idem: Idem = None):
        return queued("catalog", {}, uid(), {"name": body.catalog_id, "remote_id": body.catalog_id}, idem, body.model_dump())

    @api.post("/characters/from-template", status_code=202)
    def from_template(body: TemplateInput, idem: Idem = None):
        if not safe_name(body.name):
            raise Problem(422, "invalid_name", "Choose a printable character name up to 120 characters.")
        try:
            settings = blender.normalize_settings(body.settings)
        except ValueError as exc:
            raise Problem(422, "invalid_template_settings", str(exc)) from exc
        return queued("template", {}, uid(), {"name": body.name.strip(), "settings": settings,
                      "template_version": blender.TEMPLATE_VERSION}, idem, [body.name.strip(), settings])

    @api.post("/characters/upload", status_code=202)
    def upload(file: Annotated[UploadFile, File()], name: Annotated[str | None, Form()] = None, idem: Idem = None):
        original = Path(file.filename or "character").name
        label = name or Path(original).stem
        suffix = Path(original).suffix.lower()
        if not safe_name(label) or suffix not in {".fbx", ".obj", ".zip"}:
            raise Problem(422, "invalid_upload", "Choose a named FBX, OBJ or ZIP file.")
        cid = uid()
        folder = root / "characters" / cid
        folder.mkdir(parents=True)
        path = folder / ("source" + suffix)
        keep = False
        try:
            checksum = hashlib.sha256()
            count = 0
            with path.open("xb") as out:
                while chunk := file.file.read(1024 * 1024):
                    count += len(chunk)
                    if count > MAX_UPLOAD:
                        raise Problem(413, "file_too_large", "The file limit is 128 MiB.")
                    checksum.update(chunk)
                    out.write(chunk)
            try:
                verify_upload(path, suffix)
            except ValueError as exc:
                raise Problem(422, "invalid_upload", str(exc)) from exc
            row = queued("upload", {}, cid, {"name": label, "input_path": str(path)}, idem, [label, suffix, checksum.hexdigest()])
            keep = row["character_id"] == cid
            return row
        finally:
            if not keep:
                shutil.rmtree(folder, ignore_errors=True)

    @api.post("/exports", status_code=202)
    def export(body: ExportInput, idem: Idem = None):
        char = existing(body.character_id)
        if char["status"] != "ready":
            raise Problem(409, "character_not_ready", "Finish preparing this character before exporting it.")
        if not body.animation_id and (body.settings or not body.skin):
            raise Problem(422, "invalid_settings", "A character-only export requires skin and uses its neutral pose.")
        values = body.model_dump()
        prior = store.replay(idem, digest(["export", values]))
        if prior:
            return job_view(prior)
        if body.animation_id:
            with MixamoClient() as client:
                # A stored upload can outlive its upstream ID; the browser path also
                # validates the controls against the character that is actually loaded.
                target = char["remote_id"] if char["source"] == "catalog" else None
                client.validate_settings(body.animation_id, target, body.settings)
        return queued("export", values, char["id"], None, idem, values)

    @api.get("/jobs/{jid}")
    def job(jid: str):
        return job_view(find_job(jid))

    @api.post("/jobs/{jid}/resume")
    def resume(jid: str):
        find_job(jid)
        row = store.resume(jid)
        runtime.wake.set()
        return job_view(row)

    @api.post("/jobs/{jid}/cancel")
    def cancel(jid: str):
        # Never cancel a worker between a successful upstream submission and its checkpoint.
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row:
                raise Problem(404, "job_not_found", "Unknown job ID.")
            if row["status"] not in {"auth_required", "needs_markers", "browser_required", "review_required", "queued", "failed"}:
                raise Problem(409, "cannot_cancel", "Only queued, failed or paused jobs can be cancelled.")
            if row["stage"] == "browser":
                runtime.bridge.cancel(jid)
            if row["kind"] != "export":
                db.execute("UPDATE characters SET status='cancelled' WHERE id=?", (row["character_id"],))
            db.execute("UPDATE jobs SET status='cancelled',code=NULL,message=NULL,retryable=0,updated_at=? WHERE id=?", (now(), jid))
        runtime.wake.set()
        return job_view(find_job(jid))

    def artifact(path, name):
        if not path or not Path(path).is_file():
            raise Problem(409, "file_unavailable", "No verified file is available.")
        return FileResponse(path, media_type="application/octet-stream", filename=name)

    @api.get("/jobs/{jid}/file")
    def job_file(jid: str):
        row = find_job(jid)
        if row["status"] != "completed":
            raise Problem(409, "job_incomplete", "The job has not finished.")
        return artifact(row["artifact"], f"{row['character_id']}-{jid}.fbx")

    @api.get("/characters/{cid}/rig")
    def rig(cid: str):
        return artifact(existing(cid)["rig_path"], cid + ".fbx")

    @api.get("/characters/{cid}/blend")
    def blend(cid: str):
        return artifact(existing(cid)["blend_path"], cid + ".blend")

    app.include_router(api)
    return app
