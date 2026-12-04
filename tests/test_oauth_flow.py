import json
import urllib.parse
from botocore.exceptions import ClientError

from src.dapier.api import admin
import boto3
from src.dapier.connections import oauth_flow
from src.dapier.auth import session
from src.dapier.connections import credentials
from src.dapier.connections.providers import oauth_providers

CALLBACK_URL = "https://fixed.example.test/oauth/callback"
YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"


class ConnectionsTable:
    def __init__(self):
        self.items = {}

    def put_item(self, **kwargs):
        self.items[kwargs["Item"]["connection_id"]] = kwargs["Item"]

    def get_item(self, **kwargs):
        item = self.items.get(kwargs["Key"]["connection_id"])
        return {"Item": dict(item)} if item else {}

    def update_item(self, **kwargs):
        item = self.items[kwargs["Key"]["connection_id"]]
        item["last_consent"] = kwargs["ExpressionAttributeValues"][":record"]


class ExecutionsTable:
    def __init__(self):
        self.items = {}

    def put_item(self, **kwargs):
        if kwargs.get("ConditionExpression") and kwargs["Item"]["execution_id"] in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[kwargs["Item"]["execution_id"]] = kwargs["Item"]


class TokenResponse:
    def __init__(self, payload=None, status=200):
        self._payload = payload if payload is not None else {}
        self.status = status

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def configure(monkeypatch, token_payload=None, token_status=200,
                channel_payload=None, channel_status=200):
    connections = ConnectionsTable()
    executions = ExecutionsTable()
    stored = {}
    requests = []
    if channel_payload is None:
        channel_payload = {"items": [{"id": "UC1", "snippet": {"title": "Ch"}}]}

    class Dynamo:
        def Table(self, name):
            if name == "connections":
                return connections
            return executions

    def fake_urlopen(request, timeout=15):
        requests.append(request)
        if "youtube/v3/channels" in request.full_url:
            return TokenResponse(channel_payload, status=channel_status)
        return TokenResponse(token_payload, status=token_status)

    monkeypatch.setenv("CONNECTIONS_TABLE", "connections")
    monkeypatch.setenv("EXECUTIONS_TABLE", "executions")
    monkeypatch.setenv("OAUTH_CALLBACK_URL", CALLBACK_URL)
    monkeypatch.setattr("src.dapier.connections.providers.oauth_clients.stored_client",
                        lambda provider: {"client_id": "shared-client-id", "client_secret": "shared-client-secret"})
    monkeypatch.setattr(session, "_credentials", lambda: {"password": "session-secret"})
    monkeypatch.setattr(boto3, "resource", lambda service: Dynamo())
    monkeypatch.setattr(
        credentials, "get_credential", lambda credential_id: dict(stored[credential_id]),
    )
    monkeypatch.setattr(
        credentials, "put_credential",
        lambda credential_id, value, **kwargs: stored.__setitem__(credential_id, dict(value)),
    )
    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return connections, executions, stored, requests


def seed_connection(connections, **overrides):
    item = {
        "connection_id": "youtube-personal",
        "provider": "youtube",
        "display_name": "Personal YouTube",
        "scopes": [YOUTUBE_SCOPE],
        "granted_scopes": [],
        "expected_account_id": None,
        "verified_account_id": None,
        "account_title": None,
        "owner_subject": "subject-1",
        "credential_id": "oauth#youtube-personal",
        "status": "ready",
        "version": 1,
    }
    item.update(overrides)
    connections.items[item["connection_id"]] = item
    return item


def session_cookie(subject="subject-1"):
    import time as _time

    token = session._sign({"sub": "op@example.test", "subject": subject, "exp": int(_time.time()) + 3600})
    return f"dapier_session={token}"


def start_event(subject="subject-1", headers=None):
    return {
        "headers": headers or {"host": "fixed.example.test"},
        "cookies": [session_cookie(subject)],
    }


def start_flow(monkeypatch, connection_id="youtube-personal", **kwargs):
    connections, executions, stored, requests = configure(
        monkeypatch,
        token_payload={"access_token": "at", "refresh_token": "rt",
                       "expires_in": 3600, "scope": YOUTUBE_SCOPE},
    )
    seed_connection(connections)
    response = oauth_flow.oauth_start(start_event(**kwargs), connection_id)
    assert response["statusCode"] == 302
    return connections, executions, stored, requests, response


