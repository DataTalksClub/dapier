"""Trigger inbox: every inbound trigger event, matched or not.

Zapier's trigger inbox shows each incoming event — including the ones no zap
claimed yet — so an author can confirm data is arriving and send it through
on demand. Dapier's run history only ever sees events a workflow matched; an
event delivered before its trigger was wired to a flow (or while a filter
typo rejected it) left no trace outside CloudWatch.

The worker records every queue-delivered event here when it picks it up
(:func:`record`, deduplicated by event id) and closes the row out after the
run (:func:`complete`) with the workflows that matched, so unmatched events
stay visible and replayable. Replay re-injects the stored envelope onto the
event queue exactly like the run-history replay button — a fresh event id
(fresh run in history) tied to the original via ``correlation_id``.

Best-effort by design: an inbox write failure must never fail a trigger
delivery, so :func:`record` and :func:`complete` swallow storage errors
(logged) and no-op when ``TRIGGER_INBOX_TABLE`` is not configured. The
read/replay API raises :class:`InboxError` instead, so operators get a real
message rather than an empty list.
"""

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from email.utils import parseaddr

from ..clock import now_iso
from ..paging import decode_token, encode_token
from .dynamo import decode_numbers

logger = logging.getLogger(__name__)

TABLE_ENV = "TRIGGER_INBOX_TABLE"
CONNECTOR_RECEIVED_INDEX = "by-connector-received"
RETENTION_DAYS = 30
# api_list reads the inbox in pages of SCAN_PAGE up to SCAN_WINDOW_ITEMS rows
# before sorting newest-first (see api_list).
SCAN_PAGE = 300
SCAN_WINDOW_ITEMS = 4000
DEFAULT_LIMIT = 25
MAX_LIMIT = 200

# Stored event data is the trigger envelope, capped like the run-history
# trigger input (engine.worker.TRIGGER_INPUT_LIMIT): high enough that an
# ordinary webhook or email event replays, low enough that the item stays
# far below the DynamoDB 400 KB limit. Oversize-still data keeps the
# explicit replay refusal.
DATA_LIMIT = 65_000

# A row the worker has not closed out yet; the run is in flight or the
# worker died mid-run (the retry heals the row via complete()).
RECEIVED = "received"
MATCHED = "matched"
UNMATCHED = "unmatched"
FAILED = "failed"
IGNORED = "ignored"

# What happened to an event, in the words the console and CLI show. Derived
# from the stored status: ``handled`` ran at least one workflow, ``failed``
# raised in a run, ``refused`` was dropped by the sender allow-list,
# ``unmatched`` reached no workflow, ``pending`` is still in flight.
OUTCOMES = {
    MATCHED: "handled",
    FAILED: "failed",
    IGNORED: "refused",
    UNMATCHED: "unmatched",
    RECEIVED: "pending",
}

# Envelope summary caps: enough for a mailbox row, never the body.
# The reading pane (api_get) attaches text/html separately, capped like
# the SES intake so a stored message stays well under the item limit.
_SUMMARY_TEXT = 300
_SUMMARY_ATTACHMENTS = 25
_BODY_TEXT = 60_000


class InboxError(Exception):
    """The inbox is not configured, or the event cannot be replayed."""


def _trim(value, limit=6000):
    """Cap stored data so inbox items stay far below the 400 KB item limit."""
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        text = json.dumps(str(value))
    if len(text) <= limit:
        return value
    return {"truncated": True, "preview": text[:limit]}


def _trim_event_data(data, limit=DATA_LIMIT):
    """Cap stored event data like :func:`_trim`, but keep the replay
    pointers: an oversized email event stays replayable through the raw
    s3 copy its pointer names."""
    trimmed = _trim(data, limit=limit)
    if not (isinstance(trimmed, dict) and trimmed.get("truncated")):
        return trimmed
    if isinstance(data, dict):
        for key in ("s3", "raw_mime", "message_id"):
            if data.get(key) is not None:
                trimmed[key] = data[key]
    return trimmed


def _text(value, limit=_SUMMARY_TEXT):
    if value in (None, ""):
        return None
    return str(value)[:limit]


def _address_list(value):
    if isinstance(value, (list, tuple)):
        return [str(item)[:_SUMMARY_TEXT] for item in value if item][:20]
    if isinstance(value, str) and value.strip():
        return [part.strip()[:_SUMMARY_TEXT] for part in value.split(",") if part.strip()][:20]
    return []


