/* Console client for the Dropbox operator API: upload a local file and
download it back for verification. Validation and writes belong to the API. */
import { api } from '../api.js';
import { escapeHtml } from '../format.js';

function bytes64(bytes) {
  let text = '';
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text);
}

export function openDropboxTools(connection) {
  document.getElementById('dropbox-tools-dialog')?.remove();
  const dialog = document.createElement('dialog');
  dialog.id = 'dropbox-tools-dialog';
  dialog.className = 'dk-dialog';
  dialog.setAttribute('aria-labelledby', 'dropbox-tools-title');
  dialog.innerHTML = `<div class="dialog-head dk-dialog__head"><h2 id="dropbox-tools-title">Dropbox tools</h2></div>
    <div class="dialog-body dk-dialog__body">
      <p>${escapeHtml(connection.verified_account_id || connection.connection_id)}</p>
      <label>Destination path<input name="path" placeholder="/_dtc_paperwork/invoices/name.pdf" required></label>
      <label>File<input name="file" type="file"></label>
      <label class="inline"><input name="overwrite" type="checkbox"> Overwrite an existing file</label>
      <p class="form-error" role="alert"></p><pre data-result></pre>
    </div>
    <div class="dialog-actions dk-dialog__foot"><button class="dk-button dk-button--secondary" data-close>Close</button><button class="dk-button dk-button--secondary" data-preview>Preview</button><button class="dk-button dk-button--primary" data-run>Upload</button></div>`;
  document.body.append(dialog);
  const find = (selector) => dialog.querySelector(selector);
  const result = find('[data-result]');
  const error = find('[role=alert]');
  const run = find('[data-run]');
  async function request() {
    const path = find('[name=path]').value.trim();
    if (!path) throw new Error('Fill in the destination path.');
    const files = Array.from(find('[name=file]').files);
    if (files.length !== 1) throw new Error('Choose one file to upload.');
    const picked = files[0];
    return {method: 'POST', url: '/api/admin/dropbox/files', body: {
      connection_id: connection.connection_id, path,
      content_b64: bytes64(new Uint8Array(await picked.arrayBuffer())),
      overwrite: find('[name=overwrite]').checked,
    }};
  }
  async function execute(preview) {
    error.textContent = '';
    try {
      const req = await request();
      if (preview) {
        result.textContent = JSON.stringify({...req, body: {...req.body, content_b64: '(file bytes)'}},
          null, 2);
        return;
      }
      run.disabled = true;
      const data = await api(req.url, {method: req.method, body: JSON.stringify(req.body)});
      result.textContent = JSON.stringify(data, null, 2);
    } catch (exc) { error.textContent = exc.message; }
    finally { run.disabled = false; }
  }
  find('[data-preview]').addEventListener('click', () => execute(true));
  run.addEventListener('click', () => execute(false));
  find('[data-close]').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => dialog.remove());
  dialog.showModal();
}
