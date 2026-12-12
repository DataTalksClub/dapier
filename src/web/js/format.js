/* Formatting helpers: escaping, status pills, one timestamp family. */
export const pad2 = (value) => String(value).padStart(2, '0');

export function escapeHtml(value) {
  const element = document.createElement('span');
  element.textContent = value == null ? '' : String(value);
  return element.innerHTML;
}

/* One status vocabulary across pages (sentence case): On/Off for
   switchable things, Succeeded/Failed/Running/Delayed/Fixed for runs,
   Active/Revoked for tokens, Set up/Not set up for configuration. A
   caller's labels win; anything unmapped is sentence-cased. */
const STATUS_LABELS = {
  completed: 'Succeeded',
  succeeded: 'Succeeded',
  failed: 'Failed',
  error: 'Failed',
  timed_out: 'Timed out',
  interrupted: 'Interrupted',
  running: 'Running',
  processing: 'Running',
  stalled: 'Stalled',
  queued: 'Queued',
  delayed: 'Delayed',
  cancelled: 'Cancelled',
  skipped: 'Skipped',
  reused: 'Reused',
  enabled: 'On',
  disabled: 'Off',
  active: 'Active',
  offline: 'Offline',
  revoked: 'Revoked',
  configured: 'Set up',
  missing: 'Not set up',
  connected: 'Connected',
  expired: 'Needs reconnect',
  expiring: 'Expiring',
  ready: 'Ready',
  draft: 'Draft',
  'auto-paused': 'Auto-paused',
};

export function sentenceCase(value) {
  const text = String(value == null ? '' : value).replace(/[_]+/g, ' ').trim();
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
}

export function statusLabel(status) {
  const value = String(status || 'unknown');
  return STATUS_LABELS[value] || sentenceCase(value);
}

function statusKind(value) {
  return ['completed', 'succeeded', 'reused', 'connected', 'configured', 'enabled', 'active'].includes(value) ? 'ok'
    : ['processing', 'running', 'ready', 'queued', 'delayed'].includes(value) ? 'run'
    : ['failed', 'timed_out', 'interrupted', 'error', 'expired', 'stalled', 'auto-paused'].includes(value) ? 'err'
    : ['expiring', 'missing_scopes'].includes(value) ? 'warn'
    : 'off';
}

export function statusLine(status, labels, title) {
  const value = String(status || 'unknown');
  const text = (labels || {})[value] || statusLabel(value);
  const tip = title ? ` title="${escapeHtml(title)}"` : '';
  return `<span class="status ${statusKind(value)}"${tip}><span class="status-dot" aria-hidden="true"></span>${escapeHtml(text)}</span>`;
}

/* The dot alone, its word kept for screen readers (dense one-line cells
   that pair the dot with a date). */
export function statusDot(status, title) {
  const value = String(status || 'unknown');
  const tip = title ? ` title="${escapeHtml(title)}"` : '';
  return `<span class="status ${statusKind(value)}"${tip}><span class="status-dot" aria-hidden="true"></span><span class="visually-hidden">${escapeHtml(statusLabel(value))}</span></span>`;
}

/* Run rows know more than their status word: the API flags a run stalled
   when its only open steps are ones no worker holds anymore (the lease —
   the engine's own liveness marker — has expired on each of them), and a
   failure carries its recorded error. Show the honest word and put the
   reason on hover. */
export function runStatusTitle(run) {
  if (run && run.stalled) {
    const at = run.stalled_step ? ` at ${run.stalled_step}` : '';
    const when = run.stalled_since
      ? ` Progress stopped ${formatTimestamp(run.stalled_since) || run.stalled_since}.` : '';
    return `The worker stopped mid-step${at} and nothing will resume it. Replay the run to continue.${when}`;
  }
  if (run && run.status === 'failed' && run.error) return String(run.error);
  return '';
}

export function runStatusLine(run, labels) {
  return statusLine(run && run.stalled ? 'stalled' : (run ? run.status : 'unknown'),
    labels, runStatusTitle(run));
}

export function runStatusDot(run) {
  return statusDot(run && run.stalled ? 'stalled' : (run ? run.status : 'unknown'),
    runStatusTitle(run));
}

/* A failure that no longer needs action. The run keeps its status pill
   (a fixed run still reads "failed" in history); this rides next to it so
   the actionable failures stand out from the retired ones. The tooltip
   says why it stopped being a problem, and when. */
export function resolvedLine(run) {
  if (!run || !run.resolved) return '';
  const why = run.resolved_reason === 'acknowledged'
    ? 'Marked fixed by an operator. It stays in history but is no longer a problem.'
    : 'Recovered: a later run of this workflow completed, so this failure no longer needs action.';
  const at = run.resolved_at ? ` Fixed ${formatTimestamp(run.resolved_at)}.` : '';
  return `<span class="status ok" title="${escapeHtml(why + at)}"><span class="status-dot" aria-hidden="true"></span>Fixed</span>`;
}

