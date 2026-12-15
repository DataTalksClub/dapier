"""``POST /api/agent/livestreams/<op>``: the typed event-livestream broker.

One request names a YouTube connection and a Zoom connection; the caller's
agent needs the ``livestream`` grant on both. Required scopes are checked
from each stored connection's ``granted_scopes`` before any provider call.
Responses, audit records and errors never carry the stream key, the
ingestion address, or Zoom host/join links, passcodes or H.323 details; provider failures surface
as ``provider_error`` with the provider HTTP status and its bare reason token
(``forbidden``, ``quotaExceeded``, ...) plus a ``retryable`` flag. A ``prepare``
that carries the event poster (``image_b64``, ``content_type``) creates the
broadcast with it as its cover and reports ``thumbnail`` in its result; like the Zoom
meetings broker, nothing here writes a workflow run record.
"""

import base64
import binascii
import json
import re
from zoneinfo import ZoneInfo

from ...auth import authz
from ...connections import records, tokens
from . import common
from . import livestream_ops as ops

OPERATIONS = ("status", "prepare", "start", "check", "delete", "thumbnail", "retry-check", "retry-start",
              "recovery-check", "recover", "finish", "enable-recovery")
YOUTUBE_SCOPES = ("https://www.googleapis.com/auth/youtube",
                  "https://www.googleapis.com/auth/youtube.force-ssl")
ZOOM_SCOPES = ("meeting:read:meeting", "meeting:update:livestream",
               "meeting:update:livestream_status")
# Extra Zoom scopes, gated per request: creating/reconciling/rescheduling
# the meeting (``zoom_create``) and deleting our marked meeting.
ZOOM_CREATE_SCOPES = ("meeting:read:list_meetings", "meeting:write:meeting",
                      "meeting:update:meeting")
ZOOM_DELETE_SCOPES = ("meeting:read:meeting", "meeting:delete:meeting")
PRIVACY = ("public", "unlisted", "private")
EVENT_REF = re.compile(r"[a-z0-9-]{1,80}")
MEETING_ID = re.compile(r"[0-9]{1,20}")
RESOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
CONNECTION_ID = re.compile(r"[a-z0-9_-]{1,128}")
TIMEZONE = re.compile(r"[A-Za-z0-9_+-]{1,64}(/[A-Za-z0-9_+-]{1,64}){0,2}")


def _error(status, code, message, **extra):
    return common._no_store(common._json_response(status, {"error": code, "message": message, **extra}))


def _missing(connection, provider):
    granted = set(connection.get("granted_scopes") or ())
    if provider == "youtube":
        # Either full-access YouTube scope satisfies the broadcast calls.
        return [] if granted & set(YOUTUBE_SCOPES) else [YOUTUBE_SCOPES[0]]
    return sorted(set(ZOOM_SCOPES) - granted)


def _text(body, key, limit, *, required=True):
    value = body.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit:
        raise ValueError(f"{key} must be a string of at most {limit} characters.")
    return value.strip() if key == "title" else value


def _pattern(body, key, pattern, *, required=True):
    value = body.get(key)
    if value in (None, "") and not required:
        return None
    value = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    if not pattern.fullmatch(value):
        raise ValueError(f"{key} is missing or malformed.")
    return value


def _zoom_create(body):
    """The validated ``zoom_create`` schedule, or None when absent."""
    create = body.get("zoom_create")
    if create is None:
        return None
    if not isinstance(create, dict):
        raise ValueError("zoom_create must be an object.")
    topic = create.get("topic")
    if not isinstance(topic, str) or not topic.strip() or len(topic) > 200:
        raise ValueError("zoom_create.topic must be a string of at most 200 characters.")
    start_time = ops.utc(create.get("start_time"))
    if not start_time:
        raise ValueError("zoom_create.start_time must be ISO-8601 with a UTC offset.")
    duration = create.get("duration_minutes")
    if isinstance(duration, bool) or not isinstance(duration, int) or not 15 <= duration <= 480:
        raise ValueError("zoom_create.duration_minutes must be an integer from 15 to 480.")
    zone = create.get("timezone")
    try:
        if not isinstance(zone, str) or not TIMEZONE.fullmatch(zone):
            raise ValueError
        ZoneInfo(zone)
    except Exception:
        raise ValueError("zoom_create.timezone must be an IANA time zone.") from None
    return {"topic": topic.strip(), "start_time": start_time, "duration_minutes": duration,
            "timezone": zone}


