"""Operator integration with the Meta Marketing API."""

import hashlib
import hmac
import http.client
import json
import re
import secrets
from urllib.parse import urlencode

from src.dapier.connections import credentials
from src.dapier.connectors.registry import ConnectionTest, register_connection_test, register_operator_api

GRAPH_HOST = "graph.facebook.com"
GRAPH_VERSION = "v26.0"
ACCOUNT_FIELDS = "id,account_id,name,account_status,currency,business{id,name}"
LIST_FIELDS = {
    "datasets": ("adspixels", "id,name,is_consolidated_container,owner_business{id,name}"),
    "campaigns": ("campaigns", "id,name,objective,status,effective_status,daily_budget,lifetime_budget"),
    "adsets": ("adsets", "id,name,campaign_id,status,effective_status,daily_budget,lifetime_budget,start_time,end_time"),
    "ads": ("ads", "id,name,campaign_id,adset_id,status,effective_status,creative{id,name}"),
    "audiences": ("customaudiences", "id,name,subtype,description"),
}
# Forward only documented create fields. This also keeps Graph request
# controls (e.g. method, batch, access_token) out of caller-provided payloads.
CREATE_FIELDS = {
    "campaigns": (
        "name objective special_ad_categories",
        "buying_type special_ad_category_country daily_budget lifetime_budget bid_strategy "
        "is_adset_budget_sharing_enabled",
    ),
    "adsets": (
        "name campaign_id billing_event optimization_goal targeting",
        "daily_budget lifetime_budget start_time end_time bid_strategy bid_amount "
        "promoted_object destination_type attribution_spec dsa_beneficiary dsa_payor",
    ),
    "ads": ("name adset_id creative", "tracking_specs conversion_domain"),
}
AUDIENCE_SOURCES = (
    "USER_PROVIDED_ONLY", "PARTNER_PROVIDED_ONLY", "BOTH_USER_AND_PARTNER_PROVIDED",
)
MAX_AUDIENCE_BATCH = 10000


