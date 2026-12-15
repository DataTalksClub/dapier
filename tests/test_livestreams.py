"""The typed event-livestream broker (/api/agent/livestreams/*): grant and
scope gates, reconcile-before-create, reschedule, Zoom start gating,
marker-safe delete, and no stream secret in any response or audit record."""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from dapier_cli import commands, main
from src.dapier.api import agent as agent_api
from src.dapier.api.agent import livestream_ops
from src.dapier.auth import authz
from src.dapier.engine import history
from tests.test_agent_api import CONNECTION, _issue_token, configure, event

AGENT = "dtc-website-livestream"
INGEST = "rtmp://a.rtmp.youtube.com/live2"
STREAM_KEY = "abcd-efgh-ijkl-mnop-qrst"
START_URL = "https://zoom.us/s/999?zak=host-secret"
PASSCODE = "pass-secret-123"
JOIN_URL = "https://zoom.us/j/555?pwd=join-secret"
H323 = "h323-secret-777"
SECRETS = (INGEST, STREAM_KEY, START_URL, PASSCODE, JOIN_URL, H323, "join-secret",
           "yt-access-private", "zoom-access-private")
YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube"
ZOOM_SCOPES = ["meeting:read:meeting", "meeting:update:livestream",
               "meeting:update:livestream_status"]
ZOOM_MEETING_SCOPES = ["meeting:read:list_meetings", "meeting:write:meeting",
                       "meeting:update:meeting", "meeting:delete:meeting"]
REF = "dtc-event-1234"


class FakeProviders:
    """In-memory YouTube Live + Zoom, recording every call."""

    def __init__(self):
        self.broadcasts = {}
        self.streams = {}
        self.calls = []
        self.meeting_status = "waiting"
        self.zoom_livestream = None
        self.meetings = {}
        self.fail = None
        self.counter = 0
        self.thumbnail = None

    def _id(self, prefix):
        self.counter += 1
        return f"{prefix}{self.counter}"

    def _fail_body(self, default):
        """``fail`` is ``(url fragment, status[, body])``; the body, when given, is
        bytes or a JSON-serialisable object."""
        body = self.fail[2] if len(self.fail) > 2 else default
        return body if isinstance(body, bytes) else json.dumps(body).encode()

    def add_broadcast(self, broadcast_id, description, life="created", bound=None, published="2026-01-01"):
        self.broadcasts[broadcast_id] = {
            "id": broadcast_id,
            "snippet": {"title": "Old", "description": description,
                        "scheduledStartTime": "2026-12-20T17:00:00Z", "publishedAt": published},
            "status": {"lifeCycleStatus": life, "privacyStatus": "public"},
            "contentDetails": {"boundStreamId": bound} if bound else {},
        }

    def add_meeting(self, meeting_id, agenda, topic="Event title", start="2026-12-20T17:00:00Z",
                    duration=60, status="waiting", created="2026-01-01T00:00:00Z"):
        self.meetings[meeting_id] = {
            "id": int(meeting_id), "type": 2, "topic": topic, "start_time": start,
            "duration": duration, "timezone": "Europe/Berlin", "agenda": agenda,
            "status": status, "created_at": created, "join_url": JOIN_URL,
            "start_url": START_URL, "password": PASSCODE, "h323_password": H323}

    def _zoom(self, method, path, query, payload):
        if path == "/v2/users/me/meetings":
            if method == "POST":
                meeting_id = str(70000 + len(self.meetings) + 1)
                self.add_meeting(meeting_id, payload["agenda"], topic=payload["topic"],
                                 start=payload["start_time"], duration=payload["duration"],
                                 created="2026-12-10T00:00:00Z")
                return 201, json.dumps(self.meetings[meeting_id]).encode()
            assert query["type"] == "upcoming"
            # Two meetings per page to exercise pagination.
            items = sorted(self.meetings.values(), key=lambda item: item["id"])
            start = int(query.get("next_page_token") or 0)
            page = {"meetings": items[start:start + 2]}
            if start + 2 < len(items):
                page["next_page_token"] = str(start + 2)
            return 200, json.dumps(page).encode()
        meeting_id = path.split("/")[3]
        if path.endswith("/livestream"):
            self.zoom_livestream = payload
            return 204, b""
        if path.endswith("/status"):
            return 204, b""
        meeting = self.meetings.get(meeting_id)
        if method == "GET":
            if meeting is None:
                return 200, json.dumps({"id": int(meeting_id), "status": self.meeting_status,
                                        "start_url": START_URL, "password": PASSCODE,
                                        "join_url": JOIN_URL}).encode()
            return 200, json.dumps(meeting).encode()
        if meeting is None:
            return 404, b"{}"
        if method == "PATCH":
            meeting.update(topic=payload["topic"], start_time=payload["start_time"],
                           duration=payload["duration"], timezone=payload["timezone"])
            return 204, b""
        if method == "DELETE":
            del self.meetings[meeting_id]
            return 204, b""
        raise AssertionError(path)

    def add_stream(self, stream_id, title, published="2026-01-01"):
        self.streams[stream_id] = {
            "id": stream_id, "snippet": {"title": title, "publishedAt": published},
            "cdn": {"ingestionType": "rtmp",
                    "ingestionInfo": {"ingestionAddress": INGEST, "streamName": STREAM_KEY}},
            "status": {"streamStatus": "active", "healthStatus": {"status": "good"}},
        }

    def __call__(self, method, url, *, headers, body, timeout):
        if "/upload/youtube/v3/thumbnails/set" in url:
            assert headers["authorization"] == "Bearer yt-access-private"
            self.calls.append((method, url, {"content_type": headers["content-type"], "bytes": len(body)}))
            if self.fail and self.fail[0] in url:
                return self.fail[1], self._fail_body(b"{}")
            self.thumbnail = body
            video = parse_qs(urlparse(url).query)["videoId"][0]
            return 200, json.dumps({"items": [{"default": {"url": f"https://i.ytimg.com/vi/{video}/default.jpg"},
                                               "maxres": {"url": f"https://i.ytimg.com/vi/{video}/maxres.jpg"}}]}).encode()
        payload = json.loads(body) if body else None
        self.calls.append((method, url, deepcopy(payload)))
        if self.fail and self.fail[0] in url:
            return self.fail[1], self._fail_body({"error": {"message": f"echo {STREAM_KEY}"}})
        parsed = urlparse(url)
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        path = parsed.path
        if parsed.netloc == "api.zoom.us":
            assert headers["authorization"] == "Bearer zoom-access-private"
            return self._zoom(method, path, query, payload)
        assert headers["authorization"] == "Bearer yt-access-private"
        store = self.broadcasts if "liveBroadcasts" in path else self.streams
        if path.endswith("/bind"):
            broadcast = self.broadcasts[query["id"]]
            broadcast["contentDetails"]["boundStreamId"] = query["streamId"]
            return 200, json.dumps(broadcast).encode()
        if path.endswith("/transition"):
            broadcast = self.broadcasts[query["id"]]
            assert query["broadcastStatus"] == "complete"
            broadcast["status"]["lifeCycleStatus"] = "complete"
            return 200, json.dumps(broadcast).encode()
        if method == "GET":
            if "id" in query:
                items = [store[query["id"]]] if query["id"] in store else []
            else:
                assert query["mine"] == "true"
                items = list(store.values())
            return 200, json.dumps({"items": items}).encode()
        if method == "POST":
            item = dict(payload, id=self._id("b" if store is self.broadcasts else "s"))
            if store is self.broadcasts:
                item["status"] = dict(item["status"], lifeCycleStatus="created")
            else:
                item["cdn"] = dict(item["cdn"], ingestionInfo={
                    "ingestionAddress": INGEST, "streamName": STREAM_KEY})
                item["status"] = {"streamStatus": "active", "healthStatus": {"status": "good"}}
            store[item["id"]] = item
            return 200, json.dumps(item).encode()
        if method == "PUT":
            broadcast = store[payload["id"]]
            for part in ("snippet", "status", "contentDetails"):
                if part in payload:
                    broadcast[part].update(payload[part])
            return 200, json.dumps(broadcast).encode()
        if method == "DELETE":
            if store.pop(query["id"], None) is None:
                return 404, b"{}"
            return 204, b""
        raise AssertionError(url)


