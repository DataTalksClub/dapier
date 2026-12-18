"""DTC sign-in for the CLI: the shared issuer's device grant.

`dapier auth login` signs a person in exactly like `dataops login`: the
RFC 8628 device grant on the shared DTC issuer (https://oauth.dtcdev.click),
approved on the issuer's own /device page (Google SSO limited to verified
@datatalks.club accounts, with the issuer's concrete error pages). The
client is DataTalksClub/auth ``dtc_device_login.issuer``; this module only
supplies Dapier's resource indicator and stores the returned tokens: a
one-hour access token bound to the Dapier API and a single-use rotating
refresh token. Refreshes hold a cross-process lock beside the session file,
so concurrent `dapier` processes sharing one session never burn the
refresh family.

Device sessions (``dapd_…``) and Cognito ID-token sessions stored before
the switch keep working: they are refreshed through their old paths until
they expire or the next `dapier auth login` replaces them.
"""

import importlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config

DEFAULT_RESOURCE = "https://dapier.dtcdev.click"
# Refresh this long before the access token's expiry, not after a 401.
REFRESH_MARGIN_SECONDS = 60


class LoginError(Exception):
    pass


def _shared_device_login():
    """The shared DTC sign-in package (DataTalksClub/auth).

    Installed as the ``dtc-shared-auth`` dependency; a sibling checkout or
    ``DTC_AUTH_HOME`` serves development trees.
    """
    try:
        return importlib.import_module("dtc_device_login")
    except ImportError:
        pass
    roots = []
    if os.environ.get("DTC_AUTH_HOME"):
        roots.append(Path(os.environ["DTC_AUTH_HOME"]))
    here = Path(__file__).resolve()
    for parent in here.parents:
        roots.append(parent / "auth")
        roots.append(parent.parent / "auth")
        if parent.name == "git" or parent == Path("/"):
            break
    for root in roots:
        if (root / "dtc_device_login" / "__init__.py").is_file():
            sys.path.insert(0, str(root))
            return importlib.import_module("dtc_device_login")
    raise LoginError(
        "The shared DTC sign-in package is missing. Reinstall the dapier CLI "
        "(it depends on dtc-shared-auth) or set DTC_AUTH_HOME to a DataTalksClub/auth checkout."
    )


def _issuer():
    _shared_device_login()
    try:
        return importlib.import_module("dtc_device_login.issuer")
    except ImportError:
        raise LoginError(
            "The shared DTC sign-in package is too old (no dtc_device_login.issuer). "
            "Reinstall the dapier CLI to pick up the current DataTalksClub/auth."
        ) from None


def _get_json(url, timeout=20):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        data = json.loads(response.read() or b"{}")
    return data if isinstance(data, dict) else {}


def sign_in_target(api_url):
    """``(issuer_url, resource)`` this Dapier API accepts tokens for.

    The API announces both on /api/agent/config; an older or unreachable
    config falls back to the production issuer and resource.
    """
    issuer = _issuer()
    try:
        data = _get_json(f"{api_url.rstrip('/')}/api/agent/config")
    except (OSError, ValueError, urllib.error.URLError):
        data = {}
    if data.get("sign_in") == "shared-issuer" and data.get("resource"):
        return issuer.issuer_base(data.get("issuer_url")), str(data["resource"])
    return issuer.issuer_base(), DEFAULT_RESOURCE


def _network_detail(exc):
    reason = getattr(exc, "reason", None)
    text = str(reason if reason is not None else exc).strip() or type(exc).__name__
    return f"{type(exc).__name__}: {text}"


def login_error_message(exc, issuer_url):
    """A human sentence for a terminal sign-in failure from the shared loop."""
    code = getattr(exc, "code", "")
    description = (getattr(exc, "description", "") or "").rstrip(".")
    if code == "access_denied":
        who = description or "The sign-in was denied on the approval page"
        return f"{who}. Nothing was authorized; run `dapier auth login` again if you meant to sign in"
    if code == "expired_token":
        return ("The code expired or was already used (codes last 10 minutes and work once); "
                "run `dapier auth login` again")
    if code == "network_error":
        return f"{str(exc).rstrip('.')}. Check your network/VPN and run `dapier auth login` again"
    if code == "timeout":
        return ("Timed out waiting for approval; nobody approved the code in the browser. If the page "
                "said the Google account is not allowed, sign in there with your @datatalks.club "
                "account. Run `dapier auth login` again")
    if description:
        # e.g. invalid_grant: "Unknown device code. Run the login command again."
        text = description.replace("Run the login command again", "Run `dapier auth login` again")
        if "dapier auth login" not in text:
            text += ". Run `dapier auth login` again"
        return f"Sign-in failed ({code}): {text}"
    return f"Sign-in failed: {str(exc).rstrip('.')}. Run `dapier auth login` again"


def login(api_url, *, timeout=None, prompt=None, sleeper=time.sleep, transport=None):
    """Sign in through the shared issuer; stores and returns the session."""
    issuer = _issuer()
    flow = _shared_device_login()
    issuer_url, resource = sign_in_target(api_url)
    try:
        payload = issuer.device_grant(
            resource,
            issuer=issuer_url,
            transport=transport,
            prompt=prompt,
            sleeper=sleeper,
            timeout=timeout,
        )
    except flow.DeviceLoginError as exc:
        raise LoginError(login_error_message(exc, issuer_url)) from None
    except issuer.IssuerError as exc:
        raise LoginError(f"{exc} Run `dapier auth login` again") from None
    except issuer.TRANSIENT as exc:
        # An older shared loop retries polls but not the start request.
        raise LoginError(
            f"Could not reach the DTC issuer at {issuer_url}: {_network_detail(exc)}. "
            "Check your network/VPN and run `dapier auth login` again"
        ) from None
    session = issuer.session_from_tokens(payload)
    session["issuer"] = issuer_url
    session["resource"] = session.get("resource") or resource
    config.save_session(session)
    return session