def _extra_zoom_scopes(operation, request):
    if operation == "prepare" and request.get("zoom_create"):
        return ZOOM_CREATE_SCOPES
    if operation == "delete" and request.get("zoom_meeting_id"):
        return ZOOM_DELETE_SCOPES
    return ()


def _image(body):
    """The validated poster of a request that carries one (``content_type``, ``image``)."""
    content_type = body.get("content_type")
    if content_type not in ops.THUMBNAIL_TYPES:
        raise ValueError("content_type must be image/png or image/jpeg.")
    encoded = body.get("image_b64")
    if not isinstance(encoded, str) or len(encoded) > ops.THUMBNAIL_MAX_BYTES * 4 // 3 + 16:
        raise ValueError("image_b64 must be a base64 string of an image of at most 2 MB.")
    try:
        image = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("image_b64 must be valid base64.") from None
    if not image or len(image) > ops.THUMBNAIL_MAX_BYTES or not image.startswith(ops.THUMBNAIL_TYPES[content_type]):
        raise ValueError("image must be a PNG or JPEG of at most 2 MB.")
    return {"content_type": content_type, "image": image}


def _request(operation, body):
    """The validated op fields; raises ValueError with a safe message."""
    if operation == "prepare":
        scheduled = ops.utc(body.get("scheduled_start"))
        if not scheduled:
            raise ValueError("scheduled_start must be ISO-8601 with a UTC offset.")
        if body.get("privacy") not in PRIVACY:
            raise ValueError(f"privacy must be one of {', '.join(PRIVACY)}.")
        managed = body.get("managed_recovery", False)
        if not isinstance(managed, bool):
            raise ValueError("managed_recovery must be a boolean.")
        meeting_id = _pattern(body, "zoom_meeting_id", MEETING_ID, required=False)
        create = _zoom_create(body)
        if meeting_id is None and create is None:
            raise ValueError("zoom_create is required when zoom_meeting_id is null.")
        request = {
            "event_ref": _pattern(body, "event_ref", EVENT_REF),
            "title": _text(body, "title", 100),
            "description": _text(body, "description", 4500, required=False),
            "scheduled_start": scheduled,
            "privacy": body["privacy"],
            "managed_recovery": managed,
            "zoom_meeting_id": meeting_id,
            "zoom_create": create,
            "broadcast_id": _pattern(body, "broadcast_id", RESOURCE_ID, required=False),
            "stream_id": _pattern(body, "stream_id", RESOURCE_ID, required=False),
        }
        # The event poster: the broadcast is created with it as its cover.
        if body.get("image_b64") is not None or body.get("content_type") is not None:
            request.update(_image(body))
        return request
    if operation == "thumbnail":
        return {
            "event_ref": _pattern(body, "event_ref", EVENT_REF),
            "broadcast_id": _pattern(body, "broadcast_id", RESOURCE_ID),
            **_image(body),
        }
    if operation in ("retry-check", "retry-start"):
        request = {
            "event_ref": _pattern(body, "event_ref", ops.REHEARSAL_REF),
            "zoom_meeting_id": _pattern(body, "zoom_meeting_id", MEETING_ID),
            "broadcast_id": _pattern(body, "broadcast_id", RESOURCE_ID),
            "stream_id": _pattern(body, "stream_id", RESOURCE_ID),
        }
        if operation == "retry-start":
            deadline = ops.utc(body.get("start_before"))
            if not deadline:
                raise ValueError("start_before must be ISO-8601 with a UTC offset.")
            request["start_before"] = deadline
        return request
    if operation in ("recovery-check", "recover", "finish", "enable-recovery"):
        if body.get("privacy") not in PRIVACY:
            raise ValueError("privacy is required for the managed broadcast.")
        return {
            "event_ref": _pattern(body, "event_ref", EVENT_REF),
            "zoom_meeting_id": _pattern(body, "zoom_meeting_id", MEETING_ID),
            "broadcast_id": _pattern(body, "broadcast_id", RESOURCE_ID),
            "stream_id": _pattern(body, "stream_id", RESOURCE_ID),
            "privacy": body["privacy"],
        }
    if operation == "start":
        return {
            "zoom_meeting_id": _pattern(body, "zoom_meeting_id", MEETING_ID),
            "broadcast_id": _pattern(body, "broadcast_id", RESOURCE_ID),
            "stream_id": _pattern(body, "stream_id", RESOURCE_ID),
        }
    if operation == "check":
        return {
            "broadcast_id": _pattern(body, "broadcast_id", RESOURCE_ID),
            "stream_id": _pattern(body, "stream_id", RESOURCE_ID, required=False),
        }
    if operation == "delete":
        return {
            "event_ref": _pattern(body, "event_ref", EVENT_REF),
            "broadcast_id": _pattern(body, "broadcast_id", RESOURCE_ID, required=False),
            "stream_id": _pattern(body, "stream_id", RESOURCE_ID, required=False),
            "zoom_meeting_id": _pattern(body, "zoom_meeting_id", MEETING_ID, required=False),
        }
    return {}


