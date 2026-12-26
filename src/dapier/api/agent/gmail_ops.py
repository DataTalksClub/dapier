"""Gmail operations behind the ``/api/agent/gmail/*`` routes (the `dapier
gmail` CLI's backend; the connection token stays server-side).

The ops ride the same Google OAuth connections the Gmail chip uses: one
Google connection per signed-in account, the account picked by
``google_accounts.resolve_account`` from the operation's explicit
``--account``. Everything goes through the provider layer's ``_request``
(the shared transport seam tests patch), and every failure surfaces as a
``GmailOpsError`` whose message is the provider's redacted detail — never
token material. Scopes are honored, never widened: reads need the
connection's ``gmail.readonly``, sends ``gmail.send``, drafts and label
changes ``gmail.modify``/``gmail.compose`` — a connection without the
scope gets Gmail's own 403, relayed with a hint to fix the grant.

MIME construction (bodies, Unicode, binary attachments, threading headers)
reuses ``engine.actions.email._raw_message``, the builder the gmail_send
action already ships with: In-Reply-To/References, ``Re:`` subjects and the
original threadId are set from the replied-to message's headers.
"""

import base64
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from email.utils import getaddresses
from urllib.parse import quote, urlencode

from ...connections import discovery as provider
from ...connections import tokens
from ...engine.actions import email as agent_mail_guard
from ...engine.actions.email import _raw_message
from . import google_accounts

GMAIL_API_URL = "https://gmail.googleapis.com/gmail/v1"
GMAIL_BATCH_URL = "https://gmail.googleapis.com/batch/gmail/v1"
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
# Message ids per batch call; Google recommends at most 50 Gmail calls per
# batch, and 25 keeps each multipart response comfortably small.
BATCH_PAGE = 25
MESSAGE_METADATA_WORKERS = 6

# System labels the CLI's mark-read/unread/archive flags map onto.
UNREAD = "UNREAD"
INBOX = "INBOX"

_HEADER_NAMES = ("from", "to", "cc", "bcc", "subject", "date",
                 "message-id", "in-reply-to", "references", "reply-to")


class GmailOpsError(Exception):
    """Operator-facing Gmail failure; message must never carry a token."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def refuse_agent_mail(sender, recipients=(), subject=None):
    """Raise loudly (HTTP 403) when an Alexey mailbox would send agent mail."""
    try:
        agent_mail_guard.refuse_agent_mail(sender, recipients, subject)
    except agent_mail_guard.AgentMailRefused as exc:
        raise GmailOpsError(str(exc), status=403) from None


def _status_from(detail):
    match = re.search(r"HTTP (\d{3})", str(detail))
    return int(match.group(1)) if match else 502


_SCOPE_URL_PREFIX = "https://www.googleapis.com/auth/"
GMAIL_MODIFY_SCOPE = _SCOPE_URL_PREFIX + "gmail.modify"


def _require_scope(connection_id, connection, scope, operation):
    """Fail loud before calling Gmail when the connection's grant lacks
    ``scope``, naming the missing scope and the fix instead of relaying a
    generic 403. Connections without recorded grants are left to Gmail."""
    granted = {str(item) for item in (connection.get("granted_scopes") or []) if item}
    if granted and scope not in granted:
        raise GmailOpsError(
            f"Gmail {operation} needs the missing scope {scope}, which connection "
            f"{connection_id} was not granted — add it (dapier connections edit "
            f"{connection_id} --scopes ...) and re-consent (dapier connections "
            f"connect {connection_id})", status=403)


def _connection_and_token(account):
    """The resolved Google connection and a live bearer token for it."""
    try:
        connection_id = google_accounts.resolve_account("gmail", account)
    except google_accounts.GoogleAccountError as exc:
        raise GmailOpsError(str(exc), status=exc.status) from None
    from .. import discovery as discovery_api

    connection, error = discovery_api._load(connection_id, None)
    if error:
        raise GmailOpsError("Gmail connection not found", status=404)
    try:
        token, _info = tokens.get_access_token(connection)
    except Exception as exc:
        raise GmailOpsError(
            f"Gmail token unavailable for {connection_id}: {type(exc).__name__}",
            status=502) from None
    return connection_id, connection, token


def _ops_error(method, status, detail):
    """The operator-facing error for a failed Gmail call, 403s mapped."""
    hint = ""
    if status == 403:
        reason = detail.lower()
        # Google also returns 403 when a user or project exhausts its quota.
        if any(marker in reason for marker in ("quota", "rate limit", "ratelimit")):
            status = 429
        else:
            hint = (" — the connection likely lacks the Gmail scope for this operation; "
                    "update its scopes (dapier connections edit --scopes) and reconnect")
    return GmailOpsError(f"Gmail {method} failed: {detail}{hint}", status=status)


def _call(token, method, path, payload=None):
    """One Gmail REST call; DiscoveryError relays the provider's detail."""
    try:
        return provider._request(method, GMAIL_API_URL + path, token, payload)
    except provider.DiscoveryError as exc:
        detail = str(exc)
        raise _ops_error(method, _status_from(detail), detail) from None


