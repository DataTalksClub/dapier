"""Implementations of the `dapier connections` commands."""

import json, sys, time, webbrowser
from datetime import datetime
from urllib.parse import urlencode

from .. import api

__all__ = ["TOKEN_PROVIDERS", "YOUTUBE_HUB_URL", "connections_connect", "connections_create", "connections_delete", "connections_discover", "connections_edit", "connections_import", "connections_list", "connections_revoke", "connections_rewrite_legacy", "connections_send_expiry_digest", "connections_show", "connections_test", "print_connection", "print_connections", "print_discovery_items", "print_discovery_resources", "print_hook_setup", "resolve_connection_id"]


def _local_expiry(item):
    """The token expiry as a local timestamp, '-' when unknown."""
    if not item.get("token_expires_at"):
        return "-"
    try:
        stamp = datetime.fromisoformat(str(item["token_expires_at"])).astimezone()
        return stamp.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return "-"


def _services_label(item):
    """Human service names (Gmail, Calendar, Drive…), else the provider."""
    names = []
    for service in item.get("services") or []:
        if isinstance(service, dict):
            names.append(service.get("label") or service.get("id") or "")
        elif service:
            names.append(str(service))
    names = [name for name in names if name]
    return ", ".join(names) if names else (item.get("provider") or "-")


def _account_label(item):
    """Who a connection is: the verified account, plus who the credential
    acts as when one account holds several (a Slack app and a person's
    token in one workspace). A Zoom webhook has no account until Zoom
    signs its first delivery."""
    account = item.get("account_title") or item.get("verified_account_id")
    if not account:
        if item.get("provider") == "zoom" and not item.get("scopes"):
            account = "Zoom webhook"
        else:
            return "not signed in"
    acts_as = (item.get("account_identity") or {}).get("label")
    return f"{account} · {acts_as}" if acts_as else account


def print_connections(items):
    # No internal connection_id column: people address a connection as
    # "<service> <account>" (`dapier connections show drive <account>`).
    print(f"{'ACCOUNT':32} {'SERVICES':36} {'STATUS':10} {'HEALTH':8} {'EXPIRES':17} USED IN")
    for item in items:
        account = _account_label(item)
        print(f"{account:32} {_services_label(item):36} "
              f"{item.get('status', ''):10} {item.get('health') or '-':8} "
              f"{('auto-renews' if item.get('auto_refresh') else _local_expiry(item)):17} "
              f"{_used_in_label(item)}")


def _used_in_refs(item):
    return sorted({str(entry.get("ref")) for entry in item.get("used_in") or []})


def _used_in_label(item):
    """The USED IN column: a count; `connections show` lists the names."""
    count = len(_used_in_refs(item))
    if not count:
        return "-"
    return f"{count} flow{'s' if count != 1 else ''}"


def print_connection(item):
    print(f"account: {_account_label(item)}")
    if item.get("services"):
        print(f"services: {_services_label(item)}")
        for service in item["services"]:
            if isinstance(service, dict) and service.get("description"):
                print(f"purpose: {service['description']}")
    refs = item.get("refs") or []
    if refs:
        print(f"address as: {refs[0]}" + (f"  (also: {', '.join(refs[1:])})" if refs[1:] else ""))
    for key in ("status", "health", "provider", "url",
                "verified_account_id", "expected_account_id",
                "granted_scopes", "scopes", "version", "updated_at",
                "connected_at", "auto_refresh"):
        if item.get(key) not in (None, "", []):
            value = item[key]
            if isinstance(value, list):
                value = " ".join(value)
            print(f"{key}: {value}")
    if item.get("token_expires_at"):
        print(f"token_expires_at: {_local_expiry(item)}")
    used = _used_in_refs(item)
    print(f"used in: {', '.join(used)}" if used else "used in: no flows")
    if item.get("connection_id"):
        print(f"internal id: {item['connection_id']}")


