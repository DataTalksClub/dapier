"""gmail/gdrive agent ops, routes, and the CLI thin clients.

Covers the brief's and the amendment's guarantees: account resolution
rides every operation, wrong-account isolation is real (each account's
call carries only its own bearer token), provider errors surface with
their status plus the scope hint, MIME construction handles Unicode and
binary attachments with correct threading headers, replies work both as
direct sends and reply drafts, and the CLI is a thin JSON client that
never touches Google or tokens itself.
"""

import base64
import email
import email.policy
import io
import json
import re
from urllib.parse import parse_qs, unquote_plus, urlsplit

import pytest

from src.dapier.api.agent import gmail as gmail_api
from src.dapier.api.agent import gmail_ops
from src.dapier.api.agent import gdrive as gdrive_api
from src.dapier.api.agent import gdrive_ops
from src.dapier.api.agent import google_accounts

GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
DRIVE_FULL = "https://www.googleapis.com/auth/drive"
USERINFO = "https://www.googleapis.com/auth/userinfo.email"


def _connection(cid, email, scopes):
    return {
        "connection_id": cid,
        "provider": "google",
        "status": "connected",
        "verified_account_id": email,
        "account_title": email.split("@")[0].title(),
        "scopes": list(scopes),
        "granted_scopes": list(scopes),
    }


ACCOUNT_A = "a@gmail.com"
ACCOUNT_B = "b@gmail.com"


@pytest.fixture
def google_world(monkeypatch):
    """Two Google connections with distinct tokens, routed through one
    fake `_load`/`get_access_token` pair; returns the connections."""
    conn_a = _connection("google-a", ACCOUNT_A,
                         (GMAIL_READ, GMAIL_SEND, GMAIL_MODIFY, DRIVE_FULL, USERINFO))
    conn_b = _connection("google-b", ACCOUNT_B,
                         (GMAIL_READ, GMAIL_SEND, USERINFO))
    by_id = {c["connection_id"]: c for c in (conn_a, conn_b)}

    monkeypatch.setattr(google_accounts, "_tables", lambda: (object(), object()))
    monkeypatch.setattr(google_accounts.connections, "_scan_all",
                        lambda table: [conn_a, conn_b])
    from src.dapier.api import discovery as api_discovery

    monkeypatch.setattr(api_discovery, "_load",
                        lambda cid, table: (by_id[cid], None))
    tokens_seen = []

    def fake_token(connection, **kwargs):
        tokens_seen.append(connection["connection_id"])
        return f"token-{connection['connection_id']}", {"expires_at": None}

    monkeypatch.setattr(gmail_ops.tokens, "get_access_token", fake_token)
    monkeypatch.setattr(gdrive_ops.tokens, "get_access_token", fake_token)
    return conn_a, conn_b, tokens_seen


class ProviderFake:
    """Canned provider._request answers keyed by (method, url substring);
    records every call's bearer for the isolation asserts."""

    def __init__(self):
        self.calls = []
        self.routes = []

    def on(self, method, fragment, payload=None, status=200, raw=None):
        self.routes.append((method, fragment, payload, status, raw))
        return self

    def _answer(self, method, url):
        for want_method, fragment, payload, status, raw in self.routes:
            if want_method == method and fragment in url:
                if raw is not None:
                    return status, raw
                return status, json.dumps(payload or {}).encode()
        raise AssertionError(f"unexpected provider call {method} {url}")


def _settle(canned, status, raw):
    """One canned provider answer: payload, error, or raw bytes."""
    if status >= 300:
        from src.dapier.connections.discovery import DiscoveryError

        body = raw if raw is not None else json.dumps(
            {"error": {"message": canned or "backend error"}}).encode()
        try:
            err = json.loads(body.decode()).get("error")
            detail = err.get("message") if isinstance(err, dict) else str(err)
        except Exception:
            detail = ""
        raise DiscoveryError(f"provider returned HTTP {status}: {detail}", status=502)
    if raw is not None:
        return json.loads(raw.decode() or "{}")
    return canned or {}


def _batch_response_part(boundary, index, status, payload_bytes):
    return (f"--{boundary}\r\ncontent-type: application/http\r\n"
            f"content-id: <response-{index}>\r\n\r\n"
            f"HTTP/1.1 {status} STATUS\r\ncontent-type: application/json\r\n\r\n"
            ).encode() + payload_bytes + b"\r\n"


@pytest.fixture
def gmail_provider(monkeypatch):
    fake = ProviderFake()
    fake.batch_calls = []

    def request(method, url, token, payload, *, transport=None):
        fake.calls.append({"method": method, "url": url, "token": token,
                           "payload": payload})
        for want_method, fragment, canned, status, raw in reversed(fake.routes):
            if want_method == method and fragment in url:
                return _settle(canned, status, raw)
        raise AssertionError(f"unexpected provider call {method} {url}")

    def batch_transport(method, url, *, headers, body, timeout=15):
        # Serve a Gmail batch POST by answering each inner GET from the same
        # canned routes individual provider calls use.
        assert method == "POST" and url == gmail_ops.GMAIL_BATCH_URL
        assert "multipart/mixed" in headers["content-type"]
        token = headers["authorization"].split(" ", 1)[1]
        inner = re.findall(r"GET (\S+)", body.decode())
        fake.batch_calls.append({"urls": inner, "token": token})
        boundary = "batch_fake"
        parts = []
        for index, path in enumerate(inner):
            fake.calls.append({"method": "GET", "url": path, "token": token,
                               "payload": None})
            for want_method, fragment, canned, status, raw in reversed(fake.routes):
                if want_method == "GET" and fragment in path:
                    payload_bytes = raw if raw is not None else json.dumps(canned or {}).encode()
                    parts.append(_batch_response_part(boundary, index, status, payload_bytes))
                    break
            else:
                raise AssertionError(f"unexpected batch call GET {path}")
        return 200, b"".join(parts) + f"--{boundary}--\r\n".encode()

    monkeypatch.setattr(gmail_ops.provider, "_request", request)
    monkeypatch.setattr(gmail_ops.provider, "_default_transport", batch_transport)
    return fake


@pytest.fixture
def gdrive_provider(monkeypatch):
    fake = ProviderFake()

    def request(method, url, token, payload, *, transport=None):
        fake.calls.append({"method": method, "url": url, "token": token,
                           "payload": payload})
        for want_method, fragment, canned, status, raw in reversed(fake.routes):
            if want_method == method and fragment in url:
                return _settle(canned, status, raw)
        raise AssertionError(f"unexpected provider call {method} {url}")

    monkeypatch.setattr(gdrive_ops.provider, "_request", request)
    return fake


# --- gmail ops -----------------------------------------------------------------


def test_gmail_list_search_expands_and_isolates_accounts(google_world, gmail_provider):
    gmail_provider.on("GET", "/users/me/messages?maxResults=25",
                      {"messages": [{"id": "m1"}, {"id": "m2"}]})
    gmail_provider.on("GET", "/messages/m1?format=metadata",
                      {"id": "m1", "threadId": "t1", "payload": {"headers": [
                          {"name": "From", "value": "x@y.z"},
                          {"name": "Subject", "value": "Hello"}]}})
    gmail_provider.on("GET", "/messages/m2?format=metadata",
                      {"id": "m2", "threadId": "t1", "payload": {"headers": [
                          {"name": "From", "value": "q@r.s"},
                          {"name": "Subject", "value": "Re: Hello"}]}})
    payload = gmail_ops.list_messages(ACCOUNT_A, query="is:unread", label_ids=["INBOX"])
    assert payload["count"] == 2
    assert payload["messages"][0]["subject"] == "Hello"
    first = gmail_provider.calls[0]
    assert "q=is%3Aunread" in first["url"] and "labelIds=INBOX" in first["url"]
    assert first["token"] == "token-google-a"
    assert all(call["token"] == "token-google-a" for call in gmail_provider.calls)

    gmail_provider.calls.clear()
    gmail_ops.list_messages(ACCOUNT_B)
    assert gmail_provider.calls[0]["token"] == "token-google-b"