@pytest.fixture
def env(monkeypatch):
    youtube = {**CONNECTION, "connection_id": "youtube-dtc-livestream",
               "granted_scopes": [YOUTUBE_SCOPE]}
    zoom = {**CONNECTION, "connection_id": "zoom-api", "provider": "zoom", "kind": "api",
            "scopes": ZOOM_SCOPES, "granted_scopes": ZOOM_SCOPES + ZOOM_MEETING_SCOPES
            + ["user:read:user"]}
    grants = {}
    for connection_id in ("youtube-dtc-livestream", "zoom-api"):
        grantee = f"token:dtc-web#{AGENT}"
        grants[(connection_id, grantee)] = {
            "connection_id": connection_id, "grantee": grantee, "subject": "token:dtc-web",
            "agent": AGENT, "operations": ["livestream"]}
    tables = configure(monkeypatch, connections={"youtube-dtc-livestream": youtube, "zoom-api": zoom},
                       grants=grants)
    secret = _issue_token(tables, token_id="dtc-web", agent=AGENT)
    monkeypatch.setattr(agent_api.tokens, "get_access_token", lambda connection, **kw: (
        "zoom-access-private" if connection["provider"] == "zoom" else "yt-access-private", {}))
    fake = FakeProviders()
    monkeypatch.setattr(livestream_ops, "transport", fake)
    audits = []
    monkeypatch.setattr(agent_api.audit, "emit",
                        lambda *args, **kwargs: audits.append((args, kwargs)))

    def invoke(op, **fields):
        body = {"agent": AGENT, "youtube_connection_id": "youtube-dtc-livestream",
                "zoom_connection_id": "zoom-api", **fields}
        response = agent_api.route(event(body, token=secret), "POST", f"/api/agent/livestreams/{op}")
        text = json.dumps(response)
        audit_text = json.dumps(audits, default=str)
        for value in SECRETS:
            assert value not in text and value not in audit_text
        return response["statusCode"], json.loads(response["body"])

    env = type("Env", (), {})()
    env.invoke, env.fake, env.youtube, env.zoom, env.grants, env.audits = (
        invoke, fake, youtube, zoom, grants, audits)
    yield env
    for value in SECRETS:
        assert value not in json.dumps(audits, default=str)


def _prepare(env, **overrides):
    fields = {"event_ref": REF, "title": "Event title", "description": "About the event",
              "scheduled_start": "2026-12-20T18:00:00+01:00", "privacy": "public",
              "zoom_meeting_id": "999", **overrides}
    return env.invoke("prepare", **fields)


def test_livestream_is_a_grantable_operation():
    assert "livestream" in authz.OPERATIONS
    assert authz.validate_operations(["livestream"]) == ["livestream"]


def test_status_reports_readiness_and_missing_scopes(env):
    assert env.invoke("status") == (200, {
        "ready": True,
        "youtube": {"connected": True, "missing_scopes": []},
        "zoom": {"connected": True, "missing_scopes": []},
    })
    env.youtube["granted_scopes"] = ["https://www.googleapis.com/auth/youtube.readonly"]
    env.zoom["granted_scopes"] = ["meeting:read:meeting"]
    env.zoom["status"] = "ready"
    status, body = env.invoke("status")
    assert status == 200 and body["ready"] is False
    assert body["youtube"]["missing_scopes"] == [YOUTUBE_SCOPE]
    assert body["zoom"] == {"connected": False, "missing_scopes": ZOOM_SCOPES[1:]}
    assert env.fake.calls == []


def test_force_ssl_scope_satisfies_youtube(env):
    env.youtube["granted_scopes"] = ["https://www.googleapis.com/auth/youtube.force-ssl"]
    assert env.invoke("status")[1]["youtube"]["missing_scopes"] == []


def test_missing_scopes_refuse_every_op_before_provider_calls(env):
    env.youtube["granted_scopes"] = []
    env.zoom["granted_scopes"] = ["meeting:read:meeting"]
    for op, fields in (("prepare", {}), ("start", {}), ("check", {}), ("delete", {})):
        status, body = env.invoke(op, **fields)
        assert status == 409
        assert body["error"] == "missing_scopes"
        assert body["missing"] == {"youtube": [YOUTUBE_SCOPE], "zoom": ZOOM_SCOPES[1:]}
    assert env.fake.calls == []


def test_grant_required_on_both_connections(env):
    del env.grants[("zoom-api", f"token:dtc-web#{AGENT}")]
    status, body = env.invoke("status")
    assert status == 403 and body["error"] == "forbidden"
    assert env.invoke("status", agent="another-agent")[0] == 403


