"""Google Ads account selection, operator routing and REST request mapping."""

import json
from unittest.mock import Mock

import pytest

from src.dapier.api.admin.dispatch import _route_google
from src.dapier.api.agent import google_ads


@pytest.fixture
def ads(monkeypatch):
    connection = {
        "connection_id": "kw",
        "provider": "google",
        "status": "connected",
        "verified_account_id": "seo@example.com",
        "granted_scopes": ["https://www.googleapis.com/auth/adwords"],
    }
    calendar = {**connection, "connection_id": "cal",
                "granted_scopes": ["https://www.googleapis.com/auth/calendar.readonly"]}
    monkeypatch.setattr(google_ads.google_accounts, "_tables", lambda: (object(), object()))
    monkeypatch.setattr(google_ads.records, "_scan_all", lambda table: [calendar, connection])
    load = Mock(return_value=(connection, None))
    monkeypatch.setattr(google_ads.discovery_api, "_load", load)
    monkeypatch.setattr(google_ads.discovery.tokens, "get_access_token",
                        Mock(return_value=("fixture-bearer", {})))
    gate = Mock(return_value=("operator", None))
    monkeypatch.setattr(google_ads, "require_operator", gate)
    emit = Mock()
    monkeypatch.setattr(google_ads, "audit", emit)
    transport = Mock(return_value=(200, b'{"results":[],"nextPageToken":"next"}'))
    monkeypatch.setattr(google_ads.discovery, "_default_transport", transport)
    return load, gate, emit, transport


def _call(action, method="GET", **params):
    event = {"body": json.dumps(params)} if method == "POST" else {"queryStringParameters": params}
    response = google_ads.route_google_ads(event, method, f"/api/agent/google-ads/{action}")
    return response["statusCode"], json.loads(response["body"])


def test_accounts_and_customers(ads):
    load, gate, emit, transport = ads
    status, data = _call("accounts")
    assert status == 200
    assert [entry["connection_id"] for entry in data["accounts"]] == ["kw"]
    transport.assert_not_called()
    transport.return_value = (200, b'{"resourceNames":["customers/1234567890"]}')
    assert _call("customers", account="seo@example.com") == (
        200, {"resourceNames": ["customers/1234567890"]}
    )
    load.assert_called_once_with("kw", None)
    gate.assert_called_with({"queryStringParameters": {"account": "seo@example.com"}},
                            "google-ads.customers")
    transport.assert_called_once_with(
        "GET", "https://googleads.googleapis.com/v26/customers:listAccessibleCustomers",
        headers={"authorization": "Bearer fixture-bearer"}, body=None, timeout=15,
    )
    emit.emit.assert_called_once_with("kw", "google-ads.customers", "operator", outcome="ok")


def test_console_ideas_uses_shared_api(ads):
    _, gate, _, transport = ads
    event = {"body": json.dumps({
        "account": "kw", "customer_id": "123-456-7890", "login_customer_id": "4561237890",
        "keywords": ["data engineering"], "url": "https://example.com/course",
        "language": 1000, "geo_target_ids": ["2276"], "page_token": "prior", "page_size": 5,
    })}
    response = _route_google(event, "POST", "/api/admin/google-ads/ideas", {"role": "operator"}, "op")
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"results": [], "nextPageToken": "next"}
    assert gate.call_args.args[0]["_console_google_subject"] == "op"
    args, kwargs = transport.call_args
    assert args == ("POST", "https://googleads.googleapis.com/v26/customers/1234567890:generateKeywordIdeas")
    assert kwargs["headers"]["login-customer-id"] == "4561237890"
    assert json.loads(kwargs["body"]) == {
        "keywordAndUrlSeed": {"keywords": ["data engineering"], "url": "https://example.com/course"},
        "keywordPlanNetwork": "GOOGLE_SEARCH", "geoTargetConstants": ["geoTargetConstants/2276"],
        "language": "languageConstants/1000", "pageToken": "prior", "pageSize": 5,
    }


def test_metrics_preserves_monthly_results_and_provider_error(ads):
    _, _, _, transport = ads
    transport.return_value = (200, b'{"results":[{"text":"mlops","keywordMetrics":{"avgMonthlySearches":"12"}}]}')
    params = {"account": "kw", "customer_id": "1234567890", "keywords": ["mlops"]}
    assert _call("metrics", "POST", **params) == (
        200, {"results": [{"text": "mlops", "keywordMetrics": {"avgMonthlySearches": "12"}}]}
    )
    assert transport.call_args.args[1].endswith("/1234567890:generateKeywordHistoricalMetrics")
    assert json.loads(transport.call_args.kwargs["body"]) == {
        "keywords": ["mlops"], "keywordPlanNetwork": "GOOGLE_SEARCH",
    }
    transport.return_value = (403, b'{"error":{"message":"Request denied"}}')
    status, data = _call("metrics", "POST", **params)
    assert status == 502
    assert "Basic or Standard" in data["error"]
    assert "fixture-bearer" not in data["error"]


@pytest.mark.parametrize("overrides", [
    {"account": ""},
    {"account": "cal"},
    {"customer_id": "../1234567890"},
    {"geo_target_ids": "2276"},
    {"page_size": True},
    {"keywords": []},
    {"url": "file:///example.com"},
])
def test_rejects_bad_requests_before_provider_call(ads, overrides):
    load, _, _, transport = ads
    params = {"account": "kw", "customer_id": "1234567890", "keywords": ["mlops"]}
    assert _call("ideas", "POST", **(params | overrides))[0] == 400
    load.assert_not_called()
    transport.assert_not_called()


def test_operator_gate_precedes_connection_lookup(ads):
    load, gate, _, transport = ads
    gate.return_value = (None, {"statusCode": 403, "body": '{"error":"Forbidden"}'})
    assert _call("customers", account="kw")[0] == 403
    load.assert_not_called()
    transport.assert_not_called()
