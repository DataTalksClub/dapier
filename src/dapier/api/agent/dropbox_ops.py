"""Dropbox file operations behind the ``/api/agent/dropbox/*`` routes (the
`dapier dropbox` CLI's backend; the connection token stays server-side).

Same shape as ``gdrive_ops``: the connection is a stored Dropbox connection
resolved by id, every provider call rides the shared discovery transport
seam, and failures surface as ``DropboxOpsError`` with the provider's
redacted detail.

Uploads and downloads move bytes as base64 inside the route's JSON body:
the agent API is JSON end to end (the CLI's thin client has no binary
channel), so ``upload`` accepts ``content_b64`` and ``download`` returns
``data_b64`` the CLI decodes to a file.
"""

import base64
import json
import re

from ...connections import discovery as provider
from ...connections import tokens

DROPBOX_UPLOAD_URL = "https://content.dropboxapi.com/2/files/upload"
DROPBOX_DOWNLOAD_URL = "https://content.dropboxapi.com/2/files/download"

# files/upload takes the whole file in one call up to 350 GB in theory,
# but the agent API moves bytes as base64 inside JSON, so cap a single
# call where the gateway stays comfortable.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024

DEFAULT_CONNECTION_ID = "dropbox"


class DropboxOpsError(Exception):
    """Operator-facing Dropbox failure; message must never carry a token."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _status_from(detail):
    match = re.search(r"HTTP (\d{3})", str(detail))
    return int(match.group(1)) if match else 502


def _conflict_tag(raw):
    """Read the nested Dropbox error tag, such as path/conflict/folder."""
    try:
        error = json.loads((raw or b"").decode() or "{}").get("error")
    except (ValueError, UnicodeDecodeError):
        return ""
    tags = []
    while isinstance(error, dict) and (tag := error.get(".tag")):
        tags.append(tag)
        error = error.get(tag)
    return "/".join(tags)


def _connection_and_token(connection_id):
    """The stored Dropbox connection and a live bearer token for it."""
    connection_id = str(connection_id or "").strip() or DEFAULT_CONNECTION_ID
    from .. import discovery as discovery_api

    connection, error = discovery_api._load(connection_id, None)
    if error:
        raise DropboxOpsError(f"Dropbox connection '{connection_id}' not found", status=404)
    try:
        token, _info = tokens.get_access_token(connection)
    except Exception as exc:
        raise DropboxOpsError(
            f"Dropbox token unavailable for {connection_id}: {type(exc).__name__}",
            status=502) from None
    return connection_id, token


def _transport_call(method, url, token, headers, body, *, timeout, unreachable):
    """One raw transport call: (status, bytes), HTTP errors recovered."""
    call_headers = {"authorization": f"Bearer {token}"}
    call_headers.update(headers or {})
    try:
        return provider._default_transport(method, url, headers=call_headers,
                                           body=body, timeout=timeout)
    except Exception as exc:
        status = getattr(exc, "code", None)
        if not isinstance(status, int):
            raise DropboxOpsError(
                f"Dropbox {unreachable}: {type(exc).__name__}", status=502) from None
        raw = exc.read() if hasattr(exc, "read") else b""
        return status, raw


def _b64_decode(text):
    try:
        return base64.b64decode(str(text or ""))
    except (ValueError, TypeError):
        raise DropboxOpsError("content is not valid base64") from None


def _normalize_path(path, folder=None, filename=None):
    """The absolute Dropbox destination path for an upload."""
    path = str(path or "").strip()
    if not path and folder is not None:
        folder = str(folder or "").strip().strip("/")
        filename = str(filename or "").strip().strip("/")
        if folder and filename:
            path = f"/{folder}/{filename}"
        elif filename:
            path = f"/{filename}"
    if not path:
        raise DropboxOpsError("upload needs a destination path "
                              "(--path, or --folder plus --filename)")
    if not path.startswith("/"):
        path = "/" + path
    return path


def upload(connection_id, path, content_b64, *, folder=None, filename=None,
           overwrite=False, autorename=True):
    """Upload bytes to an absolute Dropbox path (files/upload).

    ``path`` is the full destination (``/folder/name.pdf``); alternatively
    pass ``folder`` plus ``filename`` and the path is joined from them.
    Returns ``{path, name, size}`` from Dropbox's metadata.
    """
    connection_id, token = _connection_and_token(connection_id)
    path = _normalize_path(path, folder, filename)
    content = _b64_decode(content_b64)
    if not content:
        raise DropboxOpsError("upload needs file content")
    if len(content) > MAX_UPLOAD_BYTES:
        raise DropboxOpsError(
            f"file is {len(content)} bytes; single-call uploads cap at "
            f"{MAX_UPLOAD_BYTES} bytes")
    arg = {"path": path, "mode": "overwrite" if overwrite else "add",
           "autorename": bool(autorename), "mute": True}
    status, raw = _transport_call(
        "POST", DROPBOX_UPLOAD_URL, token,
        {"dropbox-api-arg": json.dumps(arg, separators=(",", ":")),
         "content-type": "application/octet-stream"},
        content, timeout=60, unreachable="upload unreachable")
    if status >= 300:
        tag = _conflict_tag(raw)
        detail = provider._error_detail(status, raw)
        raise DropboxOpsError(
            f"Dropbox upload returned HTTP {status}"
            f"{f' ({tag})' if tag else ''}"
            f"{f': {detail}' if detail else ''}",
            status=_status_from(f"HTTP {status}"))
    try:
        metadata = json.loads((raw or b"").decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        raise DropboxOpsError("Dropbox upload returned an unreadable body",
                              status=502) from None
    if not isinstance(metadata, dict) or not metadata.get("id"):
        raise DropboxOpsError("Dropbox upload returned no file metadata",
                              status=502)
    return {
        "connection_id": connection_id,
        "path": metadata.get("path_display") or metadata.get("path_lower") or path,
        "name": metadata.get("name"),
        "size": metadata.get("size"),
        "id": metadata.get("id"),
    }


def download(connection_id, path):
    """The file's bytes at an absolute Dropbox path, as base64."""
    connection_id, token = _connection_and_token(connection_id)
    path = str(path or "").strip()
    if not path:
        raise DropboxOpsError("download needs a file path")
    if not path.startswith("/"):
        path = "/" + path
    status, raw = _transport_call(
        "POST", DROPBOX_DOWNLOAD_URL, token,
        {"dropbox-api-arg": json.dumps({"path": path}, separators=(",", ":"))},
        b"", timeout=60, unreachable="download unreachable")
    if status >= 300:
        tag = _conflict_tag(raw)
        detail = provider._error_detail(status, raw)
        raise DropboxOpsError(
            f"Dropbox download returned HTTP {status}"
            f"{f' ({tag})' if tag else ''}"
            f"{f': {detail}' if detail else ''}",
            status=_status_from(f"HTTP {status}"))
    return {
        "connection_id": connection_id,
        "path": path,
        "size": len(raw),
        "data_b64": base64.b64encode(raw).decode("ascii"),
    }
