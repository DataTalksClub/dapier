"""Provider access-token lifecycle for named connections.

- Returns a usable short-lived access token, refreshing when expired.
- Preserves a valid refresh token when rotation responses omit it.
- Verifies the provider account on every issuance and enforces the
  connection's binding: a different account never yields a token.
- Concurrent refreshes cannot regress the stored secret: writes are
  version-conditional with one retry after re-reading.
- A refresh the provider rejects (``invalid_grant``) marks the stored grant
  as dead, so every surface reads the connection as needing reconnection.
- Revocation clears tokens provider-side (best effort) and locally, so
  subsequent requests fail.
"""

import logging

from ..clock import now_iso
from . import records as connections
from .providers import oauth_clients, oauth_providers
from .records import BindingError
from .credentials import (
    VersionConflict,
    get_credential_record,
    put_credential_if_version,
)

logger = logging.getLogger(__name__)

STATUS_REVOKED = connections.STATUS_REVOKED
# The token endpoint's verdict on a refresh token it no longer accepts.
REJECTED_GRANT = "invalid_grant"
PROVIDER_TOKEN_HANDLERS = {}


def _slack_access_token(connection, stored, *, transport=None):
    """The connection's workspace token, verified on every issuance.

    Either shape works: an OAuth user token (``access_token``, from the
    consent flow) or a legacy pasted token (``token``). Slack tokens are
    long-lived with no refresh grant, so there is nothing to renew — the
    issuance re-verifies against ``auth.test`` (the same check the legacy
    path ran) and enforces the workspace binding before returning it.
    """
    from .providers import slack_tokens

    token = stored.get("access_token") or stored.get("token")
    if not token:
        raise TokenError(
            f"Connection {connection['connection_id']} has no stored Slack token")
    try:
        account_id, account_title = slack_tokens.verify_account(
            token, transport=transport)
    except slack_tokens.SlackTokenError as exc:
        raise TokenError(str(exc)) from None
    connections.check_binding(connection, account_id)
    return token, {"expires_at": None,
                   "scope": " ".join(connection.get("granted_scopes") or []),
                   "provider_account_id": account_id,
                   "account_title": account_title, "refreshed": False}


def register_token_handler(provider, handler):
    """Plugin-owned token issuance for non-OAuth credential lifecycles."""
    PROVIDER_TOKEN_HANDLERS[provider] = handler


class TokenError(Exception):
    """No usable access token is available for the connection."""


def _record(connection_id):
    return get_credential_record(f"oauth#{connection_id}")


def _stored_tokens(record):
    value = record.get("value") or {}
    if not isinstance(value, dict):
        return {}
    return value


def stored_value(connection_id):
    """The connection's stored credential value (tokens, expiry) for views.

    List/show handlers read this to enrich ``public_view`` with token
    health; the value itself never leaves the server.
    """
    return _stored_tokens(_record(connection_id))


def _client_override(stored):
    """Explicit client credentials stored with the record, if any.

    Legacy items and imported refresh tokens may be bound to a client other
    than the shared deploy-time one; their client credentials travel with
    the record and win over the shared configuration.
    """
    return {
        key: stored[key] for key in ("client_id", "client_secret") if stored.get(key)
    }


def _client_credentials(connection, stored):
    try:
        return oauth_clients.get(connection["provider"], **_client_override(stored))
    except oauth_clients.ClientConfigError as exc:
        raise TokenError(str(exc))


def refresh_and_store(connection, record, *, transport=None):
    """Refresh, verify, bind-check, then store. Returns ``(stored, refreshed)``.

    Raises TokenError (transient/verify problems, nothing stored; a grant
    the provider rejected only marks the stored value, see
    ``_mark_rejected_grant``) or BindingError (account mismatch, nothing
    stored, caller must audit loudly).
    """
    stored = _stored_tokens(record)
    refresh_token = stored.get("refresh_token")
    if not refresh_token:
        raise TokenError(f"Connection {connection['connection_id']} has no refresh token")
    client_id, client_secret = _client_credentials(connection, stored)
    try:
        response = oauth_providers.refresh_access_token(
            connection["provider"],
            refresh_token=refresh_token,
            client_id=client_id,
            client_secret=client_secret,
            transport=transport,
        )
    except oauth_providers.ProviderError as exc:
        if exc.code == REJECTED_GRANT:
            _mark_rejected_grant(connection, record, stored)
        raise TokenError(str(exc))
    normalized = oauth_providers.normalize_token_data(
        response, previous_refresh_token=refresh_token,
        previous_scope=stored.get("scope") or " ".join(connection.get("granted_scopes") or []),
    )
    try:
        account_id, account_title = oauth_providers.verify_account(
            connection["provider"], normalized["access_token"], transport=transport,
        )
    except oauth_providers.ProviderError as exc:
        raise TokenError(str(exc))
    connections.check_binding(connection, account_id)
    new_value = {**_client_override(stored), **normalized}
    expected = record.get("version", 0)
    try:
        put_credential_if_version(
            f"oauth#{connection['connection_id']}", new_value,
            provider=connection["provider"], expected_version=expected,
        )
    except VersionConflict:
        raise
    return new_value, True, account_id, account_title


def _mark_rejected_grant(connection, record, stored):
    """Note the token endpoint's rejection on the stored value, best effort.

    The unchanged value plus ``REFRESH_REJECTED``, written like a refresh:
    a concurrent write that already replaced the record wins, and a failure
    to record never masks the refresh result itself.
    """
    try:
        put_credential_if_version(
            f"oauth#{connection['connection_id']}",
            {**stored, connections.REFRESH_REJECTED: {
                "error": REJECTED_GRANT, "at": now_iso()}},
            provider=connection["provider"], expected_version=record.get("version", 0),
        )
    except Exception:  # noqa: BLE001 — reporting must not mask the refresh result
        logger.warning("refresh rejection record failed",
                       extra={"connection_id": connection.get("connection_id")})