def test_gmail_list_batches_metadata_reads_and_preserves_page_order(google_world, gmail_provider):
    gmail_provider.on("GET", "/users/me/messages?",
                      {"messages": [{"id": "m1"}, {"id": "m2"}],
                       "nextPageToken": "next", "resultSizeEstimate": 42})
    gmail_provider.on("GET", "/messages/m1?format=metadata", {"id": "m1"})
    gmail_provider.on("GET", "/messages/m2?format=metadata", {"id": "m2"})
    result = gmail_ops.list_messages(ACCOUNT_A, max_results=2)
    assert [message["id"] for message in result["messages"]] == ["m1", "m2"]
    assert result["count"] == 2
    assert result["next_page_token"] == "next"
    assert result["result_size_estimate"] == 42
    # Both metadata reads rode one batch call, not two round trips.
    assert len(gmail_provider.batch_calls) == 1
    assert gmail_provider.batch_calls[0]["token"] == "token-google-a"
    urls = [urlsplit(url) for url in gmail_provider.batch_calls[0]["urls"]]
    assert [url.path for url in urls] == [
        "/gmail/v1/users/me/messages/m1", "/gmail/v1/users/me/messages/m2"]
    for url in urls:
        params = parse_qs(url.query)
        assert params["format"] == ["metadata"]
        assert params["fields"] == ["id,threadId,labelIds,snippet,internalDate,payload(headers)"]
        assert [name.lower() for name in params["metadataHeaders"]] == list(gmail_ops._HEADER_NAMES)


def test_gmail_list_chunks_large_pages_into_batches(google_world, gmail_provider):
    ids = [f"m{index}" for index in range(100)]
    gmail_provider.on("GET", "/users/me/messages?",
                      {"messages": [{"id": message_id} for message_id in ids]})
    for message_id in ids:
        gmail_provider.on("GET", f"/messages/{message_id}?format=metadata",
                          {"id": message_id})
    result = gmail_ops.list_messages(ACCOUNT_A, max_results=100)
    assert [message["id"] for message in result["messages"]] == ids
    assert result["count"] == 100
    # 100 metadata reads ride 4 batch calls of BATCH_PAGE inner GETs each.
    assert len(gmail_provider.batch_calls) == 4
    assert all(len(call["urls"]) == gmail_ops.BATCH_PAGE
               for call in gmail_provider.batch_calls)


def test_gmail_batch_parts_map_out_of_order_responses_by_content_id():
    boundary = "batch_x"
    body = (_batch_response_part(boundary, 1, 200, json.dumps({"id": "m2"}).encode())
            + _batch_response_part(boundary, 0, 200, json.dumps({"id": "m1"}).encode())
            + f"--{boundary}--\r\n".encode())
    parts = gmail_ops._batch_parts(body)
    assert parts["0"] == (200, {"id": "m1"})
    assert parts["1"] == (200, {"id": "m2"})


def test_gmail_batch_failed_parts_fall_back_to_plain_reads(google_world, gmail_provider, monkeypatch):
    gmail_provider.on("GET", "/users/me/messages?",
                      {"messages": [{"id": "m1"}, {"id": "m2"}]})
    gmail_provider.on("GET", "/messages/m1?format=metadata", {"id": "m1"})
    gmail_provider.on("GET", "/messages/m2?format=metadata", {"id": "m2"})
    original = gmail_ops.provider._default_transport

    def failing_batch(method, url, *, headers, body, timeout=15):
        status, raw = original(method, url, headers=headers, body=body, timeout=timeout)
        # Break m2's part: a 500 with a non-JSON body.
        text = raw.decode()
        broken = text.replace("HTTP/1.1 200 STATUS\r\ncontent-type: application/json\r\n\r\n"
                              + json.dumps({"id": "m2"}),
                              "HTTP/1.1 500 STATUS\r\ncontent-type: text/plain\r\n\r\noops")
        assert broken != text
        return status, broken.encode()

    monkeypatch.setattr(gmail_ops.provider, "_default_transport", failing_batch)
    result = gmail_ops.list_messages(ACCOUNT_A, max_results=2)
    assert [message["id"] for message in result["messages"]] == ["m1", "m2"]
    # The failed part was re-read individually through the plain seam.
    plain = [call for call in gmail_provider.calls
             if "/users/me/messages/m2?format=metadata&" in call["url"]
             and call["url"].startswith("https://")]
    assert len(plain) == 1


def test_gmail_batch_top_level_quota_error_maps_to_429(google_world, gmail_provider, monkeypatch):
    gmail_provider.on("GET", "/users/me/messages?",
                      {"messages": [{"id": "m1"}, {"id": "m2"}]})

    def throttled(method, url, *, headers, body, timeout=15):
        return 403, json.dumps({"error": {"message": "User-rate limit exceeded"}}).encode()

    monkeypatch.setattr(gmail_ops.provider, "_default_transport", throttled)
    with pytest.raises(gmail_ops.GmailOpsError) as denied:
        gmail_ops.list_messages(ACCOUNT_A, max_results=2)
    assert denied.value.status == 429


def test_gmail_account_resolution_errors_surface(google_world):
    with pytest.raises(gmail_ops.GmailOpsError) as missing:
        gmail_ops.list_messages(None)  # two connected gmail accounts: explicit pick required
    assert missing.value.status == 400
    assert "--account is required" in str(missing.value)
    with pytest.raises(gmail_ops.GmailOpsError) as unknown:
        gmail_ops.list_messages("nobody@gmail.com")
    assert unknown.value.status == 400


def test_gmail_get_message_includes_body_and_attachments(google_world, gmail_provider):
    data = "aGVsbG8="  # "hello"
    payload = {
        "id": "m1", "threadId": "t1", "snippet": "hello world",
        "internalDate": "1730000000000",
        "payload": {
            "headers": [
                {"name": "From", "value": "Boss <boss@corp.com>"},
                {"name": "Subject", "value": "Report"},
                {"name": "Message-ID", "value": "<orig@corp.com>"},
            ],
            "parts": [
                {"mimeType": "text/plain",
                 "body": {"data": base64.urlsafe_b64encode("héllo body".encode()).decode()}},
                {"mimeType": "application/pdf", "filename": "r.pdf",
                 "body": {"attachmentId": "att1", "size": 4}},
            ],
        },
    }
    gmail_provider.on("GET", "/messages/m1?format=full", payload)
    view = gmail_ops.get_message(ACCOUNT_A, "m1")
    assert view["text"] == "héllo body"  # Unicode bodies decode correctly
    assert view["from"] == "Boss <boss@corp.com>"
    assert view["attachments"][0]["attachment_id"] == "att1"

    gmail_provider.on("GET", "/messages/m1/attachments/att1",
                      {"attachmentId": "att1", "size": 5, "data": data})
    blob = gmail_ops.get_attachment(ACCOUNT_A, "m1", "att1")
    assert base64.b64decode(blob["data_b64"]) == base64.b64decode(data)


