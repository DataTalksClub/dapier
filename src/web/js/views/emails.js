/* Emails is a mailbox of what Dapier received and what happened to each
   message: handled by a workflow, refused by the sender policy, or matched
   by nothing. Select a row to read the body, the same way Agents opens a
   run. Addresses sit on the Addresses pane; selecting one binds the
   "Who can write" panel to that address's sender policy (or the default).
   Rows come from the trigger inbox
   (GET /api/admin/triggers/inbox?connector=email), the same API behind
   `dapier emails received`; flows are still edited only in the designer.
   Received is dakit's list–detail split (docs/list-detail.md): ?mail= is
   the selection (pushState for a pick, replaceState for the desktop
   auto-pick), each pane scrolls on its own, and phones show one pane at a
   time with Back returning to the row it came from. */
import { state } from '../state.js';
import { $, $$, icons, notice, whenMenusClosed, setSkeleton } from '../ui.js';
import { api } from '../api.js';
import { escapeHtml, statusLine, formatTimestamp, timeTitle } from '../format.js';
import { refresh } from './overview.js';
import { openDesigner } from './designer.js';
import { openRun } from './runs.js';
import { openReplayConfirm } from './inbox.js';
import { workflowName } from '../workflow-names.js';
import { filterSegments, whenHtml, workflowNames, outcomeCell, sourceRow, OUTCOMES, ago } from './activity.js';

/* Server-side outcome filters; Handled includes the runs that failed —
   a workflow took the message, and its failure is what needs attention. */
const FILTERS = {
  all: '',
  handled: 'handled,pending',
  failed: 'failed',
  refused: 'refused',
  none: 'unmatched',
};
const CHIPS = [['all', 'All'], ['handled', 'Handled'], ['failed', 'Failed'], ['refused', 'Refused'], ['none', 'No workflow']];
const mail = { events: null, next: null, filter: 'all', loading: false, error: '' };
let config = {};
let fromPolicy = { default: { mode: 'allowlist', addresses: [] }, routes: {}, addresses: [] };
let selectedKey = null;
let openInboxId = null;
let detail = null;
let detailSeq = 0;
let lastOpened = null;
let listScrollTop = 0;
const DESKTOP = '(min-width: 821px)';
const split = () => $('.email-split');

/* ---- formatting ------------------------------------------------------- */

function senderName(email) {
  const header = email.from || '';
  const match = header.match(/^\s*"?([^"<]+?)"?\s*<[^>]+>\s*$/);
  return (match && match[1]) || email.from_address || header || 'Unknown sender';
}

