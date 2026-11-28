import fcntl
import json
import os
import shutil
import threading
import time
from pathlib import Path

from . import blender
from .bridge import BridgeError, BridgeWait, ChromeBridge
from .store import Store
from .upstream import MixamoClient, UpstreamError


class Paused(Exception):
    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


class RequeueJob(Exception):
    pass


class Runtime:
    def __init__(self, root: Path):
        self.root = root
        self.store = Store(root)
        self.bridge = ChromeBridge(root, validate_backup=lambda p: blender.validate_fbx(p))
        self.token = os.environ.get("MIXAMO_TOKEN", "").strip()
        self.authenticated_at = None
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.lockfile = None

    def start(self):
        self.lockfile = (self.root / "worker.lock").open("a")
        try:
            fcntl.flock(self.lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lockfile.close()
            raise RuntimeError("Another service is using this Mixamo data directory.") from None
        self.store.recover()
        self.stop.clear()
        self.thread = threading.Thread(target=self.loop, name="mixamo-worker", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join()
        if self.lockfile:
            self.lockfile.close()
        self.token = ""

    def loop(self):
        while not self.stop.is_set():
            with self.store.connection() as db:
                paused = db.execute("SELECT id FROM jobs WHERE stage='browser' AND status IN ('browser_required','needs_markers','auth_required')").fetchall()
            for row in paused:
                if self.bridge.ready(row["id"]):
                    self.store.resume(row["id"])
            job = self.store.claim()
            if job:
                self.run_job(job)
            else:
                self.wake.wait(2)
                self.wake.clear()

    def run_job(self, job):
        jid = job["id"]
        character = self.store.character(job["character_id"])
        payload = json.loads(job["payload"])
        checkpoint = json.loads(job["checkpoint"])
        stage = job["stage"]
        char_dir = self.root / "characters" / character["id"]
        job_dir = self.root / "jobs" / jid
        char_dir.mkdir(parents=True, exist_ok=True)
        job_dir.mkdir(parents=True, exist_ok=True)

        def save(next_stage, **values):
            nonlocal stage
            checkpoint.update(values)
            stage = next_stage
            self.store.update_job(jid, stage=stage, checkpoint=json.dumps(checkpoint))

        try:
            kind = job["kind"]
            product = None
            if kind == "catalog":
                with MixamoClient(self.token) as client:
                    item = client.character(character["remote_id"])
                self.store.update_character(character["id"], name=item["name"], status="ready")
            elif kind == "template":
                model = blender.build_stickman(character["name"], json.loads(character["settings"]), char_dir)
                product = Path(model["fbx_path"])
                blender.validate_fbx(product)
                self.store.update_character(character["id"], status="ready", rig_path=str(product), blend_path=str(model["blend_path"]))
            elif kind == "upload":
                product = char_dir / "rigged.fbx"
                save("browser")
                remote = self.bridge.upload(jid, Path(character["input_path"]), character["name"], product,
                                            blender.validate_fbx, character_key=character["id"])
                self.store.update_character(character["id"], status="ready", rig_path=str(product), remote_id=remote)
            elif kind == "export":
                product = job_dir / "export.fbx"
                motion = payload.get("animation_id")
                validate = lambda p: blender.validate_fbx(p, require_mesh=payload["skin"], require_animation=bool(motion))
                if not motion and character["rig_path"]:
                    shutil.copyfile(character["rig_path"], product)
                    validate(product)
                elif self.needs_browser(character, stage):
                    with MixamoClient() as client:
                        settings = client.settings(motion, None)
                    save("browser")
                    remote = self.bridge.export(jid, Path(character["rig_path"]), character["name"], product, validate,
                                                animation_id=motion, animation_name=settings.get("name") or settings.get("motion_name"),
                                                settings=payload["settings"], fps=payload["fps"],
                                                with_skin=payload["skin"], character_key=character["id"])
                    if remote:
                        self.store.update_character(character["id"], remote_id=remote)
                else:
                    self.direct_export(character, payload, stage, checkpoint, save, product, validate)
            if kind == "export" and not payload.get("animation_id") and payload["skin"] and not character["rig_path"]:
                self.store.update_character(character["id"], rig_path=str(product))
            self.store.update_job(jid, status="completed", stage="done", artifact=str(product) if product else None,
                                  code=None, message=None, retryable=0)
        except RequeueJob:
            self.store.update_job(jid, status="queued")
        except (Paused, BridgeWait) as exc:
            self.store.update_job(jid, status=exc.state, code=exc.state, message=str(exc), retryable=1)
        except UpstreamError as exc:
            if exc.code == "auth_required":
                self.store.update_job(jid, status="auth_required", code=exc.code, message=str(exc), retryable=1)
            elif exc.ambiguous or (stage == "submitting" and exc.retryable):
                self.store.update_job(jid, status="review_required", code="export_uncertain",
                                      message="Mixamo may have accepted the export. Resume to check it, or cancel after inspecting Mixamo.", retryable=1)
            elif exc.retryable and checkpoint.get("attempts", 0) < 3:
                attempts = checkpoint.get("attempts", 0) + 1
                save(stage, attempts=attempts, retry_at=time.time() + max(exc.retry_after or 0, 2 ** attempts))
                self.store.update_job(jid, status="queued", code=exc.code, message=str(exc), retryable=1)
            else:
                self.store.update_job(jid, status="failed", code=exc.code, message=str(exc), retryable=int(exc.retryable))
        except BridgeError as exc:
            self.store.update_job(jid, status="failed", code="browser_failed", message=str(exc), retryable=0)
        except (blender.BlenderError, ValueError, OSError) as exc:
            self.store.update_job(jid, status="failed", code="operation_failed", message=str(exc), retryable=1)
        except Exception as exc:
            # Raw traceback can contain signed URLs and upstream credentials.
            self.store.update_job(jid, status="failed", code="internal_error", message=f"Unexpected {type(exc).__name__} during {stage}.", retryable=1)

    def needs_browser(self, character, stage):
        if stage in {"submitting", "monitor", "download"} or character["source"] == "catalog":
            return False
        if stage == "browser" or not self.token or not character["remote_id"]:
            return True
        # Mixamo keeps one active custom character. Its former ID can go stale when
        # another character is selected, even though we still have its rig on disk.
        with MixamoClient(self.token) as client:
            try:
                current = client.primary_character()
            except UpstreamError as exc:
                if exc.code == "auth_required":
                    return True
                raise
        return not current or current["id"] != character["remote_id"]

    def direct_export(self, character, payload, stage, checkpoint, save, destination, validate):
        if not self.token:
            raise Paused("auth_required", "Enter a fresh Mixamo token with mixamo-local login, then resume.")
        remote = character["remote_id"]
        motion = payload.get("animation_id")
        partial = destination.with_suffix(".partial.fbx")
        deadline = time.monotonic() + 600
        with MixamoClient(self.token) as client:
            if stage == "submitting":
                # A crash between POST and storing its response gives no trustworthy job UUID.
                # Another request can share a character and motion but have different settings.
                raise Paused("review_required", "The previous submission has no verified job ID. Inspect Mixamo, then cancel and create a new request if needed.")
            elif stage not in {"monitor", "download"}:
                save("submitting")
                try:
                    receipt = client.start_export(remote, motion, payload["settings"], skin=payload["skin"],
                                                  fps=payload["fps"], character_name=character["name"])
                except UpstreamError as exc:
                    if not exc.ambiguous:
                        save("start")
                    raise
                monitor_id = receipt.get("uuid")
                if not monitor_id:
                    raise Paused("review_required", "Export accepted without a monitor ID. Inspect the active export in Mixamo.")
                save("monitor", monitor_id=monitor_id)
            while time.monotonic() < deadline:
                if self.stop.is_set():
                    raise RequeueJob()
                try:
                    observed = client.monitor(checkpoint["monitor_id"])
                    if observed["status"] == "completed" and observed.get("url"):
                        save("download")
                        try:
                            client.download(observed["url"], partial)
                        except UpstreamError as exc:
                            if exc.code == "download_expired" and not checkpoint.get("renewed"):
                                if checkpoint.get("expired_monitor") == checkpoint["monitor_id"]:
                                    # The completed export's URL failed twice, including one fresh monitor check.
                                    save("start", renewed=True)
                                    raise RequeueJob()
                                save("download", expired_monitor=checkpoint["monitor_id"])
                            raise
                        validate(partial)
                        partial.replace(destination)
                        return
                    if observed["status"] == "failed":
                        raise ValueError("Mixamo reported that the export failed.")
                    delay = 2
                except UpstreamError as exc:
                    if exc.code != "download_expired" and (not exc.retryable or exc.code == "auth_required"):
                        raise
                    delay = max(2, exc.retry_after or 4)
                if time.monotonic() + delay >= deadline:
                    break
                self.stop.wait(delay)
        raise Paused("review_required", "Mixamo's export is still unavailable. Resume to check the same export again.")