def test_gmail_send_builds_mime_with_unicode_and_binary_attachment(
        google_world, gmail_provider, tmp_path):
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/users/me/messages/send", {"id": "sent1", "threadId": "t9"})
    binary = bytes(range(256))
    attachment = tmp_path / "data.bin"
    attachment.write_bytes(binary)

    from dapier_cli import commands as cli_commands

    spec = cli_commands.gmail.parse_attach(str(attachment))
    result = gmail_ops.send(ACCOUNT_A, to="dest@corp.com", cc="copy@corp.com",
                            subject="Ünïcode réport", text="höllo", attachments=[spec])
    assert result["message_id"] == "sent1"

    sent = gmail_provider.calls[-1]
    assert sent["token"] == "token-google-a"
    raw = base64.urlsafe_b64decode(sent["payload"]["raw"])
    message = email.message_from_bytes(raw, policy=email.policy.default)
    assert str(message["To"]) == "dest@corp.com"
    assert str(message["Cc"]) == "copy@corp.com"
    assert str(message["Subject"]) == "Ünïcode réport"
    assert message.get_content_type() == "multipart/mixed"
    body_part, attachment_part = list(message.iter_parts())
    assert body_part.get_content_type() == "multipart/alternative"
    assert [part.get_content().strip() for part in body_part.iter_parts()] == [
        "höllo", "<p>höllo</p>"]
    assert attachment_part.get_filename() == "data.bin"
    assert attachment_part.get_content() == binary


_ORIGINAL_FULL = {
    "id": "m1", "threadId": "t1",
    "payload": {"headers": [
        {"name": "From", "value": "Boss <boss@corp.com>"},
        {"name": "To", "value": f"{ACCOUNT_A}, peer@corp.com"},
        {"name": "Cc", "value": "watcher@corp.com"},
        {"name": "Reply-To", "value": "careers@corp.com"},
        {"name": "Subject", "value": "Quarterly plan"},
        {"name": "Message-ID", "value": "<orig@corp.com>"},
        {"name": "References", "value": "<prev@corp.com>"},
        {"name": "Date", "value": "Mon, 2 Nov 2026 10:00:00 +0000"},
    ], "parts": [
        {"mimeType": "text/plain",
         "body": {"data": base64.urlsafe_b64encode("see plan".encode()).decode()}},
    ]},
}


def test_gmail_reply_direct_send_threads_correctly(google_world, gmail_provider):
    gmail_provider.on("GET", "/messages/m1?format=full", _ORIGINAL_FULL)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/users/me/messages/send", {"id": "sent2", "threadId": "t1"})
    result = gmail_ops.reply(ACCOUNT_A, "m1", text="On it")
    sent = gmail_provider.calls[-1]
    assert sent["url"].endswith("/users/me/messages/send")
    assert sent["payload"]["threadId"] == "t1"  # the original thread
    raw = base64.urlsafe_b64decode(sent["payload"]["raw"])
    message = email.message_from_bytes(raw, policy=email.policy.default)
    # Reply-To wins over From; reply-all was not requested
    assert str(message["To"]) == "careers@corp.com"
    assert str(message["In-Reply-To"]) == "<orig@corp.com>"
    assert "<prev@corp.com>" in str(message["References"])
    assert "<orig@corp.com>" in str(message["References"])
    assert str(message["Subject"]) == "Re: Quarterly plan"
    assert result["reply_to"] == ["careers@corp.com"]


def test_gmail_reply_all_excludes_self_and_keeps_thread(google_world, gmail_provider):
    gmail_provider.on("GET", "/messages/m1?format=full", _ORIGINAL_FULL)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/users/me/messages/send", {"id": "sent3", "threadId": "t1"})
    gmail_ops.reply(ACCOUNT_A, "m1", reply_all=True, text="Thanks all")
    sent = gmail_provider.calls[-1]
    raw = base64.urlsafe_b64decode(sent["payload"]["raw"])
    message = email.message_from_bytes(raw, policy=email.policy.default)
    recipients = {address.strip() for address in str(message["To"]).split(",")}
    assert recipients == {"careers@corp.com", "peer@corp.com", "watcher@corp.com"}
    assert ACCOUNT_A not in recipients  # the account never replies to itself


def test_gmail_reply_draft_parks_in_thread_without_sending(google_world, gmail_provider):
    gmail_provider.on("GET", "/messages/m1?format=full", _ORIGINAL_FULL)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/users/me/drafts",
                      {"id": "d9", "message": {"id": "m-x", "threadId": "t1"}})
    result = gmail_ops.reply(ACCOUNT_A, "m1", reply_all=True, text="drafting", draft=True)
    created = gmail_provider.calls[-1]
    assert created["url"].endswith("/users/me/drafts")
    assert created["payload"]["message"]["threadId"] == "t1"
    assert result["draft"] is True and result["draft_id"] == "d9"
    assert not any(call["url"].endswith("/messages/send") for call in gmail_provider.calls)


def test_gmail_draft_create_update_send_delete(google_world, gmail_provider):
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/users/me/drafts",
                      {"id": "d1", "message": {"id": "m2", "threadId": "t2"}})
    draft = gmail_ops.create_draft(ACCOUNT_A, to="a@b.c", subject="Inv", text="body")
    assert draft["id"] == "d1"
    assert gmail_provider.calls[-1]["payload"]["message"]["raw"]

    gmail_provider.on("GET", "/drafts/d1", {"id": "d1", "message": {"threadId": "t2"}})
    gmail_provider.on("PUT", "/drafts/d1", {"id": "d1", "message": {"id": "m2"}})
    updated = gmail_ops.update_draft(ACCOUNT_A, "d1", to="a@b.c", subject="Inv2", text="new")
    assert updated["id"] == "d1"
    assert gmail_provider.calls[-1]["method"] == "PUT"

    gmail_provider.on("GET", "/drafts/d1",
                      {"id": "d1", "message": {"id": "m2", "threadId": "t2"}})
    gmail_provider.on("POST", "/drafts/send", {"id": "sent4", "threadId": "t2"})
    sent = gmail_ops.send_draft(ACCOUNT_A, "d1")
    assert sent["message_id"] == "sent4"
    assert gmail_provider.calls[-1]["payload"] == {"id": "d1"}

    gmail_provider.on("DELETE", "/drafts/d1", {})
    assert gmail_ops.delete_draft(ACCOUNT_A, "d1")["deleted"] == "d1"


def test_gmail_modify_maps_flags_to_system_labels(google_world, gmail_provider):
    gmail_provider.on("POST", "/messages/m1/modify",
                      {"id": "m1", "labelIds": ["INBOX"]})
    payload = gmail_ops.modify(ACCOUNT_A, "m1", mark_read=True, archive=True)
    body = gmail_provider.calls[-1]["payload"]
    assert body["removeLabelIds"] == ["UNREAD", "INBOX"]
    assert "addLabelIds" not in body
    assert payload["labels"] == ["INBOX"]

    gmail_provider.on("POST", "/messages/m1/trash", {"id": "m1", "labelIds": ["TRASH"]})
    gmail_ops.modify(ACCOUNT_A, "m1", trash=True)
    assert gmail_provider.calls[-1]["url"].endswith("/messages/m1/trash")

    with pytest.raises(gmail_ops.GmailOpsError):
        gmail_ops.modify(ACCOUNT_A, "m1")  # no change requested


