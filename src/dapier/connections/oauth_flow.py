"""Provider consent: the signed-state OAuth start/callback flow."""
import hashlib
import hmac
import logging
import os
import time
import urllib.parse

import boto3

from .. import audit as audit_log
from .. import http
from ..auth import session
from ..auth.session import OAUTH_COOKIE
from ..clock import now_iso
from . import records as connection_model
from . import credentials
from .providers import oauth_clients, oauth_providers
from .providers.oauth_providers import connection_grant_scopes

logger = logging.getLogger(__name__)


def _connection(connection_id):
    return connection_model.get_connection(
        boto3.resource("dynamodb").Table(os.environ["CONNECTIONS_TABLE"]),
        connection_id,
    )


def oauth_callback_url():
    """The single registered provider redirect URI. Never derived from headers."""
    url = os.environ.get("OAUTH_CALLBACK_URL", "").strip()
    return url


def _connections_result_path(code, connection_id=None):
    query = {"oauth": code}
    if connection_id:
        query["connection"] = connection_id
    return f"/connections?{urllib.parse.urlencode(query)}"


def _callback_result(code, connection_id=None):
    """Return a safe, actionable result to the browser that started consent."""
    return http._redirect(
        _connections_result_path(code, connection_id),
        cookies=[f"{OAUTH_COOKIE}=; Path=/oauth/callback; Max-Age=0; HttpOnly; Secure; SameSite=Lax"],
    )


def console_start_requested(event):
    return (event.get("queryStringParameters") or {}).get("return") == "connections"


def _start_error(event, connection_id, status, message, result):
    if console_start_requested(event):
        return http._redirect(_connections_result_path(result, connection_id))
    return http._json_response(status, {"error": message})