def callback_event(response, subject="subject-1"):
    from urllib.parse import parse_qs, urlparse

    query = parse_qs(urlparse(response["headers"]["location"]).query)
    state_cookie = response["cookies"][0].split(";", 1)[0]
    return {
        "cookies": [state_cookie, session_cookie(subject)],
        "queryStringParameters": {"code": "auth-code", "state": query["state"][0]},
    }


def test_start_uses_fixed_redirect_and_pkce(monkeypatch):
    _, _, _, _, response = start_flow(
        monkeypatch, headers={"host": "fixed.example.test", "x-forwarded-host": "evil.example.test"},
    )
    location = response["headers"]["location"]
    assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert urllib.parse.quote(CALLBACK_URL, safe="") in location
    assert "evil.example.test" not in location
    assert "code_challenge=" in location
    assert "code_challenge_method=S256" in location


def test_start_requires_configured_callback(monkeypatch):
    connections, _, _, _ = configure(monkeypatch)[:4]
    seed_connection(connections)
    monkeypatch.delenv("OAUTH_CALLBACK_URL")
    response = oauth_flow.oauth_start(start_event(), "youtube-personal")
    assert response["statusCode"] == 503


def test_callback_success_is_single_use(monkeypatch):
    connections, executions, stored, requests, response = start_flow(monkeypatch)
    event = callback_event(response)

    first = oauth_flow.oauth_callback(event)
    assert first["statusCode"] == 302
    assert first["headers"]["location"] == "/connections?oauth=connected"

    token_request = requests[0]
    sent = token_request.data.decode()
    assert "code_verifier=" in sent
    assert f"redirect_uri={urllib.parse.quote(CALLBACK_URL, safe='')}" in sent
    assert "client_id=shared-client-id" in sent
    assert "client_secret=shared-client-secret" in sent

    credential = stored["oauth#youtube-personal"]
    assert credential["access_token"] == "at"
    assert credential["refresh_token"] == "rt"
    assert "client_secret" not in credential
    assert "tokens" not in credential

    updated = connections.items["youtube-personal"]
    assert updated["status"] == "connected"
    assert updated["granted_scopes"] == [YOUTUBE_SCOPE]
    assert updated["connected_by"] == "subject-1"
    assert updated["verified_account_id"] == "UC1"
    assert updated["account_title"] == "Ch"
    assert any(key.startswith("oauth-state:") for key in executions.items)

    replay = oauth_flow.oauth_callback(event)
    assert replay["statusCode"] == 302
    assert replay["headers"]["location"] == "/connections?oauth=session_expired&connection=youtube-personal"


def test_callback_replaces_a_rejected_grant(monkeypatch):
    connections, _, stored, _, response = start_flow(monkeypatch)
    stored["oauth#youtube-personal"] = {
        "access_token": "at-old", "refresh_token": "rt-old", "expires_at": 1,
        "refresh_rejected": {"error": "invalid_grant", "at": "earlier"}}

    result = oauth_flow.oauth_callback(callback_event(response))

    assert result["headers"]["location"] == "/connections?oauth=connected"
    # The new grant carries no verdict from the one it replaces.
    assert "refresh_rejected" not in stored["oauth#youtube-personal"]
    assert stored["oauth#youtube-personal"]["refresh_token"] == "rt"


def test_callback_rejects_wrong_operator(monkeypatch):
    _, _, _, _, response = start_flow(monkeypatch)
    event = callback_event(response, subject="subject-2")
    result = oauth_flow.oauth_callback(event)
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=wrong_operator&connection=youtube-personal"


def test_callback_provider_denial_returns_to_connections(monkeypatch):
    _, _, stored, requests, response = start_flow(monkeypatch)
    event = callback_event(response)
    event["queryStringParameters"] = {
        "error": "access_denied&next=https://evil.example.test",
        "state": event["queryStringParameters"]["state"],
    }
    result = oauth_flow.oauth_callback(event)
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=access_denied&connection=youtube-personal"
    assert any("Max-Age=0" in cookie for cookie in result["cookies"])
    assert not stored
    assert not requests


def test_callback_ignores_request_host(monkeypatch):
    _, _, stored, _, response = start_flow(monkeypatch)
    event = callback_event(response)
    event["headers"] = {"host": "evil.example.test", "x-forwarded-host": "evil.example.test"}
    result = oauth_flow.oauth_callback(event)
    assert result["statusCode"] == 302
    assert stored["oauth#youtube-personal"]["access_token"] == "at"


