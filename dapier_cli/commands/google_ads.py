"""Thin client and exports for the Google Ads Keyword Planner API."""

import csv
import json
import sys
import time
from urllib.parse import urlencode

from .. import api
from .shared import print_json

__all__ = ["google_ads_accounts", "google_ads_customers", "google_ads_keywords"]

BASE = "/api/agent/google-ads"
METRIC_FIELDS = (
    ("avg_monthly_searches", "avgMonthlySearches"),
    ("competition", "competition"),
    ("competition_index", "competitionIndex"),
    ("low_top_of_page_bid_micros", "lowTopOfPageBidMicros"),
    ("high_top_of_page_bid_micros", "highTopOfPageBidMicros"),
)


def google_ads_accounts(api_url, as_json=False, debug=False):
    data = api.call(api_url, "GET", BASE + "/accounts", debug=debug)
    if as_json:
        print_json(data)
        return 0
    accounts = data.get("accounts") or []
    if not accounts:
        print("No Google connections serve Google Ads. Connect one with the adwords scope.")
        return 0
    print(f"{'CONNECTION':<24} EMAIL")
    for item in accounts:
        print(f"{item['connection_id']:<24} {item.get('email') or '(not signed in)'}")
    return 0


def google_ads_customers(api_url, account, as_json=False, debug=False):
    query = urlencode({"account": account})
    data = api.call(api_url, "GET", f"{BASE}/customers?{query}", debug=debug)
    if as_json:
        print_json(data)
    else:
        for resource in data.get("resourceNames") or []:
            print(resource.removeprefix("customers/"))
    return 0


def _csv_keyword(value):
    # Treat keywords that start with spreadsheet formula markers as literal text.
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def _write_csv(rows, metric_key):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["keyword", "close_variants", *(field for field, _ in METRIC_FIELDS),
                     "monthly_search_volumes"])
    for row in rows:
        metrics = row.get(metric_key) or {}
        writer.writerow([
            _csv_keyword(row.get("text") or ""),
            json.dumps(row.get("closeVariants") or [], ensure_ascii=False),
            *(metrics.get(field) for _, field in METRIC_FIELDS),
            json.dumps(metrics.get("monthlySearchVolumes") or [], ensure_ascii=False),
        ])


def google_ads_keywords(api_url, operation, body, output=None, debug=False):
    path = f"{BASE}/{operation}"
    data = api.call(api_url, "POST", path, body=body, debug=debug)
    if output == "json":
        print_json(data)
        return 0

    metric_key = "keywordIdeaMetrics" if operation == "ideas" else "keywordMetrics"
    rows = list(data.get("results") or [])
    next_page_token = data.get("nextPageToken")
    if output == "csv":
        seen_tokens = {body.get("page_token")}
        while next_page_token:
            if next_page_token in seen_tokens:
                raise api.ApiError("Google Ads returned a repeated keyword ideas page token")
            seen_tokens.add(next_page_token)
            page_body = dict(body, page_token=next_page_token)
            # Keyword Planner allows one request per second for each customer.
            time.sleep(1)
            data = api.call(api_url, "POST", path, body=page_body, debug=debug)
            rows.extend(data.get("results") or [])
            next_page_token = data.get("nextPageToken")
        _write_csv(rows, metric_key)
        return 0

    print(f"{'KEYWORD':<45} {'AVG MONTHLY SEARCHES':>20} COMPETITION")
    for row in rows:
        metrics = row.get(metric_key) or {}
        volume = metrics.get("avgMonthlySearches", "-")
        print(f"{row.get('text', ''):<45} {str(volume):>20} {metrics.get('competition', '-')}")
    if next_page_token:
        print(f"Next page token: {next_page_token}")
    return 0
