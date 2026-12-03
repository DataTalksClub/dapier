"""Adding a connection starts from the service group it lands in: every
register panel carries its own + button, and services with no group yet are
listed below the groups. No page-level Add connection button or picker that
appends content at the bottom of the page."""
import json
import re
from pathlib import Path

from py_mini_racer import MiniRacer

ROOT = Path(__file__).resolve().parents[1] / "src" / "web"
INDEX = (ROOT / "index.html").read_text()
JS = (ROOT / "js" / "views" / "connections.js").read_text()
CSS = (ROOT / "app.css").read_text()

STUBS = '''
    const nodes = {};
    const $ = id => nodes[id] ||= {innerHTML: '', textContent: '', hidden: false, value: '',
        dataset: {}, setAttribute() {}, addEventListener() {}};
    const $$ = () => [];
    const state = {data: {oauth_clients: []}};
    const escapeHtml = value => String(value);
    const whenMenusClosed = (root, paint) => paint();
    const formatTimestamp = () => '';
    const statusLine = value => value;
    const serviceMark = value => `<i>${value}</i>`;
    const document = {body: {dataset: {}}};
    const connectionsLoadMoreButton = () => ({});
    const bindOAuthLinks = () => {};
    const connectionsPage = {connections: null};
    function allKnownConnections() { return []; }
'''


def _service_ids():
    block = re.search(r"const CONNECT_SERVICES = \{(.*?)\n\};", JS, re.S)
    assert block
    return re.findall(r"^  '?([a-z-]+)'?: \{", block.group(1), re.M)


def _render(connections):
    with MiniRacer() as js:
        js.eval(STUBS)
        js.eval(JS[JS.index('const CONNECT_SERVICES'):JS.index('/* Server-paged accounts register')])
        js.eval(JS[JS.index('/* Services with no register group yet'):JS.index('function allKnownConnections() {')])
        js.eval(JS[JS.index('function reusableGoogleConnections('):JS.index('async function connectService(')])
        js.eval(JS[JS.index('function renderConnections('):JS.index('function bindOAuthLinks(')])
        js.eval(f'renderConnections({json.dumps(connections)});')
        return {key: json.loads(js.eval(f'JSON.stringify(nodes["{key}"])'))
                for key in ('#connection-register', '#connect-grid', '#connect-services',
                            '#connect-services-title')}


def _offered(markup):
    return re.findall(r'connect-button" data-service="([a-z-]+)"', markup)


def test_no_page_level_add_button_or_picker():
    section = INDEX.split('data-page="connections"')[1].split('data-page="credentials"')[0]
    assert 'id="add-connection"' not in INDEX
    assert 'connect-picker' not in INDEX + JS + CSS
    assert 'connect-dialog' not in INDEX + JS + CSS
    assert 'id="connection-empty"' not in INDEX
    # The not-yet-connected list sits right below the register groups.
    assert section.index('id="connection-register"') < section.index('id="connect-services"')
    assert 'id="connect-grid"' in section


def test_empty_register_is_just_the_service_list():
    nodes = _render([])
    assert nodes['#connect-services']['hidden'] is False
    assert nodes['#connect-services-title']['textContent'] == 'Connect a service'
    assert _offered(nodes['#connect-grid']['innerHTML']) == _service_ids()
    assert nodes['#connection-register']['innerHTML'] == ''


