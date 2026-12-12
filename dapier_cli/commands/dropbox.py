"""Implementation of the `dapier dropbox` commands: a thin client over
``/api/agent/dropbox/*``. Files move as base64 inside the JSON bodies (the
API has no binary channel); the connection token stays server-side.
"""

import base64
import mimetypes
import os
import sys

from .. import api
from .shared import preview_body, print_json

__all__ = ["dropbox_upload", "dropbox_download"]

BASE = "/api/agent/dropbox"


def _read_bytes(path):
    """Local content: a path, or stdin for '-'."""
    if path == "-":
        return sys.stdin.buffer.read()
    with open(path, "rb") as handle:
        return handle.read()


def dropbox_upload(api_url, file, connection=None, path=None, folder=None,
                   filename=None, overwrite=False, no_autorename=False,
                   as_json=False, preview=False, debug=False):
    content = _read_bytes(file)
    if file != "-" and not filename and not path:
        filename = os.path.basename(file)
    body = {
        "content_b64": base64.b64encode(content).decode("ascii"),
        "mime_type": mimetypes.guess_type(filename or path or file)[0]
        if (filename or path) else None,
        "overwrite": bool(overwrite),
        "autorename": not no_autorename,
    }
    if connection:
        body["connection_id"] = connection
    if path:
        body["path"] = path
    if folder:
        body["folder"] = folder
    if filename:
        body["filename"] = filename
    if preview:
        return preview_body({**body, "content_b64": f"({len(content)} bytes)"})
    data = api.call(api_url, "POST", BASE + "/files", body=body, debug=debug)
    if as_json:
        print_json(data)
        return 0
    print(f"ok: uploaded {data.get('path')} ({data.get('size')} bytes)")
    return 0


def dropbox_download(api_url, path, connection=None, out=None, debug=False):
    from urllib.parse import urlencode

    params = {"path": path}
    if connection:
        params["connection_id"] = connection
    data = api.call(api_url, "GET", BASE + "/files/content?" + urlencode(params),
                    debug=debug)
    data_bytes = base64.b64decode(data.get("data_b64") or "")
    target = out or os.path.basename((data.get("path") or path).rstrip("/")) or "dropbox-file"
    with open(target, "wb") as handle:
        handle.write(data_bytes)
    print(f"saved {len(data_bytes)} bytes to {target}")
    return 0
