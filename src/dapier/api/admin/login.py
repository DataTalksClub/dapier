"""DTC operator sign-in: the /auth/* browser flow."""
import hashlib
import hmac
import html
import os
import re
import time
import urllib.parse

from ...auth import actors, dtc_auth
from ...auth import session
from ... import http
from ...auth.session import SESSION_COOKIE, AUTH_STATE_COOKIE, SESSION_TTL_SECONDS


def _safe_next(raw):
    """Where to land after sign-in: any in-app path, never off-site."""
    value = str(raw or "")
    if value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


def auth_login(event):
    config = dtc_auth.auth_config()
    if not all(config[key] for key in ("base_url", "client_id", "callback_url", "issuer", "jwks_url")):
        return http._json_response(503, {"error": "Shared authentication is not configured"})
    next_path = _safe_next((event.get("queryStringParameters") or {}).get("next"))
    state = session._b64encode(os.urandom(32))
    verifier = session._b64encode(os.urandom(48))
    nonce = session._b64encode(os.urandom(32))
    challenge = session._b64encode(hashlib.sha256(verifier.encode()).digest())
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": config["client_id"],
        "redirect_uri": config["callback_url"], "scope": "openid email profile",
        "state": state, "nonce": nonce, "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    token = session._sign({
        "kind": "oidc", "state": state, "verifier": verifier, "nonce": nonce,
        "next": next_path, "exp": int(time.time()) + 600,
    })
    return http._redirect(
        f'{config["base_url"]}/oauth2/authorize?{query}',
        cookies=[f"{AUTH_STATE_COOKIE}={token}; Path=/auth/callback; Max-Age=600; HttpOnly; Secure; SameSite=Lax"],
    )

def auth_callback(event):
    pending = session._verify(session._cookie(event, AUTH_STATE_COOKIE), kind="oidc")
    query = event.get("queryStringParameters") or {}
    code, state = query.get("code", ""), query.get("state", "")
    clear_state = f"{AUTH_STATE_COOKIE}=; Path=/auth/callback; Max-Age=0; HttpOnly; Secure; SameSite=Lax"
    next_path = _safe_next(pending.get("next")) if pending else "/"
    # An error from the sign-in service is the real reason, whatever the
    # state cookie says: report it first.
    if query.get("error"):
        reason, account = classify_provider_error(query.get("error"), query.get("error_description"))
        return _auth_error_redirect(clear_state, reason, account=account, next_path=next_path)
    if not pending:
        return _auth_error_redirect(clear_state, "state_expired", next_path=next_path)
    if not code:
        return _auth_error_redirect(clear_state, "missing_code", next_path=next_path)
    if not hmac.compare_digest(state, pending.get("state", "")):
        return _auth_error_redirect(clear_state, "state_mismatch", next_path=next_path)
    try:
        claims = dtc_auth.verify_id_token(dtc_auth.exchange_auth_code(code, pending["verifier"])["id_token"])
    except Exception:
        return _auth_error_redirect(clear_state, "exchange_failed", next_path=next_path)
    if not hmac.compare_digest(str(claims.get("nonce", "")), pending.get("nonce", "")):
        return _auth_error_redirect(clear_state, "nonce_mismatch", next_path=next_path)
    # `email_verified` is not re-checked here: the shared pool's pre-sign-up trigger
    # already requires a verified @datatalks.club address on every Google
    # authentication, and this app client is Google-only. The email claim itself is
    # still required, because the session is keyed by it.
    email = claims.get("email")
    if not isinstance(email, str) or not email:
        return _auth_error_redirect(clear_state, "no_email", next_path=next_path)
    payload = {"sub": email.lower(), "subject": claims["sub"], "exp": int(time.time()) + SESSION_TTL_SECONDS}
    actors.remember(email, claims.get("sub"))
    name = _display_name(claims)
    if name:
        payload["name"] = name
    token = session._sign(payload)
    return http._redirect(
        _safe_next(pending.get("next")),
        cookies=[clear_state, f"{SESSION_COOKIE}={token}; Path=/; Max-Age={SESSION_TTL_SECONDS}; HttpOnly; Secure; SameSite=Lax"],
    )