def _preview_fields(preview):
    """Best-effort header fields from a truncated row's JSON preview.

    Rows stored before the envelope summary existed keep only a clipped
    JSON string of their data. The header fields sit at its start (the
    intake writes them before the body), so a key-level match recovers
    them; anything not found stays unknown."""
    text = str(preview or "")

    def grab(pattern):
        match = re.search(pattern, text)
        if not match:
            return None
        try:
            return json.loads(f'"{match.group(1)}"')
        except ValueError:
            return None

    string = r'"((?:[^"\\]|\\.)*)"'
    fields = {}
    for key in ("route", "message_id", "subject", "date", "from", "to"):
        value = grab(rf'"{key}":\s*{string}')
        if value is not None:
            fields[key] = value
    header = grab(r'"sender":\s*\{[^{}]*?"header":\s*' + string)
    if header is not None:
        fields["sender"] = {"header": header}
    to = grab(r'"recipients":\s*\{[^{}]*?"to":\s*' + string)
    if to is not None:
        fields["recipients"] = {"to": to}
    return fields


def email_summary(data):
    """Envelope metadata for an email event: sender, recipients, subject,
    date, message id, and attachment names and sizes — never the body.

    Dapier routes mail; this is what a mailbox row needs to say which
    message it is. SES bounce/complaint feedback events summarize the
    feedback kind and the affected recipients instead. Returns None for
    data with nothing recognizable."""
    if not isinstance(data, dict):
        return None
    if data.get("truncated"):
        data = {**_preview_fields(data.get("preview")),
                **{key: data[key] for key in ("message_id",) if data.get(key)}}
    if data.get("feedback_type"):
        recipients = (data.get("bounced_recipients")
                      or data.get("complained_recipients") or [])
        summary = {
            "feedback": _text(data.get("feedback_type")),
            "bounce_type": _text(data.get("bounce_type")),
            "recipients": _address_list(recipients),
            "from": _text(data.get("source")),
            "to": _address_list(data.get("destination")),
            "message_id": _text(data.get("message_id")),
            "date": _text(data.get("timestamp")),
        }
        return {key: value for key, value in summary.items() if value not in (None, [])}
    sender = data.get("sender")
    if isinstance(sender, dict):
        addresses = _address_list(sender.get("addresses"))
        from_header = _text(sender.get("header")) or (addresses[0] if addresses else None)
        from_address = addresses[0] if addresses else None
    else:
        from_header = _text(sender) or _text(data.get("from"))
        from_address = None
    recipients = data.get("recipients")
    if isinstance(recipients, dict):
        to = _address_list(recipients.get("addresses")) or _address_list(recipients.get("to"))
        cc = _text(recipients.get("cc"))
    else:
        to = _address_list(data.get("to"))
        cc = _text(data.get("cc"))
    attachments = []
    for attachment in (data.get("attachments") or [])[:_SUMMARY_ATTACHMENTS]:
        if not isinstance(attachment, dict):
            continue
        size = attachment.get("size")
        attachments.append({key: value for key, value in {
            "name": _text(attachment.get("filename") or attachment.get("name")),
            "size": int(size) if isinstance(size, (int, float)) or str(size).isdigit() else None,
            "content_type": _text(attachment.get("content_type"), 100),
            "inline": True if attachment.get("disposition") == "inline" else None,
        }.items() if value is not None})
    summary = {
        "from": from_header,
        "from_address": from_address or _text(parseaddr(from_header or "")[1]),
        "to": to,
        "cc": cc,
        "subject": _text(data.get("subject")),
        "date": _text(data.get("date"), 100),
        "message_id": _text(data.get("message_id")),
        "route": _text(data.get("route"), 100),
        "attachments": attachments,
    }
    summary = {key: value for key, value in summary.items() if value not in (None, [])}
    return summary or None


def _body_part(value, limit=_BODY_TEXT):
    """A decoded body part as a string.

    Accepts the SES catch-all's top-level ``text``/``html`` strings and
    Datamailer's inbound-email ``{"value": "..."}`` wrapper.
    """
    if isinstance(value, dict):
        value = value.get("value")
    if value in (None, ""):
        return None
    text = str(value)
    return text[:limit] if len(text) > limit else text