def test_callback_provider_error_stores_nothing(monkeypatch):
    connections, _, stored, _ = configure(monkeypatch, token_payload={"error": "invalid_grant"}, token_status=400)
    seed_connection(connections)
    response = oauth_flow.oauth_start(start_event(), "youtube-personal")
    result = oauth_flow.oauth_callback(callback_event(response))
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=exchange_failed&connection=youtube-personal"
    assert "oauth#youtube-personal" not in stored
    assert connections.items["youtube-personal"]["status"] == "ready"


def test_callback_rejects_missing_scopes(monkeypatch):
    connections, _, _, _ = configure(
        monkeypatch,
        token_payload={"access_token": "at", "refresh_token": "rt",
                       "expires_in": 3600, "scope": "https://www.googleapis.com/auth/youtube.upload"},
    )
    seed_connection(connections)
    writes = []
    monkeypatch.setattr(
        credentials, "put_credential",
        lambda credential_id, value, **kwargs: writes.append(credential_id),
    )
    response = oauth_flow.oauth_start(start_event(), "youtube-personal")
    result = oauth_flow.oauth_callback(callback_event(response))
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=missing_scopes&connection=youtube-personal"
    assert writes == []
    assert connections.items["youtube-personal"]["status"] == "ready"
    report = connections.items["youtube-personal"]["last_consent"]
    assert report["outcome"] == "missing_scopes"
    assert report["missing"] and report["granted"] == ["https://www.googleapis.com/auth/youtube.upload"]
    assert "updated_at" not in connections.items["youtube-personal"] or \
        connections.items["youtube-personal"]["version"] == 1


ZOOM_REQUESTED = ["meeting:delete:meeting", "meeting:read:meeting", "user:read:user"]
ZOOM_GRANTED = "meeting:read:meeting user:read:user"


def zoom_flow(monkeypatch, *, previous=None, status="ready"):
    """A Zoom connection with a consent round ready to call back. The token
    endpoint grants every requested scope but ``meeting:delete:meeting``."""
    import urllib.request

    connections, executions, stored, requests = configure(monkeypatch)

    def zoom_urlopen(request, timeout=15):
        if "zoom.us/v2/users/me" in request.full_url:
            return TokenResponse({"id": "zoom-user-1", "first_name": "Ada"})
        return TokenResponse({"access_token": "at-new", "refresh_token": "rt-new",
                              "expires_in": 3600, "scope": ZOOM_GRANTED})

    monkeypatch.setattr(urllib.request, "urlopen", zoom_urlopen)
    seed_connection(
        connections,
        connection_id="zoom-api", provider="zoom", display_name="Zoom API",
        scopes=list(ZOOM_REQUESTED),
        granted_scopes=[] if previous is None else sorted(ZOOM_GRANTED.split()),
        status=status, credential_id="oauth#zoom-api",
    )
    if previous is not None:
        stored["oauth#zoom-api"] = dict(previous)
    response = oauth_flow.oauth_start(start_event(), "zoom-api")
    assert response["statusCode"] == 302
    return connections, executions, stored, requests, response


def zoom_callback(response):
    result = oauth_flow.oauth_callback(callback_event(response))
    assert result["statusCode"] == 302
    return result


def test_callback_keeps_zoom_pair_that_retires_the_stored_token(monkeypatch):
    previous = {"access_token": "at-old", "refresh_token": "rt-old",
                "expires_at": 1, "scope": ZOOM_GRANTED}
    connections, _, stored, _, response = zoom_flow(monkeypatch, previous=previous, status="connected")

    result = zoom_callback(response)

    assert result["headers"]["location"] == "/connections?oauth=missing_scopes&connection=zoom-api"
    # Zoom no longer accepts rt-old once it issued rt-new: keeping the old
    # pair would leave a connected-looking connection that cannot refresh.
    assert stored["oauth#zoom-api"]["refresh_token"] == "rt-new"
    assert stored["oauth#zoom-api"]["access_token"] == "at-new"
    item = connections.items["zoom-api"]
    assert item["status"] == "connected"
    assert item["verified_account_id"] == "zoom-user-1"
    assert item["granted_scopes"] == sorted(ZOOM_GRANTED.split())
    assert item["version"] == 2
    report = item["last_consent"]
    assert report["outcome"] == "missing_scopes"
    assert report["missing"] == ["meeting:delete:meeting"]
    assert report["stored"] is True