def resolve_connection_id(api_url, words, agent=None, debug=False):
    """The internal connection id a human reference names, via the API's
    resolver (``drive datatalks`` → ``google-sheets``). Ambiguous references
    print the candidates and fail rather than guess."""
    ref = " ".join(str(word) for word in words if str(word).strip())
    params = {"ref": ref}
    if agent:
        params["agent"] = agent
    try:
        view = api.call(api_url, "GET",
                        f"/api/agent/connections/resolve?{urlencode(params)}", debug=debug)
    except api.ApiError as exc:
        candidates = (getattr(exc, "payload", None) or {}).get("candidates")
        if candidates:
            raise api.ApiError(f"{exc}:\n  " + "\n  ".join(candidates), status=exc.status)
        # A lone word the resolver cannot place may still be a literal id
        # with no connection record behind it (credential-backed discovery
        # such as `aws`): let the command itself answer for it.
        if exc.status == 404 and len(ref.split()) == 1:
            return ref
        raise
    return view["connection_id"]


def connections_list(api_url, debug=False, limit=None, next_token=None, list_all=False):
    """`dapier connections list`: the caller's grant-filtered connections, or
    every connection with --all (the API's operator mode). limit/--next page
    either flavor through the API's paging token."""
    params = {}
    if limit:
        params["limit"] = int(limit)
    if next_token:
        params["next"] = next_token
    if list_all:
        params["all"] = "true"
    query = f"?{urlencode(params)}" if params else ""
    data = api.call(api_url, "GET", f"/api/agent/connections{query}", debug=debug)
    items = data.get("connections", [])
    if not items:
        print("No connections yet." if list_all
              else "No connection grants. Ask an operator for access.")
        return 0
    print_connections(items)
    next_page = (data.get("paging") or {}).get("next")
    if next_page:
        print(f"\nnext page: {next_page}  (pass it to --next)")
    return 0


def connections_show(api_url, connection_id, agent=None, debug=False):
    path = f"/api/agent/connections/{connection_id}"
    if agent:
        path += f"?agent={agent}"
    try:
        item = api.call(api_url, "GET", path, debug=debug)
    except api.ApiError as exc:
        if exc.status == 404 and agent is None:
            print("Connection not found or no grant. Pass --agent <name> to check a specific agent.")
            return 4
        raise
    print_connection(item)
    return 0


CONSENT_FAILURES = {
    "missing_scopes": "the provider granted fewer scopes than requested",
    "access_denied": "consent was denied or cancelled in the browser",
    "session_expired": "the consent link expired or was already used",
    "wrong_operator": "consent was completed by a different operator session",
    "wrong_account": "the signed-in provider account does not match this connection's account",
    "exchange_failed": "the provider rejected the authorization code",
    "verification_failed": "the provider account could not be verified",
    "client_configuration": "the OAuth client for this provider is not configured",
    "incomplete": "the provider callback carried no authorization code",
}


def _consent_failure(connection_id, report, requested, provider=None):
    outcome = report.get("outcome", "unknown")
    if report.get("stored"):
        # The provider retires the stored token at every consent, so the
        # callback kept the partial grant rather than strand the connection.
        print(f"NOT connected: {connection_id} stored the grant the provider issued, "
              f"but {CONSENT_FAILURES.get(outcome, outcome)} (callback outcome: {outcome}). "
              f"The grant replaced the previous token and works with the permissions it has.")
    else:
        print(f"NOT connected: {connection_id} kept its previous grant. "
              f"{CONSENT_FAILURES.get(outcome, outcome)} (callback outcome: {outcome}).")
    missing = report.get("missing") or []
    if missing:
        print("Missing scopes: " + " ".join(missing))
        if provider == "zoom":
            print("Zoom grants only the permissions enabled on the Zoom Marketplace app: "
                  "enable them there, or remove them from the connection "
                  "(`dapier connections edit --scopes`) and connect again.")
        else:
            print("Google withholds a scope when the Workspace admin restricts it "
                  "(Admin console > Security > API controls) or the OAuth client's consent "
                  "screen does not list it; granular consent also lets the user untick it.")
    if report.get("granted"):
        print("Granted this time: " + " ".join(report["granted"]))
    return 6


