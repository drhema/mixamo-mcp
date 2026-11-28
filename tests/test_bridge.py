import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mixamo_local.bridge import BridgeError, BridgeWait, ChromeBridge


HEADER = b"Kaydara FBX Binary  \x00\x1a\x00"


class Browser:
    def __init__(self, bridge):
        app = FastAPI()
        app.include_router(bridge.router)
        self.client = TestClient(app, headers={"X-Bridge-Client": str(uuid.uuid4())})

    def next(self):
        return self.client.get("/next").json()["command"]

    def event(self, command, kind, **fields):
        return self.client.post("/" + command["key"] + "/event", json={
            "revision": command["revision"], "kind": kind, **fields,
        })

    def file(self, command, data):
        return self.client.put("/" + command["key"] + "/manual-file",
                               params={"revision": command["revision"]}, content=data)


def test_previous_character_requires_verified_backup_and_resume(tmp_path):
    validated = []
    def validate(path):
        assert path.read_bytes().startswith(HEADER)
        validated.append(path.read_bytes())

    source = tmp_path / "model.fbx"
    source.write_bytes(b"user model")
    out = tmp_path / "rigged.fbx"
    bridge = ChromeBridge(tmp_path, validate_backup=validate)
    def run():
        return bridge.upload("job-one", source, "Figure", out, validate, character_key="figure")

    with pytest.raises(BridgeWait):
        run()
    browser = Browser(bridge)
    cmd = browser.next()
    assert browser.client.get("/" + cmd["key"] + "/source").status_code == 409
    assert browser.event(cmd, "character", character="My original").status_code == 200
    assert browser.event(cmd, "uploaded", character="Wrong").status_code == 409
    assert browser.event(browser.next(), "armed").status_code == 200
    backup = browser.next()
    assert browser.file(backup, b"<html>Signed out</html>").status_code == 422
    assert browser.file(backup, HEADER + b"prior character").status_code == 200
    assert bridge.ready("job-one")

    with pytest.raises(BridgeWait):
        run()
    upload = browser.next()
    assert upload["phase"] == "upload"
    assert validated == [HEADER + b"prior character"]
    assert browser.client.get("/" + upload["key"] + "/source").content == b"user model"
    assert browser.event(upload, "pause", state="needs_markers", message="Set the joint markers").is_success
    with pytest.raises(BridgeWait) as exc:
        run()
    assert exc.value.state == "needs_markers"
    remote = str(uuid.uuid4())
    assert browser.event(upload, "uploaded", character=cmd["stem"], character_uuid=remote).is_success
    assert browser.event(browser.next(), "armed").is_success
    assert browser.file(browser.next(), HEADER + b"new rig").is_success

    # A server restart must validate the existing download without another Chrome export.
    bridge = ChromeBridge(tmp_path, validate_backup=validate)
    assert run() == remote
    assert run() == remote
    assert out.read_bytes() == HEADER + b"new rig"
    assert len(validated) == 2
    assert bridge.status()["active_job_id"] is None


def test_rejected_backup_preserves_existing_file_and_releases_slot(tmp_path):
    def reject(path):
        raise ValueError("no armature")

    source = tmp_path / "a.obj"
    source.write_text("mesh")
    out = tmp_path / "saved.fbx"
    out.write_bytes(b"existing")
    bridge = ChromeBridge(tmp_path, validate_backup=reject)
    with pytest.raises(BridgeWait):
        bridge.upload("a", source, "A", out, reject)
    browser = Browser(bridge)
    cmd = browser.next()
    browser.event(cmd, "character", character="custom model").raise_for_status()
    browser.event(browser.next(), "armed").raise_for_status()
    browser.file(browser.next(), HEADER + b"invalid body").raise_for_status()
    with pytest.raises(BridgeError, match="no armature"):
        bridge.upload("a", source, "A", out, reject)
    assert out.read_bytes() == b"existing"
    assert bridge.status()["active_job_id"] is None
    assert browser.event(cmd, "uploaded", character="Wrong").status_code == 409


def test_unbound_browser_and_cancelled_job(tmp_path):
    source = tmp_path / "a.fbx"
    source.write_bytes(b"mesh")
    bridge = ChromeBridge(tmp_path)
    with pytest.raises(BridgeWait):
        bridge.upload("a", source, "A", tmp_path / "out.fbx", lambda p: None)
    browser = Browser(bridge)
    cmd = browser.next()
    assert browser.client.get("/next", headers={"X-Bridge-Client": "bad"}).status_code == 400
    assert Browser(bridge).client.get("/next").status_code == 409
    assert bridge.cancel("a")
    assert browser.event(cmd, "character", character="Other").status_code == 409
    assert bridge.status()["active_job_id"] is None
