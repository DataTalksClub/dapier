"""Exercise the Google Ads CLI through its normal parser and HTTP client seam."""

import csv
import io
import json

import pytest

from dapier_cli import main as cli

API = "/api/agent/google-ads"
ACCOUNT = "search+ads@example.com"
TARGET = ["--account", ACCOUNT, "--customer-id", "1234567890"]


@pytest.fixture
def api_calls(monkeypatch):
    calls = []

    def stub(*responses):
        replies = iter(responses)

        def fake_call(api_url, method, path, body=None, debug=False):
            calls.append((method, path, body))
            return next(replies)

        monkeypatch.setattr("dapier_cli.api.call", fake_call)
        return calls

    return stub


def test_accounts_and_customers(api_calls, capsys):
    accounts = {"accounts": [{"email": ACCOUNT, "connection_id": "google-keywords"}]}
    calls = api_calls(accounts, {"resourceNames": ["customers/1234567890"]})

    assert cli.main(["google-ads", "accounts", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == accounts
    assert cli.main(["google-ads", "customers", "--account", ACCOUNT]) == 0
    assert capsys.readouterr().out.strip() == "1234567890"
    assert calls == [
        ("GET", f"{API}/accounts", None),
        ("GET", f"{API}/customers?account=search%2Bads%40example.com", None),
    ]


def test_ideas_request_and_native_json(api_calls, capsys):
    response = {
        "results": [{"text": "ml tools", "keywordIdeaMetrics": {"avgMonthlySearches": "110"}}],
        "nextPageToken": "next-page",
    }
    calls = api_calls(response)
    assert cli.main([
        "google-ads", "ideas", *TARGET, "--login-customer-id", "9876543210", "--keyword", "ml",
        "--keyword", "agent tools", "--url", "https://example.com", "--language", "1000",
        "--geo-target-id", "2276", "--geo-target-id", "2840", "--network", "GOOGLE_SEARCH",
        "--page-size", "50", "--page-token", "first-page", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out) == response
    assert calls == [("POST", f"{API}/ideas", {
        "account": ACCOUNT,
        "customer_id": "1234567890",
        "login_customer_id": "9876543210",
        "keywords": ["ml", "agent tools"],
        "url": "https://example.com",
        "language": "1000",
        "geo_target_ids": ["2276", "2840"],
        "network": "GOOGLE_SEARCH",
        "page_size": 50,
        "page_token": "first-page",
    })]


def test_ideas_csv_follows_pages_and_preserves_metrics(api_calls, capsys):
    month = {"year": "2026", "month": "OCTOBER", "monthlySearches": "0"}
    calls = api_calls(
        {"results": [{"text": "agent, tool", "closeVariants": ["agent tools"], "keywordIdeaMetrics": {
            "avgMonthlySearches": "0", "competitionIndex": "0", "monthlySearchVolumes": [month],
        }}], "nextPageToken": "next-page"},
        {"results": [{"text": "=1+1"}]},
    )

    assert cli.main(["google-ads", "ideas", *TARGET, "--keyword", "agents", "--csv"]) == 0
    first, second = csv.DictReader(io.StringIO(capsys.readouterr().out))
    assert first["keyword"] == "agent, tool"
    assert json.loads(first["close_variants"]) == ["agent tools"]
    assert first["avg_monthly_searches"] == "0"
    assert first["competition_index"] == "0"
    assert json.loads(first["monthly_search_volumes"]) == [month]
    assert second["keyword"] == "'=1+1"
    assert second["avg_monthly_searches"] == ""
    assert calls[1] == ("POST", f"{API}/ideas", {**calls[0][2], "page_token": "next-page"})


def test_metrics_exports_historical_metric_field(api_calls, capsys):
    calls = api_calls({"results": [{"text": "agents", "keywordMetrics": {"avgMonthlySearches": "50"}}]})
    assert cli.main(["google-ads", "metrics", *TARGET, "--keyword", "agents", "--csv"]) == 0
    row, = csv.DictReader(io.StringIO(capsys.readouterr().out))
    assert row["avg_monthly_searches"] == "50"
    assert calls == [("POST", f"{API}/metrics", {
        "account": ACCOUNT, "customer_id": "1234567890", "keywords": ["agents"],
    })]


def test_ideas_csv_fails_on_repeated_page_token(api_calls, capsys):
    calls = api_calls({"nextPageToken": "repeated"}, {"nextPageToken": "repeated"})
    assert cli.main(["google-ads", "ideas", *TARGET, "--url", "https://example.com", "--csv"]) == 5
    assert len(calls) == 2
    assert "repeated keyword ideas page token" in capsys.readouterr().out
