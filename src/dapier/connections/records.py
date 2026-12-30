"""Named OAuth connection records.

A connection binds one provider account to one ``connection_id``. Bearer
credentials always live in the credentials store; this module owns the
DynamoDB metadata item only:

- ``connection_id`` (HASH key), ``provider``
- ``scopes`` (requested), ``granted_scopes``
- ``expected_account_id`` / ``verified_account_id`` / ``account_title``
- ``owner_subject`` (stable DTC subject that connected it)
- ``credential_id`` (pointer into the credentials store, never a secret)
- ``status``: ``ready`` (created, awaiting consent) or ``connected``
- ``version`` (bumped on every metadata edit), timestamps
"""

import logging
import re
import secrets
from datetime import datetime, timezone

from ..clock import now_iso
from ..paging import decode_token, encode_token
from . import services as connection_services
from .providers import oauth_providers, slack_tokens

logger = logging.getLogger(__name__)

CONNECTION_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,62}")
# Full intake/identity paths strip to the origin so operators can paste
# either https://ops.dtcdev.click or a complete /api/v1/intake/... URL.
_DATAOPS_URL_SUFFIXES = (
    "/api/v1/intake/leads",
    "/api/v1/intake/email-documents",
    "/api/me",
    "/api",
)
# Path segments under /api/*/connections/ that name a route, not a record.
RESERVED_CONNECTION_IDS = {"resolve", "import"}

STATUS_READY = "ready"
STATUS_CONNECTED = "connected"
# Set by the token lifecycle (connections.tokens) after provider-side
# revocation; the connection must be reconnected before any use.
STATUS_REVOKED = "revoked"

# Key the token lifecycle (connections.tokens) sets on the stored token value
# when the provider rejected its refresh with ``invalid_grant``: the grant is
# dead until a new consent. It lives beside the token, not on the connection
# item, because the worker may write this record but not operator connections;
# the next stored grant (a successful refresh or a consent) has no such key.
REFRESH_REJECTED = "refresh_rejected"

# Providers that authenticate with a directly supplied token instead of an
# OAuth consent round-trip (see importing.save_token_connection). Slack used
# to be one of these; since the user-token OAuth flow (see oauth_providers)
# Slack connects through consent like every other OAuth provider, while the
# paste path stays for legacy bot tokens. Zoom's meeting
# connections are regular OAuth; its webhook signing token is not a provider
# credential — the console's webhook setup has its own provider=="zoom" path.
TOKEN_PROVIDERS = {"telegram"}


def is_zoom_webhook(item):
    """A Zoom connection without API scopes is a webhook-only connection:
    it holds an event signing secret, and Zoom's endpoint validation (not
    OAuth consent) moves it from ready to connected."""
    return item.get("provider") == "zoom" and not item.get("scopes")


def uses_oauth_consent(item):
    """Whether finishing or renewing this connection goes through OAuth
    consent — not for pasted-token providers or Zoom webhook connections."""
    return item.get("provider") not in TOKEN_PROVIDERS and not is_zoom_webhook(item)


ZOOM_WEBHOOK_SETUP_HINT = (
    "Zoom webhook connections have no OAuth consent; setup finishes when Zoom "
    "validates the connection's callback URL in the app's event subscription"
)


class ConnectionError(ValueError):
    """The connection request or transition is invalid."""


class BindingError(ConnectionError):
    """The verified provider account does not match the bound account."""


def validate_connection_id(connection_id):
    connection_id = str(connection_id or "").strip().lower()
    if not CONNECTION_ID_RE.fullmatch(connection_id):
        raise ConnectionError(
            "Connection ID must use lowercase letters, numbers, dashes, or underscores"
        )
    if connection_id in RESERVED_CONNECTION_IDS:
        raise ConnectionError(f"'{connection_id}' is reserved; pick another connection ID")
    return connection_id


def new_connection_id(provider):
    """An opaque internal key for a new connection (``google-3f9a1c``)."""
    prefix = re.sub(r"[^a-z0-9]", "", str(provider or "").lower())[:20] or "conn"
    return f"{prefix}-{secrets.token_hex(3)}"


