"""Exercise the installed protocol stack against an isolated REST service."""

import asyncio
import json
import socket
import sys
import threading
import time

import uvicorn
from mcp import Client, StdioServerParameters

from mixamo_local.app import create_app


def test_stdio_discovery_and_calls_over_loopback(tmp_path, monkeypatch):
    monkeypatch.delenv("MIXAMO_TOKEN", raising=False)
    root = tmp_path / "service"
    service = uvicorn.Server(uvicorn.Config(create_app(root), log_level="error"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = threading.Thread(target=service.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not service.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            server = StdioServerParameters(
                command=sys.executable, args=["-m", "mixamo_local.mcp_server"],
                env={"MIXAMO_DATA_DIR": str(root), "MIXAMO_API_PORT": str(port),
                     "MIXAMO_OUTPUT_DIR": str(tmp_path / "output"), "MIXAMO_INPUT_DIR": str(tmp_path / "input")},
            )

            async def exercise():
                async with Client(server, read_timeout_seconds=15) as client:
                    names = {tool.name for tool in (await client.list_tools()).tools}
                    assert {"upload_character", "create_stickman", "start_export", "save_job_file"} <= names
                    for tool, field in [("get_session_status", "has_token"), ("get_stickman_template", "stickman")]:
                        result = await client.call_tool(tool, {})
                        assert not result.is_error
                        assert field in json.dumps(result.model_dump(mode="json"))
                    denied = await client.call_tool("save_job_file", {"job_id": "../session"})
                    assert denied.is_error
            asyncio.run(exercise())
        finally:
            service.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
