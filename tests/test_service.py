import io
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from mixamo_local import app as api
from mixamo_local import worker
from mixamo_local.bridge import BridgeWait
from mixamo_local.config import local_key
from mixamo_local.upstream import UpstreamError


@pytest.fixture
def remote(monkeypatch):
    # Real handlers, worker thread and SQLite; replace Adobe I/O at the client boundary.
    monkeypatch.delenv("MIXAMO_TOKEN", raising=False)
    client = MagicMock()
    client.__enter__.return_value = client
    client.character.side_effect = lambda cid: {"id": cid, "name": "Character " + cid}
    client.start_export.side_effect = lambda cid, motion, settings, **kw: {"uuid": f"export-{cid}-{motion}"}
    client.monitor.side_effect = lambda receipt: (
        {"status": "completed", "url": "fixture:" + receipt}
        if receipt.startswith("export-") else {"status": "none", "url": None})
    client.download.side_effect = lambda url, destination: destination.write_bytes(url.encode())
    client_constructor = MagicMock(return_value=client)
    monkeypatch.setattr(api, "MixamoClient", client_constructor)
    monkeypatch.setattr(worker, "MixamoClient", client_constructor)

    def validate_download(path, *, require_mesh=True, require_animation=False):
        if not path.read_bytes().startswith(b"fixture:export-"):
            raise worker.blender.BlenderError("Invalid test export")
        return {"mesh_count": int(require_mesh), "moving_bones": ["Hips"] if require_animation else []}

    monkeypatch.setattr(worker.blender, "validate_fbx", validate_download)
    return client


@contextmanager
def running(root):
    application = api.create_app(root)
    with TestClient(application, base_url="http://127.0.0.1",
                    headers={"X-API-Key": local_key(root)}) as client:
        yield client


def status(client, jid, *wanted):
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        response = client.get(f"/v1/jobs/{jid}")
        assert response.status_code == 200, response.text
        job = response.json()
        if job["status"] in wanted:
            return job
        if job["status"] in {"failed", "cancelled"}:
            pytest.fail(str(job))
        time.sleep(0.02)
    pytest.fail(f"Job did not reach {wanted}. Last response: {job}")


def register(client, catalog_id):
    response = client.post("/v1/characters/from-catalog", json={"catalog_id": catalog_id})
    assert response.status_code == 202, response.text
    return status(client, response.json()["job_id"], "completed")["character_id"]


def test_local_access_and_request_validation(tmp_path, remote):
    with running(tmp_path) as client:
        assert client.get("/v1/session", headers={"X-API-Key": ""}).status_code == 401
        assert client.get("/v1/session", headers={"Host": "outside.example"}).status_code == 400
        assert client.get("/v1/session", headers={"Origin": "https://outside.example"}).status_code == 403
        assert client.get("/v1/session").json()["has_token"] is False
        assert client.get("/v1/jobs/missing").status_code == 404
        assert client.get("/v1/characters/missing").status_code == 404
        assert client.post("/v1/jobs/missing/resume").status_code == 404
        assert client.get("/v1/animations?page=0").status_code == 422
        assert client.post("/v1/characters/from-template",
                           json={"name": "Example", "settings": {"leg_length": 10}}).status_code == 422
        secret = "invalid-credential with spaces"
        response = client.put("/v1/session", json={"token": secret})
        assert response.status_code == 422 and secret not in response.text
        assert not remote.session.called
        assert client.get("/v1/characters").json() == []


def test_idempotency_under_concurrent_catalog_registration_and_cross_character_exports(tmp_path, remote):
    with running(tmp_path) as client:
        def register_same(_):
            res = client.post("/v1/characters/from-catalog", json={"catalog_id": "one"},
                              headers={"Idempotency-Key": "register-once"})
            assert res.status_code == 202
            return res.json()

        with ThreadPoolExecutor(max_workers=4) as pool:
            repeated = list(pool.map(register_same, range(4)))
        assert len({row["character_id"] for row in repeated}) == len({row["job_id"] for row in repeated}) == 1
        wrong = client.post("/v1/characters/from-catalog", json={"catalog_id": "two"},
                            headers={"Idempotency-Key": "register-once"})
        assert wrong.status_code == 409
        first = status(client, repeated[0]["job_id"], "completed")["character_id"]
        second = register(client, "two")
        assert len(client.get("/v1/characters").json()) == 2
        assert client.post("/v1/exports", json={"character_id": first, "skin": False}).status_code == 422
        assert client.put("/v1/session", json={"token": "test-only"}).status_code == 200
        submitted = []
        for cid, identity in [(first, "one"), (second, "two")]:
            request = {"character_id": cid, "animation_id": "walk", "settings": {"speed": 65}}
            submissions = [client.post("/v1/exports", headers={"Idempotency-Key": cid}, json=request)
                           for _ in range(2)]
            assert [r.status_code for r in submissions] == [202, 202]
            previous = submissions[0].json()["job_id"]
            assert previous == submissions[1].json()["job_id"]
            submitted.append((identity, previous))
        for identity, previous in submitted:
            job = status(client, previous, "completed")
            assert client.get(job["file_url"]).content == f"fixture:export-{identity}-walk".encode()
            assert client.post(f"/v1/jobs/{previous}/cancel").status_code == 409
        assert remote.start_export.call_count == 2


