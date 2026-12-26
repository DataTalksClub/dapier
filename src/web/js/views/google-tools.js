/* Console dialog for shared operator APIs. */
import { api } from '../api.js';
import { escapeHtml } from '../format.js';

// Labels, routes and example parameters only; validation and writes belong to the API.
const OPERATIONS = {
  gmail: [
    ['List messages', 'GET', 'messages', {max: 25}],
    ['Search messages', 'GET', 'messages', {q: 'is:unread', max: 25}],
    ['Read message', 'GET', 'messages/{message_id}', {}],
    ['Download attachment', 'GET', 'messages/{message_id}/attachments/{attachment_id}', {}],
    ['List threads', 'GET', 'threads', {max: 25}],
    ['Read thread', 'GET', 'threads/{thread_id}', {}],
    ['List labels', 'GET', 'labels', {}],
    ['Change labels or status', 'POST', 'messages/{message_id}/modify', {mark_read: true}],
    ['Create draft', 'POST', 'drafts', {to: '', subject: '', text: ''}],
    ['Update draft', 'PUT', 'drafts/{draft_id}', {text: ''}],
    ['List drafts', 'GET', 'drafts', {max: 25}],
    ['Read draft', 'GET', 'drafts/{draft_id}', {}],
    ['Delete draft', 'DELETE', 'drafts/{draft_id}', {}],
    ['Send draft', 'POST', 'drafts/{draft_id}/send', {}],
    ['Send email', 'POST', 'send', {to: '', subject: '', text: ''}],
    ['Reply directly', 'POST', 'reply', {message_id: '', text: '', reply_all: false}],
    ['Create reply draft', 'POST', 'reply', {message_id: '', text: '', reply_all: false, draft: true}],
    ['Reply from a different account', 'POST', 'reply/cross-account', {source_account: '', message_id: '', text: '', html: '', preview: true}],
  ],
  gdrive: [
    ['Search or list files', 'GET', 'files', {max: 25}],
    ['File metadata', 'GET', 'files/{file_id}', {}],
    ['Download or export', 'GET', 'files/{file_id}/content', {}],
    ['Upload file', 'POST', 'files', {name: ''}],
    ['Update file', 'PATCH', 'files/{file_id}', {name: ''}],
    ['Create folder', 'POST', 'folders', {name: ''}],
    ['Copy file', 'POST', 'files/{file_id}/copy', {name: ''}],
    ['Move file', 'POST', 'files/{file_id}/move', {add_parent: '', remove_parent: ''}],
    ['Share file', 'POST', 'files/{file_id}/share', {role: 'reader', share_type: 'user', email_address: ''}],
    ['Trash file', 'POST', 'files/{file_id}/trash', {permanent: false}],
    ['Restore file', 'POST', 'files/{file_id}/restore', {}],
  ],
  gdocs: [
    ['Read document structure', 'GET', 'documents/{document_id}', {}],
    ['Edit document', 'POST', 'documents/{document_id}/batch-update', {required_revision_id: '', requests: []}],
  ],
  calendar: [
    ['List calendars', 'GET', 'calendars', {max: 25}],
    ['Search or list events', 'GET', 'events', {time_min: '', time_max: '', max: 25}],
    ['Read event', 'GET', 'events/{event_id}', {}],
    ['Free / busy', 'POST', 'freebusy', {calendar_ids: ['primary'], time_min: '', time_max: ''}],
    ['Create event', 'POST', 'events', {summary: '', start: '', end: '', send_updates: 'none'}],
    ['Update event', 'PATCH', 'events/{event_id}', {summary: '', send_updates: 'none'}],
    ['Delete event', 'DELETE', 'events/{event_id}', {send_updates: 'none'}],
  ],
  gsc: [
    ['List sites', 'GET', 'sites', {}],
    ['Query search analytics', 'POST', 'query', {site_url: 'sc-domain:datatalks.club', start_date: '', end_date: '', dimensions: ['query'], row_limit: 100}],
    ['List sitemaps', 'GET', 'sitemaps', {site_url: 'sc-domain:datatalks.club'}],
    ['Submit sitemap', 'POST', 'sitemaps/submit', {site_url: 'sc-domain:datatalks.club', feedpath: 'https://datatalks.club/sitemap.xml'}],
    ['Inspect URL', 'POST', 'inspect', {site_url: 'sc-domain:datatalks.club', inspection_url: ''}],
  ],
  'google-ads': [
    ['List accessible customer IDs', 'GET', 'customers', {}],
    ['Generate keyword ideas', 'POST', 'ideas', {customer_id: '', keywords: ['data engineering course'], page_size: 100}],
    ['Read historical keyword metrics', 'POST', 'metrics', {customer_id: '', keywords: ['data engineering course']}],
  ],
  meta: [
    ['Verify token and show identity', 'GET', 'whoami', {}],
    ['List ad accounts', 'GET', 'accounts', {limit: 25}],
    ['List datasets and pixels', 'GET', 'datasets', {ad_account_id: '', limit: 25}],
    ['List campaigns', 'GET', 'campaigns', {ad_account_id: '', limit: 25}],
    ['List ad sets', 'GET', 'adsets', {ad_account_id: '', limit: 25}],
    ['List ads', 'GET', 'ads', {ad_account_id: '', limit: 25}],
    ['List custom audiences', 'GET', 'audiences', {ad_account_id: '', limit: 25}],
    ['Create custom audience', 'POST', 'audiences', {ad_account_id: '', name: '', customer_file_source: 'USER_PROVIDED_ONLY'}],
    ['Upload audience email hashes', 'POST', 'audience-upload', {audience_id: ''}],
    ['Create paused campaign', 'POST', 'campaigns', {ad_account_id: '', name: '', objective: 'OUTCOME_TRAFFIC', special_ad_categories: []}],
    ['Create paused ad set', 'POST', 'adsets', {ad_account_id: '', name: '', campaign_id: '', billing_event: 'IMPRESSIONS', optimization_goal: 'LINK_CLICKS', targeting: {}}],
    ['Create paused ad', 'POST', 'ads', {ad_account_id: '', name: '', adset_id: '', creative: {creative_id: ''}}],
  ],
};

