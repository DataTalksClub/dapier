/* Connections view: a register of services, each with its own add button,
   and a list of services not connected yet. */
import { state } from '../state.js';
import { $, $$, notice, serviceMark, whenMenusClosed, openWhenReady } from '../ui.js';
import { api } from '../api.js';
import { escapeHtml, formatTimestamp, statusLine } from '../format.js';
import { refresh } from './overview.js';
import { openGoogleTools } from './google-tools.js';
import { openDropboxTools } from './dropbox-tools.js';

/* Keep ids, labels, providers, connectionId, and default scopes in lockstep
   with src/dapier/connections/services.py — tests/test_connection_services.py
   pins the pair. Google products share one OAuth provider; the picker still
   offers each product on its own. */
const CONNECT_SERVICES = {
  llm: { label: 'LLM', blurb: 'Verified language model access with Anthropic OIDC or a stored API key.', provider: 'llm', connectionId: 'llm', scopes: [] },
  gmail: {
    label: 'Gmail',
    blurb: 'Read mail, send, and mark handled mail read or labeled.',
    provider: 'google',
    connectionId: 'gmail',
    scopes: ['https://www.googleapis.com/auth/gmail.readonly', 'https://www.googleapis.com/auth/gmail.send', 'https://www.googleapis.com/auth/gmail.modify', 'https://www.googleapis.com/auth/userinfo.email'],
  },
  calendar: {
    label: 'Google Calendar',
    blurb: 'Calendar listings, event triggers, and owned-event edits.',
    provider: 'google',
    connectionId: 'google-calendar',
    scopes: ['https://www.googleapis.com/auth/calendar.freebusy', 'https://www.googleapis.com/auth/calendar.events.owned', 'https://www.googleapis.com/auth/calendar.readonly', 'https://www.googleapis.com/auth/userinfo.email'],
  },
  drive: {
    label: 'Google Drive',
    blurb: 'Find, read, and watch files in Drive.',
    provider: 'google',
    connectionId: 'google-drive',
    scopes: ['https://www.googleapis.com/auth/drive.readonly', 'https://www.googleapis.com/auth/userinfo.email'],
  },
  docs: {
    label: 'Google Docs',
    blurb: 'Read and edit Google Docs the account can access.',
    provider: 'google',
    connectionId: 'google-docs',
    scopes: ['https://www.googleapis.com/auth/documents', 'https://www.googleapis.com/auth/userinfo.email'],
  },
  sheets: {
    label: 'Google Sheets',
    blurb: 'Read and write spreadsheets, including row triggers.',
    provider: 'google',
    connectionId: 'google-sheets',
    scopes: ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/userinfo.email'],
  },
  gsc: {
    label: 'Google Search Console',
    blurb: 'Read-only search analytics, sitemaps, and URL inspection.',
    provider: 'google',
    connectionId: 'google-gsc',
    scopes: ['https://www.googleapis.com/auth/webmasters.readonly', 'https://www.googleapis.com/auth/userinfo.email'],
  },
  'google-ads': {
    label: 'Google Ads Keyword Planner',
    blurb: 'Find keyword ideas and read Google search volume estimates.',
    provider: 'google',
    connectionId: 'google-ads',
    scopes: ['https://www.googleapis.com/auth/adwords', 'https://www.googleapis.com/auth/userinfo.email'],
  },
  youtube: {
    label: 'YouTube',
    blurb: 'Published-video triggers and uploads for your channel.',
    provider: 'youtube',
    connectionId: 'youtube',
    scopes: ['https://www.googleapis.com/auth/youtube.readonly', 'https://www.googleapis.com/auth/youtube.upload'],
  },
  dropbox: {
    label: 'Dropbox',
    blurb: 'File watchers, uploads, and the invoice pipeline.',
    provider: 'dropbox',
    connectionId: 'dropbox',
    scopes: ['account_info.read', 'files.metadata.read', 'files.content.read', 'files.content.write'],
  },
  slack: {
    label: 'Slack',
    blurb: 'Connect a Slack account with OAuth user scopes for agent access (DM export, search). A legacy bot or user token can still be pasted from Manage. Workflow Slack actions can also use the shared Service credential.',
    provider: 'slack',
    connectionId: 'slack',
    scopes: ['im:history', 'im:write', 'users:read', 'search:read'],
  },
  telegram: {
    label: 'Telegram',
    blurb: 'Message triggers and bot posts — paste a bot token from @BotFather.',
    provider: 'telegram',
    connectionId: 'telegram-bot',
    scopes: [],
  },
  cmp: {
    label: 'Course Management Platform',
    blurb: 'Store a CMP API token for production course access.',
    provider: 'cmp',
    connectionId: 'cmp-production',
    scopes: [],
  },
  'zoom-api': {
    label: 'Zoom API',
    blurb: 'Find and manage meetings and recordings through Zoom\'s API.',
    provider: 'zoom',
    // An explicit kind: the API fills the default read scopes
    // (src/dapier/connections/zoom.py API_DEFAULT_SCOPES), so none ride here.
    kind: 'api',
    connectionId: 'zoom-api',
    scopes: [],
  },
  zoom: {
    label: 'Zoom Webhooks',
    blurb: 'Start workflows when a Zoom cloud recording video finishes processing.',
    provider: 'zoom',
    connectionId: 'zoom',
    scopes: [],
  },
};

const SERVICE_MARKERS = {
  gmail: ['/auth/gmail.'],
  calendar: ['/auth/calendar'],
  drive: ['/auth/drive'],
  docs: ['/auth/documents'],
  sheets: ['/auth/spreadsheets'],
  gsc: ['/auth/webmasters'],
  'google-ads': ['/auth/adwords'],
  youtube: ['/auth/youtube', 'youtube.force-ssl', 'yt-analytics'],
};

/* Register groups follow the catalog; the Zoom webhook service's group is
   zoom-webhooks, so it sits right after Zoom API. */
const SERVICE_ORDER = Object.keys(CONNECT_SERVICES).map((id) => (id === 'zoom' ? 'zoom-webhooks' : id));
const GOOGLE_FAMILY = new Set(['gmail', 'calendar', 'drive', 'docs', 'sheets', 'gsc', 'google-ads']);

/* Plugin services (DataOps) name themselves through the API's services
   list; their raw id is never the heading. */
const PLUGIN_SERVICE_LABELS = { dataops: 'DataOps' };

function serviceLabel(serviceId) {
  return CONNECT_SERVICES[serviceId]?.label || PLUGIN_SERVICE_LABELS[serviceId]
    || (serviceId === 'google' ? 'Google' : String(serviceId).charAt(0).toUpperCase() + String(serviceId).slice(1));
}

function oauthClientProvider(meta) {
  return (meta.provider === 'google' || meta.provider === 'youtube') ? 'google' : meta.provider;
}

function scopesOf(connection) {
  const granted = connection.granted_scopes || [];
  if (granted.length) return granted.map(String);
  return (connection.scopes || []).map(String);
}

function deriveServices(connection) {
  const provider = connection.provider || '';
  const scopes = scopesOf(connection);
  if (provider === 'zoom') return [{ id: 'zoom', label: scopes.length ? 'Zoom API' : 'Zoom Webhooks',
    description: scopes.length
      ? "Read and manage meetings and recordings through Zoom's API, within the permissions granted."
      : 'Receive Zoom event notifications, such as completed cloud recordings, to start workflows.' }];
  const found = [];
  const seen = new Set();
  for (const [id, meta] of Object.entries(CONNECT_SERVICES)) {
    if (['dropbox', 'slack', 'telegram', 'cmp', 'zoom'].includes(id)) {
      if (provider === meta.provider && !seen.has(id)) { found.push({ id, label: meta.label }); seen.add(id); }
      continue;
    }
    if (id === 'youtube' && provider === 'youtube' && !seen.has(id)) {
      found.push({ id, label: meta.label }); seen.add(id); continue;
    }
    if ((provider === 'google' || provider === 'youtube')
        && (SERVICE_MARKERS[id] || []).some((marker) => scopes.some((scope) => scope.includes(marker)))
        && !seen.has(id)) {
      found.push({ id, label: meta.label }); seen.add(id);
    }
  }
  if (found.length) return found;
  if (provider === 'google') return [{ id: 'google', label: 'Google' }];
  return [{ id: provider || 'unknown', label: serviceLabel(provider || 'unknown') }];
}

function servicesFor(connection) {
  const listed = connection.services;
  if (Array.isArray(listed) && listed.length) {
    return listed.map((entry) => (typeof entry === 'string'
      ? { id: entry, label: serviceLabel(entry) }
      : { ...entry, label: (entry.label && entry.label !== entry.id) ? entry.label : serviceLabel(entry.id) }));
  }
  return deriveServices(connection);
}

/* What each register group is for, shown behind the (?) next to its
   title. Zoom's two kinds carry their own text from the API's services. */
const SERVICE_HELP = {
  llm: 'Run AI workflow steps through a verified model connection. Anthropic OIDC uses workload identity; provider keys stay with the connection.',
  gmail: 'Read messages and send mail from the connected inbox. Email triggers and Gmail send actions use it.',
  calendar: 'List calendars and free/busy times, start workflows from events, and edit events this account owns.',
  drive: 'Find, read, and watch files in Google Drive, within the permissions granted.',
  docs: 'Read and edit the Google Docs this account can access.',
  sheets: 'Read and write the spreadsheets this account can access, including row triggers.',
  gsc: 'Read search analytics, sitemaps, and URL inspection results in Google Search Console.',
  'google-ads': 'Discover keyword ideas and read historical demand estimates by location and language.',
  youtube: 'Start workflows when the channel publishes a video, and read channel data within the permissions granted.',
  dropbox: "Watch folders, read files, and upload under the connection's root path.",
  slack: 'Agent access to a Slack workspace through OAuth user scopes (DM export, search); a legacy bot or user token can still be pasted from Manage. Workflow Slack actions can also use the shared Slack Service credential.',
  telegram: 'A Telegram bot: start workflows from the messages it receives and post messages from actions.',
  cmp: 'Manage access to a production CMP API token. Course data stays in CMP.',
  dataops: 'Forward events into DataOps (documents or leads) and read invoices with the invoice-reader credential. Set the API origin on this connection. Invoice parsing and bookkeeping stay in DataOps.',
  google: "A Google sign-in whose grant doesn't cover a specific product yet. Edit its scopes to choose what it is for.",
};

function helpTip(text) {
  if (!text) return '';
  const safe = escapeHtml(text);
  return `<button type="button" class="help-tip" aria-label="${safe}" data-tip="${safe}">?</button>`;
}

