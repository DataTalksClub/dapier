"""GET /api/admin/livestreams/host-launch: the operator-only, rehearsal-only
redirect into a Zoom meeting's host seat. The host link reaches only the
Location header of a no-store redirect; never a body, audit record or error."""

import json
import time
from urllib.parse import parse_qs, urlparse

import boto3
import pytest

from src.dapier.api import admin
from src.dapier.api.admin import livestream_host
from src.dapier.api.agent import common, livestream_ops
from src.dapier.auth import actors, session

PATH = "/api/admin/livestreams/host-launch"
REHEARSAL = "3e9f4501-0ee5-45e3-9b45-61ace8143862"
MEETING = "89574994649"
REAL_MEETING = "81234567890"
HOST_LINK = f"https://us06web.zoom.us/s/{MEETING}?zak=host-launch-secret"
SECRETS = (HOST_LINK, "host-launch-secret", "zoom-access-private", "pass-secret", "join-secret")
QUERY = {"rehearsal": REHEARSAL, "meeting": MEETING, "connection": "zoom-api"}


class Zoom:
    def __init__(self):
        self.meetings = {}
        self.calls = []

    def add(self, meeting_id, agenda, start_url=HOST_LINK):
        self.meetings[meeting_id] = {
            "id": int(meeting_id), "status": "waiting", "topic": "Synthetic rehearsal test",
            "agenda": agenda, "start_url": start_url, "password": "pass-secret",
            "join_url": f"https://zoom.us/j/{meeting_id}?pwd=join-secret"}

    def __call__(self, method, url, *, headers, body, timeout):
        self.calls.append((method, url))
        assert headers["authorization"] == "Bearer zoom-access-private"
        meeting = self.meetings.get(url.rsplit("/", 1)[1])
        if method != "GET" or meeting is None:
            return 404, b'{"code": 3001, "message": "Meeting does not exist."}'
        return 200, json.dumps(meeting).encode()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("OPERATOR_EMAILS", "op@datatalks.club")
    monkeypatch.setenv("CONNECTIONS_TABLE", "connections")
    monkeypatch.setenv("GRANTS_TABLE", "grants")
    monkeypatch.setattr(session, "_credentials", lambda: {"password": "session-secret"})
    connection = {"connection_id": "zoom-api", "provider": "zoom", "kind": "api",
                  "status": "connected", "scopes": ["meeting:read:meeting"],
                  "granted_scopes": ["meeting:read:meeting", "meeting:update:livestream"]}
    connections = {"zoom-api": connection,
                   "zoom-webhook": {"connection_id": "zoom-webhook", "provider": "zoom",
                                    "status": "connected", "scopes": []},
                   "youtube-dtc-livestream": {"connection_id": "youtube-dtc-livestream",
                                              "provider": "youtube", "status": "connected",
                                              "granted_scopes": ["meeting:read:meeting"]}}

    class Table:
        def get_item(self, **kwargs):
            item = connections.get(kwargs["Key"]["connection_id"])
            return {"Item": item} if item else {}

    class Dynamo:
        def Table(self, _name):
            return Table()

    monkeypatch.setattr(boto3, "resource", lambda service: Dynamo())
    monkeypatch.setattr(livestream_host.tokens, "get_access_token",
                        lambda item, **kw: ("zoom-access-private", {}))
    zoom = Zoom()
    monkeypatch.setattr(livestream_ops, "transport", zoom)
    audits = []
    monkeypatch.setattr(common.audit, "emit", lambda *a, **kw: audits.append((a, kw)))
    common.reset_rate_limits()

    def cookie(sub="op@datatalks.club"):
        return [f"dapier_session={session._sign({'sub': sub, 'subject': 'op-1', 'exp': int(time.time()) + 600})}"]

    def get(query=QUERY, cookies="operator", site="none"):
        headers = {"host": "dapier.example.test"}
        if site is not None:
            headers["sec-fetch-site"] = site
        event = {"requestContext": {"http": {"method": "GET", "path": PATH}},
                 "headers": headers, "queryStringParameters": query,
                 "cookies": cookie() if cookies == "operator" else (cookies or [])}
        response = admin.route(event, "GET", PATH)
        audit_text = json.dumps(audits, default=str)
        body_text = json.dumps({k: v for k, v in response.items() if k != "headers"})
        other_headers = json.dumps({k: v for k, v in response.get("headers", {}).items()
                                    if k != "location"})
        for value in SECRETS:
            assert value not in audit_text and value not in body_text and value not in other_headers
        if response["statusCode"] != 302 or "zoom.us" not in response["headers"].get("location", ""):
            assert "host-launch-secret" not in json.dumps(response)
        return response

    env = type("Env", (), {})()
    env.get, env.zoom, env.audits, env.cookie, env.connection = get, zoom, audits, cookie, connection
    return env


def _marked(env, meeting=MEETING, rehearsal=REHEARSAL, **kw):
    env.zoom.add(meeting, f"Rehearsal\ndtc-event-ref: dtc-rehearsal-{rehearsal}", **kw)


def test_operator_is_redirected_into_the_rehearsal_host_seat(env):
    _marked(env)
    response = env.get()
    assert response["statusCode"] == 302
    assert response["headers"] == {"location": HOST_LINK, "cache-control": "no-store",
                                   "referrer-policy": "no-referrer",
                                   "x-content-type-options": "nosniff"}
    assert response["body"] == ""
    # One read of the exact meeting: nothing started, written or deleted.
    assert env.zoom.calls == [("GET", f"https://api.zoom.us/v2/meetings/{MEETING}")]
    assert [(a[0], a[1], kw["outcome"]) for a, kw in env.audits] == [
        ("zoom-api", "livestream.host_launch", "ok")]
    # A click inside the console is same-origin and allowed too.
    assert env.get(site="same-origin")["statusCode"] == 302