def test_every_group_gets_its_own_add_button():
    connections = [
        {"connection_id": "g1", "provider": "google", "status": "connected",
         "account_title": "a@example.com",
         "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"]},
        {"connection_id": "s1", "provider": "slack", "status": "connected", "account_title": "Team"},
        {"connection_id": "z1", "provider": "zoom", "status": "ready", "scopes": []},
        {"connection_id": "z2", "provider": "zoom", "status": "connected",
         "account_title": "z@example.com", "scopes": ["user:read:user"]},
    ]
    nodes = _render(connections)
    register = nodes['#connection-register']['innerHTML']
    panels = dict(re.findall(r'<section class="data-panel service-panel" data-service="([a-z-]+)">(.*?)</section>',
                             register, re.S))
    assert set(panels) == {'gmail', 'slack', 'zoom-webhooks', 'zoom-api'}
    assert _offered(panels['gmail']) == ['gmail']
    assert 'aria-label="Add Gmail account"' in panels['gmail']
    assert _offered(panels['slack']) == ['slack']
    # The webhook group's + runs the webhook (secret token) setup.
    assert _offered(panels['zoom-webhooks']) == ['zoom']
    assert 'aria-label="Add Zoom webhook"' in panels['zoom-webhooks']
    # The Zoom API group's + adds an OAuth account (consent popup).
    assert _offered(panels['zoom-api']) == ['zoom-api']
    assert 'aria-label="Add Zoom API account"' in panels['zoom-api']
    assert '<span>Add account</span>' in panels['zoom-api']
    # Services with a group drop out of the list; the rest stay connectable.
    listed = _offered(nodes['#connect-grid']['innerHTML'])
    assert not {'gmail', 'slack', 'zoom', 'zoom-api'} & set(listed)
    assert set(listed) | {'gmail', 'slack', 'zoom', 'zoom-api'} == set(_service_ids())
    assert nodes['#connect-services-title']['textContent'] == 'Connect another service'


def test_add_buttons_start_the_service_flow_in_place():
    assert "await connectService(button.dataset.service);" in JS
    render = JS[JS.index('function renderConnections('):JS.index('function bindOAuthLinks(')]
    assert 'bindConnectButtons();' in render
    assert 'scrollIntoView' not in JS[JS.index('/* Services with no register group yet'):
                                      JS.index('function allKnownConnections() {')]


def test_shared_sign_in_shows_once_with_compact_references():
    """A Google grant covering Gmail and Drive is one full row (under its
    first service); Drive lists it as a compact reference, not a repeat.
    Same-sign-in copy lives in the Details popover on both rows."""
    connections = [{"connection_id": "g1", "provider": "google", "status": "connected",
                    "account_title": "a@example.com",
                    "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly",
                                       "https://www.googleapis.com/auth/drive.readonly"]}]
    register = _render(connections)['#connection-register']['innerHTML']
    rows = re.findall(r'<li class="([^"]*\bservice-account\b[^"]*)"', register)
    assert len(rows) == 2
    assert sum("service-ref" in row.split() for row in rows) == 1
    assert 'Same sign-in as Gmail' in register
    assert 'Same sign-in also covers Drive' in register
    assert 'class="service-share"' not in register
    assert 'class="service-ref-note"' not in register
    assert register.count('class="connection-details-toggle"') == 2
    assert register.count('class="connection-details-pop" popover') == 2
    assert register.count('>Manage</button>') == 2


def test_compact_reference_carries_the_next_action():
    """A shared sign-in needing reconnection shows Reconnect in every panel
    it appears in, not only on its full row under another service. Manage
    stays on every row beside it."""
    connections = [{"connection_id": "g1", "provider": "google", "status": "expired",
                    "account_title": "a@example.com", "oauth_consent": True,
                    "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly",
                                       "https://www.googleapis.com/auth/drive.readonly"]}]
    register = _render(connections)['#connection-register']['innerHTML']
    assert register.count('connection-oauth') == 2
    assert register.count('>Manage</button>') == 2


def test_details_popover_matches_agents_gmail_card():
    """Connections Details uses the same anchored popover chrome as Agents."""
    ui = (ROOT / "js" / "ui.js").read_text()
    assert ".row-menu, .agent-details-pop, .connection-details-pop" in ui
    pop = CSS[CSS.index(".agent-details-pop, .connection-details-pop"):]
    pop = pop[:pop.index("}")]
    assert "position: fixed" in pop
    assert "max-width: min(22rem, calc(100vw - 24px))" in pop
    assert "var(--dk-shadow-overlay)" in pop