/* Adding an account starts from the group it lands in: each register
   panel carries its own + button, which runs that service's connect flow
   (token dialog, reuse dialog, or OAuth popup) in place. Zoom API adds an
   OAuth account; Zoom Webhooks runs the Secret Token setup. */
const GROUP_CONNECT_SERVICE = { 'zoom-webhooks': 'zoom' };

function groupConnectService(groupId) {
  if (groupId in GROUP_CONNECT_SERVICE) return GROUP_CONNECT_SERVICE[groupId];
  return CONNECT_SERVICES[groupId] ? groupId : null;
}

/* Zoom splits into two register groups by kind: OAuth API grants carry
   scopes, webhook connections carry none. */
function connectionGroupId(connection, service) {
  return service.id === 'zoom'
    ? (scopesOf(connection).length ? 'zoom-api' : 'zoom-webhooks') : service.id;
}

const PLUS_ICON = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>';

function groupAddButton(groupId) {
  const serviceId = groupConnectService(groupId);
  if (!serviceId) return '';
  const zoom = serviceId === 'zoom';
  const label = zoom ? 'Add Zoom webhook' : `Add ${CONNECT_SERVICES[serviceId].label} account`;
  return `<button class="dk-button dk-button--secondary dk-button--sm service-add connect-button" data-service="${serviceId}" type="button" aria-label="${escapeHtml(label)}" title="${escapeHtml(label)}">${PLUS_ICON}<span>${zoom ? 'Add webhook' : 'Add account'}</span></button>`;
}

function connectionHasService(connection, serviceId) {
  return servicesFor(connection).some((service) => service.id === serviceId);
}

/* Verified identity (email, channel, workspace). Connections have no
   separate display name: account + service is the name. Unverified grants
   have no identity. */
function accountIdentity(connection) {
  return connection.account_title || connection.verified_account_id || '';
}

/* People name a connection by its account, never by the internal
   connection_id (which is an opaque key since one Google sign-in backs
   several services). A grant that never finished consent has no account
   yet, so it is named by what it was meant to cover. */
function accountLabel(connection) {
  if (connection.provider === 'zoom' && !scopesOf(connection).length) {
    return 'Zoom webhook';
  }
  const account = accountIdentity(connection);
  if (!account && connection.provider === 'zoom') {
    const expected = String(connection.expected_account_id || '');
    return expected.includes('@') ? expected : 'Zoom account';
  }
  if (!account) return `Unfinished ${productList(connection) || connection.provider} setup`;
  return actsAsLabel(connection) ? `${account} · ${actsAsLabel(connection)}` : account;
}

/* Who the credential acts as inside the account, when one account holds
   several connections — a Slack app and a person's token in one workspace
   ("Au-Tomator (App)", "Alexey Grigorev (User)"). The API computes it. */
function actsAsLabel(connection) {
  return connection.account_identity?.label || '';
}

function productList(connection) {
  return servicesFor(connection).map((service) => service.label.replace(/^Google /, '')).join(', ');
}

/* Slack and Telegram paste a credential. Zoom meetings are OAuth (Reconnect
   starts consent); the webhook secret is a Manage field, not the reconnect path.
   Slack adds accounts through OAuth; pasting stays for the legacy bot token. */
const TOKEN_PROVIDERS = ['slack', 'telegram', 'cmp', 'zoom', 'llm'];
/* A Zoom API service or connection is OAuth; only the webhook kind pastes
   its secret like the token providers. */
const metaPastesToken = (meta) => meta.provider !== 'slack'
  && TOKEN_PROVIDERS.includes(meta.provider) && meta.kind !== 'api';
const isZoomWebhook = (connection) => connection.provider === 'zoom' && !(connection.scopes || []).length;
const pastesToken = (connection) => TOKEN_PROVIDERS.includes(connection.provider)
  && (connection.provider !== 'zoom' || isZoomWebhook(connection));
/* The API says whether a connection finishes/renews through OAuth consent
   (oauth_consent): pasted-token providers — plugins add their own — and
   Zoom webhook connections never do. */
const usesOAuthConsent = (connection) => connection.oauth_consent === true;
const usesZoomOAuth = (connection) => connection.provider === 'zoom' && usesOAuthConsent(connection);

function oauthStartHref(connectionId, sameTab) {
  const start = `/api/admin/oauth/${encodeURIComponent(connectionId)}/start`;
  return sameTab ? `${start}?return=connections` : start;
}
/* Google, YouTube, and Zoom API grants verify an account (email, channel,
   Zoom user) during consent; one without a verified identity never
   finished signing in. Token and no-auth providers have no identity to
   verify. */
const verifiesIdentity = (connection) => ['google', 'youtube'].includes(connection.provider)
  || (connection.provider === 'zoom' && !isZoomWebhook(connection));

const TOKEN_PROVIDER_META = {
  llm: { heading: 'New LLM connection', blurb: 'Authentication and the selected model are tested before saving.', label: 'API key', placeholder: '', connectionId: 'llm' },
  slack: {
    heading: 'New Slack connection',
    blurb: 'Paste a bot (xoxb-…) or user (xoxp-…) token from your Slack app settings. This creates an account for agent access; the shared Slack Service credential for workflow actions is configured separately under Credentials. To listen for messages, open Manage afterwards and wire up event subscriptions.',
    label: 'Slack token',
    placeholder: 'xoxb-… or xoxp-…',
  },
  telegram: {
    heading: 'New Telegram connection',
    blurb: 'Paste a bot token from @BotFather (the digits:secret string). It is verified against Telegram and stored as the connection\'s secret; bots drive Telegram triggers and sendMessage actions.',
    label: 'Bot token',
    placeholder: '123456:ABC-DEF…',
  },
  cmp: {
    heading: 'New CMP connection',
    blurb: 'Paste a CMP API token. Verification checks production course-list access; CMP does not expose the token owner identity.',
    label: 'CMP API token',
    placeholder: 'CMP API token',
    connectionId: 'cmp-production',
  },
  zoom: {
    heading: 'New Zoom recording connection',
    blurb: 'Create a Zoom Webhook Only app, then paste its Secret Token. After creating this connection, copy its callback URL into the Zoom event subscription and select recording.completed.',
    label: 'Webhook Secret Token',
    placeholder: 'Secret Token from Zoom Marketplace',
    connectionId: 'zoom',
  },
};

/* Each connection is individually connected, awaiting consent, expiring
   soon, or expired (needs refreshing) — say so in plain words, not raw
   DynamoDB values. */
const CONNECTION_STATUS_LABELS = {
  ready: 'Not set up',
  expired: 'Needs reconnect',
  revoked: 'Revoked',
  expiring: 'Expiring soon',
};

/* Tokens inside this horizon still work, but the daily digest will email
   them — keep in lockstep with DAPIER_CONNECTION_DIGEST_HOURS
   (src/dapier/connection_digest.py). The register shows them on the row
   (status + Reconnect); there is no send-now email button. */
const EXPIRY_HORIZON_HOURS = 48;

const tokenExpiringSoon = (connection) => {
  if (connection.auto_refresh || connection.health === 'expired' || !connection.token_expires_at) return false;
  const when = Date.parse(connection.token_expires_at);
  return !Number.isNaN(when) && when <= Date.now() + EXPIRY_HORIZON_HOURS * 3600 * 1000;
};

/* A stored token can expire (or be about to) while the record still reads
   'connected' — the API flags a lapse via health; the horizon flags the
   ones that still work. Treat both as needing attention everywhere the
   list aggregates, not just in the row rendering. */