def test_prepare_creates_binds_and_configures_zoom(env):
    status, body = _prepare(env)
    assert status == 200, body
    assert body == {
        "broadcast_id": "b1", "stream_id": "s2",
        "watch_url": "https://www.youtube.com/watch?v=b1",
        "studio_url": "https://studio.youtube.com/video/b1/livestreaming",
        "life_cycle_status": "created", "privacy": "public",
        "scheduled_start": "2026-12-20T17:00:00Z", "zoom_meeting_id": "999",
        "zoom_meeting_created": False, "zoom_livestream_configured": True,
    }
    inserted = next(call for call in env.fake.calls
                    if call[0] == "POST" and "/liveBroadcasts?" in call[1])
    assert inserted[2] == {
        "snippet": {"title": "Event title",
                    "description": f"About the event\n\ndtc-event-ref: {REF}",
                    "scheduledStartTime": "2026-12-20T17:00:00Z"},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
        "contentDetails": {"enableAutoStart": True, "enableAutoStop": True, "enableDvr": True},
    }
    stream = next(call for call in env.fake.calls if call[0] == "POST" and "/liveStreams?" in call[1])
    assert stream[2] == {"snippet": {"title": f"dtc-event-ref {REF}"},
                         "cdn": {"ingestionType": "rtmp", "resolution": "variable",
                                 "frameRate": "variable"}}
    assert any("/liveBroadcasts/bind?" in call[1] and "streamId=s2" in call[1]
               for call in env.fake.calls)
    assert env.fake.zoom_livestream == {"stream_url": INGEST, "stream_key": STREAM_KEY,
                                        "page_url": "https://www.youtube.com/watch?v=b1"}
    assert env.audits[-1][0][1] == "livestream.prepare"
    assert env.audits[-1][1]["outcome"] == "ok"


def test_prepare_reconciles_instead_of_duplicating(env):
    first = _prepare(env)[1]
    inserts = sum(call[0] == "POST" and "bind" not in call[1] for call in env.fake.calls)
    second = _prepare(env)[1]
    again = sum(call[0] == "POST" and "bind" not in call[1] for call in env.fake.calls)
    assert second["broadcast_id"] == first["broadcast_id"]
    assert second["stream_id"] == first["stream_id"]
    assert again == inserts == 2
    assert not any(call[0] == "PUT" for call in env.fake.calls)


def test_prepare_reconcile_is_collision_safe(env):
    # A near-miss marker (another event's ref with our ref as prefix) and a
    # completed broadcast with our marker are never reused.
    env.fake.add_broadcast("other", f"x\ndtc-event-ref: {REF}-2")
    env.fake.add_broadcast("done", f"dtc-event-ref: {REF}", life="complete")
    env.fake.add_stream("foreign", f"dtc-event-ref {REF}-2")
    env.fake.add_broadcast("mine-new", f"intro\ndtc-event-ref: {REF}", published="2026-02-01")
    env.fake.add_broadcast("mine-old", f"intro\ndtc-event-ref: {REF}", published="2026-01-01")
    env.fake.add_stream("mystream", f"dtc-event-ref {REF}")
    # A given id that is not ours is ignored too.
    status, body = _prepare(env, broadcast_id="other", stream_id="foreign")
    assert status == 200
    assert (body["broadcast_id"], body["stream_id"]) == ("mine-old", "mystream")
    assert not any(call[0] == "POST" and "bind" not in call[1] for call in env.fake.calls)
    assert env.fake.broadcasts["other"]["snippet"]["title"] == "Old"


def test_prepare_reschedule_updates_broadcast(env):
    body = _prepare(env)[1]
    status, moved = _prepare(env, scheduled_start="2026-12-21T10:00:00Z", title="New title",
                             privacy="unlisted", broadcast_id=body["broadcast_id"],
                             stream_id=body["stream_id"])
    assert status == 200
    put = [call for call in env.fake.calls if call[0] == "PUT"]
    assert len(put) == 1
    assert put[0][1].endswith("part=id%2Csnippet%2Cstatus")
    assert put[0][2] == {"id": "b1", "snippet": {
        "title": "New title", "description": f"About the event\n\ndtc-event-ref: {REF}",
        "scheduledStartTime": "2026-12-21T10:00:00Z"}, "status": {"privacyStatus": "unlisted"}}
    assert moved["scheduled_start"] == "2026-12-21T10:00:00Z"
    assert moved["privacy"] == "unlisted"


def test_prepare_validates_input(env):
    assert _prepare(env, event_ref="Bad Ref")[0] == 400
    assert _prepare(env, scheduled_start="2026-12-20T18:00:00")[0] == 400
    assert _prepare(env, privacy="friends")[0] == 400
    assert _prepare(env, title="x" * 101)[0] == 400
    assert _prepare(env, zoom_meeting_id="12ab")[0] == 400
    assert env.fake.calls == []


def test_start_requires_started_meeting(env):
    body = _prepare(env)[1]
    ids = {"zoom_meeting_id": "999", "broadcast_id": body["broadcast_id"],
           "stream_id": body["stream_id"]}
    env.fake.calls.clear()
    status, refused = env.invoke("start", **ids)
    assert status == 409 and refused["error"] == "meeting_not_started"
    assert not any("/livestream" in call[1] for call in env.fake.calls)
    env.fake.meeting_status = "started"
    assert env.invoke("start", **ids) == (200, {"started": True, "meeting_status": "started"})
    patches = [call for call in env.fake.calls if call[0] == "PATCH"]
    assert patches[-2][1] == "https://api.zoom.us/v2/meetings/999/livestream"
    assert patches[-1] == ("PATCH", "https://api.zoom.us/v2/meetings/999/livestream/status",
                           {"action": "start", "settings": {"active_speaker_name": False}})


def test_check_reports_lifecycle_and_stream_health(env):
    body = _prepare(env)[1]
    env.fake.broadcasts["b1"]["status"]["lifeCycleStatus"] = "live"
    env.fake.broadcasts["b1"]["snippet"]["actualStartTime"] = "2026-12-20T17:01:00Z"
    assert env.invoke("check", broadcast_id=body["broadcast_id"]) == (200, {
        "life_cycle_status": "live", "stream_status": "active", "health_status": "good",
        "actual_start_time": "2026-12-20T17:01:00Z",
        "bound_stream_id": "s2", "enable_auto_start": True, "enable_auto_stop": True,
        "watch_url": "https://www.youtube.com/watch?v=b1", "privacy": "public"})
    status, missing = env.invoke("check", broadcast_id="nope")
    assert status == 404 and missing["error"] == "not_found"


def test_delete_only_marked_resources_and_refuses_live(env):
    env.fake.add_broadcast("foreign", "someone else's show")
    env.fake.add_stream("foreign-s", "my stream")
    status, body = env.invoke("delete", event_ref=REF, broadcast_id="foreign", stream_id="foreign-s")
    assert status == 200 and body == {"deleted": {"broadcast": False, "stream": False}}
    assert "foreign" in env.fake.broadcasts and "foreign-s" in env.fake.streams

    _prepare(env)
    env.fake.broadcasts["b1"]["status"]["lifeCycleStatus"] = "live"
    status, body = env.invoke("delete", event_ref=REF)
    assert status == 409 and body["error"] == "broadcast_live"
    assert "b1" in env.fake.broadcasts

    env.fake.broadcasts["b1"]["status"]["lifeCycleStatus"] = "ready"
    assert env.invoke("delete", event_ref=REF) == (200, {"deleted": {"broadcast": True, "stream": True}})
    assert set(env.fake.broadcasts) == {"foreign"} and set(env.fake.streams) == {"foreign-s"}