def test_phone_layout_keeps_add_buttons_tappable():
    assert 'width: var(--dk-size-touch); height: var(--dk-size-touch);' in CSS[CSS.index('  .service-add { display: inline-grid;'):]
    # Labelled buttons carry no icon; the + appears only icon-only on phones.
    assert '.service-add svg { display: none; }' in CSS
    assert 'PLUS_ICON' not in JS[JS.index('function renderConnectList('):JS.index('function bindConnectButtons(')]
    assert '.connect-card { grid-template-columns: minmax(0, 1fr) auto;' in CSS


def test_unfinished_sign_in_offers_remove_beside_finish_setup():
    """An abandoned Google/YouTube consent keeps Remove on its row (Manage →
    Delete's path), to the left of Finish setup, with Manage still present."""
    connections = [{"connection_id": "yt1", "provider": "youtube", "status": "ready",
                    "oauth_consent": True, "account_title": None,
                    "services": [{"id": "youtube", "label": "YouTube"}]}]
    register = _render(connections)['#connection-register']['innerHTML']
    assert 'has-remove' in register
    actions = register[register.index('service-account-actions'):]
    assert 'connection-remove' in actions
    assert actions.index('connection-remove') < actions.index('Finish setup')
    assert actions.index('Finish setup') < actions.index('>Manage</button>')


def test_zoom_api_is_listed_until_one_exists_and_starts_oauth():
    """With only a Zoom webhook, Zoom API stays under Connect another
    service; its button runs the OAuth popup flow, not the token dialog."""
    nodes = _render([{"connection_id": "z1", "provider": "zoom", "status": "ready", "scopes": []}])
    grid = nodes['#connect-grid']['innerHTML']
    assert 'zoom-api' in _offered(grid) and 'zoom' not in _offered(grid)
    card = grid[grid.index('Zoom API'):]
    assert '>Connect</button>' in card[:card.index('</li>')]
    with MiniRacer() as js:
        js.eval(STUBS)
        js.eval(JS[JS.index('const CONNECT_SERVICES'):JS.index('/* Server-paged accounts register')])
        js.eval('''
            const calls = [];
            function openTokenDialog(provider) { calls.push('token:' + provider); }
            function openReuseDialog() { calls.push('reuse'); }
            function startNewOAuthConnection(meta) { calls.push('oauth:' + meta.kind); }
        ''')
        js.eval(JS[JS.index('function reusableGoogleConnections('):JS.index('function openReuseDialog(')])
        js.eval('connectService("zoom-api"); connectService("zoom");')
        assert json.loads(js.eval('JSON.stringify(calls)')) == ['oauth:api', 'token:zoom']


def test_new_zoom_api_connection_names_its_kind_and_leaves_scopes_to_the_api():
    start = JS[JS.index('async function startNewOAuthConnection('):JS.index('function watchOAuthPopup(')]
    assert "...(meta.kind ? { kind: meta.kind } : {})" in start
    assert "...(meta.scopes.length ? { scopes: meta.scopes } : {})" in start
    assert "oauthStartHref(id, sameTab)" in start


def test_zoom_group_counts_connections_without_repeating_the_row_state():
    connections = [
        {"connection_id": "zoom-api", "provider": "zoom", "status": "connected",
         "account_title": "Example Host", "scopes": ["user:read:user"], "oauth_consent": True},
        {"connection_id": "zoom-next", "provider": "zoom", "status": "ready",
         "expected_account_id": "host@example.invalid", "scopes": ["user:read:user"],
         "oauth_consent": True},
    ]
    register = _render(connections)['#connection-register']['innerHTML']
    assert '<p class="sub">2 connections</p>' in register
    assert 'needs attention' not in register and 'not signed in' not in register
    assert 'Example Host' in register and 'host@example.invalid' in register