/* A scope Google grants implicitly through a broader one it did grant. */
const SCOPE_COVERED_BY = {
  'gmail.readonly': ['gmail.modify', 'mail.google.com'],
  'gmail.labels': ['gmail.modify', 'mail.google.com'],
  'gmail.modify': ['mail.google.com'],
  'drive.readonly': ['drive'],
  'drive.file': ['drive'],
  'calendar.readonly': ['calendar'],
  'calendar.events': ['calendar'],
};
const shortScope = (scope) => String(scope).replace(/^https:\/\/www\.googleapis\.com\/auth\//, '').replace(/^https:\/\//, '');

/* Requested permissions the provider did not grant. Only OAuth accounts that
   recorded a grant are judged; a connected row must not read healthy while
   it lacks a scope its workflows need. */
const missingScopes = (connection) => {
  if (connection.status !== 'connected' || !usesOAuthConsent(connection)) return [];
  const granted = new Set((connection.granted_scopes || []).map(shortScope));
  if (!granted.size) return [];
  return (connection.scopes || []).map(shortScope).filter((scope) =>
    !granted.has(scope) && !(SCOPE_COVERED_BY[scope] || []).some((wider) => granted.has(wider)));
};

const effectiveStatus = (connection) => {
  if (connection.health === 'expired' && connection.status === 'connected') return 'expired';
  if (missingScopes(connection).length) return 'missing_scopes';
  if (connection.status === 'connected' && tokenExpiringSoon(connection)) return 'expiring';
  return connection.status;
};
const needsAttention = (connection) =>
  ['ready', 'expired', 'revoked', 'expiring', 'missing_scopes'].includes(effectiveStatus(connection));

/* The status pill; a row missing permissions names them. */
const connectionStatusHtml = (connection) => {
  const missing = missingScopes(connection);
  const labels = usesZoomOAuth(connection)
    ? { ...CONNECTION_STATUS_LABELS, ready: 'Not authorized' }
    : { ...CONNECTION_STATUS_LABELS };
  if (missing.length) labels.missing_scopes = `Missing permissions: ${missing.join(', ')}`;
  return statusLine(effectiveStatus(connection), labels);
};

/* Server-paged accounts register: the overview snapshot clips at its scan
   limit, so once this page is open the view fetches /api/admin/connections
   (the paged list the API owns) and Load more appends the next page through
   the paging token — the same pattern as the runs view. Until the fetch
   lands, the register shows the snapshot (state.data.connections); the
   snapshot keeps feeding the header widgets either way. */
const connectionsPage = { connections: null, nextToken: null, seq: 0 };

function resetConnectionsPage() {
  connectionsPage.connections = null;
  connectionsPage.nextToken = null;
  connectionsPage.seq += 1;
}

async function fetchConnectionsPage({ append = false } = {}) {
  const seq = ++connectionsPage.seq;
  const params = new URLSearchParams({ limit: '50' });
  if (append && connectionsPage.nextToken) params.set('next', connectionsPage.nextToken);
  try {
    const data = await api(`/api/admin/connections?${params}`);
    if (seq !== connectionsPage.seq) return; // a newer fetch superseded this one
    const fresh = data.connections || [];
    connectionsPage.nextToken = (data.paging || {}).next || null;
    connectionsPage.connections = append && connectionsPage.connections
      ? [...connectionsPage.connections, ...fresh] : fresh;
  } catch (error) {
    if (seq === connectionsPage.seq && !append) {
      resetConnectionsPage(); // fall back to the snapshot until the next render
    }
    notice(error.message, true);
    return;
  }
  renderConnections(connectionsPage.connections || []);
}

/* Created lazily beside the table (index.html has no static button for it —
   only this view needs Load more). */
function connectionsLoadMoreButton() {
  const existing = $('#connections-load-more');
  if (existing) return existing;
  const button = document.createElement('button');
  button.id = 'connections-load-more';
  button.className = 'dk-button dk-button--secondary dk-button--sm';
  button.type = 'button';
  button.textContent = 'Load more';
  /* Load more sits in a footer band under the groups. */
  const footer = document.createElement('div');
  footer.className = 'dk-table-footer connections-footer';
  footer.id = 'connections-footer';
  footer.hidden = true;
  footer.append(button);
  $('#connection-register')?.after(footer);
  Object.defineProperty(button, 'hidden', { get: () => footer.hidden, set: (value) => { footer.hidden = value; } });
  button.addEventListener('click', () => fetchConnectionsPage({ append: true }));
  return button;
}

/* A snapshot refresh re-renders from the overview scan (clipped at 50);
   reset the server-paged table first so the next render refetches it all. */
async function refreshConnections() {
  resetConnectionsPage();
  await refresh();
}

const OAUTH_RESULTS = {
  access_denied: ['Access was not approved', 'Retry setup and approve the requested permissions.'],
  session_expired: ['Setup link expired', 'Start connection setup again from this page. Consent links can only be used once.'],
  wrong_operator: ['Different operator account', 'Sign in with the account that started setup, then try again.'],
  incomplete: ['Setup could not finish', 'The connection or authorization code was missing. Retry setup.'],
  missing_connection: ['Connection no longer available', 'Refresh the connection list before starting again.'],
  consent_unavailable: ['This connection uses a different setup', 'Open Manage to see how to finish setup.'],
  callback_configuration: ['Dapier authorization is unavailable', 'Dapier’s OAuth callback URL needs to be configured before this connection can authorize.'],
  invalid_permissions: ['Requested permissions could not be loaded', 'Check the scopes under Manage, then retry.'],
  client_configuration: ['OAuth client needs attention', 'Check this provider’s client ID and secret in Credentials, then retry.'],
  exchange_failed: ['Provider authorization failed', 'The authorization code may have expired. Retry setup.'],
  missing_scopes: ['Permissions were not granted', 'Retry setup and approve every requested permission.'],
  verification_failed: ['Account could not be verified', 'Retry setup. If it happens again, check the provider account and OAuth client.'],
  wrong_account: ['Wrong provider account', 'Choose the account already linked to this connection, or add a separate connection for the other account.'],
};

export function showOAuthResult(code, connectionId) {
  const banner = $('#oauth-result');
  if (code === 'connected') {
    banner.hidden = true;
    notice('Connection ready');
    return;
  }
  const [title, message] = OAUTH_RESULTS[code] || ['Setup could not finish', 'Return to Connections and try setup again.'];
  $('#oauth-result-title').textContent = title;
  $('#oauth-result-message').textContent = message;
  const validId = typeof connectionId === 'string' && /^[a-z0-9_-]+$/.test(connectionId);
  const canRetry = validId && !['client_configuration', 'missing_connection', 'consent_unavailable'].includes(code);
  $('#oauth-retry').hidden = !canRetry;
  $('#oauth-retry').dataset.connection = canRetry ? connectionId : '';
  $('#oauth-credentials').hidden = code !== 'client_configuration';
  banner.hidden = false;
}

function openOAuthWindow(url, connectionId) {
  const popup = window.open(url, '_blank', 'width=680,height=760');
  if (!popup) {
    notice('Allow pop-ups to connect this account, then try again.', true);
    return;
  }
  popup.focus();
  watchOAuthPopup(popup, connectionId);
}

$('#oauth-retry').addEventListener('click', (event) => {
  const connectionId = event.currentTarget.dataset.connection;
  if (!connectionId) return;
  const connection = findConnection(connectionId);
  if (!connection || usesZoomOAuth(connection)) {
    notice(connection ? 'Opening Zoom authorization…' : 'Opening authorization…');
    window.location.assign(oauthStartHref(connectionId, true));
  } else {
    openOAuthWindow(oauthStartHref(connectionId, false), connectionId);
  }
});
$('#oauth-dismiss').addEventListener('click', () => { $('#oauth-result').hidden = true; });

/* Services with no register group yet are listed below the groups, one
   compact row each, so connecting a new service never opens or appends
   anything elsewhere on the page. With no connections at all this list is
   the whole page. */
function renderConnectList(connections) {
  const grouped = new Set(connections.flatMap((connection) =>
    servicesFor(connection).map((service) => connectionGroupId(connection, service))));
  const missing = Object.entries(CONNECT_SERVICES)
    .filter(([serviceId]) => !grouped.has(serviceId === 'zoom' ? 'zoom-webhooks' : serviceId));
  $('#connect-services').hidden = missing.length === 0;
  $('#connect-services-title').textContent = connections.length ? 'Connect another service' : 'Connect a service';
  $('#connect-grid').innerHTML = missing.map(([serviceId, meta]) => {
    const clientProvider = oauthClientProvider(meta);
    const oauthClient = ((state.data || {}).oauth_clients || []).find((item) => item.provider === clientProvider);
    const needsClient = !metaPastesToken(meta) && oauthClient && !oauthClient.configured;
    const reusable = reusableGoogleConnections(serviceId, connections);
    const addLabel = serviceId === 'zoom' ? 'Add Zoom app'
      : reusable.length ? 'Add to an account' : 'Connect';
    return `<li class="connect-card">
      <span class="connect-title">${serviceMark(meta.provider === 'zoom' ? 'zoom' : serviceId)}<span class="connect-name">${meta.label}</span></span>
      <span class="connect-blurb">${meta.blurb}${needsClient ? ` <span class="connect-pending">Set up the ${escapeHtml(clientProvider)} OAuth client in <a href="/credentials">App setup</a> first.</span>` : ''}</span>
      <button class="dk-button dk-button--secondary dk-button--sm connect-button" data-service="${serviceId}" type="button" aria-label="${escapeHtml(`${addLabel} — ${meta.label}`)}">${addLabel}</button>
    </li>`;
  }).join('');
}

function bindConnectButtons() {
  $$('.connect-button').forEach((button) => button.addEventListener('click', async () => {
    if (button.disabled) return;
    button.disabled = true;
    try { await connectService(button.dataset.service); }
    finally { button.disabled = false; }
  }));
}

function allKnownConnections() {
  if (connectionsPage.connections) return connectionsPage.connections;
  return (state.data || {}).connections || [];
}

function findConnection(connectionId) {
  const matches = (item) => item.connection_id === connectionId;
  return allKnownConnections().find(matches) || state.data?.connections?.find(matches);
}

/* New connections must not clobber existing records, so derive the first
   free "<base>", "<base>-2", … ID. */
function nextConnectionId(base) {
  const taken = new Set(allKnownConnections().map((connection) => connection.connection_id));
  if (!taken.has(base)) return { id: base, suffix: 0 };
  let suffix = 2;
  while (taken.has(`${base}-${suffix}`)) suffix += 1;
  return { id: `${base}-${suffix}`, suffix };
}

function reusableGoogleConnections(serviceId, connections) {
  if (!GOOGLE_FAMILY.has(serviceId)) return [];
  const list = connections || allKnownConnections();
  return list.filter((connection) =>
    connection.provider === 'google'
    && connection.status === 'connected'
    && !connectionHasService(connection, serviceId));
}

async function connectService(serviceId) {
  const meta = CONNECT_SERVICES[serviceId];
  if (!meta) return;
  if (metaPastesToken(meta)) return openTokenDialog(meta.provider);
  const reuse = reusableGoogleConnections(serviceId);
  if (reuse.length) return openReuseDialog(serviceId, reuse);
  return startNewOAuthConnection(meta);
}

function openReuseDialog(serviceId, candidates) {
  const meta = CONNECT_SERVICES[serviceId];
  const dialog = $('#reuse-connection-dialog');
  $('#reuse-connection-title').textContent = `Add ${meta.label}`;
  $('#reuse-connection-blurb').textContent =
    `Use an existing Google account to add ${meta.label} to that grant. You'll approve the extra permissions. The same credential then covers every service on that account.`;
  $('#reuse-connection-list').innerHTML = candidates.map((connection) => {
    const identity = accountLabel(connection);
    const already = productList(connection);
    return `<button class="reuse-account" type="button" data-connection="${escapeHtml(connection.connection_id)}">
      <span class="cell-name">${escapeHtml(identity)}</span>
      <span class="cell-sub">${escapeHtml(already ? `Already has ${already} · ${connection.connection_id}` : connection.connection_id)}</span>
    </button>`;
  }).join('');
  $$('.reuse-account', dialog).forEach((button) => button.addEventListener('click', async () => {
    const connection = candidates.find((item) => item.connection_id === button.dataset.connection);
    dialog.close();
    if (connection) await addServiceToConnection(serviceId, connection);
  }));
  $('#reuse-connection-new').onclick = () => {
    dialog.close();
    void startNewOAuthConnection(meta);
  };
  dialog.showModal();
}

async function addServiceToConnection(serviceId, connection) {
  const meta = CONNECT_SERVICES[serviceId];
  const scopes = [...new Set([
    ...(connection.granted_scopes || []),
    ...(connection.scopes || []),
    ...(meta.scopes || []),
  ])];
  const popup = window.open('', '_blank', 'width=680,height=760');
  if (!popup) return notice('Allow pop-ups to add this service, then try again.', true);
  popup.document.title = `Add ${meta.label}`;
  if (popup.document.body) popup.document.body.textContent = 'Preparing extra permissions…';
  const stopWatching = watchOAuthPopup(popup, connection.connection_id);
  try {
    const body = {
      connection_id: connection.connection_id,
      provider: connection.provider,
      scopes,
    };
    if (connection.expected_account_id) body.expected_account_id = connection.expected_account_id;
    await api('/api/admin/connections', { method: 'PUT', body: JSON.stringify(body) });
    const startUrl = `/api/admin/oauth/${encodeURIComponent(connection.connection_id)}/start`;
    if (!popup.closed) {
      popup.location.assign(startUrl);
      popup.focus();
    } else {
      notice('Scopes saved. Reconnect from the account row to finish.');
    }
    await refreshConnections();
  } catch (error) {
    stopWatching();
    if (!popup.closed) popup.close();
    notice(error.message, true);
  }
}

async function startNewOAuthConnection(meta) {
  // Other providers still use their consent window. Zoom continues in this tab.
  const sameTab = meta.provider === 'zoom';
  const popup = sameTab ? null : window.open('', '_blank', 'width=680,height=760');
  if (!sameTab && !popup) return notice('Allow pop-ups to add this connection, then try again.', true);
  if (popup) {
    popup.document.title = `Connect ${meta.label}`;
    if (popup.document.body) popup.document.body.textContent = 'Preparing connection…';
  } else {
    notice('Preparing Zoom authorization…');
  }
  let stopWatching = () => {};
  try {
    // Provision the new record with the service's standard scopes, then
    // bounce straight to the consent screen. Once consent verifies the
    // account, the verified identity (the account email) names it — that is
    // what tells same-provider accounts apart, not a "Google Calendar 2"
    // counter. No connection_id
    // either: the API mints an opaque internal key, and people address the
    // connection as "<service> <account>" from then on.
    const created = await api('/api/admin/connections', {
      method: 'PUT',
      body: JSON.stringify({
        provider: meta.provider,
        ...(meta.kind ? { kind: meta.kind } : {}),
        ...(meta.scopes.length ? { scopes: meta.scopes } : {}),
      }),
    });
    const id = created.connection_id;
    const startUrl = oauthStartHref(id, sameTab);
    if (sameTab) {
      window.location.assign(startUrl);
      return;
    }
    stopWatching = watchOAuthPopup(popup, id);
    if (!popup.closed) {
      popup.location.assign(startUrl);
      popup.focus();
    } else {
      notice('Connection created. Use Finish setup on the account to complete consent.');
    }
    await refreshConnections();
  } catch (error) {
    stopWatching();
    if (popup && !popup.closed) popup.close();
    notice(error.message, true);
  }
}

function watchOAuthPopup(popup, connectionId) {
  const timer = setInterval(async () => {
    if (popup.closed) {
      clearInterval(timer);
      await refreshConnections();
      const connection = ((state.data || {}).connections || []).find((item) => item.connection_id === connectionId);
      if (connection?.status === 'connected') notice('Consent window closed. Current connection status refreshed.');
      else showOAuthResult('incomplete', connectionId);
      return;
    }
    try {
      // The callback redirects to /connections?oauth=... after consent.
      const params = new URLSearchParams(popup.location.search);
      const result = params.get('oauth');
      if (popup.location.pathname === '/connections' && result) {
        clearInterval(timer);
        popup.close();
        await refreshConnections();
        showOAuthResult(result, params.get('connection') || connectionId);
      }
    } catch (_) {
      // The provider's consent page is on another origin until it redirects.
    }
  }, 500);
  return () => clearInterval(timer);
}

function renderLLMFields(form, config) {
  form.querySelector('[data-llm-fields]')?.remove();
  if (config === null) return;
  const fields = document.createElement('div');
  fields.dataset.llmFields = '1';
  fields.style.display = 'grid';
  fields.style.gap = '12px';
  const input = (key, label, value = '', secret = false) => `<label>${label}<input name="llm_${key}" type="${secret ? 'password' : 'text'}" autocomplete="${secret ? 'new-password' : 'off'}" value="${escapeHtml(value)}"></label>`;
  fields.innerHTML = `<label>Authentication<select name="llm_auth_type"><option value="anthropic_oidc">Anthropic OIDC</option><option value="api_key">API key</option></select></label>`
    + input('base_url', 'API base URL', config.base_url || 'https://api.anthropic.com/v1')
    + input('model', 'Default model', config.model || 'claude-sonnet-5-5')
    + '<div data-llm-oidc>'
    + input('federation_rule_id', 'Federation rule ID', config.federation_rule_id || '')
    + input('organization_id', 'Organization ID', config.organization_id || '')
    + input('service_account_id', 'Service account ID', config.service_account_id || '')
    + input('workspace_id', 'Workspace ID', config.workspace_id || '') + '</div>'
    + '<div data-llm-key>' + input('api_key', 'API key (leave blank to keep a stored key)', '', true) + '</div>';
  const anchor = form.querySelector('#connection-token-label, #edit-token-field');
  anchor.after(fields);
  const oidcFields = fields.querySelector('[data-llm-oidc]');
  for (const label of oidcFields.querySelectorAll('label')) label.style.marginBottom = '12px';
  const select = fields.querySelector('select');
  select.value = config.auth_type || 'anthropic_oidc';
  const toggle = () => {
    fields.querySelector('[data-llm-oidc]').hidden = select.value !== 'anthropic_oidc';
    fields.querySelector('[data-llm-key]').hidden = select.value !== 'api_key';
  };
  select.addEventListener('change', toggle);
  toggle();
}

function readLLMFields(form) {
  const value = (key) => form.querySelector(`[name="llm_${key}"]`)?.value.trim() || '';
  const config = { auth_type: value('auth_type'), base_url: value('base_url'), model: value('model') };
  if (config.auth_type === 'anthropic_oidc') {
    for (const key of ['federation_rule_id', 'organization_id', 'service_account_id', 'workspace_id']) config[key] = value(key);
  } else if (value('api_key')) config.api_key = value('api_key');
  return config;
}

function openTokenDialog(provider) {
  const meta = TOKEN_PROVIDER_META[provider] || TOKEN_PROVIDER_META.slack;
  const form = $('#connection-form');
  form.dataset.provider = provider;
  form.reset();
  $('#connection-heading').textContent = meta.heading;
  $('#connection-blurb').textContent = meta.blurb;
  $('#connection-token-label').firstChild.textContent = meta.label;
  form.token.placeholder = meta.placeholder;
  $('#connection-token-label').hidden = provider === 'llm';
  form.token.required = provider !== 'llm';
  renderLLMFields(form, provider === 'llm' ? {} : null);
  $('#connection-error').textContent = '';
  $('#connection-dialog').showModal();
  if (provider === 'llm') form.querySelector('[name=llm_auth_type]').focus();
  else form.token.focus();
}

/* Google scopes read better without their shared URL prefix; Save puts it
   back, so the API still receives the full identifiers. */
const GOOGLE_SCOPE_PREFIX = 'https://www.googleapis.com/auth/';
const BARE_GOOGLE_SCOPES = new Set(['openid', 'email', 'profile']);
const usesGoogleScopes = (provider) => provider === 'google' || provider === 'youtube';

function scopesForEditing(connection) {
  return (connection.scopes || []).map((scope) => (usesGoogleScopes(connection.provider) && scope.startsWith(GOOGLE_SCOPE_PREFIX)
    ? scope.slice(GOOGLE_SCOPE_PREFIX.length) : scope)).join('\n');
}

function scopesFromEditing(text, provider) {
  return text.split(/\s+/).filter(Boolean).map((scope) => (usesGoogleScopes(provider)
    && !scope.includes(':') && !BARE_GOOGLE_SCOPES.has(scope) ? `${GOOGLE_SCOPE_PREFIX}${scope}` : scope));
}

/* Manage reads top to bottom: who the connection is (head), what it covers
   and where it is used (summary), the everyday actions, provider setup,
   rarely-touched settings behind Advanced, and destructive actions last.
   Save stays disabled until something editable changes. */
export function openEditConnection(connectionId, serviceId = '') {
  const connection = findConnection(connectionId);
  if (!connection) return;
  const provider = connection.provider;
  const tokenProvider = pastesToken(connection);
  const zoomWebhook = isZoomWebhook(connection);
  const form = $('#edit-connection-form');
  form.reset();
  form.dataset.connectionId = connection.connection_id;
  if (serviceId) form.dataset.service = serviceId;
  else delete form.dataset.service;
  form.dataset.provider = provider;
  form.dataset.kind = provider === 'zoom' ? (zoomWebhook ? 'webhook' : 'api') : '';
  form.dataset.pastesToken = tokenProvider ? '1' : '';
  $('#edit-connection-title').textContent = accountLabel(connection);
  $('#edit-connection-meta').innerHTML = connectionStatusHtml(connection);
  renderManageDetails(connection, usageRefs(connection));

  form.scopes.value = scopesForEditing(connection);
  $('#edit-scopes-field').hidden = tokenProvider;
  const scopeCount = (connection.scopes || []).length;
  $('#edit-advanced-count').textContent = tokenProvider ? ''
    : `· ${scopeCount} scope${scopeCount === 1 ? '' : 's'}`;
  form.token.value = '';
  $('#edit-token-field').hidden = !tokenProvider || provider === 'llm';
  if (provider === 'llm') renderLLMFields(form, connection.llm_config || {});
  else form.querySelector?.('[data-llm-fields]')?.remove();
  $('#edit-token-field').firstChild.textContent = zoomWebhook ? 'Replace webhook Secret Token' : 'Replace token';
  form.token.placeholder = zoomWebhook ? 'Secret Token from Zoom Marketplace' : 'xoxb-… or 123456:ABC-…';
  $('#edit-token-field .field-hint').textContent = zoomWebhook
    ? 'Leave blank to keep the stored secret. Replacing it requires Zoom to validate the callback again.'
    : 'Leave blank to keep the stored token — it is re-verified on save.';
  const cliRef = (connection.refs || [])[0];
  $('#edit-connection-cli').hidden = !cliRef;
  $('#edit-connection-cli').innerHTML = cliRef
    ? `From a script: fetch the token in-script for <code>${escapeHtml(cliRef)} --agent …</code> (see the google-data-pull skill)` : '';
  $('#edit-advanced').open = false;

  $('#edit-zoom-setup').hidden = !zoomWebhook;
  if (zoomWebhook) $('#edit-zoom-url').textContent = `${window.location.origin}/hooks/zoom/${encodeURIComponent(connectionId)}`;
  $('#edit-slack-setup').hidden = provider !== 'slack';
  if (provider === 'slack') {
    $('#edit-slack-url').textContent = `${window.location.origin}/hooks/slack/${encodeURIComponent(connectionId)}`;
    form.signing_secret.value = '';
  }
  $('#edit-youtube-setup').hidden = provider !== 'youtube';
  if (provider === 'youtube') {
    const callback = `${window.location.origin}/hooks/youtube`;
    $('#edit-youtube-url').textContent = callback;
    $('#edit-youtube-curl').textContent = [
      'curl -d hub.mode=subscribe -d hub.verify=async \\',
      `  -d hub.callback=${callback} \\`,
      `  -d 'hub.topic=https://www.youtube.com/xml/feeds/videos.xml?channel_id=CHANNEL_ID' \\`,
      '  -d hub.secret=<webhook secret> \\',
      '  https://pubsubhubbub.appspot.com/subscribe',
    ].join('\n');
  }
  $('#edit-dropbox-setup').hidden = provider !== 'dropbox';
  form.root_path.value = connection.root_path || '';
  $('#edit-root-path-field').hidden = provider !== 'dropbox';
  if (provider === 'dropbox') $('#edit-dropbox-url').textContent = `${window.location.origin}/hooks/dropbox`;
  $('#edit-dataops-setup').hidden = provider !== 'dataops';
  form.url.value = connection.url || '';

  const reconnect = $('#edit-connection-reconnect');
  reconnect.hidden = !usesOAuthConsent(connection) || connection.status === 'ready';
  reconnect.href = oauthStartHref(connectionId, usesZoomOAuth(connection));
  reconnect.target = usesZoomOAuth(connection) ? '_self' : '_blank';
  $('#edit-connection-access').hidden = zoomWebhook;
  $('#edit-connection-google-tools').hidden = provider !== 'google';
  $('#edit-connection-dropbox-tools').hidden = provider !== 'dropbox';
  const revocable = ['connected', 'expired'].includes(connection.status)
    || (zoomWebhook && connection.status === 'ready');
  $('#edit-revoke-row').hidden = !revocable;
  $('#edit-revoke-label').textContent = revokeLabel(zoomWebhook);
  $('#edit-connection-revoke').textContent = revokeLabel(zoomWebhook);
  $('#edit-revoke-hint').textContent = zoomWebhook
    ? 'Clears the stored secret, so Zoom deliveries are rejected until you set it again.'
    : 'Clears the stored tokens. Flows using it stop working until you reconnect.';
  $('#edit-connection-save').disabled = true;
  $('#edit-connection-error').textContent = '';
  $('#edit-connection-test-result').hidden = true;
  $('#edit-connection-dialog').showModal();
}

const revokeLabel = (zoomWebhook) => (zoomWebhook ? 'Disable webhook' : 'Revoke tokens');

/* Save wakes up once an editable field changes. */
$('#edit-connection-form').addEventListener('input', () => { $('#edit-connection-save').disabled = false; });

function renderConnections(connections) {
  whenMenusClosed($('.view[data-page="connections"]'), () => renderConnectionsNow(connections));
}

function renderConnectionsNow(connections) {
  /* Server-paged rows win once fetched; the argument (the overview snapshot)
     is the fallback that keeps the view usable before and without them. */
  const serverPaged = connectionsPage.connections !== null;
  if (serverPaged) connections = connectionsPage.connections;
  connections = connections || [];
  if (!serverPaged && document.body.dataset.view === 'connections') fetchConnectionsPage();
  connectionsLoadMoreButton().hidden = !(serverPaged && connectionsPage.nextToken);
  renderConnectList(connections);
  const connected = connections.filter((connection) => effectiveStatus(connection) === 'connected').length;
  const attention = connections.filter(needsAttention).length;
  $('#connection-summary').textContent = connections.length
    ? `${connected} connected${attention ? ` · ${attention} ${attention === 1 ? 'needs' : 'need'} attention` : ''}`
    : 'No accounts connected';
  $('#connection-register').hidden = connections.length === 0;
  const query = ($('#connection-search')?.value || '').trim().toLowerCase();
  const statusFilter = $('#connection-status-filter')?.value || 'all';
  const filtered = connections.filter((connection) => {
    if (statusFilter === 'connected' && effectiveStatus(connection) !== 'connected') return false;
    if (statusFilter === 'attention' && !needsAttention(connection)) return false;
    if (!query) return true;
    return [connection.connection_id, connection.provider,
      connection.account_title, connection.verified_account_id, connection.expected_account_id, actsAsLabel(connection),
      ...servicesFor(connection).flatMap((service) => [service.id, service.label]),
      ...(connection.used_in || []).map((entry) => entry.ref)].some((value) => String(value || '').toLowerCase().includes(query));
  });
  $('#connection-filter-empty').hidden = filtered.length > 0 || connections.length === 0;
  const withinGroup = (a, b) => {
    const name = (connection) => accountIdentity(connection) || connection.connection_id;
    return String(name(a)).localeCompare(String(name(b)));
  };
  /* One panel per service, each with its own add button. A Google grant
     covering Calendar and Drive is one account: its full row sits under its
     first service, and the other services list it as a compact reference.
     Same-sign-in and usage sit in a Details popover on every row. Grants
     that never finished consent have no verified identity and count as
     not signed in. */
  const groups = new Map();
  for (const connection of filtered) {
    for (const service of servicesFor(connection)) {
      const groupId = connectionGroupId(connection, service);
      groups.set(groupId, [...(groups.get(groupId) || []), connection]);
    }
  }
  const ordered = [];
  for (const id of SERVICE_ORDER) {
    if (groups.has(id)) ordered.push([id, groups.get(id)]);
  }
  for (const [id, group] of groups) {
    if (!SERVICE_ORDER.includes(id)) ordered.push([id, group]);
  }
  $('#connection-register').innerHTML = ordered.map(([serviceId, group]) => {
    const zoom = serviceId === 'zoom-api' || serviceId === 'zoom-webhooks';
    const service = zoom ? servicesFor(group[0]).find((entry) => entry.id === 'zoom') : null;
    const sorted = [...group].sort(withinGroup);
    const titles = sorted.map((connection) => rowTitle(connection));
    const rows = sorted.map((connection, index) => {
      const primary = connectionGroupId(connection, servicesFor(connection)[0]);
      if (primary !== serviceId) return accountRef(connection, primary, serviceId);
      const twin = titles.filter((title) => title === titles[index]).length > 1;
      return accountRow(connection, zoom ? 'zoom' : serviceId, { twin });
    }).join('');
    const unfinished = group.filter((connection) => !accountIdentity(connection)
      && verifiesIdentity(connection)).length;
    const needs = group.filter(needsAttention).length;
    const meta = [
      `${group.length} ${zoom ? 'connection' : 'account'}${group.length === 1 ? '' : 's'}`,
      serviceId !== 'zoom-api' && unfinished ? `${unfinished} not signed in` : '',
      serviceId !== 'zoom-api' && needs ? `${needs} ${needs === 1 ? 'needs' : 'need'} attention` : '',
    ].filter(Boolean).join(' · ');
    return `<section class="data-panel service-panel" data-service="${escapeHtml(serviceId)}">
      <div class="section-head"><h2 class="service-panel-title">${serviceMark(zoom ? 'zoom' : serviceId)}<span>${escapeHtml(service?.label || serviceLabel(serviceId))}</span>${helpTip(service?.description || SERVICE_HELP[serviceId])}</h2>
      <p class="sub">${escapeHtml(meta)}</p>${groupAddButton(serviceId)}</div>
      <ul class="service-accounts">${rows}</ul>
    </section>`;
  }).join('');
  $$('.connection-edit').forEach((button) => button.addEventListener('click', () =>
    openEditConnection(button.dataset.connection, button.closest('.service-panel')?.dataset.service)));
  $$('.connection-test').forEach((button) => button.addEventListener('click', () => {
    openEditConnection(button.dataset.connection);
    $('#edit-connection-test').click();
  }));
  $$('.connection-remove').forEach((button) => button.addEventListener('click', () => deleteConnection(button.dataset.connection)));
  $$('.connection-finish').forEach((button) => button.addEventListener('click', () => openZoomWebhookSetup(button.dataset.connection)));
  bindConnectButtons();
  bindOAuthLinks();
}

/* Which live workflows and hook triggers reference the connection — the
   API computes used_in (workflow definitions + hook bindings) so every
   surface, not just the console, agrees on what a connection is for and
   whether deleting it would break something. */
function usageRefs(connection) {
  return [...new Set((connection.used_in || []).map((entry) => String(entry.ref)))];
}

/* Rows carry only the count; Manage lists the flows by name. */
function usageLabel(connection) {
  const count = usageRefs(connection).length;
  if (!count) return 'Not used by any flow';
  return `Used in ${count} flow${count === 1 ? '' : 's'}`;
}

function rowTitle(connection) {
  const identity = accountIdentity(connection);
  const unfinished = !identity && verifiesIdentity(connection);
  if (connection.provider === 'zoom') return accountLabel(connection);
  return identity || (unfinished ? 'Not signed in' : accountLabel(connection));
}

function detailsId(connection, serviceId) {
  const slug = (value) => String(value || '').replace(/[^a-zA-Z0-9_-]/g, '-');
  return `conn-details-${slug(connection.connection_id)}-${slug(serviceId)}`;
}

/* Sign-in sharing, usage, and the rare twin/expiry notes. Same card on
   full rows and compact references so every account looks alike. */
function detailsFields(connection, { serviceId, primaryGroup, twin = false } = {}) {
  const status = effectiveStatus(connection);
  const identity = accountIdentity(connection);
  const unfinished = !identity && verifiesIdentity(connection);
  const rows = [];
  if (primaryGroup) {
    rows.push(['Sign-in', `Same sign-in as ${serviceLabel(primaryGroup).replace(/^Google /, '')}`]);
  } else {
    const others = servicesFor(connection).filter((service) => service.id !== serviceId)
      .map((service) => service.label.replace(/^Google /, ''));
    if (others.length) rows.push(['Sign-in', `Same sign-in also covers ${others.join(', ')}`]);
  }
  const usage = unfinished && connection.provider !== 'zoom'
    ? 'Sign-in was never finished' : usageLabel(connection);
  rows.push(['Used in', usage]);
  const expires = formatTimestamp(connection.token_expires_at);
  if (!connection.auto_refresh && expires && status !== 'expired') {
    rows.push(['Expires', expires]);
  }
  const acts = actsAsLabel(connection);
  if (acts) rows.push(['Acts as', acts]);
  if (twin) {
    const created = formatTimestamp(connection.created_at);
    rows.push(['Connection', `${connection.connection_id}${created ? ` · added ${created}` : ''}`]);
  }
  return rows;
}

function detailsCard(connection, opts) {
  const popId = detailsId(connection, opts.serviceId);
  const dl = detailsFields(connection, opts)
    .map(([dt, dd]) => `<dt>${escapeHtml(dt)}</dt><dd>${escapeHtml(dd)}</dd>`).join('');
  return `<button class="connection-details-toggle" type="button" popovertarget="${popId}" aria-haspopup="dialog">Details</button>
    <div id="${popId}" class="connection-details-pop" popover role="dialog" aria-label="Details"><dl>${dl}</dl></div>`;
}

function identityHead(connection, opts) {
  const title = rowTitle(connection);
  const id = escapeHtml(connection.connection_id);
  return `<div class="service-account-identity">
      <button class="connection-name connection-edit" data-connection="${id}" type="button" title="Manage ${escapeHtml(title)}">${escapeHtml(title)}</button>
      ${detailsCard(connection, opts)}
    </div>`;
}

/* Manage is always in the action column. Finish setup / Reconnect sit
   beside it when the grant needs them; an abandoned setup also gets Remove. */
function accountActions(connection, { unfinished = false, title } = {}) {
  const id = escapeHtml(connection.connection_id);
  const remove = unfinished
    ? `<button class="dk-button dk-button--secondary dk-button--sm connection-remove" data-connection="${id}" type="button" aria-label="Remove ${escapeHtml(title)}">Remove</button>` : '';
  const next = nextActionHtml(connection);
  const manage = `<button class="dk-button dk-button--secondary dk-button--sm connection-edit" data-connection="${id}" type="button">Manage</button>`;
  const test = connection.provider === 'llm'
    ? `<button class="dk-button dk-button--secondary dk-button--sm connection-test" data-connection="${id}" type="button">Test</button>` : '';
  return { html: remove + next + test + manage, many: Boolean(remove || next || test) };
}

/* Another service's view of a shared sign-in: the account, Details, status,
   and the same actions as the full row. The name still opens Manage. */
function accountRef(connection, primaryGroup, serviceId) {
  const title = rowTitle(connection);
  const actions = accountActions(connection, { title });
  return `<li class="service-account service-ref${actions.many ? ' has-many-actions' : ''}">
    <div class="service-account-main">
      ${identityHead(connection, { serviceId, primaryGroup })}
    </div>
    <div class="service-account-status">${connectionStatusHtml(connection)}</div>
    <div class="row-actions service-account-actions">${actions.html}</div>
  </li>`;
}

/* What the account needs next: OAuth consent, or — for a Zoom webhook,
   which Zoom's URL validation activates — Manage, opened on the callback
   URL to paste into the Zoom app. Empty when nothing is pending. */
function nextActionHtml(connection) {
  const status = effectiveStatus(connection);
  const id = escapeHtml(connection.connection_id);
  if (usesOAuthConsent(connection) && status !== 'connected') {
    const zoom = usesZoomOAuth(connection);
    const variant = zoom ? 'primary' : 'secondary';
    const target = zoom ? '' : ' target="_blank" rel="noopener"';
    const label = status === 'ready' ? (zoom ? 'Authorize Zoom' : 'Finish setup')
      : (zoom ? 'Reconnect Zoom' : 'Reconnect');
    return `<a class="dk-button dk-button--${variant} dk-button--sm connection-oauth" href="${oauthStartHref(connection.connection_id, zoom)}" data-connection="${id}"${target}>${label}</a>`;
  }
  if (connection.provider === 'zoom' && status === 'ready') {
    return `<button class="dk-button dk-button--secondary dk-button--sm connection-finish" data-connection="${id}" type="button">Finish setup</button>`;
  }
  return '';
}

function accountRow(connection, serviceId, { twin = false } = {}) {
    const status = effectiveStatus(connection);
    const identity = accountIdentity(connection);
    const removable = !identity && verifiesIdentity(connection) && !usesZoomOAuth(connection);
    const title = rowTitle(connection);
    const actions = accountActions(connection, { unfinished: removable, title });
    return `<li class="service-account${removable ? ' has-remove' : ''}${actions.many ? ' has-many-actions' : ''}">
    <div class="service-account-main">
      ${identityHead(connection, { serviceId, twin })}
    </div>
    <div class="service-account-status">${connectionStatusHtml(connection)}</div>
    <div class="row-actions service-account-actions">${actions.html}</div>
  </li>`;
}

$('#connection-search')?.addEventListener('input', () => renderConnections((state.data || {}).connections || []));
$('#connection-status-filter')?.addEventListener('change', () => renderConnections((state.data || {}).connections || []));

/* A Zoom webhook stays 'ready' until Zoom validates its callback URL:
   open Manage on the event-subscription block holding that URL. */
function openZoomWebhookSetup(connectionId) {
  openEditConnection(connectionId);
  const setup = $('#edit-zoom-setup');
  if (!setup || setup.hidden) return;
  setup.scrollIntoView({ block: 'center' });
  const url = $('#edit-zoom-url');
  url.tabIndex = -1;
  url.focus();
  window.getSelection?.()?.selectAllChildren(url);
}

function bindOAuthLinks() {
  $$('.connection-oauth').forEach((link) => link.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    if (link.target !== '_blank') {
      notice('Opening Zoom authorization…');
      return;
    }
    event.preventDefault();
    openOAuthWindow(link.href, link.dataset.connection);
  }));
}

