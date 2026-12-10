"""Operator imports and pasted-token verification for provider connections."""
from .. import audit
from . import credentials, zoom
from . import records as connections
from .providers import oauth_clients, oauth_providers, slack_tokens, telegram_api

CONNECTION_SAVERS = {}


def register_connection_saver(provider, save):
    """Plugin-owned verification/save, shared by console and CLI import."""
    connections.TOKEN_PROVIDERS.add(provider)
    CONNECTION_SAVERS[provider] = save


TOKEN_PROVIDER_VERIFIERS = {}
TOKEN_PROVIDER_SCOPES = {}


def register_token_provider(provider, verify, *, scopes=()):
    """Plugin seam for a provider whose credential is supplied directly."""
    connections.TOKEN_PROVIDERS.add(provider)
    TOKEN_PROVIDER_VERIFIERS[provider] = verify
    TOKEN_PROVIDER_SCOPES[provider] = list(scopes)


def verify_token_provider(provider, token, *, transport=None):
    """Verify a pasted token against its provider. Returns ``(account_id, title)``.

    Slack workspaces verify via ``auth.test``; Telegram bots via ``getMe``.
    Both fail closed before anything is stored.
    """
    from .providers import telegram_api

    if provider in TOKEN_PROVIDER_VERIFIERS:
        return TOKEN_PROVIDER_VERIFIERS[provider](token, transport=transport)
    if provider == "slack":
        token = slack_tokens.validate_token(token)
        return slack_tokens.verify_account(token)
    token = telegram_api.validate_token(token)
    return telegram_api.get_me(token)


def token_secret_value(provider, token, body, credential_id):
    """The credential value for a token-provider save: the verified token
    plus, for Slack, the Events API signing secret (supplied now or kept
    from the stored value) that the ``/hooks/slack/{connection_id}``
    trigger verifies deliveries with.

    Raises ValueError on a malformed signing secret; callers map that to 400.
    """
    value = {"token": token}
    if str(provider or "").lower() != "slack":
        return value
    supplied = str((body or {}).get("signing_secret") or "").strip()
    if not supplied:
        try:
            stored = credentials.get_credential(credential_id)
        except KeyError:
            stored = {}
        supplied = str(stored.get("signing_secret") or "")
    if supplied:
        value["signing_secret"] = _validate_slack_signing_secret(supplied)
    return value


def _validate_slack_signing_secret(value):
    if not isinstance(value, str) or not 16 <= len(value.strip()) <= 256:
        raise ValueError("The Slack signing secret must be 16-256 characters")
    return value.strip()


def save_slack_signing_secret(connection, signing_secret, *, operator_subject, audit_event):
    """Update the signing secret from either operator surface."""
    if not connection:
        return 404, {"error": "Connection not found"}
    if connection.get("provider") != "slack":
        return 400, {"error": "Signing secrets can only be edited on Slack connections"}
    try:
        signing_secret = _validate_slack_signing_secret(signing_secret)
    except ValueError as exc:
        return 400, {"error": str(exc)}

    credential_id = connection.get("credential_id")
    if not credential_id or not credentials.update_slack_signing_secret(credential_id, signing_secret):
        return 400, {"error": "This Slack connection needs a stored token before setting its signing secret"}
    connection_id = connection["connection_id"]
    audit_event(connection_id, audit.CONNECT, operator_subject or "unknown", outcome="ok")
    return 200, {"connection_id": connection_id, "provider": "slack"}


