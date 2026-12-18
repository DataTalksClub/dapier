"""HTTPS client for the Dapier agent API.

Sends the DTC identity as a Bearer token, retries once after a DTC session
refresh on 401, and never writes tokens to logs, debug output, or errors.
"""

from http.client import IncompleteRead, RemoteDisconnected
import json
import time
import urllib.error
import urllib.request

from . import auth, config, usagelog


class ApiError(Exception):
    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}


def _read_response(request, timeout):
    # A broken response may follow a successful write. Only replay reads.
    delays = (0.5, 1.5) if request.get_method() == "GET" else ()
    for attempt in range(len(delays) + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    return exc.code, exc.read()
                except (IncompleteRead, TimeoutError):
                    # Preserve the known status, especially 401 and 429.
                    return exc.code, b""
        except (RemoteDisconnected, IncompleteRead, TimeoutError, urllib.error.URLError) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if not isinstance(cause, (RemoteDisconnected, IncompleteRead, TimeoutError)):
                raise
            if attempt == len(delays):
                problem = "Request timed out" if isinstance(cause, TimeoutError) else "Connection interrupted"
                message = (f"{problem} while reading the API response after 3 attempts."
                           if delays else f"{problem}. Check the result before retrying.")
                raise ApiError(message) from None
            time.sleep(delays[attempt])


def _request(api_url, method, path, session, body=None, timeout=20, debug=False):
    payload = json.dumps(body).encode() if body is not None else None
    bearer = session_bearer(session)
    request = urllib.request.Request(
        f"{api_url}{path}", data=payload, method=method,
        headers={
            "content-type": "application/json",
            "authorization": f"Bearer {bearer}",
        },
    )
    if debug:
        print(f"{method} {path.partition('?')[0]}")
    status, raw = _read_response(request, timeout)
    if debug:
        print(f"-> HTTP {status}")
    try:
        data = json.loads(raw.decode() or "{}")
    except ValueError:
        data = {}
    return status, (data if isinstance(data, dict) else {})


def session_bearer(session):
    """The bearer value for a stored session, whichever kind it is."""
    return (session.get("access_token") or session.get("token") or session.get("id_token") or "").strip()


def call(api_url, method, path, body=None, timeout=20, debug=False):
    """Call the agent API, refreshing the session once on 401."""
    started = time.monotonic()
    data = None
    try:
        data = _call(api_url, method, path, body, timeout, debug)
        return data
    finally:
        # Local usage log only: timing and the result count, never a payload.
        usagelog.note_api(method, path, started, data)


def _refresh(api_url, session):
    """Refresh the session, turning a failure into an error that says why."""
    try:
        return auth.refresh_session(api_url, session)
    except auth.RefreshError as exc:
        if exc.transient:
            # Nothing is wrong with the session itself: no 401, no login hint.
            raise ApiError(f"Session refresh failed: {exc}. The stored session is "
                           "unchanged; run the command again.") from None
        raise ApiError(f"Session refresh failed: {exc}. Run `dapier auth login` "
                       "to sign in again.", status=401) from None


def _call(api_url, method, path, body, timeout, debug):
    session = config.load_session()
    if not session or not session_bearer(session):
        raise ApiError("Not signed in; run `dapier auth login`", status=401)
    # At most one refresh per command: a refresh token is single-use, and
    # presenting it twice makes the issuer revoke the whole session family.
    refreshed = False
    if auth.needs_refresh(session):
        _refresh(api_url, session)
        refreshed = True
    status, data = _request(api_url, method, path, session, body, timeout, debug)
    if status == 401 and not refreshed and _refresh(api_url, session):
        refreshed = True
        status, data = _request(api_url, method, path, session, body, timeout, debug)
    if status == 401:
        reason = str(data.get("error") or "HTTP 401").rstrip(".")
        if refreshed:
            raise ApiError(f"The API rejected the session right after a successful refresh "
                           f"({reason}). Run `dapier auth login` to sign in again.", status=401)
        raise ApiError(f"The stored session was rejected ({reason}) and cannot be refreshed; "
                       "run `dapier auth login`", status=401)
    if status == 403:
        raise ApiError(data.get("error") or "Denied", status=403)
    if status == 404:
        raise ApiError(data.get("error") or "Not found", status=404, payload=data)
    if status == 429:
        raise ApiError(data.get("error") or "Rate-limited; retry shortly", status=429)
    if status >= 300:
        raise ApiError(data.get("error") or f"Request failed (HTTP {status})", status=status,
                       payload=data)
    return data