def _claim_oauth_state(jti):
    """Consume an OAuth state ID exactly once. Returns False on replay."""
    from botocore.exceptions import ClientError

    table = boto3.resource("dynamodb").Table(os.environ["EXECUTIONS_TABLE"])
    try:
        table.put_item(
            Item={
                "execution_id": f"oauth-state:{jti}",
                "status": "consumed",
                "expires_at": int(time.time()) + 3600,
            },
            ConditionExpression="attribute_not_exists(execution_id)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True

def oauth_start(event, connection_id):
    connection = _connection(connection_id)
    if not connection:
        return _start_error(event, connection_id, 404, "Connection not found", "missing_connection")
    if connection["provider"] in connection_model.TOKEN_PROVIDERS:
        return _start_error(
            event, connection_id, 400,
            "This provider connects with a directly provided token; "
            "paste a new token in the connection form instead", "consent_unavailable",
        )
    if connection_model.is_zoom_webhook(connection):
        return _start_error(
            event, connection_id, 400, connection_model.ZOOM_WEBHOOK_SETUP_HINT, "consent_unavailable",
        )
    redirect_uri = oauth_callback_url()
    if not redirect_uri:
        return _start_error(
            event, connection_id, 503, "OAuth callback URL is not configured", "callback_configuration",
        )
    provider_name = connection["provider"]
    try:
        scopes = connection_grant_scopes(provider_name, connection.get("scopes"))
    except oauth_providers.ProviderError as exc:
        return _start_error(event, connection_id, 400, str(exc), "invalid_permissions")
    try:
        client_id, _ = oauth_clients.get(provider_name)
    except oauth_clients.ClientConfigError as exc:
        return _start_error(event, connection_id, 503, str(exc), "client_configuration")
    verifier = session._b64encode(os.urandom(48))
    challenge = session._b64encode(hashlib.sha256(verifier.encode()).digest())
    state = session._sign({
        "kind": "oauth",
        "connection_id": connection_id,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "jti": session._b64encode(os.urandom(16)),
        "operator_subject": session._session_subject(event),
        "exp": int(time.time()) + 600,
    })
    location = oauth_providers.authorization_url(
        provider_name,
        client_id=client_id,
        redirect_uri=redirect_uri,
        scopes=scopes,
        state=state,
        code_challenge=challenge,
    )
    return http._redirect(
        location,
        cookies=[f"{OAUTH_COOKIE}={state}; Path=/oauth/callback; Max-Age=600; HttpOnly; Secure; SameSite=Lax"],
    )

def _record_consent_attempt(connection_id, attempt, outcome, **detail):
    """Store the outcome of one consent attempt on the connection item.

    The browser only ever sees a redirect, so this is the CLI's (and the
    console's) way to learn why a connect did not produce the grant it asked
    for. Writing the ``last_consent`` attribute never bumps the version or
    ``updated_at`` by itself, so a refused attempt never looks like a stored
    grant. The one outcome that does store a grant (a partial one, kept
    because the provider retired the previous token; see
    ``oauth_callback``) says so with ``stored``.
    """
    if not connection_id:
        return
    record = {"attempt": attempt, "outcome": outcome, "at": now_iso(),
              **{key: value for key, value in detail.items() if value is not None}}
    try:
        boto3.resource("dynamodb").Table(os.environ["CONNECTIONS_TABLE"]).update_item(
            Key={"connection_id": connection_id},
            UpdateExpression="SET last_consent = :record",
            ConditionExpression="attribute_exists(connection_id)",
            ExpressionAttributeValues={":record": record},
        )
    except Exception:  # noqa: BLE001 — reporting must not mask the callback result
        logger.warning("consent attempt record failed", extra={"connection_id": connection_id})


def oauth_callback(event):
    query = event.get("queryStringParameters") or {}
    state = query.get("state", "")
    payload = session._verify(state, "oauth")
    if not payload:
        return _callback_result("session_expired")
    cookie_state = session._cookie(event, OAUTH_COOKIE)
    if cookie_state:
        if not hmac.compare_digest(state, cookie_state):
            return _callback_result("session_expired")
    elif not payload.get("operator_subject") or not payload.get("jti"):
        # Cookieless callbacks only for CLI-initiated flows, where the signed
        # state binds the operator subject and is single-use. Browser flows
        # always carry the state cookie set by oauth_start.
        return _callback_result("session_expired")
    connection_id = payload.get("connection_id")
    if not payload.get("jti") or not _claim_oauth_state(payload["jti"]):
        return _callback_result("session_expired", connection_id)
    def finish(code, **detail):
        _record_consent_attempt(connection_id, payload["jti"], code, **detail)
        return _callback_result(code, None if code == "connected" else connection_id)

    if query.get("error"):
        return finish("access_denied")
    session_subject = session._session_subject(event)
    operator = payload.get("operator_subject") or session_subject or "unknown"
    if session_subject and payload.get("operator_subject") != session_subject:
        session._audit_event(payload.get("connection_id", "unknown"), audit_log.CALLBACK,
                     session_subject, outcome="denied-wrong-operator")
        return finish("wrong_operator")
    connection = _connection(payload["connection_id"])
    if not connection or not query.get("code"):
        return finish("incomplete")

    try:
        client_id, client_secret = oauth_clients.get(connection["provider"])
    except oauth_clients.ClientConfigError as exc:
        return finish("client_configuration")
    try:
        previous = credentials.get_credential(connection["credential_id"])
    except KeyError:
        # No credential record yet: the first consent creates it.
        previous = {}
    try:
        token_data = oauth_providers.exchange_code(
            connection["provider"],
            code=query["code"],
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=payload["redirect_uri"],
            code_verifier=payload.get("code_verifier"),
        )
    except oauth_providers.ProviderError as exc:
        session._audit_event(connection["connection_id"], audit_log.CALLBACK, operator,
                     outcome="error", error=str(exc))
        return finish("exchange_failed")
    try:
        requested = set(connection_grant_scopes(
            connection["provider"], connection.get("scopes")))
    except (oauth_providers.ProviderError, oauth_providers.UnknownProviderError):
        # Stored scopes are normalized at create/edit; an item carrying none
        # (or a provider without an adapter, which cannot start this flow)
        # verifies against its stored list, exactly as before the Gmail
        # scope extension existed.
        requested = set(connection.get("scopes") or [])
    granted_raw = token_data.get("scope")
    missing = []
    if granted_raw:
        granted = set(str(granted_raw).split())
        missing = sorted(requested - granted)
    else:
        granted = requested
    # A partial grant is refused and the connection keeps the grant it had.
    # That is only safe while the provider still honors the stored refresh
    # token. Where a consent retires it (Zoom), the pair just minted is the
    # only one the provider will accept, so it is verified, bound and stored
    # below like a full grant, and the missing scopes are only reported.
    keeps_stored_grant = not (
        previous.get("refresh_token")
        and oauth_providers.consent_retires_stored_refresh_token(connection["provider"])
    )
    if missing and keeps_stored_grant:
        session._audit_event(connection["connection_id"], audit_log.CALLBACK, operator,
                     outcome="error", error="missing scopes")
        return finish("missing_scopes", requested=sorted(requested),
                      granted=sorted(granted), missing=missing)
    try:
        account_id, account_title = oauth_providers.verify_account(
            connection["provider"], token_data["access_token"],
        )
    except oauth_providers.ProviderError as exc:
        session._audit_event(connection["connection_id"], audit_log.CALLBACK, operator,
                     outcome="error", error=str(exc))
        return finish("verification_failed")
    try:
        connection_model.check_binding(connection, account_id)
    except connection_model.BindingError as exc:
        session._audit_event(connection["connection_id"], audit_log.CALLBACK, operator,
                     outcome="denied-account-mismatch", error=str(exc))
        return finish("wrong_account")
    stored = oauth_providers.normalize_token_data(
        token_data, previous_refresh_token=previous.get("refresh_token"),
    )
    if connection["provider"] == "slack":
        # Slack user tokens are long-lived with no refresh grant: no expiry
        # is stored, so health stays ok and issuance verifies instead of
        # refreshing (see tokens._slack_access_token).
        stored.pop("expires_at", None)
        stored.pop("refresh_token", None)
    credentials.put_credential(connection["credential_id"], stored, provider=connection["provider"])
    try:
        updated = connection_model.mark_connected(
            connection,
            verified_account_id=account_id,
            account_title=account_title,
            granted_scopes=sorted(granted),
            connected_by=operator,
        )
    except connection_model.BindingError as exc:
        session._audit_event(connection["connection_id"], audit_log.CALLBACK, operator,
                     outcome="error", error=str(exc))
        return finish("wrong_account")
    boto3.resource("dynamodb").Table(os.environ["CONNECTIONS_TABLE"]).put_item(Item=updated)
    if missing:
        session._audit_event(connection["connection_id"], audit_log.CALLBACK, operator,
                             outcome="error", error="missing scopes")
        return finish("missing_scopes", requested=sorted(requested),
                      granted=sorted(granted), missing=missing, stored=True)
    session._audit_event(connection["connection_id"], audit_log.CALLBACK, operator, outcome="ok")
    return finish("connected", granted=sorted(granted))