function confirmRevoke(title, message, confirmLabel = 'Revoke') {
  const dialog = $('#connection-confirm-dialog');
  $('#connection-confirm-title').textContent = title;
  $('#connection-confirm-message').textContent = message;
  $('#connection-confirm-yes').textContent = confirmLabel;
  dialog.returnValue = '';
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), { once: true });
    dialog.showModal();
  });
}

$('#edit-connection-reconnect').addEventListener('click', (event) => {
  const id = $('#edit-connection-form').dataset.connectionId;
  const connection = findConnection(id);
  if (connection && usesZoomOAuth(connection)) {
    notice('Opening Zoom authorization…');
    return;
  }
  $('#edit-connection-dialog').close();
  event.preventDefault();
  openOAuthWindow(event.currentTarget.href, id);
});

/* Delete removes the connection record outright — revoke only clears the
   tokens and leaves the row. Both sit in Manage's Danger zone. The
   confirm names the referencing flows; the API re-checks server-side and
   answers 409 with the same list, so a stale view cannot delete a
   connection that just gained a reference. */
const editDeleteButton = $('#edit-connection-delete');

/* Manage's Delete and an unfinished row's Remove share one path: confirm
   (naming the flows that would lose access), then DELETE through the API,
   which re-checks usage server-side and answers 409 for a stale view. */
