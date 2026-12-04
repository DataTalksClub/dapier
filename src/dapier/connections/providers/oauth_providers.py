"""Provider adapters for Dapier's named OAuth connections.

Each adapter describes one OAuth provider's authorization URL, token URL,
consent parameters, scope rules, account-identity check, and revocation.
Network access goes through an injectable ``transport`` callable so the logic
stays unit-testable without HTTP mocks:

    transport(method, url, *, headers, body) -> (status_code, body_bytes)
"""

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request


class ProviderError(Exception):
    """A provider call failed. The message is already redacted.

    ``code`` is the standard OAuth error code when the token endpoint
    returned one (``invalid_grant`` for a grant it no longer accepts),
    else None.
    """

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class UnknownProviderError(KeyError):
    """No adapter is registered for the requested provider."""


DROPBOX_AUTHORIZATION_URL = "https://www.dropbox.com/oauth2/authorize"
DROPBOX_TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
DROPBOX_ACCOUNT_URL = "https://api.dropboxapi.com/2/users/get_current_account"
DROPBOX_REVOKE_URL = "https://api.dropboxapi.com/2/auth/token/revoke"

GOOGLE_AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
YOUTUBE_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"

ZOOM_AUTHORIZATION_URL = "https://zoom.us/oauth/authorize"
ZOOM_TOKEN_URL = "https://zoom.us/oauth/token"
ZOOM_ACCOUNT_URL = "https://zoom.us/v2/users/me"
ZOOM_REVOKE_URL = "https://zoom.us/oauth/revoke"

SLACK_AUTHORIZATION_URL = "https://slack.com/oauth/v2/authorize"
SLACK_TOKEN_URL = "https://slack.com/api/oauth.v2.access"
SLACK_REVOKE_URL = "https://slack.com/api/auth.revoke"

# User Token scopes a Slack DM-export connection asks for at consent. These
# ride the authorize URL's ``user_scope`` parameter; the granted user token
# (``xoxp-``) lands on the connection. ``users:read.email`` stays optional:
# request it only when the app needs email lookup — asking for a scope the
# Slack app did not declare fails consent.
SLACK_USER_SCOPES = (
    "im:history",
    "im:write",
    "users:read",
    "search:read",
)

# Scopes sufficient for the account-identity check of each provider. A
# connection whose granted scopes fall outside these sets cannot be verified
# and must fail closed (see verify_account).
IDENTITY_SCOPES = {
    "google": ("https://www.googleapis.com/auth/userinfo.email",),
    "youtube": (
        "https://www.googleapis.com/auth/youtube",
        "https://www.googleapis.com/auth/youtube.readonly",
        "https://www.googleapis.com/auth/youtube.upload",
    ),
    "zoom": ("user:read:user",),
}