def save_token_connection(body, *, operator_subject, connections_table, audit_event,
                          action, reuse_stored_token=False):
    """Create/update a pasted-token connection (Slack, Telegram) — the one
    chain the console save and the operator import both drive.

    The token is verified against its provider before anything is stored, so
    a saved connection always carries a checked identity. ``audit_event`` is
    the surface's audit writer — the console session trail
    (``session._audit_event``, action ``connect``) or the operator trail
    (``audit.emit``, action ``import``); it fires once per failure point and
    once on success, exactly as each surface did before the paths unified.
    ``reuse_stored_token`` lets the console edit re-verify the already-stored
    credential's token when the body omits a new one; the import path keeps
    requiring an explicit token.

    Returns ``(status_code, payload)``.
    """
    provider = str(body.get("provider") or "").strip().lower()
    if provider in CONNECTION_SAVERS:
        return CONNECTION_SAVERS[provider](body, operator_subject=operator_subject,
            connections_table=connections_table, audit_event=audit_event, action=action,
            reuse_stored_token=reuse_stored_token)
    actor = operator_subject or "unknown"
    try:
        fields = connections.validate_new_connection(body)
    except connections.ConnectionError as exc:
        return 400, {"error": str(exc)}
    if fields["provider"] in TOKEN_PROVIDER_SCOPES:
        fields["scopes"] = list(TOKEN_PROVIDER_SCOPES[fields["provider"]])
    if fields["provider"] == "slack":
        # A pasted workspace token carries its own scopes: the OAuth consent
        # defaults must not leak into a token save (a bot token holds no
        # user scopes). Explicit scopes ride through; an omitted list keeps
        # the connection's previous scopes, else stays empty.
        raw = body.get("scopes")
        if raw is None:
            try:
                stored_previous = connections.get_connection(
                    connections_table, fields["connection_id"])
            except Exception:  # noqa: BLE001 — an unscannable table only loses the fallback
                stored_previous = None
            fields["scopes"] = list((stored_previous or {}).get("scopes") or [])
        else:
            if isinstance(raw, str):
                raw = raw.split()
            fields["scopes"] = sorted(
                {scope for scope in raw if isinstance(scope, str) and scope.strip()})
    token = str(body.get("token") or "").strip()
    if not token and reuse_stored_token:
        # An edit without a re-pasted token re-verifies the stored one.
        try:
            token = str(credentials.get_credential(
                connections.credential_id_for(fields["connection_id"])).get("token") or "").strip()
        except KeyError:
            token = None
    if not token:
        if reuse_stored_token:
            error = ("A Slack bot (xoxb-) or user (xoxp-) token is required"
                     if fields["provider"] == "slack"
                     else "A provider token is required")
        else:
            error = "This provider imports with a token, not an authorized-user file"
        return 400, {"error": error}
    try:
        account_id, account_title = verify_token_provider(fields["provider"], token)
    except (slack_tokens.SlackTokenError, telegram_api.TelegramApiError, ValueError) as exc:
        audit_event(fields["connection_id"], action, actor, outcome="error", error=str(exc))
        return 400, {"error": str(exc)}
    previous = connections.get_connection(connections_table, fields["connection_id"])
    try:
        item = connections.build_item(fields, owner_subject=operator_subject, previous=previous)
        connections.check_binding(item, account_id)
        item = connections.mark_connected(
            item, verified_account_id=account_id, account_title=account_title,
            granted_scopes=fields["scopes"], connected_by=operator_subject,
        )
    except connections.BindingError as exc:
        audit_event(fields["connection_id"], action, actor,
                    outcome="denied-account-mismatch", error=str(exc))
        return 409, {"error": str(exc)}
    except connections.ConnectionError as exc:
        audit_event(fields["connection_id"], action, actor, outcome="error", error=str(exc))
        return 400, {"error": str(exc)}
    if fields["provider"] == "slack":
        # The workspace title is shared by every token for that workspace;
        # who this token acts as (an app or a person) tells them apart.
        item["account_identity"] = slack_tokens.describe_token(token)
    try:
        secret_value = token_secret_value(fields["provider"], token, body, item["credential_id"])
    except ValueError as exc:
        audit_event(fields["connection_id"], action, actor, outcome="error", error=str(exc))
        return 400, {"error": str(exc)}
    credentials.put_credential(item["credential_id"], secret_value, provider=item["provider"])
    connections.put_connection(connections_table, item)
    audit_event(item["connection_id"], action, actor, outcome="ok")
    return 200, connections.public_view(item)

def _import_token_connection(body, *, operator_subject, connections_table):
    """Operator import for pasted-token providers over the CLI's bearer
    authentication: the token must be supplied explicitly (no stored-token
    fallback) and the trail records the ``import`` action."""
    return save_token_connection(
        body, operator_subject=operator_subject, connections_table=connections_table,
        audit_event=audit.emit, action=audit.IMPORT)