def test_provider_errors_carry_status_only(env):
    """A body without a reason token yields the status alone — none of its message text."""
    env.fake.fail = ("youtube", 403)
    status, body = _prepare(env)
    assert status == 502
    assert body == {"error": "provider_error",
                    "message": "YouTube liveBroadcasts.list returned HTTP 403.",
                    "reason": None, "retryable": False}
    assert env.audits[-1][1]["error"] == "YouTube liveBroadcasts.list HTTP 403"


def test_history_redacts_livestream_secret_names():
    redacted = history.redact({"stream_key": STREAM_KEY, "streamName": STREAM_KEY,
                               "ingestionAddress": INGEST, "stream_url": INGEST,
                               "start_url": START_URL, "passcode": PASSCODE, "title": "ok"}, [])
    assert redacted["title"] == "ok"
    for value in SECRETS:
        assert value not in json.dumps(redacted)


def test_cli_livestreams_posts_the_typed_body(monkeypatch):
    calls = []
    monkeypatch.setattr(commands.livestreams.api, "call",
                        lambda api_url, method, path, body=None, **kw: calls.append(
                            (method, path, body)) or {"ready": True})
    code = main.main(["--api-url", "https://dapier.example.test", "livestreams", "prepare",
                      "--agent", AGENT, "--youtube-connection", "youtube-dtc-livestream",
                      "--zoom-connection", "zoom-api", "--event-ref", REF, "--title", "T",
                      "--scheduled-start", "2026-12-20T17:00:00Z", "--zoom-meeting-id", "999"])
    assert code == 0
    assert calls == [("POST", "/api/agent/livestreams/prepare", {
        "agent": AGENT, "youtube_connection_id": "youtube-dtc-livestream",
        "zoom_connection_id": "zoom-api", "event_ref": REF, "zoom_meeting_id": "999",
        "title": "T", "description": "", "scheduled_start": "2026-12-20T17:00:00Z",
        "privacy": "public"})]
    calls.clear()
    assert main.main(["livestreams", "prepare", "--agent", AGENT, "--youtube-connection", "y",
                      "--zoom-connection", "z", "--event-ref", REF, "--title", "T",
                      "--scheduled-start", "2026-12-20T17:00:00Z", "--zoom-topic", "Topic",
                      "--zoom-start-time", "2026-12-20T17:00:00Z", "--zoom-duration", "90",
                      "--zoom-timezone", "Europe/Berlin"]) == 0
    assert "zoom_meeting_id" not in calls[0][2]
    assert calls[0][2]["zoom_create"] == {"topic": "Topic", "start_time": "2026-12-20T17:00:00Z",
                                          "duration_minutes": 90, "timezone": "Europe/Berlin"}
    calls.clear()
    assert main.main(["livestreams", "delete", "--agent", AGENT, "--youtube-connection", "y",
                      "--zoom-connection", "z", "--event-ref", REF,
                      "--zoom-meeting-id", "71"]) == 0
    assert calls[0][2]["zoom_meeting_id"] == "71" and "zoom_create" not in calls[0][2]
    calls.clear()
    assert main.main(["livestreams", "status", "--agent", AGENT, "--youtube-connection", "y",
                      "--zoom-connection", "z"]) == 0
    assert calls == [("POST", "/api/agent/livestreams/status",
                      {"agent": AGENT, "youtube_connection_id": "y", "zoom_connection_id": "z"})]


# --- Zoom meeting create / reconcile / delete ----------------------------

CREATE = {"topic": "Event title", "start_time": "2026-12-20T18:00:00+01:00",
          "duration_minutes": 60, "timezone": "Europe/Berlin"}
MARKER = f"dtc-event-ref: {REF}"


def _zoom_calls(env, method, suffix):
    return [call for call in env.fake.calls
            if call[0] == method and call[1].split("?")[0].endswith(suffix)]


def test_prepare_creates_marked_meeting_when_none_given(env):
    env.fake.add_meeting("61", "someone else's meeting")
    env.fake.add_meeting("62", f"note\n{MARKER}-2")
    env.fake.add_meeting("63", "x")
    status, body = _prepare(env, zoom_meeting_id=None, zoom_create=CREATE)
    assert status == 200, body
    assert body["zoom_meeting_id"] == "70004" and body["zoom_meeting_created"] is True
    # Every page of upcoming meetings was read before creating.
    lists = _zoom_calls(env, "GET", "/users/me/meetings")
    assert len(lists) == 2 and "next_page_token=2" in lists[1][1]
    assert _zoom_calls(env, "POST", "/users/me/meetings")[0][2] == {
        "type": 2, "topic": "Event title", "start_time": "2026-12-20T17:00:00Z", "duration": 60,
        "timezone": "Europe/Berlin", "agenda": MARKER,
        "settings": {"join_before_host": False, "waiting_room": True, "auto_recording": "none"}}
    assert env.fake.calls[-1][1] == "https://api.zoom.us/v2/meetings/70004/livestream"
    assert env.fake.zoom_livestream["stream_key"] == STREAM_KEY
    assert not _zoom_calls(env, "PATCH", "/meetings/70004")


def test_prepare_reuses_marked_meeting_without_duplicating(env):
    env.fake.add_meeting("61", "other")
    env.fake.add_meeting("62", "other")
    env.fake.add_meeting("68", f"intro\n{MARKER}", created="2026-02-01T00:00:00Z")
    env.fake.add_meeting("67", MARKER, created="2026-01-01T00:00:00Z")
    first = _prepare(env, zoom_meeting_id=None, zoom_create=CREATE)[1]
    second = _prepare(env, zoom_meeting_id=None, zoom_create=CREATE)[1]
    assert first["zoom_meeting_id"] == second["zoom_meeting_id"] == "67"
    assert first["zoom_meeting_created"] is True
    assert not _zoom_calls(env, "POST", "/users/me/meetings")
    assert not any(call[0] == "PATCH" and call[1].endswith("/meetings/67")
                   for call in env.fake.calls)
    # Sent back on a later prepare, the marked meeting is still reported as ours.
    third = _prepare(env, zoom_meeting_id="67", zoom_create=CREATE)[1]
    assert third["zoom_meeting_id"] == "67" and third["zoom_meeting_created"] is True


