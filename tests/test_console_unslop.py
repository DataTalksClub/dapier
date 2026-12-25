"""Console UI rules (docs/design-contract.md): one dialog at a time, whole
rows open their one destination, one skeleton, nothing shifts on load."""
import json
import re
from pathlib import Path

import tests.test_console_boot as console_boot
from tests.test_console_dialog_loading import browser_page  # noqa: F401 (fixture)

WEB = Path(__file__).resolve().parents[1] / "src" / "web"
OPEN = "() => [...document.querySelectorAll('dialog[open]:not(.dk-loading)')].map((d) => d.id)"


def _json(page, pattern, body):
    page.route(pattern, lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(body)))


def _wait_open(page, *ids):
    page.wait_for_function(f"(ids) => JSON.stringify(({OPEN})()) === JSON.stringify(ids)", arg=list(ids))


def test_dialogs_open_through_the_helpers():
    """showModal() stacks; the two tool dialogs open after Manage has closed."""
    allowed = {"ui.js", "google-tools.js", "dropbox-tools.js"}
    for path in (WEB / "js").rglob("*.js"):
        source = path.read_text()
        if path.name not in allowed:
            assert ".showModal()" not in source, path.name
        assert not re.search(r"(?<![\w.])(window\.)?confirm\(", source), path.name


def test_a_second_dialog_replaces_the_first_and_returns_to_it(browser_page):  # noqa: F811
    from playwright.sync_api import expect

    page, origin, _ = browser_page
    _json(page, "**/api/admin/triggers/inbox/in-1", {"event": {"inbox_id": "in-1", "data": {"poll": "feed", "title": "Item one"}}})
    page.goto(origin + "/workflows?tab=polls")
    page.locator(".poll-open").first.click()
    _wait_open(page, "poll-detail-dialog")
    page.locator('#poll-detail-dialog .activity-row[data-inbox="in-1"]').click()
    _wait_open(page, "poll-item-dialog")
    page.locator("#poll-item-replay").click()
    _wait_open(page, "poll-replay-confirm-dialog")
    page.keyboard.press("Escape")
    _wait_open(page, "poll-item-dialog")
    expect(page.locator("#poll-item-replay")).to_be_focused()
    page.keyboard.press("Escape")
    _wait_open(page, "poll-detail-dialog")
    page.keyboard.press("Escape")
    _wait_open(page)


def test_going_back_to_a_dialog_behind_does_not_loop(browser_page):  # noqa: F811
    page, origin, _ = browser_page
    page.goto(origin + "/")
    page.locator("#app").wait_for(state="visible")
    page.evaluate("""async () => {
        const { showDialog, $ } = await import('/assets/js/ui.js');
        showDialog($('#poll-detail-dialog')); showDialog($('#poll-item-dialog')); showDialog($('#poll-detail-dialog'));
    }""")
    _wait_open(page, "poll-detail-dialog")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    assert page.evaluate(OPEN) == []


def test_the_whole_row_opens_and_controls_keep_their_clicks(browser_page):  # noqa: F811
    page, origin, _ = browser_page
    page.goto(origin + "/workflows?tab=polls")
    row = page.locator("#poll-table .source-row").first
    row.wait_for()
    box = row.bounding_box()
    page.mouse.click(box["x"] + box["width"] - 12, box["y"] + box["height"] - 6)
    _wait_open(page, "poll-detail-dialog")
    page.keyboard.press("Escape")
    page.goto(origin + "/workflows")
    page.locator(".workflow-list-row .workflow-select").first.check()
    assert "/workflows/" not in page.url
    page.locator(".workflow-list-row td").nth(2).click()
    page.wait_for_url("**/workflows/wf-one")


def test_home_waits_behind_one_skeleton_then_shows_once(browser_page):  # noqa: F811
    from playwright.sync_api import expect

    page, origin, _ = browser_page
    held = []
    page.route("**/api/admin/errors/**", lambda route: held.append(route))
    # The hold gives up after 2.5 s; keep that timer out of a slow machine's way.
    page.add_init_script("const real = window.setTimeout; window.setTimeout = (f, ms, ...a) => real(f, ms === 2500 ? 60000 : ms, ...a);")
    page.goto(origin + "/")
    skeleton = page.locator('.view[data-page="overview"] > .list-skeleton')
    expect(skeleton).to_be_visible()
    expect(page.locator("#home-workflows-title")).to_be_hidden()
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(20)
    held[0].fulfill(status=200, content_type="application/json", body=json.dumps(console_boot._api_payload("/api/admin/errors")))
    expect(skeleton).to_be_hidden()
    expect(page.locator("#home-workflows-title")).to_be_visible()


def test_new_poll_fits_its_dialog_and_shows_only_the_fields_of_its_source(browser_page):  # noqa: F811
    from playwright.sync_api import expect

    page, origin, _ = browser_page
    page.goto(origin + "/workflows?tab=polls")
    page.get_by_role("button", name="New poll").click()
    _wait_open(page, "poll-dialog")
    body = page.locator("#poll-dialog .dialog-body")
    assert body.evaluate("(e) => e.scrollWidth <= e.clientWidth")
    expect(page.locator("#poll-url-field")).to_be_visible()
    page.locator('#poll-form [name="source"]').select_option("slack.messages")
    expect(page.locator("#poll-url-field")).to_be_hidden()
    expect(page.locator("#poll-options-example")).to_have_text('{"channel_id": "C…"}')
    assert body.evaluate("(e) => e.scrollWidth <= e.clientWidth")