def test_expired_credentials_resume_after_restart_without_resubmitting(tmp_path, remote):
    can_download = False
    def monitor(receipt):
        if not receipt.startswith("export-"):
            return {"status": "none", "url": None}
        if not can_download:
            raise UpstreamError("auth_required", "Renew locally", 401)
        return {"status": "completed", "url": "fixture:" + receipt}

    remote.monitor.side_effect = monitor
    with running(tmp_path) as client:
        cid = register(client, "alpha")
        new = client.post("/v1/exports", json={"character_id": cid, "animation_id": "run"}).json()
        paused = status(client, new["job_id"], "auth_required")
        assert paused["stage"] == "start" and not remote.start_export.called
        assert client.get(new["status_url"] + "/file").status_code == 409
        old = "fixture-token-before-restart"
        assert old not in client.put("/v1/session", json={"token": "Bearer " + old}).text
        paused = status(client, new["job_id"], "auth_required")
        assert paused["stage"] == "monitor"

    can_download = True
    with running(tmp_path) as client:
        assert client.get("/v1/session").json()["has_token"] is False
        assert client.put("/v1/session", json={"token": "fixture-renewed"}).status_code == 200
        finished = status(client, new["job_id"], "completed")
        assert client.get(finished["file_url"]).content == b"fixture:export-alpha-run"
        assert remote.start_export.call_count == 1
    assert old.encode() not in (tmp_path / "state.sqlite3").read_bytes()


def test_ambiguous_submission_never_reuses_previous_export_of_the_same_motion(tmp_path, remote):
    def uncertain(*args, **kwargs):
        raise UpstreamError("export_uncertain", "Interrupted", 503, ambiguous=True)

    remote.start_export.side_effect = uncertain
    # A stale job from this account can match both IDs but have different speed or skin.
    remote.monitor.side_effect = lambda receipt: {
        "status": "completed", "character_id": "alpha", "motion_id": "walk",
        "job_id": "old-receipt", "url": "fixture:old",
    }
    with running(tmp_path) as client:
        cid = register(client, "alpha")
        assert client.put("/v1/session", json={"token": "fixture"}).status_code == 200
        new = client.post("/v1/exports", json={"character_id": cid, "animation_id": "walk"}).json()
        status(client, new["job_id"], "review_required")
        client.post(new["status_url"] + "/resume")
        status(client, new["job_id"], "review_required")
        assert client.get(new["status_url"] + "/file").status_code == 409
        assert remote.start_export.call_count == 1 and not remote.download.called
        assert client.post(new["status_url"] + "/cancel").json()["status"] == "cancelled"