def test_callback_refuses_partial_first_zoom_consent(monkeypatch):
    connections, _, stored, _, response = zoom_flow(monkeypatch)

    result = zoom_callback(response)

    assert result["headers"]["location"] == "/connections?oauth=missing_scopes&connection=zoom-api"
    assert stored == {}
    item = connections.items["zoom-api"]
    assert item["status"] == "ready"
    assert item["version"] == 1
    assert "stored" not in item["last_consent"]


def test_callback_partial_zoom_grant_still_needs_the_bound_account(monkeypatch):
    previous = {"access_token": "at-old", "refresh_token": "rt-old",
                "expires_at": 1, "scope": ZOOM_GRANTED}
    connections, _, stored, _, response = zoom_flow(monkeypatch, previous=previous, status="connected")
    connections.items["zoom-api"]["expected_account_id"] = "zoom-user-2"

    result = zoom_callback(response)

    assert result["headers"]["location"] == "/connections?oauth=wrong_account&connection=zoom-api"
    assert stored["oauth#zoom-api"] == previous
    assert connections.items["zoom-api"]["version"] == 1


def test_callback_rejects_expired_state(monkeypatch):
    import time as _time

    configure(monkeypatch)
    stale = session._sign({"kind": "oauth", "connection_id": "x", "jti": "abc",
                         "redirect_uri": CALLBACK_URL, "exp": int(_time.time()) - 1})
    result = oauth_flow.oauth_callback({
        "cookies": [f"dapier_oauth_state={stale}"],
        "queryStringParameters": {"code": "c", "state": stale},
    })
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=session_expired"


def test_callback_rejects_wrong_provider_account(monkeypatch):
    connections, _, stored, _ = configure(
        monkeypatch,
        token_payload={"access_token": "at", "refresh_token": "rt",
                       "expires_in": 3600, "scope": YOUTUBE_SCOPE},
        channel_payload={"items": [{"id": "UCDvErgK0j5ur3aLgn6U-LqQ", "snippet": {"title": "DTC"}}]},
    )
    seed_connection(connections, expected_account_id="UC-personal")
    response = oauth_flow.oauth_start(start_event(), "youtube-personal")
    result = oauth_flow.oauth_callback(callback_event(response))
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=wrong_account&connection=youtube-personal"
    assert "oauth#youtube-personal" not in stored
    assert connections.items["youtube-personal"]["status"] == "ready"
    assert connections.items["youtube-personal"]["verified_account_id"] is None


def test_callback_fails_closed_when_verification_fails(monkeypatch):
    connections, _, stored, _ = configure(
        monkeypatch,
        token_payload={"access_token": "at", "refresh_token": "rt",
                       "expires_in": 3600, "scope": YOUTUBE_SCOPE},
        channel_payload={"error": {"code": 403, "message": "insufficient authentication scopes"}},
        channel_status=403,
    )
    seed_connection(connections)
    response = oauth_flow.oauth_start(start_event(), "youtube-personal")
    result = oauth_flow.oauth_callback(callback_event(response))
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=verification_failed&connection=youtube-personal"
    assert "oauth#youtube-personal" not in stored
    assert connections.items["youtube-personal"]["status"] == "ready"


def test_cookieless_cli_callback_succeeds(monkeypatch):
    import time as _time

    connections, executions, stored, _ = configure(
        monkeypatch,
        token_payload={"access_token": "at", "refresh_token": "rt",
                       "expires_in": 3600, "scope": YOUTUBE_SCOPE},
    )
    seed_connection(connections)
    state = session._sign({
        "kind": "oauth", "connection_id": "youtube-personal",
        "redirect_uri": CALLBACK_URL, "code_verifier": "verifier",
        "jti": "cli-flow-1", "operator_subject": "subject-1",
        "exp": int(_time.time()) + 600,
    })
    result = oauth_flow.oauth_callback({
        "cookies": [],
        "headers": {},
        "queryStringParameters": {"code": "auth-code", "state": state},
    })
    assert result["statusCode"] == 302
    assert connections.items["youtube-personal"]["status"] == "connected"
    assert connections.items["youtube-personal"]["connected_by"] == "subject-1"