function formatSize(bytes) {
  if (bytes == null) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10240 ? 1 : 0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function isFeedback(event) {
  return Boolean((event.email || {}).feedback);
}

function mailTitle(event) {
  const email = event.email || {};
  if (isFeedback(event)) {
    return `${email.feedback === 'bounce' ? 'Bounce' : 'Complaint'} report`;
  }
  return email.subject || '(no subject)';
}

/* The workflows bound to an address in the current configuration, used
   to point a failed message at the run that failed, which the inbox row
   cannot name (the failure closes the row before matching is recorded). */
function handlersFor(event) {
  const to = ((event.email || {}).to || []).map((value) => value.toLowerCase());
  return (config.addresses || [])
    .filter((address) => to.includes(String(address.address).toLowerCase()))
    .flatMap((address) => (address.handlers || []).map((handler) => handler.workflow));
}

/* The outcome in the family vocabulary (activity.js). */
const OUTCOME_KEY = { handled: 'handled', failed: 'failed', refused: 'refused', unmatched: 'none', pending: 'processing' };

function outcomeHtml(event) {
  const key = OUTCOME_KEY[event.outcome] || 'ignored';
  const runs = (event.runs || []).map((run) => run.workflow);
  if (key === 'handled' && runs.length) return outcomeCell(key, { by: workflowNames(runs) });
  if (key === 'failed') return outcomeCell(key, { by: runs.length ? workflowNames(runs) : '', error: event.error || '' });
  if (key === 'refused') return outcomeCell(key, { note: 'Sender not allowed' });
  if (key === 'none') return outcomeCell(key, { note: isFeedback(event) ? 'No workflow watches feedback' : 'No workflow for this address' });
  return outcomeCell(key);
}

function outcomeBadge(event) {
  const key = OUTCOME_KEY[event.outcome] || 'ignored';
  const outcome = OUTCOMES[key] || { kind: 'off', label: key || 'Unknown' };
  return `<span class="status ${outcome.kind}"><span class="status-dot" aria-hidden="true"></span>${escapeHtml(outcome.label)}</span>`;
}

function part(value) {
  if (value && typeof value === 'object') value = value.value;
  return typeof value === 'string' && value.trim() ? value : '';
}

function bodies(event) {
  const email = event.email || {};
  const data = event.data || {};
  const body = data.body || {};
  return {
    text: part(email.text) || part(data.text) || part(body.text),
    html: part(email.html) || part(data.html) || part(body.html),
    truncated: Boolean(email.truncated || data.truncated),
    rehydrated: Boolean(email.rehydrated),
  };
}

function htmlToText(html) {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  doc.querySelectorAll('script, style, noscript').forEach((node) => node.remove());
  return (doc.body.textContent || '').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}

/* A separate blank document has a mail-only CSP: srcdoc would inherit the
   console CSP and silently block sender styles and images. It contains no
   message data until the parent fills its DOM; scripts/forms remain blocked
   by both the frame sandbox and its HTTP CSP. */
const EMAIL_FRAME_SANDBOX = 'allow-same-origin allow-popups allow-popups-to-escape-sandbox';

function prepareEmailDocument(html) {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  doc.querySelectorAll('script, iframe, frame, object, embed, base, meta[http-equiv], form').forEach((node) => node.remove());
  doc.querySelectorAll('a[href]').forEach((link) => {
    const href = link.getAttribute('href').trim();
    if (!/^(https?:|mailto:|tel:|#)/i.test(href)) link.removeAttribute('href');
    link.setAttribute('target', '_blank');
    link.setAttribute('rel', 'noopener noreferrer');
  });
  const style = doc.createElement('style');
  style.textContent = 'html{overflow:hidden}body{margin:0;padding:16px;box-sizing:border-box;font-family:Arial,sans-serif;overflow-wrap:anywhere}img{max-width:100%;height:auto}table{max-width:100%}';
  doc.head.prepend(style);
  return doc;
}

function bodyHtml(event) {
  const { text, html, truncated, rehydrated } = bodies(event);
  if (html) {
    const note = truncated && !rehydrated ? '<p class="sub">Only the stored portion of this message is shown.</p>' : '';
    const readable = text || htmlToText(html);
    const plain = readable && readable !== html
      ? `<details class="email-html-alt"><summary>Plain text</summary><pre class="email-body-text">${escapeHtml(readable)}</pre></details>`
      : '';
    return `${note}<iframe class="email-body-frame" sandbox="${EMAIL_FRAME_SANDBOX}" title="Email message"></iframe>${plain}`;
  }
  const note = truncated ? '<p class="sub">Only the stored portion of this message is shown.</p>' : '';
  if (!text) {
    return `<div class="email-body-empty"><p>${truncated
      ? 'This message was too large to store in full. Replay still uses the raw copy.'
      : 'No body was recorded for this message.'}</p></div>`;
  }
  return `${note}<pre class="email-body-text">${escapeHtml(text)}</pre>`;
}

function wireEmailFrame(panel, event) {
  const frame = panel.querySelector('iframe.email-body-frame');
  if (!frame) return;
  const { html } = bodies(event);
  if (!html) return;
  frame.addEventListener('load', () => {
    const doc = frame.contentDocument;
    if (!doc || frame.contentWindow.location.pathname !== '/assets/email-message.html') return;
    const mail = prepareEmailDocument(html);
    doc.replaceChild(doc.importNode(mail.documentElement, true), doc.documentElement);
    let pending;
    const fit = () => {
      if (!frame.isConnected) return;
      cancelAnimationFrame(pending);
      pending = requestAnimationFrame(() => {
        // Measure the body, not the document viewport: the latter can never
        // shrink below the previous frame height after a width change.
        frame.style.height = `${Math.ceil(Math.max(doc.body.getBoundingClientRect().height, doc.body.scrollHeight) + frame.offsetHeight - frame.clientHeight)}px`;
      });
    };
    const observer = new ResizeObserver(() => {
      if (!frame.isConnected) observer.disconnect();
      else fit();
    });
    observer.observe(doc.body);
    doc.addEventListener('load', fit, true); // late images and stylesheets
    doc.fonts?.ready.then(fit);
    fit();
  }, { once: true });
  frame.src = '/assets/email-message.html';
}

/* ---- received list ---------------------------------------------------- */

function mailRow(event) {
  const email = event.email || {};
  const feedback = isFeedback(event);
  const from = feedback ? `${email.feedback === 'bounce' ? 'Bounce' : 'Complaint'} report` : senderName(email);
  const subject = mailTitle(event);
  const attachments = (email.attachments || []).filter((item) => !item.inline).length;
  const line = `${escapeHtml(feedback
    ? `${email.feedback === 'bounce' ? 'Bounced' : 'Complaint'}: ${(email.recipients || []).join(', ') || 'unknown recipient'}`
    : subject)}${attachments ? ` · ${attachments} attachment${attachments === 1 ? '' : 's'}` : ''}`;
  const selected = event.inbox_id === openInboxId;
  return `<li><a class="dk-split__item email-item" href="/emails?mail=${encodeURIComponent(event.inbox_id)}" data-inbox="${escapeHtml(event.inbox_id)}" data-outcome="${escapeHtml(event.outcome || '')}"${selected ? ' aria-current="true"' : ''}>
    <span class="dk-split__name email-item-line"><span class="email-item-from" title="${escapeHtml(email.from || '')}">${escapeHtml(from)}</span><span class="dk-mono email-item-when">${whenHtml(event.received_at)}</span></span>
    <span class="email-item-subject">${line}</span>
    <span class="dk-split__meta email-item-outcome">${outcomeHtml(event)}</span>
  </a></li>`;
}

function emptyMessage() {
  const first = (config.addresses || [])[0];
  if (mail.filter === 'refused') return '<p class="dk-empty__title">Nothing refused</p><p class="dk-empty__desc">Mail from senders outside the allowed list shows up here.</p>';
  if (mail.filter === 'none') return '<p class="dk-empty__title">Nothing unmatched</p><p class="dk-empty__desc">Every message reached a workflow.</p>';
  if (mail.filter === 'failed') return '<p class="dk-empty__title">Nothing failed</p><p class="dk-empty__desc">Messages whose workflow run failed show up here.</p>';
  if (mail.filter === 'handled') return '<p class="dk-empty__title">Nothing handled yet</p><p class="dk-empty__desc">Messages a workflow ran for show up here.</p>';
  if (first) {
    return `<p class="dk-empty__title">No email received yet</p><p class="dk-empty__desc">Send a message to <span class="mono">${escapeHtml(first.address)}</span> from an allowed sender. It shows up here within seconds.</p>`;
  }
  return '<p class="dk-empty__title">No email received yet</p><p class="dk-empty__desc">Add an email trigger with an address filter in <a class="text-link view-link" href="/workflows" data-target="workflows">Workflows</a>, then send a message to that address.</p>';
}

function renderMail() {
  const events = mail.events || [];
  const loaded = mail.events !== null;
  $('#email-mail-list').innerHTML = events.map(mailRow).join('');
  $('#email-mail-list').hidden = events.length === 0;
  $('#email-mail-empty').hidden = !loaded || events.length > 0 || Boolean(mail.error);
  $('#email-mail-empty').innerHTML = emptyMessage();
  const note = $('#email-mail-note');
  note.textContent = mail.error;
  setSkeleton($('#email-mail-scroll'), !loaded && !mail.error, 'Loading received email…');
  note.classList.toggle('form-error', Boolean(mail.error));
  note.hidden = !note.textContent;
  $('#email-mail-footer').hidden = !mail.next;
  $('#email-filter-chips').innerHTML = filterSegments(CHIPS, mail.filter, 'email-filter');
  $('#email-mail-summary').textContent = loaded
    ? `${events.length}${mail.next ? '+' : ''} message${events.length === 1 ? '' : 's'}` : '';
}

function setMailUrl(id, { push = false } = {}) {
  if (state.view !== 'emails') return;
  const url = new URL(window.location.href);
  if (id) url.searchParams.set('mail', id); else url.searchParams.delete('mail');
  if (url.href === window.location.href) return;
  if (push) history.pushState(null, '', url); else history.replaceState(null, '', url);
}

/* Family tabs (router.js) swap Received / Addresses under the shared
   strip, like Workflows / Hooks / Polls. A row open always lands on
   Received (rows only exist there) without pushing a history entry. */
function addressesActive() {
  const panel = $('[data-email-panel="addresses"]');
  return Boolean(panel && !panel.hidden);
}

function showReceivedTab() {
  if (!addressesActive()) return;
  $$('[data-email-panel]').forEach((panel) => { panel.hidden = panel.dataset.emailPanel !== 'received'; });
  $$('[data-email-tools]').forEach((tools) => { tools.hidden = tools.dataset.emailTools !== 'received'; });
  document.body.dataset.emailTab = 'received';
  const url = new URL(window.location.href);
  url.searchParams.delete('tab');
  history.replaceState(null, '', url);
  $$('#page-tabs a').forEach((link) => {
    if (link.dataset.view !== 'emails') return;
    if ((link.dataset.tab || 'received') === 'received') link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
}

function listedEvent(inboxId) {
  return (mail.events || []).find((event) => event.inbox_id === inboxId);
}

/* ---- reading pane ----------------------------------------------------- */

function runsHtml(event) {
  const email = event.email || {};
  const runs = event.runs || [];
  /* Compact workflow line: one row per run (status + name + Open run).
     The message-level error renders once here; readHtml() no longer
     renders outcomeHtml() above this, so the text cannot repeat. */
  if (runs.length) {
    const error = event.error
      ? `<span class="email-workflow-error" title="${escapeHtml(event.error)}">${escapeHtml(event.error)}</span>`
      : '';
    return `${error}<ul class="email-runs email-runs--compact">${runs.map((run) => `<li>
        <span class="cell-name" title="${escapeHtml(run.workflow)}">${escapeHtml(workflowName(run.workflow))}</span>
        ${run.status ? statusLine(run.status, undefined, run.error && run.error !== event.error ? run.error : undefined) : '<span class="email-muted">status unknown</span>'}
        <button type="button" class="dk-button dk-button--secondary dk-button--sm email-run" data-run="${escapeHtml(run.run_id)}">Open run</button>
      </li>`).join('')}</ul>`;
  }
  if (event.outcome === 'failed') {
    const candidates = handlersFor(event);
    const error = `<span class="email-workflow-error" title="${escapeHtml(event.error || 'The run failed.')}">${escapeHtml(event.error || 'The run failed.')}</span>`;
    return `${error}${candidates.length
      ? `<ul class="email-runs email-runs--compact">${candidates.map((workflow) => `<li><span class="cell-name" title="${escapeHtml(workflow)}">${escapeHtml(workflowName(workflow))}</span><span class="email-muted">handles this address</span><button type="button" class="dk-button dk-button--secondary dk-button--sm email-run" data-run="${escapeHtml(`${workflow}:${event.inbox_id}`)}">Open run</button></li>`).join('')}</ul>` : ''}`;
  }
  if (event.outcome === 'refused') {
    const sender = email.from_address;
    return `<p class="email-workflow-note sub">${sender ? `<span class="mono">${escapeHtml(sender)}</span> is not` : 'The sender is not'} allowed. Allow the sender, then replay to run it.</p>`;
  }
  if (event.outcome === 'unmatched') {
    return `<p class="email-workflow-note sub">${isFeedback(event)
      ? 'No workflow watches bounce or complaint feedback.'
      : 'No published workflow has an email trigger for this address.'} Add one in Workflows, then replay.</p>`;
  }
  return '';
}

function readHtml(event) {
  const email = event.email || {};
  const from = isFeedback(event) ? (email.from || '') : senderName(email);
  const to = (email.to || []).join(', ');
  const when = event.received_at
    ? `<time datetime="${escapeHtml(event.received_at)}" title="${escapeHtml(timeTitle(event.received_at))}">${escapeHtml(formatTimestamp(event.received_at) || '')}</time>`
    : '';
  const rows = [
    ['From', email.from],
    ['To', to],
    ['Cc', email.cc],
    ['Date', email.date],
    ['Received', formatTimestamp(event.received_at)],
    ['Message-ID', email.message_id],
  ];
  if (isFeedback(event)) {
    rows.unshift(['Feedback', `${email.feedback}${email.bounce_type ? ` (${email.bounce_type})` : ''}`],
      ['Recipients', (email.recipients || []).join(', ')]);
  }
  const headers = rows.filter(([, value]) => value)
    .map(([label, value]) => `<dt>${escapeHtml(label)}</dt><dd class="mono">${escapeHtml(value)}</dd>`).join('');
  const attachments = email.attachments || [];
  const files = attachments.length ? `<section class="email-detail-block">
      <h3>Attachments <span class="email-muted">${attachments.length}</span></h3>
      <ul class="email-files">${attachments.map((item) => `<li><i data-lucide="file-text"></i><span class="mono">${escapeHtml(item.name || '(unnamed)')}</span><span class="email-muted">${escapeHtml([formatSize(item.size), item.inline ? 'inline' : ''].filter(Boolean).join(' · '))}</span></li>`).join('')}</ul>
    </section>` : '';
  const sender = (email.from_address || '').toLowerCase();
  const route = (email.route || '').toLowerCase();
  const canAllow = event.outcome === 'refused' && sender && !senderAllowed(sender, route);
  const workflow = runsHtml(event);
  return `<div class="email-read-body">
    <div class="email-read-head">
      <p class="email-read-meta">${outcomeBadge(event)}${from ? `<span class="email-meta-item" title="${escapeHtml(email.from || '')}">${escapeHtml(from)}</span>` : ''}${from && to ? '<span class="email-meta-sep" aria-hidden="true">→</span>' : ''}${to ? `<span class="email-meta-item mono" title="${escapeHtml(to)}">${escapeHtml(to)}</span>` : ''}${when ? `<span class="email-meta-item">${when}</span>` : ''}</p>
      <details class="email-technical"><summary>Details</summary><dl>${headers}</dl></details>
      ${workflow ? `<section class="email-workflow" aria-labelledby="email-outcome-heading">
        <h3 id="email-outcome-heading">Workflow</h3>
        <div class="email-workflow-body">${workflow}</div>
      </section>` : ''}
    </div>
    <section class="email-body" aria-labelledby="email-body-heading">
      <h3 id="email-body-heading">Message</h3>
      ${bodyHtml(event)}
    </section>
    ${files}
    <div class="email-read-actions">
      ${canAllow ? `<button id="email-allow-sender" class="dk-button dk-button--primary" type="button" data-address="${escapeHtml(sender)}" data-route="${escapeHtml(route)}">Allow ${escapeHtml(sender)}</button>` : ''}
      <button id="email-replay" class="dk-button dk-button--secondary" type="button">Replay</button>
    </div>
  </div>`;
}

function showReadPane(open) {
  $('#email-read-head').hidden = !open;
  $('#email-read').hidden = !open;
  $('#email-read-empty').hidden = open;
  globalThis.dakitSplit?.show(split(), open ? 'detail' : 'list', { focus: false, resetScroll: false });
}

function renderRead() {
  const panel = $('#email-read');
  showReadPane(Boolean(openInboxId));
  if (!openInboxId) return;
  const event = (detail && detail.inbox_id === openInboxId) ? detail : listedEvent(openInboxId);
  $('#email-read-title').textContent = event ? mailTitle(event) : 'Message';
  if (!event) {
    panel.replaceChildren();
    setSkeleton(panel, true, 'Loading the message…');
    return;
  }
  setSkeleton(panel, false);
  panel.innerHTML = readHtml(event);
  wireEmailFrame(panel, event);
  icons();
}

async function openEmail(inboxId, { updateUrl = true } = {}) {
  const changed = openInboxId !== inboxId;
  openInboxId = inboxId;
  showReceivedTab();
  if (changed) {
    detail = null;
    $('#email-read').scrollTop = 0;
  }
  lastOpened = inboxId;
  if (updateUrl) setMailUrl(inboxId);
  renderMail();
  renderRead();
  const seq = ++detailSeq;
  try {
    const event = (await api(`/api/admin/triggers/inbox/${encodeURIComponent(inboxId)}`)).event || {};
    if (seq !== detailSeq || openInboxId !== inboxId) return;
    detail = { ...event, inbox_id: event.inbox_id || inboxId };
    renderRead();
  } catch (error) {
    if (seq !== detailSeq || openInboxId !== inboxId) return;
    if (!listedEvent(inboxId)) {
      $('#email-read-title').textContent = 'Message not available';
      $('#email-read').innerHTML = `<div class="dk-callout dk-callout--danger" role="alert"><div class="dk-callout__body"><p class="dk-callout__title">This message could not be loaded</p><p>${escapeHtml(error.message)}</p></div></div>`;
    }
  }
}

/* Nothing selected. From Back (phones), the list returns where it was with
   focus on the row it came from; the selection leaves the URL. */
function clearSelection() {
  ++detailSeq;
  openInboxId = null;
  detail = null;
  setMailUrl(null);
  renderMail();
  renderRead();
  const scroller = $('#email-mail-scroll');
  scroller.scrollTop = listScrollTop;
  if (window.matchMedia(DESKTOP).matches || !lastOpened) return;
  const row = [...document.querySelectorAll('#email-mail-list [data-inbox]')].find((item) => item.dataset.inbox === lastOpened);
  if (!row) return;
  const top = row.offsetTop - scroller.offsetTop;
  if (top < scroller.scrollTop || top + row.offsetHeight > scroller.scrollTop + scroller.clientHeight) {
    scroller.scrollTop = Math.max(0, top - scroller.clientHeight / 3);
  }
  row.focus({ preventScroll: true });
}

function pickMail() {
  if (state.view !== 'emails') return;
  const ids = new Set((mail.events || []).map((event) => event.inbox_id));
  const fromUrl = new URLSearchParams(window.location.search).get('mail');
  /* A message the list no longer holds stays open only while the URL
     names it (a deep link, or one reached through Load more). */
  if (openInboxId && !ids.has(openInboxId) && openInboxId !== fromUrl) {
    openInboxId = null;
    detail = null;
  }
  /* An explicit ?mail= deep link always reads on Received. Otherwise the
     Addresses tab stays put, no auto-selecting a hidden row. */
  if (fromUrl) showReceivedTab();
  else if (addressesActive()) { renderRead(); return; }
  /* The URL is the selection, resolved through the detail endpoint whether
     or not the message is on the loaded page. Without one, a desktop opens
     the newest message in place; a phone shows the list. */
  const desktop = window.matchMedia(DESKTOP).matches;
  const id = fromUrl || (desktop ? ((ids.has(openInboxId) && openInboxId) || (mail.events || [])[0]?.inbox_id) : null);
  if (!id) { if (openInboxId) clearSelection(); else renderRead(); return; }
  if (id !== openInboxId) void openEmail(id, { updateUrl: !fromUrl });
  else if (!detail) void openEmail(id, { updateUrl: false });
  else renderRead();
}

export async function fetchMail({ append = false } = {}) {
  if (mail.loading) return;
  mail.loading = true;
  try {
    const params = new URLSearchParams({ connector: 'email', limit: '25' });
    if (FILTERS[mail.filter]) params.set('outcome', FILTERS[mail.filter]);
    if (append && mail.next) params.set('next', mail.next);
    const data = await api(`/api/admin/triggers/inbox?${params}`);
    const fresh = data.events || [];
    mail.events = append && mail.events ? [...mail.events, ...fresh] : fresh;
    mail.next = (data.paging || {}).next || null;
    mail.error = '';
  } catch (error) {
    mail.error = `Could not load received email: ${error.message}`;
    if (!append) mail.next = null;
  } finally {
    mail.loading = false;
  }
  renderMail();
  pickMail();
}

/* Called from the overview refresh: fetch while the page is on screen. */
export function renderReceivedEmail() {
  if (state.view === 'emails') void fetchMail();
  else renderMail();
}

/* ---- addresses and senders -------------------------------------------- */

function routeRule(route) {
  if (!route) return 'any address';
  if (route.equals) return `${route.equals}@`;
  if (route.in) return route.in.map((name) => `${name}@`).join(', ');
  if (route.prefix) return `${route.prefix}*@`;
  if (route.suffix) return `*${route.suffix}@`;
  if (route.contains) return `*${route.contains}*@`;
  if (route.matches || route.regex) return `/${route.matches || route.regex}/`;
  return JSON.stringify(route);
}

const menuId = (text) => String(text).replace(/[^a-z0-9]+/gi, '-').toLowerCase();

function localPart(address) {
  const value = String(address || '').toLowerCase();
  const at = value.indexOf('@');
  return at > 0 ? value.slice(0, at) : value;
}

function normalizeFrom(data) {
  if (Array.isArray(data)) {
    return { default: { mode: 'allowlist', addresses: data }, routes: {}, addresses: data };
  }
  const def = (data && data.default) || { mode: 'allowlist', addresses: (data && data.addresses) || [] };
  return {
    default: { mode: def.mode || 'allowlist', addresses: def.addresses || [] },
    routes: (data && data.routes) || {},
    addresses: def.addresses || [],
  };
}

function resolvePolicy(route) {
  const named = route && (fromPolicy.routes || {})[route];
  if (named) return { ...named, inherited: false, route };
  const def = fromPolicy.default || { mode: 'allowlist', addresses: fromPolicy.addresses || [] };
  return { mode: def.mode || 'allowlist', addresses: def.addresses || [], inherited: true, route: route || '' };
}

function senderAllowed(sender, route) {
  const policy = resolvePolicy(route);
  if (policy.mode === 'anyone') return true;
  return (policy.addresses || []).some((item) => String(item).toLowerCase() === sender);
}

function senderChip(route) {
  const policy = resolvePolicy(route);
  if (policy.mode === 'anyone') return 'anyone';
  const count = (policy.addresses || []).length;
  return count === 1 ? '1 sender' : `${count} senders`;
}

function addressItem({ label, kind = '', copy = '', handlers, route = '' }) {
  const off = handlers.filter((handler) => handler.status && handler.status !== 'enabled').length;
  const chips = [];
  if (kind) chips.push(`<span class="muted-cell">${escapeHtml(kind)}</span>`);
  else chips.push(`<span class="muted-cell">${escapeHtml(senderChip(route))}</span>`);
  return sourceRow({
    attrs: `data-email-select="${escapeHtml(route)}"`,
    selected: Boolean(route) && selectedKey === route,
    /* The address itself is the copy button: one target, the icon says so. */
    name: `<span class="source-name-text">${escapeHtml(label)}</span>${copy ? '<i data-lucide="copy" aria-hidden="true"></i>' : ''}`,
    nameClass: copy ? 'email-copy' : '',
    nameAttrs: copy ? `data-copy="${escapeHtml(copy)}" aria-label="Copy ${escapeHtml(copy)}"` : 'disabled',
    nameTitle: copy ? `Copy ${copy}` : label,
    status: chips.join(''),
    /* Each workflow the address starts opens from the row menu. */
    tools: handlers.length ? `<button class="icon-button row-more" type="button" popovertarget="email-menu-${escapeHtml(menuId(label))}" aria-label="Workflows for ${escapeHtml(label)}" title="Open a workflow"><i data-lucide="more-horizontal" aria-hidden="true"></i></button>
      <div id="email-menu-${escapeHtml(menuId(label))}" class="row-menu" popover aria-label="Workflows for ${escapeHtml(label)}">${handlers.map((handler) =>
        `<button type="button" class="row-menu-item email-workflow" data-workflow="${escapeHtml(handler.workflow)}" title="${escapeHtml(handler.workflow)}">Open ${escapeHtml(workflowName(handler.workflow))}</button>`).join('')}</div>` : '',
    lines: [
      handlers.length
        ? `<span>Starts ${workflowNames(handlers.map((handler) => handler.workflow))}</span>${off ? ` <span class="muted-cell">(${off} off)</span>` : ''}`
        : '<span class="status warn"><span class="status-dot" aria-hidden="true"></span>Starts no workflow</span>',
    ],
  });
}

function addressRoutes() {
  return (config.addresses || []).map((address) => localPart(address.address)).filter(Boolean);
}

function chooseSelection() {
  const routes = addressRoutes();
  if (selectedKey === null) {
    selectedKey = routes[0] || '';
    return;
  }
  if (selectedKey && !routes.includes(selectedKey)) selectedKey = routes[0] || '';
}

function renderAddressList() {
  chooseSelection();
  const addresses = config.addresses || [];
  const subscriptions = config.subscriptions || [];
  const watchers = config.watchers || [];
  const items = [
    ...addresses.map((address) => addressItem({
      label: address.address, copy: address.address, handlers: address.handlers || [],
      route: localPart(address.address),
    })),
    ...subscriptions.map((handler) => addressItem({
      label: routeRule((handler.filters || {}).route), kind: 'pattern', handlers: [handler],
    })),
    ...watchers.map((handler) => addressItem({
      label: handler.event === 'complaint.received' ? 'complaint reports' : 'bounce reports',
      kind: handler.event === 'complaint.received' ? 'complaints' : 'bounces',
      handlers: [handler],
    })),
  ];
  $('#email-addresses').innerHTML = items.join('');
  $('#email-addresses').hidden = items.length === 0;
  $('#email-empty').hidden = items.length > 0 || Boolean(config.error);
}

function bindSenderRemoves() {
  $$('.sender-remove').forEach((button) => button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      await removeSender(button.dataset.address);
    } catch (error) { notice(error.message, true); }
    finally { button.disabled = false; }
  }));
}

function renderSenderList(addresses) {
  const list = $('#email-from-list');
  const items = addresses || [];
  list.innerHTML = items.map((address) => `<li class="source-row sender-row">
    <div class="source-head">
      <span class="mono sender-address" title="${escapeHtml(address)}">${escapeHtml(address)}</span>
      <button class="icon-button sender-remove" type="button" data-address="${escapeHtml(address)}" aria-label="Remove ${escapeHtml(address)}" title="Remove sender"><i data-lucide="x"></i></button>
    </div>
  </li>`).join('') || '<li class="source-row sender-empty">No senders yet. Every incoming message is refused until one is added.</li>';
  bindSenderRemoves();
}

function renderSenderPanel() {
  const policy = resolvePolicy(selectedKey || '');
  const named = Boolean(selectedKey);
  const anyone = policy.mode === 'anyone';
  $('#email-from-title').textContent = named ? `Who can write to ${selectedKey}@` : 'Default senders';
  const note = $('#email-from-note');
  note.textContent = named
    ? 'Mail from anyone else is refused before any workflow runs.'
    : 'Used when an address has no sender policy of its own. Mail from anyone else is refused.';
  note.hidden = anyone;
  $('#email-from-mode').hidden = !named;
  $$('#email-from-mode [data-from-mode]').forEach((button) => {
    const on = button.dataset.fromMode === (anyone ? 'anyone' : 'allowlist');
    button.setAttribute('aria-checked', String(on));
    button.tabIndex = on ? 0 : -1;
  });
  $('#email-from-anyone').hidden = !anyone;
  $('#email-from-list').hidden = anyone;
  $('#email-from-add').hidden = anyone;
  if (!anyone) renderSenderList(policy.addresses || []);
}

async function removeSender(address) {
  const route = selectedKey || '';
  if (route && !(fromPolicy.routes || {})[route]) {
    await api('/api/admin/email-from', { method: 'POST', body: JSON.stringify({ route, mode: 'allowlist' }) });
  }
  const params = new URLSearchParams({ address });
  if (route) params.set('route', route);
  await api(`/api/admin/email-from?${params}`, { method: 'DELETE' });
  await refresh();
}

function selectAddress(key) {
  selectedKey = key || '';
  $$('#email-addresses .source-row').forEach((row) => {
    const route = row.dataset.emailSelect || '';
    row.classList.toggle('is-selected', Boolean(route) && route === selectedKey);
  });
  renderSenderPanel();
}

export function renderEmails(data) {
  whenMenusClosed($('.view[data-page="emails"]'), () => renderEmailsNow(data));
}

function renderEmailsNow(data) {
  config = data || {};
  $('#email-domain-hint').textContent = config.domain ? `*@${config.domain}` : 'the receiving domain';
  $('#email-load-error').textContent = config.error || '';
  $('#email-load-error').hidden = !config.error;
  renderAddressList();
  renderSenderPanel();
  if (mail.events && mail.events.length === 0) renderMail();
  icons();
}

export function renderEmailFrom(data) {
  fromPolicy = normalizeFrom(data);
  whenMenusClosed($('.view[data-page="emails"]'), () => {
    renderAddressList();
    renderSenderPanel();
    icons();
  });
}

/* ---- events ----------------------------------------------------------- */

$('#email-from-add').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const address = form.address.value.trim();
  if (!address) return;
  const body = { address };
  if (selectedKey) body.route = selectedKey;
  try {
    await api('/api/admin/email-from', { method: 'POST', body: JSON.stringify(body) });
    form.reset();
    await refresh();
  } catch (error) { notice(error.message, true); }
});