PROVIDERS = {
    "dropbox": {
        "authorization_url": DROPBOX_AUTHORIZATION_URL,
        "token_url": DROPBOX_TOKEN_URL,
        # Dropbox grants a long-lived refresh token only with offline access.
        "extra": {"token_access_type": "offline"},
    },
    "google": {
        "authorization_url": GOOGLE_AUTHORIZATION_URL,
        "token_url": GOOGLE_TOKEN_URL,
        # Google re-issues a refresh token only with offline access plus an
        # explicit consent prompt.
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
    "youtube": {
        "authorization_url": GOOGLE_AUTHORIZATION_URL,
        "token_url": GOOGLE_TOKEN_URL,
        # Google re-issues a refresh token only with offline access plus an
        # explicit consent prompt.
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
    "zoom": {
        "authorization_url": ZOOM_AUTHORIZATION_URL,
        "token_url": ZOOM_TOKEN_URL,
        # Zoom's confidential token requests authenticate with HTTP Basic
        # credentials; the client secret never travels in the body.
        "auth": "basic",
        # Zoom accepts only the most recently issued refresh token, so a
        # consent that mints a new pair retires the pair stored before it.
        "retires_stored_refresh_token": True,
    },
    "slack": {
        "authorization_url": SLACK_AUTHORIZATION_URL,
        "token_url": SLACK_TOKEN_URL,
        # Slack's user-token flow carries its scopes in ``user_scope``
        # (see authorization_url) and authenticates the code exchange with
        # the client pair in the form body (see exchange_code).
    },
}

# Fields that must never appear in logs, audit records, or error responses.
_SECRET_FIELDS = (
    "client_secret",
    "refresh_token",
    "access_token",
    "code",
    "code_verifier",
)


def get(provider_name):
    """Return the adapter spec for ``provider_name`` or raise."""
    try:
        return PROVIDERS[provider_name]
    except KeyError:
        raise UnknownProviderError(provider_name)


def consent_retires_stored_refresh_token(provider_name):
    """Whether a completed authorization retires the refresh token already
    stored for the connection.

    True where the provider accepts only its newest refresh token (Zoom):
    a callback that declines the pair just minted leaves the stored one
    rejected with ``invalid_grant`` at the next refresh.
    """
    return bool(get(provider_name).get("retires_stored_refresh_token"))


def normalize_scopes(provider_name, scopes):
    """Return scopes as a sorted, deduplicated list of non-empty strings."""
    get(provider_name)
    cleaned = sorted({str(scope).strip() for scope in scopes or [] if str(scope).strip()})
    if provider_name in ("youtube", "google") and not cleaned:
        raise ProviderError("Google connections require at least one scope")
    if provider_name == "slack" and not cleaned:
        # The consent screen must ask for something: a scope-less Slack
        # connection means the DM-export user scopes.
        return sorted(SLACK_USER_SCOPES)
    return cleaned


# The scopes a Gmail connection's calls answer to. This is flow-owned glue,
# not plugin code: the OAuth flow and the agent API's connect start call
# :func:`connection_grant_scopes`, and core must not import plugin code (the
# Gmail chip itself lives in plugins/google). ``gmail.modify`` is part of the
# product default so handled mail can be marked read and labeled; the grant
# still comes from the connection's own scopes (never widened here) — a
# connection created before it gains modify by editing its scopes and
# re-consenting.
GMAIL_SCOPES = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
)

# The Google scope URL a bare GMAIL_SCOPES environment entry expands to:
# "gmail.settings" -> "https://www.googleapis.com/auth/gmail.settings".
_GOOGLE_SCOPE_URL_PREFIX = "https://www.googleapis.com/auth/"

# What marks a connection's requested scope as a Gmail one (the shared
# "google" provider also carries Sheets, Drive and Calendar connections
# that must not inherit Gmail scopes).
_GMAIL_SCOPE_MARKER = "/auth/gmail."


def effective_gmail_scopes():
    """The declared Gmail scopes plus any ``GMAIL_SCOPES`` environment extras.

    The environment variable lists live-use extras beyond the declaration
    (gmail.settings, gmail.labels) — comma- or
    whitespace-separated, each entry a full scope URL or a short name that
    expands to the Google auth URL above. It is read at call time, so a
    deployment extends its Gmail grants without a code change and tests set
    the variable per test. Entries already in the declaration and
    duplicates collapse; with the variable unset this is exactly
    GMAIL_SCOPES.
    """
    raw = os.environ.get("GMAIL_SCOPES") or ""
    extras = []
    for entry in raw.replace(",", " ").split():
        scope = entry if "://" in entry else _GOOGLE_SCOPE_URL_PREFIX + entry
        if scope not in GMAIL_SCOPES and scope not in extras:
            extras.append(scope)
    return GMAIL_SCOPES + tuple(extras)


def connection_grant_scopes(provider_name, scopes):
    """The scope set a connection's OAuth grant requests and is verified
    against — the flow's single answer to "what may this connection ask
    for" (``oauth_flow.oauth_start``/``oauth_callback`` and the agent API's
    connect start all go through here).

    Returns the connection's own requested scopes, normalized like every
    grant. Never widens a connection with extra Gmail scopes (such as
    ``gmail.settings`` from ``GMAIL_SCOPES``) that the connection did not
    request. Raises ``ProviderError`` like ``normalize_scopes`` (a Google
    connection needs at least one scope).
    """
    return normalize_scopes(provider_name, scopes)


def authorization_url(provider_name, *, client_id, redirect_uri, scopes, state, code_challenge=None):
    """Build the provider consent URL for an authorization-code + PKCE flow."""
    spec = get(provider_name)
    if provider_name == "slack":
        # Slack OAuth v2 splits bot and user grants: Dapier asks for a user
        # token only, so the requested scopes ride ``user_scope``
        # (comma-separated, per Slack's docs). No bot ``scope`` is sent and
        # Slack's code exchange takes no PKCE verifier, so none is sent.
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
        }
        if scopes:
            params["user_scope"] = ",".join(scopes)
        return f"{spec['authorization_url']}?{urllib.parse.urlencode(params)}"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
        **spec.get("extra", {}),
    }
    if scopes:
        params["scope"] = " ".join(scopes)
    if code_challenge is not None:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    return f"{spec['authorization_url']}?{urllib.parse.urlencode(params)}"