def _display_name(claims):
    """The person's name from the ID token, for the console's account chrome.

    Cognito passes Google's ``name`` (or ``given_name``/``family_name``)
    through when the pool maps them; absent claims mean no name, and the
    console falls back to the email address."""
    name = claims.get("name")
    if not isinstance(name, str) or not name.strip():
        parts = [claims.get("given_name"), claims.get("family_name")]
        name = " ".join(part.strip() for part in parts if isinstance(part, str) and part.strip())
    return " ".join(str(name or "").split())[:120]

# The shared pool's domain guard names the refused account in its rejection,
# and Cognito forwards that text as error_description:
#   "PreSignUp failed with error Sign-in is restricted to a verified account in
#    the approved Workspace domain (@datatalks.club); x@gmail.com is not allowed."
_GUARD_REJECTION = re.compile(
    r"approved Workspace domain \(@[A-Za-z0-9.-]{1,100}\); (?P<account>.{1,300}?) is not allowed")
_ACCOUNT = re.compile(r"^[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")


def safe_account(value):
    """An email address fit to show back to the person, or ''."""
    text = str(value or "").strip()
    return text.lower() if _ACCOUNT.match(text) else ""


def classify_provider_error(error, description):
    """``(reason, account)`` for an error redirect from the sign-in service.

    Query-string text is never echoed: only a validated email address
    survives, so a crafted link cannot put arbitrary words on the page."""
    desc = str(description or "")
    match = _GUARD_REJECTION.search(desc)
    if match:
        raw = match.group("account")
        reason = "unverified_account" if raw.endswith("(email not verified by Google)") else "wrong_account"
        return reason, safe_account(raw.split(" ", 1)[0])
    if "Workspace domain" in desc:
        return "wrong_account", ""
    if str(error or "") == "access_denied":
        return "cancelled", ""
    return "provider_error", ""


def _auth_error_redirect(clear_state, reason, *, account="", next_path="/"):
    params = {"reason": reason}
    if account:
        params["account"] = account
    if next_path and next_path != "/":
        params["next"] = next_path
    return http._redirect(
        "/auth/error?" + urllib.parse.urlencode(params),
        status=303,
        cookies=[clear_state],
        headers={"cache-control": "no-store", "referrer-policy": "no-referrer"},
    )


_SWITCH = ("Pick your @datatalks.club account in Google's account chooser (or sign out of the "
           "other Google account, or use a private window), then try again.")

# reason -> (title, sentences). {who} is the escaped account, or "a Google account".
AUTH_ERRORS = {
    "wrong_account": ("This Google account is not allowed", [
        "You signed in with {who}. Dapier only accepts verified <strong>@datatalks.club</strong> "
        "operator accounts.", _SWITCH]),
    "unverified_account": ("This Google account is not verified", [
        "You signed in with {who}, but Google does not report the address as verified. Dapier "
        "only accepts verified <strong>@datatalks.club</strong> operator accounts.", _SWITCH]),
    "cancelled": ("Sign-in was cancelled", [
        "Google sign-in was cancelled or consent was not given. No account changes were made."]),
    "provider_error": ("Google sign-in failed", [
        "The sign-in service returned an error before you were signed in. No account changes "
        "were made; try again."]),
    "state_expired": ("Sign-in attempt expired", [
        "This browser has no pending sign-in for this response: it expired (sign-in attempts last "
        "10 minutes), was already used, or was started in another browser. Start again."]),
    "state_mismatch": ("Sign-in response did not match", [
        "The response belongs to a different sign-in attempt than the one this browser started "
        "(state mismatch), so it was refused. Start again from this tab."]),
    "missing_code": ("Incomplete sign-in response", [
        "The sign-in response carried no authorization code. Start again."]),
    "exchange_failed": ("Sign-in could not be completed", [
        "Google signed you in, but the sign-in code could not be exchanged or verified (it may "
        "have expired or been used already). No account changes were made; try again."]),
    "nonce_mismatch": ("Sign-in response did not match", [
        "The identity token was issued for a different sign-in attempt (nonce mismatch), so it "
        "was refused. Start again."]),
    "no_email": ("No email address in the identity token", [
        "The sign-in service did not report an email address for this account, and Dapier needs "
        "one. Sign in with your @datatalks.club account."]),
}
_GENERIC_ERROR = ("Sign-in error", ["Authentication could not be completed. No account changes were made."])