def connections_connect(api_url, connection_id, agent, timeout=300, debug=False):
    """Start consent and report success only for the grant this run started.

    A connection that was connected before stays ``status: connected`` while a
    new consent is pending or failing, so status alone proves nothing: the
    callback's outcome for this run's attempt id decides, and a stored grant
    must also carry every requested scope and a fresh ``updated_at``.
    """
    show = f"/api/agent/connections/{connection_id}?agent={agent}"
    before = api.call(api_url, "GET", show, debug=debug)
    data = api.call(api_url, "POST", f"/api/agent/connections/{connection_id}/connect",
                    {"agent": agent}, debug=debug)
    url = data.get("authorize_url", "")
    attempt = data.get("attempt")
    requested = data.get("requested_scopes") or before.get("scopes") or []
    # Flushed explicitly: background runs pipe stdout, and the consent URL
    # must show before the poll loop blocks.
    print("Opened the browser for provider consent.", flush=True)
    print("If it did not open, visit this URL (it expires in 10 minutes):", flush=True)
    print(url, flush=True)
    webbrowser.open(url)
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(5)
        try:
            item = api.call(api_url, "GET", show)
        except api.ApiError:
            continue
        report = item.get("last_consent") or {}
        if not attempt or report.get("attempt") != attempt:
            continue
        if report.get("outcome") != "connected":
            return _consent_failure(connection_id, report, requested,
                                    before.get("provider"))
        missing = sorted(set(requested) - set(item.get("granted_scopes") or []))
        if item.get("updated_at") == before.get("updated_at") or missing:
            print(f"NOT connected: {connection_id} reported success but the stored "
                  f"grant is unchanged or incomplete (updated_at {item.get('updated_at')}"
                  + (f"; missing scopes: {' '.join(missing)}" if missing else "") + ").")
            return 6
        print(f"Connected {connection_id} "
              f"({item.get('account_title') or item.get('verified_account_id')}); "
              f"new grant stored at {item.get('updated_at')}.")
        print_hook_setup(item.get("provider", ""), api_url)
        return 0
    print(f"ERROR: no consent callback for {connection_id} within {timeout}s; the grant "
          f"is unchanged (updated_at {before.get('updated_at')}). Re-run "
          "`dapier connections connect` to retry.")
    return 5


# Provider-side webhook setup steps, printed after a connection succeeds: the
# CLI twin of the console Manage-dialog setup blocks (zoom and slack print
# inline from connections_import below). The youtube and dropbox hooks are
# global endpoints, so unlike zoom/slack no per-connection id appears in them.
YOUTUBE_HUB_URL = "https://pubsubhubbub.appspot.com/subscribe"


def print_hook_setup(provider, api_url):
    base = api_url.rstrip("/")
    if provider == "youtube":
        print(f"To receive video pushes, subscribe the channel on the WebSub hub "
              f"({YOUTUBE_HUB_URL}) with callback {base}/hooks/youtube and topic "
              f"https://www.youtube.com/xml/feeds/videos.xml?channel_id=<CHANNEL_ID>; "
              f"the renewal schedule also re-subscribes every channel a youtube "
              f"workflow item filters on every four days.")
    elif provider == "dropbox":
        print(f"To receive file events, set the Dropbox app's Webhook URI to "
              f"{base}/hooks/dropbox in the App Console; deliveries are signed "
              f"with the app secret, so the dropbox OAuth client in Dapier must "
              f"hold the current App Console secret.")