def _default_transport(method, url, *, headers=None, body=None, timeout=15):
    request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        # HTTPError represents a response from the provider, not a connection
        # failure. Keep its status and body so callers can report the error.
        return exc.code, exc.read()


def _basic_credentials_header(client_id, client_secret):
    return "Basic " + base64.b64encode(
        f"{client_id}:{client_secret}".encode()).decode()


def _form_post(url, fields, *, transport, timeout=15, headers=None):
    body = urllib.parse.urlencode(fields).encode()
    transport = transport or _default_transport
    try:
        status, raw = transport(
            "POST",
            url,
            headers={"content-type": "application/x-www-form-urlencoded",
                     **(headers or {})},
            body=body,
            timeout=timeout,
        )
    except Exception as exc:
        raise ProviderError(f"token endpoint unreachable: {type(exc).__name__}")
    try:
        data = json.loads(raw.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        raise ProviderError(f"token endpoint returned HTTP {status} with an unreadable body")
    if status >= 300 or not isinstance(data, dict):
        # Provider descriptions can echo request values such as an auth code.
        # Only expose the standard OAuth error code, never arbitrary body text.
        # Some providers (Dropbox) append a description to the code itself
        # ("invalid_client: …"), so match on the code before the colon.
        error = data.get("error") if isinstance(data, dict) else None
        code = error.split(":", 1)[0].strip() if isinstance(error, str) else ""
        safe_error = code if code in {
            "invalid_request", "invalid_client", "invalid_grant",
            "unauthorized_client", "unsupported_grant_type", "invalid_scope",
        } else None
        suffix = f" ({safe_error})" if safe_error else ""
        raise ProviderError(f"token endpoint returned HTTP {status}{suffix}", code=safe_error)
    if data.get("error"):
        raise ProviderError("token endpoint returned an error")
    return data


def _token_request(spec, fields, *, client_id, client_secret, transport,
                   code_verifier=None):
    """POST a grant to the provider's token endpoint.

    Basic-auth providers (Zoom) carry the client credentials in the
    Authorization header — RFC 6749 §2.3.1 forbids mixing authentication
    methods, so they never also travel in the body. Zoom's confidential-client
    PKCE flow still requires the code_verifier in the form body.
    """
    headers = None
    if spec.get("auth") == "basic":
        if not (client_id and client_secret):
            raise ProviderError("this provider requires a client ID and secret")
        headers = {"authorization": _basic_credentials_header(client_id, client_secret)}
        fields = {k: v for k, v in fields.items() if k != "client_id"}
        if code_verifier is not None:
            fields["code_verifier"] = code_verifier
    else:
        fields = dict(fields)
        if client_secret:
            fields["client_secret"] = client_secret
        if code_verifier is not None:
            fields["code_verifier"] = code_verifier
    return _form_post(spec["token_url"], fields, transport=transport, headers=headers)


def _slack_exchange_code(*, code, client_id, client_secret, redirect_uri, transport):
    """Exchange a Slack authorization code for the authed user's token.

    ``oauth.v2.access`` answers HTTP 200 even on failure (``{"ok": false,
    "error": ...}``), so the generic form-post helper cannot parse it — and
    the token Dapier stores is not the top-level bot token but
    ``authed_user.access_token`` (the ``xoxp-`` user token the user_scope
    grant mints). Slack's comma-separated user scope list is normalized to
    the space-separated shape the callback's missing-scope check reads.
    """
    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
    }).encode()
    transport = transport or _default_transport
    try:
        status, raw = transport(
            "POST", SLACK_TOKEN_URL,
            headers={"content-type": "application/x-www-form-urlencoded"},
            body=body, timeout=15,
        )
    except Exception as exc:
        raise ProviderError(f"token endpoint unreachable: {type(exc).__name__}")
    try:
        data = json.loads(raw.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        raise ProviderError(f"token endpoint returned HTTP {status} with an unreadable body")
    if status >= 300 or not isinstance(data, dict) or not data.get("ok"):
        error = data.get("error") if isinstance(data, dict) else None
        code_name = str(error).split(":", 1)[0].strip() if isinstance(error, str) else ""
        safe_error = code_name if code_name and len(code_name) <= 64 else ""
        suffix = f" ({safe_error})" if safe_error else ""
        raise ProviderError(f"slack token exchange failed{suffix}")
    authed = data.get("authed_user") or {}
    user_token = authed.get("access_token") if isinstance(authed, dict) else None
    if not user_token:
        raise ProviderError(
            "slack exchange returned no user token; approve the user scopes "
            "and reinstall the app on the workspace"
        )
    scope = authed.get("scope", "") if isinstance(authed, dict) else ""
    return {
        "access_token": user_token,
        "token_type": "user",
        "scope": str(scope).replace(",", " "),
    }


def exchange_code(provider_name, *, code, client_id, client_secret, redirect_uri,
                  code_verifier=None, transport=None):
    """Exchange an authorization code for tokens (PKCE when ``code_verifier``)."""
    if provider_name == "slack":
        get(provider_name)
        return _slack_exchange_code(
            code=code, client_id=client_id, client_secret=client_secret,
            redirect_uri=redirect_uri, transport=transport,
        )
    spec = get(provider_name)
    fields = {
        "code": code,
        "grant_type": "authorization_code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
    }
    data = _token_request(spec, fields, client_id=client_id,
                          client_secret=client_secret, transport=transport,
                          code_verifier=code_verifier)
    if "access_token" not in data:
        raise ProviderError("token endpoint response did not include an access token")
    return data


def refresh_access_token(provider_name, *, refresh_token, client_id, client_secret, transport=None):
    """Refresh an access token. May omit ``refresh_token`` on rotation."""
    if provider_name == "slack":
        # Slack user tokens are long-lived and carry no refresh token;
        # renewal is a fresh consent, not a refresh grant.
        raise ProviderError("slack tokens do not refresh; reconnect the connection")
    spec = get(provider_name)
    fields = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    data = _token_request(spec, fields, client_id=client_id,
                          client_secret=client_secret, transport=transport)
    if "access_token" not in data:
        raise ProviderError("refresh response did not include an access token")
    return data


def normalize_token_data(data, *, previous_refresh_token=None, previous_scope="", now=None):
    """Normalize a token response into Dapier's stored token shape.

    Preserves a valid refresh token when the provider omits ``refresh_token``
    on rotation. ``expires_at`` is an epoch timestamp with a 60s safety skew.
    """
    import time as _time

    now = int(now if now is not None else _time.time())
    refresh_token = data.get("refresh_token") or previous_refresh_token
    if not refresh_token and "refresh_token" in data and previous_refresh_token:
        refresh_token = previous_refresh_token
    try:
        lifetime = int(data.get("expires_in", 3600))
    except (TypeError, ValueError):
        lifetime = 3600
    return {
        "access_token": data["access_token"],
        "refresh_token": refresh_token,
        "expires_at": now + max(lifetime - 60, 0),
        "token_type": data.get("token_type", "Bearer"),
        "scope": data["scope"] if "scope" in data else previous_scope,
        "obtained_at": now,
    }


def is_expired(stored, *, now=None, skew_seconds=120):
    """True when the stored token should be refreshed before use."""
    import time as _time

    now = int(now if now is not None else _time.time())
    try:
        return int(stored.get("expires_at", 0)) <= now + skew_seconds
    except (TypeError, ValueError):
        return True


def _get_json(url, access_token, *, transport, timeout=15):
    transport = transport or _default_transport
    try:
        status, raw = transport(
            "GET", url,
            headers={"authorization": f"Bearer {access_token}"},
            body=None, timeout=timeout,
        )
    except Exception as exc:
        raise ProviderError(f"provider identity check unreachable: {type(exc).__name__}")
    try:
        data = json.loads(raw.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        raise ProviderError(f"provider identity check returned HTTP {status}")
    if status >= 300 or not isinstance(data, dict):
        raise ProviderError(f"provider identity check returned HTTP {status}: {redact(data)}")
    return data


def verify_account(provider_name, access_token, *, transport=None):
    """Return ``(account_id, account_title)`` for the token's provider user.

    Fails closed: any provider error, empty result, or insufficient scope
    raises ProviderError instead of returning an unverified identity.
    """
    get(provider_name)
    if provider_name == "slack":
        # The stored token is a workspace token (bot or user); the binding
        # is the workspace it was verified in, via Slack's auth.test.
        from . import slack_tokens

        try:
            return slack_tokens.verify_account(access_token, transport=transport)
        except slack_tokens.SlackTokenError as exc:
            raise ProviderError(str(exc))
    if provider_name == "google":
        data = _get_json(GOOGLE_USERINFO_URL, access_token, transport=transport)
        email = data.get("email")
        if not email or data.get("email_verified") is False:
            raise ProviderError(
                "Google account verification returned no verified email; "
                "grant the userinfo.email scope"
            )
        return email, data.get("name") or email
    if provider_name == "youtube":
        url = f"{YOUTUBE_CHANNELS_URL}?{urllib.parse.urlencode({'part': 'id,snippet', 'mine': 'true'})}"
        data = _get_json(url, access_token, transport=transport)
        items = data.get("items") or []
        if not items or not isinstance(items[0], dict) or not items[0].get("id"):
            raise ProviderError(
                "YouTube channel verification returned no channel; "
                "grant youtube.readonly (or youtube) scope or verify the Brand Account"
            )
        snippet = items[0].get("snippet") or {}
        return items[0]["id"], snippet.get("title") or snippet.get("customUrl") or items[0]["id"]
    if provider_name == "zoom":
        data = _get_json(ZOOM_ACCOUNT_URL, access_token, transport=transport)
        account_id = data.get("id")
        if not account_id:
            raise ProviderError(
                "Zoom account verification returned no user id; "
                "grant the user:read:user scope"
            )
        name = " ".join(part for part in (data.get("first_name"), data.get("last_name"))
                        if part)
        return account_id, name or data.get("email") or account_id
    url = DROPBOX_ACCOUNT_URL
    transport = transport or _default_transport
    try:
        status, raw = transport(
            "POST", url,
            headers={"authorization": f"Bearer {access_token}", "content-type": "application/json"},
            body=b"null", timeout=15,
        )
    except Exception as exc:
        raise ProviderError(f"provider identity check unreachable: {type(exc).__name__}")
    try:
        data = json.loads(raw.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        raise ProviderError(f"provider identity check returned HTTP {status}")
    if status >= 300 or not isinstance(data, dict) or not data.get("account_id"):
        raise ProviderError(f"provider identity check returned HTTP {status}: {redact(data)}")
    name = data.get("name") or {}
    return data["account_id"], name.get("display_name") or data.get("email") or data["account_id"]


def revoke_token(provider_name, token, *, transport=None,
                 client_id=None, client_secret=None):
    """Best-effort provider-side revocation. Returns True when revoked."""
    get(provider_name)
    transport = transport or _default_transport
    try:
        if provider_name == "slack":
            # auth.revoke takes the token in the Authorization header; an
            # OAuth user token and a pasted workspace token revoke alike.
            status, _ = transport(
                "POST", SLACK_REVOKE_URL,
                headers={"authorization": f"Bearer {token}",
                         "content-type": "application/x-www-form-urlencoded"},
                body=b"", timeout=15,
            )
            return status < 300
        if provider_name == "zoom":
            # Zoom's revoke endpoint wants the client credentials; absent
            # ones degrade to an unauthenticated attempt that fails benignly.
            headers = {"content-type": "application/x-www-form-urlencoded"}
            if client_id and client_secret:
                headers["authorization"] = _basic_credentials_header(
                    client_id, client_secret)
            status, _ = transport(
                "POST", ZOOM_REVOKE_URL,
                headers=headers,
                body=urllib.parse.urlencode({"token": token}).encode(), timeout=15,
            )
        elif provider_name in ("youtube", "google"):
            status, _ = transport(
                "POST", GOOGLE_REVOKE_URL,
                headers={"content-type": "application/x-www-form-urlencoded"},
                body=urllib.parse.urlencode({"token": token}).encode(), timeout=15,
            )
        else:
            status, _ = transport(
                "POST", DROPBOX_REVOKE_URL,
                headers={"authorization": f"Bearer {token}", "content-type": "application/json"},
                body=b"null", timeout=15,
            )
    except Exception:
        return False
    return status < 300


def redact(value):
    """Render ``value`` safe for logs and audit records (no secrets)."""
    if isinstance(value, dict):
        return {
            key: ("[redacted]" if key.lower() in _SECRET_FIELDS else redact(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        scrubbed = value
        for field in _SECRET_FIELDS:
            if field in scrubbed:
                return "[redacted string]"
        return scrubbed if len(scrubbed) <= 300 else scrubbed[:300] + "…"
    return value