$('#email-from-mode').addEventListener('click', async (event) => {
  const button = event.target.closest('[data-from-mode]');
  if (!button || !selectedKey) return;
  try {
    await api('/api/admin/email-from', {
      method: 'POST',
      body: JSON.stringify({ route: selectedKey, mode: button.dataset.fromMode }),
    });
    await refresh();
  } catch (error) { notice(error.message, true); }
});

$('#email-filter-chips').addEventListener('click', (event) => {
  const button = event.target.closest('[data-email-filter]');
  if (!button) return;
  if (mail.filter === button.dataset.emailFilter && mail.events) return;
  mail.filter = button.dataset.emailFilter;
  mail.events = null;
  mail.next = null;
  openInboxId = null;
  detail = null;
  setMailUrl(null);
  renderMail();
  renderRead();
  void fetchMail();
});

$('#email-mail-more').addEventListener('click', () => fetchMail({ append: true }));

$('.view[data-page="emails"]').addEventListener('click', async (event) => {
  const back = event.target.closest('.email-back');
  if (back) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const url = new URL(window.location.href);
    url.searchParams.delete('mail');
    history.pushState(null, '', url);
    clearSelection();
    return;
  }
  const replay = event.target.closest('#email-replay');
  if (replay) {
    if (!openInboxId) return;
    openReplayConfirm(openInboxId, async () => { await fetchMail(); });
    return;
  }
  const allow = event.target.closest('#email-allow-sender');
  if (allow) {
    const address = allow.dataset.address;
    if (!address) return;
    const body = { address };
    if (allow.dataset.route) body.route = allow.dataset.route;
    allow.disabled = true;
    try {
      await api('/api/admin/email-from', { method: 'POST', body: JSON.stringify(body) });
      notice(`Allowed ${address}. Replay the message to run it now.`);
      await refresh();
      if (openInboxId) renderRead();
    } catch (error) {
      notice(error.message, true);
      allow.disabled = false;
    }
    return;
  }
  const run = event.target.closest('.email-run');
  if (run) { event.stopPropagation(); void openRun(run.dataset.run, run); return; }
  const workflow = event.target.closest('.email-workflow');
  if (workflow) { void openDesigner(workflow.dataset.workflow); return; }
  const source = event.target.closest('#email-addresses .source-row');
  if (source && !event.target.closest('.row-more, .row-menu')) {
    selectAddress(source.dataset.emailSelect || '');
  }
  const copy = event.target.closest('.email-copy');
  if (copy) {
    try {
      await navigator.clipboard.writeText(copy.dataset.copy);
      notice(`Copied ${copy.dataset.copy}`);
    } catch (_) { notice('Copy is not available here; select the address instead.', true); }
    return;
  }
  const row = event.target.closest('a.email-item[data-inbox]');
  if (row && !(event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0)) {
    event.preventDefault();
    listScrollTop = $('#email-mail-scroll').scrollTop;
    setMailUrl(row.dataset.inbox, { push: true });
    void openEmail(row.dataset.inbox, { updateUrl: false });
    globalThis.dakitSplit?.show(split(), 'detail'); // a phone moves focus to the subject
  }
});

/* Entering the page (tab click, back/forward) loads fresh mail. */
document.addEventListener('click', (event) => {
  if (event.target.closest('a[data-view="emails"]')) void fetchMail();
});
window.addEventListener('popstate', () => {
  if (state.view === 'emails') void fetchMail();
});

$('#email-filter-chips').innerHTML = filterSegments(CHIPS, mail.filter, 'email-filter');
document.addEventListener('dapier:workflows-loaded', () => { if (mail.events) renderMail(); renderEmails(config); });
