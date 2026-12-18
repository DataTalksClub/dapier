"""An expired-but-refreshable session refreshes silently on any command.

These run the real CLI against a local HTTP server that plays both the
shared issuer's token endpoint and the Dapier API, so the whole path is
exercised: stored session -> refresh grant -> rotated session on disk ->
API call with the new access token.
"""

import base64
import http.server
import json
import threading
import time
import urllib.parse

import pytest

from dapier_cli import auth, config, main


def _jwt(claims):
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'RS256', 'kid': 'k'})}.{part(claims)}.sig"


class Backend:
    """A fake issuer + Dapier API with a single-use rotating refresh token."""

    def __init__(self):
        self.valid_refresh = "mcpr_1"
        self.valid_access = None
        self.refresh_calls = []
        self.api_bearers = []
        self.token_status = None      # force a refusal: (status, body)
        self.api_always_401 = False
        handler = self._handler()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def _handler(backend):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                form = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
                assert self.path == "/oauth/token", self.path
                backend.refresh_calls.append(form)
                if backend.token_status:
                    return self._send(*backend.token_status)
                if form.get("refresh_token") != backend.valid_refresh:
                    return self._send(400, {"error": "invalid_grant",
                                            "error_description": "Refresh token replay detected"})
                number = len(backend.refresh_calls) + 1
                backend.valid_refresh = f"mcpr_{number}"
                backend.valid_access = _jwt({
                    "iss": backend.url, "aud": form["resource"], "sub": "Google_1",
                    "email": "orin@datatalks.club", "exp": int(time.time()) + 3600,
                    "n": number})
                self._send(200, {"access_token": backend.valid_access,
                                 "refresh_token": backend.valid_refresh,
                                 "expires_in": 3600, "token_type": "Bearer"})

            def do_GET(self):
                bearer = self.headers.get("authorization", "").removeprefix("Bearer ")
                backend.api_bearers.append(bearer)
                if backend.api_always_401 or bearer != backend.valid_access:
                    return self._send(401, {"error": "Invalid DTC identity"})
                self._send(200, {"accounts": [{"connection_id": "gmail-orin",
                                               "email": "orin@datatalks.club"}]})

        return Handler


@pytest.fixture
def backend(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = Backend()
    yield server
    server.close()


def _store_expired_session(backend, **overrides):
    session = {
        "kind": "issuer", "issuer": backend.url, "resource": "https://dapier.dtcdev.click",
        "access_token": _jwt({"exp": int(time.time()) - 2100}),  # lapsed 35 minutes ago
        "refresh_token": "mcpr_1", "subject": "Google_1", "email": "orin@datatalks.club",
        "expires_at": int(time.time()) - 2100,
    }
    session.update(overrides)
    config.save_session(session)
    return session


def _run(backend, *argv):
    return main.main(["--api-url", backend.url, *argv])


def test_expired_access_token_refreshes_silently_on_a_command(backend, capsys):
    expired = _store_expired_session(backend)

    assert _run(backend, "gmail", "accounts") == 0

    out, _ = capsys.readouterr()
    assert "orin@datatalks.club" in out
    assert "Not signed in" not in out and "auth login" not in out
    assert len(backend.refresh_calls) == 1
    assert backend.refresh_calls[0]["grant_type"] == "refresh_token"
    # The expired token never reaches the API; only the refreshed one does.
    assert backend.api_bearers == [backend.valid_access]
    stored = config.load_session()
    assert stored["refresh_token"] == "mcpr_2" and stored["access_token"] != expired["access_token"]
    assert stored["expires_at"] > time.time()

    # The rotated session keeps working with no further refresh.
    assert _run(backend, "gmail", "accounts") == 0
    assert len(backend.refresh_calls) == 1


def test_a_401_on_an_unexpired_token_refreshes_and_retries(backend, capsys):
    _store_expired_session(backend, expires_at=int(time.time()) + 3000)

    assert _run(backend, "gmail", "accounts") == 0

    assert len(backend.refresh_calls) == 1 and len(backend.api_bearers) == 2
    assert "orin@datatalks.club" in capsys.readouterr().out


def test_a_refused_refresh_says_refresh_failed_and_why(backend, capsys):
    _store_expired_session(backend, refresh_token="mcpr_burned")

    assert _run(backend, "gmail", "accounts") == 3

    out, _ = capsys.readouterr()
    assert "Session refresh failed" in out
    assert "invalid_grant" in out and "Refresh token replay detected" in out
    assert "dapier auth login" in out
    assert "Not signed in" not in out
    # One presentation only: a second would be a replay of a single-use token.
    assert len(backend.refresh_calls) == 1
    assert backend.api_bearers == []
    assert "mcpr_burned" not in out


def test_an_unreachable_issuer_is_a_retryable_failure_not_a_sign_out(backend, capsys):
    before = _store_expired_session(backend, issuer="http://127.0.0.1:9")

    assert _run(backend, "gmail", "accounts") == 5

    out, _ = capsys.readouterr()
    assert "Session refresh failed: could not reach the DTC issuer at http://127.0.0.1:9" in out
    assert "run the command again" in out
    assert "Not signed in" not in out and "auth login" not in out
    assert config.load_session() == before
    assert backend.api_bearers == []


def test_an_issuer_outage_answer_is_reported_with_its_status(backend, capsys):
    _store_expired_session(backend)
    backend.token_status = (503, {})

    assert _run(backend, "gmail", "accounts") == 3

    out, _ = capsys.readouterr()
    assert "Session refresh failed" in out and "http_503" in out


def test_api_rejecting_a_fresh_token_does_not_burn_a_second_refresh(backend, capsys):
    _store_expired_session(backend)
    backend.api_always_401 = True

    assert _run(backend, "gmail", "accounts") == 3

    out, _ = capsys.readouterr()
    assert "rejected the session right after a successful refresh" in out
    assert "Invalid DTC identity" in out and "Not signed in" not in out
    assert len(backend.refresh_calls) == 1


def test_auth_status_refreshes_an_expired_session_before_calling_it_valid(backend, capsys):
    _store_expired_session(backend)

    assert _run(backend, "auth", "status") == 0

    out, _ = capsys.readouterr()
    assert "session valid" in out and "refreshed just now" in out
    assert len(backend.refresh_calls) == 1
    assert config.load_session()["refresh_token"] == "mcpr_2"


def test_auth_status_reports_a_failed_refresh_instead_of_valid(backend, capsys):
    _store_expired_session(backend, refresh_token="mcpr_burned")

    assert _run(backend, "auth", "status") == 3

    out, _ = capsys.readouterr()
    assert "session refresh failed" in out and "invalid_grant" in out
    assert "valid" not in out.replace("invalid_grant", "")
    assert "mcpr_burned" not in out


def test_auth_status_does_not_refresh_a_live_access_token(backend, capsys):
    _store_expired_session(backend, expires_at=int(time.time()) + 3000)

    assert _run(backend, "auth", "status") == 0

    assert backend.refresh_calls == []
    assert "access token until" in capsys.readouterr().out


def test_refresh_error_is_raised_not_swallowed(backend):
    session = _store_expired_session(backend, refresh_token="")
    with pytest.raises(auth.RefreshError, match="no refresh token"):
        auth.refresh_session(backend.url, session)
