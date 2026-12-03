"""Keyword Planner is reachable from a connected Google Ads account."""

import json

import pytest

from tests.test_console_boot import _chromium, console_server
import tests.test_console_boot as console_boot


def test_keyword_planner_from_paged_connections(monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright

    original_payload = console_boot._api_payload
    connection = {
        "connection_id": "ads-alexey",
        "provider": "google",
        "status": "connected",
        "verified_account_id": "researcher@example.org",
        "scopes": ["https://www.googleapis.com/auth/adwords"],
    }

    def payload(path):
        if path == "/api/admin/connections":
            return {"connections": [connection]}
        return original_payload(path)

    monkeypatch.setattr(console_boot, "_api_payload", payload)
    ideas = {
        "results": [{"text": "data pipeline", "keywordIdeaMetrics": {"avgMonthlySearches": "420"}}],
        "nextPageToken": "next-page",
    }

    with console_server() as origin, sync_playwright() as playwright:
        browser = _chromium(playwright)
        try:
            page = browser.new_page()
            page.route("**/api/admin/google-ads/customers?**",
                       lambda route: route.fulfill(json={"resourceNames": ["customers/1234567890"]}))
            page.route("**/api/admin/google-ads/ideas", lambda route: route.fulfill(json=ideas))
            page.goto(origin + "/connections")
            panel = page.locator('.service-panel[data-service="google-ads"]')
            panel.get_by_role("button", name="Manage").click()
            page.get_by_role("button", name="Google tools").click()
            dialog = page.get_by_role("dialog", name="Google tools")
            expect(dialog.get_by_label("Service")).to_have_value("google-ads")
            fetch = dialog.get_by_role("button", name="Fetch")

            with page.expect_request("**/api/admin/google-ads/customers?**") as request:
                fetch.click()
            assert request.value.url.endswith("?account=ads-alexey")
            expect(dialog.locator("[data-result]")).to_contain_text("customers/1234567890")

            dialog.get_by_label("Operation").select_option(label="Generate keyword ideas")
            params = {"customer_id": "1234567890", "keywords": ["data pipeline"], "language": "1000"}
            dialog.get_by_label("Parameters (JSON)").fill(json.dumps(params))
            with page.expect_request("**/api/admin/google-ads/ideas") as request:
                fetch.click()
            assert request.value.method == "POST"
            assert request.value.post_data_json == {**params, "account": "ads-alexey"}
            expect(dialog.locator("[data-result]")).to_contain_text('"avgMonthlySearches": "420"')
            with page.expect_download() as download:
                dialog.get_by_role("button", name="Download JSON").click()
            assert download.value.suggested_filename == "google-ads-ideas.json"
            assert json.loads(download.value.path().read_text(encoding="utf-8")) == ideas
        finally:
            browser.close()
