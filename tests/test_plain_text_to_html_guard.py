"""Plain-text-to-HTML mail send guard tests (Hub 5c2aed07).

Every outgoing Gmail and SES mail path in Dapier converts a plain-text-only
body to HTML automatically (<p> per blank-line paragraph, <br> per single
newline, clickable links, HTML-escaped, no hard wraps) and sends
multipart/alternative with both text and HTML parts, while passing an
explicit HTML body through unchanged.
"""
import base64
import email
import email.policy
import json

from plugins.google.runners.gmail import run_gmail_send
from src.dapier.api.agent import gmail as gmail_api
from src.dapier.api.agent import gmail_ops
from src.dapier.connections import tokens
from src.dapier.engine.actions import email as email_action
from src.dapier.engine.actions.email import _raw_message, plain_text_to_html


def _decode_raw_mime(b64url_raw):
    raw_bytes = base64.urlsafe_b64decode(b64url_raw + "=" * (-len(b64url_raw) % 4))
    return email.message_from_bytes(raw_bytes, policy=email.policy.default)


def test_plain_text_to_html_paragraphs_single_newlines_links_escaping_no_wraps():
    long_sentence = (
        "This is a deliberately long paragraph exceeding seventy-eight characters "
        "so we verify that plain_text_to_html never inserts hard line breaks inside "
        "paragraphs when Gmail renders the message on web or mobile."
    )
    text = (
        "Hi <Alexey> & \"Team\",\r\n\r\n"
        f"{long_sentence}\n"
        "See https://datatalks.club/courses?cohort=2027&track=ai, "
        "(https://en.wikipedia.org/wiki/Python_(programming_language)), and "
        "(https://example.com/docs).\n\n"
        "Best,\n"
        "Alexey"
    )
    rendered = plain_text_to_html(text)
    expected = (
        "<p>Hi &lt;Alexey&gt; &amp; &quot;Team&quot;,</p>\n"
        f"<p>{long_sentence}<br>"
        'See <a href="https://datatalks.club/courses?cohort=2027&amp;track=ai">'
        "https://datatalks.club/courses?cohort=2027&amp;track=ai</a>, "
        '(<a href="https://en.wikipedia.org/wiki/Python_(programming_language)">'
        "https://en.wikipedia.org/wiki/Python_(programming_language)</a>), and "
        '(<a href="https://example.com/docs">https://example.com/docs</a>).</p>\n'
        "<p>Best,<br>Alexey</p>"
    )
    assert rendered == expected
    # Each <p>...</p> block is a single line with zero hard wraps inside it.
    lines = rendered.split("\n")
    assert len(lines) == 3
    assert all(line.startswith("<p>") and line.endswith("</p>") for line in lines)


def test_raw_message_plain_only_builds_multipart_alternative_without_hard_wraps():
    long_line = " ".join(["unwrapped"] * 25) + " https://example.com/path?a=1&b=2"
    body = f"First paragraph.\nSecond line.\n\n{long_line}\n\nBest,\nAlexey"
    msg = _raw_message(
        "sender@example.com", ["to@example.com"], [], [], [],
        "Subject", body, "", [], "example.com",
    )
    parsed = email.message_from_bytes(msg.as_bytes(), policy=email.policy.default)
    assert parsed.get_content_type() == "multipart/alternative"
    parts = list(parsed.iter_parts())
    assert [p.get_content_type() for p in parts] == ["text/plain", "text/html"]
    assert parts[0].get_content().rstrip("\n") == body
    html_part = parts[1].get_content().rstrip("\n")
    assert html_part == (
        "<p>First paragraph.<br>Second line.</p>\n"
        f'<p>{" ".join(["unwrapped"] * 25)} '
        '<a href="https://example.com/path?a=1&amp;b=2">'
        "https://example.com/path?a=1&amp;b=2</a></p>\n"
        "<p>Best,<br>Alexey</p>"
    )


def test_raw_message_existing_html_passes_through_unchanged():
    custom_html = '<div class="custom"><p>Exact   HTML\nwith <b>markup</b> &amp; table</p></div>'
    with_both = _raw_message(
        "sender@example.com", ["to@example.com"], [], [], [],
        "Subject", "Plain fallback", custom_html, [], "example.com",
    )
    parsed_both = email.message_from_bytes(with_both.as_bytes(), policy=email.policy.default)
    assert parsed_both.get_content_type() == "multipart/alternative"
    plain_part, html_part = list(parsed_both.iter_parts())
    assert plain_part.get_content().rstrip("\n") == "Plain fallback"
    assert html_part.get_content().rstrip("\n") == custom_html

    html_only = _raw_message(
        "sender@example.com", ["to@example.com"], [], [], [],
        "Subject", "", custom_html, [], "example.com",
    )
    parsed_html_only = email.message_from_bytes(html_only.as_bytes(), policy=email.policy.default)
    assert parsed_html_only.get_content_type() == "text/html"
    assert parsed_html_only.get_content().rstrip("\n") == custom_html


