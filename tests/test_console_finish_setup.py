"""Finish setup leads where setup actually finishes, per connection kind.

A Zoom webhook connection (provider zoom, no scopes) stays 'ready' until Zoom
validates its callback URL; OAuth consent cannot finish it. Its row used to
render the OAuth start link, so Finish setup went nowhere useful.
"""

import json
from pathlib import Path

import pytest
from py_mini_racer import MiniRacer

from src.dapier.api.admin import dispatch
from src.dapier.connections import oauth_flow
from src.dapier.connections import records
from src.dapier.connections.records import public_view

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "src/web/js/views/connections.js").read_text()

ZOOM_WEBHOOK = {"connection_id": "zoom-aisl", "provider": "zoom", "status": "ready",
                "display_name": "Zoom (AISL recordings)"}
ZOOM_API = {"connection_id": "zoom-api", "provider": "zoom", "status": "ready",
            "scopes": ["user:read:user"]}
GOOGLE = {"connection_id": "google", "provider": "google", "status": "ready",
          "scopes": ["https://www.googleapis.com/auth/drive.readonly"]}
DROPBOX = {"connection_id": "dropbox", "provider": "dropbox", "status": "expired",
           "scopes": ["files.content.read"]}
SLACK = {"connection_id": "slack", "provider": "slack", "status": "revoked"}


def _row(connection):
    """Render one register row through the console's real accountRow."""
    with MiniRacer() as js:
        js.eval('''
            const escapeHtml = value => String(value);
    const whenMenusClosed = (root, paint) => paint();
            const formatTimestamp = () => '';
            const statusLine = (value, labels = {}) => labels[value] || value;
            const state = {data: {}};
        ''')
        js.eval(JS[JS.index('const CONNECT_SERVICES'):JS.index('/* Server-paged accounts register')])
        start = JS.index('function usageRefs(')
        js.eval(JS[start:JS.index("$('#connection-search')", start)])
        return js.eval(f'accountRow({json.dumps(connection)}, "x")')


def test_public_view_says_whether_setup_uses_oauth_consent():
    assert public_view(ZOOM_WEBHOOK)["oauth_consent"] is False
    # Slack connects through OAuth user-scope consent now; the paste path
    # stays only for legacy bot tokens.
    assert public_view(SLACK)["oauth_consent"] is True
    assert public_view(ZOOM_API)["oauth_consent"] is True
    assert public_view(GOOGLE)["oauth_consent"] is True


def test_zoom_webhook_finish_setup_opens_manage_not_oauth():
    for connection in (ZOOM_WEBHOOK, public_view(ZOOM_WEBHOOK)):
        markup = _row(connection)
        assert "connection-finish" in markup
        assert "Finish setup" in markup
        assert "/api/admin/oauth/" not in markup
        assert "connection-oauth" not in markup


def test_oauth_connections_still_finish_or_reconnect_through_consent():
    for connection, label in ((ZOOM_API, "Authorize Zoom"), (GOOGLE, "Finish setup"), (DROPBOX, "Reconnect"),
                              (SLACK, "Reconnect")):
        # The console renders the API's public view, which always says
        # whether the connection goes through OAuth consent.
        markup = _row(public_view(connection))
        variant = "primary" if connection["provider"] == "zoom" else "secondary"
        assert f'class="dk-button dk-button--{variant} dk-button--sm connection-oauth"' in markup
        assert label in markup
        assert f"/api/admin/oauth/{connection['connection_id']}/start" in markup
        assert "connection-finish" not in markup


def test_token_connections_get_no_consent_button():
    plugin_token = {"connection_id": "dataops", "provider": "dataops", "status": "revoked",
                    "oauth_consent": False}
    telegram = {"connection_id": "telegram-bot", "provider": "telegram", "status": "revoked"}
    for connection in (telegram, public_view(telegram), plugin_token):
        markup = _row(connection)
        assert "connection-oauth" not in markup
        assert "connection-finish" not in markup


def test_zoom_row_has_one_status_and_same_tab_primary_authorize():
    markup = _row(public_view({**ZOOM_API, "expected_account_id": "host@example.invalid"}))
    assert "host@example.invalid" in markup
    assert "Not authorized" in markup
    assert "Not signed in" not in markup and "Not set up" not in markup
    assert "connection-remove" not in markup and "has-remove" not in markup
    assert 'class="dk-button dk-button--primary dk-button--sm connection-oauth"' in markup
    assert 'href="/api/admin/oauth/zoom-api/start?return=connections"' in markup
    assert 'target="_blank"' not in markup
    assert markup.index("Authorize Zoom") < markup.index(">Manage</button>")
    assert 'target="_blank"' in _row(public_view(GOOGLE))