def connections_create(api_url, connection_id, provider, scopes, *,
                       root_path=None, kind=None, debug=False):
    """Provision an OAuth connection before consent. Zoom names its kind
    explicitly (``api`` unless told otherwise); with no scopes the API
    fills the Zoom API defaults — and the Slack user-scope defaults — the same
    rule the console's Add account goes through."""
    if provider == "zoom":
        kind = kind or "api"
    elif provider == "slack":
        # The API defaults a scopeless Slack connection to the user scopes
        # a DM-export connection needs (im:history, im:write, users:read,
        # search:read); an explicit --scopes overrides them.
        pass
    elif not scopes:
        print("Provide --scopes for this provider.")
        return 2
    body = {
        "connection_id": connection_id,
        "provider": provider,
    }
    if scopes:
        body["scopes"] = list(scopes)
    if kind:
        body["kind"] = kind
    if root_path is not None:
        body["root_path"] = root_path
    data = api.call(api_url, "PUT", "/api/agent/connections", body, debug=debug)
    created_id = data.get("connection_id", connection_id)
    print(
        f"Created {created_id}. Start consent with `dapier connections connect "
        f"{created_id} --agent <agent-name>`."
    )
    return 0


def connections_edit(api_url, connection_id, *, scopes=None,
                     root_path=None, url=None, signing_secret_path=None, debug=False):
    body = {}
    if scopes is not None:
        body["scopes"] = list(scopes)
    if root_path is not None:
        body["root_path"] = root_path
    if url is not None:
        body["url"] = url
    if signing_secret_path is not None:
        if body:
            print("Use --signing-secret-file separately from metadata options.")
            return 2
        try:
            if signing_secret_path == "-":
                signing_secret = sys.stdin.read().strip()
            else:
                with open(signing_secret_path, encoding="utf-8") as handle:
                    signing_secret = handle.read().strip()
        except (OSError, UnicodeError):
            print("Cannot read the signing-secret input.")
            return 2
        if not signing_secret:
            print("The signing-secret input is empty.")
            return 2
        body["signing_secret"] = signing_secret
    if not body:
        print("Provide --scopes, --root-path, --clear-root-path, --url, or --signing-secret-file.")
        return 2
    api.call(api_url, "PUT", f"/api/agent/connections/{connection_id}", body, debug=debug)
    print(f"Updated {connection_id}.")
    if "scopes" in body:
        print("Reconnect it to grant the updated scopes.")
    return 0


TOKEN_PROVIDERS = ("slack", "telegram", "zoom", "dataops", "cmp")


