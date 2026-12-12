"""Operator Dropbox proxy: the `dapier dropbox` CLI's routes over the ops
layer. Same gating/audit rules as the Gmail/Drive routes: the connection
is named by id (``connection_id`` in the JSON body, ``dropbox`` by
default) and the token never leaves the server.
"""

import json

from . import dropbox_ops
from .common import _LateBinding, _json_response

require_operator = _LateBinding("require_operator")
audit = _LateBinding("audit")


def _error(exc):
    status = getattr(exc, "status", 400) or 400
    message = str(exc) or "Dropbox request failed"
    return _json_response(status, {"error": message})


def _connection_id(event, body=None):
    query = event.get("queryStringParameters") or {}
    raw = None
    if isinstance(body, dict):
        raw = body.get("connection_id") or body.get("connection")
    raw = raw or query.get("connection_id") or dropbox_ops.DEFAULT_CONNECTION_ID
    return str(raw).strip() or dropbox_ops.DEFAULT_CONNECTION_ID


def _json_body(event):
    try:
        body = json.loads(event.get("body") or "{}")
    except (ValueError, TypeError):
        return None
    return body if isinstance(body, dict) else None


def upload_api(event):
    subject, error = require_operator(event, "dropbox.upload")
    if error:
        return error
    body = _json_body(event)
    if body is None:
        return _json_response(400, {"error": "Invalid JSON body"})
    try:
        payload = dropbox_ops.upload(
            _connection_id(event, body),
            body.get("path") or "",
            body.get("content_b64") or "",
            folder=body.get("folder"),
            filename=body.get("filename") or body.get("name"),
            overwrite=body.get("overwrite") in (True, "true", "True", 1),
            autorename=body.get("autorename", True) not in (False, "false", "False", 0),
        )
    except dropbox_ops.DropboxOpsError as exc:
        return _error(exc)
    audit.emit(payload.get("connection_id") or "dropbox", "dropbox.upload",
               subject, outcome="ok")
    return _json_response(200, payload)


def download_api(event):
    subject, error = require_operator(event, "dropbox.download")
    if error:
        return error
    query = event.get("queryStringParameters") or {}
    body = _json_body(event) or {}
    path = query.get("path") or body.get("path") or ""
    try:
        payload = dropbox_ops.download(_connection_id(event, body), path)
    except dropbox_ops.DropboxOpsError as exc:
        return _error(exc)
    audit.emit(payload.get("connection_id") or "dropbox", "dropbox.download",
               subject, outcome="ok")
    return _json_response(200, payload)


def route_dropbox(event, method, path):
    """Return a response for Dropbox agent routes, or None if unmatched."""
    if path == "/api/agent/dropbox/files" and method == "POST":
        return upload_api(event)
    if path == "/api/agent/dropbox/files/content" and method == "GET":
        return download_api(event)
    return None