class MetaError(Exception):
    """A safe provider or credential error suitable for an operator response."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _credential():
    try:
        return credentials.get_credential("meta")
    except KeyError:
        raise MetaError("Set the Meta credential in Credentials or with dapier credentials set meta", 400) from None


def _graph(method, path, *, query=None, payload=None, credential=None):
    if credential is None:
        credential = _credential()
    token = credential["token"]
    proof = {}
    if app_secret := credential.get("app_secret"):
        proof["appsecret_proof"] = hmac.new(
            app_secret.encode(), token.encode(), hashlib.sha256,
        ).hexdigest()
    headers = {"Authorization": f"Bearer {token}"}
    url = f"/{GRAPH_VERSION}/{path}"
    body = None
    if method == "POST":
        body = urlencode({
            key: value if isinstance(value, str) else json.dumps(value, allow_nan=False)
            for key, value in {**payload, **proof}.items()
        }).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        query = {**(query or {}), **proof}
        if query:
            url += "?" + urlencode(query)

    # A fixed host and no automatic redirects keep the bearer token and
    # audience data on Graph, even when Graph returns a redirect or next URL.
    conn = http.client.HTTPSConnection(GRAPH_HOST, timeout=10)
    try:
        conn.request(method, url, body=body, headers=headers)
        response = conn.getresponse()
        status = response.status
        data = json.loads(response.read())
    except (OSError, http.client.HTTPException, ValueError):
        raise MetaError("Meta Graph returned an unreadable response or could not be reached") from None
    finally:
        conn.close()
    if not isinstance(data, dict):
        raise MetaError("Meta Graph returned an unexpected response")
    if status >= 300 or "error" in data:
        error = data.get("error")
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        subcode = error.get("error_subcode")
        suffix = f", error {code}" if type(code) is int else ""
        if type(subcode) is int:
            suffix += f", subcode {subcode}"
        hint = ""
        if code == 190:
            hint = ". Check or replace the saved Meta token"
        elif code in (10, 200) or status == 403:
            hint = ". Check app permissions, assigned assets, and applicable Custom Audience terms"
        raise MetaError(f"Meta Graph request failed (HTTP {status}{suffix}){hint}")
    return data


def _id(value, field, *, ad_account=False):
    if type(value) is int:
        value = str(value)
    if ad_account and isinstance(value, str):
        value = value.removeprefix("act_")
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,30}", value):
        raise ValueError(f"{field} must be a numeric Meta ID")
    return f"act_{value}" if ad_account else value


def _list(path, fields, params, *, credential=None):
    limit = params.get("limit", "25")
    if not isinstance(limit, str) or not re.fullmatch(r"[0-9]{1,3}", limit) or not 1 <= int(limit) <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    query = {"fields": fields, "limit": limit}
    if "after" in params:
        after = params["after"]
        if not isinstance(after, str) or not 1 <= len(after) <= 2048:
            raise ValueError("after must be a non-empty pagination cursor")
        query["after"] = after
    result = _graph("GET", path, query=query, credential=credential)
    if not isinstance(result.get("data"), list):
        raise MetaError("Meta Graph returned an unexpected listing")
    # 'next' URLs from Graph can contain credentials. Expose the cursor only.
    after = None
    paging = result.get("paging")
    if isinstance(paging, dict) and paging.get("next") and isinstance(paging.get("cursors"), dict):
        cursor = paging["cursors"].get("after")
        if isinstance(cursor, str):
            after = cursor
    return {"data": result["data"], "after": after}


def _whoami():
    credential = _credential()
    user = _graph("GET", "me", query={"fields": "id,name"}, credential=credential)
    if not user.get("id"):
        raise MetaError("Meta Graph returned no token identity")
    accounts = _list("me/adaccounts", ACCOUNT_FIELDS, {}, credential=credential)
    return {"id": user["id"], "name": user.get("name"), "accounts": accounts["data"], "after": accounts["after"]}


def _health(_connection):
    try:
        identity = _whoami()
    except MetaError as exc:
        return {"ok": False, "detail": str(exc)}
    detail = "Meta token verified"
    if identity["accounts"]:
        first = identity["accounts"][0]
        business = first.get("business") or {}
        detail += f" · {first.get('name') or first.get('id')}"
        if business.get("name"):
            detail += f" ({business['name']})"
    else:
        detail += " · no accessible ad accounts"
    return {"ok": True, "detail": detail, "identity": identity}


def _fields(params, required, optional):
    allowed = set(required.split()) | set(optional.split())
    missing = set(required.split()) - params.keys()
    if missing:
        raise ValueError(f"Missing fields: {', '.join(sorted(missing))}")
    if params.keys() - allowed:
        raise ValueError("Request contains unsupported fields")
    if not isinstance(params.get("name"), str) or not params["name"].strip():
        raise ValueError("name must be a non-empty string")
    return dict(params)


def _create(path, action, params):
    if params.pop("status", "PAUSED") != "PAUSED":
        raise ValueError("Only PAUSED creation is supported")
    payload = _fields(params, *CREATE_FIELDS[action])
    if action == "campaigns":
        if not isinstance(payload["special_ad_categories"], list):
            raise ValueError("special_ad_categories must be a list (empty if none apply)")
        if "daily_budget" not in payload and "lifetime_budget" not in payload:
            payload.setdefault("is_adset_budget_sharing_enabled", False)
    elif action == "adsets":
        payload["campaign_id"] = _id(payload["campaign_id"], "campaign_id")
        if not isinstance(payload["targeting"], dict) or not payload["targeting"]:
            raise ValueError("targeting must be a non-empty object")
    elif action == "ads":
        payload["adset_id"] = _id(payload["adset_id"], "adset_id")
        if not isinstance(payload["creative"], dict) or not payload["creative"]:
            raise ValueError("creative must be a non-empty object")
    payload["status"] = "PAUSED"
    return _created(path, payload)


def _created(path, payload):
    data = _graph("POST", path, payload=payload)
    if not data.get("id"):
        raise MetaError("Meta Graph returned no created ID")
    return {"id": data["id"]}


def _upload(params):
    audience_id = _id(params.get("audience_id"), "audience_id")
    hashes = params.get("hashes")
    if not isinstance(hashes, list) or not 1 <= len(hashes) <= MAX_AUDIENCE_BATCH:
        raise ValueError(f"hashes must be a list of 1 to {MAX_AUDIENCE_BATCH} SHA-256 email hashes")
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value) for value in hashes):
        raise ValueError("Each hash must contain exactly 64 hexadecimal characters")
    data = _graph("POST", f"{audience_id}/users", payload={
        "session": {"session_id": secrets.randbelow(2**53 - 1) + 1, "batch_seq": 1,
                    "last_batch_flag": True, "estimated_num_total": len(hashes)},
        "payload": {"schema": "EMAIL_SHA256", "data": [[value.lower()] for value in hashes]},
    })
    if type(data.get("num_received")) is not int:
        raise MetaError("Meta Graph did not return an audience upload receipt")
    return {"audience_id": audience_id, **{
        key: data[key] for key in ("num_received", "num_invalid_entries") if type(data.get(key)) is int
    }}


def _audience_create(path, params):
    payload = _fields(params, "name customer_file_source", "description")
    if payload["customer_file_source"] not in AUDIENCE_SOURCES:
        raise ValueError("customer_file_source must be a supported Meta customer file source")
    return _created(path, {**payload, "subtype": "CUSTOM"})


ROUTES = {
    "GET": {"whoami", "accounts", *LIST_FIELDS},
    "POST": {"audiences", "audience-upload", *CREATE_FIELDS},
}


def _operate(method, action, params):
    if action not in ROUTES.get(method, ()):
        return 404, {"error": "Not found"}
    try:
        if action == "whoami":
            return 200, _whoami()
        if action == "accounts":
            return 200, _list("me/adaccounts", ACCOUNT_FIELDS, params)
        if action == "audience-upload":
            return 200, _upload(params)
        params = dict(params)
        account = _id(params.pop("ad_account_id", None), "ad_account_id", ad_account=True)
        edge, fields = LIST_FIELDS[action]
        path = f"{account}/{edge}"
        if method == "GET":
            return 200, _list(path, fields, params)
        if action == "audiences":
            return 200, _audience_create(path, params)
        return 200, _create(path, action, params)
    except MetaError as exc:
        return exc.status, {"error": str(exc)}
    except ValueError as exc:
        # Validation errors above are constant messages. JSON encoding can
        # also fail on non-finite numbers, with its own value-bearing error.
        if "Out of range float" in str(exc):
            return 400, {"error": "Use finite JSON numbers"}
        return 400, {"error": str(exc)}


register_connection_test(ConnectionTest(connector="meta", run=_health))
register_operator_api("meta", _operate)