def test_real_mismatched_and_unknown_meetings_are_refused(env):
    other = "00000000-0000-4000-8000-000000000000"
    env.zoom.add(REAL_MEETING, "dtc-event-ref: dtc-event-1234")
    _marked(env, meeting="81111111111", rehearsal=other)
    env.zoom.add("82222222222", "")
    env.zoom.add("83333333333", f"mentions dtc-rehearsal-{REHEARSAL} but no marker line")
    for meeting in (REAL_MEETING, "81111111111", "82222222222", "83333333333"):
        response = env.get({**QUERY, "meeting": meeting})
        assert response["statusCode"] == 409, meeting
        assert json.loads(response["body"])["error"] == "not_rehearsal_meeting"
        assert "location" not in response["headers"]
    # This rehearsal's meeting is not unlocked by naming another rehearsal.
    _marked(env)
    response = env.get({**QUERY, "rehearsal": other})
    assert response["statusCode"] == 409
    assert {kw["outcome"] for _, kw in env.audits} == {"refused"}


def test_unauthorized_actors_are_refused_before_zoom(env):
    _marked(env)
    signed_out = env.get(cookies=[])
    assert signed_out["statusCode"] == 302
    location = urlparse(signed_out["headers"]["location"])
    assert location.path == "/auth/login"
    assert parse_qs(location.query)["next"][0].startswith(PATH + "?rehearsal=")
    assert env.get(cookies=["dapier_session=forged"])["statusCode"] == 302
    assert env.get(cookies=env.cookie("someone@example.com"))["statusCode"] == 403
    # Operator agents are refused by the console role band.
    assert not actors.console_allowed("GET", PATH)
    assert env.zoom.calls == []


def test_cross_site_requests_get_a_confirm_page_without_calling_zoom(env):
    _marked(env)
    # A cross-site page, the hop back from sign-in, or a request without
    # fetch metadata gets an unframeable page with a same-origin link.
    for site in ("cross-site", "same-site", None):
        response = env.get({**QUERY, "rehearsal": REHEARSAL.upper()}, site=site)
        assert response["statusCode"] == 200
        assert response["headers"]["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response["headers"]["content-security-policy"]
        assert response["headers"]["cache-control"] == "no-store"
        assert (f'href="{PATH}?rehearsal={REHEARSAL}&amp;meeting={MEETING}'
                '&amp;connection=zoom-api"') in response["body"]
        assert "location" not in response["headers"]
    assert env.zoom.calls == [] and env.audits == []
    # The confirm page still needs an operator session and valid parameters.
    assert env.get(site="cross-site", cookies=env.cookie("someone@example.com"))["statusCode"] == 403
    assert env.get({**QUERY, "meeting": "<script>"}, site="cross-site")["statusCode"] == 400


def test_bad_parameters_and_connections_fail_closed(env):
    _marked(env)
    for query in ({**QUERY, "rehearsal": "not-a-uuid"},
                  {**QUERY, "rehearsal": REHEARSAL.replace("-", "")},
                  {**QUERY, "meeting": "123"}, {**QUERY, "meeting": f"{MEETING}/livestream"},
                  {**QUERY, "connection": "Zoom API"}, {"rehearsal": REHEARSAL, "meeting": MEETING},
                  None):
        assert env.get(query)["statusCode"] == 400, query
    assert env.get({**QUERY, "connection": "missing"})["statusCode"] == 404
    assert env.get({**QUERY, "connection": "zoom-webhook"})["statusCode"] == 404
    assert env.get({**QUERY, "connection": "youtube-dtc-livestream"})["statusCode"] == 404
    env.connection["granted_scopes"] = ["meeting:update:livestream"]
    assert json.loads(env.get()["body"])["error"] == "missing_scopes"
    env.connection["granted_scopes"] = ["meeting:read:meeting"]
    env.connection["status"] = "revoked"
    assert json.loads(env.get()["body"])["error"] == "not_connected"
    assert env.zoom.calls == []


def test_a_non_zoom_host_link_is_never_redirected_to(env):
    for link in ("https://evil.example/s/89574994649?zak=host-launch-secret",
                 "http://zoom.us/s/89574994649?zak=host-launch-secret",
                 "https://zoom.us.evil.example/s/89574994649?zak=host-launch-secret",
                 None):
        _marked(env, start_url=link)
        response = env.get()
        assert response["statusCode"] == 502
        assert json.loads(response["body"]) == {"error": "provider_error",
                                                "message": "Zoom unavailable."}


def test_zoom_errors_carry_the_status_only(env):
    env.zoom.meetings.clear()
    response = env.get()
    assert response["statusCode"] == 502
    assert json.loads(response["body"]) == {"error": "provider_error", "message": "Zoom HTTP 404."}
    assert env.audits[-1][1]["error"] == "Zoom HTTP 404"
    assert "Meeting does not exist" not in json.dumps(response)


def test_cli_prints_the_console_link_without_calling_the_api(monkeypatch, capsys):
    from dapier_cli import main
    from dapier_cli.commands import livestreams as cli_commands

    monkeypatch.setattr(cli_commands.api, "call", lambda *a, **kw: pytest.fail("no API call"))
    assert main.main(["--api-url", "https://dapier.example.test/", "livestreams",
                      "host-launch-link", "--rehearsal", REHEARSAL.upper(),
                      "--zoom-meeting-id", MEETING, "--zoom-connection", "zoom-api"]) == 0
    assert capsys.readouterr().out.strip() == (
        f"https://dapier.example.test{PATH}?rehearsal={REHEARSAL}&meeting={MEETING}"
        "&connection=zoom-api")
