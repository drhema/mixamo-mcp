import asyncio
import json

import httpx
from mcp.client import Client
from starlette.testclient import TestClient

from mixamo_local.mcp_client import LocalClient
from mixamo_local.mcp_server import create_http_app, create_server


def test_tool_contract_validates_before_submitting(tmp_path, monkeypatch):
    monkeypatch.setenv("MIXAMO_DATA_DIR", str(tmp_path))
    (tmp_path / "local.key").write_text("a" * 48)
    submissions = []

    def respond(request):
        if request.url.path == "/v1/exports":
            submissions.append((json.loads(request.content), request.headers["Idempotency-Key"]))
            return httpx.Response(202, json={"job_id": "queued-id", "status": "queued"})
        if request.url.path == "/v1/characters":
            return httpx.Response(200, json=[{"id": "character-one"}])
        return httpx.Response(404, json={"error": {"code": "job_not_found", "message": "Unknown job ID."}})

    async def exercise(server):
        async with Client(server) as peer:
            entries = {tool.name: tool for tool in (await peer.list_tools()).tools}
            assert len(entries) == 16
            assert all(tool.input_schema["additionalProperties"] is False for tool in entries.values())
            assert entries["get_session_status"].annotations.read_only_hint
            assert entries["cancel_job"].annotations.destructive_hint
            output = await peer.call_tool("list_characters", {})
            assert output.structured_content == {"characters": [{"id": "character-one"}]}
            for wrong in ({"animation": "walk"}, {"skin": "false"}, {"fps": 42}, {"settings": {"speed": "fast"}}):
                outcome = await peer.call_tool("start_export", {"character_id": "hero", **wrong})
                assert outcome.is_error
            probe = "sample-secret-input"
            bad = await peer.call_tool("get_session_status", {"token": probe})
            assert bad.is_error and probe not in str(bad.content)
            assert not submissions
            valid = {"character_id": "hero", "animation_id": "walk", "fps": 24, "skin": False,
                     "settings": {"overdrive": 65, "mirror": True, "trim": [0, 90]}}
            output = await peer.call_tool("start_export", {**valid, "idempotency_key": "stable-key"})
            assert output.structured_content == {"job_id": "queued-id", "status": "queued"}
            assert submissions == [(valid, "stable-key")]
            missing = await peer.call_tool("get_job", {"job_id": "missing"})
            assert missing.is_error and "job_not_found" in missing.content[0].text

    with LocalClient(transport=httpx.MockTransport(respond)) as client:
        asyncio.run(exercise(create_server(client)))


def test_http_checks_key_host_and_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("MIXAMO_DATA_DIR", str(tmp_path))
    key = "b" * 48
    (tmp_path / "local.key").write_text(key)
    with LocalClient() as local:
        app = create_http_app(create_server(local), 8766)
        with TestClient(app, base_url="http://127.0.0.1:8766") as http:
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}}}
            headers = {"Accept": "application/json, text/event-stream"}
            assert http.post("/mcp", headers=headers, json=init).status_code == 401
            assert http.post("/mcp", headers={**headers, "X-API-Key": "wrong"}, json=init).status_code == 401
            headers["X-API-Key"] = key
            assert http.post("/mcp", headers={**headers, "Host": "invalid.example"}, json=init).status_code == 421
            for origin in ("null", "https://invalid.example", "http://127.0.0.1:9000"):
                assert http.post("/mcp", headers={**headers, "Origin": origin}, json=init).status_code == 403
            good = http.post("/mcp", headers=headers, json=init)
            assert good.status_code == 200
            assert good.json()["result"]["serverInfo"]["name"] == "mixamo-local"
            assert key not in good.text