async function deleteConnection(connectionId) {
  if (!connectionId) return;
  const connection = ((state.data || {}).connections || []).find((item) => item.connection_id === connectionId) || {};
  const name = accountLabel(connection);
  const refs = usageRefs(connection);
  const message = refs.length
    ? `${name} is still used by: ${refs.join(', ')}. Delete it anyway? Those flows and triggers lose access.`
    : `Delete ${name}? Its stored credential and access grants go with it. This cannot be undone.`;
  if (!await confirmRevoke('Delete connection', message, 'Delete')) return false;
  await api(`/api/admin/connections/${encodeURIComponent(connectionId)}${refs.length ? '?force=1' : ''}`, { method: 'DELETE' });
  notice(`Deleted ${name}`);
  await refreshConnections();
  return true;
}

editDeleteButton.addEventListener('click', async () => {
  editDeleteButton.disabled = true;
  editDeleteButton.textContent = 'Deleting…';
  $('#edit-connection-error').textContent = '';
  try {
    if (await deleteConnection($('#edit-connection-form').dataset.connectionId)) {
      $('#edit-connection-dialog').close();
    }
  } catch (error) {
    $('#edit-connection-error').textContent = error.message;
  } finally {
    editDeleteButton.disabled = false;
    editDeleteButton.textContent = 'Delete';
  }
});

