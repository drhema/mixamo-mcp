"""Search for a character and a motion, submit an export and download its verified FBX.

    python examples/python_client.py
    python examples/python_client.py --character "Y Bot" --motion "Body Block" --settings '{"overdrive":75}'
    python examples/python_client.py --template "My Stickman" --character-only
    python examples/python_client.py --local-character-id SAVED_ID --animation-id MIXAMO_MOTION_ID

Only the Python standard library is required.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # This client authenticates to one local service. Keep the key on that origin.
        return None


class Client:
    def __init__(self, port):
        root = Path(os.environ.get("MIXAMO_DATA_DIR", Path.home() / "Library/Application Support/Mixamo Local"))
        try:
            self.key = (root.expanduser() / "local.key").read_text().strip()
        except FileNotFoundError:
            raise RuntimeError("Start mixamo-local serve first, using the same MIXAMO_DATA_DIR as this script.") from None
        if not 1 <= port <= 65535:
            raise ValueError("Choose a port between 1 and 65535.")
        self.origin = f"http://127.0.0.1:{port}"
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def open(self, route, payload=None):
        if not route.startswith("/v1/"):
            raise ValueError("Expected a local API route.")
        data = None if payload is None else json.dumps(payload, allow_nan=False).encode()
        request = Request(self.origin + route, data=data,
                          headers={"X-API-Key": self.key, "Content-Type": "application/json"})
        try:
            return self.opener.open(request, timeout=30)
        except HTTPError as exc:
            with exc:
                try:
                    detail = json.load(exc)["error"]
                    message = f"{detail['code']}: {detail['message']}"
                except (ValueError, KeyError, TypeError):
                    message = f"HTTP {exc.code}"
            raise RuntimeError(message) from None
        except URLError:
            raise RuntimeError("Cannot reach the local API. Start mixamo-local serve and check --port.") from None

    def json(self, route, payload=None):
        with self.open(route, payload) as response:
            return json.load(response)

    def select(self, route, name, id_option):
        results = []
        page = 1
        while True:
            response = self.json(route + "?" + urlencode({"q": name, "page": page}))
            results.extend(response["results"])
            if page >= response["pagination"]["num_pages"]:
                break
            page += 1
        exact = [row for row in results if row["name"].casefold() == name.casefold()]
        candidates = exact or results
        if len(candidates) == 1:
            row = candidates[0]
            print(f"Selected {row['name']} ({row['id']})")
            return row["id"]
        if not candidates:
            raise ValueError(f"No catalog results for {name!r}. Try another search.")
        sample = "\n".join(f"  {row['id']}  {row['name']}  {row['description']}" for row in candidates[:10])
        raise ValueError(f"Found {len(candidates)} matches for {name!r}. Select one with {id_option}.\n{sample}")

    def wait(self, job, seconds):
        job_id = job["job_id"]
        deadline = time.monotonic() + seconds
        previous = None
        while True:
            status = job["status"]
            if status != previous:
                print(f"Job {job_id}: {status}", flush=True)
                previous = status
            if status == "completed":
                return job
            if status not in {"queued", "running"}:
                message = job.get("message") or status
                if status == "auth_required" and "mixamo-local login" not in message:
                    message += " Run mixamo-local login in a terminal."
                if job.get("retryable"):
                    message += f" After resolving this, rerun with --resume-job {job_id} and the same motion/output options."
                raise RuntimeError(message)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"Wait expired; the job is still on the server. Continue with --resume-job {job_id}.")
            time.sleep(min(1, remaining))
            job = self.json("/v1/jobs/" + quote(job_id, safe=""))

    def download(self, job, path):
        path.parent.mkdir(exist_ok=True, parents=True)
        if path.suffix.lower() != ".fbx":
            raise ValueError("The FBX output filename must end in .fbx.")
        if path.exists():
            raise FileExistsError(f"Output already exists. Choose another --output path: {path}")
        if not job.get("file_url"):
            raise RuntimeError("The completed job has no downloadable FBX.")
        temp = None
        try:
            with self.open(job["file_url"]) as response, tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                temp = Path(out.name)
                length = response.headers.get("Content-Length")
                header = response.read(23)
                if header != b"Kaydara FBX Binary  \x00\x1a\x00":
                    raise RuntimeError("The local service returned an unexpected file type.")
                out.write(header)
                while chunk := response.read(256 * 1024):
                    out.write(chunk)
                if length and out.tell() != int(length):
                    raise RuntimeError("The file transfer was interrupted. Retry this job's download.")
            # Atomic link creation refuses an existing output, even if two clients race.
            os.link(temp, path)
        finally:
            if temp:
                temp.unlink(missing_ok=True)
        return path.resolve()


def _object_arg(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("Use a JSON object.")
    return value


def parser():
    p = argparse.ArgumentParser(description="Download a verified FBX from the local Mixamo API.")
    chars = p.add_mutually_exclusive_group()
    chars.add_argument("--character", metavar="NAME", help="catalog character query (default Y Bot)")
    chars.add_argument("--catalog-id", help="exact Mixamo catalog character ID")
    chars.add_argument("--local-character-id", help="reuse the ID of a previously prepared local character")
    chars.add_argument("--template", metavar="NAME", help="create a named stickman using the local Blender template")
    chars.add_argument("--resume-job", metavar="JOB_ID", help="continue a prior preparation or export job")
    p.add_argument("--template-settings", type=_object_arg, default={}, metavar="JSON")
    motion = p.add_mutually_exclusive_group()
    motion.add_argument("--motion", metavar="NAME", help="animation query (default Body Block)")
    motion.add_argument("--animation-id", help="exact Mixamo animation ID")
    motion.add_argument("--character-only", action="store_true", help="export the neutral rigged character")
    p.add_argument("--settings", type=_object_arg, default={}, metavar="JSON", help="animation controls, such as '{\"overdrive\":75}'")
    p.add_argument("--without-skin", action="store_true", help="export only the animated skeleton")
    p.add_argument("--fps", type=int, choices=(24, 30, 60), default=30)
    p.add_argument("--wait", type=int, default=600, metavar="SECONDS", help="maximum polling time per job")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--output", type=Path, help="new .fbx path (default mixamo-<job_id>.fbx in the current folder)")
    return p


def run(args):
    if args.wait < 1:
        raise ValueError("--wait must be positive.")
    if args.template_settings and not args.template:
        raise ValueError("--template-settings requires --template.")
    if args.character_only and (args.without_skin or args.settings):
        raise ValueError("--character-only requires skin and an empty settings object.")
    if args.output and (args.output.expanduser().exists() or args.output.suffix.lower() != ".fbx"):
        raise ValueError("--output must be a new .fbx file.")
    client = Client(args.port)
    job = None
    if args.resume_job:
        route = "/v1/jobs/" + quote(args.resume_job, safe="")
        job = client.json(route)
        if job["retryable"] and job["status"] not in {"completed", "queued", "running"}:
            job = client.json(route + "/resume", {})
        job = client.wait(job, args.wait)
        character_id = job["character_id"]
    elif args.local_character_id:
        character_id = client.json("/v1/characters/" + quote(args.local_character_id, safe=""))["id"]
    else:
        if args.template:
            pending = client.json("/v1/characters/from-template", {"name": args.template, "settings": args.template_settings})
        else:
            cid = args.catalog_id or client.select("/v1/catalog/characters", args.character or "Y Bot", "--catalog-id")
            pending = client.json("/v1/characters/from-catalog", {"catalog_id": cid})
        character_id = pending["character_id"]
        print(f"Local character ID: {character_id}", flush=True)
        client.wait(pending, args.wait)
    if not job or job["kind"] != "export":
        motion_id = None
        if not args.character_only:
            motion_id = args.animation_id or client.select("/v1/animations", args.motion or "Body Block", "--animation-id")
            route = f"/v1/animations/{quote(motion_id, safe='')}/settings?" + urlencode({"character_id": character_id})
            print("Available controls: " + ", ".join(client.json(route)["controls"]))
        pending = client.json("/v1/exports", {"character_id": character_id, "animation_id": motion_id,
                              "settings": args.settings, "skin": not args.without_skin, "fps": args.fps})
        job = client.wait(pending, args.wait)
    job_id = job["job_id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", job_id):
        raise RuntimeError("The server supplied an invalid job ID.")
    path = (args.output or Path(f"mixamo-{job_id}.fbx")).expanduser()
    result = client.download(job, path)
    print(f"Downloaded {result}")
    return result


if __name__ == "__main__":
    try:
        run(parser().parse_args())
    except (RuntimeError, ValueError, OSError) as error:
        sys.exit(str(error))
