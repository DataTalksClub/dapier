"""Thin client for Meta Marketing API operations."""

import sys
from pathlib import Path
from urllib.parse import urlencode

from .. import api
from .shared import print_json, read_json_file

__all__ = ["meta_request", "meta_create", "meta_upload"]


def meta_request(api_url, method, operation, params, *, debug=False):
    path = f"/api/agent/meta/{operation}"
    if method == "GET":
        params = {key: value for key, value in params.items() if value is not None}
        if params:
            path += "?" + urlencode(params)
        data = api.call(api_url, method, path, debug=debug)
    else:
        data = api.call(api_url, method, path, body=params, debug=debug)
    print_json(data)
    return 0


def meta_create(api_url, operation, account, file, *, debug=False):
    body, error = read_json_file(file)
    if error:
        raise api.ApiError("Could not read the Meta JSON object")
    if not isinstance(body, dict):
        raise api.ApiError("The Meta input file must contain a JSON object")
    return meta_request(api_url, "POST", operation, {**body, "ad_account_id": account}, debug=debug)


def meta_upload(api_url, audience_id, file, *, debug=False):
    try:
        content = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        raise api.ApiError("Could not read the Meta audience hash file") from None
    hashes = [line.strip() for line in content.splitlines() if line.strip()]
    return meta_request(api_url, "POST", "audience-upload", {
        "audience_id": audience_id, "hashes": hashes,
    }, debug=debug)
