import httpx
import pytest

from mixamo_local.config import local_key
from mixamo_local.mcp_client import ClientError, LocalClient


@pytest.fixture
def folders(tmp_path, monkeypatch):
    service, inbox, outbox = (tmp_path / part for part in ("service", "input", "output"))
    for folder in (service, inbox, outbox):
        folder.mkdir()
    local_key(service)
    monkeypatch.setenv("MIXAMO_DATA_DIR", str(service))
    monkeypatch.setenv("MIXAMO_INPUT_DIR", str(inbox))
    monkeypatch.setenv("MIXAMO_OUTPUT_DIR", str(outbox))
    return inbox, outbox


def test_file_operations_keep_model_paths_scoped(folders, tmp_path):
    inbox, outbox = folders
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "character.obj").write_text("v 0 0 0\n")
    (inbox / "linked").symlink_to(outside, target_is_directory=True)
    (outbox / "linked").symlink_to(outside, target_is_directory=True)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, content=b"Kaydara FBX Binary  \x00\x1a\x00" + b"x" * 40)

    with LocalClient(transport=httpx.MockTransport(handler)) as client:
        for path in ("../outside/character.obj", str(outside / "character.obj"), "linked/character.obj"):
            with pytest.raises(ClientError):
                client.upload(path)
        for path in ("../outside/result.fbx", str(outside / "result.fbx"), "linked/result.fbx"):
            with pytest.raises(ClientError):
                client.save_job_file("abc123", path)
        assert not (outside / "result.fbx").exists()
        assert "/v1/characters/upload" not in calls


def test_save_preserves_existing_output_and_private_api_is_unreachable(folders):
    _, outbox = folders
    payload = b"Kaydara FBX Binary  \x00\x1a\x00" + bytes(128)
    trail = []

    def handler(request):
        trail.append((request.method, request.url.path))
        assert request.url.host == "127.0.0.1"
        return httpx.Response(200, content=payload)

    with LocalClient(transport=httpx.MockTransport(handler)) as client:
        saved = client.save_job_file("abc123", "hero.fbx")
        assert saved["bytes"] == len(payload) and saved["filename"] == "hero.fbx"
        assert (outbox / "hero.fbx").read_bytes() == payload
        (outbox / "hero.fbx").write_bytes(b"already here")
        with pytest.raises(ClientError):
            client.save_job_file("abc123", "hero.fbx")
        assert (outbox / "hero.fbx").read_bytes() == b"already here"
        for route in ("/v1/bridge/next", "https://example.org/v1/session", "/v1/../v1/bridge/next"):
            with pytest.raises(ClientError):
                client.get(route)
        assert set(trail) == {("GET", "/v1/jobs/abc123/file")}