def get_access_token(connection, *, transport=None, _retry=True):
    """Return ``(access_token, info)`` with a verified provider identity.

    ``info`` carries ``expires_at``, ``scope``, ``provider_account_id``,
    ``account_title``, and ``refreshed``. Raises TokenError or BindingError.
    """
    if connection.get("status") == STATUS_REVOKED:
        raise TokenError(f"Connection {connection['connection_id']} is revoked")
    record = _record(connection["connection_id"])
    stored = _stored_tokens(record)
    handler = PROVIDER_TOKEN_HANDLERS.get(connection.get("provider"))
    if handler:
        return handler(connection, stored, transport=transport)
    if connection.get("provider") == "slack":
        return _slack_access_token(connection, stored, transport=transport)
    if connection.get("provider") in connections.TOKEN_PROVIDERS:
        from .importing import verify_token_provider
        token = stored.get("token")
        if not token:
            raise TokenError("Connection has no stored provider token")
        try:
            account_id, account_title = verify_token_provider(
                connection["provider"], token, transport=transport)
        except Exception:
            raise TokenError("Provider rejected the stored token or is unavailable") from None
        connections.check_binding(connection, account_id)
        return token, {"expires_at": None,
                       "scope": " ".join(connection.get("granted_scopes") or []),
                       "provider_account_id": account_id,
                       "account_title": account_title, "refreshed": False}
    access_token = stored.get("access_token")
    missing_scope_metadata = (not stored.get("scope") and stored.get("refresh_token")
                              and connection.get("granted_scopes"))
    if access_token and not oauth_providers.is_expired(stored) and not missing_scope_metadata:
        try:
            account_id, account_title = oauth_providers.verify_account(
                connection["provider"], access_token, transport=transport,
            )
        except oauth_providers.ProviderError as exc:
            # The token looks fresh locally but the provider rejected it
            # (revoked or rotated server-side). One refresh attempt is the
            # way out — without it the connection wedges until the stored
            # expiry passes despite a perfectly good refresh token. The
            # re-verify and binding check happen inside refresh_and_store;
            # a second consecutive verify failure ends in the TokenError
            # below, so a genuinely dead credential still fails loudly.
            if _retry and stored.get("refresh_token"):
                try:
                    new_value, _, account_id, account_title = refresh_and_store(
                        connection, record, transport=transport,
                    )
                except VersionConflict:
                    raise TokenError("Concurrent refresh conflict; retry the request")
                return new_value["access_token"], {
                    "expires_at": new_value.get("expires_at"),
                    "scope": new_value.get("scope", ""),
                    "provider_account_id": account_id,
                    "account_title": account_title,
                    "refreshed": True,
                }
            raise TokenError(str(exc))
        connections.check_binding(connection, account_id)
        return access_token, {
            "expires_at": stored.get("expires_at"),
            "scope": stored.get("scope", ""),
            "provider_account_id": account_id,
            "account_title": account_title,
            "refreshed": False,
        }
    try:
        new_value, _, account_id, account_title = refresh_and_store(
            connection, record, transport=transport,
        )
    except VersionConflict:
        if not _retry:
            raise TokenError("Concurrent refresh conflict; retry the request")
        fresh = _record(connection["connection_id"])
        fresh_stored = _stored_tokens(fresh)
        if fresh_stored.get("access_token") and not oauth_providers.is_expired(fresh_stored):
            return get_access_token(connection, transport=transport, _retry=False)
        try:
            new_value, _, account_id, account_title = refresh_and_store(
                connection, fresh, transport=transport,
            )
        except VersionConflict:
            raise TokenError("Concurrent refresh conflict; retry the request")
    return new_value["access_token"], {
        "expires_at": new_value.get("expires_at"),
        "scope": new_value.get("scope", ""),
        "provider_account_id": account_id,
        "account_title": account_title,
        "refreshed": True,
    }


def revoke_connection(connection, *, transport=None):
    """Revoke tokens and mark the connection revoked. Returns the updated item."""
    record = _record(connection["connection_id"])
    stored = _stored_tokens(record)
    # Providers whose revoke endpoint authenticates the client (Zoom) get the
    # shared credentials; an unconfigured client degrades to the same
    # best-effort attempt every provider gets.
    try:
        client_id, client_secret = oauth_clients.get(connection["provider"])
    except (oauth_clients.ClientConfigError, KeyError):
        client_id = client_secret = ""
    for token in (stored.get("access_token"), stored.get("refresh_token")):
        if token:
            oauth_providers.revoke_token(connection["provider"], token,
                                         transport=transport,
                                         client_id=client_id,
                                         client_secret=client_secret)
    cleared = _client_override(stored)
    try:
        put_credential_if_version(
            f"oauth#{connection['connection_id']}", cleared,
            provider=connection["provider"], expected_version=record.get("version", 0),
        )
    except VersionConflict:
        fresh = _record(connection["connection_id"])
        fresh_stored = _stored_tokens(fresh)
        put_credential_if_version(
            f"oauth#{connection['connection_id']}",
            _client_override(fresh_stored),
            provider=connection["provider"], expected_version=fresh.get("version", 0),
        )
    updated = dict(connection)
    updated["status"] = STATUS_REVOKED
    return updated
