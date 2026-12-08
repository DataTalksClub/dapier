"""DTC shared-auth helpers (used by browser login and CLI Bearer verification)."""

import json
import os
import urllib.parse
import urllib.request


def auth_config():
    issuer = os.environ.get("AUTH_ISSUER", "").rstrip("/")
    return {
        "base_url": os.environ.get("AUTH_BASE_URL", "").rstrip("/"),
        "client_id": os.environ.get("AUTH_CLIENT_ID", ""),
        "cli_client_id": os.environ.get("AUTH_CLI_CLIENT_ID", "").strip(),
        "callback_url": os.environ.get("AUTH_CALLBACK_URL", ""),
        "logout_url": os.environ.get("AUTH_LOGOUT_URL", ""),
        "issuer": issuer,
        "jwks_url": os.environ.get("AUTH_JWKS_URL", f"{issuer}/.well-known/jwks.json" if issuer else ""),
    }


def exchange_auth_code(code, verifier):
    config = auth_config()
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code", "client_id": config["client_id"],
        "code": code, "redirect_uri": config["callback_url"], "code_verifier": verifier,
    }).encode()
    request = urllib.request.Request(
        f'{config["base_url"]}/oauth2/token', data=body,
        headers={"content-type": "application/x-www-form-urlencoded"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read())


def verify_id_token(id_token, audience=None):
    """Verify a DTC-issued ID token. Checks issuer, audience, expiry, subject."""
    import jwt

    config = auth_config()
    key = jwt.PyJWKClient(config["jwks_url"]).get_signing_key_from_jwt(id_token)
    return jwt.decode(
        id_token, key.key, algorithms=["RS256"],
        audience=audience or config["client_id"],
        issuer=config["issuer"], options={"require": ["exp", "iat", "iss", "aud", "sub"]},
    )


# --- Shared DTC issuer (oauth.dtcdev.click) -------------------------------
#
# Human CLI sign-in runs the issuer's device grant (dtc_device_login.issuer,
# the same client `dataops login` uses). The agent API accepts the access
# token it returns: RS256, issuer = SHARED_ISSUER_URL, audience = this API's
# registered resource (DAPIER_RESOURCE), token_use = access. Its subject is
# the shared Cognito subject, so grants and operator checks are unchanged.

DEFAULT_SHARED_ISSUER = "https://oauth.dtcdev.click"
DEFAULT_RESOURCE = "https://dapier.dtcdev.click"


def issuer_config():
    issuer = (os.environ.get("SHARED_ISSUER_URL") or DEFAULT_SHARED_ISSUER).rstrip("/")
    return {
        "issuer": issuer,
        "jwks_url": os.environ.get("SHARED_ISSUER_JWKS_URL") or f"{issuer}/.well-known/jwks.json",
        "resource": (os.environ.get("DAPIER_RESOURCE") or DEFAULT_RESOURCE).rstrip("/"),
    }


_JWKS_CLIENTS = {}


def _jwks_client(url):
    import jwt

    client = _JWKS_CLIENTS.get(url)
    if client is None:
        # PyJWKClient caches keys per instance; keep one per warm Lambda.
        client = _JWKS_CLIENTS[url] = jwt.PyJWKClient(url, cache_keys=True, lifespan=3600)
    return client


def unverified_issuer(token):
    """The ``iss`` of a JWT without verifying it (routing only), or ''."""
    import jwt

    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except Exception:
        return ""
    return str(claims.get("iss") or "").rstrip("/") if isinstance(claims, dict) else ""


def is_issuer_token(token):
    return token.count(".") == 2 and unverified_issuer(token) == issuer_config()["issuer"]


def verify_issuer_token(token):
    """Verify a shared-issuer human access token for this API; returns claims."""
    import jwt

    config = issuer_config()
    key = _jwks_client(config["jwks_url"]).get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token, key.key, algorithms=["RS256"], audience=config["resource"],
        issuer=config["issuer"], options={"require": ["exp", "iat", "iss", "aud", "sub"]},
    )
    if claims.get("token_use") != "access":
        raise jwt.InvalidTokenError("not a human access token")
    return claims