def email_body(data):
    """Plain text and HTML of a stored email event.

    Covers both intake shapes: the SES catch-all (``data.text`` /
    ``data.html``) and Datamailer's inbound-email v1
    (``data.body.text.value`` / ``data.body.html.value``). Truncated
    rows report ``truncated`` and whatever of the clipped preview still
    parses. Returns None when there is no body to show (feedback
    events, empty messages).
    """
    if not isinstance(data, dict):
        return None
    truncated = bool(data.get("truncated"))
    source = data
    if truncated:
        preview = data.get("preview")
        parsed = None
        if isinstance(preview, dict):
            parsed = preview
        elif isinstance(preview, str) and preview.lstrip().startswith("{"):
            try:
                parsed = json.loads(preview)
            except ValueError:
                parsed = None
        source = parsed if isinstance(parsed, dict) else {}
    body = source.get("body") if isinstance(source.get("body"), dict) else {}
    text = _body_part(source.get("text")) or _body_part(body.get("text"))
    html = _body_part(source.get("html")) or _body_part(body.get("html"))
    content = {}
    if text:
        content["text"] = text
    if html:
        content["html"] = html
    if truncated:
        content["truncated"] = True
    # Expose only these bounded diagnostic headers, never arbitrary headers
    # (which may contain credentials). These are observed values, not a trust decision.
    for field in ("authentication_results", "received_spf", "dkim_signatures"):
        values = source.get(field)
        if isinstance(values, list):
            content[field] = [str(value)[:8192] for value in values[:10]]
    return content or None


_LIST_BODY_KEYS = ("text", "html", "body")


def _table():
    if not os.environ.get(TABLE_ENV):
        raise InboxError("the trigger inbox is not configured")
    from .. import store

    return store.table(TABLE_ENV)


def record(event, *, table_ref=None):
    """Record an inbound event before the engine runs it.

    Deduplicated by the event id: SQS redeliveries and duplicate webhook
    pushes update nothing (the close-out update after the run is the idempotent
    path). Returns the inbox id, or None when the inbox is not configured, the
    event has no id, or the write failed — callers must treat None as "not
    recorded" and move on. The row starts as ``received``; :func:`complete`
    sets the outcome.
    """
    if not isinstance(event, dict) or not event.get("id"):
        return None
    now = int(datetime.now(timezone.utc).timestamp())
    item = {
        "inbox_id": str(event["id"]),
        "event": event.get("event"),
        "source": event.get("source"),
        "occurred_at": event.get("occurred_at"),
        "received_at": now_iso(),
        "status": RECEIVED,
        "data": _trim_event_data(event.get("data") or {}),
        "matched": [],
        "expires_at": now + RETENTION_DAYS * 86400,
    }
    if event.get("connector"):
        item["connector"] = str(event["connector"])
    if event.get("connector") == "email":
        # Summarized from the full data before the storage cap clips it,
        # so an oversized message still lists with its sender and subject.
        summary = email_summary(event.get("data") or {})
        if summary:
            item["email"] = summary
    if isinstance(event.get("request"), dict):
        # A webhook delivery's request record (redacted headers, size, test
        # flag — hook_triggers.delivery_record): the delivery log reads it.
        item["request"] = _trim(event["request"])
    try:
        table = table_ref if table_ref is not None else _table()
        table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(inbox_id)",
        )
    except InboxError:
        return None
    except Exception:
        logger.warning("inbox record failed", extra={"inbox_id": item["inbox_id"]})
        return None
    return item["inbox_id"]


