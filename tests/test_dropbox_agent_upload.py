"""Dropbox agent upload/download, routes, console parity, and the CLI.

Covers the upload gap: a local file reaches a Dropbox path through the
operator API (`dapier dropbox upload`), the token never leaves the server,
and the console's Dropbox tools dialog drives the same endpoint.
"""

import base64
import json

import pytest

from src.dapier.api import agent
from src.dapier.api.admin import dispatch
from src.dapier.api.agent import dropbox as dropbox_api
from src.dapier.api.agent import dropbox_ops

CONNECTION = {
    "connection_id": "dropbox",
    "provider": "dropbox",
    "status": "connected",
}


@pytest.fixture
def dropbox_world(monkeypatch):
    from src.dapier.api import discovery as api_discovery

    monkeypatch.setattr(api_discovery, "_load",
                        lambda cid, table: (dict(CONNECTION, connection_id=cid), None))
    monkeypatch.setattr(dropbox_ops.tokens, "get_access_token",
                        lambda connection, **kwargs: ("token-dropbox", {}))
    return CONNECTION


@pytest.fixture
def dropbox_transport(monkeypatch):
    calls = []

    def transport(method, url, *, headers, body, timeout=15):
        calls.append({"method": method, "url": url, "headers": headers,
                      "body": body})
        return 200, json.dumps({
            "id": "id:abc", "name": "invoice.pdf",
            "path_display": "/_dtc_paperwork/invoices/invoice.pdf",
            "size": len(body)}).encode()

    monkeypatch.setattr(dropbox_ops.provider, "_default_transport", transport)
    transport.calls = calls
    return transport


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def test_upload_sends_bytes_with_dropbox_api_arg(dropbox_world, dropbox_transport):
    payload = dropbox_ops.upload(
        "dropbox", "", _b64(b"%PDF-bytes"),
        folder="/_dtc_paperwork/invoices", filename="invoice.pdf")
    assert payload == {
        "connection_id": "dropbox",
        "path": "/_dtc_paperwork/invoices/invoice.pdf",
        "name": "invoice.pdf",
        "size": 10,
        "id": "id:abc",
    }
    call = dropbox_transport.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == dropbox_ops.DROPBOX_UPLOAD_URL
    assert call["headers"]["authorization"] == "Bearer token-dropbox"
    assert "token-dropbox" not in json.dumps(call["headers"]["dropbox-api-arg"])
    arg = json.loads(call["headers"]["dropbox-api-arg"])
    assert arg["path"] == "/_dtc_paperwork/invoices/invoice.pdf"
    assert arg["mode"] == "add"
    assert call["body"] == b"%PDF-bytes"


def test_upload_accepts_full_path_and_overwrite(dropbox_world, dropbox_transport):
    dropbox_ops.upload("dropbox", "_dtc_paperwork/invoices/x.pdf",
                       _b64(b"data"), overwrite=True, autorename=False)
    arg = json.loads(dropbox_transport.calls[0]["headers"]["dropbox-api-arg"])
    assert arg == {"path": "/_dtc_paperwork/invoices/x.pdf", "mode": "overwrite",
                   "autorename": False, "mute": True}


@pytest.mark.parametrize("kwargs", [
    {"path": "", "folder": None},
    {"path": "", "folder": "/invoices", "filename": ""},
])
def test_upload_needs_a_destination(dropbox_world, kwargs):
    with pytest.raises(dropbox_ops.DropboxOpsError, match="destination path"):
        dropbox_ops.upload("dropbox", kwargs.get("path"), _b64(b"x"),
                           folder=kwargs.get("folder"),
                           filename=kwargs.get("filename"))


def test_upload_rejects_bad_and_empty_content(dropbox_world):
    with pytest.raises(dropbox_ops.DropboxOpsError, match="base64"):
        dropbox_ops.upload("dropbox", "/x.pdf", "!!!not-b64!!!")
    with pytest.raises(dropbox_ops.DropboxOpsError, match="content"):
        dropbox_ops.upload("dropbox", "/x.pdf", _b64(b""))


def test_upload_rejects_oversize_content(dropbox_world, monkeypatch):
    monkeypatch.setattr(dropbox_ops, "MAX_UPLOAD_BYTES", 4)
    with pytest.raises(dropbox_ops.DropboxOpsError, match="cap"):
        dropbox_ops.upload("dropbox", "/x.pdf", _b64(b"12345"))


def test_upload_surfaces_conflict_tag(dropbox_world, monkeypatch):
    def conflict(method, url, *, headers, body, timeout=15):
        return 409, json.dumps({"error": {".tag": "path", "path": {
            ".tag": "conflict"}}}).encode()

    monkeypatch.setattr(dropbox_ops.provider, "_default_transport", conflict)
    with pytest.raises(dropbox_ops.DropboxOpsError) as error:
        dropbox_ops.upload("dropbox", "/x.pdf", _b64(b"data"))
    assert "409" in str(error.value) and "path/conflict" in str(error.value)
    assert error.value.status == 409


def test_download_returns_base64(dropbox_world, monkeypatch):
    def transport(method, url, *, headers, body, timeout=15):
        assert json.loads(headers["dropbox-api-arg"]) == {"path": "/invoices/x.pdf"}
        return 200, b"file-bytes"

    monkeypatch.setattr(dropbox_ops.provider, "_default_transport", transport)
    payload = dropbox_ops.download("dropbox", "invoices/x.pdf")
    assert payload == {"connection_id": "dropbox", "path": "/invoices/x.pdf",
                       "size": 10, "data_b64": _b64(b"file-bytes")}