def test_prepare_reschedules_marked_meeting(env):
    env.fake.add_meeting("67", MARKER)
    moved = dict(CREATE, topic="New topic", start_time="2026-12-21T09:00:00Z",
                 duration_minutes=90)
    status, body = _prepare(env, zoom_meeting_id=None, zoom_create=moved)
    assert status == 200 and body["zoom_meeting_id"] == "67"
    patches = [call for call in env.fake.calls
               if call[0] == "PATCH" and call[1].endswith("/meetings/67")]
    assert patches == [("PATCH", "https://api.zoom.us/v2/meetings/67", {
        "topic": "New topic", "start_time": "2026-12-21T09:00:00Z", "duration": 90,
        "timezone": "Europe/Berlin"})]
    assert env.fake.meetings["67"]["duration"] == 90


def test_prepare_never_reschedules_a_caller_meeting(env):
    env.fake.add_meeting("55", "Card meeting", topic="Card topic")
    status, body = _prepare(env, zoom_meeting_id="55",
                            zoom_create=dict(CREATE, topic="Different"))
    assert status == 200
    assert (body["zoom_meeting_id"], body["zoom_meeting_created"]) == ("55", False)
    assert env.fake.meetings["55"]["topic"] == "Card topic"
    assert not _zoom_calls(env, "GET", "/users/me/meetings")


def test_prepare_meeting_never_returns_host_links(env):
    # The fake returns join_url/start_url/password/h323 on every meeting read;
    # env.invoke asserts none reaches the response or an audit record.
    env.fake.add_meeting("67", MARKER)
    status, body = _prepare(env, zoom_meeting_id=None, zoom_create=CREATE)
    assert status == 200
    assert set(body) == {"broadcast_id", "stream_id", "watch_url", "studio_url",
                         "life_cycle_status", "privacy", "scheduled_start", "zoom_meeting_id",
                         "zoom_meeting_created", "zoom_livestream_configured"}
    redacted = json.dumps(history.redact({"join_url": JOIN_URL, "h323_password": H323,
                                          "start_url": START_URL, "host_key": "123456"}, []))
    for value in (JOIN_URL, H323, START_URL, "123456"):
        assert value not in redacted


def test_prepare_zoom_create_validation(env):
    assert _prepare(env, zoom_meeting_id=None)[0] == 400
    for bad in ({"topic": "x" * 201}, {"topic": " "}, {"start_time": "2026-12-20T18:00:00"},
                {"duration_minutes": 14}, {"duration_minutes": 481}, {"duration_minutes": "60"},
                {"duration_minutes": True}, {"timezone": "Mars/Base"}, {"timezone": "../etc"}):
        status, body = _prepare(env, zoom_meeting_id=None, zoom_create=dict(CREATE, **bad))
        assert status == 400 and body["error"] == "invalid_request", bad
    assert _prepare(env, zoom_meeting_id=None, zoom_create="soon")[0] == 400
    assert env.fake.calls == []


def test_meeting_scopes_are_gated(env):
    env.zoom["granted_scopes"] = ZOOM_SCOPES
    status, body = _prepare(env, zoom_meeting_id=None, zoom_create=CREATE)
    assert status == 409 and body["error"] == "missing_scopes"
    assert body["missing"] == {"youtube": [], "zoom": sorted(ZOOM_MEETING_SCOPES[:3])}
    status, body = env.invoke("delete", event_ref=REF, zoom_meeting_id="67")
    assert status == 409 and body["missing"]["zoom"] == ["meeting:delete:meeting"]
    assert env.fake.calls == []
    # The caller-meeting flow keeps working with the base scopes.
    assert _prepare(env)[0] == 200


def test_delete_meeting_only_when_marked_and_waiting(env):
    env.fake.add_meeting("55", "Card meeting")
    env.fake.add_meeting("56", f"{MARKER}-2")
    env.fake.add_meeting("57", MARKER, status="started")
    env.fake.add_meeting("58", MARKER)
    for meeting_id in ("55", "56", "57", "404"):
        status, body = env.invoke("delete", event_ref=REF, zoom_meeting_id=meeting_id)
        assert status == 200 and body["zoom_meeting_deleted"] is False, meeting_id
    assert set(env.fake.meetings) == {"55", "56", "57", "58"}
    assert not any(call[0] == "DELETE" and "zoom" in call[1] for call in env.fake.calls)
    status, body = env.invoke("delete", event_ref=REF, zoom_meeting_id="58")
    assert status == 200 and body["zoom_meeting_deleted"] is True
    assert set(env.fake.meetings) == {"55", "56", "57"}
    assert env.invoke("delete", event_ref=REF) == (
        200, {"deleted": {"broadcast": False, "stream": False}})


def test_stream_discovery_lists_titles_only_then_reads_the_match():
    ops = livestream_ops

    calls = []
    marker = ops.stream_title("dtc-event-x")

    def fake_yt(method, path, token, query, payload=None):
        calls.append((method, path, dict(query)))
        if query.get("mine"):
            return {"items": [{"id": "other", "snippet": {"title": "someone else"}},
                              {"id": "ours", "snippet": {"title": marker}}]}
        return {"items": [{"id": query["id"], "snippet": {"title": marker}, "cdn": {}}]}

    original = ops._yt
    ops._yt = fake_yt
    try:
        stream = ops.find_stream("t", "dtc-event-x")
    finally:
        ops._yt = original
    assert stream["id"] == "ours"
    listed = [query for _, _, query in calls if query.get("mine")]
    assert listed and all(query["part"] == "id,snippet" for query in listed)
    reads = [query for _, _, query in calls if not query.get("mine")]
    assert reads == [{"part": ops.STREAM_PARTS, "id": "ours"}]


def test_provider_failure_names_the_api_action_only():
    ops = livestream_ops

    assert ops._yt_action("POST", "liveStreams") == "liveStreams.insert"
    assert ops._yt_action("POST", "liveBroadcasts/bind") == "liveBroadcasts.bind"
    assert str(ops.ProviderFailure("YouTube", 500, "liveStreams.list")) == (
        "YouTube liveStreams.list returned HTTP 500"
    )


# --- thumbnail -------------------------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _thumbnail(env, image=PNG, content_type="image/png", **overrides):
    import base64
    fields = {"event_ref": REF, "broadcast_id": "b1", "content_type": content_type,
              "image_b64": base64.b64encode(image).decode(), **overrides}
    return env.invoke("thumbnail", **fields)


def test_thumbnail_uploads_the_event_image_to_the_marked_broadcast(env):
    _prepare(env)
    status, body = _thumbnail(env)
    assert status == 200, body
    assert body == {"thumbnail_set": True, "broadcast_id": "b1", "bytes": len(PNG),
                    "thumbnail_url": "https://i.ytimg.com/vi/b1/maxres.jpg"}
    assert env.fake.thumbnail == PNG
    call = next(c for c in env.fake.calls if "thumbnails/set" in c[1])
    assert call[2]["content_type"] == "image/png" and "videoId=b1" in call[1]
    assert env.audits[-1][0][1] == "livestream.thumbnail" and env.audits[-1][1]["outcome"] == "ok"