/* Manage's summary: what the connection covers, who it acts as, and where
   it is used. The internal connection_id is never shown. */
function renderManageDetails(connection, refs) {
  const usage = refs.length
    ? `<ul class="manage-usage">${refs.map((ref) => {
        const entry = (connection.used_in || []).find((item) => String(item.ref) === ref) || {};
        return entry.kind === 'workflow'
          ? `<li><a href="/workflows/${encodeURIComponent(ref)}">${escapeHtml(ref)}</a></li>`
          : `<li>${escapeHtml(ref)} <span class="sub">(${escapeHtml(entry.kind || 'trigger')})</span></li>`;
      }).join('')}</ul>`
    : '<span class="sub">Not used by any flow</span>';
  const rows = [
    ['Services', escapeHtml(productList(connection) || connection.provider)],
    actsAsLabel(connection) ? ['Acts as', escapeHtml(actsAsLabel(connection))] : null,
    [refs.length ? `Used in ${refs.length} flow${refs.length === 1 ? '' : 's'}` : 'Used in', usage],
  ].filter(Boolean);
  $('#edit-connection-details').innerHTML = rows
    .map(([term, value]) => `<div class="manage-summary-row"><dt>${term}</dt><dd>${value}</dd></div>`).join('');
}

$('#edit-connection-revoke').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const connectionId = $('#edit-connection-form').dataset.connectionId;
  if (!await confirmRevoke('Revoke connection access',
    `Revoke access for ${connectionId} in Dapier? You will need to connect it again.`)) return;
  button.disabled = true;
  button.textContent = 'Revoking…';
  try {
    await api(`/api/admin/connections/${encodeURIComponent(connectionId)}/tokens`, { method: 'DELETE' });
    $('#edit-connection-dialog').close();
    notice(`Access for ${connectionId} revoked in Dapier. Reconnect it to use the connection again.`);
    await refreshConnections();
  } catch (error) { $('#edit-connection-error').textContent = error.message; }
  finally { button.disabled = false; button.textContent = revokeLabel($('#edit-connection-form').dataset.kind === 'webhook'); }
});

$('#edit-connection-test').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const connectionId = $('#edit-connection-form').dataset.connectionId;
  const result = $('#edit-connection-test-result');
  button.disabled = true;
  button.textContent = 'Testing…';
  result.hidden = false;
  result.classList.remove('form-error');
  result.textContent = $('#edit-connection-form').dataset.provider === 'llm' ? 'Sending a short prompt…' : 'Testing connection…';
  try {
    const verdict = await api(`/api/admin/connections/${encodeURIComponent(connectionId)}/test`, { method: 'POST' });
    const identity = verdict.identity?.name ? ` — ${verdict.identity.name}` : '';
    const reply = verdict.reply ? ` · Reply: ${verdict.reply}` : '';
    const model = verdict.model ? ` · Model: ${verdict.model}` : '';
    result.textContent = `${verdict.ok ? 'OK' : 'Failed'} — ${verdict.detail || 'no health check for this provider'}${identity}${model}${reply}`;
    result.hidden = false;
    result.classList.toggle('form-error', !verdict.ok);
  } catch (error) {
    result.textContent = error.message;
    result.hidden = false;
    result.classList.add('form-error');
  } finally {
    button.disabled = false;
    button.textContent = 'Test';
  }
});