def test_cookieless_callback_without_subject_is_rejected(monkeypatch):
    import time as _time

    configure(monkeypatch)
    state = session._sign({
        "kind": "oauth", "connection_id": "youtube-personal",
        "redirect_uri": CALLBACK_URL, "exp": int(_time.time()) + 600,
    })
    result = oauth_flow.oauth_callback({
        "cookies": [],
        "headers": {},
        "queryStringParameters": {"code": "auth-code", "state": state},
    })
    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=session_expired"


# --- Google connection scopes are honored, never widened -------------------------
#
# Re-consent and initial consent request and verify against the connection's own
# normalized scopes, never adding extra Gmail scopes such as gmail.settings from
# GMAIL_SCOPES (see oauth_providers.connection_grant_scopes).

GMAIL_READ_ONLY = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
GMAIL_SETTINGS = "https://www.googleapis.com/auth/gmail.settings"
WEBMASTERS = "https://www.googleapis.com/auth/webmasters"
DECLARED = sorted([GMAIL_READ_ONLY, GMAIL_SEND, GMAIL_MODIFY])


def seed_google_connection(connections, scopes=None):
    return seed_connection(
        connections,
        connection_id="google",
        provider="google",
        display_name="Google",
        scopes=scopes if scopes is not None else [GMAIL_READ_ONLY],
        credential_id="oauth#google",
    )


def gmail_token_payload(scope):
    return {"access_token": "at", "refresh_token": "rt", "expires_in": 3600,
            "scope": scope, "email": "me@gmail.test", "email_verified": True}


def gmail_location_scope(response):
    from urllib.parse import parse_qs, urlparse

    query = parse_qs(urlparse(response["headers"]["location"]).query)
    return query["scope"][0].split()


def test_gmail_consent_does_not_add_env_extras_or_unrequested_scopes(monkeypatch):
    connections = configure(
        monkeypatch, token_payload=gmail_token_payload(GMAIL_READ_ONLY))[0]
    seed_google_connection(connections)
    monkeypatch.setenv("GMAIL_SCOPES", GMAIL_SETTINGS)

    response = oauth_flow.oauth_start(start_event(), "google")

    assert response["statusCode"] == 302
    assert gmail_location_scope(response) == [GMAIL_READ_ONLY]


def test_gmail_consent_without_env_requests_only_stored_scopes(monkeypatch):
    connections = configure(
        monkeypatch, token_payload=gmail_token_payload(GMAIL_READ_ONLY))[0]
    seed_google_connection(connections)
    monkeypatch.delenv("GMAIL_SCOPES", raising=False)

    response = oauth_flow.oauth_start(start_event(), "google")

    assert response["statusCode"] == 302
    assert gmail_location_scope(response) == [GMAIL_READ_ONLY]


def test_non_gmail_consent_requests_exactly_the_stored_scopes(monkeypatch):
    connections = configure(
        monkeypatch, token_payload=gmail_token_payload(YOUTUBE_SCOPE))[0]
    seed_connection(connections)
    monkeypatch.setenv("GMAIL_SCOPES", GMAIL_SETTINGS)

    response = oauth_flow.oauth_start(start_event(), "youtube-personal")

    assert response["statusCode"] == 302
    assert gmail_location_scope(response) == [YOUTUBE_SCOPE]


def test_google_reconsent_without_gmail_modify_accepts_grant_covering_requested_scopes(monkeypatch):
    requested = sorted([GMAIL_READ_ONLY, GMAIL_SEND, WEBMASTERS])
    connections, _, stored, _ = configure(
        monkeypatch, token_payload=gmail_token_payload(" ".join(requested)))
    seed_google_connection(connections, scopes=requested)
    connections.items["google"]["status"] = "connected"
    connections.items["google"]["granted_scopes"] = sorted(requested + [GMAIL_MODIFY])
    monkeypatch.setenv("GMAIL_SCOPES", GMAIL_SETTINGS)

    response = oauth_flow.oauth_start(start_event(), "google")

    assert response["statusCode"] == 302
    assert gmail_location_scope(response) == requested
    assert GMAIL_MODIFY not in gmail_location_scope(response)

    result = oauth_flow.oauth_callback(callback_event(response))

    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=connected"
    assert connections.items["google"]["status"] == "connected"
    assert connections.items["google"]["granted_scopes"] == requested
    assert connections.items["google"]["verified_account_id"] == "me@gmail.test"