def validate_new_connection(body):
    """Validate a create/edit request body. Returns cleaned fields.

    Raises ConnectionError with a user-facing message. Never returns secrets.
    OAuth client credentials are not required: they deploy with the stack
    (see ``oauth_clients``). Explicit values are still accepted here — the
    CLI import path uses them for refresh tokens issued by another client.
    """
    body = body or {}
    provider = str(body.get("provider", "")).strip().lower()
    raw_id = str(body.get("connection_id") or "").strip()
    # New connections need no hand-picked name: people address them as
    # "<service> <account>" (see refs), so the key is an opaque internal id.
    connection_id = (validate_connection_id(raw_id) if raw_id
                     else new_connection_id(provider))
    if provider not in oauth_providers.PROVIDERS and provider not in TOKEN_PROVIDERS:
        raise ConnectionError(
            f"Provider must be one of: "
            f"{', '.join(sorted(set(oauth_providers.PROVIDERS) | TOKEN_PROVIDERS))}"
        )
    client_id = str(body.get("client_id", "")).strip() or None
    client_secret = str(body.get("client_secret", "")).strip() or None
    raw_scopes = body.get("scopes", [])
    if isinstance(raw_scopes, str):
        raw_scopes = raw_scopes.split()
    scopes = [scope for scope in raw_scopes if isinstance(scope, str) and scope.strip()]
    try:
        if provider in oauth_providers.PROVIDERS:
            scopes = oauth_providers.normalize_scopes(provider, scopes)
        else:
            # Token providers carry their scopes in the token itself.
            scopes = sorted({scope for scope in scopes if scope})
    except oauth_providers.ProviderError as exc:
        raise ConnectionError(str(exc))
    expected_account_id = str(body.get("expected_account_id", "") or "").strip() or None
    root_path = body.get("root_path")
    root_path = "" if root_path is None else str(root_path).strip()
    if root_path:
        if provider != "dropbox":
            raise ConnectionError("root_path applies only to Dropbox connections")
        root_path = root_path.strip("/")
        root_path = f"/{root_path}" if root_path else ""
    url = None
    if "url" in body:
        if provider != "dataops":
            if str(body.get("url") or "").strip():
                raise ConnectionError("url applies only to DataOps connections")
            url = ""
        else:
            url = normalize_dataops_url(body.get("url"))
    return {
        "connection_id": connection_id,
        "provider": provider,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": scopes,
        "expected_account_id": expected_account_id,
        # None = the request didn't mention it (build_item keeps the previous
        # value); "" = explicitly clear (list the whole Dropbox).
        "root_path": root_path if "root_path" in body else None,
        "url": url,
    }