def auth_error(event=None):
    query = (event or {}).get("queryStringParameters") or {}
    reason = str(query.get("reason") or "")
    account = safe_account(query.get("account"))
    title, sentences = AUTH_ERRORS.get(reason, _GENERIC_ERROR)
    who = f"<strong>{html.escape(account)}</strong>" if account else "a Google account"
    paragraphs = "".join(f"<p>{sentence.format(who=who)}</p>" for sentence in sentences)
    if reason in AUTH_ERRORS:
        paragraphs += f'<p class="code">Reason: <code>{html.escape(reason)}</code></p>'
    retry = "/auth/login?" + urllib.parse.urlencode({"next": _safe_next(query.get("next"))})
    # Inline copies of dakit's light/dark values: the hardened CSP below allows
    # inline styles only, so this page cannot link the vendored dakit.css.
    return {
        "statusCode": 403,
        "headers": {
            "content-type": "text/html; charset=utf-8",
            "cache-control": "no-store",
            "referrer-policy": "no-referrer",
            "x-content-type-options": "nosniff",
            "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
        },
        "body": """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__ · Dapier</title><style>:root{color-scheme:light dark;--dk-bg-page:#ffffff;--dk-text-primary:#24292f;--dk-text-muted:#57606a;--dk-text-faint:#6e7681;--dk-border-strong:#afb8c1;--dk-text-link:#315f8f;--dk-text-link-hover:#244d78}@media (prefers-color-scheme:dark){:root{--dk-bg-page:#0d1117;--dk-text-primary:#e6edf3;--dk-text-muted:#9198a1;--dk-text-faint:#8b949e;--dk-border-strong:#6e7681;--dk-text-link:#58a6ff;--dk-text-link-hover:#79b8ff}}body{margin:0;min-height:100vh;display:grid;align-items:center;justify-items:center;background:var(--dk-bg-page);color:var(--dk-text-primary);font:14px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}main{width:min(400px,calc(100% - 48px))}.wordmark{margin:0 0 6px;font-size:32px;font-weight:600;letter-spacing:-.01em}.sub{margin:0 0 26px;color:var(--dk-text-muted);font-size:13px}.card{border-top:1px solid var(--dk-border-strong);padding-top:26px;display:grid;gap:18px}h1{margin:0;font-size:16px;font-weight:600}p{margin:0;color:var(--dk-text-muted);font-size:14px}p strong{color:var(--dk-text-primary)}.code{font-size:12px;color:var(--dk-text-faint)}a{color:var(--dk-text-link);font-weight:500;text-underline-offset:3px}a:hover{color:var(--dk-text-link-hover)}.foot{margin-top:26px;color:var(--dk-text-faint);font-size:12px;font-family:'IBM Plex Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}</style></head><body><main><p class="wordmark">Dapier</p><p class="sub">Operator console for AWS automation</p><div class="card" role="alert"><h1>__TITLE__</h1>__PARAGRAPHS__<p><a href="__RETRY__">Try again</a></p></div><p class="foot">eu-west-1 · single-operator control plane</p></main></body></html>"""
        .replace("__TITLE__", html.escape(title))
        .replace("__PARAGRAPHS__", paragraphs)
        .replace("__RETRY__", html.escape(retry, quote=True)),
    }

def auth_logout():
    config = dtc_auth.auth_config()
    location = "/"
    if config["base_url"] and config["client_id"] and config["logout_url"]:
        query = urllib.parse.urlencode({"client_id": config["client_id"], "logout_uri": config["logout_url"]})
        location = f'{config["base_url"]}/logout?{query}'
    return http._redirect(location, cookies=[f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"])
