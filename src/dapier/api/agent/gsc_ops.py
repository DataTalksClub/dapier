"""Google Search Console operations behind ``/api/agent/gsc/*``.

Every call resolves an explicit Google connection via
``google_accounts.resolve_account("gsc", account)``, keeps the bearer token
server-side, and exposes read operations (sites list, searchAnalytics.query,
sitemaps list, urlInspection.index.inspect) plus one write: sitemaps.submit,
which needs the full ``webmasters`` scope. No site add/delete or sitemap delete.
"""

from datetime import date
import re
from urllib.parse import quote, urlencode

from ...connections import discovery as provider
from ...connections import tokens
from . import google_accounts

GSC_WEBMASTERS_URL = "https://searchconsole.googleapis.com/webmasters/v3"
GSC_INSPECT_URL = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"

ALLOWED_DIMENSIONS = ("query", "page", "date", "country", "device", "searchAppearance")
ALLOWED_SEARCH_TYPES = ("web", "image", "video", "news", "discover", "googleNews")
DEFAULT_ROW_LIMIT = 1000
MAX_ROW_LIMIT = 25000


class GscOpsError(Exception):
    """Operator-facing Search Console failure; message must never carry a token."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _status_from(detail):
    match = re.search(r"HTTP (\d{3})", str(detail))
    return int(match.group(1)) if match else 502


def _scope_hint(status, detail, scope="webmasters.readonly"):
    lowered = detail.lower()
    if status == 403 and ("insufficient" in lowered or "the granted scopes" in lowered):
        return (f" — the connection lacks the Search Console scope ({scope}); "
                "update its scopes (dapier connections edit --scopes) and reconnect")
    return ""


def _connection_and_token(account):
    """The resolved Google connection and a live bearer token for it."""
    try:
        connection_id = google_accounts.resolve_account("gsc", account)
    except google_accounts.GoogleAccountError as exc:
        raise GscOpsError(str(exc), status=exc.status) from None
    from .. import discovery as discovery_api

    connection, error = discovery_api._load(connection_id, None)
    if error:
        raise GscOpsError("Search Console connection not found", status=404)
    try:
        token, _info = tokens.get_access_token(connection)
    except Exception as exc:
        raise GscOpsError(
            f"Search Console token unavailable for {connection_id}: {type(exc).__name__}",
            status=502) from None
    return connection_id, connection, token


def _call(token, method, url, payload=None, scope="webmasters.readonly"):
    """One Search Console REST call (JSON); DiscoveryError relays provider detail."""
    try:
        return provider._request(method, url, token, payload)
    except provider.DiscoveryError as exc:
        status = _status_from(str(exc))
        raise GscOpsError(
            f"Search Console {method} failed: {exc}{_scope_hint(status, str(exc), scope)}",
            status=status) from None


def _require_nonempty(value, name):
    text = str(value or "").strip()
    if not text:
        raise GscOpsError(f"{name} is required", status=400)
    return text


def _parse_iso_date(value, name):
    text = _require_nonempty(value, name)
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        raise GscOpsError(f"{name} must be YYYY-MM-DD (got {text!r})", status=400) from None
    return parsed, text


def _normalize_dimensions(dimensions):
    if dimensions is None:
        return []
    if isinstance(dimensions, str):
        raw = [part.strip() for part in dimensions.split(",") if part.strip()]
    elif isinstance(dimensions, (list, tuple)):
        raw = [str(part).strip() for part in dimensions if str(part).strip()]
    else:
        raise GscOpsError("dimensions must be a list of strings", status=400)
    seen = []
    for dim in raw:
        if dim not in ALLOWED_DIMENSIONS:
            raise GscOpsError(
                f"Unsupported dimension {dim!r}; allowed: {', '.join(ALLOWED_DIMENSIONS)}",
                status=400)
        if dim not in seen:
            seen.append(dim)
    return seen


def accounts():
    """Every Google connection serving Search Console."""
    return {"accounts": google_accounts.list_accounts("gsc")}


def list_sites(account):
    """List verified Search Console properties accessible to ``account``."""
    connection_id, _conn, token = _connection_and_token(account)
    data = _call(token, "GET", f"{GSC_WEBMASTERS_URL}/sites")
    sites = data.get("siteEntry") or []
    return {
        "account": connection_id,
        "count": len(sites),
        "sites": sites,
    }


def query_search_analytics(
    account,
    site_url,
    *,
    start_date,
    end_date,
    dimensions=None,
    row_limit=DEFAULT_ROW_LIMIT,
    start_row=0,
    search_type="web",
    aggregation_type=None,
    data_state=None,
    dimension_filter_groups=None,
):
    """Run ``searchanalytics.query`` (read-only) for ``site_url``."""
    site = _require_nonempty(site_url, "site_url")
    start_dt, start_str = _parse_iso_date(start_date, "start_date")
    end_dt, end_str = _parse_iso_date(end_date, "end_date")
    if start_dt > end_dt:
        raise GscOpsError(
            f"start_date ({start_str}) must be on or before end_date ({end_str})",
            status=400)
    dims = _normalize_dimensions(dimensions)
    try:
        limit = int(DEFAULT_ROW_LIMIT if row_limit is None else row_limit)
    except (TypeError, ValueError):
        raise GscOpsError("row_limit must be an integer", status=400) from None
    if limit < 1 or limit > MAX_ROW_LIMIT:
        raise GscOpsError(
            f"row_limit must be between 1 and {MAX_ROW_LIMIT} (got {limit})",
            status=400)
    try:
        offset = int(0 if start_row is None else start_row)
    except (TypeError, ValueError):
        raise GscOpsError("start_row must be an integer", status=400) from None
    if offset < 0:
        raise GscOpsError("start_row must be >= 0", status=400)
    stype = str(search_type or "web").strip()
    if stype not in ALLOWED_SEARCH_TYPES:
        raise GscOpsError(
            f"Unsupported search_type {stype!r}; allowed: {', '.join(ALLOWED_SEARCH_TYPES)}",
            status=400)

    body = {
        "startDate": start_str,
        "endDate": end_str,
        "rowLimit": limit,
        "startRow": offset,
        "type": stype,
    }
    if dims:
        body["dimensions"] = dims
    if aggregation_type:
        body["aggregationType"] = str(aggregation_type).strip()
    if data_state:
        body["dataState"] = str(data_state).strip()
    if dimension_filter_groups:
        if not isinstance(dimension_filter_groups, list):
            raise GscOpsError("dimension_filter_groups must be a list", status=400)
        body["dimensionFilterGroups"] = dimension_filter_groups

    connection_id, _conn, token = _connection_and_token(account)
    url = f"{GSC_WEBMASTERS_URL}/sites/{quote(site, safe='')}/searchAnalytics/query"
    data = _call(token, "POST", url, body)
    rows = data.get("rows") or []
    return {
        "account": connection_id,
        "site_url": site,
        "start_date": start_str,
        "end_date": end_str,
        "dimensions": dims,
        "row_limit": limit,
        "start_row": offset,
        "search_type": stype,
        "count": len(rows),
        "rows": rows,
        "response_aggregation_type": data.get("responseAggregationType"),
    }


def list_sitemaps(account, site_url, *, sitemap_index=None):
    """List sitemaps submitted for ``site_url`` (read-only)."""
    site = _require_nonempty(site_url, "site_url")
    connection_id, _conn, token = _connection_and_token(account)
    url = f"{GSC_WEBMASTERS_URL}/sites/{quote(site, safe='')}/sitemaps"
    if sitemap_index:
        url += "?" + urlencode({"sitemapIndex": str(sitemap_index).strip()})
    data = _call(token, "GET", url)
    sitemaps = data.get("sitemap") or []
    return {
        "account": connection_id,
        "site_url": site,
        "count": len(sitemaps),
        "sitemaps": sitemaps,
    }


def submit_sitemap(account, site_url, feedpath):
    """Submit (or resubmit) ``feedpath`` for ``site_url``, then read its status back.

    ``sitemaps.submit`` answers with an empty body, so the returned ``sitemap``
    is the follow-up ``sitemaps.get``. Google fetches the file asynchronously,
    so ``isPending`` is usually true right after a submit.
    """
    site = _require_nonempty(site_url, "site_url")
    path = _require_nonempty(feedpath, "feedpath")
    if not re.match(r"^https?://[^/\s]+/\S*$", path):
        raise GscOpsError(f"feedpath must be a full sitemap URL (got {path!r})", status=400)
    connection_id, _conn, token = _connection_and_token(account)
    url = (f"{GSC_WEBMASTERS_URL}/sites/{quote(site, safe='')}"
           f"/sitemaps/{quote(path, safe='')}")
    _call(token, "PUT", url, scope="webmasters")
    sitemap = _call(token, "GET", url)
    return {
        "account": connection_id,
        "site_url": site,
        "feedpath": path,
        "submitted": True,
        "sitemap": sitemap,
    }


def inspect_url(account, site_url, inspection_url, *, language_code=None):
    """Inspect ``inspection_url`` in ``site_url`` via URL Inspection API (read-only)."""
    site = _require_nonempty(site_url, "site_url")
    target = _require_nonempty(inspection_url, "inspection_url")
    body = {
        "inspectionUrl": target,
        "siteUrl": site,
    }
    if language_code:
        body["languageCode"] = str(language_code).strip()
    connection_id, _conn, token = _connection_and_token(account)
    data = _call(token, "POST", GSC_INSPECT_URL, body)
    return {
        "account": connection_id,
        "site_url": site,
        "inspection_url": target,
        "inspection_result": data.get("inspectionResult") or {},
    }
