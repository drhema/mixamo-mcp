"""Create and save a neutral stickman through a real MCP stdio connection."""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters


async def run(name, filename):
    # GUI hosts also launch this executable. Only the three adapter settings and
    # the REST port belong in its environment; Adobe login stays with the service.
    settings = ("MIXAMO_DATA_DIR", "MIXAMO_API_PORT", "MIXAMO_INPUT_DIR", "MIXAMO_OUTPUT_DIR")
    server = StdioServerParameters(command=str(Path(sys.executable).with_name("mixamo-mcp")),
                                  env={k: os.environ[k] for k in settings if k in os.environ})
    async with Client(server, raise_exceptions=True, read_timeout_seconds=60) as client:
        async def call(tool, **arguments):
            return (await client.call_tool(tool, arguments)).structured_content

        async def wait(job):
            for _ in range(180):
                if job["status"] == "completed":
                    return job
                if job["status"] not in {"queued", "running"}:
                    raise RuntimeError(f"Job {job['job_id']}: {job['status']} — {job['message']}")
                await asyncio.sleep(1)
                job = await call("get_job", job_id=job["job_id"])
            raise TimeoutError(f"Check job {job['job_id']} for progress.")

        print(f"Discovered {len((await client.list_tools()).tools)} MCP tools.")
        character = await wait(await call("create_stickman", name=name))
        export = await wait(await call("start_export", character_id=character["character_id"]))
        args = {"relative_path": filename} if filename else {}
        output = await call("save_job_file", job_id=export["job_id"], **args)
        print(f"Saved {output['filename']} ({output['bytes']} bytes) in the MCP output directory for character {character['character_id']}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="Nour")
    parser.add_argument("--output", help="New relative FBX filename inside MIXAMO_OUTPUT_DIR")
    args = parser.parse_args()
    asyncio.run(run(args.name, args.output))
