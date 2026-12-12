"""Google Search Console agent ops, routes, and the `dapier gsc` CLI thin client."""

import json

import pytest

from src.dapier.api.agent import gsc as gsc_api
from src.dapier.api.agent import gsc_ops
from src.dapier.api.agent import google_accounts

USERINFO = "https://www.googleapis.com/auth/userinfo.email"
GSC_SCOPES = ("https://www.googleapis.com/auth/webmasters.readonly", USERINFO)
ACCOUNT_A = "seo@gmail.com"
SITE = "sc-domain:datatalks.club"


def _connection(cid, email, scopes):
    return {
        "connection_id": cid,
        "provider": "google",
        "status": "connected",
        "verified_account_id": email,
        "account_title": email.split("@")[0].title(),
        "scopes": list(scopes),
        "granted_scopes": list(scopes),
    }


@pytest.fixture
def gsc_world(monkeypatch):
    conn = _connection("google-gsc", ACCOUNT_A, GSC_SCOPES)
    monkeypatch.setattr(google_accounts, "_tables", lambda: (object(), object()))
    monkeypatch.setattr(google_accounts.connections, "_scan_all", lambda table: [conn])
    from src.dapier.api import discovery as api_discovery

    monkeypatch.setattr(api_discovery, "_load", lambda cid, table: (conn, None))

    def fake_token(connection, **kwargs):
        return f"token-{connection['connection_id']}", {"expires_at": None}

    monkeypatch.setattr(gsc_ops.tokens, "get_access_token", fake_token)
    return conn


@pytest.fixture
def gsc_provider(monkeypatch):
    calls = []
    routes = []

    def on(method, fragment, canned=None, status=200):
        routes.append((method, fragment, canned, status))
        return on

    on.routes = routes
    on.calls = calls

    def request(method, url, token, payload, *, transport=None):
        calls.append({"method": method, "url": url, "token": token, "payload": payload})
        for want_method, fragment, canned, status in reversed(routes):
            if want_method == method and fragment in url:
                if status >= 300:
                    from src.dapier.connections.discovery import DiscoveryError

                    raise DiscoveryError(
                        f"provider returned HTTP {status}: {canned or 'backend error'}",
                        status=502,
                    )
                return canned or {}
        raise AssertionError(f"unexpected provider call {method} {url}")

    monkeypatch.setattr(gsc_ops.provider, "_request", request)
    on.on = on
    return on


def test_accounts_and_sites(gsc_world, gsc_provider):
    accts = gsc_ops.accounts()
    assert len(accts["accounts"]) == 1
    assert accts["accounts"][0]["connection_id"] == "google-gsc"

    gsc_provider.on("GET", "/webmasters/v3/sites", {
        "siteEntry": [{"siteUrl": SITE, "permissionLevel": "siteOwner"}],
    })
    payload = gsc_ops.list_sites(ACCOUNT_A)
    assert payload["count"] == 1
    assert payload["sites"][0]["siteUrl"] == SITE
    assert gsc_provider.calls[0]["token"] == "token-google-gsc"

    with pytest.raises(gsc_ops.GscOpsError) as exc:
        gsc_ops.list_sites("other@gmail.com")
    assert exc.value.status == 400


def test_query_search_analytics_validates_and_posts(gsc_world, gsc_provider):
    gsc_provider.on("POST", "sc-domain%3Adatatalks.club/searchAnalytics/query", {
        "rows": [{"keys": ["mlops zoomcamp", "https://datatalks.club/"], "clicks": 42,
                  "impressions": 500, "ctr": 0.084, "position": 2.1}],
        "responseAggregationType": "byPage",
    })
    payload = gsc_ops.query_search_analytics(
        ACCOUNT_A,
        SITE,
        start_date="2026-11-01",
        end_date="2026-11-28",
        dimensions=["query", "page", "date", "country", "device"],
        row_limit=500,
    )
    assert payload["count"] == 1
    assert payload["rows"][0]["clicks"] == 42
    sent = gsc_provider.calls[0]["payload"]
    assert sent["startDate"] == "2026-11-01"
    assert sent["endDate"] == "2026-11-28"
    assert sent["dimensions"] == ["query", "page", "date", "country", "device"]
    assert sent["rowLimit"] == 500