/* Explore data: Zapier-style discovery over the connection's provider —
   the same api.discovery domain `dapier connections discover` drives.
   Select values are bare resource names: the admin route matches one
   [a-z0-9_-]+ segment and the domain resolves the connector itself. */
let discoverCatalog = { connectionId: '', resources: [] };

function discoverResource(key) {
  return discoverCatalog.resources.find((entry) => entry.name === key);
}

function renderDiscoverResource() {
  const resource = discoverResource($('#discover-resource').value);
  const description = $('#discover-resource-description');
  description.hidden = !resource?.description;
  description.textContent = resource?.description || '';
  const params = $('#discover-params');
  params.innerHTML = (resource?.params || []).map((param) => `
    <label>${escapeHtml(param.label || param.key)}${param.required ? '' : ' <span class="muted-cell">(optional)</span>'}<input name="param-${escapeHtml(param.key)}" class="mono-input" value="${escapeHtml(param.default || '')}" ${param.required ? 'required' : ''}>${param.help ? `<small class="field-hint">${escapeHtml(param.help)}</small>` : ''}</label>`).join('');
  params.hidden = !(resource?.params || []).length;
  const result = $('#discover-result');
  result.hidden = true;
  result.innerHTML = '';
}

function openDiscover(connectionId, trigger) {
  const load = (signal) => api(`/api/admin/connections/${encodeURIComponent(connectionId)}/discover`, { signal });
  return openWhenReady(trigger, 'data catalog', load, (catalog) => {
    discoverCatalog = { connectionId, resources: catalog.resources || [] };
    const connection = ((state.data || {}).connections || []).find((item) => item.connection_id === connectionId);
    $('#connection-discover-title').textContent = `Explore data — ${connection ? accountLabel(connection) : connectionId}`;
    $('#connection-discover-meta').textContent = connection ? `${connection.provider} · ${connectionId}` : connectionId;
    $('#discover-error').textContent = '';
    $('#discover-result').hidden = true;
    $('#discover-result').innerHTML = '';
    $('#discover-resource-description').hidden = true;
    $('#discover-params').hidden = true;
    $('#discover-params').innerHTML = '';
    const empty = !discoverCatalog.resources.length;
    $('#discover-run').disabled = empty;
    if (empty) {
      $('#discover-resource').innerHTML = '<option value="">No discoverable resources</option>';
      $('#discover-error').textContent = 'This provider exposes nothing to browse; use Test to check the connection instead.';
    } else {
      $('#discover-resource').innerHTML = discoverCatalog.resources.map((resource) =>
        `<option value="${escapeHtml(resource.name)}">${escapeHtml(resource.label || resource.name)}</option>`).join('');
      renderDiscoverResource();
    }
    /* The Manage dialog stays up (its button busy) until the catalog is in. */
    $('#edit-connection-dialog').close();
    return $('#connection-discover-dialog');
  });
}

function renderDiscoverItems(data) {
  const result = $('#discover-result');
  const items = data.items || [];
  const resolved = Object.entries(data.params || {}).map(([key, value]) => `${key}=${value}`).join(', ');
  const head = `<p class="sub mono">${escapeHtml(data.resource || '')}${resolved ? ` · ${escapeHtml(resolved)}` : ''} · ${items.length} item${items.length === 1 ? '' : 's'}</p>`;
  if (!items.length) {
    result.innerHTML = `${head}<p class="detail-muted">No items came back for these parameters.</p>`;
    result.hidden = false;
    return;
  }
  const columns = [...new Set(items.flatMap((item) => Object.keys(item)))].slice(0, 5);
  const cellText = (value) => {
    const text = value == null ? '' : (typeof value === 'object' ? JSON.stringify(value) : String(value));
    return text.length > 120 ? `${text.slice(0, 119)}…` : text;
  };
  const rows = items.map((item) => `<tr>${columns.map((column) =>
    `<td class="mono" data-label="${escapeHtml(column)}">${escapeHtml(cellText(item[column]))}</td>`).join('')}</tr>`).join('');
  result.innerHTML = `${head}<div class="table-wrap"><table><thead><tr>${columns.map((column) =>
    `<th>${escapeHtml(column)}</th>`).join('')}</tr></thead><tbody>${rows}</tbody></table></div>`;
  result.hidden = false;
}

$('#discover-resource').addEventListener('change', renderDiscoverResource);

$('#discover-run').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const key = $('#discover-resource').value;
  const connectionId = discoverCatalog.connectionId;
  if (!connectionId || !key || button.disabled) return;
  const query = new URLSearchParams();
  for (const param of discoverResource(key)?.params || []) {
    const value = $(`#discover-params [name="param-${param.key}"]`)?.value.trim();
    if (value) query.set(param.key, value);
  }
  button.disabled = true;
  button.textContent = 'Fetching…';
  $('#discover-error').textContent = '';
  try {
    const data = await api(`/api/admin/connections/${encodeURIComponent(connectionId)}/discover/${encodeURIComponent(key)}?${query}`);
    renderDiscoverItems(data);
  } catch (error) {
    $('#discover-error').textContent = error.message;
  } finally {
    button.disabled = false;
    button.textContent = 'Fetch items';
  }
});

$('#edit-connection-google-tools').addEventListener('click', () => {
  const { connectionId, service } = $('#edit-connection-form').dataset;
  const connection = findConnection(connectionId);
  if (!connection) return;
  $('#edit-connection-dialog').close();
  openGoogleTools(connection, service);
});

$('#edit-connection-dropbox-tools').addEventListener('click', () => {
  const connectionId = $('#edit-connection-form').dataset.connectionId;
  const connection = findConnection(connectionId);
  if (!connection) return;
  $('#edit-connection-dialog').close();
  openDropboxTools(connection);
});

$('#edit-connection-discover').addEventListener('click', (event) => {
  const connectionId = $('#edit-connection-form').dataset.connectionId;
  if (!connectionId) return;
  void openDiscover(connectionId, event.currentTarget);
});

let shownGrants = [];

function setGrantStatus(message, error = false) {
  const status = $('#connection-grant-status');
  status.textContent = message;
  status.classList.toggle('form-error', error);
}

function renderGrantTokenChoices(selectedSubject = '') {
  const select = $('#connection-grant-token');
  select.disabled = false;
  const tokens = ((state.data || {}).api_tokens || []).filter((token) => !token.revoked_at);
  select.innerHTML = `<option value="manual">Enter another subject…</option>${tokens.map((token) => `<option value="${escapeHtml(`token:${token.token_id}`)}">${escapeHtml(token.token_id)} · ${escapeHtml(token.agent)}</option>`).join('')}`;
  select.value = tokens.some((token) => `token:${token.token_id}` === selectedSubject) ? selectedSubject : 'manual';
  $('#connection-grant-subject-field').hidden = select.value !== 'manual';
  $('#connection-grant-form').agent.readOnly = select.value !== 'manual';
  if (select.value !== 'manual') $('#connection-grant-form').subject.value = select.value;
}

$('#connection-grant-token').addEventListener('change', (event) => {
  const form = $('#connection-grant-form');
  const subject = event.currentTarget.value;
  $('#connection-grant-subject-field').hidden = subject !== 'manual';
  if (subject !== 'manual') {
    form.subject.value = subject;
    form.agent.readOnly = true;
    const tokenId = subject.slice('token:'.length);
    const token = ((state.data || {}).api_tokens || []).find((item) => item.token_id === tokenId);
    if (token) form.agent.value = token.agent;
  } else {
    form.subject.value = '';
    form.agent.readOnly = false;
    form.subject.focus();
  }
});

function resetGrantForm() {
  const form = $('#connection-grant-form');
  form.reset();
  form.subject.readOnly = false;
  form.agent.readOnly = false;
  form.dataset.grantee = '';
  $('#connection-grant-heading').textContent = 'Add grant';
  $('#connection-grant-cancel').hidden = true;
  $('#connection-grant-error').textContent = '';
  setGrantStatus('');
  renderGrantTokenChoices();
}

function localDateTime(epochSeconds) {
  if (!epochSeconds) return '';
  const date = new Date(Number(epochSeconds) * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function renderGrants() {
  $('#connection-grant-list').innerHTML = shownGrants.length ? shownGrants.map((grant) => `
    <div class="grant-row">
      <div><strong>${escapeHtml(grant.subject)}</strong><span class="grant-meta">${escapeHtml(grant.agent)} · ${escapeHtml((grant.operations || []).join(', '))}${grant.expires_at ? ` · expires ${escapeHtml(formatTimestamp(grant.expires_at))}` : ''}</span></div>
      <div class="grant-actions"><button class="dk-button dk-button--secondary grant-edit" data-grantee="${escapeHtml(grant.grantee)}" type="button">Edit</button><button class="dk-button dk-button--secondary grant-delete" data-grantee="${escapeHtml(grant.grantee)}" type="button">Revoke</button></div>
    </div>`).join('') : '<p class="detail-muted">No grants yet. Only operators can use this connection until you add one.</p>';
  $$('.grant-edit').forEach((button) => button.addEventListener('click', () => {
    const grant = shownGrants.find((item) => item.grantee === button.dataset.grantee);
    if (!grant) return;
    const form = $('#connection-grant-form');
    form.subject.value = grant.subject;
    form.agent.value = grant.agent;
    form.subject.readOnly = true;
    form.agent.readOnly = true;
    form.dataset.grantee = grant.grantee;
    renderGrantTokenChoices(grant.subject);
    // Grant identity is subject + agent. Editing permissions must retain both,
    // including manual subjects absent from the active-token picker.
    form.agent.readOnly = true;
    $('#connection-grant-token').disabled = true;
    $$('input[name="operations"]', form).forEach((input) => { input.checked = (grant.operations || []).includes(input.value); });
    form.expires_at.value = localDateTime(grant.expires_at);
    $('#connection-grant-heading').textContent = 'Edit grant';
    $('#connection-grant-cancel').hidden = false;
    $('#connection-grant-error').textContent = '';
    setGrantStatus('');
    form.scrollIntoView({ block: 'nearest' });
  }));
  $$('.grant-delete').forEach((button) => button.addEventListener('click', async () => {
    const connectionId = $('#connection-grant-form').dataset.connectionId;
    if (!await confirmRevoke('Revoke access grant',
      `Revoke ${button.dataset.grantee} on ${connectionId}?`)) return;
    button.disabled = true;
    button.textContent = 'Revoking…';
    try {
      await api(`/api/admin/grants?connection_id=${encodeURIComponent(connectionId)}&grantee=${encodeURIComponent(button.dataset.grantee)}`, { method: 'DELETE' });
      await loadGrants(connectionId);
      resetGrantForm();
      setGrantStatus('Grant revoked.');
    } catch (error) { $('#connection-grant-error').textContent = error.message; }
    finally { button.disabled = false; button.textContent = 'Revoke'; }
  }));
}

async function loadGrants(connectionId) {
  const data = await api(`/api/admin/grants?connection_id=${encodeURIComponent(connectionId)}`);
  shownGrants = data.grants || [];
  renderGrants();
}

export async function openAccessGrants(connectionId, prefill = null) {
  const connection = ((state.data || {}).connections || []).find((item) => item.connection_id === connectionId);
  resetGrantForm();
  $('#connection-grant-form').dataset.connectionId = connectionId;
  $('#connection-access-title').textContent = `Access · ${connection ? accountLabel(connection) : connectionId}`;
  await loadGrants(connectionId);
  if ($('#edit-connection-dialog').open) $('#edit-connection-dialog').close();
  $('#connection-access-dialog').showModal();
  if (prefill) {
    const form = $('#connection-grant-form');
    renderGrantTokenChoices(prefill.subject);
    form.subject.value = prefill.subject;
    form.agent.value = prefill.agent;
    $('#connection-grant-heading').textContent = `Grant ${prefill.subject}`;
    form.agent.focus();
  }
}

$('#edit-connection-access').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const connectionId = $('#edit-connection-form').dataset.connectionId;
  button.disabled = true;
  button.textContent = 'Loading grants…';
  try { await openAccessGrants(connectionId); }
  catch (error) { $('#edit-connection-error').textContent = error.message; }
  finally { button.disabled = false; button.textContent = 'Access grants'; }
});