def connections_import(api_url, connection_id, provider, client_id, client_secret_file,
                       authorized_user_path, expected_account_id=None, scopes=(), debug=False,
                       token_path=None, root_path=None,
                       signing_secret_path=None, url=None, config_path=None):
    """Operator import over a Bearer identity (operator allowlist enforced server-side)."""
    body = {
        "connection_id": connection_id,
        "provider": provider,
    }
    if provider == "llm":
        if not config_path:
            print("LLM connections import with --config-file (verified before saving).")
            return 2
        try:
            raw_config = sys.stdin.read() if config_path == "-" else open(config_path, encoding="utf-8").read()
            body["llm_config"] = json.loads(raw_config)
        except (OSError, ValueError):
            print("Cannot read LLM configuration JSON.")
            return 2
    elif provider in TOKEN_PROVIDERS:
        # Token providers paste their credential directly; a refresh-token
        # file makes no sense for them.
        if not token_path:
            print(f"{provider} connections import with --token-file (the pasted provider token).")
            return 2
        try:
            with (sys.stdin if token_path == "-" else open(token_path, encoding="utf-8")) as handle:
                token = handle.read().strip()
        except OSError as exc:
            print(f"Cannot read {token_path}: {exc}")
            return 2
        if not token:
            print("The token file is empty.")
            return 2
        body["token"] = token
        if signing_secret_path:
            if provider != "slack":
                print("--signing-secret-file applies only to Slack connections.")
                return 2
            try:
                with open(signing_secret_path, encoding="utf-8") as handle:
                    signing_secret = handle.read().strip()
            except OSError as exc:
                print(f"Cannot read {signing_secret_path}: {exc}")
                return 2
            if not signing_secret:
                print("The signing-secret file is empty.")
                return 2
            body["signing_secret"] = signing_secret
    else:
        if not authorized_user_path:
            print("OAuth providers import with --authorized-user-file (a refresh-token JSON).")
            return 2
        try:
            authorized_user = json.loads(open(authorized_user_path, encoding="utf-8").read())
        except (OSError, ValueError) as exc:
            print(f"Cannot read {authorized_user_path}: {exc}")
            return 2
        if not isinstance(authorized_user, dict) or not authorized_user.get("refresh_token"):
            print("The authorized-user file has no refresh token.")
            return 2
        body["authorized_user"] = {"refresh_token": authorized_user["refresh_token"]}
    client_secret = ""
    if client_secret_file:
        try:
            with open(client_secret_file, encoding="utf-8") as handle:
                client_secret = handle.read().strip()
        except OSError as exc:
            print(f"Cannot read {client_secret_file}: {exc}")
            return 2
        if not client_secret:
            print("The client-secret file is empty.")
            return 2
    # Omitted client credentials fall back to the shared deploy-time OAuth
    # client on the server; explicit ones are for tokens issued by another client.
    if client_id:
        body["client_id"] = client_id
    if client_secret:
        body["client_secret"] = client_secret
    if expected_account_id:
        body["expected_account_id"] = expected_account_id
    if scopes:
        body["scopes"] = list(scopes)
    if root_path is not None:
        body["root_path"] = root_path
    if url is not None:
        body["url"] = url
    # Secrets travel only in the TLS request body to the operator endpoint;
    # they never appear in argv, logs, or output. The local files are only read.
    data = api.call(api_url, "POST", "/api/agent/connections/import", body, debug=debug)
    if provider == "zoom":
        print(f"Created {data.get('connection_id')}. Set Zoom's Event Notification Endpoint URL to "
              f"{api_url.rstrip('/')}/hooks/zoom/{data.get('connection_id')} and subscribe to recording.completed.")
    else:
        print(f"Imported {data.get('connection_id')} "
              f"({data.get('account_title') or data.get('verified_account_id')}).")
        if provider == "slack":
            print(f"To listen for messages, set the Slack app's Event Subscription Request URL to "
                  f"{api_url.rstrip('/')}/hooks/slack/{data.get('connection_id')} "
                  f"and subscribe to the message and app_mention event types.")
        elif provider in ("youtube", "dropbox"):
            print_hook_setup(provider, api_url)
    return 0
def connections_revoke(api_url, connection_id, debug=False):
    data = api.call(api_url, "DELETE",
                    f"/api/agent/connections/{connection_id}/tokens", debug=debug)
    print(f"Revoked tokens for {data.get('connection_id', connection_id)}; "
          f"status is now {data.get('status')}.")
    return 0


def connections_rewrite_legacy(api_url, debug=False):
    data = api.call(api_url, "POST", "/api/agent/connections/rewrite-legacy",
                    body={}, debug=debug)
    ids = ", ".join(data.get("rewritten") or [])
    if not ids:
        print("No stored connection carries the retired display_name; nothing rewritten.")
    else:
        print(f"Removed display_name from {data.get('count')} connection(s): {ids}.")
    return 0


def connections_send_expiry_digest(api_url, debug=False):
    """Render and email the connection expiry digest now (thin client over
    the agent route — the same function the daily schedule runs)."""
    data = api.call(api_url, "POST", "/api/agent/connections/expiry-digest",
                    body={}, debug=debug)
    if data.get("skipped"):
        print(f"No connection tokens expire within {data.get('window_hours', 48)}h; "
              "digest skipped (no email sent).")
        return 0
    ids = ", ".join(data.get("connections") or [])
    print(f"Digest sent to {data.get('to', '')} "
          f"({len(data.get('connections') or [])} connection(s) need "
          f"re-authentication: {ids}).")
    if data.get("subject"):
        print(data["subject"])
    return 0


