"""Operator API for read-only Google Ads Keyword Planner requests."""

import json
import re
from urllib.parse import urlsplit

from ...connections import discovery, records
from .. import discovery as discovery_api
from . import google_accounts
from .common import _LateBinding, _json_response

require_operator = _LateBinding("require_operator")
audit = _LateBinding("audit")

SERVICE = "google-ads"
BASE_URL = "https://googleads.googleapis.com/v26"
NETWORKS = ("GOOGLE_SEARCH", "GOOGLE_SEARCH_AND_PARTNERS")
ROUTES = {
    ("GET", "accounts"): None,
    ("GET", "customers"): "listAccessibleCustomers",
    ("POST", "ideas"): "generateKeywordIdeas",
    ("POST", "metrics"): "generateKeywordHistoricalMetrics",
}


def _identifier(value, name, pattern):
    value = str(value).strip()
    if not re.fullmatch(pattern, value):
        raise ValueError(f"{name} must be a numeric Google Ads ID")
    return value.replace("-", "")


def _customer(value, name):
    return _identifier(value, name, r"(?:[0-9]{10}|[0-9]{3}-[0-9]{3}-[0-9]{4})")


def _keywords(params, minimum, maximum):
    keywords = params.get("keywords", [])
    if not isinstance(keywords, list) or not minimum <= len(keywords) <= maximum:
        raise ValueError(f"keywords must be a list of {minimum} to {maximum} phrases")
    if any(not isinstance(keyword, str) or not keyword.strip() for keyword in keywords):
        raise ValueError("keywords must contain non-empty strings")
    return [keyword.strip() for keyword in keywords]


def _seed(params):
    keywords = _keywords(params, 0, 20)
    url = params.get("url")
    if url is not None:
        if not isinstance(url, str):
            raise ValueError("url must be an HTTP(S) URL")
        url = url.strip()
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
            raise ValueError("url must be an HTTP(S) URL")
        if keywords:
            return {"keywordAndUrlSeed": {"keywords": keywords, "url": url}}
        return {"urlSeed": {"url": url}}
    if not keywords:
        raise ValueError("Provide keywords or a URL to generate ideas")
    return {"keywordSeed": {"keywords": keywords}}


def _targeting(params):
    network = params.get("network", "GOOGLE_SEARCH")
    if network not in NETWORKS:
        raise ValueError("network must be GOOGLE_SEARCH or GOOGLE_SEARCH_AND_PARTNERS")
    payload = {"keywordPlanNetwork": network}
    language = params.get("language")
    if language is not None:
        language = _identifier(language, "language", r"[0-9]+")
        payload["language"] = f"languageConstants/{language}"
    locations = params.get("geo_target_ids", [])
    if not isinstance(locations, list) or len(locations) > 10:
        raise ValueError("geo_target_ids must be a list of up to 10 IDs")
    if locations:
        payload["geoTargetConstants"] = [
            f"geoTargetConstants/{_identifier(location, 'geo_target_id', r'[0-9]+')}"
            for location in locations
        ]
    return payload


def _payload(action, params):
    payload = _targeting(params)
    if action == "metrics":
        payload["keywords"] = _keywords(params, 1, 10000)
        return payload
    payload.update(_seed(params))
    page_size = params.get("page_size", 100)
    if type(page_size) is not int or not 1 <= page_size <= 10000:
        raise ValueError("page_size must be an integer from 1 to 10000")
    payload["pageSize"] = page_size
    page_token = params.get("page_token")
    if page_token is not None:
        if not isinstance(page_token, str) or not page_token.strip():
            raise ValueError("page_token must be a non-empty string")
        payload["pageToken"] = page_token
    return payload


def _request(connection, method, url, payload, manager):
    def transport(method, url, *, headers, body, timeout):
        if manager:
            headers["login-customer-id"] = manager
        return discovery._default_transport(method, url, headers=headers, body=body, timeout=timeout)

    token = discovery.access_token(connection)
    return discovery._request(method, url, token, payload, transport=transport)


def _provider_error(error):
    message = str(error)
    lowered = message.lower()
    if "insufficient authentication scopes" in lowered or "insufficient permission" in lowered:
        message += ". Reconnect the Google account with the adwords scope."
    elif "http 403" in lowered:
        message += ". Verify the Ads customer and manager access, and enable Keyword Planner access (Basic or Standard with keyword research) in the OAuth Cloud project."
    return _json_response(502, {"error": f"Google Ads: {message}"})


def route_google_ads(event, method, path):
    prefix = f"/api/agent/{SERVICE}/"
    if not path.startswith(prefix):
        return None
    action = path[len(prefix):]
    key = (method, action)
    if key not in ROUTES:
        return _json_response(404, {"error": "Not found"})
    subject, error = require_operator(event, f"{SERVICE}.{action}")
    if error:
        return error
    if action == "accounts":
        return _json_response(200, {"accounts": google_accounts.list_accounts(SERVICE)})

    try:
        params = json.loads(event.get("body") or "{}") if method == "POST" else (
            event.get("queryStringParameters") or {}
        )
        if not isinstance(params, dict):
            raise ValueError("Expected JSON object")
        customer_path = "customers"
        manager = None
        payload = None
        if method == "POST":
            customer_path += "/" + _customer(params.get("customer_id"), "customer_id")
            if params.get("login_customer_id") is not None:
                manager = _customer(params["login_customer_id"], "login_customer_id")
            payload = _payload(action, params)
        connection_id = google_accounts.resolve_account(SERVICE, params.get("account"))
    except google_accounts.GoogleAccountError as exc:
        return _json_response(exc.status, {"error": str(exc)})
    except (TypeError, ValueError) as exc:
        return _json_response(400, {"error": str(exc)})

    connection, error = discovery_api._load(connection_id, None)
    if error:
        return _json_response(*error)
    if connection.get("status") != records.STATUS_CONNECTED:
        return _json_response(400, {"error": "Reconnect the Google Ads OAuth connection first"})
    try:
        result = _request(connection, method, f"{BASE_URL}/{customer_path}:{ROUTES[key]}", payload, manager)
    except discovery.DiscoveryError as exc:
        return _provider_error(exc)
    audit.emit(connection_id, f"{SERVICE}.{action}", subject, outcome="ok")
    return _json_response(200, result)