def _b64url_encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii")


def _b64url_decode(text):
    text = str(text or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _page_params(max_results, page_token, extra=None):
    params = {"maxResults": max(1, min(int(max_results or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))}
    if page_token:
        params["pageToken"] = str(page_token)
    if extra:
        params.update(extra)
    return urlencode(params)


def _headers_of(payload):
    headers = {}
    for header in (payload or {}).get("headers") or []:
        name = str(header.get("name") or "").lower()
        if name in _HEADER_NAMES:
            headers[name] = str(header.get("value") or "")
    return headers


def _part_texts(payload):
    """(text, html) decoded from the first text/plain and text/html parts."""
    text = html = None
    stack = [payload] if isinstance(payload, dict) else []
    while stack:
        part = stack.pop(0)
        body = part.get("body") if isinstance(part.get("body"), dict) else {}
        mime = str(part.get("mimeType") or "")
        data = body.get("data")
        if mime in ("text/plain", "text/html") and data:
            try:
                decoded = _b64url_decode(data).decode("utf-8", "replace")
            except (ValueError, UnicodeDecodeError):
                decoded = None
            if decoded is not None:
                if mime == "text/plain" and text is None:
                    text = decoded
                elif mime == "text/html" and html is None:
                    html = decoded
        stack.extend(part.get("parts") or [])
    return text, html


def _attachments_of(payload):
    """Every attachment part: {filename, mime_type, size, attachment_id}."""
    found = []
    stack = [payload] if isinstance(payload, dict) else []
    while stack:
        part = stack.pop(0)
        body = part.get("body") if isinstance(part.get("body"), dict) else {}
        filename = str(part.get("filename") or "").strip()
        attachment_id = str(body.get("attachmentId") or "").strip()
        if filename or attachment_id:
            found.append({
                "filename": filename or None,
                "mime_type": part.get("mimeType") or None,
                "size": int(body.get("size") or 0),
                "attachment_id": attachment_id or None,
            })
        stack.extend(part.get("parts") or [])
    return found


def _message_view(data, *, include_text=True, include_html=False):
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    headers = _headers_of(payload)
    view = {
        "id": data.get("id"),
        "thread_id": data.get("threadId"),
        "labels": data.get("labelIds") or [],
        "snippet": data.get("snippet"),
        "internal_date": str(data.get("internalDate") or ""),
        **headers,
    }
    if include_text:
        text, html = _part_texts(payload)
        view["text"] = text
        if include_html:
            view["html"] = html
            view["mime_type"] = payload.get("mimeType")
            view["received"] = [
                str(header.get("value") or "")
                for header in (payload.get("headers") or [])
                if str(header.get("name") or "").lower() == "received"
            ]
        view["attachments"] = _attachments_of(payload)
    return view


def _draft_view(data):
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    headers = _headers_of(payload)
    text, html = _part_texts(payload)
    return {
        "id": data.get("id"),
        "message_id": message.get("id"),
        "thread_id": message.get("threadId"),
        **headers,
        "text": text,
        "html": html,
        "attachments": _attachments_of(payload),
    }


# --- reads --------------------------------------------------------------------


def accounts(account=None):
    """The Google accounts that serve Gmail (the CLI's `gmail accounts`)."""
    found = google_accounts.list_accounts("gmail")
    return {"accounts": found, "count": len(found)}


def _metadata_path(message_id):
    params = urlencode({
        "format": "metadata",
        "metadataHeaders": [name.title() for name in _HEADER_NAMES],
        "fields": "id,threadId,labelIds,snippet,internalDate,payload(headers)",
    }, doseq=True)
    return f"/users/me/messages/{quote(str(message_id), safe='')}?{params}"


def _batch_call(token, ids):
    """One batch/gmail/v1 call: the raw multipart body for ``ids``' metadata."""
    boundary = "dapier-gmail-batch"
    parts = []
    for index, message_id in enumerate(ids):
        parts.append(
            f"--{boundary}\r\n"
            "content-type: application/http\r\n"
            f"content-id: <{index}>\r\n\r\n"
            f"GET /gmail/v1{_metadata_path(message_id)}\r\n\r\n")
    body = ("".join(parts) + f"--{boundary}--\r\n").encode("ascii")
    headers = {"authorization": f"Bearer {token}",
               "content-type": f"multipart/mixed; boundary={boundary}"}
    try:
        status, raw = provider._default_transport(
            "POST", GMAIL_BATCH_URL, headers=headers, body=body)
    except Exception as exc:
        status = getattr(exc, "code", None)
        if not isinstance(status, int):
            raise GmailOpsError(
                f"Gmail batch request unreachable: {type(exc).__name__}",
                status=502) from None
        raw = exc.read() if hasattr(exc, "read") else b""
    if status >= 300:
        detail = provider._error_detail(status, raw)
        raise _ops_error("GET", status,
                         f"provider returned HTTP {status}{': ' + detail if detail else ''}")
    return raw


def _batch_parts(raw):
    """{content-id: (status, payload dict or None)} from a multipart body."""
    text = (raw or b"").decode("utf-8", "replace").replace("\r\n", "\n")
    stripped = text.lstrip("\n")
    delimiter = stripped.split("\n", 1)[0].strip()
    if not delimiter.startswith("--"):
        raise GmailOpsError("Gmail batch response is not multipart", status=502)
    found = {}
    for part in stripped.split(delimiter)[1:]:
        if part.startswith("--"):
            break
        outer, _, embedded = part.lstrip("\n").partition("\n\n")
        content_id = None
        for line in outer.splitlines():
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-id":
                # Responses echo the request's <id> as <response-id>.
                content_id = value.strip().lstrip("<").rstrip(">")
                content_id = content_id[len("response-"):] if content_id.startswith("response-") else content_id
        status_line, _, remainder = embedded.partition("\n")
        match = re.match(r"HTTP/[^ ]+ (\d{3})", status_line.strip())
        part_status = int(match.group(1)) if match else 0
        payload_text = remainder.partition("\n\n")[2].strip()
        try:
            payload = json.loads(payload_text or "{}")
        except ValueError:
            payload = None
        if content_id is not None:
            found[content_id] = (part_status, payload if isinstance(payload, dict) else None)
    return found


def _messages_metadata(token, ids):
    """format=metadata for every id, in page order.

    Gmail's list endpoints return only ids; expanding each one as its own
    HTTPS round trip made large pages (max 100) overrun the API gateway's
    30 s window, so the reads ride ``batch/gmail/v1`` — BATCH_PAGE inner GETs
    per call. Parts that fail (a transient 429, an expired id), or a batch
    call that fails outright, are retried once as plain reads, which also
    surface a persistent failure properly.
    """
    if not ids:
        return []
    found = {}
    if len(ids) > 1:
        for start in range(0, len(ids), BATCH_PAGE):
            chunk = ids[start:start + BATCH_PAGE]
            try:
                parts = _batch_parts(_batch_call(token, chunk))
            except GmailOpsError as exc:
                if exc.status == 429:
                    raise
                # The batch endpoint itself failed; the plain reads below
                # still answer the page and report a real failure properly.
                break
            for index, message_id in enumerate(chunk):
                status, payload = parts.get(str(index), (0, None))
                if status == 200 and payload is not None:
                    found[message_id] = payload
    missing = [message_id for message_id in ids if message_id not in found]
    if missing:
        def metadata(message_id):
            return _call(token, "GET", _metadata_path(message_id))

        if len(missing) > 1:
            with ThreadPoolExecutor(max_workers=MESSAGE_METADATA_WORKERS) as pool:
                fetched = list(pool.map(metadata, missing))
        else:
            fetched = [metadata(missing[0])]
        found.update(zip(missing, fetched))
    return [found[message_id] for message_id in ids]


def list_messages(account, query=None, label_ids=None, max_results=DEFAULT_PAGE_SIZE,
                  page_token=None):
    """Search/list the mailbox; every stub expanded to a compact view."""
    _connection_id, _connection, token = _connection_and_token(account)
    extra = {}
    if query:
        extra["q"] = str(query)
    if label_ids:
        extra["labelIds"] = ",".join(str(label) for label in label_ids)
    data = _call(token, "GET", f"/users/me/messages?{_page_params(max_results, page_token, extra)}")
    ids = [str(entry["id"]) for entry in data.get("messages") or []
           if isinstance(entry, dict) and entry.get("id")]
    messages = [_message_view(full, include_text=False)
                for full in _messages_metadata(token, ids)]
    return {
        "messages": messages,
        "count": len(messages),
        "next_page_token": data.get("nextPageToken"),
        "result_size_estimate": data.get("resultSizeEstimate"),
    }


def get_message(account, message_id, include_html=False):
    _connection_id, _connection, token = _connection_and_token(account)

    data = _call(token, "GET",
                 f"/users/me/messages/{quote(str(message_id), safe='')}?format=full")
    return _message_view(data, include_text=True, include_html=include_html)


ATTACHMENT_CHUNK_BYTES = 1024 * 1024
INLINE_ATTACHMENT_BYTES = 4 * 1024 * 1024


def get_attachment(account, message_id, attachment_id, *, offset=0, chunk_size=None):
    try:
        offset = int(offset)
        chunk_size = int(chunk_size) if chunk_size is not None else None
    except (ValueError, TypeError):
        raise GmailOpsError("offset and chunk_size must be integers") from None
    if offset < 0 or (chunk_size is not None and not 1 <= chunk_size <= ATTACHMENT_CHUNK_BYTES):
        raise GmailOpsError("offset must be nonnegative; chunk_size must be 1..1048576")
    if offset and chunk_size is None:
        raise GmailOpsError("offset requires chunk_size")
    _connection_id, _connection, token = _connection_and_token(account)

    data = _call(
        token, "GET",
        f"/users/me/messages/{quote(str(message_id), safe='')}"
        f"/attachments/{quote(str(attachment_id), safe='')}")
    encoded = data.get("data") or ""
    content = _b64url_decode(encoded)
    size = len(content)
    if int(data.get("size") or 0) != size:
        raise GmailOpsError("Gmail attachment size does not match its content", status=502)
    result = {"attachment_id": data.get("attachmentId") or attachment_id,
              "size": size, "data_b64": encoded}
    if chunk_size is None:
        if size > INLINE_ATTACHMENT_BYTES:
            raise GmailOpsError("Large attachment requires chunk_size; update the Dapier CLI", status=413)
        return result
    if offset > size:
        raise GmailOpsError("offset exceeds attachment size")
    part = content[offset:offset + chunk_size]
    return {**result, "data_b64": base64.urlsafe_b64encode(part).decode("ascii"),
            "chunked": True, "offset": offset, "chunk_size": len(part),
            "next_offset": offset + len(part) if offset + len(part) < size else None,
            "sha256": hashlib.sha256(content).hexdigest()}



def list_threads(account, query=None, max_results=DEFAULT_PAGE_SIZE, page_token=None):
    _connection_id, _connection, token = _connection_and_token(account)
    extra = {"q": str(query)} if query else None
    data = _call(token, "GET",
                 f"/users/me/threads?{_page_params(max_results, page_token, extra)}")
    threads = [
        {"id": entry.get("id"), "snippet": entry.get("snippet")}
        for entry in data.get("threads") or []
        if isinstance(entry, dict) and entry.get("id")
    ]
    return {"threads": threads, "count": len(threads),
            "next_page_token": data.get("nextPageToken")}


def get_thread(account, thread_id):
    _connection_id, _connection, token = _connection_and_token(account)

    data = _call(token, "GET", f"/users/me/threads/{quote(str(thread_id), safe='')}?format=full")
    messages = [
        _message_view(message, include_text=True, include_html=False)
        for message in data.get("messages") or []
        if isinstance(message, dict) and message.get("id")
    ]
    return {"id": data.get("id"), "messages": messages, "count": len(messages)}


def list_labels(account):
    _connection_id, _connection, token = _connection_and_token(account)
    data = _call(token, "GET", "/users/me/labels")
    labels = [
        {"id": label.get("id"), "name": label.get("name"),
         "type": label.get("type"), "message_list_visibility":
         label.get("messageListVisibility")}
        for label in data.get("labels") or [] if isinstance(label, dict) and label.get("id")
    ]
    return {"labels": labels, "count": len(labels)}


# --- mutations -----------------------------------------------------------------


def modify(account, message_id, *, add_labels=None, remove_labels=None,
           mark_read=False, mark_unread=False, archive=False, trash=False,
           untrash=False):
    """Labels/trash on one message: the CLI's flag names map onto Gmail's
    system labels (read/unread → UNREAD, archive → INBOX) and the
    trash/untrash endpoints."""
    connection_id, connection, token = _connection_and_token(account)
    _require_scope(connection_id, connection, GMAIL_MODIFY_SCOPE, "message modify")

    quoted = quote(str(message_id), safe="")
    if trash:
        data = _call(token, "POST", f"/users/me/messages/{quoted}/trash")
    elif untrash:
        data = _call(token, "POST", f"/users/me/messages/{quoted}/untrash")
    else:
        add = list(add_labels or [])
        remove = list(remove_labels or [])
        if mark_read:
            remove.append(UNREAD)
        if mark_unread:
            add.append(UNREAD)
        if archive:
            remove.append(INBOX)
        if not add and not remove:
            raise GmailOpsError("modify needs a change: --mark-read/--mark-unread/"
                                "--archive/--trash/--untrash, or --add-label/--remove-label")
        body = {key: value for key, value in
                (("addLabelIds", add), ("removeLabelIds", remove)) if value}
        data = _call(token, "POST", f"/users/me/messages/{quoted}/modify", body)
    return {"id": data.get("id"), "thread_id": data.get("threadId"),
            "labels": data.get("labelIds") or [], "trashed": trash}


def _attachments_b64(attachments):
    """CLI attachments (filename + base64 content) to (filename, bytes)."""
    pairs = []
    for index, entry in enumerate(attachments or []):
        if not isinstance(entry, dict) or not str(entry.get("filename") or "").strip():
            raise GmailOpsError(f"attachment {index} needs a filename")
        try:
            data = _b64url_decode(entry.get("content_b64") or "")
        except (ValueError, TypeError):
            raise GmailOpsError(
                f"attachment {entry.get('filename')!r} content is not valid base64") from None
        pairs.append((str(entry["filename"]), data))
    return pairs


def _sender(token):
    profile = _call(token, "GET", "/users/me/profile")
    sender = str(profile.get("emailAddress") or "").strip()
    if not sender:
        raise GmailOpsError("could not resolve the account's address: "
                            "users/me/profile returned no emailAddress", status=502)
    return sender


def _parse_addresses(value):
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        return [address for _name, address in getaddresses([value]) if address]
    if isinstance(value, (list, tuple)):
        return [address for _name, address in getaddresses([str(item) for item in value]) if address]
    raise GmailOpsError("recipients must be a string or list of addresses")


def _compose(token, *, to, cc=None, bcc=None, subject, text=None, html=None,
             attachments=None, in_reply_to=None, references=None, sender=None):
    """The base64url raw MIME document for a send/draft."""
    if not to:
        raise GmailOpsError("a to address is required")
    if not text and not html:
        raise GmailOpsError("a text or html body is required")
    sender = sender or _sender(token)
    refuse_agent_mail(sender, [to, cc, bcc], subject)
    message = _raw_message(sender, _parse_addresses(to), _parse_addresses(cc),
                           _parse_addresses(bcc), [], subject, text or "", html or "",
                           _attachments_b64(attachments), "", in_reply_to=in_reply_to,
                           references=references)
    for part, spec in zip(message.iter_attachments(), attachments or []):
        mime = spec.get("mime_type")
        if mime:
            if not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", str(mime)):
                raise GmailOpsError("attachment MIME type must be type/subtype")
            part.set_type(mime)
    return _b64url_encode(message.as_bytes())


def send(account, *, to, cc=None, bcc=None, subject=None, text=None, html=None,
         attachments=None):
    """Direct send (users.messages.send), attachments included."""
    _connection_id, _connection, token = _connection_and_token(account)
    raw = _compose(token, to=to, cc=cc, bcc=bcc, subject=subject or "(no subject)",
                   text=text, html=html, attachments=attachments)
    data = _call(token, "POST", "/users/me/messages/send", {"raw": raw})
    return {"message_id": data.get("id"), "thread_id": data.get("threadId"),
            "account": _connection_id, "to": _parse_addresses(to), "subject": subject}


def reply(account, message_id, *, reply_all=False, text=None, html=None,
          attachments=None, draft=False, to=None, cc=None, bcc=None,
          source_account=None, preview=False):
    """Build the reply from the source mailbox and compose with the sender."""
    connection_id, connection, token = _connection_and_token(account)
    if source_account is None:
        source_id, source_connection, source_token = connection_id, connection, token
    else:
        source_id, source_connection, source_token = _connection_and_token(source_account)
        allowed = {"https://mail.google.com/", GMAIL_MODIFY_SCOPE,
                   _SCOPE_URL_PREFIX + "gmail.compose"}
        if not draft:
            allowed.add(_SCOPE_URL_PREFIX + "gmail.send")
        granted = set(connection.get("granted_scopes") or [])
        if granted and not granted.intersection(allowed):
            operation = "draft" if draft else "send"
            raise GmailOpsError(
                f"Gmail reply needs Gmail {operation} permission on {connection_id}", status=403)

    path = f"/users/me/messages/{quote(str(message_id), safe='')}"
    if source_account is None:
        params = "format=full"
    else:
        params = urlencode({"format": "metadata", "metadataHeaders": [
            "From", "Reply-To", "To", "Cc", "Subject", "Message-ID", "References",
        ]}, doseq=True)
    original = _call(source_token, "GET", f"{path}?{params}")
    headers = _headers_of(original.get("payload") if isinstance(original.get("payload"), dict) else {})
    message_id_header = (headers.get("message-id") or "").strip()
    if source_account is not None and not re.fullmatch(r"<[^<>\s@]+@[^<>\s@]+>", message_id_header):
        raise GmailOpsError("the source message has no usable Message-ID header", status=422)
    sender = _sender(token)
    reply_address = headers.get("reply-to") or headers.get("from") or ""
    recipients = _parse_addresses(reply_address)
    if reply_all:
        everyone = _parse_addresses(headers.get("to")) + _parse_addresses(headers.get("cc"))
        seen = {address.lower() for address in recipients}
        seen.add(sender.lower())
        if source_id != connection_id:
            seen.add(str(source_connection.get("verified_account_id") or "").lower())
        for address in everyone:
            if address.lower() not in seen:
                recipients.append(address)
                seen.add(address.lower())
    if to is not None:
        recipients = _parse_addresses(to)
    if not recipients:
        raise GmailOpsError("the original message names no reply address", status=502)
    subject = headers.get("subject") or "(no subject)"
    if not re.match(r"^\s*(re|aw|fwd)\s*:", subject, re.IGNORECASE):
        subject = "Re: " + subject
    references = " ".join(part for part in
                          (headers.get("references") or "", message_id_header) if part.strip())
    raw = _compose(token, to=", ".join(recipients), cc=cc, bcc=bcc, subject=subject, text=text,
                   html=html, attachments=attachments,
                   in_reply_to=message_id_header or None,
                   references=references or None, sender=sender)
    source_thread_id = original.get("threadId")
    result = {"account": connection_id, "reply_to": recipients, "subject": subject,
              "original_message_id": original.get("id")}
    if source_account is not None:
        result.update(source_account=source_id, source_thread_id=source_thread_id)
    if preview:
        if not source_thread_id:
            raise GmailOpsError("the source message has no thread ID", status=502)
        path = (f"/users/me/threads/{quote(source_thread_id, safe='')}"
                "?format=metadata&metadataHeaders=Message-ID")
        thread = _call(source_token, "GET", path)
        matched = any(
            item.get("id") == message_id
            and _headers_of(item.get("payload")).get("message-id", "").strip() == message_id_header
            for item in thread.get("messages") or []
        )
        if thread.get("id") != source_thread_id or not matched:
            raise GmailOpsError("the parent message did not match in the source thread", status=502)
        return {**result, "preview": True, "draft": draft, "from": sender,
                "cc": _parse_addresses(cc), "bcc": _parse_addresses(bcc),
                "in_reply_to": message_id_header, "references": references,
                "text": bool(text), "html": bool(html or text)}

    payload = {"raw": raw}
    if source_id == connection_id:
        payload["threadId"] = source_thread_id
    if draft:
        data = _call(token, "POST", "/users/me/drafts", {"message": payload})
        return {**result, "draft_id": data.get("id"), "draft": True,
                "thread_id": (data.get("message") or {}).get("threadId")}
    data = _call(token, "POST", "/users/me/messages/send", payload)
    return {**result, "message_id": data.get("id"), "thread_id": data.get("threadId")}


def create_draft(account, *, to, cc=None, bcc=None, subject=None, text=None,
                 html=None, attachments=None):
    _connection_id, _connection, token = _connection_and_token(account)
    raw = _compose(token, to=to, cc=cc, bcc=bcc, subject=subject or "(no subject)",
                   text=text, html=html, attachments=attachments)
    data = _call(token, "POST", "/users/me/drafts", {"message": {"raw": raw}})
    return _draft_view(data)


def update_draft(account, draft_id, *, to, cc=None, bcc=None, subject=None,
                 text=None, html=None, attachments=None):
    """Replace draft content while retaining its reply thread and headers.

    Body and attachments are a full replacement; omitted recipients and
    subject retain their stored values so a reply draft stays a reply.
    """
    _connection_id, _connection, token = _connection_and_token(account)
    path = f"/users/me/drafts/{quote(str(draft_id), safe='')}"
    stored = _call(token, "GET", path)
    message = stored.get("message") or {}
    headers = _headers_of(message.get("payload") or {})
    raw = _compose(token, to=to if to is not None else headers.get("to"),
                   cc=cc if cc is not None else headers.get("cc"),
                   bcc=bcc if bcc is not None else headers.get("bcc"),
                   subject=subject if subject is not None else headers.get("subject", "(no subject)"),
                   text=text, html=html, attachments=attachments,
                   in_reply_to=headers.get("in-reply-to"), references=headers.get("references"))
    replacement = {"raw": raw}
    if message.get("threadId"):
        replacement["threadId"] = message["threadId"]
    data = _call(token, "PUT", path, {"message": replacement})
    return _draft_view(data)


def list_drafts(account, max_results=DEFAULT_PAGE_SIZE, page_token=None):
    _connection_id, _connection, token = _connection_and_token(account)

    data = _call(token, "GET", f"/users/me/drafts?{_page_params(max_results, page_token)}")
    drafts = []
    for stub in data.get("drafts") or []:
        if not (isinstance(stub, dict) and stub.get("id")):
            continue
        full = _call(token, "GET", f"/users/me/drafts/{quote(str(stub['id']), safe='')}")
        drafts.append(_draft_view(full))
    return {"drafts": drafts, "count": len(drafts),
            "next_page_token": data.get("nextPageToken")}


def get_draft(account, draft_id):
    _connection_id, _connection, token = _connection_and_token(account)

    data = _call(token, "GET", f"/users/me/drafts/{quote(str(draft_id), safe='')}")
    return _draft_view(data)


def delete_draft(account, draft_id):
    _connection_id, _connection, token = _connection_and_token(account)

    _call(token, "DELETE", f"/users/me/drafts/{quote(str(draft_id), safe='')}")
    return {"deleted": draft_id, "account": _connection_id}


def send_draft(account, draft_id):
    """Send an existing draft (drafts.send), upgrading a plain-text-only draft
    to multipart/alternative (text + HTML) before sending."""
    _connection_id, _connection, token = _connection_and_token(account)

    quoted = quote(str(draft_id), safe="")
    stored = _call(token, "GET", f"/users/me/drafts/{quoted}")
    message = stored.get("message") or {}
    payload = message.get("payload") or {}
    headers = _headers_of(payload)
    sender = _sender(token)
    refuse_agent_mail(sender, [headers.get("to"), headers.get("cc"), headers.get("bcc")],
                      headers.get("subject"))
    text, html = _part_texts(payload)
    if text and not html and not _attachments_of(payload) and headers.get("to"):
        raw = _compose(token, to=headers.get("to"), cc=headers.get("cc"),
                       bcc=headers.get("bcc"),
                       subject=headers.get("subject") or "(no subject)",
                       text=text, in_reply_to=headers.get("in-reply-to"),
                       references=headers.get("references"), sender=sender)
        replacement = {"raw": raw}
        if message.get("threadId"):
            replacement["threadId"] = message["threadId"]
        stored = _call(token, "PUT", f"/users/me/drafts/{quoted}", {"message": replacement}) or stored
    data = _call(token, "POST", "/users/me/drafts/send", {"id": stored.get("id") or draft_id})
    sent = data if data.get("id") else (data.get("message") or {})
    return {"message_id": sent.get("id"), "thread_id": sent.get("threadId"),
            "account": _connection_id, "draft_id": draft_id}