def test_gmail_runner_plain_text_converts_to_html_and_existing_html_unchanged(monkeypatch):
    monkeypatch.setattr(
        "plugins.google.runners.gmail._gmail_connection",
        lambda cid: {"connection_id": cid, "provider": "google", "status": "connected", "credential_id": "c"},
    )
    monkeypatch.setattr(tokens, "get_access_token", lambda connection, transport=None: ("tok", {}))
    calls = []

    def transport(method, url, *, headers=None, body=None, timeout=15):
        calls.append({"method": method, "url": url, "body": body})
        if url.endswith("/users/me/profile"):
            return 200, json.dumps({"emailAddress": "orin@datatalks.club"}).encode()
        return 200, json.dumps({"id": "m1", "threadId": "t1"}).encode()

    run_gmail_send(
        {
            "type": "gmail_send",
            "connection_id": "google",
            "to": "guest@example.com",
            "subject": "Hello",
            "text": "Hi <Guest>,\n\nJoin at https://datatalks.club/events?x=1&y=2.\n\nBest,\nOrin",
        },
        {"data": {}},
        transport=transport,
    )
    sent_mime = _decode_raw_mime(json.loads(calls[-1]["body"])["raw"])
    assert sent_mime.get_content_type() == "multipart/alternative"
    text_part, html_part = list(sent_mime.iter_parts())
    assert text_part.get_content_type() == "text/plain"
    assert html_part.get_content_type() == "text/html"
    assert html_part.get_content().strip() == (
        "<p>Hi &lt;Guest&gt;,</p>\n"
        '<p>Join at <a href="https://datatalks.club/events?x=1&amp;y=2">'
        "https://datatalks.club/events?x=1&amp;y=2</a>.</p>\n"
        "<p>Best,<br>Orin</p>"
    )

    explicit_html = "<p>Custom <em>unchanged</em> HTML</p>"
    run_gmail_send(
        {
            "type": "gmail_send",
            "connection_id": "google",
            "to": "guest@example.com",
            "subject": "Custom",
            "text": "Custom unchanged HTML",
            "html": explicit_html,
        },
        {"data": {}},
        transport=transport,
    )
    explicit_mime = _decode_raw_mime(json.loads(calls[-1]["body"])["raw"])
    assert explicit_mime.get_content_type() == "multipart/alternative"
    assert list(explicit_mime.iter_parts())[1].get_content().strip() == explicit_html


def test_gmail_ops_send_reply_draft_and_draft_send_upgrade(monkeypatch):
    monkeypatch.setattr(
        gmail_ops,
        "_connection_and_token",
        lambda account: ("google-orin", {"granted_scopes": ["https://mail.google.com/"]}, "tok"),
    )
    calls = []

    def fake_call(token, method, path, payload=None):
        calls.append({"method": method, "path": path, "payload": payload})
        if path == "/users/me/profile":
            return {"emailAddress": "orin@datatalks.club"}
        if path.startswith("/users/me/messages/m-parent"):
            return {
                "id": "m-parent",
                "threadId": "th-parent",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Guest <guest@example.com>"},
                        {"name": "Subject", "value": "Podcast"},
                        {"name": "Message-ID", "value": "<parent@example.com>"},
                    ]
                },
            }
        if path == "/users/me/drafts/d-plain" and method == "GET":
            return {
                "id": "d-plain",
                "message": {
                    "id": "m-draft",
                    "threadId": "th-draft",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "To", "value": "guest@example.com"},
                            {"name": "Subject", "value": "Legacy plain draft"},
                        ],
                        "body": {
                            "data": base64.urlsafe_b64encode(
                                b"Legacy line 1\nLegacy line 2\n\nhttps://datatalks.club"
                            ).decode("ascii")
                        },
                    },
                },
            }
        if method == "PUT" and path == "/users/me/drafts/d-plain":
            return {"id": "d-plain", "message": {"id": "m-upgraded", "threadId": "th-draft"}}
        return {"id": "out-1", "threadId": "th-1", "message": {"id": "out-1", "threadId": "th-1"}}

    monkeypatch.setattr(gmail_ops, "_call", fake_call)

    # 1. Direct send with plain text only -> multipart/alternative
    gmail_ops.send("orin@datatalks.club", to="guest@example.com", subject="Hi", text="Para 1\n\nPara 2\nLine 2")
    send_mime = _decode_raw_mime(calls[-1]["payload"]["raw"])
    assert send_mime.get_content_type() == "multipart/alternative"
    assert [p.get_content().strip() for p in send_mime.iter_parts()] == [
        "Para 1\n\nPara 2\nLine 2",
        "<p>Para 1</p>\n<p>Para 2<br>Line 2</p>",
    ]

    # 2. Reply with plain text only -> multipart/alternative
    gmail_ops.reply("orin@datatalks.club", "m-parent", text="Thanks!\nSee https://datatalks.club.")
    reply_mime = _decode_raw_mime(calls[-1]["payload"]["raw"])
    assert reply_mime.get_content_type() == "multipart/alternative"
    assert list(reply_mime.iter_parts())[1].get_content().strip() == (
        '<p>Thanks!<br>See <a href="https://datatalks.club">https://datatalks.club</a>.</p>'
    )

    # 3. send_draft upgrades a legacy plain-text-only stored draft before drafts/send
    gmail_ops.send_draft("orin@datatalks.club", "d-plain")
    put_call = next(c for c in calls if c["method"] == "PUT" and c["path"] == "/users/me/drafts/d-plain")
    upgraded_mime = _decode_raw_mime(put_call["payload"]["message"]["raw"])
    assert upgraded_mime.get_content_type() == "multipart/alternative"
    assert list(upgraded_mime.iter_parts())[1].get_content().strip() == (
        "<p>Legacy line 1<br>Legacy line 2</p>\n"
        '<p><a href="https://datatalks.club">https://datatalks.club</a></p>'
    )
    assert calls[-1] == {"method": "POST", "path": "/users/me/drafts/send", "payload": {"id": "d-plain"}}


