"""Implementation of the `dapier gsc` commands: a thin client over
``/api/agent/gsc/*`` (Google Search Console reads plus sitemap submit).
"""

from urllib.parse import urlencode

from .. import api
from .shared import preview_body, print_json

__all__ = [
    "gsc_accounts",
    "gsc_sites",
    "gsc_query",
    "gsc_sitemaps_list",
    "gsc_sitemaps_submit",
    "gsc_inspect",
]

BASE = "/api/agent/gsc"


def _account_params(account, extra=None):
    params = dict(extra or {})
    if account:
        params["account"] = account
    return "?" + urlencode(params) if params else ""


def gsc_accounts(api_url, as_json=False, debug=False):
    data = api.call(api_url, "GET", BASE + "/accounts", debug=debug)
    accounts = data.get("accounts") or []
    if as_json:
        print_json(data)
        return 0
    if not accounts:
        print("No Google connections serve Search Console. Connect one with "
              "webmasters.readonly first (dapier connections edit --scopes).")
        return 0
    print(f"{'CONNECTION':<24} {'EMAIL':<36} TITLE / REFS")
    for item in accounts:
        refs = ", ".join(item.get("refs") or [])
        title = " / ".join(part for part in (item.get("title"), refs) if part)
        print(f"{str(item.get('connection_id') or ''):<24} "
              f"{str(item.get('email') or '(not signed in)'):<36} {title}")
    return 0


def gsc_sites(api_url, account=None, as_json=False, debug=False):
    data = api.call(api_url, "GET", BASE + "/sites" + _account_params(account), debug=debug)
    sites = data.get("sites") or []
    if as_json:
        print_json(data)
        return 0
    if not sites:
        print("No verified Search Console properties found.")
        return 0
    print(f"{'SITE URL':<48} PERMISSION")
    for item in sites:
        print(f"{str(item.get('siteUrl') or ''):<48} {item.get('permissionLevel') or ''}")
    return 0


def _merge_dimensions(dims_csv=None, dim_list=None):
    merged = []
    if dims_csv:
        for part in str(dims_csv).split(","):
            val = part.strip()
            if val and val not in merged:
                merged.append(val)
    for item in (dim_list or []):
        val = str(item).strip()
        if val and val not in merged:
            merged.append(val)
    return merged


def gsc_query(api_url, account=None, site=None, start_date=None, end_date=None,
              dims=None, dim=None, limit=1000, start_row=0, search_type="web",
              aggregation_type=None, data_state=None, as_json=False,
              preview=False, debug=False):
    body = {
        "account": account,
        "site_url": site,
        "start_date": start_date,
        "end_date": end_date,
        "dimensions": _merge_dimensions(dims, dim),
        "row_limit": int(limit),
        "start_row": int(start_row),
        "search_type": search_type,
    }
    if aggregation_type:
        body["aggregation_type"] = aggregation_type
    if data_state:
        body["data_state"] = data_state
    if preview:
        return preview_body(body)
    data = api.call(api_url, "POST", BASE + "/query", body=body, debug=debug)
    if as_json:
        print_json(data)
        return 0
    rows = data.get("rows") or []
    dimensions = data.get("dimensions") or []
    dim_header = ", ".join(dimensions) if dimensions else "keys"
    print(f"{dim_header:<48} {'CLICKS':>8} {'IMPR':>10} {'CTR':>8} {'POS':>6}")
    for row in rows:
        keys = ", ".join(str(k) for k in (row.get("keys") or []))
        clicks = int(row.get("clicks") or 0)
        impr = int(row.get("impressions") or 0)
        ctr = float(row.get("ctr") or 0.0) * 100.0
        pos = float(row.get("position") or 0.0)
        print(f"{keys[:48]:<48} {clicks:>8} {impr:>10} {ctr:>7.2f}% {pos:>6.1f}")
    print(f"({data.get('count') or 0} rows)")
    return 0


def gsc_sitemaps_list(api_url, account=None, site=None, sitemap_index=None,
                      as_json=False, debug=False):
    extra = {"site_url": site}
    if sitemap_index:
        extra["sitemap_index"] = sitemap_index
    data = api.call(api_url, "GET", BASE + "/sitemaps" + _account_params(account, extra),
                    debug=debug)
    if as_json:
        print_json(data)
        return 0
    sitemaps = data.get("sitemaps") or []
    if not sitemaps:
        print("No sitemaps found.")
        return 0
    print(f"{'PATH':<56} {'TYPE':<12} {'LAST SUBMITTED':<25} STATUS")
    for item in sitemaps:
        pending = "pending" if item.get("isPending") else "processed"
        errors = item.get("errors")
        status = f"{pending} (errors: {errors})" if errors else pending
        print(f"{str(item.get('path') or '')[:56]:<56} "
              f"{str(item.get('type') or ''):<12} "
              f"{str(item.get('lastSubmitted') or ''):<25} {status}")
    return 0


def gsc_sitemaps_submit(api_url, account=None, site=None, sitemap=None,
                        as_json=False, preview=False, debug=False):
    body = {"account": account, "site_url": site, "feedpath": sitemap}
    if preview:
        return preview_body(body)
    data = api.call(api_url, "POST", BASE + "/sitemaps/submit", body=body, debug=debug)
    if as_json:
        print_json(data)
        return 0
    item = data.get("sitemap") or {}
    print(f"submitted: {data.get('feedpath')}")
    print(f"lastSubmitted: {item.get('lastSubmitted') or '-'}")
    print(f"isPending: {item.get('isPending')}")
    print(f"lastDownloaded: {item.get('lastDownloaded') or '-'}")
    return 0


def gsc_inspect(api_url, account=None, site=None, url=None, language_code=None,
                as_json=False, preview=False, debug=False):
    body = {
        "account": account,
        "site_url": site,
        "inspection_url": url,
    }
    if language_code:
        body["language_code"] = language_code
    if preview:
        return preview_body(body)
    data = api.call(api_url, "POST", BASE + "/inspect", body=body, debug=debug)
    if as_json:
        print_json(data)
        return 0
    result = data.get("inspection_result") or {}
    index_status = result.get("indexStatusResult") or {}
    print(f"url: {data.get('inspection_url')}")
    print(f"verdict: {index_status.get('verdict') or '-'}")
    print(f"coverage: {index_status.get('coverageState') or '-'}")
    print(f"indexing: {index_status.get('indexingState') or '-'}")
    print(f"lastCrawlTime: {index_status.get('lastCrawlTime') or '-'}")
    print(f"googleCanonical: {index_status.get('googleCanonical') or '-'}")
    return 0