def revoke_session(api_url, session):
    """Best-effort server-side revocation of the stored session."""
    if not session:
        return
    try:
        if session.get("kind") == "issuer":
            _issuer().revoke(session.get("refresh_token", ""), issuer=session.get("issuer"))
        elif session.get("kind") == "device":
            _post_json(f"{api_url.rstrip('/')}/api/agent/device/revoke", {},
                       bearer=session.get("token"), timeout=10)
    except Exception:
        pass


def _post_json(url, body, bearer=None, timeout=20):
    """POST JSON, returning ``(status, parsed_body)`` without leaking tokens."""
    headers = {"content-type": "application/json"}
    if bearer:
        headers["authorization"] = f"Bearer {bearer}"
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read() or b"{}")
        except ValueError:
            data = {}
        return exc.code, data


def needs_refresh(session, now=None):
    """True when an issuer session's access token is (nearly) expired."""
    if not session or session.get("kind") != "issuer":
        return False
    now = now if now is not None else time.time()
    return int(session.get("expires_at") or 0) - REFRESH_MARGIN_SECONDS <= now


class RefreshError(Exception):
    """The stored session could not be refreshed; the message says why.

    ``transient`` marks a failure that says nothing about the session
    (the issuer was unreachable, another process held the lock): the stored
    session is untouched and the same command can simply be run again.
    """

    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


def _refresh_issuer(session, transport=None):
    issuer = _issuer()
    presented = session.get("refresh_token")
    if not presented:
        raise RefreshError("the stored session has no refresh token")
    base = issuer.issuer_base(session.get("issuer"))
    try:
        with issuer.refresh_lock(config.session_file()):
            # Another process may have rotated while we waited for the lock:
            # its refresh token is now the only valid one.
            stored = config.load_session() or {}
            if (stored.get("kind") == "issuer" and stored.get("refresh_token")
                    and stored.get("refresh_token") != presented):
                session.clear()
                session.update(stored)
                return session
            payload = issuer.refresh(
                presented, session.get("resource") or DEFAULT_RESOURCE,
                issuer=session.get("issuer"), transport=transport,
            )
            fresh = issuer.session_from_tokens(payload)
            fresh["issuer"] = session.get("issuer") or fresh["issuer"]
            fresh["resource"] = fresh.get("resource") or session.get("resource")
            if not fresh.get("refresh_token"):
                fresh["refresh_token"] = presented
            session.clear()
            session.update(fresh)
            config.save_session(session)
            return session
    except issuer.IssuerError as exc:
        # lock_timeout never reached the issuer; anything else is its refusal.
        raise RefreshError(str(exc).rstrip("."),
                           transient=exc.code == "lock_timeout") from None
    except issuer.TRANSIENT + (OSError,) as exc:
        raise RefreshError(
            f"could not reach the DTC issuer at {base} ({_network_detail(exc)})",
            transient=True,
        ) from None


def refresh_session(api_url, session, transport=None):
    """Refresh the session in place and return it.

    Returns None only for a session kind that has no refresh path. A
    refresh that was attempted and failed raises ``RefreshError`` with the
    reason, so callers never mistake it for "not signed in".
    """
    if not session:
        return None
    if session.get("kind") == "issuer":
        return _refresh_issuer(session, transport=transport)
    if session.get("kind") == "device":
        url = f"{api_url.rstrip('/')}/api/agent/device/refresh"
        try:
            status, data = _post_json(url, {}, bearer=session.get("token"))
        except (OSError, urllib.error.URLError) as exc:
            raise RefreshError(f"could not reach {url} ({_network_detail(exc)})",
                               transient=True) from None
        if status != 200 or not data.get("token"):
            reason = str(data.get("error") or "no session returned").rstrip(".")
            raise RefreshError(f"the API refused the device session (HTTP {status}: {reason})",
                               transient=status >= 500)
        session.update({
            "token": data["token"],
            "expires_at": int(data.get("expires_at") or 0),
            "obtained_at": int(time.time()),
        })
        config.save_session(session)
        return session
    # Cognito ID-token sessions from the retired --browser flow are not
    # refreshed; they lapse within the hour and `dapier auth login` replaces them.
    return None


def describe(session):
    """Session status for display (never includes tokens)."""
    if not session:
        return {"signed_in": False}
    now = int(time.time())
    expires_at = int(session.get("expires_at") or 0)
    access_expired = expires_at <= now
    refreshable = session.get("kind") == "issuer" and bool(session.get("refresh_token"))
    kinds = {"issuer": "shared issuer", "device": "legacy device session"}
    return {
        "signed_in": True,
        "email": session.get("email"),
        "subject": session.get("subject"),
        "kind": kinds.get(session.get("kind"), "legacy ID token"),
        "issuer": session.get("issuer") or "",
        "refreshable": refreshable,
        "expires_at": expires_at,
        "access_expired": access_expired,
        "expired": access_expired and not refreshable,
    }