def _connected(connection):
    if connection.get("status") != "connected":
        return False
    try:
        tokens.get_access_token(connection)
    except (tokens.TokenError, records.BindingError):
        return False
    return True


def _audit(connection_ids, operation, subject, agent, outcome, error=None):
    for connection_id in connection_ids:
        common.audit.emit(connection_id, f"livestream.{operation}", subject,
                          agent=agent, outcome=outcome, error=error)


def _provider_text(who, status, reason):
    """``(audit detail, message)`` for a failed provider call: the API action
    (for example ``YouTube liveStreams.insert``), the HTTP status and the
    provider's bare reason token — never any other body content."""
    detail = f"{who} HTTP {status}" if status else f"{who} unavailable"
    message = f"{who} returned HTTP {status}." if status else f"{who} is unavailable."
    if reason:
        detail = f"{detail} ({reason})"
        message = f"{message[:-1]} ({reason})."
    return detail, message


def route(event, operation):
    subject, error = common.authenticate(event)
    if error:
        return error
    try:
        body = json.loads(event.get("body") or "{}")
        if not isinstance(body, dict):
            raise ValueError
        agent = authz.validate_agent(body.get("agent"))
        youtube_id = _pattern(body, "youtube_connection_id", CONNECTION_ID)
        zoom_id = _pattern(body, "zoom_connection_id", CONNECTION_ID)
    except (TypeError, ValueError):
        return _error(400, "invalid_request",
                      "agent, youtube_connection_id and zoom_connection_id are required.")
    connections_table, grants = common._tables()
    if common._check_agent_binding(event, agent) or not all(
            authz.check_grant(grants, subject=subject, agent=agent,
                              connection_id=connection_id, operation=authz.LIVESTREAM)
            for connection_id in (youtube_id, zoom_id)):
        return _error(403, "forbidden", "Livestream access is not granted on both connections.")
    youtube = records.get_connection(connections_table, youtube_id)
    zoom = records.get_connection(connections_table, zoom_id)
    if (not youtube or youtube.get("provider") != "youtube"
            or not zoom or zoom.get("provider") != "zoom" or records.is_zoom_webhook(zoom)):
        return _error(404, "not_found", "YouTube or Zoom API connection not found.")
    missing = {"youtube": _missing(youtube, "youtube"), "zoom": _missing(zoom, "zoom")}
    if operation == "status":
        result = {"ready": False}
        for name, connection in (("youtube", youtube), ("zoom", zoom)):
            result[name] = {"connected": _connected(connection), "missing_scopes": missing[name]}
        result["ready"] = all(result[name]["connected"] and not missing[name]
                              for name in ("youtube", "zoom"))
        return common._no_store(common._json_response(200, result))
    if missing["youtube"] or missing["zoom"]:
        return _error(409, "missing_scopes", "Required provider scopes are not granted.",
                      missing=missing)
    if youtube.get("status") != "connected" or zoom.get("status") != "connected":
        return _error(409, "not_connected", "Both connections must be connected.")
    if not (common._check_rate(subject, youtube_id) and common._check_rate(subject, zoom_id)):
        return _error(429, "rate_limited", "Livestream requests are rate-limited.")
    try:
        request = _request(operation, body)
    except ValueError as exc:
        return _error(400, "invalid_request", str(exc))
    granted = set(zoom.get("granted_scopes") or ())
    extra = sorted(set(_extra_zoom_scopes(operation, request)) - granted)
    if extra:
        return _error(409, "missing_scopes", "Required provider scopes are not granted.",
                      missing={"youtube": [], "zoom": extra})
    zoom_used = operation in ("prepare", "start") or bool(request.get("zoom_meeting_id"))
    used = (youtube_id, zoom_id) if zoom_used else (youtube_id,)
    try:
        yt_token, _ = tokens.get_access_token(youtube)
        zoom_token = tokens.get_access_token(zoom)[0] if zoom_id in used else None
        if operation == "prepare":
            result = ops.prepare(yt_token, zoom_token, request)
        elif operation == "start":
            result = ops.start(yt_token, zoom_token, request)
        elif operation == "check":
            result = ops.check(yt_token, request)
        elif operation in ("retry-check", "retry-start"):
            result = ops.retry_rehearsal(yt_token, zoom_token, request)
        elif operation in ("recovery-check", "recover", "finish", "enable-recovery"):
            result = ops.managed_broadcast(operation, yt_token, zoom_token, request)
        elif operation == "thumbnail":
            result = ops.thumbnail(yt_token, request)
        else:
            result = ops.delete(yt_token, request, zoom_token)
    except ops.Conflict as exc:
        _audit(used, operation, subject, agent, "refused", exc.code)
        return _error(409, exc.code, str(exc))
    except ops.NotFound as exc:
        _audit(used, operation, subject, agent, "error", "not_found")
        return _error(404, "not_found", f"The YouTube {exc} was not found.")
    except ops.ProviderFailure as exc:
        # ``retryable`` says whether sending the same request again can succeed:
        # only an unreachable provider, a 5xx or a 429 leave that open.
        who = f"{exc.provider} {exc.action}" if getattr(exc, "action", None) else exc.provider
        detail, message = _provider_text(who, exc.status, exc.reason)
        _audit(used, operation, subject, agent, "error", detail)
        return _error(502, "provider_error", message, reason=exc.reason,
                      retryable=not exc.status or exc.status >= 500 or exc.status == 429)
    except (tokens.TokenError, records.BindingError) as exc:
        _audit(used, operation, subject, agent, "error", type(exc).__name__)
        return _error(502, "provider_error", "A provider token is unavailable.")
    except Exception as exc:  # never let a provider payload reach a trace
        _audit(used, operation, subject, agent, "error", type(exc).__name__)
        return _error(502, "provider_error", "The livestream operation failed.")
    _audit(used, operation, subject, agent, "ok")
    if operation == "prepare" and (result.get("thumbnail") or {}).get("set") is False:
        # The broadcast is ready; only its cover was refused. Reported in the
        # result, and recorded like a failed thumbnail op.
        cover = result["thumbnail"]
        detail, _ = _provider_text("YouTube thumbnails.set", cover.get("status"), cover.get("reason"))
        _audit((youtube_id,), "thumbnail", subject, agent, "error", detail)
    return common._no_store(common._json_response(200, result))
