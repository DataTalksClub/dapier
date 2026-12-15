"""``GET /api/admin/livestreams/host-launch``: one operator click into the
Zoom host seat of an isolated website livestream rehearsal.

The query names the rehearsal (its website UUID), the Zoom meeting and the
Zoom API connection. Behind the console operator gate (signed session,
operator allowlist; operator agents are refused by the dispatcher), the
handler reads that one meeting with the connection's existing
``meeting:read:meeting`` scope and answers a ``302`` to Zoom's fresh
official ``start_url`` only when Zoom reports the exact meeting carrying the
rehearsal's agenda marker ``dtc-event-ref: dtc-rehearsal-<uuid>``, which the
broker wrote when it created the rehearsal's meeting. A real event's meeting,
another rehearsal's meeting or any unmarked meeting fails closed.

The host link only ever travels in the ``Location`` header of a ``no-store``,
``no-referrer`` redirect to the signed-in operator's browser: it is never put
in a response body, audit record, log line, run record or error. Nothing
here starts the meeting, the livestream or the YouTube broadcast; the website's
scheduled worker starts the bound stream once the host has opened the room.
"""

import html
import json
import re
import uuid
from urllib.parse import urlencode

from ... import http
from ...connections import records, tokens
from ..agent import common
from ..agent import livestream_ops as ops

PATH = "/api/admin/livestreams/host-launch"
REQUIRED_SCOPE = "meeting:read:meeting"
MEETING_ID = re.compile(r"[0-9]{9,12}")
CONNECTION_ID = re.compile(r"[a-z0-9_-]{1,128}")
# Address-bar navigation (``none``) or a click on a Dapier page only: a
# cross-site page can never bounce an operator into a Zoom host seat; it
# gets a confirm page whose same-origin link the operator clicks instead.
FETCH_SITES = ("none", "same-origin")
NO_STORE = {"cache-control": "no-store", "referrer-policy": "no-referrer",
            "x-content-type-options": "nosniff"}


def login_redirect(event):
    """The sign-in redirect for a signed-out operator opening the link."""
    query = event.get("queryStringParameters") or {}
    target = f"{PATH}?{urlencode({k: str(v) for k, v in query.items()})}" if query else PATH
    return http._redirect(f"/auth/login?{urlencode({'next': target})}",
                          headers={"cache-control": "no-store"})


def _refuse(status, code, message):
    return {"statusCode": status, "headers": {**NO_STORE, "content-type": "application/json"},
            "body": json.dumps({"error": code, "message": message})}


def _audit(connection_id, subject, outcome, error=None):
    common.audit.emit(connection_id, "livestream.host_launch", subject,
                      outcome=outcome, error=error)


def _params(event):
    query = event.get("queryStringParameters") or {}
    try:
        rehearsal = uuid.UUID(str(query.get("rehearsal") or ""))
    except ValueError:
        rehearsal = None
    meeting = str(query.get("meeting") or "")
    connection = str(query.get("connection") or "")
    if (rehearsal is None or str(query.get("rehearsal")).lower() != str(rehearsal)
            or not MEETING_ID.fullmatch(meeting) or not CONNECTION_ID.fullmatch(connection)):
        return None
    return f"dtc-rehearsal-{rehearsal}", meeting, connection


def _confirm_page(ref, meeting_id, connection_id):
    """A same-origin click target for a request that did not come from the
    address bar or the console (a cross-site link, or the hop back from
    sign-in). Zoom is not called; the page cannot be framed."""
    rehearsal = ref.removeprefix("dtc-rehearsal-")
    target = html.escape(f"{PATH}?{urlencode({'rehearsal': rehearsal, 'meeting': meeting_id, 'connection': connection_id})}")
    body = ("<!doctype html><meta charset=utf-8><title>Zoom host launch</title>"
            f"<p>Rehearsal {html.escape(rehearsal)}, Zoom meeting {html.escape(meeting_id)}.</p>"
            f'<p><a href="{target}">Open the Zoom meeting as host</a></p>')
    return {"statusCode": 200, "body": body,
            "headers": {**NO_STORE, "content-type": "text/html; charset=utf-8",
                        "x-frame-options": "DENY",
                        "content-security-policy": "default-src 'none'; frame-ancestors 'none'"}}


def host_launch(event, operator_subject):
    params = _params(event)
    if params is None:
        return _refuse(400, "invalid_request",
                       "rehearsal (UUID), meeting (Zoom meeting ID) and connection are required.")
    ref, meeting_id, connection_id = params
    if http.header(event, "sec-fetch-site").lower() not in FETCH_SITES:
        return _confirm_page(ref, meeting_id, connection_id)
    connections_table, _ = common._tables()
    zoom = records.get_connection(connections_table, connection_id)
    if not zoom or zoom.get("provider") != "zoom" or records.is_zoom_webhook(zoom):
        return _refuse(404, "not_found", "Zoom API connection not found.")
    if REQUIRED_SCOPE not in set(zoom.get("granted_scopes") or ()):
        return _refuse(409, "missing_scopes", f"The Zoom connection lacks {REQUIRED_SCOPE}.")
    if zoom.get("status") != "connected":
        return _refuse(409, "not_connected", "The Zoom connection is not connected.")
    if not common._check_rate(operator_subject, connection_id):
        return _refuse(429, "rate_limited", "Host launch requests are rate-limited.")
    try:
        zoom_token = tokens.get_access_token(zoom)[0]
        result = ops.host_launch(zoom_token, {"event_ref": ref, "zoom_meeting_id": meeting_id})
    except ops.Conflict as exc:
        _audit(connection_id, operator_subject, "refused", exc.code)
        return _refuse(409, exc.code, str(exc))
    except ops.ProviderFailure as exc:
        detail = f"Zoom HTTP {exc.status}" if exc.status else "Zoom unavailable"
        _audit(connection_id, operator_subject, "error", detail)
        return _refuse(502, "provider_error", f"{detail}.")
    except (tokens.TokenError, records.BindingError) as exc:
        _audit(connection_id, operator_subject, "error", type(exc).__name__)
        return _refuse(502, "provider_error", "The Zoom token is unavailable.")
    except Exception as exc:  # never let a provider payload reach a trace
        _audit(connection_id, operator_subject, "error", type(exc).__name__)
        return _refuse(502, "provider_error", "The host launch failed.")
    _audit(connection_id, operator_subject, "ok")
    return {"statusCode": 302, "headers": {**NO_STORE, "location": result["host_launch_url"]},
            "body": ""}