def test_thumbnail_never_touches_an_unmarked_broadcast(env):
    env.fake.add_broadcast("b9", "someone else's stream")
    status, body = _thumbnail(env, broadcast_id="b9")
    assert status == 404, body
    assert env.fake.thumbnail is None


def _poster_fields(image=PNG, content_type="image/png"):
    import base64
    return {"content_type": content_type, "image_b64": base64.b64encode(image).decode()}


def test_prepare_creates_the_broadcast_with_its_cover(env):
    status, body = _prepare(env, **_poster_fields())
    assert status == 200, body
    assert body["thumbnail"] == {"set": True, "bytes": len(PNG),
                                 "thumbnail_url": "https://i.ytimg.com/vi/b1/maxres.jpg"}
    assert (body["broadcast_id"], body["stream_id"], body["zoom_livestream_configured"]) == (
        "b1", "s2", True)
    assert env.fake.thumbnail == PNG
    # Right after the new broadcast is bound, before the stream is handed to Zoom.
    order = [call[1] for call in env.fake.calls]
    cover = next(i for i, url in enumerate(order) if "thumbnails/set" in url)
    assert "videoId=b1" in order[cover]
    assert any("/liveBroadcasts/bind?" in url for url in order[:cover])
    assert not any("/livestream" in url for url in order[:cover])
    assert env.audits[-1][0][1] == "livestream.prepare" and env.audits[-1][1]["outcome"] == "ok"


def test_prepare_reports_a_refused_cover_without_failing_the_stream(env):
    env.fake.fail = ("thumbnails/set", 403, youtube_error("forbidden"))
    status, body = _prepare(env, **_poster_fields())
    assert status == 200, body
    assert body["thumbnail"] == {"set": False, "status": 403, "reason": "forbidden"}
    assert (body["broadcast_id"], body["stream_id"], body["zoom_livestream_configured"]) == (
        "b1", "s2", True)
    assert env.fake.zoom_livestream["stream_key"] == STREAM_KEY
    recorded = [(entry[0][1], entry[1]["outcome"], entry[1].get("error")) for entry in env.audits]
    # prepare is recorded on both connections; the refused cover on the YouTube one.
    assert recorded == [("livestream.prepare", "ok", None)] * 2 + [
        ("livestream.thumbnail", "error", "YouTube thumbnails.set HTTP 403 (forbidden)")]


def test_prepare_rejects_a_bad_poster_before_any_provider_call(env):
    for fields in (_poster_fields(image=b"not an image"),
                   _poster_fields(content_type="image/gif"),
                   _poster_fields(image=PNG + b"0" * (2 * 1024 * 1024)),
                   {"content_type": "image/png"}, {"image_b64": "AAAA"}):
        status, body = _prepare(env, **fields)
        assert status == 400 and body["error"] == "invalid_request", fields
    assert env.fake.calls == [] and env.fake.thumbnail is None


