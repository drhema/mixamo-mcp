"""MCP tools for the existing local Mixamo REST service."""

import argparse
import secrets
from typing import Annotated, Any, Literal

import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, StrictInt
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse

from .blender import COLORS, PROPORTIONS
from .mcp_client import ClientError, LocalClient, read_local_key, safe_id


Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$"), AfterValidator(safe_id)]
Name = Annotated[str, Field(min_length=1, max_length=120)]
Query = Annotated[str, Field(max_length=200)]
Page = Annotated[int, Field(strict=True, ge=1)]
RelativePath = Annotated[str, Field(min_length=1, max_length=1024)]
IdempotencyKey = Annotated[str, Field(pattern=r"^[!-~]{1,160}$")]
Color = Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$")]
FiniteNumber = Annotated[float, Field(strict=True, allow_inf_nan=False)]
PercentPair = Annotated[list[StrictInt], Field(min_length=2, max_length=2)]
MotionSettings = dict[str, StrictBool | StrictInt | FiniteNumber | PercentPair]


class StickmanSettings(BaseModel):
    """Template proportions are scale factors. Colors use six hexadecimal digits."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)
    head_size: float = Field(1.0, ge=PROPORTIONS["head_size"][0], le=PROPORTIONS["head_size"][1])
    torso_length: float = Field(1.0, ge=PROPORTIONS["torso_length"][0], le=PROPORTIONS["torso_length"][1])
    arm_length: float = Field(1.0, ge=PROPORTIONS["arm_length"][0], le=PROPORTIONS["arm_length"][1])
    leg_length: float = Field(1.0, ge=PROPORTIONS["leg_length"][0], le=PROPORTIONS["leg_length"][1])
    limb_thickness: float = Field(1.0, ge=PROPORTIONS["limb_thickness"][0], le=PROPORTIONS["limb_thickness"][1])
    body_color: Color = COLORS["body_color"]
    shirt_color: Color = COLORS["shirt_color"]
    shorts_color: Color = COLORS["shorts_color"]


def create_server(client: LocalClient) -> MCPServer:
    tools = []

    def tool(title, *, read=False, remote=False, destructive=False):
        def register(fn):
            entry = Tool.from_function(fn, title=title, annotations=ToolAnnotations(
                readOnlyHint=read, openWorldHint=remote,
                destructiveHint=destructive, idempotentHint=read,
            ))
            # The SDK's default model ignores unknown arguments. Reject misspellings such as
            # "animation" that could otherwise turn an animated export into a neutral one.
            model = entry.fn_metadata.arg_model
            model.model_config.update(extra="forbid", hide_input_in_errors=True)
            model.model_rebuild(force=True)
            entry.parameters["additionalProperties"] = False
            tools.append(entry)
            return fn
        return register

    def call(method, *args, **kwargs):
        try:
            return method(*args, **kwargs)
        except ClientError as exc:
            # The adapter exposes only its sanitized message, without API headers or file contents.
            raise ToolError(f"{exc.code}: {exc}") from None

    @tool("Get Mixamo session status", read=True)
    def get_session_status() -> dict[str, Any]:
        """Check local service status, Adobe session availability and the connected Chrome tab."""
        return call(client.get, "/v1/session")

    @tool("Search Mixamo characters", read=True, remote=True)
    def search_catalog_characters(query: Query = "", page: Page = 1) -> dict[str, Any]:
        """Search one page of the upstream character catalog. Use a result ID to register that character."""
        return call(client.get, "/v1/catalog/characters", {"q": query, "page": page})

    @tool("Register a catalog character", remote=True)
    def register_catalog_character(catalog_id: Identifier, idempotency_key: IdempotencyKey | None = None) -> dict[str, Any]:
        """Queue registration of an exact upstream catalog ID. Keep the returned local character_id and job_id."""
        return call(client.post, "/v1/characters/from-catalog", {"catalog_id": catalog_id}, idempotency_key=idempotency_key)

    @tool("Upload a character", remote=True, destructive=True)
    def upload_character(relative_path: RelativePath, name: Name | None = None,
                         idempotency_key: IdempotencyKey | None = None) -> dict[str, Any]:
        """Queue an FBX, OBJ, or ZIP beneath the configured input directory. Upload uses Chrome and may change the active Mixamo character after backup. Check the job for marker placement."""
        return call(client.upload, relative_path, name, idempotency_key=idempotency_key)

    @tool("List local characters", read=True)
    def list_characters() -> dict[str, Any]:
        """List local characters, their stable IDs, sources, and readiness under the characters key."""
        return {"characters": call(client.get, "/v1/characters")}

    @tool("Get a local character", read=True)
    def get_character(character_id: Identifier) -> dict[str, Any]:
        """Read a registered local character by its local ID, including availability of its neutral rig or Blender source."""
        return call(client.get, f"/v1/characters/{character_id}")

    @tool("Describe the stickman template", read=True)
    def get_stickman_template() -> dict[str, Any]:
        """Read the reusable Blender stickman's version, default settings, proportions, and available colors."""
        return call(client.get, "/v1/templates/stickman")

    @tool("Build a stickman character")
    def create_stickman(name: Name, settings: StickmanSettings | None = None,
                        idempotency_key: IdempotencyKey | None = None) -> dict[str, Any]:
        """Queue an original rigged Blender stickman. Use get_stickman_template for defaults; keep the returned job and character IDs."""
        values = settings.model_dump(exclude_unset=True) if settings else {}
        return call(client.post, "/v1/characters/from-template", {"name": name, "settings": values},
                    idempotency_key=idempotency_key)

    @tool("Search Mixamo animations", read=True, remote=True)
    def search_animations(query: Query = "", page: Page = 1) -> dict[str, Any]:
        """Search one page of single animation clips. Select by returned ID because different clips can share a name."""
        return call(client.get, "/v1/animations", {"q": query, "page": page})

    @tool("Inspect animation controls", read=True, remote=True)
    def get_animation_settings(animation_id: Identifier, character_id: Identifier) -> dict[str, Any]:
        """Read controls, bounds, defaults and FBX output options for one clip and local character before exporting."""
        return call(client.get, f"/v1/animations/{animation_id}/settings", {"character_id": character_id})

    @tool("Start an FBX export", remote=True, destructive=True)
    def start_export(character_id: Identifier, animation_id: Identifier | None = None,
                     settings: MotionSettings | None = None, skin: StrictBool = True, fps: Literal[24, 30, 60] = 30,
                     idempotency_key: IdempotencyKey | None = None) -> dict[str, Any]:
        """Queue one FBX. Omit animation_id for a neutral rig with skin. For motion, use exact controls from get_animation_settings, and set skin=false for animation only. Reuse the same idempotency key when retrying submission."""
        body = {"character_id": character_id, "animation_id": animation_id, "settings": settings or {},
                "skin": skin, "fps": fps}
        return call(client.post, "/v1/exports", body, idempotency_key=idempotency_key)

    @tool("Get job status", read=True)
    def get_job(job_id: Identifier) -> dict[str, Any]:
        """Read the job state, required user action, retryability and file availability. Poll this job after a queued operation."""
        return call(client.get, f"/v1/jobs/{job_id}")

    @tool("Resume a paused job", remote=True, destructive=True)
    def resume_job(job_id: Identifier) -> dict[str, Any]:
        """Resume the same job after its required user action (e.g. sign-in or placing markers). It may continue a pending upload or export."""
        return call(client.post, f"/v1/jobs/{job_id}/resume")

    @tool("Cancel a local job", destructive=True)
    def cancel_job(job_id: Identifier) -> dict[str, Any]:
        """Cancel a queued, failed or paused local job. An already submitted operation may still finish on Mixamo."""
        return call(client.post, f"/v1/jobs/{job_id}/cancel")

    @tool("Save a completed FBX")
    def save_job_file(job_id: Identifier, relative_path: RelativePath | None = None) -> dict[str, Any]:
        """Save a completed job's verified FBX under the configured output directory. Returns its relative filename and byte count."""
        return call(client.save_job_file, job_id, relative_path)

    @tool("Save a character rig or Blender file")
    def save_character_file(character_id: Identifier, kind: Literal["rig", "blend"] = "rig",
                            relative_path: RelativePath | None = None) -> dict[str, Any]:
        """Save a character's available neutral FBX rig or template .blend under the output directory. Returns the relative filename and byte count."""
        return call(client.save_character_file, character_id, kind, relative_path)

    return MCPServer("mixamo-local", title="Mixamo Local MCP for LLMs", tools=tools, log_level="WARNING",
                     instructions="Use local character IDs for exports. Check job state before saving an artifact. "
                                  "Relay browser or login instructions to the user without requesting credentials in chat.")


def create_http_app(server: MCPServer, port: int):
    # The private tunnel and local clients use the same loopback authority as the server.
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[f"http://{host}" for host in hosts])
    app = server.streamable_http_app(host="127.0.0.1", stateless_http=True, json_response=True,
                                     transport_security=security)

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            keys = headers.getlist("x-api-key")
            try:
                expected = read_local_key().encode("ascii")
            except ClientError:
                response = PlainTextResponse("Start the local REST service first.", status_code=503)
                return await response(scope, receive, send)
            if len(keys) != 1 or not secrets.compare_digest(keys[0].encode("latin1"), expected):
                response = PlainTextResponse("Supply the local X-API-Key header.", status_code=401)
                return await response(scope, receive, send)
        return await app(scope, receive, send)

    return authenticated


def main():
    parser = argparse.ArgumentParser(description="Run Mixamo Local MCP for LLMs")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--port", type=int, default=8766, help="Loopback MCP port for Streamable HTTP (default 8766)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be from 1 to 65535")
    with LocalClient() as client:
        server = create_server(client)
        if args.transport == "stdio":
            server.run()
        else:
            uvicorn.run(create_http_app(server, args.port), host="127.0.0.1", port=args.port,
                        proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