def normalize_dataops_url(raw):
    """https origin for a DataOps connection. Full intake paths strip to origin."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if not re.match(r"^https://[^\s/]+", text, flags=re.I):
        raise ConnectionError(
            "DataOps url must be an https origin, e.g. https://ops.dtcdev.click")
    if re.search(r"\s", text):
        raise ConnectionError("DataOps url must not contain whitespace")
    text = text.rstrip("/")
    lowered = text.lower()
    for suffix in _DATAOPS_URL_SUFFIXES:
        if lowered.endswith(suffix):
            text = text[: -len(suffix)].rstrip("/")
            break
    return text


def credential_id_for(connection_id):
    return f"oauth#{connection_id}"


def build_item(fields, *, owner_subject, previous=None):
    """Build the DynamoDB item for a create or edit.

    Edits preserve the verified provider binding and bump ``version``.
    Changing ``expected_account_id`` after first verified consent requires
    ``replace_binding=True`` in ``fields``.
    """
    now = now_iso()
    previous = previous or {}
    verified = previous.get("verified_account_id")
    if verified and fields.get("expected_account_id") != previous.get("expected_account_id"):
        if not fields.get("replace_binding"):
            raise BindingError(
                "This connection is already bound to a verified provider account; "
                "reconnect with an explicit binding replacement to change it"
            )
        verified = None
    return {
        "connection_id": fields["connection_id"],
        "provider": fields["provider"],
        "scopes": fields["scopes"],
        "granted_scopes": list(previous.get("granted_scopes") or []),
        "expected_account_id": fields.get("expected_account_id"),
        # None = the request didn't mention it; "" = explicitly clear (list
        # the whole Dropbox).
        "root_path": (previous.get("root_path") or "") if fields.get("root_path") is None
        else fields["root_path"],
        "url": (previous.get("url") or "") if fields.get("url") is None
        else fields["url"],
        "verified_account_id": verified,
        "account_title": previous.get("account_title"),
        "owner_subject": owner_subject or previous.get("owner_subject"),
        "credential_id": credential_id_for(fields["connection_id"]),
        "status": previous.get("status", STATUS_READY),
        "version": int(previous.get("version", 0)) + 1,
        "created_at": previous.get("created_at", now),
        "updated_at": now,
        **({"connected_at": previous["connected_at"]} if previous.get("connected_at") else {}),
        **({"connected_by": previous["connected_by"]} if previous.get("connected_by") else {}),
        **({"account_identity": previous["account_identity"]}
           if previous.get("account_identity") else {}),
    }


def check_binding(item, verified_account_id):
    """Enforce the provider-account binding for ``item``.

    The account ID is immutable after first verified consent: binding a
    different account (e.g. the DataTalksClub channel onto ``youtube-personal``)
    raises BindingError before the connection is marked ready.
    """
    expected = item.get("expected_account_id")
    if expected and verified_account_id != expected:
        raise BindingError(
            f"Provider account {verified_account_id} does not match the expected "
            f"account for connection {item['connection_id']}"
        )
    bound = item.get("verified_account_id")
    if bound and verified_account_id != bound:
        raise BindingError(
            f"Connection {item['connection_id']} is already bound to a different "
            "provider account; reconnect with an explicit binding replacement"
        )
    return verified_account_id


def mark_connected(item, *, verified_account_id, account_title, granted_scopes, connected_by):
    """Return an updated item marked connected after verification."""
    check_binding(item, verified_account_id)
    now = now_iso()
    updated = dict(item)
    updated.update({
        "verified_account_id": verified_account_id,
        "account_title": account_title,
        "granted_scopes": granted_scopes,
        "status": STATUS_CONNECTED,
        "connected_at": now,
        "connected_by": connected_by,
        "updated_at": now,
        "version": int(item.get("version", 0)) + 1,
    })
    return updated


def token_expires_at(stored):
    """The stored token's expiry as an ISO instant, or None when it has none.

    ``stored`` is the connection's credential value (tokens live in the
    credentials store, not the metadata item); ``expires_at`` there is an
    epoch-seconds timestamp. Only the expiry field is read — no secret
    passes through.
    """
    try:
        epoch = int((stored or {}).get("expires_at"))
    except (TypeError, ValueError):
        return None
    if epoch <= 0:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def auto_refresh(item, stored=None):
    """Whether the connected grant has a credential for automatic renewal."""
    return item.get("status") == "connected" and (bool((stored or {}).get("refresh_token"))
        or (item.get("llm_config") or {}).get("auth_type") == "anthropic_oidc")


def health(item, stored=None, *, now=None):
    """Offline health: expiry needs consent only without automatic renewal.

    A stored refresh credential allows get_access_token to renew on demand,
    except one the provider already rejected at refresh (``REFRESH_REJECTED``
    on the stored value): that grant has no renewal left and reads expired
    until a new consent. This is capability metadata, not a live provider
    check; other revoked grants still need reconnection, and their rejection
    surfaces when used/tested.
    """
    stored = stored or {}
    if item.get("status") == STATUS_REVOKED or stored.get(REFRESH_REJECTED):
        return "expired"
    if auto_refresh(item, stored) or "expires_at" not in stored:
        return "ok"
    return "expired" if oauth_providers.is_expired(stored, now=now) else "ok"


def account_identity(item, stored=None):
    """Who the credential acts as inside its account — ``{kind, name, label}``
    with kind ``app`` or ``user`` — or None where the account says it all.

    Slack records it at verification (several tokens for one workspace share
    the workspace title). Connections verified before that carry none; their
    kind still follows from the stored token's prefix until the next Test or
    save fills in the name.
    """
    identity = item.get("account_identity")
    if not isinstance(identity, dict) and item.get("provider") == "slack":
        kind = slack_tokens.token_kind((stored or {}).get("token")
                                       or (stored or {}).get("access_token"))
        identity = {"kind": kind, "name": None} if kind else None
    if not isinstance(identity, dict) or not identity.get("kind"):
        return None
    view = {"kind": identity["kind"], "name": identity.get("name") or None}
    view["label"] = slack_tokens.identity_label(view)
    return view


def public_view(item, stored=None):
    """Metadata safe for list/status responses (never secrets).

    ``stored`` is the connection's credential value when the caller has it
    (listing/show handlers read the store); the view then also carries
    ``token_expires_at`` (ISO, None without a stored expiry) and the
    ``auto_refresh`` capability and computed ``health`` so surfaces can flag connections needing
    reconnection.
    """
    return {
        **({"llm_config": item["llm_config"]} if item.get("llm_config") else {}),
        "connection_id": item.get("connection_id"),
        "provider": item.get("provider"),
        "scopes": item.get("scopes", []),
        "granted_scopes": item.get("granted_scopes", []),
        **({"last_consent": item["last_consent"]} if item.get("last_consent") else {}),
        "expected_account_id": item.get("expected_account_id"),
        "root_path": item.get("root_path") or "",
        "url": item.get("url") or "",
        "verified_account_id": item.get("verified_account_id"),
        "account_title": item.get("account_title"),
        "account_identity": account_identity(item, stored),
        "status": item.get("status"),
        "oauth_consent": uses_oauth_consent(item),
        "health": health(item, stored),
        "token_expires_at": token_expires_at(stored),
        "auto_refresh": auto_refresh(item, stored),
        "version": item.get("version"),
        "updated_at": item.get("updated_at"),
        "connected_at": item.get("connected_at"),
        "services": connection_services.services_for(item),
        "refs": _refs_for(item),
    }


def _refs_for(item):
    from . import refs
    return refs.refs_for(item)


def get_connection(table, connection_id):
    """The record keyed exactly ``connection_id`` (management paths: create,
    edit, delete must never land on a different record by resolution)."""
    return table.get_item(Key={"connection_id": connection_id}).get("Item")


def find_connection(table, connection_id):
    """The connection a flow names: the record keyed ``connection_id``, else
    the one a human reference (``drive alexey@datatalks.club``) resolves to.
    Runtime lookups (actions, triggers) use this so flows may write either.
    Raises LookupError (refs.RefError for an unknown or ambiguous
    reference) with a message worth surfacing."""
    key = str(connection_id or "").strip()
    if not key:
        raise LookupError("No connection named")
    if CONNECTION_ID_RE.fullmatch(key):
        item = table.get_item(Key={"connection_id": key}).get("Item")
        if item:
            return item
    from . import refs
    try:
        candidates = _scan_all(table)
    except Exception:  # noqa: BLE001 — an unscannable table only loses resolution
        raise refs.RefError(f"Connection '{key}' not found") from None
    return refs.resolve(candidates, key)


def put_connection(table, item):
    table.put_item(Item=item)
    return item


def list_connections(table, limit=50):
    return table.scan(Limit=limit).get("Items", [])


# The paged list (api_list_connections). Connection metadata is small and
# nothing may silently clip at a scan page (connection #51 used to be
# unreachable through the overview's Limit=50 scan), so the list walks the
# whole table — bounded like every other walk — and windows the sorted
# result with an opaque token, the same contract as the runs list.
CONNECTIONS_DEFAULT_LIMIT = 50
CONNECTIONS_MAX_LIMIT = 200
CONNECTIONS_SCAN_PAGE = 300
CONNECTIONS_MAX_SCAN_PAGES = 100


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sort_key(item):
    """Connection-id order, so paging is stable across calls."""
    return str(item.get("connection_id") or "")


def _encode_token(item):
    """Opaque stateless page token: the last row's sort key."""
    return encode_token({"c": _sort_key(item)})