@pytest.mark.parametrize("kwargs,msg", [
    ({"start_date": "bad", "end_date": "2026-11-28"}, "YYYY-MM-DD"),
    ({"start_date": "2026-11-29", "end_date": "2026-11-28"}, "on or before"),
    ({"start_date": "2026-11-01", "end_date": "2026-11-28", "dimensions": ["bogus"]}, "Unsupported dimension"),
    ({"start_date": "2026-11-01", "end_date": "2026-11-28", "row_limit": 0}, "between 1 and 25000"),
    ({"start_date": "2026-11-01", "end_date": "2026-11-28", "row_limit": 30000}, "between 1 and 25000"),
])
def test_query_validation_rejects_bad_inputs(gsc_world, kwargs, msg):
    with pytest.raises(gsc_ops.GscOpsError) as exc:
        gsc_ops.query_search_analytics(ACCOUNT_A, SITE, **kwargs)
    assert msg in str(exc.value)


def test_list_sitemaps_and_inspect_url(gsc_world, gsc_provider):
    gsc_provider.on("GET", "sc-domain%3Adatatalks.club/sitemaps", {
        "sitemap": [{"path": "https://datatalks.club/sitemap.xml", "type": "sitemap", "isPending": False}],
    })
    sm = gsc_ops.list_sitemaps(ACCOUNT_A, SITE)
    assert sm["count"] == 1
    assert sm["sitemaps"][0]["path"] == "https://datatalks.club/sitemap.xml"

    gsc_provider.on("POST", "urlInspection/index:inspect", {
        "inspectionResult": {
            "indexStatusResult": {"verdict": "PASS", "coverageState": "Submitted and indexed"},
        },
    })
    insp = gsc_ops.inspect_url(ACCOUNT_A, SITE, "https://datatalks.club/")
    assert insp["inspection_result"]["indexStatusResult"]["verdict"] == "PASS"
    assert gsc_provider.calls[1]["payload"] == {
        "inspectionUrl": "https://datatalks.club/",
        "siteUrl": SITE,
    }


def test_scope_hint_on_403(gsc_world, gsc_provider):
    gsc_provider.on("GET", "/webmasters/v3/sites", "insufficient authentication scopes", status=403)
    with pytest.raises(gsc_ops.GscOpsError) as exc:
        gsc_ops.list_sites(ACCOUNT_A)
    assert exc.value.status == 403
    assert "webmasters.readonly" in str(exc.value)


def test_gsc_routes_gate_and_dispatch(monkeypatch, gsc_world, gsc_provider):
    monkeypatch.setattr(gsc_api, "require_operator", lambda event, action: ("op-sub", None))
    audited = []
    monkeypatch.setattr(gsc_api, "audit", type("A", (), {
        "emit": staticmethod(lambda *a, **k: audited.append((a, k))),
    })())

    gsc_provider.on("POST", "sc-domain%3Adatatalks.club/searchAnalytics/query", {"rows": []})
    resp = gsc_api.route_gsc({
        "body": json.dumps({
            "account": ACCOUNT_A,
            "site_url": SITE,
            "start_date": "2026-11-01",
            "end_date": "2026-11-28",
            "dimensions": ["query"],
            "row_limit": 10,
        }),
    }, "POST", "/api/agent/gsc/query")
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["site_url"] == SITE
    assert audited[-1][0][1] == "gsc.query"

    # Write methods/unknown paths are rejected with 404
    not_found = gsc_api.route_gsc({}, "DELETE", "/api/agent/gsc/sitemaps")
    assert not_found["statusCode"] == 404