def test_gmail_callback_stores_superset_grant(monkeypatch):
    connections, _, stored, _ = configure(
        monkeypatch,
        token_payload=gmail_token_payload(
            " ".join(sorted([GMAIL_READ_ONLY, GMAIL_SEND, GMAIL_MODIFY]))))
    seed_google_connection(connections)
    monkeypatch.setenv("GMAIL_SCOPES", GMAIL_SETTINGS)
    response = oauth_flow.oauth_start(start_event(), "google")

    result = oauth_flow.oauth_callback(callback_event(response))

    assert result["statusCode"] == 302
    assert result["headers"]["location"] == "/connections?oauth=connected"
    assert connections.items["google"]["status"] == "connected"
    assert connections.items["google"]["granted_scopes"] == \
        sorted([GMAIL_READ_ONLY, GMAIL_SEND, GMAIL_MODIFY])
    assert connections.items["google"]["verified_account_id"] == "me@gmail.test"


# --- the scope policy's own unit tests (the glue lives in oauth_providers) --------


def test_effective_gmail_scopes_without_env_is_the_declaration(monkeypatch):
    monkeypatch.delenv("GMAIL_SCOPES", raising=False)
    assert oauth_providers.effective_gmail_scopes() == (
        GMAIL_READ_ONLY, GMAIL_SEND, GMAIL_MODIFY)


def test_gmail_declaration_includes_modify_for_mark_and_label():
    assert GMAIL_MODIFY in oauth_providers.GMAIL_SCOPES


def test_effective_gmail_scopes_env_extends_the_declaration(monkeypatch):
    monkeypatch.setenv("GMAIL_SCOPES", GMAIL_SETTINGS)
    assert oauth_providers.effective_gmail_scopes() == (
        GMAIL_READ_ONLY, GMAIL_SEND, GMAIL_MODIFY, GMAIL_SETTINGS)


def test_effective_gmail_scopes_parses_commas_whitespace_and_short_names(monkeypatch):
    monkeypatch.setenv(
        "GMAIL_SCOPES",
        "gmail.modify, https://www.googleapis.com/auth/gmail.settings\n"
        "\tgmail.labels gmail.delegates,gmail.filters")
    assert oauth_providers.effective_gmail_scopes() == (
        GMAIL_READ_ONLY, GMAIL_SEND, GMAIL_MODIFY,
        "https://www.googleapis.com/auth/gmail.settings",
        "https://www.googleapis.com/auth/gmail.labels",
        "https://www.googleapis.com/auth/gmail.delegates",
        "https://www.googleapis.com/auth/gmail.filters")


def test_effective_gmail_scopes_dedupes_and_keeps_the_declaration_first(monkeypatch):
    monkeypatch.setenv("GMAIL_SCOPES",
                       "gmail.send, " + GMAIL_SEND + ", gmail.modify, gmail.modify, "
                       + GMAIL_SETTINGS)
    assert oauth_providers.effective_gmail_scopes() == (
        GMAIL_READ_ONLY, GMAIL_SEND, GMAIL_MODIFY, GMAIL_SETTINGS)


def test_grant_scopes_preserve_requested_gmail_scopes_without_widening(monkeypatch):
    monkeypatch.delenv("GMAIL_SCOPES", raising=False)
    assert oauth_providers.connection_grant_scopes("google", [GMAIL_READ_ONLY]) == \
        [GMAIL_READ_ONLY]
    assert oauth_providers.connection_grant_scopes("google", [GMAIL_SEND, GMAIL_SEND]) == \
        [GMAIL_SEND]


def test_grant_scopes_ignore_env_extras_for_gmail_connections(monkeypatch):
    monkeypatch.setenv("GMAIL_SCOPES", GMAIL_SETTINGS)
    assert oauth_providers.connection_grant_scopes("google", [GMAIL_SEND]) == [GMAIL_SEND]


def test_grant_scopes_leave_non_gmail_connections_alone(monkeypatch):
    monkeypatch.setenv("GMAIL_SCOPES", GMAIL_SETTINGS)
    calendar_scope = "https://www.googleapis.com/auth/calendar.readonly"
    youtube_scope = "https://www.googleapis.com/auth/youtube.readonly"
    assert oauth_providers.connection_grant_scopes("google", [calendar_scope]) == \
        [calendar_scope]
    assert oauth_providers.connection_grant_scopes("youtube", [youtube_scope]) == \
        [youtube_scope]