def test_gmail_provider_errors_relay_status_and_scope_hint(google_world, gmail_provider):
    gmail_provider.on("GET", "/users/me/messages", None, status=403,
                      raw=json.dumps({"error": {"message": "Insufficient Permission"}}).encode())
    with pytest.raises(gmail_ops.GmailOpsError) as denied:
        gmail_ops.list_messages(ACCOUNT_A)
    assert denied.value.status == 403
    assert "Insufficient Permission" in str(denied.value)
    assert "dapier connections edit --scopes" in str(denied.value)

    gmail_provider.on("GET", "/users/me/messages", None, status=404,
                      raw=json.dumps({"error": {"message": "Requested entity was not found."}}).encode())
    with pytest.raises(gmail_ops.GmailOpsError) as missing:
        gmail_ops.list_messages(ACCOUNT_A)
    assert missing.value.status == 404


@pytest.mark.parametrize("detail", [
    "Quota exceeded for quota metric 'Total Query Cost' and limit 'Units per minute per user'",
    "User Rate Limit Exceeded",
])
def test_gmail_provider_quota_is_rate_limited(google_world, gmail_provider, detail):
    gmail_provider.on("GET", "/users/me/messages", detail, status=403)
    with pytest.raises(gmail_ops.GmailOpsError) as limited:
        gmail_ops.list_messages(ACCOUNT_A)
    assert limited.value.status == 429
    assert detail in str(limited.value)
    assert "reconnect" not in str(limited.value)


