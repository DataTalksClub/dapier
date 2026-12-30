import io
import json
import sys
from urllib.error import HTTPError, URLError
import pytest
from plugins.typefully import plugin
from src.dapier.connections import credentials
from dapier_cli.commands.credentials import credentials_set
from dapier_cli import api


def test_save_is_write_only_and_rejects_bad_keys(monkeypatch):
    saved = []
    monkeypatch.setattr(credentials, "put_credential", lambda *args, **kwargs: saved.append((args, kwargs)))
    key = "test-key-" + "x" * 40
    status, body = credentials.api_save_credential("typefully", {"api_key": key})
    assert status == 200 and body == {"provider": "typefully", "configured": True}
    assert saved[0][0] == ("typefully", {"api_key": key})
    for invalid in [None, {}, "short", "x" * 25 + "\nheader: injected", "x" * 2049]:
        assert credentials.api_save_credential("typefully", {"api_key": invalid})[0] == 400
    assert len(saved) == 1


def test_cli_uses_shared_api_without_printing_secret(monkeypatch, capsys):
    key = "test-key-" + "z" * 40
    monkeypatch.setattr(sys, "stdin", io.StringIO(key))
    calls = []
    monkeypatch.setattr(api, "call", lambda *args, **kwargs: calls.append(args) or {"provider": "typefully"})
    assert credentials_set("https://example.test", "typefully", "-") == 0
    assert calls[0][1:] == ("PUT", "/api/agent/credentials/typefully", {"api_key": key})
    assert key not in capsys.readouterr().out