/* Trigger events in operator words ("Email received"), not the connector's
   machine pair ("email · message.received"). Unmapped pairs read as the
   connector name plus the event's words. */
const TRIGGER_EVENT_LABELS = {
  'email.message.received': 'Email received',
  'email.bounce': 'Email bounced',
  'email.complaint': 'Email complaint',
  'webhook.request.received': 'Webhook request',
  'google-drive.file.created': 'Drive file created',
  'dropbox.file.created': 'Dropbox file created',
  'renderer.job.completed': 'Render finished',
  'telegram.channel_post.received': 'Telegram channel post',
  'telegram.message.received': 'Telegram message',
  'youtube.video.published': 'YouTube video published',
  'zoom.recording.completed': 'Zoom recording ready',
  'schedule.tick': 'Schedule',
  'custom.received': 'Custom event',
};
const CONNECTOR_NAMES = {
  'google-drive': 'Drive', youtube: 'YouTube', github: 'GitHub', aws: 'AWS', http: 'HTTP',
};

export function connectorName(connector) {
  const key = String(connector || '');
  return CONNECTOR_NAMES[key] || sentenceCase(key.replace(/-/g, ' '));
}

export function triggerEventLabel(connector, event) {
  if (!connector) return 'No trigger';
  const key = `${connector}.${event || ''}`;
  if (TRIGGER_EVENT_LABELS[key]) return TRIGGER_EVENT_LABELS[key];
  const words = String(event || '').replace(/[._]+/g, ' ').replace(/\breceived\b/, '').trim();
  return `${connectorName(connector)}${words ? ` ${words}` : ''}`;
}

export function triggerLabel(workflow) {
  const trigger = workflow.trigger;
  if (!trigger || !trigger.connector) return 'No trigger yet';
  const base = `${trigger.connector} · ${trigger.event}`;
  const extra = (workflow.triggerCount || 1) - 1;
  return extra > 0 ? `${base} +${extra}` : base;
}

/* One timestamp family everywhere: YYYY-MM-DD HH:MM (24h) in Europe/Berlin.
   Relative wording ("4 min ago") is only ever a tooltip, never the cell. */
export const TIME_ZONE = 'Europe/Berlin';
function toDate(value) {
  return /^\d+$/.test(String(value)) ? new Date(Number(value) * 1000) : new Date(value);
}

const BERLIN_PARTS = new Intl.DateTimeFormat('en-GB', {
  timeZone: TIME_ZONE, year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});

function berlin(value) {
  if (value == null || value === '') return null;
  const date = toDate(value);
  if (Number.isNaN(date.getTime())) return null;
  const parts = Object.fromEntries(BERLIN_PARTS.formatToParts(date).map((part) => [part.type, part.value]));
  return { date: `${parts.year}-${parts.month}-${parts.day}`, time: `${parts.hour}:${parts.minute}` };
}

export function formatTimestamp(value) {
  if (value == null || value === '') return null;
  const parts = berlin(value);
  return parts ? `${parts.date} ${parts.time}` : String(value);
}

export const formatClock = (value) => berlin(value)?.time ?? '';
export const formatDay = (value) => berlin(value)?.date ?? '';

/* "4 min ago" — tooltip wording next to the absolute time. */
export function relativeAgo(value) {
  if (value == null || value === '') return '';
  const then = toDate(value).getTime();
  if (Number.isNaN(then)) return '';
  const seconds = Math.round((Date.now() - then) / 1000);
  const future = seconds < 0;
  const abs = Math.abs(seconds);
  const unit = abs < 60 ? null : abs < 3600 ? [Math.round(abs / 60), 'min']
    : abs < 172800 ? [Math.round(abs / 3600), 'h'] : [Math.round(abs / 86400), 'days'];
  if (!unit) return 'just now';
  return future ? `in ${unit[0]} ${unit[1]}` : `${unit[0]} ${unit[1]} ago`;
}

/* The tooltip for any timestamp cell: relative first, zone named. */
export const timeTitle = (value) => {
  const stamp = formatTimestamp(value);
  return stamp ? `${relativeAgo(value)} · ${stamp} ${TIME_ZONE}` : '';
};

/* Step timing: sub-second stays in ms, everything else in seconds. */
export function formatDuration(ms) {
  if (ms == null || ms === '') return null;
  const value = Number(ms);
  if (Number.isNaN(value)) return String(ms);
  return value < 1000 ? `${Math.round(value)}ms` : `${(value / 1000).toFixed(value < 10000 ? 2 : 1)}s`;
}