def connections_delete(api_url, connection_id, force=False, debug=False):
    """`dapier connections delete`: remove a connection outright. The API
    refuses (409) while workflows or hook triggers still reference it; the
    error names them, and --force accepts breaking those references."""
    path = f"/api/agent/connections/{connection_id}"
    if force:
        path += "?force=true"
    try:
        data = api.call(api_url, "DELETE", path, debug=debug)
    except api.ApiError as exc:
        if exc.status == 409:
            print(f"Not deleted: {exc}")
            print("Pass --force to delete it anyway and leave those references dangling.")
            return 1
        raise
    grants = data.get("grants_removed") or 0
    print(f"Deleted {data.get('connection_id', connection_id)}"
          + (f" ({grants} grant{'s' if grants != 1 else ''} removed)" if grants else "")
          + ". Its stored credential went with it.")
    return 0


def _param_label(param):
    """One params-table entry: `name*` when required, `name` when optional."""
    if isinstance(param, dict):
        name = str(param.get("name", "?"))
        required = bool(param.get("required"))
    else:
        name, required = str(param), False
    return f"{name}*" if required else name


def print_discovery_resources(resources):
    print(f"{'RESOURCE':20} {'LABEL':26} {'PARAMS':28} DESCRIPTION")
    for item in resources:
        params = ", ".join(_param_label(param) for param in item.get("params") or []) or "-"
        print(f"{item.get('name', ''):20} {item.get('label', ''):26} "
              f"{params:28} {item.get('description', '')}")
    print("* marks a required param; pass it with --param KEY=VALUE.")


def print_discovery_items(items):
    print(f"{'ID':40} {'NAME':28} DETAILS")
    for item in items:
        extra = " ".join(f"{key}={item[key]}" for key in sorted(item)
                         if key not in ("id", "name"))
        print(f"{str(item.get('id', '')):40} {str(item.get('name', '')):28} {extra}")


def _parse_params(pairs):
    """Flatten repeated --param KEY=VALUE values; None on a malformed pair."""
    params = {}
    for pair in pairs or []:
        key, sep, value = str(pair).partition("=")
        if not sep or not key:
            return None
        params[key] = value
    return params


def connections_discover(api_url, connection_id, resource=None, params=(), debug=False):
    """List a connection's discovery resources, or one resource's items."""
    if not resource:
        data = api.call(api_url, "GET",
                        f"/api/agent/connections/{connection_id}/discover", debug=debug)
        resources = data.get("resources") or []
        if not resources:
            print(f"Connection {connection_id} exposes no discovery resources.")
            return 0
        print_discovery_resources(resources)
        return 0
    query_params = _parse_params(params)
    if query_params is None:
        print("Params must be KEY=VALUE pairs (e.g. --param spreadsheet_id=abc).")
        return 2
    path = f"/api/agent/connections/{connection_id}/discover/{resource}"
    if query_params:
        path += f"?{urlencode(query_params)}"
    data = api.call(api_url, "GET", path, debug=debug)
    items = data.get("items") or []
    if not items:
        print(f"No {resource} found for {connection_id}.")
        return 0
    print_discovery_items(items)
    return 0


def connections_test(api_url, connection_id, debug=False):
    """Exercise the connection's stored tokens against its provider."""
    data = api.call(api_url, "POST", f"/api/agent/connections/{connection_id}/test",
                    body={}, debug=debug)
    print(f"{'OK' if data.get('ok') else 'FAILED'} — {data.get('detail') or ''}")
    if data.get('model'):
        print(f"Model: {data['model']}")
    if data.get('reply'):
        print(f"Reply: {data['reply']}")
    identity = data.get("identity") or {}
    if identity:
        summary = ", ".join(f"{key}={value}" for key, value in sorted(identity.items()))
        print(f"Identity: {summary}")
    return 0 if data.get("ok") else 1
