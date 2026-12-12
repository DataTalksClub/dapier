"""Operator Google Search Console proxy: ``/api/agent/gsc/*`` (reads plus sitemap submit)."""

import json

from . import gsc_ops
from .common import _LateBinding, _json_response
from .google_accounts import GoogleAccountError

require_operator = _LateBinding("require_operator")
audit = _LateBinding("audit")


def _error(exc):
    status = getattr(exc, "status", 400) or 400
    message = str(exc) or "Search Console request failed"
    return _json_response(status, {"error": message})


def _account(event, body=None):
    query = event.get("queryStringParameters") or {}
    raw = query.get("account")
    if isinstance(body, dict):
        raw = raw or body.get("account")
    return str(raw or "").strip() or None


def _json_body(event):
    try:
        body = json.loads(event.get("body") or "{}")
    except (ValueError, TypeError):
        return None
    return body if isinstance(body, dict) else None


def _audit(connection_id, action, subject):
    audit.emit(connection_id, action, subject, outcome="ok")


def accounts_api(event):
    subject, error = require_operator(event, "gsc.accounts")
    if error:
        return error
    return _json_response(200, gsc_ops.accounts())


def sites_api(event):
    subject, error = require_operator(event, "gsc.sites")
    if error:
        return error
    try:
        payload = gsc_ops.list_sites(_account(event))
    except (gsc_ops.GscOpsError, GoogleAccountError) as exc:
        return _error(exc)
    _audit(payload.get("account") or "gsc", "gsc.sites", subject)
    return _json_response(200, payload)


def query_api(event):
    subject, error = require_operator(event, "gsc.query")
    if error:
        return error
    body = _json_body(event)
    if body is None:
        return _json_response(400, {"error": "Expected JSON object"})
    try:
        payload = gsc_ops.query_search_analytics(
            _account(event, body),
            body.get("site_url") or body.get("site"),
            start_date=body.get("start_date"),
            end_date=body.get("end_date"),
            dimensions=body.get("dimensions"),
            row_limit=body.get("row_limit", gsc_ops.DEFAULT_ROW_LIMIT),
            start_row=body.get("start_row", 0),
            search_type=body.get("search_type", "web"),
            aggregation_type=body.get("aggregation_type"),
            data_state=body.get("data_state"),
            dimension_filter_groups=body.get("dimension_filter_groups"),
        )
    except (gsc_ops.GscOpsError, GoogleAccountError, ValueError) as exc:
        return _error(exc)
    _audit(payload.get("account") or "gsc", "gsc.query", subject)
    return _json_response(200, payload)


def sitemaps_api(event):
    subject, error = require_operator(event, "gsc.sitemaps")
    if error:
        return error
    query = event.get("queryStringParameters") or {}
    try:
        payload = gsc_ops.list_sitemaps(
            _account(event),
            query.get("site_url") or query.get("site"),
            sitemap_index=query.get("sitemap_index"),
        )
    except (gsc_ops.GscOpsError, GoogleAccountError) as exc:
        return _error(exc)
    _audit(payload.get("account") or "gsc", "gsc.sitemaps", subject)
    return _json_response(200, payload)


def sitemaps_submit_api(event):
    subject, error = require_operator(event, "gsc.sitemaps.submit")
    if error:
        return error
    body = _json_body(event)
    if body is None:
        return _json_response(400, {"error": "Expected JSON object"})
    try:
        payload = gsc_ops.submit_sitemap(
            _account(event, body),
            body.get("site_url") or body.get("site"),
            body.get("feedpath") or body.get("sitemap"),
        )
    except (gsc_ops.GscOpsError, GoogleAccountError) as exc:
        return _error(exc)
    _audit(payload.get("account") or "gsc", "gsc.sitemaps.submit", subject)
    return _json_response(200, payload)


def inspect_api(event):
    subject, error = require_operator(event, "gsc.inspect")
    if error:
        return error
    body = _json_body(event)
    if body is None:
        return _json_response(400, {"error": "Expected JSON object"})
    try:
        payload = gsc_ops.inspect_url(
            _account(event, body),
            body.get("site_url") or body.get("site"),
            body.get("inspection_url") or body.get("url"),
            language_code=body.get("language_code"),
        )
    except (gsc_ops.GscOpsError, GoogleAccountError) as exc:
        return _error(exc)
    _audit(payload.get("account") or "gsc", "gsc.inspect", subject)
    return _json_response(200, payload)


def route_gsc(event, method, path):
    """Dispatch ``/api/agent/gsc/*``; returns None when ``path`` is not GSC."""
    if not path.startswith("/api/agent/gsc/"):
        return None
    if method == "GET" and path == "/api/agent/gsc/accounts":
        return accounts_api(event)
    if method == "GET" and path == "/api/agent/gsc/sites":
        return sites_api(event)
    if method == "POST" and path == "/api/agent/gsc/query":
        return query_api(event)
    if method == "GET" and path == "/api/agent/gsc/sitemaps":
        return sitemaps_api(event)
    if method == "POST" and path == "/api/agent/gsc/sitemaps/submit":
        return sitemaps_submit_api(event)
    if method == "POST" and path == "/api/agent/gsc/inspect":
        return inspect_api(event)
    return _json_response(404, {"error": "Not found"})