/* Machine data (step input/output) as one escaped JSON block, keys picked
   out so the eye can follow structure. */
export function jsonBlock(value) {
  if (value == null || value === '') return '';
  let text;
  try {
    text = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  } catch (_) {
    text = String(value);
  }
  const html = escapeHtml(text).replace(/("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b/g, (match, str, colon, literal) => {
    if (str) return colon ? `<span class="j-key">${str}</span>${colon}` : `<span class="j-str">${str}</span>`;
    return `<span class="j-lit">${literal}</span>`;
  });
  return `<pre class="json-block">${html}</pre>`;
}

/* Human layer over machine data: the informative fields flattened to dotted
   paths (nested objects become one row each), long strings collapsed to one
   line and truncated, the untouched JSON stays one click away below. */
const DIGEST_ROWS = 10;
const DIGEST_DEPTH = 3;
const DIGEST_TEXT = 160;

/* Fields that only add noise at digest level: nulls, empty strings, empty
   objects. Zero and false stay since they usually are the answer. */
function emptyish(value) {
  return value === null || value === undefined || value === '' ||
    (typeof value === 'object' && !Array.isArray(value) && !Object.keys(value).length);
}

/* Most informative first: real text and meaningful flags outrank numbers,
   id-shaped keys (`*_id`, `id`) sink: they are machine bookkeeping. Depth
   nudges toward near-root fields; equal scores keep their natural order. */
const ID_KEY = /(^|_)(id|ids)$|_id$/;

function leafScore(path, value, text) {
  let score;
  if (typeof value === 'boolean') score = value ? 26 : 18;
  else if (typeof value === 'number') score = 12;
  else score = 30 + Math.min(20, text.length / 12);
  if (typeof value !== 'object' && ID_KEY.test(path.split('.').pop())) score -= 25;
  return score - path.split('.').length * 2;
}

function digestRows(value) {
  const rows = [];
  const walk = (node, path, depth) => {
    if (node === null || typeof node !== 'object') {
      const text = typeof node === 'string'
        ? node.replace(/\s+/g, ' ').trim().slice(0, DIGEST_TEXT) + (node.length > DIGEST_TEXT ? '…' : '')
        : String(node);
      rows.push([path, text, leafScore(path, node, text)]);
      return;
    }
    const entries = Array.isArray(node)
      ? node.map((item, index) => [String(index), item])
      : Object.entries(node);
    if (depth >= DIGEST_DEPTH || !entries.some(([, item]) => !emptyish(item))) {
      const text = Array.isArray(node) ? `[${entries.length} items]` : `{${entries.length} keys}`;
      rows.push([path, text, 16]);
      return;
    }
    for (const [key, item] of entries) {
      if (!emptyish(item)) walk(item, path ? `${path}.${key}` : key, depth + 1);
    }
  };
  walk(value, '', 0);
  return rows.sort((a, b) => b[2] - a[2]).map(([key, text]) => [key, text]);
}

/* Render one data payload: digest first, raw JSON in a collapsed <details>
   (open for failed steps, where the detail is the point). '' when there is
   nothing to show, so callers can fall back to their Empty note. */
export function dataBlock(value, { openRaw = false } = {}) {
  if (value == null || value === '') return '';
  if (typeof value === 'object' && !Array.isArray(value) && !Object.keys(value).length) return '';
  const rows = digestRows(value);
  const digest = rows.slice(0, DIGEST_ROWS).map(([key, text]) => key
    ? `<div><dt>${escapeHtml(key)}</dt><dd>${escapeHtml(text)}</dd></div>`
    : `<div class="json-digest-solo"><dd>${escapeHtml(text)}</dd></div>`).join('') +
    (rows.length > DIGEST_ROWS
      ? `<div class="json-digest-rest"><dd>+ ${rows.length - DIGEST_ROWS} more fields (see raw JSON)</dd></div>`
      : '');
  return `${digest ? `<dl class="json-digest">${digest}</dl>` : ''}
    <details class="json-raw"${openRaw ? ' open' : ''}><summary>Show raw JSON</summary>${jsonBlock(value)}</details>`;
}

export function configRows(config) {
  const entries = Object.entries(config).filter(([key]) => key !== 'id' && key !== 'type');
  if (!entries.length) return '<p class="detail-muted">No parameters.</p>';
  return `<dl class="detail-list">${entries.map(([key, value]) => {
    const text = typeof value === 'object' && value !== null ? JSON.stringify(value, null, 2) : String(value);
    return `<div><dt>${escapeHtml(key)}</dt><dd><pre>${escapeHtml(text)}</pre></dd></div>`;
  }).join('')}</dl>`;
}