def _decode_token(token):
    """The connection id behind a page token, or None."""
    data = decode_token(token)
    if not data:
        return None
    return str(data.get("c") or "") or None


def _scan_all(table):
    """Every connection record, walking scan pages (bounded)."""
    items = []
    kwargs = {"Limit": CONNECTIONS_SCAN_PAGE}
    for _ in range(CONNECTIONS_MAX_SCAN_PAGES):
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        last = page.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def api_list_connections(table, limit=None, next_token=None):
    """The paged connections list: ``(status, payload)``.

    Rows sort by connection id; ``paging.next`` carries the last returned
    row's sort key and the follow-up call passes it back as ``next_token``
    to start strictly after that row. An unparseable token is a 400. The
    shape is backward compatible — ``connections`` plus an additive
    ``paging`` block, the same contract as the runs list.
    """
    limit = max(1, min(_int(limit) or CONNECTIONS_DEFAULT_LIMIT, CONNECTIONS_MAX_LIMIT))
    token_key = _decode_token(next_token) if next_token else None
    if next_token and token_key is None:
        return 400, {"error": "Invalid page token"}
    items = sorted(_scan_all(table), key=_sort_key)
    if token_key is not None:
        items = [item for item in items if _sort_key(item) > token_key]
    page = items[:limit]
    more = len(items) > limit
    return 200, {
        "connections": page,
        "paging": {
            "next": _encode_token(page[-1]) if more and page else None,
            "limit": limit,
        },
    }