def test_gmail_token_failure_is_502_without_token_material(google_world, monkeypatch):
    def broken(connection, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(gmail_ops.tokens, "get_access_token", broken)
    with pytest.raises(gmail_ops.GmailOpsError) as exc:
        gmail_ops.list_messages(ACCOUNT_A)
    assert exc.value.status == 502
    assert "token-google" not in str(exc.value)


# --- gdrive ops ----------------------------------------------------------------


def test_gdrive_list_filters_by_folder_and_query(google_world, gdrive_provider):
    gdrive_provider.on("GET", "/drive/v3/files", {
        "files": [{"id": "f1", "name": "Report.pdf", "mimeType": "application/pdf",
                   "size": "10", "modifiedTime": "2026-11-01T00:00:00Z"}]})
    payload = gdrive_ops.list_files(ACCOUNT_A, query="name contains 'report'",
                                    folder_id="FOL", max_results=10)
    url = unquote_plus(gdrive_provider.calls[0]["url"])
    assert "'FOL' in parents" in url
    assert "name contains 'report'" in url
    assert payload["files"][0]["name"] == "Report.pdf"
    assert payload["files"][0]["size"] == 10
    assert gdrive_provider.calls[0]["token"] == "token-google-a"


def test_gdrive_download_exports_native_docs_and_streams_binary(
        google_world, gdrive_provider, monkeypatch):
    gdrive_provider.on("GET", "/files/fdoc?fields=", {
        "id": "fdoc", "name": "Plan", "mimeType": "application/vnd.google-apps.document"})
    pdf_bytes = b"%PDF-1.4 fake"
    seen = {}

    def fake_transport(method, url, *, headers, body, timeout=15):
        seen["method"], seen["url"] = method, url
        return 200, pdf_bytes

    monkeypatch.setattr(gdrive_ops.provider, "_default_transport", fake_transport)
    payload = gdrive_ops.download(ACCOUNT_A, "fdoc")
    assert "/files/fdoc/export" in seen["url"]
    assert "mimeType=application%2Fpdf" in seen["url"]
    assert base64.b64decode(payload["data_b64"]) == pdf_bytes
    assert payload["mime_type"] == "application/pdf"

    gdrive_provider.on("GET", "/files/fbin?fields=", {
        "id": "fbin", "name": "data.bin", "mimeType": "application/octet-stream"})
    payload = gdrive_ops.download(ACCOUNT_A, "fbin")
    assert "alt=media" in seen["url"]
    assert payload["mime_type"] == "application/octet-stream"
    assert payload["exported"] is False


def test_gdrive_download_large_binary_uses_range_chunks(
        google_world, gdrive_provider, monkeypatch):
    content = bytes(range(256)) * 50000  # 12.8 MB synthetic
    gdrive_provider.on("GET", "/files/fbig?fields=", {
        "id": "fbig", "name": "big.csv", "mimeType": "text/csv",
        "size": str(len(content)), "md5Checksum": "abc"})
    ranges = []

    def fake_transport(method, url, *, headers, body, timeout=15):
        spec = headers["range"].split("=")[1]
        start, end = (int(x) for x in spec.split("-"))
        ranges.append((start, end))
        return 206, content[start:end + 1]

    monkeypatch.setattr(gdrive_ops.provider, "_default_transport", fake_transport)
    with pytest.raises(gdrive_ops.GDriveOpsError) as excinfo:
        gdrive_ops.download(ACCOUNT_A, "fbig")
    assert excinfo.value.status == 413 and not ranges
    size = gdrive_ops.DOWNLOAD_CHUNK_BYTES
    first = gdrive_ops.download(ACCOUNT_A, "fbig", chunk_size=size)
    assert first["chunked"] and first["offset"] == 0 and first["next_offset"] == size
    assert first["size"] == len(content) and first["md5"] == "abc"
    assert base64.b64decode(first["data_b64"]) == content[:size]
    last = gdrive_ops.download(ACCOUNT_A, "fbig", offset=4 * size, chunk_size=size)
    assert last["next_offset"] is None
    assert base64.b64decode(last["data_b64"]) == content[4 * size:]
    assert ranges == [(0, size - 1), (4 * size, len(content) - 1)]
    with pytest.raises(gdrive_ops.GDriveOpsError):
        gdrive_ops.download(ACCOUNT_A, "fbig", offset=size)  # offset needs chunk_size


def test_gdrive_upload_multipart_and_update(google_world, gdrive_provider, monkeypatch):
    captured = {}

    def fake_transport(method, url, *, headers, body, timeout=30):
        captured["method"], captured["url"], captured["headers"], captured["body"] = \
            method, url, headers, body
        name = "renamed.txt" if method == "PATCH" else "notes.txt"
        return 200, json.dumps({
            "id": "fnew", "name": name, "mimeType": "text/plain"}).encode()

    monkeypatch.setattr(gdrive_ops.provider, "_default_transport", fake_transport)
    content = "nōtes ünïcode".encode()
    result = gdrive_ops.upload(ACCOUNT_A, "notes.txt",
                               base64.b64encode(content).decode("ascii"),
                               folder_id="FOL")
    assert result["id"] == "fnew"
    assert captured["url"].startswith("https://www.googleapis.com/upload/drive/v3/files")
    assert "uploadType=multipart" in captured["url"]
    body = captured["body"]
    metadata_part = body.split(b"\r\n\r\n")[1]
    assert json.loads(metadata_part.split(b"\r\n--")[0])["parents"] == ["FOL"]
    assert content in body

    result = gdrive_ops.update(ACCOUNT_A, "fnew", name="renamed.txt",
                               content_b64=base64.b64encode(b"v2").decode())
    assert captured["method"] == "PATCH"
    assert result["name"] == "renamed.txt"

    with pytest.raises(gdrive_ops.GDriveOpsError):
        gdrive_ops.update(ACCOUNT_A, "fnew")  # nothing to change


def test_gdrive_share_trash_move_semantics(google_world, gdrive_provider):
    with pytest.raises(gdrive_ops.GDriveOpsError):
        gdrive_ops.share(ACCOUNT_A, "f1", role="reader", share_type="user")  # no email

    gdrive_provider.on("POST", "/files/f1/permissions",
                       {"id": "perm1", "role": "writer", "type": "user"})
    payload = gdrive_ops.share(ACCOUNT_A, "f1", role="writer", share_type="user",
                               email_address="peer@corp.com")
    body = gdrive_provider.calls[-1]["payload"]
    assert body == {"role": "writer", "type": "user", "emailAddress": "peer@corp.com"}
    assert payload["permission_id"] == "perm1"

    gdrive_provider.on("PATCH", "/files/f1?", {"id": "f1", "trashed": True})
    trashed = gdrive_ops.trash(ACCOUNT_A, "f1")
    assert gdrive_provider.calls[-1]["payload"] == {"trashed": True}
    assert trashed["trashed"] is True and trashed["permanent"] is False

    seen = {}

    def fake_transport(method, url, *, headers, body, timeout=15):
        seen["method"] = method
        return 204, b""

    from unittest.mock import patch

    with patch.object(gdrive_ops.provider, "_default_transport", fake_transport):
        permanent = gdrive_ops.trash(ACCOUNT_A, "f1", permanent=True)
    assert seen["method"] == "DELETE"
    assert permanent["permanent"] is True

    gdrive_provider.on("PATCH", "addParents=F2", {
        "id": "f1", "name": "x", "parents": ["F2"]})
    moved = gdrive_ops.move(ACCOUNT_A, "f1", add_parent="F2", remove_parent="F1")
    url = gdrive_provider.calls[-1]["url"]
    assert "addParents=F2" in url and "removeParents=F1" in url
    assert moved["parents"] == ["F2"]

    with pytest.raises(gdrive_ops.GDriveOpsError):
        gdrive_ops.move(ACCOUNT_A, "f1")  # needs a folder change


def test_gdrive_restore_untrashes(google_world, gdrive_provider):
    gdrive_provider.on("PATCH", "/drive/v3/files/f1?", {
        "id": "f1", "name": "back.txt", "trashed": False})
    payload = gdrive_ops.restore(ACCOUNT_A, "f1")
    body = gdrive_provider.calls[-1]["payload"]
    assert body == {"trashed": False}
    assert payload["trashed"] is False


def test_provider_httperror_recovers_status_and_detail(google_world, monkeypatch):
    """Production urllib raises HTTPError on non-2xx; the provider layer
    recovers the status/body so 403s carry the scope hint (not the
    exception name). The real provider._request runs — only the transport
    is faked."""
    import urllib.error

    def raising_transport(method, url, *, headers, body, timeout=15):
        raise urllib.error.HTTPError(url, 403, "Forbidden", {},
                                     io.BytesIO(json.dumps(
                                         {"error": {"message": "Insufficient Permission"}}).encode()))

    monkeypatch.setattr(gdrive_ops.provider, "_default_transport", raising_transport)
    with pytest.raises(gdrive_ops.GDriveOpsError) as denied:
        gdrive_ops.list_files(ACCOUNT_A)
    assert denied.value.status == 403
    assert "Insufficient Permission" in str(denied.value)
    assert "edit --scopes" in str(denied.value)
    assert "HTTPError" not in str(denied.value)


def test_gdrive_folder_create_and_download_errors(google_world, gdrive_provider):
    gdrive_provider.on("POST", "/drive/v3/files?",
                       {"id": "fold", "name": "Invoices", "mimeType":
                        "application/vnd.google-apps.folder"})
    payload = gdrive_ops.create_folder(ACCOUNT_A, "Invoices")
    body = gdrive_provider.calls[-1]["payload"]
    assert body["mimeType"] == "application/vnd.google-apps.folder"
    assert payload["name"] == "Invoices"

    gdrive_provider.on("GET", "/files/fold?fields=", {
        "id": "fold", "name": "Invoices", "mimeType": "application/vnd.google-apps.folder"})
    with pytest.raises(gdrive_ops.GDriveOpsError) as folder:
        gdrive_ops.download(ACCOUNT_A, "fold")
    assert "folder" in str(folder.value)


def test_gdrive_provider_error_relays_status(google_world, gdrive_provider):
    gdrive_provider.on("GET", "/drive/v3/files", None, status=403,
                       raw=json.dumps({"error": {"message": "The granted scopes do not allow this"}}).encode())
    with pytest.raises(gdrive_ops.GDriveOpsError) as denied:
        gdrive_ops.list_files(ACCOUNT_A)
    assert denied.value.status == 403
    assert "edit --scopes" in str(denied.value)


# --- routes --------------------------------------------------------------------


def _operator_gate(monkeypatch, module, action_name):
    seen = {}

    def require_operator(event, action):
        seen["action"] = action
        return "op-subject", None

    monkeypatch.setattr(module, "require_operator", require_operator)
    monkeypatch.setattr(module, "audit", type("A", (), {
        "emit": staticmethod(lambda *a, **k: seen.setdefault("audit", (a, k)))})())
    return seen


def test_route_gmail_requires_operator_and_audits(google_world, gmail_provider, monkeypatch):
    seen = _operator_gate(monkeypatch, gmail_api, "gmail.list_messages")
    gmail_provider.on("GET", "/users/me/messages?maxResults=5", {"messages": []})
    resp = gmail_api.route_gmail(
        {"queryStringParameters": {"account": ACCOUNT_A, "max": "5"}},
        "GET", "/api/agent/gmail/messages")
    assert resp["statusCode"] == 200
    assert seen["action"] == "gmail.list_messages"
    assert seen["audit"]

    from src.dapier.api.agent.common import _json_response

    def deny(event, action):
        return None, _json_response(403, {"error": "not an operator"})

    monkeypatch.setattr(gmail_api, "require_operator", deny)
    resp = gmail_api.route_gmail({}, "GET", "/api/agent/gmail/messages")
    assert resp["statusCode"] == 403
    assert gmail_api.route_gmail({}, "GET", "/api/agent/gmail/other") is None


def test_route_gmail_search_logs_timing_and_size(google_world, gmail_provider, monkeypatch, capsys):
    _operator_gate(monkeypatch, gmail_api, "gmail.list_messages")
    gmail_provider.on("GET", "/users/me/messages?", {"messages": []})
    response = gmail_api.route_gmail(
        {"requestContext": {"requestId": "request-1"},
         "queryStringParameters": {"account": ACCOUNT_A, "q": "private query"}},
        "GET", "/api/agent/gmail/messages")

    record = json.loads(capsys.readouterr().out)
    assert record == {
        "event": "gmail.search",
        "request_id": "request-1",
        "status": 200,
        "duration_ms": record["duration_ms"],
        "response_bytes": len(response["body"].encode("utf-8")),
    }
    assert response["headers"]["server-timing"] == f"dapier;dur={record['duration_ms']}"


def test_route_gmail_send_and_reply_dispatch(google_world, gmail_provider, monkeypatch):
    _operator_gate(monkeypatch, gmail_api, "gmail.send")
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/users/me/messages/send", {"id": "s1", "threadId": "t1"})
    resp = gmail_api.route_gmail(
        {"body": json.dumps({"account": ACCOUNT_A, "to": "x@y.z", "text": "hi"})},
        "POST", "/api/agent/gmail/send")
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["message_id"] == "s1"

    _operator_gate(monkeypatch, gmail_api, "gmail.reply")
    gmail_provider.on("GET", "/messages/m1?format=full", _ORIGINAL_FULL)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/users/me/drafts",
                      {"id": "d3", "message": {"threadId": "t1"}})
    resp = gmail_api.route_gmail(
        {"body": json.dumps({"account": ACCOUNT_A, "message_id": "m1",
                             "draft": True, "text": "hey"})},
        "POST", "/api/agent/gmail/reply")
    assert json.loads(resp["body"])["draft_id"] == "d3"

    resp = gmail_api.route_gmail(
        {"body": json.dumps({"account": ACCOUNT_A})},
        "POST", "/api/agent/gmail/reply")
    assert resp["statusCode"] == 400  # message_id required