$('#connection-grant-cancel').addEventListener('click', resetGrantForm);

$('#connection-grant-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = $('#connection-access-dialog [type="submit"][form="connection-grant-form"]');
  if (submit.disabled) return;
  const operations = $$('input[name="operations"]:checked', form).map((input) => input.value);
  $('#connection-grant-error').textContent = '';
  if (!operations.length) {
    $('#connection-grant-error').textContent = 'Choose at least one operation.';
    return;
  }
  submit.disabled = true;
  submit.textContent = 'Saving…';
  const body = {
    connection_id: form.dataset.connectionId,
    subject: form.subject.value.trim(),
    agent: form.agent.value.trim(),
    operations,
  };
  if (form.expires_at.value) body.expires_at = Math.floor(new Date(form.expires_at.value).getTime() / 1000);
  try {
    await api('/api/admin/grants', { method: 'PUT', body: JSON.stringify(body) });
    resetGrantForm();
    await loadGrants(body.connection_id);
    setGrantStatus('Grant saved.');
  } catch (error) { $('#connection-grant-error').textContent = error.message; }
  finally { submit.disabled = false; submit.textContent = 'Save grant'; }
});

export { TOKEN_PROVIDERS, TOKEN_PROVIDER_META, accountLabel, renderConnections, nextConnectionId, notice };

$('#connection-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  submit.textContent = 'Connecting…';
  const provider = form.dataset.provider || 'slack';
  const meta = TOKEN_PROVIDER_META[provider] || TOKEN_PROVIDER_META.slack;
  $('#connection-error').textContent = '';
  const { id } = nextConnectionId(meta.connectionId || (provider === 'slack' ? 'slack' : 'telegram-bot'));
  const body = {
    connection_id: id,
    provider,
    ...(provider === 'llm' ? { llm_config: readLLMFields(form) } : { token: form.token.value }),
  };
  // Slack and Telegram are verified here and named by their workspace /
  // bot identity; Zoom verifies via its webhook callback later.
  try {
    const saved = await api('/api/admin/connections', { method: 'PUT', body: JSON.stringify(body) });
    form.token.value = '';
    $('#connection-dialog').close();
    notice(provider === 'zoom' ? 'Zoom connection created. Add its callback URL in Zoom.' : `${accountLabel(saved || { provider })} connected`);
    await refreshConnections();
    if (provider === 'zoom') openEditConnection(id);
  } catch (error) { $('#connection-error').textContent = error.message; }
  finally { submit.disabled = false; submit.textContent = 'Create connection'; }
});

/* Import: bring an existing provider credential over through the same
   operator endpoint the CLI's `connections import` drives server-side
   (import_core — the admin route wraps it, no console-side rules). Token
   providers paste their credential, the LLM imports its connection config,
   OAuth providers paste the authorized-user JSON whose refresh_token is
   transferred (and verified) server-side. */
const IMPORT_PROVIDERS = {
  google: { kind: 'oauth', label: 'Authorized-user JSON' },
  youtube: { kind: 'oauth', label: 'Authorized-user JSON' },
  dropbox: { kind: 'oauth', label: 'Authorized-user JSON', rootPath: true },
  slack: { kind: 'token', label: 'Slack token', signingSecret: true },
  telegram: { kind: 'token', label: 'Bot token' },
  dataops: { kind: 'token', label: 'DataOps token' },
  cmp: { kind: 'token', label: 'CMP API token' },
  llm: { kind: 'llm', label: 'Connection config JSON' },
  zoom: { kind: 'token', label: 'Webhook Secret Token' },
};

const IMPORT_CREDENTIAL_PLACEHOLDERS = {
  google: '{"refresh_token": "1//…"}',
  youtube: '{"refresh_token": "1//…"}',
  dropbox: '{"refresh_token": "…"}',
  slack: 'xoxb-… or xoxp-…',
  telegram: '123456:ABC-DEF…',
  dataops: 'DataOps API token',
  cmp: 'CMP API token',
  llm: '{"auth_type": "api_key", "base_url": "…", "model": "…"}',
  zoom: 'Secret Token from Zoom Marketplace',
};

function syncImportFields() {
  const form = $('#import-connection-form');
  const meta = IMPORT_PROVIDERS[form.provider.value] || IMPORT_PROVIDERS.google;
  $('#import-credential-label').firstChild.textContent = meta.label;
  form.credential.placeholder = IMPORT_CREDENTIAL_PLACEHOLDERS[form.provider.value] || '';
  $('#import-credential-hint').textContent = meta.kind === 'oauth'
    ? 'The authorized-user JSON with the refresh_token to transfer.'
    : meta.kind === 'llm'
      ? 'The connection config JSON; verified (a live model call) before saving.'
      : 'Pasted once, verified server-side, never logged.';
  $('#import-signing-field').hidden = !meta.signingSecret;
  $('#import-scopes-field').hidden = meta.kind !== 'oauth';
  $('#import-root-field').hidden = !meta.rootPath;
  $('#import-advanced').hidden = meta.kind !== 'oauth';
}

function openImportDialog() {
  const form = $('#import-connection-form');
  form.reset();
  form.provider.value = 'google';
  $('#import-connection-error').textContent = '';
  syncImportFields();
  $('#import-connection-dialog').showModal();
  form.connection_id.focus();
}

$('#import-connection').addEventListener('click', openImportDialog);
$('#import-connection-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  submit.textContent = 'Importing…';
  $('#import-connection-error').textContent = '';
  try {
    const provider = form.provider.value;
    const meta = IMPORT_PROVIDERS[provider] || IMPORT_PROVIDERS.google;
    const body = {
      connection_id: form.connection_id.value.trim(),
      provider,
    };
    if (meta.kind === 'token') {
      body.token = form.credential.value.trim();
      if (meta.signingSecret && form.signing_secret.value.trim()) body.signing_secret = form.signing_secret.value.trim();
    } else if (meta.kind === 'llm') {
      let config;
      try { config = JSON.parse(form.credential.value); } catch { throw new Error('The credential must be the connection config JSON.'); }
      if (!config || typeof config !== 'object' || Array.isArray(config)) throw new Error('The connection config must be a JSON object.');
      body.llm_config = config;
    } else {
      let authorized;
      try { authorized = JSON.parse(form.credential.value); } catch { throw new Error('The credential must be the authorized-user JSON with a refresh_token.'); }
      if (!authorized || typeof authorized !== 'object' || !authorized.refresh_token) throw new Error('The authorized-user JSON has no refresh_token.');
      body.authorized_user = { refresh_token: String(authorized.refresh_token) };
      if (form.client_id.value.trim()) body.client_id = form.client_id.value.trim();
      if (form.client_secret.value.trim()) body.client_secret = form.client_secret.value.trim();
      if (form.expected_account_id.value.trim()) body.expected_account_id = form.expected_account_id.value.trim();
      const scopes = form.scopes.value.trim().split(/[\s,]+/).filter(Boolean);
      if (scopes.length) body.scopes = scopes;
      if (meta.rootPath && form.root_path.value.trim()) body.root_path = form.root_path.value.trim();
    }
    const saved = await api('/api/admin/connections/import', { method: 'POST', body: JSON.stringify(body) });
    form.credential.value = '';
    form.signing_secret.value = '';
    form.client_secret.value = '';
    $('#import-connection-dialog').close();
    notice(`Imported ${accountLabel(saved || { provider })}`);
    await refreshConnections();
  } catch (error) { $('#import-connection-error').textContent = error.message; }
  finally { submit.disabled = false; submit.textContent = 'Import connection'; }
});

$('#edit-connection-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  submit.textContent = 'Saving…';
  const connectionId = form.dataset.connectionId;
  const provider = form.dataset.provider;
  $('#edit-connection-error').textContent = '';
  const body = {
    connection_id: connectionId,
    provider,
  };
  if (form.dataset.kind) body.kind = form.dataset.kind;
  if (!form.dataset.pastesToken) {
    body.scopes = scopesFromEditing(form.scopes.value, provider);
  } else {
    const token = form.token.value.trim();
    if (token) body.token = token;
  }
  if (provider === 'llm') body.llm_config = readLLMFields(form);
  if (provider === 'slack') {
    const signingSecret = form.signing_secret.value.trim();
    if (signingSecret) body.signing_secret = signingSecret;
  }
  if (provider === 'dropbox') body.root_path = form.root_path.value.trim();
  if (provider === 'dataops') body.url = form.url.value.trim();
  const connection = ((state.data || {}).connections || []).find((item) => item.connection_id === connectionId);
  if (connection && connection.expected_account_id) body.expected_account_id = connection.expected_account_id;
  try {
    await api('/api/admin/connections', { method: 'PUT', body: JSON.stringify(body) });
    form.token.value = '';
    form.signing_secret.value = '';
    $('#edit-connection-dialog').close();
    notice('Connection updated');
    await refreshConnections();
  } catch (error) { $('#edit-connection-error').textContent = error.message; }
  finally { submit.disabled = false; submit.textContent = 'Save changes'; }
});