def api_delete_connection(table, connection_id, *, grants_table_ref=None,
                          usage=None, force=False):
    """Delete a connection outright: ``(status, payload)``.

    The record goes away together with its stored provider credential
    (provider-side revoke, best effort — a never-consented stub has no
    token) and every access grant on it, so no dangling grant or orphaned
    credential survives the delete. A connection that live workflow
    definitions or hook triggers still reference is a 409 naming the
    references — the same usage map the console displays — unless ``force``
    says the caller accepted breaking them. 404 for an unknown id; unlike
    revoke, there is no record left behind to clean up later. A credential
    that cannot be deleted is a 500 and keeps the connection and its grants,
    so the secret stays visible and the delete can be repeated.
    """
    try:
        connection_id = validate_connection_id(connection_id)
    except ConnectionError:
        return 400, {"error": "Invalid connection id"}
    connection = get_connection(table, connection_id)
    if not connection:
        return 404, {"error": "Connection not found"}
    from ..triggers import connection_usage
    if usage is None:
        usage = connection_usage.collect()
    # Flows may name the connection as "<service> <account>"; those
    # references guard the delete exactly like a literal connection_id.
    usage = connection_usage.fold_refs(usage, _scan_all(table))
    refs = list(usage.get(connection_id) or [])
    # Provider-level trigger references (a workflow triggered on
    # ``youtube.video.published`` with no explicit connection_id) guard the
    # delete the same way: they name the connection's provider.
    refs += usage.get(f"provider:{connection.get('provider')}", [])
    if refs and not force:
        names = ", ".join(sorted({str(entry.get("ref")) for entry in refs}))
        return 409, {
            "error": (f"Connection {connection_id} is still used by: {names}. "
                      "Remove those references first, or delete with force."),
            "used_in": refs,
        }
    from . import credentials as credential_store
    from . import tokens as token_lifecycle
    credential_id = credential_id_for(connection_id)
    try:
        stored = credential_store.get_credential_record(credential_id).get("value") or {}
    except Exception:  # noqa: BLE001 — an unwired store only skips the revoke
        stored = {}
    if isinstance(stored, dict) and (stored.get("access_token") or stored.get("refresh_token")):
        try:
            token_lifecycle.revoke_connection(connection)
        except Exception:  # noqa: BLE001 — provider-side revoke is best effort
            pass
    try:
        # A credential that is already gone is no error here.
        credential_store.delete_credential(credential_id)
    except Exception as exc:  # noqa: BLE001 — the secret would outlive its connection
        logger.error("credential of connection %s was not deleted: %s", connection_id, type(exc).__name__)
        return 500, {"error": (f"The stored credential of {connection_id} could not be deleted, so the "
                               "connection was kept. Its sign-in may already be revoked. Try again.")}
    if grants_table_ref is not None:
        from ..auth import authz
        grants = authz.list_grants(grants_table_ref, connection_id=connection_id)
        for grant in grants:
            authz.delete_grant(grants_table_ref, connection_id=connection_id,
                               grantee_id=grant.get("grantee"))
        payload_grants_removed = len(grants)
    else:
        payload_grants_removed = 0
    table.delete_item(Key={"connection_id": connection_id})
    return 200, {
        "connection_id": connection_id,
        "deleted": True,
        "grants_removed": payload_grants_removed,
    }


def strip_legacy_display_names(table):
    """Maintenance rewrite: drop the retired ``display_name`` attribute from
    every stored connection still carrying it, and return the rewritten ids.

    The name never labels anything (see ``refs._legacy_name``): it only kept
    references written with it resolving. Clearing the attribute is what lets
    that fallback go — the stored-row cleanup ``store_checks`` counts under
    ``connections_with_display_name``. Nothing else on the row moves (no
    version bump, no ``updated_at``): the connection itself did not change.
    """
    rewritten = []
    for stored in _scan_all(table):
        if not str(stored.get("display_name") or "").strip():
            continue
        item = dict(stored)
        item.pop("display_name", None)
        put_connection(table, item)
        rewritten.append(item["connection_id"])
    return sorted(rewritten)