def test_unsafe_archive_rejected_before_job_and_duplicate_upload_files_removed(tmp_path, remote):
    def archive(entries):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as z:
            for name, value in entries:
                z.writestr(name, value)
        return buffer.getvalue()

    model = b"v 0 0 0\nv 1 0 0\nv 0 0 1\nf 1 2 3\n"
    with running(tmp_path) as client:
        for entries in [[("mesh.obj", model), ("../escape", b"x")], [("texture.png", b"x")],
                        [("one.obj", model), ("two.obj", model)]]:
            response = client.post("/v1/characters/upload",
                                   files={"file": ("fixture.zip", archive(entries), "application/zip")})
            assert response.status_code == 422
        assert client.get("/v1/characters").json() == []
        assert list((tmp_path / "characters").iterdir()) == []
        packed = archive([("mesh.obj", model), ("mesh.mtl", b"newmtl Jacket\n")])
        headers = {"Idempotency-Key": "shared-upload"}
        def send(content):
            return client.post("/v1/characters/upload", files={"file": ("fixture.zip", content, "application/zip")},
                               headers=headers)
        first, replay = send(packed), send(packed)
        assert first.status_code == replay.status_code == 202
        assert first.json()["job_id"] == replay.json()["job_id"]
        modified = archive([("mesh.obj", model + b"# another version")])
        assert send(modified).status_code == 409
        cid = first.json()["character_id"]
        assert {p.name for p in (tmp_path / "characters").iterdir()} == {cid}
        assert (tmp_path / "characters" / cid / "source.zip").read_bytes() == packed
        assert client.post("/v1/exports", json={"character_id": cid}).status_code == 409
        jid = first.json()["job_id"]
        status(client, jid, "browser_required")
        assert client.post(f"/v1/jobs/{jid}/cancel").json()["status"] == "cancelled"
        assert client.get(f"/v1/characters/{cid}").json()["status"] == "cancelled"


def test_marker_pause_holds_account_then_resumes_queued_export(tmp_path, remote, monkeypatch):
    confirmed = False
    def upload(self, job_id, path, name, destination, validate, **kwargs):
        if not confirmed:
            raise BridgeWait("needs_markers", "Place the joints on the selected model.")
        destination.write_bytes(b"fixture:export-rig")
        validate(destination)
        return "custom"

    monkeypatch.setattr(worker.ChromeBridge, "upload", upload)
    with running(tmp_path) as client:
        catalog = register(client, "beta")
        assert client.put("/v1/session", json={"token": "fixture"}).status_code == 200
        upload_job = client.post("/v1/characters/upload",
                                 files={"file": ("custom.obj", b"v 1 2 3\n", "text/plain")}).json()
        status(client, upload_job["job_id"], "needs_markers")
        pending = client.post("/v1/exports", json={"character_id": catalog, "animation_id": "walk"}).json()
        assert client.get(pending["status_url"]).json()["status"] == "queued"
        confirmed = True
        assert client.post(upload_job["status_url"] + "/resume").status_code == 200
        finished = status(client, upload_job["job_id"], "completed")
        assert client.get(finished["file_url"]).content == b"fixture:export-rig"
        assert client.get(f"/v1/characters/{upload_job['character_id']}/rig").content == b"fixture:export-rig"
        assert client.get(status(client, pending["job_id"], "completed")["file_url"]).content == b"fixture:export-beta-walk"


def test_inactive_custom_rig_is_reloaded_before_animation(tmp_path, remote, monkeypatch):
    def upload(self, job_id, path, name, dest, validate, **kwargs):
        dest.write_bytes(b"fixture:export-custom")
        return "old-remote-id"

    def browser_export(self, job_id, path, name, dest, validate, **kwargs):
        assert path.read_bytes() == b"fixture:export-custom"
        assert kwargs["settings"] == {"overdrive": 75}
        dest.write_bytes(b"fixture:export-refreshed")
        validate(dest)
        return "new-remote-id"

    monkeypatch.setattr(worker.ChromeBridge, "upload", upload)
    monkeypatch.setattr(worker.ChromeBridge, "export", browser_export)
    remote.primary_character.return_value = {"id": "someone-else"}
    remote.settings.return_value = {"name": "Dismissing Gesture"}
    with running(tmp_path) as client:
        assert client.put("/v1/session", json={"token": "test-only"}).status_code == 200
        job = client.post("/v1/characters/upload", files={"file": ("hero.obj", b"v 1 2 3\n")}).json()
        cid = status(client, job["job_id"], "completed")["character_id"]
        j = client.post("/v1/exports", json={"character_id": cid, "animation_id": "gesture", "settings": {"overdrive": 75}}).json()
        assert client.get(status(client, j["job_id"], "completed")["file_url"]).content == b"fixture:export-refreshed"
        assert not remote.start_export.called


def test_invalid_dynamic_settings_do_not_create_an_export(tmp_path, remote):
    remote.validate_settings.side_effect = UpstreamError("invalid_settings", "overdrive requires 0–100", 422)
    with running(tmp_path) as client:
        cid = register(client, "stock")
        invalid = client.post("/v1/exports", json={"character_id": cid, "animation_id": "walk", "settings": {"overdrive": 120}})
        assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "invalid_settings"
        assert not remote.start_export.called