@pytest.mark.parametrize("mode", ["send", "draft", "preview"])
def test_cross_account_reply(google_world, gmail_provider, monkeypatch, mode):
    source, sender, _ = google_world
    source["granted_scopes"] = [GMAIL_READ]
    sender["granted_scopes"] = [GMAIL_READ, GMAIL_SEND, GMAIL_MODIFY]
    _operator_gate(monkeypatch, gmail_api, "gmail.reply")
    gmail_provider.on("GET", "/messages/m1?format=metadata", _ORIGINAL_FULL)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_B})
    gmail_provider.on("GET", "/threads/t1?format=metadata",
                      {"id": "t1", "messages": [_ORIGINAL_FULL]})
    gmail_provider.on("POST", "/users/me/messages/send", {"id": "sent", "threadId": "sender-thread"})
    gmail_provider.on("POST", "/users/me/drafts",
                      {"id": "draft", "message": {"threadId": "sender-thread"}})
    resp = gmail_api.route_gmail({"body": json.dumps({
        "account": ACCOUNT_B, "source_account": ACCOUNT_A, "message_id": "m1",
        "text": "Plain ü", "html": "<p>HTML ü</p>",
        "draft": mode == "draft", "preview": mode == "preview",
    })}, "POST", "/api/agent/gmail/reply/cross-account")
    assert resp["statusCode"] == 200
    result = json.loads(resp["body"])
    assert result["source_account"] == "google-a"
    assert result["account"] == "google-b"
    assert result["source_thread_id"] == "t1"
    assert result["original_message_id"] == "m1"
    assert result["reply_to"] == ["careers@corp.com"]
    assert "token-google" not in resp["body"]
    calls = gmail_provider.calls
    assert [(call["method"], call["token"]) for call in calls[:2]] == [
        ("GET", "token-google-a"), ("GET", "token-google-b")]
    assert len(calls) == 3
    if mode == "preview":
        assert calls[-1]["method"] == "GET"
        assert calls[-1]["token"] == "token-google-a"
        assert calls[-1]["url"].endswith("/threads/t1?format=metadata&metadataHeaders=Message-ID")
        assert result["in_reply_to"] == "<orig@corp.com>"
        assert result["references"] == "<prev@corp.com> <orig@corp.com>"
        assert result["from"] == ACCOUNT_B
        assert result["preview"] and result["html"] and result["text"]
        return
    assert calls[-1]["method"] == "POST"
    assert calls[-1]["token"] == "token-google-b"
    payload = calls[-1]["payload"]
    if mode == "draft":
        payload = payload["message"]
        assert result["draft_id"] == "draft"
    else:
        assert result["message_id"] == "sent"
    assert set(payload) == {"raw"}
    assert result["thread_id"] == "sender-thread"
    mime = email.message_from_bytes(base64.urlsafe_b64decode(payload["raw"]),
                                    policy=email.policy.default)
    assert mime["From"] == ACCOUNT_B
    assert mime["To"] == "careers@corp.com"
    assert mime["Subject"] == "Re: Quarterly plan"
    assert mime["In-Reply-To"] == "<orig@corp.com>"
    assert mime["References"] == "<prev@corp.com> <orig@corp.com>"
    assert mime.get_content_type() == "multipart/alternative"
    assert [part.get_content().strip() for part in mime.iter_parts()] == [
        "Plain ü", "<p>HTML ü</p>"]


@pytest.mark.parametrize("denied_action", ["gmail.reply", "gmail.get_message", "gmail.send", "gmail.get_thread"])
def test_cross_account_preview_requires_read_and_send_actions(
    google_world, gmail_provider, monkeypatch, denied_action,
):
    from src.dapier.api.agent.common import _json_response

    def gate(event, action):
        if action == denied_action:
            return None, _json_response(403, {"error": "denied"})
        return "operator", None

    monkeypatch.setattr(gmail_api, "require_operator", gate)
    resp = gmail_api.route_gmail({"body": json.dumps({
        "account": ACCOUNT_B, "source_account": ACCOUNT_A, "message_id": "m1",
        "text": "Body", "preview": True,
    })}, "POST", "/api/agent/gmail/reply/cross-account")
    assert resp["statusCode"] == 403
    assert gmail_provider.calls == []


def test_cross_account_refuses_read_denial_without_sender_fallback(google_world, gmail_provider):
    gmail_provider.on("GET", "/messages/m1?format=metadata", "permission denied", status=403)
    with pytest.raises(gmail_ops.GmailOpsError) as error:
        gmail_ops.reply(ACCOUNT_B, "m1", source_account=ACCOUNT_A, text="Body")
    assert error.value.status == 403
    assert [call["token"] for call in gmail_provider.calls] == ["token-google-a"]


def test_cross_account_preview_fails_when_parent_is_missing_from_source_thread(google_world, gmail_provider):
    gmail_provider.on("GET", "/messages/m1?format=metadata", _ORIGINAL_FULL)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_B})
    gmail_provider.on("GET", "/threads/t1?format=metadata", {"id": "t1", "messages": []})
    with pytest.raises(gmail_ops.GmailOpsError, match="parent message did not match"):
        gmail_ops.reply(ACCOUNT_B, "m1", source_account=ACCOUNT_A, text="Body", preview=True)
    assert [call["method"] for call in gmail_provider.calls] == ["GET", "GET", "GET"]


def test_cross_account_refuses_read_only_sender(google_world, gmail_provider):
    _, sender, _ = google_world
    sender["granted_scopes"] = [GMAIL_READ]
    with pytest.raises(gmail_ops.GmailOpsError, match="Gmail send permission") as error:
        gmail_ops.reply(ACCOUNT_B, "m1", source_account=ACCOUNT_A, text="Body")
    assert error.value.status == 403
    assert gmail_provider.calls == []


def test_cross_account_reply_guard_uses_sending_identity(google_world, gmail_provider):
    gmail_provider.on("GET", "/messages/m1?format=metadata", _ORIGINAL_FULL)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": "alexey@datatalks.club"})
    with pytest.raises(gmail_ops.GmailOpsError) as error:
        gmail_ops.reply(ACCOUNT_B, "m1", source_account=ACCOUNT_A, text="Body",
                        to="orin@dtcdev.click")
    assert error.value.status == 403
    assert [call["method"] for call in gmail_provider.calls] == ["GET", "GET"]


def test_route_gdrive_dispatch_and_audit(google_world, gdrive_provider, monkeypatch):
    _operator_gate(monkeypatch, gdrive_api, "gdrive.list_files")
    gdrive_provider.on("GET", "/drive/v3/files", {"files": [{"id": "f1", "name": "x"}]})
    resp = gdrive_api.route_gdrive(
        {"queryStringParameters": {"account": ACCOUNT_A}}, "GET",
        "/api/agent/gdrive/files")
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["count"] == 1

    resp = gdrive_api.route_gdrive(
        {"body": json.dumps({"account": ACCOUNT_A})},
        "POST", "/api/agent/gdrive/folders")
    assert resp["statusCode"] == 400  # a folder needs a name
    assert gdrive_api.route_gdrive({}, "GET", "/api/agent/gdrive/zzz") is None