def _operator_gate(monkeypatch, module):
    seen = {}

    def require_operator(event, action):
        seen["action"] = action
        return "op-subject", None

    monkeypatch.setattr(module, "require_operator", require_operator)
    monkeypatch.setattr(module, "audit", type("A", (), {
        "emit": staticmethod(lambda *a, **k: seen.setdefault("audit", (a, k)))})())
    return seen


def test_routes_require_operator_audit_and_dispatch(dropbox_world, dropbox_transport,
                                                   monkeypatch):
    seen = _operator_gate(monkeypatch, dropbox_api)
    resp = dropbox_api.route_dropbox(
        {"body": json.dumps({"path": "/invoices/invoice.pdf",
                             "content_b64": _b64(b"%PDF-bytes")})},
        "POST", "/api/agent/dropbox/files")
    assert resp["statusCode"] == 200
    assert seen["action"] == "dropbox.upload"
    assert seen["audit"]
    assert json.loads(resp["body"])["path"] == "/_dtc_paperwork/invoices/invoice.pdf"

    def deny(event, action):
        from src.dapier.api.agent.common import _json_response
        return None, _json_response(403, {"error": "not an operator"})

    monkeypatch.setattr(dropbox_api, "require_operator", deny)
    resp = dropbox_api.route_dropbox({"body": "{}"}, "POST",
                                     "/api/agent/dropbox/files")
    assert resp["statusCode"] == 403
    assert dropbox_api.route_dropbox({}, "GET", "/api/agent/dropbox/nope") is None


def test_agent_dispatch_reaches_dropbox(dropbox_world, dropbox_transport, monkeypatch):
    _operator_gate(monkeypatch, dropbox_api)
    resp = agent.route(
        {"body": json.dumps({"path": "/invoices/invoice.pdf",
                             "content_b64": _b64(b"%PDF-bytes")})},
        "POST", "/api/agent/dropbox/files")
    assert resp["statusCode"] == 200


def test_console_admin_alias_reuses_handler(monkeypatch):
    seen = []
    monkeypatch.setattr(agent.dropbox, "route_dropbox", lambda event, method, path:
                        seen.append((event, method, path)) or {"statusCode": 200})
    payload = {"email": "operator@example.com"}
    response = dispatch._route_google({"body": "{}"}, "POST",
                                      "/api/admin/dropbox/files",
                                      payload, "operator-sub")
    assert response["statusCode"] == 200
    event, method, path = seen[0]
    assert path == "/api/agent/dropbox/files" and method == "POST"
    assert event["_console_google_subject"] == "operator-sub"


def test_cli_upload_is_a_thin_client(dropbox_world, dropbox_transport, monkeypatch,
                                     tmp_path, capsys):
    from dapier_cli.cli import build_parser
    from dapier_cli.cli import dropbox as cli
    from dapier_cli.commands import dropbox as cmd

    local = tmp_path / "invoice.pdf"
    local.write_bytes(b"%PDF-synthetic")
    _operator_gate(monkeypatch, dropbox_api)

    def call(api_url, method, path, body=None, debug=False):
        assert api_url == "http://api" and method == "POST"
        assert path == "/api/agent/dropbox/files"
        assert body["folder"] == "/_dtc_paperwork/invoices"
        assert body["filename"] == "2026-11-19-vendor-301-2026.pdf"
        assert base64.b64decode(body["content_b64"]) == b"%PDF-synthetic"
        assert "token" not in json.dumps(body).lower()
        response = dropbox_api.route_dropbox(
            {"body": json.dumps({**body, "path": ""})}, method, path)
        assert response["statusCode"] == 200, response
        return json.loads(response["body"])

    monkeypatch.setattr(cmd.api, "call", call)
    args = build_parser().parse_args([
        "dropbox", "upload", "--folder", "/_dtc_paperwork/invoices",
        "--file", str(local), "--filename", "2026-11-19-vendor-301-2026.pdf"])
    assert args.group == "dropbox" and args.command == "upload"
    assert cli.run(args, "http://api", False) == 0
    out = capsys.readouterr().out
    assert "_dtc_paperwork/invoices/invoice.pdf" in out


def test_cli_parses_path_download_and_preview(tmp_path, capsys):
    from dapier_cli.cli import build_parser

    args = build_parser().parse_args([
        "dropbox", "upload", "--path", "/invoices/x.pdf", "--file", "-"])
    assert args.path == "/invoices/x.pdf"
    args = build_parser().parse_args(
        ["dropbox", "download", "--path", "/invoices/x.pdf", "--out", "x.pdf"])
    assert args.command == "download" and args.out == "x.pdf"


def test_console_calls_the_admin_upload_endpoint():
    import re

    text = open("src/web/js/views/dropbox-tools.js").read()
    assert "/api/admin/dropbox/files" in text
    index = open("src/web/index.html").read()
    assert "edit-connection-dropbox-tools" in index
    connections = open("src/web/js/views/connections.js").read()
    assert re.search(r"provider !== 'dropbox'", connections)
    assert "openDropboxTools" in connections
    from src.dapier.api.router import _static

    response = _static("/assets/js/views/dropbox-tools.js")
    assert response["statusCode"] == 200