def test_request_scopes_bearer_to_fixed_provider(monkeypatch):
    monkeypatch.setattr(credentials, "get_credential", lambda _: {"api_key": "secret"})
    calls = []
    def transport(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return 200, b'{"id": 7}'
    assert plugin.request("/me", transport=transport) == {"id": 7}
    assert calls[0][0:2] == ("GET", "https://api.typefully.com/v2/me")
    assert calls[0][2]["headers"]["authorization"] == "Bearer secret"


@pytest.mark.parametrize("status, phrase", [(400, "Bad Request"), (401, "Unauthorized"), (422, "Unprocessable Entity"), (429, "Too Many Requests"), (503, "Service Unavailable")])
def test_request_reports_http_rejection_without_echoing_private_response(monkeypatch, status, phrase):
    monkeypatch.setattr(credentials, "get_credential", lambda _: {"api_key": "private-key"})

    def reject(request, timeout):
        raise HTTPError(
            "https://api.typefully.com/v2/private-url", status, "private exception reason",
            {"Authorization": "Bearer private-key", "X-Private": "private-header"},
            io.BytesIO(b'{"error":"private-draft-content private-key"}'),
        )

    monkeypatch.setattr(plugin.base.urllib.request, "urlopen", reject)
    with pytest.raises(ValueError) as caught:
        plugin.request("/social-sets/7/drafts/9", method="PATCH", body={"text": "private-draft-content"})
    expected = {f"Typefully returned HTTP {status} ({phrase})"}
    if status == 422:
        # Python 3.13+ uses the updated standard phrase for this status.
        expected.add("Typefully returned HTTP 422 (Unprocessable Content)")
    assert str(caught.value) in expected


def test_request_keeps_network_failures_private_and_handles_returned_http_status(monkeypatch):
    monkeypatch.setattr(credentials, "get_credential", lambda _: {"api_key": "private-key"})

    def unavailable(*args, **kwargs):
        raise URLError("private-key private network reason")

    with pytest.raises(ValueError, match="^Typefully is unreachable$"):
        plugin.request("/me", transport=unavailable)
    with pytest.raises(ValueError, match=r"^Typefully returned HTTP 403 \(Forbidden\)$"):
        plugin.request("/me", transport=lambda *args, **kwargs: (403, b"private-key"))


def test_discovery_paginates_without_trusting_next_url(monkeypatch):
    seen = []
    def request(path, connection):
        seen.append(path)
        return {"results": [{"id": len(seen), "name": "Brand"}], "next": "https://evil.test" if len(seen) == 1 else None}
    monkeypatch.setattr(plugin, "request", request)
    assert [i["id"] for i in plugin.social_sets({}, {})] == ["1", "2"]
    assert seen == ["/social-sets?limit=50&offset=0", "/social-sets?limit=50&offset=50"]


def test_health_never_echoes_transport_secrets(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("credential-value")
    monkeypatch.setattr(plugin, "request", fail)
    assert plugin.health({})["ok"] is False
    assert "credential-value" not in str(plugin.health({}))


def test_discovery_and_console_share_registered_provider():
    from src.dapier.api.discovery import _pseudo_connection
    assert _pseudo_connection("typefully")["provider"] == "typefully"


def test_list_drafts_maps_items_and_defaults_social_set(monkeypatch):
    seen = []
    def request(path, connection, **kwargs):
        seen.append(path)
        return {"results": [{"id": 9, "preview": "Hello", "status": "draft"}], "next": None}
    monkeypatch.setattr(plugin, "request", request)
    items = plugin.list_drafts({}, {})
    assert items[0]["id"] == "9" and items[0]["name"] == "Hello"
    assert "/social-sets/182343/drafts?" in seen[0]


def test_create_unscheduled_rejects_publish(monkeypatch):
    monkeypatch.setattr(plugin, "request", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    try:
        plugin.create_unscheduled_draft({}, {"body": {"platforms": {"x": {"enabled": True, "posts": [{"text": "hi"}]}}, "publish_at": "now"}})
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "publish_at" in str(exc)


def test_create_unscheduled_posts(monkeypatch):
    calls = []
    def request(path, connection, **kwargs):
        calls.append((path, kwargs))
        return {"id": 1, "status": "draft"}
    monkeypatch.setattr(plugin, "request", request)
    body = {"platforms": {"x": {"enabled": True, "posts": [{"text": "hi"}]}}}
    assert plugin.create_unscheduled_draft({}, {"body": body})["id"] == 1
    assert calls[0][0] == "/social-sets/182343/drafts"
    assert calls[0][1]["method"] == "POST"


PLATFORMS = {"x": {"enabled": True, "posts": [{"text": "hi"}]}}


def test_create_scheduled_requires_exactly_one_schedule_field(monkeypatch):
    monkeypatch.setattr(plugin, "request", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    with pytest.raises(ValueError):
        plugin.create_scheduled_draft({}, {"body": {"platforms": PLATFORMS}})
    with pytest.raises(ValueError) as exc:
        plugin.create_scheduled_draft({}, {"body": {"platforms": PLATFORMS,
            "publish_at": "2030-01-01T10:00:00+00:00", "plan_at": "2030-01-02T10:00:00+00:00"}})
    assert "mutually exclusive" in str(exc.value)


def test_create_scheduled_validates_values(monkeypatch):
    monkeypatch.setattr(plugin, "request", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    for bad in ["now", "", "tomorrow", "2030-01-01T10:00:00"]:
        with pytest.raises(ValueError):
            plugin.create_scheduled_draft({}, {"body": {"platforms": PLATFORMS, "plan_at": bad}})
    with pytest.raises(ValueError):
        plugin.create_scheduled_draft({}, {"body": {"platforms": PLATFORMS, "publish_at": "2030-01-01T10:00:00"}})


def test_create_scheduled_posts_with_schedule(monkeypatch):
    calls = []
    def request(path, connection, **kwargs):
        calls.append((path, kwargs))
        return {"id": 3, "status": "scheduled"}
    monkeypatch.setattr(plugin, "request", request)
    body = {"platforms": PLATFORMS, "publish_at": "2030-01-01T10:00:00+00:00"}
    assert plugin.create_scheduled_draft({}, {"body": body})["status"] == "scheduled"
    assert calls[0][0] == "/social-sets/182343/drafts"
    assert calls[0][1]["method"] == "POST"
    assert calls[0][1]["body"]["publish_at"] == "2030-01-01T10:00:00+00:00"


def test_patch_draft_uses_patch_and_rejects_both_schedule_fields(monkeypatch):
    calls = []
    def request(path, connection, **kwargs):
        calls.append((path, kwargs))
        return {"id": 9, "status": "draft"}
    monkeypatch.setattr(plugin, "request", request)
    body = {"platforms": PLATFORMS, "publish_at": "next-free-slot"}
    assert plugin.patch_draft({}, {"draft_id": 9, "body": body})["id"] == 9
    assert calls[0][0] == "/social-sets/182343/drafts/9"
    assert calls[0][1]["method"] == "PATCH"
    with pytest.raises(ValueError):
        plugin.patch_draft({}, {"draft_id": 9, "body": {"publish_at": "now", "plan_at": "now"}})
    with pytest.raises(ValueError):
        plugin.patch_draft({}, {"draft_id": 9, "body": {}})
    with pytest.raises(ValueError):
        plugin.patch_draft({}, {"draft_id": "x", "body": body})


def _upload_stubs(monkeypatch, statuses, put_status=200):
    seen = []
    polls = []
    def request(path, connection, **kwargs):
        seen.append(path)
        if path.endswith("/media/upload"):
            return {"media_id": "mid-1", "upload_url": "https://signed.example.test/put?sig=SECRET"}
        polls.append(path)
        return {"media_id": "mid-1", "status": statuses[min(len(polls) - 1, len(statuses) - 1)]}
    puts = []
    monkeypatch.setattr(plugin, "request", request)
    monkeypatch.setattr(plugin, "_raw_put", lambda url, content: puts.append((url, content)) or put_status)
    return seen, puts


def test_upload_media_full_flow(monkeypatch):
    seen, puts = _upload_stubs(monkeypatch, ["processing", "ready"])
    result = plugin.upload_media({}, {"file_name": "pic.png", "content": b"\x89PNG-data",
                                       "alt_text": "a plot"}, sleep=lambda s: None)
    assert result == {"media_id": "mid-1", "file_name": "pic.png", "status": "ready"}
    assert seen[0] == "/social-sets/182343/media/upload"
    assert puts[0] == ("https://signed.example.test/put?sig=SECRET", b"\x89PNG-data")
    assert "SECRET" not in str(result)


def test_upload_media_reports_failed_with_reason(monkeypatch):
    _upload_stubs(monkeypatch, ["failed"])
    monkeypatch.setattr(plugin, "request", lambda path, connection, **k:
        {"media_id": "mid-1", "upload_url": "https://signed.example.test/u"}
        if path.endswith("/media/upload")
        else {"media_id": "mid-1", "status": "failed", "error_reason": "bad pixels"})
    result = plugin.upload_media({}, {"file_name": "a.jpg", "content": b"bytes"}, sleep=lambda s: None)
    assert result["status"] == "failed" and result["error_reason"] == "bad pixels"


def test_upload_media_rejects_bad_inputs(monkeypatch):
    monkeypatch.setattr(plugin, "request", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    monkeypatch.setattr(plugin, "_raw_put", lambda *a: (_ for _ in ()).throw(AssertionError("no put")))
    for params in [{"file_name": "pic.exe", "content": b"x"},
                   {"file_name": "noext", "content": b"x"},
                   {"file_name": "pic.png", "content": b""},
                   {"file_name": "pic.png", "content": "not-bytes"},
                   {"file_name": "../pic.png", "content": b"x"}]:
        with pytest.raises(ValueError):
            plugin.upload_media({}, params, sleep=lambda s: None)


def test_upload_media_put_failure_stays_generic(monkeypatch):
    def request(path, connection, **kwargs):
        if path.endswith("/media/upload"):
            return {"media_id": "mid-1", "upload_url": "https://signed.example.test/u?sig=TOPSECRET"}
        return {"status": "ready"}
    monkeypatch.setattr(plugin, "request", request)
    def fail(url, content):
        raise ValueError("media upload failed")
    monkeypatch.setattr(plugin, "_raw_put", fail)
    with pytest.raises(ValueError) as exc:
        plugin.upload_media({}, {"file_name": "pic.png", "content": b"x"}, sleep=lambda s: None)
    assert "TOPSECRET" not in str(exc.value) and "signed.example.test" not in str(exc.value)


def test_raw_put_sends_no_credential_headers(monkeypatch):
    """Regression: urllib Request(data=...) re-adds Content-Type on send.

    _raw_put must use http.client with only Content-Length so the Typefully
    S3 signature (calculated without Content-Type) still matches.
    """
    captured = {}

    class FakeResponse:
        status = 200
        def read(self):
            return b""

    class FakeConn:
        def __init__(self, host, port=None, timeout=60):
            captured["host"] = host
            captured["port"] = port
            captured["timeout"] = timeout
        def request(self, method, path, body=None, headers=None):
            captured["method"] = method
            captured["path"] = path
            captured["body"] = body
            captured["headers"] = dict(headers or {})
        def getresponse(self):
            return FakeResponse()
        def close(self):
            captured["closed"] = True

    import http.client as http_client_mod
    monkeypatch.setattr(http_client_mod, "HTTPSConnection", FakeConn)
    assert plugin._raw_put("https://signed.example.test/upload?sig=TOPSECRET", b"bytes") == 200
    assert captured["method"] == "PUT" and captured["body"] == b"bytes"
    assert captured["path"].startswith("/upload?")
    assert "TOPSECRET" in captured["path"]  # query preserved
    assert captured["headers"] == {"Content-Length": "5"}
    assert "Content-Type" not in captured["headers"]
    assert "Authorization" not in captured["headers"]
    assert captured.get("closed") is True



def test_media_status_validates_id(monkeypatch):
    monkeypatch.setattr(plugin, "request", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    with pytest.raises(ValueError):
        plugin.media_status({}, {"media_id": "../../etc"})
    calls = []
    monkeypatch.setattr(plugin, "request", lambda p, c, **k: calls.append(p) or {"status": "ready"})
    assert plugin.media_status({}, {"media_id": "550e8400-e29b-41d4-a716-446655440000"})["status"] == "ready"
    assert calls[0] == "/social-sets/182343/media/550e8400-e29b-41d4-a716-446655440000"


def test_new_paths_never_echo_credential(monkeypatch):
    secret = "Bearer-" + "k" * 48
    monkeypatch.setattr(credentials, "get_credential", lambda _: {"api_key": secret})
    def fail(*args, **kwargs):
        raise RuntimeError("boom-" + secret)
    monkeypatch.setattr(plugin.base, "_default_transport", fail)
    for call in [lambda: plugin.upload_media({}, {"file_name": "a.png", "content": b"x"}),
                 lambda: plugin.media_status({}, {"media_id": "m-1"}),
                 lambda: plugin.patch_draft({}, {"draft_id": 1, "body": {"publish_at": "now"}}),
                 lambda: plugin.create_scheduled_draft(
                     {}, {"body": {"platforms": PLATFORMS, "publish_at": "now"}})]:
        try:
            call()
            assert False, "expected ValueError"
        except ValueError as exc:
            assert secret not in str(exc)


def _agent_event(method, path, body=None, query=None):
    return {"requestContext": {"http": {"method": method, "path": path}},
            "queryStringParameters": query, "body": body}


def _operator(monkeypatch):
    from src.dapier.api import agent as agent_api
    monkeypatch.setattr(agent_api, "require_operator", lambda event, action: ("tester", None))
    monkeypatch.setattr(agent_api, "audit", type("A", (), {"emit": staticmethod(lambda *a, **k: None)}))


@pytest.mark.parametrize("provider_status, expected_status", [
    (400, 400), (404, 404), (409, 409), (422, 422), (429, 429),
    (401, 502), (403, 502), (503, 502),
])
@pytest.mark.parametrize("method, resource, body", [
    ("GET", "drafts/5", None),
    ("GET", "media/m-9", None),
    ("POST", "drafts", json.dumps({"platforms": PLATFORMS})),
    ("PATCH", "drafts/5", json.dumps({"platforms": PLATFORMS})),
])
def test_agent_distinguishes_caller_errors_from_provider_failures(
    monkeypatch, provider_status, expected_status, method, resource, body,
):
    from src.dapier.api.agent import typefully as agent_typefully

    _operator(monkeypatch)
    monkeypatch.setattr(credentials, "get_credential", lambda _: {"api_key": "private-key"})

    def reject(request, timeout):
        raise HTTPError(request.full_url, provider_status, "private reason", {},
                        io.BytesIO(b"private provider response"))

    monkeypatch.setattr(plugin.base.urllib.request, "urlopen", reject)
    path = f"/api/agent/typefully/social-sets/182343/{resource}"
    response = agent_typefully.route_typefully(_agent_event(method, path, body), method, path)
    assert response["statusCode"] == expected_status
    assert json.loads(response["body"])["error"].startswith(f"Typefully returned HTTP {provider_status}")
    assert "private" not in response["body"]


def test_agent_routes_cover_media_and_patch(monkeypatch):
    from src.dapier.api.agent import typefully as agent_typefully
    _operator(monkeypatch)
    calls = []
    def upload(connection, params):
        calls.append(("upload", params))
        return {"media_id": "m-9", "file_name": "a.png", "status": "ready",
                "upload_url": "https://signed.example.test/u?sig=HIDDEN"}
    import base64 as _b64
    monkeypatch.setattr(agent_typefully._plugin(), "upload_media", upload)
    event = _agent_event("POST", "/api/agent/typefully/social-sets/182343/media",
                         json.dumps({"file_name": "a.png",
                                     "content_base64": _b64.b64encode(b"img").decode()}))
    response = agent_typefully.route_typefully(event, "POST", "/api/agent/typefully/social-sets/182343/media")
    assert response["statusCode"] == 201
    payload = json.loads(response["body"])
    assert payload["media_id"] == "m-9" and payload["status"] == "ready"
    assert "upload_url" not in payload and "HIDDEN" not in response["body"]
    assert calls[0][1]["content"] == b"img"

    monkeypatch.setattr(agent_typefully._plugin(), "media_status", lambda c, p: {"status": "processing"})
    event = _agent_event("GET", "/api/agent/typefully/social-sets/182343/media/m-9")
    response = agent_typefully.route_typefully(
        event, "GET", "/api/agent/typefully/social-sets/182343/media/m-9")
    assert response["statusCode"] == 200

    patched = []
    monkeypatch.setattr(agent_typefully._plugin(), "patch_draft",
                        lambda c, p: patched.append(p) or {"id": 5})
    event = _agent_event("PATCH", "/api/agent/typefully/social-sets/182343/drafts/5",
                         json.dumps({"publish_at": "now"}))
    response = agent_typefully.route_typefully(
        event, "PATCH", "/api/agent/typefully/social-sets/182343/drafts/5")
    assert response["statusCode"] == 200 and patched[0]["draft_id"] == "5"

    scheduled = []
    monkeypatch.setattr(agent_typefully._plugin(), "create_scheduled_draft",
                        lambda c, p: scheduled.append(p) or {"id": 6})
    monkeypatch.setattr(agent_typefully._plugin(), "create_unscheduled_draft",
                        lambda c, p: (_ for _ in ()).throw(AssertionError("wrong path")))
    event = _agent_event("POST", "/api/agent/typefully/social-sets/182343/drafts",
                         json.dumps({"platforms": PLATFORMS, "publish_at": "now"}),
                         query={"allow_schedule": "true"})
    response = agent_typefully.route_typefully(
        event, "POST", "/api/agent/typefully/social-sets/182343/drafts")
    assert response["statusCode"] == 201 and scheduled


def test_agent_upload_rejects_bad_base64(monkeypatch):
    from src.dapier.api.agent import typefully as agent_typefully
    _operator(monkeypatch)
    event = _agent_event("POST", "/api/agent/typefully/social-sets/182343/media",
                         json.dumps({"file_name": "a.png", "content_base64": "!!!"}))
    response = agent_typefully.route_typefully(
        event, "POST", "/api/agent/typefully/social-sets/182343/media")
    assert response["statusCode"] == 400


@pytest.mark.parametrize(("image_format", "file_name", "override", "expected_name"), [
    ("WEBP", "pic.png", "override.webp", "override.png"),  # The source suffix is misleading.
    ("BMP", "pic.bmp", None, "pic.png"),
    ("TIFF", "pic.tiff", None, "pic.png"),
    ("PNG", "pic.png", None, "pic.png"),
    ("JPEG", "pic.jpg", None, "pic.jpg"),
    ("GIF", "pic.gif", None, "pic.gif"),
])
def test_cli_upload_media_prepares_image_and_prints_ids_only(
        monkeypatch, capsys, tmp_path, image_format, file_name, override, expected_name):
    from dapier_cli.commands import typefully as cli_typefully
    from PIL import Image

    mode = "RGBA" if image_format == "WEBP" else "RGB"
    color = (42, 84, 126, 128) if mode == "RGBA" else (42, 84, 126)
    target = tmp_path / file_name
    with Image.new(mode, (8, 8), color) as image:
        image.save(target, format=image_format, lossless=True)
    original = target.read_bytes()
    calls = []
    puts = []

    def fake_call(api_url, method, path, body=None, debug=False):
        calls.append((method, path, body))
        if method == "POST":
            assert body["file_name"] == expected_name
            return {"media_id": "m-1", "file_name": expected_name,
                    "upload_url": "https://signed.example.test/u?sig=HIDDEN"}
        return {"media_id": "m-1", "status": "ready", "mime_type": "image/png"}

    def fake_put(url, file_path, size, debug=False):
        puts.append((url, file_path, file_path.read_bytes(), size))
        return 200

    monkeypatch.setattr(cli_typefully.api, "call", fake_call)
    monkeypatch.setattr(cli_typefully, "_put_presigned_file", fake_put)
    assert cli_typefully.typefully_upload_media(
        "https://api.test", str(target), file_name=override, sleep=lambda _: None) == 0
    assert json.loads(capsys.readouterr().out) == {"media_id": "m-1", "status": "ready"}
    assert calls[0][0] == "POST" and calls[0][1].endswith("/social-sets/182343/media/upload")
    [(url, uploaded_path, uploaded, size)] = puts
    assert url == "https://signed.example.test/u?sig=HIDDEN"
    assert calls[0][2] == {"file_name": expected_name, "size_bytes": len(uploaded)}
    assert size == len(uploaded)
    assert target.read_bytes() == original
    if image_format not in ("PNG", "JPEG", "GIF"):
        assert not uploaded_path.exists()
        with Image.open(io.BytesIO(uploaded)) as image:
            assert image.format == "PNG"
            assert image.size == (8, 8)
            assert image.getpixel((0, 0)) == color
    else:
        assert uploaded_path == target
        assert uploaded == original
    assert calls[1][0] == "GET" and calls[1][1].endswith("/social-sets/182343/media/m-1")


def test_request_media_upload_and_agent_route(monkeypatch):
    from src.dapier.api.agent import typefully as agent_typefully
    _operator(monkeypatch)
    monkeypatch.setattr(plugin, "request", lambda path, connection, method="GET", body=None:
        {"media_id": "m-77", "upload_url": "https://signed.example.test/put?sig=ABC"})
    res = plugin.request_media_upload({}, {"file_name": "clip.mp4", "size_bytes": 7 * 1024 * 1024})
    assert res == {"media_id": "m-77", "file_name": "clip.mp4",
                   "upload_url": "https://signed.example.test/put?sig=ABC"}
    with pytest.raises(ValueError):
        plugin.request_media_upload({}, {"file_name": "clip.mp4", "size_bytes": plugin.MAX_MEDIA_BYTES + 1})

    event = _agent_event("POST", "/api/agent/typefully/social-sets/182343/media/upload",
                         json.dumps({"file_name": "clip.mp4", "size_bytes": 7 * 1024 * 1024}))
    response = agent_typefully.route_typefully(
        event, "POST", "/api/agent/typefully/social-sets/182343/media/upload")
    assert response["statusCode"] == 201
    payload = json.loads(response["body"])
    assert payload["media_id"] == "m-77"
    assert payload["upload_url"] == "https://signed.example.test/put?sig=ABC"


@pytest.mark.parametrize("bypass_proxy", [False, True])
def test_cli_upload_media_large_file_direct_put(monkeypatch, capsys, tmp_path, bypass_proxy):
    """Files > 6 MB stream directly to the presigned URL without passing bytes through Dapier API."""
    from dapier_cli.commands import typefully as cli_typefully
    large_size = 7 * 1024 * 1024  # 7 MB (> 6 MB API Gateway limit)
    target = tmp_path / "clip.mp4"
    with target.open("wb") as handle:
        handle.seek(large_size - 1)
        handle.write(b"\x00")

    api_calls = []
    statuses = iter([{"status": "processing"}, {"status": "ready"}])
    def fake_call(api_url, method, path, body=None, debug=False):
        api_calls.append((method, path, body))
        if method == "POST":
            assert body == {"file_name": "clip.mp4", "size_bytes": large_size}
            assert len(json.dumps(body)) < 256
            return {"media_id": "m-big", "file_name": "clip.mp4",
                    "upload_url": "https://s3.example.test/presigned?X-Amz-Signature=SECRET"}
        return next(statuses)

    from email.message import Message
    import http.client
    import urllib.request

    captured = {}
    class FakeResponse:
        status = 200
        code = 200
        msg = "OK"
        def info(self):
            return Message()

        def __enter__(self):
            return self
        def __exit__(self, *exc):
            captured["closed"] = True

    def fake_open(handler, connection_factory, request, **kwargs):
        assert connection_factory is http.client.HTTPSConnection
        assert connection_factory._http_vsn_str == "HTTP/1.1"
        assert not request.has_header("Content-type")
        captured["host"] = request.host
        captured["tunnel_host"] = request._tunnel_host
        captured["method"] = request.get_method()
        captured["path"] = request.selector
        captured["length"] = request.get_header("Content-length")
        captured["streamed_len"] = len(request.data.read())
        return FakeResponse()

    monkeypatch.setenv("https_proxy", "http://proxy.example.test:8080")
    monkeypatch.setenv("no_proxy", "s3.example.test" if bypass_proxy else "localhost")
    monkeypatch.setattr(cli_typefully.api, "call", fake_call)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "do_open", fake_open)

    assert cli_typefully.typefully_upload_media("https://api.test", str(target), sleep=lambda _: None) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"media_id": "m-big", "status": "ready"}
    assert "SECRET" not in json.dumps(out)
    assert captured["method"] == "PUT"
    assert captured["host"] == ("s3.example.test" if bypass_proxy else "proxy.example.test:8080")
    assert captured["tunnel_host"] == (None if bypass_proxy else "s3.example.test")
    assert captured["path"] == "/presigned?X-Amz-Signature=SECRET"
    assert captured["length"] == str(large_size)
    assert captured["streamed_len"] == large_size
    assert captured["closed"] is True
    assert len(api_calls) == 3  # 1 POST /media/upload + 2 GET /media/{id}


def test_cli_upload_media_rejects_oversized_file(monkeypatch, capsys, tmp_path):
    from dapier_cli.commands import typefully as cli_typefully
    oversized = tmp_path / "huge.mp4"
    with oversized.open("wb") as handle:
        handle.seek(cli_typefully.MAX_MEDIA_BYTES)
        handle.write(b"\x00")
    monkeypatch.setattr(cli_typefully.api, "call", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must reject before HTTP")))
    assert cli_typefully.typefully_upload_media("https://api.test", str(oversized)) == 2
    assert "100 MB" in capsys.readouterr().err


def test_cli_upload_media_help_mentions_max_size(capsys):
    import argparse
    from dapier_cli.cli import typefully as cli_typefully_parser
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="noun")
    cli_typefully_parser.register(sub)
    with pytest.raises(SystemExit):
        parser.parse_args(["typefully", "upload-media", "--help"])
    help_text = capsys.readouterr().out
    assert "100 MB" in help_text


def test_cli_create_draft_schedule_opt_in(monkeypatch, capsys, tmp_path):
    from dapier_cli.commands import typefully as cli_typefully
    draft = tmp_path / "draft.json"
    draft.write_text(json.dumps({"platforms": PLATFORMS, "publish_at": "now"}), encoding="utf-8")
    monkeypatch.setattr(cli_typefully.api, "call", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must reject before HTTP")))
    assert cli_typefully.typefully_create_draft("https://api.test", str(draft)) == 2
    assert "allow-schedule" in capsys.readouterr().err
    calls = []
    monkeypatch.setattr(cli_typefully.api, "call",
                        lambda *a, **k: calls.append((a[1], a[2])) or {"id": 1})
    assert cli_typefully.typefully_create_draft(
        "https://api.test", str(draft), allow_schedule=True) == 0
    assert calls[0][1].endswith("/drafts?allow_schedule=true")


def test_cli_patch_draft_and_media_status(monkeypatch, capsys, tmp_path):
    from dapier_cli.commands import typefully as cli_typefully
    patch = tmp_path / "patch.json"
    patch.write_text(json.dumps({"publish_at": "now"}), encoding="utf-8")
    calls = []
    monkeypatch.setattr(cli_typefully.api, "call",
                        lambda *a, **k: calls.append((a[1], a[2], k.get("body"))) or {"id": 5})
    assert cli_typefully.typefully_patch_draft("https://api.test", 5, str(patch)) == 0
    assert calls[0][0] == "PATCH" and calls[0][1].endswith("/drafts/5")
    assert calls[0][2] == {"publish_at": "now"}
    assert cli_typefully.typefully_media_status("https://api.test", "m-1") == 0
    assert calls[1][0] == "GET" and calls[1][1].endswith("/media/m-1")