# --- CLI thin clients ------------------------------------------------------------


def test_edit_reply_draft_retains_thread_headers_and_attachment(google_world, gmail_provider):
    headers = _ORIGINAL_FULL["payload"]["headers"] + [
        {"name": "In-Reply-To", "value": "<orig@corp.com>"}]
    gmail_provider.on("GET", "/drafts/reply1", {
        "id": "reply1", "message": {"threadId": "t1", "payload": {"headers": headers}}})
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_B})
    gmail_provider.on("PUT", "/drafts/reply1", {"id": "reply1"})
    gmail_ops.update_draft(ACCOUNT_B, "reply1", to=None, text="Edited ü", attachments=[{
        "filename": "report.bin", "content_b64": base64.b64encode(b"\xff\x00").decode()}])
    sent = gmail_provider.calls[-1]["payload"]["message"]
    assert sent["threadId"] == "t1"
    message = email.message_from_bytes(base64.urlsafe_b64decode(sent["raw"]), policy=email.policy.default)
    assert message["In-Reply-To"] == "<orig@corp.com>"
    assert message["References"] == "<prev@corp.com>"
    assert message["Subject"] == "Quarterly plan"
    assert list(message.iter_attachments())[0].get_content() == b"\xff\x00"
    assert all(c["token"] == "token-google-b" for c in gmail_provider.calls)


def test_reply_all_handles_named_addresses_without_disclosing_bcc(google_world, gmail_provider):
    original = json.loads(json.dumps(_ORIGINAL_FULL))
    original["payload"]["headers"] += [
        {"name": "To", "value": '"Self, A" <a@gmail.com>, "Peer, P" <peer@corp.com>'},
        {"name": "Bcc", "value": "hidden@corp.com"}]
    gmail_provider.on("GET", "/messages/m1?format=full", original)
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("POST", "/messages/send", {"id": "sent"})
    result = gmail_ops.reply(ACCOUNT_A, "m1", reply_all=True, text="OK")
    assert result["reply_to"] == ["careers@corp.com", "peer@corp.com", "watcher@corp.com"]


def test_drive_metadata_update_uses_standard_endpoint(google_world, gdrive_provider):
    gdrive_provider.on("PATCH", "/drive/v3/files/f1", {"id": "f1", "name": "Renamed"})
    assert gdrive_ops.update(ACCOUNT_A, "f1", name="Renamed")["name"] == "Renamed"
    assert "/upload/" not in gdrive_provider.calls[-1]["url"]


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("with_plain", [False, True])
def test_draft_html_file_cli_through_api_preserves_mime(
        google_world, gmail_provider, monkeypatch, tmp_path, capsys, operation, with_plain):
    from dapier_cli.cli import build_parser, gmail as cli
    from dapier_cli.commands import gmail as cmd
    from urllib.parse import urlsplit, parse_qs

    html = "<table><tr><td>Amount</td><td>12.34 EUR</td></tr></table>"
    html_file = tmp_path / "body.html"
    html_file.write_text(html, encoding="utf-8")
    plain_file = tmp_path / "body.txt"
    plain_file.write_text("Amount: 12.34 EUR", encoding="utf-8")
    attachment = tmp_path / "report.pdf"
    attachment.write_bytes(b"%PDF-synthetic")
    _operator_gate(monkeypatch, gmail_api, "gmail." + operation + "_draft")
    gmail_provider.on("GET", "/users/me/profile", {"emailAddress": ACCOUNT_A})
    gmail_provider.on("GET", "/drafts/d1", {
        "id": "d1", "message": {"threadId": "t1", "payload": {"headers": [
            {"name": "To", "value": "peer@example.com"}]}}})
    gmail_provider.on("POST" if operation == "create" else "PUT", "/drafts",
                      {"id": "d1"})

    def call(api_url, method, path, body=None, debug=False):
        parsed = urlsplit(path)
        event = {"body": json.dumps(body), "queryStringParameters": {
            k: v[0] for k, v in parse_qs(parsed.query).items()}}
        response = gmail_api.route_gmail(event, method, parsed.path)
        assert response["statusCode"] == 200, response
        return json.loads(response["body"])

    monkeypatch.setattr(cmd.api, "call", call)
    argv = ["gmail", "draft", operation] + (["d1"] if operation == "update" else [])
    argv += ["--account", ACCOUNT_A, "--to", "peer@example.com", "--html-file", str(html_file),
             "--attach", str(attachment)]
    if with_plain:
        argv += ["--file", str(plain_file)]
    assert cli.run(build_parser().parse_args(argv), "http://api", False) == 0
    raw = gmail_provider.calls[-1]["payload"]["message"]["raw"]
    message = email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=email.policy.default)
    assert message.get_body(preferencelist=("html",)).get_content().strip() == html
    assert list(message.iter_attachments())[0].get_content() == b"%PDF-synthetic"
    if with_plain:
        assert message.get_body(preferencelist=("plain",)).get_content().strip() == "Amount: 12.34 EUR"
        assert any(part.get_content_type() == "multipart/alternative" for part in message.walk())
    assert not any("/messages/send" in c["url"] for c in gmail_provider.calls)
    assert all(c["token"] == "token-google-a" for c in gmail_provider.calls)


def test_draft_get_api_and_cli_return_html_without_write(
        google_world, gmail_provider, monkeypatch, capsys):
    from dapier_cli.commands import gmail as cmd
    from dapier_cli.cli import build_parser, gmail as cli

    html = "<p>Full <strong>HTML</strong> body</p>"
    gmail_provider.on("GET", "/drafts/d1", {"id": "d1", "message": {"id": "m1",
        "payload": {"mimeType": "text/html", "body": {
            "data": base64.urlsafe_b64encode(html.encode()).decode()}}}})
    _operator_gate(monkeypatch, gmail_api, "gmail.get_draft")
    response = gmail_api.route_gmail({"queryStringParameters": {"account": ACCOUNT_A}},
                                    "GET", "/api/agent/gmail/drafts/d1")
    assert response["statusCode"] == 200
    data = json.loads(response["body"])
    assert data["id"] == "d1" and data["message_id"] == "m1" and data["html"] == html
    monkeypatch.setattr(cmd.api, "call", lambda *a, **k: data)
    for flag in ("--html", "--json"):
        cli.run(build_parser().parse_args(["gmail", "draft", "get", "d1", "--account", ACCOUNT_A, flag]),
                "http://api", False)
        output = capsys.readouterr().out
        assert html in output
    assert all(c["method"] == "GET" for c in gmail_provider.calls)