def test_gsc_cli_query_sitemaps_inspect(monkeypatch, capsys):
    from dapier_cli import main as cli_main

    calls = []

    def fake_call(api_url, method, path, body=None, debug=False):
        calls.append((method, path, body))
        if path == "/api/agent/gsc/query":
            return {"site_url": SITE, "dimensions": ["query", "page"], "count": 1,
                    "rows": [{"keys": ["mlops", "/mlops"], "clicks": 10, "impressions": 100, "ctr": 0.1, "position": 3.0}]}
        if path.startswith("/api/agent/gsc/sitemaps"):
            return {"site_url": SITE, "count": 1, "sitemaps": [{"path": "https://datatalks.club/sitemap.xml"}]}
        if path == "/api/agent/gsc/inspect":
            return {"site_url": SITE, "inspection_url": "https://datatalks.club/",
                    "inspection_result": {"indexStatusResult": {"verdict": "PASS"}}}
        return {}

    monkeypatch.setattr("dapier_cli.api.call", fake_call)

    rc = cli_main.main([
        "gsc", "query", "--account", ACCOUNT_A, "--site", SITE,
        "--start-date", "2026-11-01", "--end-date", "2026-11-28",
        "--dims", "query,page", "--limit", "50", "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1
    assert calls[0][2]["dimensions"] == ["query", "page"]
    assert calls[0][2]["row_limit"] == 50

    rc = cli_main.main([
        "gsc", "sitemaps", "list", "--account", ACCOUNT_A, "--site", SITE, "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sitemaps"][0]["path"] == "https://datatalks.club/sitemap.xml"

    rc = cli_main.main([
        "gsc", "inspect", "https://datatalks.club/", "--account", ACCOUNT_A, "--site", SITE, "--json",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["inspection_result"]["indexStatusResult"]["verdict"] == "PASS"


def test_submit_sitemap_puts_then_reads_back(gsc_world, gsc_provider):
    feed = "https://datatalks.club/sitemap.xml"
    encoded = "sitemaps/https%3A%2F%2Fdatatalks.club%2Fsitemap.xml"
    gsc_provider.on("PUT", encoded, {})
    gsc_provider.on("GET", encoded, {"path": feed, "isPending": True, "isSitemapsIndex": True})
    result = gsc_ops.submit_sitemap(ACCOUNT_A, SITE, feed)
    assert [c["method"] for c in gsc_provider.calls] == ["PUT", "GET"]
    assert "sc-domain%3Adatatalks.club/" + encoded in gsc_provider.calls[0]["url"]
    assert gsc_provider.calls[0]["payload"] is None
    assert result["submitted"] is True and result["feedpath"] == feed
    assert result["sitemap"]["isSitemapsIndex"] is True


@pytest.mark.parametrize("feed", ["", "sitemap.xml", "/sitemap.xml"])
def test_submit_sitemap_rejects_non_url(gsc_world, gsc_provider, feed):
    with pytest.raises(gsc_ops.GscOpsError) as exc:
        gsc_ops.submit_sitemap(ACCOUNT_A, SITE, feed)
    assert exc.value.status == 400
    assert gsc_provider.calls == []


def test_submit_sitemap_scope_hint_names_write_scope(gsc_world, gsc_provider):
    gsc_provider.on("PUT", "/sitemaps/", "insufficient authentication scopes", status=403)
    with pytest.raises(gsc_ops.GscOpsError) as exc:
        gsc_ops.submit_sitemap(ACCOUNT_A, SITE, "https://datatalks.club/sitemap.xml")
    assert exc.value.status == 403
    assert "(webmasters)" in str(exc.value)


def test_submit_sitemap_route_is_operator_gated_and_audited(monkeypatch, gsc_world, gsc_provider):
    gates = []
    monkeypatch.setattr(gsc_api, "require_operator",
                        lambda event, action: gates.append(action) or ("op-sub", None))
    audited = []
    monkeypatch.setattr(gsc_api, "audit", type("A", (), {
        "emit": staticmethod(lambda *a, **k: audited.append((a, k))),
    })())
    gsc_provider.on("PUT", "/sitemaps/", {})
    gsc_provider.on("GET", "/sitemaps/", {"path": "https://datatalks.club/sitemap.xml"})
    resp = gsc_api.route_gsc({"body": json.dumps({
        "account": ACCOUNT_A, "site_url": SITE, "feedpath": "https://datatalks.club/sitemap.xml",
    })}, "POST", "/api/agent/gsc/sitemaps/submit")
    assert resp["statusCode"] == 200
    assert gates == ["gsc.sitemaps.submit"]
    assert audited[-1][0][1] == "gsc.sitemaps.submit"
    # GET on the submit path is not a route.
    assert gsc_api.route_gsc({}, "GET", "/api/agent/gsc/sitemaps/submit")["statusCode"] == 404


def test_gsc_cli_sitemaps_submit(monkeypatch, capsys):
    from dapier_cli import main as cli_main

    calls = []

    def fake_call(api_url, method, path, body=None, debug=False):
        calls.append((method, path, body))
        return {"feedpath": body["feedpath"], "submitted": True,
                "sitemap": {"isPending": True, "lastSubmitted": "2026-12-12T10:00:00Z"}}

    monkeypatch.setattr("dapier_cli.api.call", fake_call)
    rc = cli_main.main([
        "gsc", "sitemaps", "submit", "--account", ACCOUNT_A, "--site", SITE,
        "--sitemap", "https://datatalks.club/sitemap.xml", "--json",
    ])
    assert rc == 0
    assert calls == [("POST", "/api/agent/gsc/sitemaps/submit", {
        "account": ACCOUNT_A, "site_url": SITE, "feedpath": "https://datatalks.club/sitemap.xml"})]
    assert json.loads(capsys.readouterr().out)["submitted"] is True

    rc = cli_main.main([
        "gsc", "sitemaps", "submit", "--account", ACCOUNT_A, "--site", SITE,
        "--sitemap", "https://datatalks.club/sitemap.xml", "--preview",
    ])
    assert rc == 0
    assert len(calls) == 1