def test_finish_setup_click_focuses_the_zoom_callback_url():
    assert "$$('.connection-finish').forEach" in JS
    with MiniRacer() as js:
        js.eval('''
            const calls = [];
            const nodes = {
              '#edit-zoom-setup': {hidden: false, scrollIntoView(opts) { calls.push('scroll'); }},
              '#edit-zoom-url': {focus() { calls.push('focus'); }},
            };
            const $ = id => nodes[id];
            const window = {getSelection: () => ({selectAllChildren() { calls.push('select'); }})};
            function openEditConnection(id) { calls.push('manage:' + id); }
        ''')
        start = JS.index('function openZoomWebhookSetup(')
        js.eval(JS[start:JS.index('function bindOAuthLinks(')])
        js.eval('openZoomWebhookSetup("zoom-aisl")')
        assert json.loads(js.eval('JSON.stringify(calls)')) == [
            "manage:zoom-aisl", "scroll", "focus", "select"]


def test_oauth_start_rejects_zoom_webhook(monkeypatch):
    monkeypatch.setattr(oauth_flow, "_connection", lambda connection_id: dict(ZOOM_WEBHOOK))
    event = {"requestContext": {"http": {"method": "GET", "path": "/api/admin/oauth/zoom-aisl/start"}},
             "headers": {"host": "dapier.example.test"}, "cookies": []}

    response = oauth_flow.oauth_start(event, "zoom-aisl")

    assert response["statusCode"] == 400
    assert "validates the connection's callback URL" in response["body"]
    assert records.uses_oauth_consent(ZOOM_API)


def test_zoom_console_start_reports_client_configuration_on_connections(monkeypatch):
    monkeypatch.setattr(oauth_flow, "_connection", lambda _id: ZOOM_API)
    monkeypatch.setenv("OAUTH_CALLBACK_URL", "https://dapier.example.test/oauth/callback")

    def missing_client(_provider):
        raise oauth_flow.oauth_clients.ClientConfigError("Configure the OAuth client")

    monkeypatch.setattr(oauth_flow.oauth_clients, "get", missing_client)
    response = oauth_flow.oauth_start({"queryStringParameters": {"return": "connections"}}, "zoom-api")
    assert response["statusCode"] == 302
    assert response["headers"]["location"] == "/connections?oauth=client_configuration&connection=zoom-api"
    assert not response.get("cookies")

    response = oauth_flow.oauth_start({}, "zoom-api")
    assert response["statusCode"] == 503
    assert json.loads(response["body"]) == {"error": "Configure the OAuth client"}


def test_expired_console_session_signs_in_then_resumes_same_connection(monkeypatch):
    monkeypatch.setattr(dispatch.session, "authenticated", lambda _event: False)
    start = "/api/admin/oauth/zoom-api/start"
    response = dispatch._pre_routes({"queryStringParameters": {"return": "connections"}}, "GET", start)
    assert response["statusCode"] == 302
    assert response["headers"]["location"] == (
        "/auth/login?next=%2Fapi%2Fadmin%2Foauth%2Fzoom-api%2Fstart%3Freturn%3Dconnections")
    assert dispatch._pre_routes({}, "GET", start)["statusCode"] == 401


def test_zoom_error_retry_before_connection_list_loads():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright
    from tests.test_console_boot import _chromium, console_server

    with console_server() as origin, sync_playwright() as playwright:
        browser = _chromium(playwright)
        try:
            page = browser.new_page()
            page.add_init_script("window.open = () => { throw Error('Popup unavailable'); };")
            page.route("**/api/admin/oauth/zoom-api/start?return=connections", lambda route: route.fulfill(
                content_type="text/html", body="<h1>Zoom consent fixture</h1>"))
            page.goto(origin + "/connections?oauth=invalid_permissions&connection=zoom-api")
            expect(page.locator("#oauth-result")).to_contain_text("Requested permissions could not be loaded")
            page.get_by_role("button", name="Retry setup").click()
            expect(page.get_by_role("heading", name="Zoom consent fixture")).to_be_visible()
            assert len(page.context.pages) == 1
        finally:
            browser.close()


def test_zoom_missing_permissions_keep_the_account_visible_on_mobile():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright
    from tests.test_console_boot import _chromium, console_server

    connection = public_view({
        **ZOOM_API, "status": "connected", "account_title": "Example Host",
        "scopes": ["user:read:user", "meeting:write:meeting"],
        "granted_scopes": ["user:read:user"],
    })
    with console_server() as origin, sync_playwright() as playwright:
        browser = _chromium(playwright)
        try:
            page = browser.new_page(viewport={"width": 360, "height": 800})
            page.route("**/api/admin/connections?**", lambda route: route.fulfill(json={"connections": [connection]}))
            page.goto(origin + "/connections")
            panel = page.locator('.service-panel[data-service="zoom-api"]')
            name = panel.get_by_role("button", name="Example Host")
            expect(name).to_be_visible()
            expect(panel).to_contain_text("Missing permissions: meeting:write:meeting")
            expect(panel.get_by_role("link", name="Reconnect Zoom")).to_be_visible()
            assert name.bounding_box()["width"] > 0
            assert panel.evaluate("(element) => element.scrollWidth <= element.clientWidth")
        finally:
            browser.close()