const SERVICE_LABELS = {
  gmail: 'Gmail',
  gdrive: 'Drive',
  gdocs: 'Docs',
  calendar: 'Calendar',
  gsc: 'Search Console',
  'google-ads': 'Google Ads Keyword Planner',
};

const SERVICE_HINTS = {
  gmail: 'For a cross-account reply, select the sender connection and enter the parent mailbox in source_account. Apply with preview set to true to check the reply without sending.',
  calendar: 'Calendar notifications default to none. Set send_updates to notify guests.',
  'google-ads': 'Use List accessible customer IDs to find your Ads account. Set language and geo_target_ids to Google criterion IDs to narrow estimates. To fetch more ideas, pass nextPageToken from the result as page_token.',
};

function bytes64(bytes) {
  let text = '';
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text);
}

export function openGoogleTools(connection, serviceId) {
  openTools(connection, serviceId, {title: 'Google tools', labels: SERVICE_LABELS});
}

export function openMetaTools() {
  openTools({connection_id: 'meta'}, 'meta', {title: 'Meta Ads', labels: {meta: 'Meta Ads'}});
}

function openTools(connection, serviceId, {title, labels}) {
  const isMeta = serviceId === 'meta';
  document.getElementById('google-tools-dialog')?.remove();
  const dialog = document.createElement('dialog');
  dialog.id = 'google-tools-dialog';
  dialog.className = 'dk-dialog';
  dialog.setAttribute('aria-labelledby', 'google-tools-title');
  dialog.innerHTML = `<div class="dialog-head dk-dialog__head"><h2 id="google-tools-title">${title}</h2></div>
    <div class="dialog-body dk-dialog__body">
      ${isMeta ? '' : `<p>${escapeHtml(connection.verified_account_id || connection.connection_id)}</p>`}
      <label ${isMeta ? 'hidden' : ''}>Service<select name="service">${Object.entries(labels).map(([id, label]) =>
        `<option value="${id}">${label}</option>`).join('')}</select></label>
      <label>Operation<select name="operation"></select></label>
      <div data-ids></div>
      <label>Parameters (JSON)<textarea name="parameters" rows="9" spellcheck="false"></textarea></label>
      <label data-files>${isMeta ? 'File with one SHA-256 email hash per line' : 'Files'}<input name="files" type="file" ${isMeta ? '' : 'multiple'}></label>
      <p class="sub" data-hint></p>
      <p class="form-error" role="alert"></p><pre data-result></pre>
    </div>
    <div class="dialog-actions dk-dialog__foot"><button class="dk-button dk-button--secondary" data-close>Close</button>${isMeta ? '' : '<button class="dk-button dk-button--secondary" data-preview>Preview</button>'}<button class="dk-button dk-button--primary" data-run>Fetch</button></div>`;
  document.body.append(dialog);
  const find = (selector) => dialog.querySelector(selector);
  const service = find('[name=service]');
  const operation = find('[name=operation]');
  const parameters = find('[name=parameters]');
  const result = find('[data-result]');
  const error = find('[role=alert]');
  const run = find('[data-run]');
  const toolService = serviceId === 'drive' ? 'gdrive' : serviceId === 'docs' ? 'gdocs' : serviceId;
  if (Object.hasOwn(OPERATIONS, toolService)) service.value = toolService;
  const selected = () => OPERATIONS[service.value][Number(operation.value)];
  function chooseOperation() {
    const [, method, path, example] = selected();
    parameters.value = JSON.stringify(example, null, 2);
    find('[data-ids]').innerHTML = [...path.matchAll(/\{(\w+)\}/g)].map((m) =>
      `<label>${escapeHtml(m[1].replaceAll('_', ' '))}<input data-key="${m[1]}" required></label>`).join('');
    find('[name=files]').value = '';
    find('[data-files]').hidden = !(service.value === 'gmail' && ['send', 'reply', 'reply/cross-account', 'drafts', 'drafts/{draft_id}'].includes(path) && method !== 'GET')
      && !(service.value === 'gdrive' && ['POST', 'PATCH'].includes(method) && ['files', 'files/{file_id}'].includes(path))
      && !(isMeta && path === 'audience-upload');
    run.textContent = method === 'GET' || path === 'freebusy' || (['gsc', 'google-ads'].includes(service.value) && path !== 'sitemaps/submit') ? 'Fetch' : 'Apply';
    result.textContent = '';
    error.textContent = '';
  }
  function chooseService() {
    operation.innerHTML = OPERATIONS[service.value].map(([label], i) => `<option value="${i}">${escapeHtml(label)}</option>`).join('');
    find('[data-hint]').textContent = SERVICE_HINTS[service.value]
      || (isMeta ? 'Pass the after cursor to continue a listing. Ad objects are created paused.'
        : 'List responses may include next_page_token. Pass it as page_token to continue.');
    chooseOperation();
  }
  async function request() {
    const [, method, template] = selected();
    let path = template;
    for (const input of dialog.querySelectorAll('[data-key]')) {
      if (!input.reportValidity()) throw new Error('Fill in the resource ID.');
      path = path.replace(`{${input.dataset.key}}`, encodeURIComponent(input.value));
    }
    const fields = JSON.parse(parameters.value);
    if (!fields || typeof fields !== 'object' || Array.isArray(fields)) throw new Error('Parameters must be a JSON object.');
    const body = isMeta ? fields : {...fields, account: connection.connection_id};
    if (!find('[data-files]').hidden) {
      const files = Array.from(find('[name=files]').files);
      if (isMeta) {
        if (files.length !== 1) throw new Error('Choose a file of email hashes.');
        body.hashes = (await files[0].text()).split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
      } else if (service.value === 'gmail' && files.length) {
        body.attachments = await Promise.all(files.map(async (f) => ({filename: f.name, mime_type: f.type,
          content_b64: bytes64(new Uint8Array(await f.arrayBuffer()))})));
      } else if (service.value === 'gdrive' && files.length) {
        if (files.length !== 1) throw new Error('Choose one Drive file.');
        body.content_b64 = bytes64(new Uint8Array(await files[0].arrayBuffer()));
        body.mime_type = files[0].type || 'application/octet-stream';
      }
    }
    const url = `/api/admin/${service.value}/${path}`;
    return method === 'GET' || method === 'DELETE'
      ? {method, url: `${url}?${new URLSearchParams(body)}`, ...(method === 'DELETE' ? {body} : {})}
      : {method, url, body};
  }
  async function execute(preview) {
    error.textContent = '';
    try {
      const currentService = service.value;
      const req = await request();
      if (preview) {
        const {content_b64, attachments, ...fields} = req.body || {};
        result.textContent = JSON.stringify({...req, body: req.body ? {...fields,
          ...(content_b64 !== undefined ? {content_b64: '(file bytes)'} : {}),
          ...(attachments ? {attachments: attachments.map(({content_b64: _bytes, ...a}) => a)} : {})} : undefined}, null, 2);
        return;
      }
      run.disabled = true;
      const data = await api(req.url, {method: req.method, ...(req.body ? {body: JSON.stringify(req.body)} : {})});
      if (data.data_b64 !== undefined) {
        const binary = atob(data.data_b64.replaceAll('-', '+').replaceAll('_', '/'));
        const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], {type: data.mime_type || 'application/octet-stream'}));
        const link = document.createElement('a');
        link.href = url;
        link.download = (data.name || 'attachment').split(/[\\/]/).pop();
        link.textContent = 'Download file';
        result.replaceChildren(link);
        link.addEventListener('click', () => setTimeout(() => URL.revokeObjectURL(url), 1000), {once: true});
      } else if (currentService === 'google-ads') {
        const content = JSON.stringify(data, null, 2);
        const download = document.createElement('button');
        download.type = 'button';
        download.className = 'dk-button dk-button--secondary dk-button--sm';
        download.textContent = 'Download JSON';
        download.addEventListener('click', () => {
          const url = URL.createObjectURL(new Blob([content], {type: 'application/json'}));
          const link = document.createElement('a');
          link.href = url;
          link.download = `google-ads-${req.url.split('?')[0].split('/').pop()}.json`;
          link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        });
        result.replaceChildren(download, document.createTextNode(`\n${content}`));
      } else result.textContent = JSON.stringify(data, null, 2);
    } catch (exc) { error.textContent = exc.message; }
    finally { run.disabled = false; }
  }
  service.addEventListener('change', chooseService);
  operation.addEventListener('change', chooseOperation);
  find('[data-preview]')?.addEventListener('click', () => execute(true));
  run.addEventListener('click', () => execute(false));
  find('[data-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => dialog.remove());
  chooseService();
  dialog.showModal();
}
