import json

import httpx
import pytest

from mixamo_local.upstream import FBX_MAGIC, MixamoClient, UpstreamError


SIGNED = "https://downloads.example.cloudfront.net/assets/character.fbx?sig=mock"
MOTION = {
    "id": "walk", "name": "Walk", "type": "Motion",
    "details": {"duration": 2, "default_frame_length": 60, "loopable": True,
                "supports_inplace": True,
                "gms_hash": {"model-id": 123, "mirror": False, "inplace": False,
                             "arm-space": 0.2, "trim": [0, 100],
                             "params": [["Stride [short/long]", 0.5], ["Overdrive", 0]]}},
}


def test_search_and_exact_character_across_pages():
    def handler(request):
        assert request.url.params["type"] == "Character"
        page = int(request.url.params["page"])
        return httpx.Response(200, json={
            "results": [{"type": "Character", "id": str(page), "name": "Same Name",
                         "thumbnail": "test-image"}],
            "pagination": {"num_pages": 2, "page": page},
        })

    with MixamoClient(transport=httpx.MockTransport(handler)) as client:
        assert client.character("2")["id"] == "2"
        assert client.search("character", "search text")["results"][0]["preview_url"] == "test-image"
        with pytest.raises(UpstreamError, match="catalog"):
            client.character("3")
        with pytest.raises(UpstreamError, match="ID"):
            client.character("../escape")


def test_character_scoped_controls_and_export_wire_format():
    submitted = []

    def handler(request):
        assert request.headers["Authorization"] == "Bearer example"
        if request.method == "GET":
            assert request.url.params["character_id"] == "hero"
            return httpx.Response(200, json=MOTION)
        submitted.append(json.loads(request.content))
        return httpx.Response(200, json={"uuid": "assigned-monitor"})

    with MixamoClient("example", transport=httpx.MockTransport(handler)) as client:
        settings = client.settings("walk", "hero")
        assert settings["scope"] == "character"
        assert settings["controls"]["stride"]["default"] == 75
        assert settings["controls"]["arm_space"]["default"] == 60
        assert settings["controls"]["trim"]["min"] == -50
        assert settings["controls"]["trim"]["max"] == 150
        assert client.start_export("hero", "walk", {"overdrive": 25, "arm_space": 75,
                                   "trim": [-5, 95], "in_place": True},
                                   skin=False, fps=24) == {"uuid": "assigned-monitor"}
    assert submitted == [{"character_id": "hero", "type": "Motion", "product_name": "Walk",
                          "preferences": {"format": "fbx7_2019", "skin": "false", "fps": "24", "reducekf": "0"},
                          "gms_hash": [{"model-id": 123, "params": "0.5,-0.5", "overdrive": 0,
                                        "arm-space": 0.5, "trim": [-5, 95], "inplace": True, "mirror": False}]}]


def test_controls_without_character_and_capability_checks():
    product = {**MOTION, "details": {**MOTION["details"], "loopable": False, "supports_inplace": False}}

    def handler(request):
        assert "character_id" not in request.url.params
        return httpx.Response(200, json=product)

    with MixamoClient(transport=httpx.MockTransport(handler)) as client:
        schema = client.settings("walk")
        assert schema["scope"] == "motion"
        assert "in_place" not in schema["controls"]
        for bad_settings in [{"in_place": True}, {"trim": [0, 0]}, {"trim": [-1, 90]},
                             {"trim": [0, 100.5]}, {"mirror": 0}, {"overdrive": float("nan")},
                             {"overdrive": 101}, {"overdrive": False}]:
            with pytest.raises(UpstreamError) as exc:
                client.validate_settings("walk", None, bad_settings)
            assert exc.value.code == "invalid_settings"


def test_static_export_and_monitor_identity():
    def handler(request):
        if request.method == "POST":
            payload = json.loads(request.content)
            assert payload["gms_hash"] is None
            assert payload["type"] == "Character"
            assert payload["preferences"] == {"format": "fbx7_2019", "mesh": "t-pose"}
            assert payload["product_name"] == "My custom character"
            return httpx.Response(200, json={"uuid": "tracked"})
        assert request.url.path.endswith("/characters/tracked/monitor")
        return httpx.Response(200, json={"status": "completed", "job_result": SIGNED, "job_id": "j"})

    with MixamoClient("example", transport=httpx.MockTransport(handler)) as client:
        key = client.start_export("hero", None, {}, character_name="My custom character")
        result = client.monitor(key["uuid"])
        assert result["url"] == SIGNED and result["job_id"] == "j"
        assert result["character_id"] is None and result["motion_id"] is None


@pytest.mark.parametrize(("answer", "code", "ambiguous"), [
    (httpx.Response(401), "auth_required", False),
    (httpx.Response(429, headers={"Retry-After": "8"}), "rate_limited", False),
    (httpx.Response(502), "export_uncertain", True),
    (httpx.Response(201, json={"accepted": True}), "export_uncertain", True),
    (httpx.Response(200, text="HTML"), "export_uncertain", True),
])
def test_export_failures_never_repeat_a_post(answer, code, ambiguous):
    calls = []

    def handler(request):
        calls.append(request)
        return answer

    with MixamoClient("example", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UpstreamError) as error:
            client.start_export("hero", None, {})
    assert len(calls) == 1
    assert error.value.code == code and error.value.ambiguous == ambiguous
    if code == "rate_limited":
        assert error.value.retry_after == 8


def test_session_uses_authenticated_endpoint():
    def handler(request):
        assert request.url.path.endswith("/characters/primary")
        return httpx.Response(200, json={"primary_character_id": "custom", "primary_character_name": "Hero"})

    with MixamoClient("example", transport=httpx.MockTransport(handler)) as client:
        assert client.session()["primary_character"]["name"] == "Hero"


def test_interrupted_submit_is_ambiguous():
    def handler(request):
        raise httpx.ReadTimeout("response unavailable", request=request)

    with MixamoClient("example", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UpstreamError) as exc:
            client.start_export("hero", None, {})
        assert exc.value.ambiguous


def test_download_isolated_and_validates_redirects(tmp_path):
    path = tmp_path / "signed.fbx.part"
    payload = FBX_MAGIC + bytes(128)

    def handler(request):
        if request.url.host == "www.mixamo.com":
            return httpx.Response(200, headers={"Set-Cookie": "firstparty=abc; Path=/"}, json={"primary_character_id": None})
        assert "authorization" not in request.headers and "x-api-key" not in request.headers
        assert "cookie" not in request.headers
        if request.url.path.startswith("/assets/"):
            return httpx.Response(302, headers={"Location": "https://bucket.s3.us-east-1.amazonaws.com/final.fbx"})
        return httpx.Response(200, content=payload)

    with MixamoClient("example", transport=httpx.MockTransport(handler)) as client:
        client.session()
        client.download(SIGNED, path)
        assert path.read_bytes() == payload


@pytest.mark.parametrize(("answer", "code"), [
    (httpx.Response(302, headers={"Location": "http://127.0.0.1/private"}), "download_invalid"),
    (httpx.Response(403), "download_expired"),
    (httpx.Response(200, content=b"<html>Login to download</html>"), "download_invalid"),
    (httpx.Response(200, content=FBX_MAGIC + bytes(10), headers={"Content-Length": "1000"}), "download_incomplete"),
])
def test_bad_download_is_never_retained(tmp_path, answer, code):
    path = tmp_path / "partial"
    with MixamoClient("example", transport=httpx.MockTransport(lambda _: answer)) as client:
        with pytest.raises(UpstreamError) as error:
            client.download(SIGNED, path)
        assert error.value.code == code and not path.exists()