def ignore(inbox_id, *, error=None, table_ref=None):
    """Close an event refused before any workflow could run — the email
    sender list, or a webhook delivery the endpoint rejected. ``error``
    names why; plain sender refusals carry none."""
    if not inbox_id:
        return None
    try:
        table = table_ref if table_ref is not None else _table()
        names = {"#status": "status"}
        values = {
            ":status": IGNORED,
            ":matched": [],
            ":at": now_iso(),
        }
        sets = "#status = :status, matched = :matched, processed_at = :at"
        if error:
            sets += ", #error = :error"
            names["#error"] = "error"
            values[":error"] = str(error)[:500]
        table.update_item(
            Key={"inbox_id": inbox_id},
            UpdateExpression="SET " + sets,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except InboxError:
        return None
    except Exception:
        logger.warning("inbox ignore failed", extra={"inbox_id": inbox_id})
        return None
    return inbox_id


def complete(inbox_id, matched, *, error=None, table_ref=None):
    """Close out a recorded event with the workflows that matched.

    ``matched`` is the list of workflow ids the engine ran (None keeps any
    existing value — the failure path may not know). ``error`` marks the row
    failed with a short message; the SQS retry path rewrites it on success.
    No-op without an inbox id (recording was skipped) — best-effort like
    :func:`record`.
    """
    if not inbox_id:
        return None
    if error is not None:
        status, values = FAILED, {":status": FAILED, ":error": str(error)[:500]}
        sets = "#status = :status, #error = :error, processed_at = :at"
        names = {"#status": "status", "#error": "error"}
    elif matched:
        status, values = MATCHED, {":status": MATCHED, ":matched": [str(m) for m in matched]}
        sets = "#status = :status, matched = :matched, processed_at = :at"
        names = {"#status": "status"}
    else:
        status, values = UNMATCHED, {":status": UNMATCHED, ":matched": []}
        sets = "#status = :status, matched = :matched, processed_at = :at"
        names = {"#status": "status"}
    values[":at"] = now_iso()
    try:
        table = table_ref if table_ref is not None else _table()
        table.update_item(
            Key={"inbox_id": str(inbox_id)},
            UpdateExpression="SET " + sets,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except InboxError:
        return None
    except Exception:
        logger.warning("inbox complete failed", extra={"inbox_id": inbox_id})
    return status


def _display_body(data):
    """Full text/html for the reading pane.

    Stored bodies arrive capped at 60 KB a part; a message bigger than the
    storage cap keeps only a clipped preview plus its raw s3 pointer. The
    detail read — and only the detail read — rebuilds the display body
    from that raw copy (up to the display cap), best-effort: when the
    copy is unreadable the caller keeps the clipped preview. Returns
    ``(content, rehydrated)`` like :func:`email_body` plus whether the
    body came from the raw copy. Replay never uses this path; it keeps
    its own intake-capped rehydration.
    """
    content = email_body(data)
    if not isinstance(data, dict):
        return content, False
    pointer = data.get("s3") or data.get("raw_mime")
    if not isinstance(pointer, dict):
        return content, False
    # Relay events carry no inline body at all: an empty stored body with a
    # raw pointer rebuilds here exactly like a truncated preview does.
    if not (data.get("truncated") or not content):
        return content, False
    try:
        from .intake import email_ingress

        full, error = email_ingress.replay_data(
            pointer, limit=email_ingress.DISPLAY_BODY_LIMIT)
    except Exception:
        logger.warning("inbox display rehydrate failed",
                       extra={"pointer": str(pointer)[:200]})
        return content, False
    if error or not isinstance(full, dict):
        return content, False
    display = email_body(full)
    if not display:
        return content, False
    return display, True


def _view(item, *, body=False):
    keys = ("inbox_id", "connector", "event", "source", "occurred_at",
            "received_at", "processed_at", "status", "data", "matched", "error")
    view = {key: decode_numbers(item.get(key)) for key in keys}
    view["outcome"] = OUTCOMES.get(view.get("status"), view.get("status"))
    # One run per matched workflow, keyed like engine.worker._run_id, so a
    # client links straight to the run without searching history.
    view["runs"] = [{"workflow": str(workflow), "run_id": f"{workflow}:{view['inbox_id']}"}
                    for workflow in (view.get("matched") or [])]
    if view.get("connector") == "email":
        stored_summary = decode_numbers(item.get("email"))
        view["email"] = stored_summary or email_summary(view.get("data")) or {}
        if body:
            content, rehydrated = _display_body(view.get("data"))
            if content:
                view["email"] = {**view["email"], **content}
                if rehydrated:
                    # The clipped preview is gone: the pane shows the raw
                    # copy's body (display-capped), and replay uses that
                    # same raw copy.
                    view["email"].pop("truncated", None)
                    view["email"]["rehydrated"] = True
        else:
            # List rows stay envelope-only so a page of mail stays small;
            # the reading pane loads text/html through api_get.
            data = view.get("data")
            if isinstance(data, dict) and not data.get("truncated"):
                view["data"] = {key: value for key, value in data.items()
                                if key not in _LIST_BODY_KEYS}
    if item.get("request") is not None:
        view["request"] = decode_numbers(item["request"])
    return view


def _sort_key(event):
    """Newest-first ordering with an inbox-id tiebreak, so paging is stable."""
    return (event.get("received_at") or "", event.get("inbox_id") or "")


def _encode_token(event):
    """Opaque stateless page token: the last row's sort key."""
    return encode_token({"r": event.get("received_at") or "",
                         "i": event.get("inbox_id") or ""})


def _decode_token(token):
    """The ``(received_at, inbox_id)`` sort key behind a page token, or None."""
    data = decode_token(token)
    if not data:
        return None
    key = (str(data.get("r") or ""), str(data.get("i") or ""))
    return key if key != ("", "") else None


def _outcomes(value):
    """The requested outcome filter as a set (comma-separated), or None."""
    if not value:
        return None
    wanted = {part.strip() for part in str(value).split(",") if part.strip()}
    return wanted or None


_LIST_PROJECTION = (
    "inbox_id, connector, #event, #source, occurred_at, received_at, "
    "processed_at, #status, matched, #error, email, #request"
)
_LIST_PROJECTION_NAMES = {
    "#event": "event",
    "#source": "source",
    "#status": "status",
    "#error": "error",
    "#request": "request",
}


def _query_connector(table, connector, limit, *, token_key=None, outcomes=None, hook=None):
    """Query one connector's inbox slice newest-first via the GSI."""
    from boto3.dynamodb.conditions import Attr, Key

    key_expr = Key("connector").eq(connector)
    if token_key is not None and token_key[0]:
        key_expr = key_expr & Key("received_at").lte(token_key[0])

    kwargs = {
        "IndexName": CONNECTOR_RECEIVED_INDEX,
        "KeyConditionExpression": key_expr,
        "ScanIndexForward": False,
        "Limit": SCAN_PAGE if (outcomes or hook) else min(SCAN_PAGE, limit + 5),
    }
    if connector == "email" and not hook:
        kwargs["ProjectionExpression"] = _LIST_PROJECTION
        kwargs["ExpressionAttributeNames"] = dict(_LIST_PROJECTION_NAMES)
    if outcomes:
        wanted_statuses = [status for status, name in OUTCOMES.items() if name in outcomes]
        if wanted_statuses:
            kwargs["FilterExpression"] = Attr("status").is_in(wanted_statuses)

    events = []
    scanned = 0
    while True:
        page = table.query(**kwargs)
        batch = page.get("Items", [])
        scanned += len(batch)
        for item in batch:
            event = _view(item)
            if hook and not (isinstance(event.get("data"), dict)
                             and event["data"].get("hook") == hook):
                continue
            if outcomes and event.get("outcome") not in outcomes:
                continue
            if token_key is not None and _sort_key(event) >= token_key:
                continue
            events.append(event)
        # Stop once we have limit + 1 items and have moved past any
        # same-second received_at ties on the boundary item.
        past_boundary = (len(events) > limit
                         and (events[-1].get("received_at") or "")
                         < (events[limit - 1].get("received_at") or ""))
        if past_boundary or scanned >= SCAN_WINDOW_ITEMS or "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return events


def _is_backfilling_gsi_error(exc):
    """True when DynamoDB rejects a GSI query because the index is not ready yet."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    err = response.get("Error") or {}
    code = err.get("Code") or ""
    message = str(err.get("Message") or "").lower()
    return (
        (code == "ValidationException" and "backfilling" in message)
        or code == "ResourceNotFoundException"
    )


def _scan_inbox(table, *, include_data=True):
    """Fallback full-window scan when no connector filter or GSI is available."""
    scan_kwargs = {"Limit": SCAN_PAGE}
    if not include_data:
        scan_kwargs["ProjectionExpression"] = _LIST_PROJECTION
        scan_kwargs["ExpressionAttributeNames"] = dict(_LIST_PROJECTION_NAMES)
    items = []
    page = table.scan(**scan_kwargs)
    while True:
        items.extend(page.get("Items", []))
        if len(items) >= SCAN_WINDOW_ITEMS or "LastEvaluatedKey" not in page:
            break
        page = table.scan(ExclusiveStartKey=page["LastEvaluatedKey"], **scan_kwargs)
    return [_view(item) for item in items]


def api_list(connector=None, limit=DEFAULT_LIMIT, *, next_token=None, table_ref=None,
             outcome=None, hook=None):
    """Recent inbox events, newest first; ``connector`` filters when given.

    ``paging.next`` carries the last returned row's sort key; the follow-up
    call passes it back as ``next_token`` and the window starts strictly
    after that row, so the connector filter and paging compose. When
    ``connector`` is given and the table supports ``query``, the
    ``by-connector-received`` GSI reads only the requested slice newest-first.
    An unfiltered call reads the newest of every connector in the same way where
    the store can list them (PostgreSQL), else a bounded scan.

    ``outcome`` (comma-separated :data:`OUTCOMES` values) keeps the events
    with that outcome, composing with the connector filter and paging.
    """
    try:
        limit = max(1, min(int(limit), MAX_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    token_key = _decode_token(next_token) if next_token else None
    if next_token and token_key is None:
        return 400, {"error": "Invalid page token"}
    outcomes = _outcomes(outcome)
    unknown = sorted((outcomes or set()) - set(OUTCOMES.values()))
    if unknown:
        return 400, {"error": f"Unknown outcome {', '.join(unknown)}; use "
                              f"{', '.join(sorted(set(OUTCOMES.values())))}"}
    table = table_ref if table_ref is not None else _table()
    wanted = ((connector,) if isinstance(connector, str) else tuple(connector)) if connector else ()
    if not wanted and hasattr(table, "index_values"):
        wanted = tuple(table.index_values(CONNECTOR_RECEIVED_INDEX))
    use_scan = not (wanted and hasattr(table, "query"))
    if not use_scan:
        try:
            events = []
            for conn in wanted:
                events.extend(_query_connector(
                    table, conn, limit, token_key=token_key,
                    outcomes=outcomes, hook=hook,
                ))
        except Exception as exc:
            if not _is_backfilling_gsi_error(exc):
                raise
            logger.warning(
                "GSI %s unavailable (%s); falling back to bounded inbox scan",
                CONNECTOR_RECEIVED_INDEX, exc,
            )
            use_scan = True
    if use_scan:
        events = _scan_inbox(table, include_data=bool(hook))
        if wanted:
            events = [event for event in events if event.get("connector") in wanted]
        if hook:
            # Hook intakes stamp the hook trigger's name on the event data.
            events = [event for event in events
                      if isinstance(event.get("data"), dict) and event["data"].get("hook") == hook]
        if outcomes:
            events = [event for event in events if event.get("outcome") in outcomes]
        if token_key is not None:
            events = [event for event in events if _sort_key(event) < token_key]

    events.sort(key=_sort_key, reverse=True)
    page = events[:limit]
    more = len(events) > limit
    return 200, {
        "events": page,
        "total": len(events),
        "paging": {
            "next": _encode_token(page[-1]) if more and page else None,
            "limit": limit,
            "filtered": bool(connector or outcomes or hook or next_token),
        },
    }


def _run_status(run_id):
    """The rolled-up status of one run from run history, or None.

    Lazy import: run history lives in the API layer, which already reads
    this module for replay; the detail read is the only caller."""
    if not os.environ.get("EXECUTIONS_TABLE"):
        return None
    from ..api import runs

    items = runs._run_items(run_id)
    return runs.run_summary(run_id, items).get("status") if items else None


def _with_run_status(view, run_status):
    """Each matched run gets its status from run history (best-effort: a
    history read failure leaves the status unknown, never fails the read)."""
    for run in view.get("runs") or []:
        try:
            run["status"] = run_status(run["run_id"])
        except Exception:
            logger.warning("inbox run status lookup failed", extra={"run_id": run["run_id"]})
            run["status"] = None
    return view


def api_get(inbox_id, *, table_ref=None, run_status=None):
    inbox_id = str(inbox_id or "").strip()
    if not inbox_id:
        return 400, {"error": "inbox_id is required"}
    item = (table_ref if table_ref is not None else _table()).get_item(
        Key={"inbox_id": inbox_id}).get("Item")
    if not item:
        return 404, {"error": "Inbox event not found"}
    return 200, {"event": _with_run_status(_view(item, body=True),
                                           run_status or _run_status)}


def stored(inbox_id, *, table_ref=None):
    """The stored inbox row for one event id, decoded, or None.

    Read for the replay paths: a run whose step input was clipped falls
    back to the inbox row's s3 pointer to rehydrate its trigger data.
    """
    inbox_id = str(inbox_id or "").strip()
    if not inbox_id:
        return None
    try:
        table = table_ref if table_ref is not None else _table()
    except InboxError:
        return None
    item = table.get_item(Key={"inbox_id": inbox_id}).get("Item")
    return decode_numbers(item) if item else None


_PREVIEW_BUCKET_RE = re.compile(r'"bucket"\s*:\s*"([^"]+)"')
_PREVIEW_KEY_RE = re.compile(r'"key"\s*:\s*"([^"]+)"')


def pointer_from_preview(preview):
    """``{bucket, key}`` of the raw MIME copy named inside a clipped preview.

    Rows stored before the s3/raw_mime mirror keys existed keep only
    ``{truncated, preview[, message_id]}``; the preview is the head of the
    event-data JSON, which usually still names the raw copy. Only ``raw/``
    keys qualify — ``processed/`` part pointers are not raw MIME and would
    not parse. Returns None when the pointer was clipped away too.
    """
    if not isinstance(preview, str):
        return None
    start = preview.find('"raw_mime"')
    while start != -1:
        brace = preview.find("{", start)
        end = preview.find("}", brace) if brace != -1 else -1
        if brace == -1 or end == -1 or end - brace > 400:
            return None
        chunk = preview[brace:end]
        bucket = _PREVIEW_BUCKET_RE.search(chunk)
        key = _PREVIEW_KEY_RE.search(chunk)
        if bucket and key and key.group(1).startswith("raw/"):
            return {"bucket": bucket.group(1), "key": key.group(1)}
        start = preview.find('"raw_mime"', start + 1)
    return None


def rehydrate(data):
    """Full event data for a truncated stored row, rebuilt from the raw
    email copy its ``s3`` pointer names. Returns ``(data, None)``, or
    ``(None, error)`` when there is no pointer or the copy is unreadable —
    callers keep their explicit replay refusal in that case."""
    pointer = (data.get("s3") or data.get("raw_mime")) if isinstance(data, dict) else None
    if not pointer and isinstance(data, dict):
        # Rows stored before the s3/raw_mime mirror keys existed keep only
        # {truncated, preview[, message_id]} — recover the raw copy's
        # pointer from inside the preview when it survived the clip.
        pointer = pointer_from_preview(data.get("preview"))
    if not pointer:
        return None, "The event data was too large to store; it cannot be replayed"
    from .intake import email_ingress

    full, error = email_ingress.replay_data(pointer)
    if error:
        return None, f"The stored raw email {error}; it cannot be replayed"
    return full, None


def replay_event(item):
    """Rebuild the stored envelope for replay, or ``(None, error)``.

    A fresh event id (fresh run in history) with ``correlation_id`` pointing
    at the original event, mirroring the run-history replay. Truncated data
    rehydrates from the raw s3 copy its pointer names.
    """
    data = item.get("data")
    if isinstance(data, dict) and data.get("truncated"):
        data, error = rehydrate(data)
        if error:
            return None, error
    event_id = f"inbox-replay-{uuid.uuid4()}"
    event = {
        "schema_version": "1.0",
        "id": event_id,
        "correlation_id": item.get("inbox_id"),
        "connector": item.get("connector"),
        "event": item.get("event"),
        "source": item.get("source"),
        "occurred_at": now_iso(),
        "data": data if isinstance(data, dict) else {},
    }
    if event["connector"] == "email" and event["event"] == "message.received":
        # The contract carries the intake-resolved route label the stored
        # flat data lacks, so a replayed email matches routed flows again.
        from .intake import email_ingress

        event.update(email_ingress.contract_fields(event["data"], event_id))
    return event, None


def api_replay(inbox_id, *, queue=None, table_ref=None):
    """Re-send a recorded event through the engine (asynchronous, 202)."""
    inbox_id = str(inbox_id or "").strip()
    if not inbox_id:
        return 400, {"error": "inbox_id is required"}
    try:
        table = table_ref if table_ref is not None else _table()
    except InboxError as exc:
        return 503, {"error": str(exc)}
    item = table.get_item(Key={"inbox_id": inbox_id}).get("Item")
    if not item:
        return 404, {"error": "Inbox event not found"}
    event, error = replay_event(decode_numbers(item))
    if error:
        return 409, {"error": error}
    try:
        (queue or _sqs()).send_message(
            QueueUrl=os.environ["EVENT_QUEUE_URL"],
            MessageBody=json.dumps(event),
        )
    except InboxError as exc:
        return 503, {"error": str(exc)}
    return 202, {
        "accepted": True,
        "replayed_from": inbox_id,
        "event_id": event["id"],
        "run_id": f"{item.get('connector')}:{event['id']}",
    }


def _sqs():
    from .. import store

    return store.queue()