def test_cli_livestreams_sends_the_cover(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(commands.livestreams.api, "call",
                        lambda api_url, method, path, body=None, **kw: calls.append(
                            (method, path, body)) or {"thumbnail_set": True})
    poster = tmp_path / "poster.png"
    poster.write_bytes(PNG)
    common = ["--agent", AGENT, "--youtube-connection", "youtube-dtc-livestream",
              "--zoom-connection", "zoom-api", "--event-ref", REF]
    prepare = ["--title", "T", "--scheduled-start", "2026-12-20T17:00:00Z", "--zoom-meeting-id", "999"]
    assert main.main(["--api-url", "https://dapier.example.test", "livestreams", "prepare",
                      *common, *prepare, "--image", str(poster)]) == 0
    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/api/agent/livestreams/prepare")
    assert body["content_type"] == "image/png"
    import base64
    assert base64.b64decode(body["image_b64"]) == PNG

    assert main.main(["livestreams", "thumbnail", *common, "--broadcast-id", "b1",
                      "--image", str(poster)]) == 0
    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/api/agent/livestreams/thumbnail")
    assert base64.b64decode(body["image_b64"]) == PNG and body["broadcast_id"] == "b1"
    assert "zoom_create" not in body and "title" not in body

    # An unusable poster stops the command before anything is sent.
    before = len(calls)
    for name, text in (("cover.gif", b"GIF89a"), ("big.png", b"\x89PNG" + b"0" * (2 * 1024 * 1024))):
        (tmp_path / name).write_bytes(text)
    with pytest.raises(SystemExit, match="must be a .png or .jpg"):
        main.main(["livestreams", "thumbnail", *common, "--broadcast-id", "b1",
                   "--image", str(tmp_path / "cover.gif")])
    with pytest.raises(SystemExit, match="at most 2 MB"):
        main.main(["livestreams", "thumbnail", *common, "--broadcast-id", "b1",
                   "--image", str(tmp_path / "big.png")])
    with pytest.raises(SystemExit, match="Cannot read"):
        main.main(["livestreams", "thumbnail", *common, "--broadcast-id", "b1",
                   "--image", str(tmp_path / "missing.png")])
    assert len(calls) == before


def test_thumbnail_rejects_bad_images(env):
    _prepare(env)
    assert _thumbnail(env, image=b"not an image")[0] == 400
    assert _thumbnail(env, image=PNG + b"0" * (2 * 1024 * 1024))[0] == 400
    assert _thumbnail(env, content_type="image/gif")[0] == 400
    assert _thumbnail(env, image_b64="!!!")[0] == 400
    assert env.fake.thumbnail is None


def test_thumbnail_provider_failure_is_loud_with_status_only(env):
    _prepare(env)
    env.fake.fail = ("thumbnails/set", 403)
    status, body = _thumbnail(env)
    assert status == 502 and "thumbnails.set" in body["message"] and "403" in body["message"]


def youtube_error(reason, message=None):
    return {"error": {"code": 403, "message": message or f"echo {STREAM_KEY}",
                      "errors": [{"domain": "youtube", "reason": reason, "message": f"echo {STREAM_KEY}"}]}}


def test_provider_failure_reports_the_bare_reason_and_whether_to_retry(env):
    _prepare(env)
    refused = ("thumbnails/set", 403, youtube_error("forbidden", "The user doesn't have permission"))
    env.fake.fail = refused
    status, body = _thumbnail(env)
    assert status == 502 and body["error"] == "provider_error"
    assert body["message"] == "YouTube thumbnails.set returned HTTP 403 (forbidden)."
    assert body["reason"] == "forbidden" and body["retryable"] is False
    action, kwargs = env.audits[-1][0][1], env.audits[-1][1]
    assert action == "livestream.thumbnail" and kwargs["outcome"] == "error"
    assert kwargs["error"] == "YouTube thumbnails.set HTTP 403 (forbidden)"

    # Only an unreachable provider, a 5xx or a 429 leave a retry open.
    for fail, retryable in ((("thumbnails/set", 503, youtube_error("backendError")), True),
                            (("thumbnails/set", 429, youtube_error("uploadRateLimitExceeded")), True)):
        env.fake.fail = fail
        assert _thumbnail(env)[1]["retryable"] is retryable
    env.fake.fail = None
    status, body = _thumbnail(env)
    assert status == 200

    # The same report for every YouTube call: the action that failed is named.
    env.fake.fail = ("liveBroadcasts?", 403, youtube_error("quotaExceeded"))
    status, body = env.invoke("check", broadcast_id="b1")
    assert status == 502 and body["reason"] == "quotaExceeded" and body["retryable"] is False
    assert body["message"] == "YouTube liveBroadcasts.list returned HTTP 403 (quotaExceeded)."


def test_provider_failure_keeps_nothing_but_a_bare_reason_token(env):
    _prepare(env)
    for body in (youtube_error(f"forbidden {STREAM_KEY}"),   # not a bare token
                 youtube_error(""),                           # empty
                 youtube_error("x" * 64),                     # too long
                 {"error": {"message": f"echo {STREAM_KEY}"}},  # no reason at all
                 {"error": "echo " + STREAM_KEY},             # not the documented shape
                 b"<html>echo " + STREAM_KEY.encode() + b"</html>",  # not JSON
                 b"\xff\xfe\x00binary"):
        env.fake.fail = ("thumbnails/set", 403, body)
        status, result = _thumbnail(env)
        assert status == 502 and result["message"] == "YouTube thumbnails.set returned HTTP 403."
        assert not result.get("reason") and result["retryable"] is False
    # Several reasons are reported once each, in order, as a short list.
    env.fake.fail = ("thumbnails/set", 400, {"error": {"errors": [
        {"reason": "invalidImage"}, {"reason": "invalidImage"}, {"reason": "mediaBodyRequired"},
        {"reason": "fourth"}, {"reason": "fifth"}]}})
    assert _thumbnail(env)[1]["reason"] == "invalidImage,mediaBodyRequired,fourth"


def test_default_transport_error_body_yields_the_reason(monkeypatch):
    import io
    import urllib.error
    from src.dapier.engine.actions import base

    def refuse(method, url, *, headers, body, timeout):
        raise urllib.error.HTTPError(url, 403, "Forbidden", {},
                                     io.BytesIO(json.dumps(youtube_error("forbidden")).encode()))

    monkeypatch.setattr(livestream_ops, "transport", None)
    monkeypatch.setattr(base, "_default_transport", refuse)
    with pytest.raises(livestream_ops.ProviderFailure) as caught:
        livestream_ops._yt("GET", "liveBroadcasts", "t", {"part": "id"})
    assert (caught.value.status, caught.value.reason) == (403, "forbidden")
    assert str(caught.value) == "YouTube liveBroadcasts.list returned HTTP 403 (forbidden)"

    def lose(method, url, *, headers, body, timeout):
        raise TimeoutError("no answer")

    monkeypatch.setattr(base, "_default_transport", lose)
    with pytest.raises(livestream_ops.ProviderFailure) as caught:
        livestream_ops._yt("GET", "liveBroadcasts", "t", {"part": "id"})
    assert (caught.value.status, caught.value.reason) == (None, None)


@pytest.fixture
def retry_request(env):
    ref = "dtc-rehearsal-3e9f4501-0ee5-45e3-9b45-61ace8143862"
    marker = livestream_ops.broadcast_marker(ref)
    env.fake.add_meeting("123456789", marker)
    env.fake.add_broadcast("original", marker, life="ready", bound="original_stream")
    env.fake.add_stream("original_stream", livestream_ops.stream_title(ref))
    env.fake.broadcasts["original"]["status"]["privacyStatus"] = "unlisted"
    env.fake.broadcasts["original"]["contentDetails"]["enableAutoStart"] = True
    env.fake.streams["original_stream"]["status"]["streamStatus"] = "ready"
    return {"event_ref": ref, "zoom_meeting_id": "123456789", "broadcast_id": "original",
            "stream_id": "original_stream"}


def test_retry_reads_exact_resources_and_only_starts_after_zoom_host(env, retry_request):
    status, result = env.invoke("retry-check", **retry_request)
    assert status == 200 and result["started"] is False
    assert {key: result[key] for key in ("zoom_meeting_id", "broadcast_id", "stream_id")} == {
        key: retry_request[key] for key in ("zoom_meeting_id", "broadcast_id", "stream_id")
    }
    assert result["privacy"] == "unlisted" and result["life_cycle_status"] == "ready"
    start_before = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    status, result = env.invoke("retry-start", start_before=start_before, **retry_request)
    assert status == 409 and result["error"] == "meeting_not_started"
    assert all(method == "GET" for method, *_ in env.fake.calls)

    env.fake.meetings["123456789"]["status"] = "started"
    status, result = env.invoke("retry-start", start_before=start_before, **retry_request)
    assert status == 200 and result["started"] is True
    writes = [(method, url) for method, url, _ in env.fake.calls if method != "GET"]
    assert writes == [
        ("PATCH", "https://api.zoom.us/v2/meetings/123456789/livestream"),
        ("PATCH", "https://api.zoom.us/v2/meetings/123456789/livestream/status"),
    ]
    assert env.fake.zoom_livestream["page_url"] == "https://www.youtube.com/watch?v=original"
    assert env.fake.broadcasts["original"]["contentDetails"]["boundStreamId"] == "original_stream"
    assert env.fake.broadcasts["original"]["status"]["privacyStatus"] == "unlisted"


@pytest.mark.parametrize("drift", ["public", "complete", "started", "binding", "meeting", "stream", "real-event"])
def test_retry_check_refuses_provider_drift_and_real_events(env, retry_request, drift):
    broadcast = env.fake.broadcasts["original"]
    if drift == "public":
        broadcast["status"]["privacyStatus"] = "public"
    elif drift == "complete":
        broadcast["status"]["lifeCycleStatus"] = "complete"
    elif drift == "started":
        broadcast["snippet"]["actualStartTime"] = "2026-12-15T03:00:00Z"
    elif drift == "binding":
        broadcast["contentDetails"]["boundStreamId"] = "other"
    elif drift == "meeting":
        env.fake.meetings["123456789"]["agenda"] = "A real meeting"
    elif drift == "stream":
        env.fake.streams.pop("original_stream")
    elif drift == "real-event":
        retry_request["event_ref"] = REF
    status, _ = env.invoke("retry-check", **retry_request)
    assert status == (400 if drift == "real-event" else 409)
    assert all(method == "GET" for method, *_ in env.fake.calls)


@pytest.mark.parametrize("refusal", ["expired", "public"])
def test_retry_start_rechecks_deadline_and_privacy_before_writes(env, retry_request, refusal):
    env.fake.meetings["123456789"]["status"] = "started"
    start_before = datetime.now(timezone.utc)
    if refusal == "public":
        start_before += timedelta(minutes=5)
        env.fake.broadcasts["original"]["status"]["privacyStatus"] = "public"
    status, result = env.invoke("retry-start", start_before=start_before.isoformat(), **retry_request)
    assert status == 409
    assert result["error"] == ("retry_expired" if refusal == "expired" else "privacy_mismatch")
    assert all(method == "GET" for method, *_ in env.fake.calls)


def test_retry_does_not_send_start_if_deadline_passes_during_zoom_configuration(
    env, retry_request, monkeypatch
):
    env.fake.meetings["123456789"]["status"] = "started"
    before = datetime.now(timezone.utc).replace(microsecond=0)
    deadline = before + timedelta(seconds=1)

    class Clock(datetime):
        ticks = iter((before, deadline))

        @classmethod
        def now(cls, tz=None):
            return next(cls.ticks)

    monkeypatch.setattr(livestream_ops, "datetime", Clock)
    status, result = env.invoke("retry-start", start_before=deadline.isoformat(), **retry_request)
    assert status == 409 and result["error"] == "retry_expired"
    assert [(method, url) for method, url, _ in env.fake.calls if method != "GET"] == [
        ("PATCH", "https://api.zoom.us/v2/meetings/123456789/livestream")
    ]


def _managed_unlisted(env):
    status, body = _prepare(env, managed_recovery=True, privacy="unlisted")
    assert status == 200 and body["managed_recovery"] is True, body
    broadcast, stream = body["broadcast_id"], body["stream_id"]
    fields = {"event_ref": REF, "broadcast_id": broadcast, "stream_id": stream,
              "zoom_meeting_id": "999", "privacy": "unlisted"}
    return fields, env.fake.broadcasts[broadcast], env.fake.streams[stream]


def test_managed_unlisted_lifecycle_uses_same_binding_and_preserves_recording(env):
    fields, broadcast, stream = _managed_unlisted(env)
    read = env.invoke("check", **fields)[1]
    assert read["privacy"] == "unlisted"
    assert read["enable_auto_start"] is True and read["enable_auto_stop"] is False
    assert read["bound_stream_id"] == fields["stream_id"]
    broadcast["status"]["lifeCycleStatus"] = "live"
    env.fake.meeting_status = "started"
    stream["status"] = {"streamStatus": "inactive", "healthStatus": {"status": "noData"}}
    start_index = len(env.fake.calls)
    assert env.invoke("recovery-check", **fields)[1]["stream_status"] == "inactive"
    assert env.invoke("recover", **fields)[1]["restart_requested"] is True
    assert [data for method, url, data in env.fake.calls[start_index:]
            if method == "PATCH" and "/meetings/999/livestream/status" in url] == [
        {"action": "start", "settings": {"active_speaker_name": False}},
    ]
    assert env.fake.zoom_livestream["page_url"] == read["watch_url"]
    assert env.invoke("recovery-check", **fields)[1]["stream_status"] == "inactive"
    stream["status"] = {"streamStatus": "active", "healthStatus": {"status": "good"}}
    assert env.invoke("recovery-check", **fields)[1]["stream_status"] == "active"
    assert "restart_requested" not in env.invoke("recover", **fields)[1]

    assert env.invoke("finish", **fields) == (200, {"life_cycle_status": "complete", "finished": True})
    assert env.invoke("finish", **fields)[1]["finished"] is True
    assert "restart_requested" not in env.invoke("recover", **fields)[1]
    assert not any(method == "DELETE" for method, _, _ in env.fake.calls)
    assert len(env.fake.broadcasts) == len(env.fake.streams) == 1
    assert env.invoke("check", **fields)[1]["watch_url"] == read["watch_url"]
    assert sum("/transition?" in url for _, url, _ in env.fake.calls) == 1


@pytest.mark.parametrize(("meeting", "stream_id", "error"), [
    ("waiting", "s2", "recovery_ineligible"),
    ("started", "other", "recovery_ineligible"),
    ("started", "s2", "restart_rejected"),
])
def test_managed_restart_refuses_inactive_wrong_binding_or_provider_rejection(
        env, meeting, stream_id, error):
    fields, broadcast, stream = _managed_unlisted(env)
    broadcast["status"]["lifeCycleStatus"] = "live"
    stream["status"] = {"streamStatus": "inactive"}
    env.fake.meeting_status = meeting
    fields["stream_id"] = stream_id
    if error == "restart_rejected":
        env.fake.fail = ("/livestream/status", 400)
    status, body = env.invoke("recover", **fields)
    assert status == 409 and body["error"] == error
    assert len(env.fake.broadcasts) == len(env.fake.streams) == 1


def test_adopt_upcoming_without_touching_binding_snippet_or_thumbnail(env):
    body = _prepare(env, privacy="unlisted")[1]
    fields = {"event_ref": REF, "privacy": "unlisted", "zoom_meeting_id": "999",
              "broadcast_id": body["broadcast_id"], "stream_id": body["stream_id"]}
    broadcast = env.fake.broadcasts[body["broadcast_id"]]
    broadcast["contentDetails"].update(enableEmbed=True, latencyPreference="low")
    env.fake.streams[body["stream_id"]]["status"]["streamStatus"] = "inactive"
    before = len(env.fake.calls)
    status, result = env.invoke("enable-recovery", **fields)
    assert status == 200 and result["managed_recovery"] is True
    writes = [(method, payload) for method, _, payload in env.fake.calls[before:]
              if method != "GET"]
    assert writes == [("PUT", {"id": body["broadcast_id"], "contentDetails": {
        "enableAutoStart": True, "enableAutoStop": False, "enableDvr": True,
        "enableEmbed": True, "latencyPreference": "low"}})]
    assert broadcast["contentDetails"]["boundStreamId"] == body["stream_id"]
    assert env.invoke("enable-recovery", **fields)[1]["managed_recovery"] is True
    assert sum(method == "PUT" for method, _, _ in env.fake.calls[before:]) == 1
    broadcast["status"]["lifeCycleStatus"] = "live"
    assert env.invoke("enable-recovery", **fields)[0] == 409