def import_core(body, *, operator_subject, connections_table):
    """Shared operator import. Returns ``(status_code, payload)``.

    Token providers (Slack, Telegram) import a verified pasted token; OAuth
    providers transfer the supplied refresh credential without logging it,
    verify refresh + provider account before storing, and bind the
    connection. Existing backups are never touched.
    """
    if str(body.get("provider", "")).strip().lower() == "zoom":
        status, payload = zoom.save(body, operator_subject=operator_subject,
                                    connections_table=connections_table)
        audit.emit(str(body.get("connection_id", "zoom")), audit.IMPORT, operator_subject,
                   outcome="ok" if status == 200 else "error")
        return status, payload
    provider = str(body.get("provider", "")).strip().lower()
    if provider in connections.TOKEN_PROVIDERS or (
            provider == "slack" and isinstance(body.get("token"), str)
            and body["token"].strip()):
        # Slack is an OAuth provider now, but a pasted workspace token still
        # imports through the legacy token path (bot connections, operator
        # paste). OAuth Slack connections never import: they are created and
        # consented, not transferred.
        return _import_token_connection(
            body, operator_subject=operator_subject, connections_table=connections_table)
    if provider == "slack":
        return 400, {"error": "Slack imports with a token (--token-file); "
                              "new Slack connections use OAuth consent "
                              "(connections create + connect)"}
    if not isinstance(body.get("authorized_user"), dict):
        return 400, {"error": "An authorized-user credential object is required"}
    try:
        fields = connections.validate_new_connection(body)
    except connections.ConnectionError as exc:
        return 400, {"error": str(exc)}
    refresh_token = body["authorized_user"].get("refresh_token")
    if not refresh_token:
        return 400, {"error": "The authorized-user object has no refresh token"}

    try:
        client_id, client_secret = oauth_clients.get(
            fields["provider"],
            client_id=fields.get("client_id"),
            client_secret=fields.get("client_secret"),
        )
    except oauth_clients.ClientConfigError as exc:
        return 400, {"error": str(exc)}

    try:
        token_data = oauth_providers.refresh_access_token(
            fields["provider"],
            refresh_token=refresh_token,
            client_id=client_id,
            client_secret=client_secret,
        )
    except oauth_providers.ProviderError as exc:
        audit.emit(fields["connection_id"], audit.IMPORT, operator_subject,
                   outcome="error", error=str(exc))
        return 400, {"error": f"Refresh check failed: {exc}"}
    try:
        account_id, account_title = oauth_providers.verify_account(
            fields["provider"], token_data["access_token"],
        )
    except oauth_providers.ProviderError as exc:
        audit.emit(fields["connection_id"], audit.IMPORT, operator_subject,
                   outcome="error", error=str(exc))
        return 400, {"error": f"Could not verify the provider account: {exc}"}

    previous = connections.get_connection(connections_table, fields["connection_id"])
    try:
        item = connections.build_item(fields, owner_subject=operator_subject, previous=previous)
        connections.check_binding(item, account_id)
        item = connections.mark_connected(
            item, verified_account_id=account_id, account_title=account_title,
            granted_scopes=fields["scopes"], connected_by=operator_subject,
        )
    except connections.ConnectionError as exc:
        audit.emit(fields["connection_id"], audit.IMPORT, operator_subject,
                   outcome="denied-account-mismatch", error=str(exc))
        status = 409 if isinstance(exc, connections.BindingError) else 400
        return status, {"error": str(exc)}
    # Refresh tokens issued by a client other than the shared one stay bound
    # to it: keep the explicit client credentials with the record so refresh
    # continues to work (tokens._client_override).
    stored = {
        key: fields[key] for key in ("client_id", "client_secret") if fields.get(key)
    }
    stored.update(oauth_providers.normalize_token_data(
        token_data, previous_refresh_token=refresh_token,
    ))
    credentials.put_credential(item["credential_id"], stored, provider=item["provider"])
    connections.put_connection(connections_table, item)
    audit.emit(item["connection_id"], audit.IMPORT, operator_subject, outcome="ok")
    return 200, connections.public_view(item)