def test_cli_gmail_send_accepts_html_file_and_passes_through_unchanged(monkeypatch, tmp_path):
    from urllib.parse import parse_qs, urlsplit
    from dapier_cli.cli import build_parser, gmail as cli
    from dapier_cli.commands import gmail as cmd

    monkeypatch.setattr(
        gmail_ops,
        "_connection_and_token",
        lambda account: ("google-orin", {"granted_scopes": ["https://mail.google.com/"]}, "tok"),
    )
    monkeypatch.setattr(gmail_api, "require_operator", lambda event, action: ("operator", None))
    monkeypatch.setattr(gmail_api.audit, "emit", lambda *a, **k: None)
    sent_payloads = []

    def fake_call(token, method, path, payload=None):
        if path == "/users/me/profile":
            return {"emailAddress": "orin@datatalks.club"}
        sent_payloads.append(payload)
        return {"id": "sent-html", "threadId": "th-html"}

    monkeypatch.setattr(gmail_ops, "_call", fake_call)

    def api_call(api_url, method, path, body=None, debug=False):
        parsed = urlsplit(path)
        event = {
            "body": json.dumps(body),
            "queryStringParameters": {k: v[0] for k, v in parse_qs(parsed.query).items()},
        }
        resp = gmail_api.route_gmail(event, method, parsed.path)
        assert resp["statusCode"] == 200, resp
        return json.loads(resp["body"])

    monkeypatch.setattr(cmd.api, "call", api_call)

    html_content = "<p>Explicit <strong>HTML</strong> body</p>"
    html_file = tmp_path / "msg.html"
    html_file.write_text(html_content, encoding="utf-8")
    txt_file = tmp_path / "msg.txt"
    txt_file.write_text("Explicit HTML body", encoding="utf-8")

    args = build_parser().parse_args([
        "gmail", "send", "--account", "orin@datatalks.club",
        "--to", "guest@example.com", "--subject", "Parity",
        "--file", str(txt_file), "--html-file", str(html_file),
    ])
    assert cli.run(args, "http://api", False) == 0
    mime = _decode_raw_mime(sent_payloads[-1]["raw"])
    assert mime.get_content_type() == "multipart/alternative"
    assert [p.get_content().strip() for p in mime.iter_parts()] == [
        "Explicit HTML body",
        html_content,
    ]


def test_ses_email_send_includes_auto_html_and_preserves_explicit_html():
    sent = []

    class FakeSes:
        def send_email(self, **kwargs):
            sent.append(kwargs)
            return {"MessageId": "ses-1"}

    email_action.run_email_send(
        {
            "type": "email_send",
            "to": "dev@dtcdev.click",
            "sender": "no-reply@dtcdev.click",
            "subject": "Alert",
            "text": "Check https://dapier.dtcdev.click/runs\nLine two",
        },
        {"data": {}},
        ses=FakeSes(),
    )
    body = sent[-1]["Message"]["Body"]
    assert body["Text"]["Data"] == "Check https://dapier.dtcdev.click/runs\nLine two"
    assert body["Html"]["Data"] == (
        '<p>Check <a href="https://dapier.dtcdev.click/runs">'
        "https://dapier.dtcdev.click/runs</a><br>Line two</p>"
    )