@pytest.mark.parametrize("save_all", [False, True])
def test_large_attachment_cli_api_bounded_integrity(google_world, gmail_provider, monkeypatch, tmp_path, save_all):
    import hashlib
    from urllib.parse import urlsplit, parse_qs
    from dapier_cli.commands import gmail as cmd
    content = (bytes(range(256)) * 19877)[:5088311]
    assert len(content) == 5088311
    gmail_provider.on("GET", "/messages/m1/attachments/a1", {
        "size": len(content), "data": base64.urlsafe_b64encode(content).decode()})
    _operator_gate(monkeypatch, gmail_api, "gmail.get_attachment")
    sizes, offsets = [], []
    def call(api_url, method, path, **kwargs):
        parsed = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        assert query["account"] == ACCOUNT_A
        offsets.append(int(query.get("offset", 0)))
        response = gmail_api.route_gmail({"queryStringParameters": query}, method, parsed.path)
        assert response["statusCode"] == 200
        assert len(json.dumps(response).encode()) < 6 * 1024 * 1024
        result = json.loads(response["body"])
        assert result["sha256"] == hashlib.sha256(content).hexdigest()
        sizes.append(result["chunk_size"])
        return result
    monkeypatch.setattr(cmd.api, "call", call)
    target = tmp_path / "large.zip"
    if save_all:
        cmd._save_all_attachments("http://api", {"id": "m1", "attachments": [
            {"attachment_id": "a1", "filename": "large.zip"}]}, str(tmp_path), ACCOUNT_A, False)
    else:
        cmd.gmail_attachment("http://api", "m1", "a1", account=ACCOUNT_A, out=str(target))
    assert target.read_bytes() == content
    assert offsets == [0, 1048576, 2097152, 3145728, 4194304]
    assert sum(sizes) == len(content)
    assert all(c["token"] == "token-google-a" for c in gmail_provider.calls)
    legacy = gmail_api.route_gmail({"queryStringParameters": {"account": ACCOUNT_A}},
        "GET", "/api/agent/gmail/messages/m1/attachments/a1")
    assert legacy["statusCode"] == 413 and "data_b64" not in json.loads(legacy["body"])


@pytest.mark.parametrize("query", [{"offset": "-1", "chunk_size": "1024"},
    {"chunk_size": "1048577"}, {"chunk_size": "bad"}, {"offset": "1"}])
def test_attachment_invalid_range_fails_before_provider(monkeypatch, query):
    monkeypatch.setattr(gmail_ops, "_connection_and_token", lambda *a: pytest.fail("invalid range before auth"))
    with pytest.raises(gmail_ops.GmailOpsError):
        gmail_ops.get_attachment(ACCOUNT_A, "m", "a", **query)


def test_drive_resumable_api_metadata_only(google_world, monkeypatch):
    from contextlib import contextmanager
    seen = []
    @contextmanager
    def open_request(request, timeout):
        seen.append(request)
        yield type("Response", (), {"status": 200, "headers": {
            "Location": "https://www.googleapis.com/upload/drive/v3/files?upload_id=synthetic"}})()
    monkeypatch.setattr(gdrive_ops.urllib.request, "build_opener", lambda *a: type("Opener", (), {"open": staticmethod(open_request)})())
    _operator_gate(monkeypatch, gdrive_api, "gdrive.upload")
    response = gdrive_api.route_gdrive({"body": json.dumps({"account": ACCOUNT_A,
        "upload_mode": "resumable", "size": 5088311, "name": "synthetic.zip", "folder_id": "folder"})},
        "POST", "/api/agent/gdrive/files")
    assert response["statusCode"] == 200
    request = seen[0]
    assert json.loads(request.data) == {"name": "synthetic.zip", "mimeType": "application/octet-stream", "parents": ["folder"]}
    assert request.get_header("Authorization") == "Bearer token-google-a"
    assert request.get_header("X-upload-content-length") == "5088311"
    assert len(request.data) < 1000


def test_legacy_two_megabyte_attachment_contract_unchanged(google_world, gmail_provider):
    content = b"a" * (2 * 1024 * 1024)
    encoded = base64.urlsafe_b64encode(content).decode()
    gmail_provider.on("GET", "/messages/m/attachments/a", {"size": len(content), "data": encoded})
    assert gmail_ops.get_attachment(ACCOUNT_A, "m", "a") == {
        "attachment_id": "a", "size": len(content), "data_b64": encoded}


def test_large_drive_cli_api_init_provider_and_account_readback(
        google_world, gdrive_provider, monkeypatch, tmp_path, capsys):
    import hashlib
    from contextlib import contextmanager
    from urllib.parse import urlsplit, parse_qs
    from dapier_cli.commands import gdrive as cmd
    content = b"synthetic" * 570000
    path = tmp_path / "synthetic.zip"
    path.write_bytes(content)
    md5 = hashlib.md5(content).hexdigest()
    gdrive_provider.on("GET", "/files/file1", {"id": "file1", "name": "synthetic.zip",
        "size": str(len(content)), "md5Checksum": md5})
    _operator_gate(monkeypatch, gdrive_api, "gdrive.upload")
    @contextmanager
    def open_request(request, timeout):
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer token-google-a"
        assert json.loads(request.data)["parents"] == ["folder"]
        assert len(request.data) < 1000
        yield type("Response", (), {"status": 200, "headers": {
            "Location": "https://www.googleapis.com/upload/drive/v3/files?upload_id=synthetic-private"}})()
    monkeypatch.setattr(gdrive_ops.urllib.request, "build_opener", lambda *a: type("Opener", (), {"open": staticmethod(open_request)})())
    def native(api_url, method, path, body=None, **kwargs):
        parsed = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if method == "POST":
            assert "content_b64" not in body and body["size"] == len(content)
        response = gdrive_api.route_gdrive({"body": json.dumps(body), "queryStringParameters": query}, method, parsed.path)
        assert response["statusCode"] == 200
        return json.loads(response["body"])
    transferred = bytearray()
    def transfer(url, part, headers):
        assert "Authorization" not in headers
        transferred.extend(part)
        if len(transferred) == len(content):
            return 200, json.dumps({"id": "file1", "size": str(len(content)), "md5Checksum": md5}).encode(), {}
        return 308, b"", {"Range": f"bytes=0-{len(transferred)-1}"}
    monkeypatch.setattr(cmd.api, "call", native)
    monkeypatch.setattr(cmd, "_session_request", transfer)
    cmd.gdrive_upload("http://api", str(path), account=ACCOUNT_A, folder="folder", as_json=True)
    assert bytes(transferred) == content
    result = json.loads(capsys.readouterr().out)
    assert result["id"] == "file1" and result["md5_checksum"] == md5
    assert all(call["token"] == "token-google-a" for call in gdrive_provider.calls)


def test_gmail_modify_without_modify_scope_names_the_missing_scope(google_world, gmail_provider):
    with pytest.raises(gmail_ops.GmailOpsError) as denied:
        gmail_ops.modify(ACCOUNT_B, "m1", mark_read=True)
    assert denied.value.status == 403
    assert GMAIL_MODIFY in str(denied.value)
    assert "google-b" in str(denied.value)
    assert not gmail_provider.calls  # refused before any Gmail call


def test_gmail_bare_403_still_hints_at_scope(google_world, gmail_provider):
    gmail_provider.on("GET", "/users/me/messages", None, status=403,
                      raw=json.dumps({"error": {"message": "Forbidden"}}).encode())
    with pytest.raises(gmail_ops.GmailOpsError) as denied:
        gmail_ops.list_messages(ACCOUNT_A)
    assert "lacks the Gmail scope" in str(denied.value)


def test_gmail_batch_endpoint_failure_falls_back_to_plain_reads(google_world, gmail_provider, monkeypatch):
    gmail_provider.on("GET", "/users/me/messages?",
                      {"messages": [{"id": "m1"}, {"id": "m2"}]})
    gmail_provider.on("GET", "/messages/m1?format=metadata", {"id": "m1"})
    gmail_provider.on("GET", "/messages/m2?format=metadata", {"id": "m2"})

    def broken(method, url, *, headers, body, timeout=15):
        return 200, b"<html>not multipart</html>"

    monkeypatch.setattr(gmail_ops.provider, "_default_transport", broken)
    result = gmail_ops.list_messages(ACCOUNT_A, max_results=2)
    assert [message["id"] for message in result["messages"]] == ["m1", "m2"]
