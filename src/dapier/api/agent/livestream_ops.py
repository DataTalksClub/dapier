"""Provider calls behind ``/api/agent/livestreams/*``: YouTube Live
(liveBroadcasts/liveStreams) and the Zoom meeting livestream settings.

Dapier only brokers the provider calls; the livestream state machine lives
in the DTC website. Every resource this module creates or reuses carries an
event marker — the broadcast description line ``dtc-event-ref: <ref>`` and
the stream title ``dtc-event-ref <ref>`` — and nothing without a matching
marker is reused, updated or deleted. A Zoom meeting the broker creates
carries the same ``dtc-event-ref: <ref>`` line as its agenda; meetings the
caller supplies without that line are only ever configured, never
rescheduled or deleted.

Secrets never leave this module: the stream ingestion address and stream
name (the Zoom ``stream_url``/``stream_key``) travel only from the YouTube
response into the Zoom request body, and Zoom's meeting ``start_url`` and
passcode, ``join_url``, H.323 details and every other meeting field are
dropped on read — only id, status, topic, start time, duration and agenda
are looked at. ``ProviderFailure`` carries the provider name
and HTTP status, plus — as a bare token such as ``forbidden`` — the
machine-readable ``reason`` of a provider error; never any other part of a
provider body.

The one exception is ``host_launch``, used only by the console operator
redirect in ``api/admin/livestream_host.py``: for an isolated website
rehearsal (event ref ``dtc-rehearsal-<uuid>``) whose Zoom meeting carries
that exact agenda marker, it returns the meeting's fresh official
``start_url`` for a ``Location`` header; any other meeting fails closed.
"""

import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

YOUTUBE_API_URL = "https://www.googleapis.com/youtube/v3"
YOUTUBE_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3"
# YouTube accepts a custom thumbnail of at most 2 MB, PNG or JPEG.
THUMBNAIL_MAX_BYTES = 2 * 1024 * 1024
THUMBNAIL_TYPES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
ZOOM_API_URL = "https://api.zoom.us/v2"

MARKER_PREFIX = "dtc-event-ref"
# Host launch is only ever brokered for isolated website rehearsals.
REHEARSAL_REF = re.compile(
    r"dtc-rehearsal-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Official Zoom host launch links: https on zoom.us or a zoom.us subdomain.
ZOOM_HOST_LINK = re.compile(r"https://([a-z0-9-]+\.)*zoom\.us/s/[0-9]{9,12}(\?[^\s#]*)?")
# Lifecycle states a broadcast can still be prepared from.
PREPARABLE = ("created", "ready")
# States reconcile never reuses.
FINISHED = ("complete", "revoked")
# States delete refuses: the broadcast is (or was) on air, so deleting it
# would cut a live stream or remove its recording.
ON_AIR = ("testStarting", "testing", "liveStarting", "live", "complete")
BROADCAST_PARTS = "id,snippet,status,contentDetails"
STREAM_PARTS = "id,snippet,cdn,status"
LIST_PAGE_SIZE = 50
LIST_MAX_PAGES = 10
ZOOM_PAGE_SIZE = 300

# Test seam: a callable ``(method, url, *, headers, body, timeout)``.
transport = None


# The machine-readable reason of a provider error: a bare camel-case token
# from ``error.errors[].reason`` (``forbidden``, ``quotaExceeded``, ...). It is
# the only part of an error body this module keeps; the message text next to
# it is dropped, because a provider may echo request details there.
REASON = re.compile(r"[a-z][A-Za-z]{1,47}")
ERROR_BODY_MAX_BYTES = 64 * 1024


class ProviderFailure(Exception):
    """A provider call failed; carries only the provider, the API action name
    (for example ``liveStreams.insert``), the HTTP status and the provider's
    bare ``reason`` token when it sent one — never any other body content."""

    def __init__(self, provider, status, action=None, reason=None):
        who = f"{provider} {action}" if action else provider
        detail = f"{who} returned HTTP {status}" if status else f"{who} unreachable"
        super().__init__(f"{detail} ({reason})" if reason else detail)
        self.provider = provider
        self.status = status
        self.action = action
        self.reason = reason


def _reason(raw):
    """The distinct reason tokens of a JSON error body, comma-joined, or None."""
    try:
        errors = json.loads(bytes(raw[:ERROR_BODY_MAX_BYTES]).decode()).get("error").get("errors")
    except (AttributeError, TypeError, ValueError, UnicodeDecodeError):
        return None
    found = []
    for error in errors if isinstance(errors, list) else []:
        reason = error.get("reason") if isinstance(error, dict) else None
        if isinstance(reason, str) and REASON.fullmatch(reason) and reason not in found:
            found.append(reason)
    return ",".join(found[:3]) or None


def _error_body(exc):
    """The body the transport's HTTP error carries, bounded; b"" when none."""
    read = getattr(exc, "read", None)
    try:
        return bytes(read(ERROR_BODY_MAX_BYTES))
    except Exception:  # noqa: BLE001 — a body is diagnostic only, never required
        return b""


def _send(provider, method, url, token, payload=None, action=None, media=None):
    send = transport
    if send is None:
        from ...engine.actions import base
        send = base._default_transport
    headers = {"authorization": f"Bearer {token}"}
    body = None
    if payload is not None:
        headers["content-type"] = "application/json"
        body = json.dumps(payload, separators=(",", ":")).encode()
    if media is not None:
        headers["content-type"], body = media
    try:
        status, raw = send(method, url, headers=headers, body=body, timeout=15)
    except Exception as exc:
        status = getattr(exc, "code", None)
        if not isinstance(status, int):
            raise ProviderFailure(provider, None, action) from None
        raw = _error_body(exc)
    if status >= 300:
        raise ProviderFailure(provider, status, action, _reason(raw))
    try:
        data = json.loads((raw or b"").decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        data = {}
    return data if isinstance(data, dict) else {}


_YT_VERBS = {"GET": "list", "POST": "insert", "PUT": "update", "DELETE": "delete"}


def _yt_action(method, path):
    """``liveStreams.insert``, ``liveBroadcasts.bind``: the API method name only."""
    resource, _, verb = path.partition("/")
    return f"{resource}.{verb or _YT_VERBS.get(method, method.lower())}"


def _yt(method, path, token, query, payload=None):
    return _send("YouTube", method, f"{YOUTUBE_API_URL}/{path}?{urlencode(query)}", token, payload,
                 _yt_action(method, path))


def _thumbnails_set(token, video_id, content_type, image):
    query = urlencode({"videoId": video_id, "uploadType": "media"})
    return _send("YouTube", "POST", f"{YOUTUBE_UPLOAD_URL}/thumbnails/set?{query}", token,
                 action="thumbnails.set", media=(content_type, image))


def _zoom(method, path, token, payload=None):
    action = f"{method} " + re.sub(r"/\d+", "/{id}", path.split("?")[0])
    return _send("Zoom", method, f"{ZOOM_API_URL}{path}", token, payload, action)


# --- markers -------------------------------------------------------------

def broadcast_marker(event_ref):
    return f"{MARKER_PREFIX}: {event_ref}"


def stream_title(event_ref):
    return f"{MARKER_PREFIX} {event_ref}"


def has_broadcast_marker(broadcast, event_ref):
    description = str(((broadcast or {}).get("snippet") or {}).get("description") or "")
    marker = broadcast_marker(event_ref)
    return any(line.strip() == marker for line in description.splitlines())


def has_stream_marker(stream, event_ref):
    return str(((stream or {}).get("snippet") or {}).get("title") or "") == stream_title(event_ref)


def described(description, event_ref):
    text = str(description or "").rstrip()
    marker = broadcast_marker(event_ref)
    return f"{text}\n\n{marker}" if text else marker


def life_cycle(broadcast):
    return str(((broadcast or {}).get("status") or {}).get("lifeCycleStatus") or "")


def watch_url(broadcast_id):
    return f"https://www.youtube.com/watch?v={quote(str(broadcast_id), safe='')}"


def studio_url(broadcast_id):
    return f"https://studio.youtube.com/video/{quote(str(broadcast_id), safe='')}/livestreaming"


def utc(value):
    """``value`` (ISO-8601 with an offset) as ``YYYY-MM-DDTHH:MM:SSZ``, or None."""
    try:
        moment = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _oldest(items):
    return min(items, key=lambda item: (str((item.get("snippet") or {}).get("publishedAt") or ""),
                                        str(item.get("id") or ""))) if items else None


# --- YouTube reads -------------------------------------------------------

def get_broadcast(token, broadcast_id):
    if not broadcast_id:
        return None
    items = _yt("GET", "liveBroadcasts", token, {"part": BROADCAST_PARTS, "id": broadcast_id}).get("items")
    return items[0] if items else None


def get_stream(token, stream_id, parts=STREAM_PARTS):
    if not stream_id:
        return None
    items = _yt("GET", "liveStreams", token, {"part": parts, "id": stream_id}).get("items")
    return items[0] if items else None


def _list_mine(token, path, parts):
    query = {"part": parts, "mine": "true", "maxResults": LIST_PAGE_SIZE}
    found = []
    for _ in range(LIST_MAX_PAGES):
        data = _yt("GET", path, token, query)
        found.extend(item for item in data.get("items") or [] if isinstance(item, dict))
        if not data.get("nextPageToken"):
            break
        query["pageToken"] = data["nextPageToken"]
    return found


def find_broadcast(token, event_ref, broadcast_id=None, *, include_finished=False):
    """The caller's broadcast for ``event_ref``: the given id when it still
    carries the marker, else the oldest marked broadcast of the channel."""
    def usable(item):
        return (has_broadcast_marker(item, event_ref)
                and (include_finished or life_cycle(item) not in FINISHED))

    given = get_broadcast(token, broadcast_id)
    if given and usable(given):
        return given
    return _oldest([item for item in _list_mine(token, "liveBroadcasts", BROADCAST_PARTS)
                    if usable(item)])


def find_stream(token, event_ref, stream_id=None, bound_stream_id=None):
    """The one stream for ``event_ref``: the given id, else the stream the
    broadcast is bound to, else the oldest stream titled with the marker."""
    for candidate in (stream_id, bound_stream_id):
        stream = get_stream(token, candidate)
        if stream and has_stream_marker(stream, event_ref):
            return stream
    # Discover by title only (id,snippet): no other stream's ingestion details
    # are ever fetched; then read the one matched stream in full.
    match = _oldest([item for item in _list_mine(token, "liveStreams", "id,snippet")
                     if has_stream_marker(item, event_ref)])
    return get_stream(token, match.get("id")) if match else None


def _ingest(stream):
    info = ((stream or {}).get("cdn") or {}).get("ingestionInfo") or {}
    address, name = info.get("ingestionAddress"), info.get("streamName")
    if not address or not name:
        raise ProviderFailure("YouTube", None)
    return address, name


# --- Zoom ----------------------------------------------------------------

def configure_zoom(zoom_token, meeting_id, stream, broadcast_id):
    address, name = _ingest(stream)
    _zoom("PATCH", f"/meetings/{meeting_id}/livestream", zoom_token,
          {"stream_url": address, "stream_key": name, "page_url": watch_url(broadcast_id)})


def _meeting_view(meeting):
    """The fields this module reads; host links, passcodes, join_url and
    H.323 details never leave this function."""
    meeting = meeting if isinstance(meeting, dict) else {}
    return {"id": str(meeting.get("id") or ""), "status": str(meeting.get("status") or ""),
            "topic": str(meeting.get("topic") or ""), "start_time": meeting.get("start_time"),
            "duration": meeting.get("duration"), "agenda": str(meeting.get("agenda") or ""),
            "created_at": str(meeting.get("created_at") or "")}


def get_meeting(zoom_token, meeting_id):
    return _meeting_view(_zoom("GET", f"/meetings/{meeting_id}", zoom_token))


def meeting_status(zoom_token, meeting_id):
    """Only the meeting's ``status``; host links and passcodes are dropped."""
    return get_meeting(zoom_token, meeting_id)["status"]


def has_meeting_marker(meeting, event_ref):
    marker = broadcast_marker(event_ref)
    return any(line.strip() == marker for line in str((meeting or {}).get("agenda") or "").splitlines())


def _list_meetings(zoom_token):
    query = {"type": "upcoming", "page_size": ZOOM_PAGE_SIZE}
    found = []
    for _ in range(LIST_MAX_PAGES):
        data = _zoom("GET", f"/users/me/meetings?{urlencode(query)}", zoom_token)
        found.extend(_meeting_view(item) for item in data.get("meetings") or []
                     if isinstance(item, dict))
        if not data.get("next_page_token"):
            break
        query["next_page_token"] = data["next_page_token"]
    return found


def _meeting_id(meeting):
    meeting_id = str((meeting or {}).get("id") or "")
    if not meeting_id.isdigit():
        raise ProviderFailure("Zoom", None)
    return meeting_id


def _schedule(create):
    return {"topic": create["topic"], "start_time": create["start_time"],
            "duration": create["duration_minutes"], "timezone": create["timezone"]}


def ensure_meeting(zoom_token, event_ref, meeting_id, create):
    """``(meeting_id, ours)``: the given meeting, else the oldest upcoming
    meeting carrying our agenda marker, else a new one. A marked meeting is
    rescheduled when ``create`` differs from its topic/start/duration."""
    if meeting_id:
        meeting = get_meeting(zoom_token, meeting_id)
        if not has_meeting_marker(meeting, event_ref):
            return meeting_id, False
    else:
        marked = [item for item in _list_meetings(zoom_token) if has_meeting_marker(item, event_ref)]
        meeting = min(marked, key=lambda item: (item["created_at"], item["id"])) if marked else None
        if meeting is None:
            created = _zoom("POST", "/users/me/meetings", zoom_token, {
                "type": 2, **_schedule(create), "agenda": broadcast_marker(event_ref),
                "settings": {"join_before_host": False, "waiting_room": True,
                             "auto_recording": "none"},
            })
            return _meeting_id(created), True
        meeting_id = _meeting_id(meeting)
    if create and meeting["status"] != "started" and (
            meeting["topic"] != create["topic"]
            or utc(meeting["start_time"]) != create["start_time"]
            or meeting["duration"] != create["duration_minutes"]):
        _zoom("PATCH", f"/meetings/{meeting_id}", zoom_token, _schedule(create))
    return meeting_id, True


# --- operations ----------------------------------------------------------

def prepare(yt_token, zoom_token, request):
    ref = request["event_ref"]
    if REHEARSAL_REF.fullmatch(ref) and request.get("managed_recovery"):
        if request.get("privacy") != "unlisted":
            raise Conflict("privacy_mismatch", "A managed rehearsal must be Unlisted.")
        supplied = request.get("zoom_meeting_id")
        if supplied and not has_meeting_marker(get_meeting(zoom_token, supplied), ref):
            raise Conflict("recovery_ineligible", "The Zoom meeting is not marked for this rehearsal.")
    meeting_id, meeting_ours = ensure_meeting(zoom_token, ref, request.get("zoom_meeting_id"),
                                              request.get("zoom_create"))
    description = described(request["description"], ref)
    snippet = {"title": request["title"], "description": description,
               "scheduledStartTime": request["scheduled_start"]}
    managed = request.get("managed_recovery", False)
    given_id = request.get("broadcast_id")
    broadcast = find_broadcast(yt_token, ref, given_id, include_finished=managed)
    if managed and given_id and (not broadcast or broadcast.get("id") != given_id):
        raise Conflict("recovery_ineligible", "The original managed broadcast was not found.")
    if managed and broadcast and (life_cycle(broadcast) not in PREPARABLE or not _managed(broadcast)):
        raise Conflict("recovery_ineligible", "The existing broadcast cannot be prepared for recovery.")
    if broadcast is None:
        broadcast = _yt("POST", "liveBroadcasts", yt_token, {"part": BROADCAST_PARTS}, {
            "snippet": snippet,
            "status": {"privacyStatus": request["privacy"], "selfDeclaredMadeForKids": False},
            "contentDetails": {"enableAutoStart": True, "enableAutoStop": not managed, "enableDvr": True},
        })
    elif life_cycle(broadcast) in PREPARABLE:
        current = broadcast.get("snippet") or {}
        if (current.get("title") != snippet["title"]
                or current.get("description") != description
                or utc(current.get("scheduledStartTime")) != snippet["scheduledStartTime"]
                or (broadcast.get("status") or {}).get("privacyStatus") != request["privacy"]):
            broadcast = _yt("PUT", "liveBroadcasts", yt_token, {"part": "id,snippet,status"}, {
                "id": broadcast["id"], "snippet": snippet,
                "status": {"privacyStatus": request["privacy"]},
            }) or broadcast
    broadcast_id = str(broadcast.get("id") or "")
    if not broadcast_id:
        raise ProviderFailure("YouTube", None)
    bound = (broadcast.get("contentDetails") or {}).get("boundStreamId")
    stream = find_stream(yt_token, ref, request.get("stream_id"), bound)
    if stream is None:
        stream = _yt("POST", "liveStreams", yt_token, {"part": STREAM_PARTS}, {
            "snippet": {"title": stream_title(ref)},
            "cdn": {"ingestionType": "rtmp", "resolution": "variable", "frameRate": "variable"},
        })
    stream_id = str(stream.get("id") or "")
    if not stream_id:
        raise ProviderFailure("YouTube", None)
    if bound != stream_id and life_cycle(broadcast) in PREPARABLE:
        broadcast = _yt("POST", "liveBroadcasts/bind", yt_token, {
            "id": broadcast_id, "streamId": stream_id, "part": BROADCAST_PARTS}) or broadcast
    cover = _cover(yt_token, broadcast_id, request) if request.get("image") is not None else None
    if managed:
        broadcast = get_broadcast(yt_token, broadcast_id)
        if not broadcast or not _managed(broadcast) or (
                (broadcast.get("contentDetails") or {}).get("boundStreamId") != stream_id):
            raise Conflict("recovery_ineligible", "YouTube did not confirm the managed stream settings.")
    configure_zoom(zoom_token, meeting_id, stream, broadcast_id)
    status = broadcast.get("status") or {}
    return {
        "broadcast_id": broadcast_id,
        "stream_id": stream_id,
        "watch_url": watch_url(broadcast_id),
        "studio_url": studio_url(broadcast_id),
        **({"managed_recovery": True} if managed else {}),
        "life_cycle_status": life_cycle(broadcast) or None,
        "privacy": status.get("privacyStatus") or request["privacy"],
        "scheduled_start": utc((broadcast.get("snippet") or {}).get("scheduledStartTime"))
        or request["scheduled_start"],
        "zoom_meeting_id": meeting_id,
        "zoom_meeting_created": meeting_ours,
        **({"zoom_meeting_isolated": True} if managed and REHEARSAL_REF.fullmatch(ref)
           else {}),
        "zoom_livestream_configured": True,
        **({"thumbnail": cover} if cover is not None else {}),
    }


class NotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _best_thumbnail(data):
    items = data.get("items") or [{}]
    urls = items[0] if isinstance(items[0], dict) else {}
    return next((urls[key].get("url") for key in ("maxres", "standard", "high", "medium", "default")
                 if isinstance(urls.get(key), dict) and urls[key].get("url")), None)


def _cover(yt_token, broadcast_id, request):
    """The outcome of putting the event's image on the broadcast just prepared.

    YouTube offers no way to hand a cover to ``liveBroadcasts.insert``; the
    image goes on right after the broadcast is bound, so the video exists
    with its cover from the caller's point of view. A refusal never fails
    the preparation — the stream is ready either way — it is reported for
    the caller to act on and audited by the handler."""
    image, content_type = request["image"], request["content_type"]
    try:
        data = _thumbnails_set(yt_token, broadcast_id, content_type, image)
    except ProviderFailure as exc:
        return {"set": False, "status": exc.status, "reason": exc.reason}
    return {"set": True, "bytes": len(image), "thumbnail_url": _best_thumbnail(data)}


def thumbnail(yt_token, request):
    """Upload the event's own image as the thumbnail of its marked broadcast.

    Only a broadcast carrying the event marker is touched. The image bytes are
    checked here (type, magic bytes, size) so YouTube never silently keeps the
    channel default because of a malformed upload."""
    image, content_type = request["image"], request["content_type"]
    if len(image) > THUMBNAIL_MAX_BYTES or not image.startswith(THUMBNAIL_TYPES[content_type]):
        raise ValueError("image must be a PNG or JPEG of at most 2 MB.")
    broadcast = find_broadcast(yt_token, request["event_ref"], request["broadcast_id"], include_finished=True)
    if broadcast is None or str(broadcast.get("id")) != request["broadcast_id"]:
        raise NotFound("broadcast")
    result = _thumbnails_set(yt_token, broadcast["id"], content_type, image)
    return {"thumbnail_set": True, "broadcast_id": str(broadcast["id"]), "bytes": len(image),
            "thumbnail_url": _best_thumbnail(result)}


def start(yt_token, zoom_token, request):
    meeting_id = request["zoom_meeting_id"]
    status = meeting_status(zoom_token, meeting_id)
    if status != "started":
        raise Conflict("meeting_not_started", "The Zoom meeting has not started yet.")
    if get_broadcast(yt_token, request["broadcast_id"]) is None:
        raise NotFound("broadcast")
    stream = get_stream(yt_token, request["stream_id"], "id,cdn")
    if stream is None:
        raise NotFound("stream")
    _start_zoom_livestream(zoom_token, meeting_id, stream, request["broadcast_id"])
    return {"started": True, "meeting_status": status}


def _require_retry_time(deadline):
    if deadline and datetime.now(timezone.utc) >= deadline:
        raise Conflict("retry_expired", "The livestream retry window has expired.")


def _start_zoom_livestream(zoom_token, meeting_id, stream, broadcast_id, *, deadline=None):
    _require_retry_time(deadline)
    configure_zoom(zoom_token, meeting_id, stream, broadcast_id)
    _require_retry_time(deadline)
    _zoom("PATCH", f"/meetings/{meeting_id}/livestream/status", zoom_token,
          {"action": "start", "settings": {"active_speaker_name": False}})


def retry_rehearsal(yt_token, zoom_token, request):
    """Read the exact marked provider objects; optionally start after the host joins."""
    ref = request["event_ref"]
    meeting_id = request["zoom_meeting_id"]
    broadcast_id = request["broadcast_id"]
    stream_id = request["stream_id"]
    start_before = request.get("start_before")

    meeting = get_meeting(zoom_token, meeting_id)
    if meeting["id"] != meeting_id or not has_meeting_marker(meeting, ref):
        raise Conflict("retry_ineligible", "Zoom did not confirm this rehearsal's meeting.")
    status = meeting["status"]
    if start_before and status == "waiting":
        raise Conflict("meeting_not_started", "The Zoom meeting has not started yet.")
    if status != ("started" if start_before else "waiting"):
        raise Conflict("retry_ineligible", "Zoom meeting is not in the required state.")

    broadcast = get_broadcast(yt_token, broadcast_id)
    if not broadcast or broadcast.get("id") != broadcast_id or not has_broadcast_marker(broadcast, ref):
        raise Conflict("retry_ineligible", "YouTube did not confirm this rehearsal's broadcast.")
    if (broadcast.get("status") or {}).get("privacyStatus") != "unlisted":
        raise Conflict("privacy_mismatch", "YouTube did not confirm Unlisted privacy.")
    snippet = broadcast.get("snippet") or {}
    if life_cycle(broadcast) != "ready" or snippet.get("actualStartTime") or snippet.get("actualEndTime"):
        raise Conflict("retry_ineligible", "The YouTube broadcast is no longer ready to start.")
    details = broadcast.get("contentDetails") or {}
    if details.get("boundStreamId") != stream_id or details.get("enableAutoStart") is not True:
        raise Conflict("retry_ineligible", "The original YouTube stream binding or Auto Start has changed.")
    stream = get_stream(yt_token, stream_id)
    if not stream or stream.get("id") != stream_id or not has_stream_marker(stream, ref):
        raise Conflict("retry_ineligible", "YouTube did not confirm this rehearsal's stream.")
    if (stream.get("status") or {}).get("streamStatus") not in {"ready", "inactive"}:
        raise Conflict("retry_ineligible", "The original YouTube stream is not idle.")

    if start_before:
        _start_zoom_livestream(zoom_token, meeting_id, stream, broadcast_id,
                               deadline=datetime.fromisoformat(start_before))
    return {
        "zoom_meeting_id": meeting_id,
        "meeting_status": status,
        "broadcast_id": broadcast_id,
        "stream_id": stream_id,
        "watch_url": watch_url(broadcast_id),
        "life_cycle_status": "ready",
        "privacy": "unlisted",
        "started": bool(start_before),
    }


def host_launch(zoom_token, request):
    """The fresh official Zoom host link for a marked rehearsal meeting.

    Refuses (``not_rehearsal_meeting``) unless the event ref is a rehearsal
    ref and Zoom reports the exact requested meeting carrying that ref's
    agenda marker, so an arbitrary or real event meeting never yields a host
    link. Nothing here starts the meeting or touches the livestream."""
    ref, meeting_id = request["event_ref"], request["zoom_meeting_id"]
    if not REHEARSAL_REF.fullmatch(ref):
        raise Conflict("not_rehearsal_meeting", "Host launch is only available for rehearsals.")
    meeting = _zoom("GET", f"/meetings/{meeting_id}", zoom_token)
    view = _meeting_view(meeting)
    if view["id"] != meeting_id or not has_meeting_marker(view, ref):
        raise Conflict("not_rehearsal_meeting",
                       "The Zoom meeting is not this rehearsal's meeting.")
    link = meeting.get("start_url") if isinstance(meeting, dict) else None
    if not isinstance(link, str) or not ZOOM_HOST_LINK.fullmatch(link):
        raise ProviderFailure("Zoom", None, "GET /meetings/{id}")
    return {"host_launch_url": link, "zoom_meeting_id": meeting_id,
            "meeting_status": view["status"]}


def check(yt_token, request):
    broadcast = get_broadcast(yt_token, request["broadcast_id"])
    if broadcast is None:
        raise NotFound("broadcast")
    details = broadcast.get("contentDetails") or {}
    stream_id = details.get("boundStreamId")
    stream = get_stream(yt_token, stream_id, "id,status") if stream_id else None
    stream_status = (stream or {}).get("status") or {}
    return {
        "life_cycle_status": life_cycle(broadcast) or None,
        "stream_status": stream_status.get("streamStatus"),
        "health_status": (stream_status.get("healthStatus") or {}).get("status"),
        "actual_start_time": (broadcast.get("snippet") or {}).get("actualStartTime"),
        "bound_stream_id": stream_id,
        "enable_auto_start": details.get("enableAutoStart"),
        "enable_auto_stop": details.get("enableAutoStop"),
        "watch_url": watch_url(broadcast["id"]),
        "privacy": (broadcast.get("status") or {}).get("privacyStatus"),
    }


def _managed(broadcast):
    details = broadcast.get("contentDetails") or {}
    return details.get("enableAutoStart") is True and details.get("enableAutoStop") is False


def _exact_broadcast(yt_token, request):
    broadcast = get_broadcast(yt_token, request["broadcast_id"])
    if not broadcast:
        raise NotFound("broadcast")
    details = broadcast.get("contentDetails") or {}
    if (not has_broadcast_marker(broadcast, request["event_ref"])
            or details.get("boundStreamId") != request["stream_id"]):
        raise Conflict("recovery_ineligible", "The original broadcast and stream binding do not match.")
    if (broadcast.get("status") or {}).get("privacyStatus") != request["privacy"]:
        raise Conflict("privacy_mismatch", "The managed broadcast privacy has changed.")
    return broadcast


def _observation(broadcast, stream):
    status = (stream or {}).get("status") or {}
    return {
        "life_cycle_status": life_cycle(broadcast),
        "stream_status": status.get("streamStatus"),
        "health_status": (status.get("healthStatus") or {}).get("status"),
        "managed_recovery": _managed(broadcast),
    }


def _enable_recovery(yt_token, zoom_token, request, broadcast):
    """Update only a marked, untouched upcoming broadcast's contentDetails."""
    if life_cycle(broadcast) not in PREPARABLE:
        raise Conflict("recovery_ineligible", "The broadcast is no longer upcoming.")
    stream = get_stream(yt_token, request["stream_id"], "id,snippet,status")
    if (not has_stream_marker(stream, request["event_ref"])
            or _observation(broadcast, stream)["stream_status"] not in {"ready", "inactive"}
            or meeting_status(zoom_token, request["zoom_meeting_id"]) != "waiting"):
        raise Conflict("recovery_ineligible", "The original stream and meeting must both be idle.")
    if not _managed(broadcast):
        # A part update resets omitted writable fields. Copy all documented
        # writable contentDetails from the read, leaving read-only fields out.
        writable = {
            "monitorStream", "enableDvr", "enableEmbed", "recordFromStart",
            "startWithSlate", "closedCaptionsType", "projection", "latencyPreference",
            "enableLowLatency", "enableClosedCaptions",
        }
        details = {key: value for key, value in broadcast["contentDetails"].items()
                   if key in writable}
        monitor = details.get("monitorStream")
        if isinstance(monitor, dict):
            details["monitorStream"] = {key: value for key, value in monitor.items()
                                        if key in {"enableMonitorStream", "broadcastStreamDelayMs"}}
        # Prefer current fields if the API supplies deprecated aliases too.
        if "latencyPreference" in details:
            details.pop("enableLowLatency", None)
        if "closedCaptionsType" in details:
            details.pop("enableClosedCaptions", None)
        details.update(enableAutoStart=True, enableAutoStop=False)
        _yt("PUT", "liveBroadcasts", yt_token, {"part": "id,contentDetails"},
            {"id": request["broadcast_id"], "contentDetails": details})
        broadcast = _exact_broadcast(yt_token, request)
        if not _managed(broadcast):
            raise Conflict("recovery_ineligible", "YouTube did not confirm the managed stream settings.")
    return _observation(broadcast, stream)


def managed_broadcast(operation, yt_token, zoom_token, request):
    broadcast = _exact_broadcast(yt_token, request)
    state = life_cycle(broadcast)
    if operation == "enable-recovery":
        return _enable_recovery(yt_token, zoom_token, request, broadcast)
    if not _managed(broadcast):
        raise Conflict("recovery_ineligible", "The original broadcast is not managed for recovery.")
    if operation == "finish":
        if state == "live":
            broadcast = _yt("POST", "liveBroadcasts/transition", yt_token, {
                "id": request["broadcast_id"], "broadcastStatus": "complete", "part": "id,status",
            })
            state = life_cycle(broadcast)
        return {"life_cycle_status": state, "finished": state == "complete"}
    if state in FINISHED:
        return _observation(broadcast, None)
    stream = get_stream(yt_token, request["stream_id"],
                        STREAM_PARTS if operation == "recover" else "id,snippet,status")
    if not has_stream_marker(stream, request["event_ref"]):
        raise Conflict("recovery_ineligible", "The original ingest stream does not match.")
    observation = _observation(broadcast, stream)
    try:
        observation["meeting_status"] = meeting_status(zoom_token, request["zoom_meeting_id"])
    except ProviderFailure as exc:
        if exc.status != 404:
            raise
        observation["meeting_status"] = "missing"
    if operation == "recovery-check":
        return observation
    if state != "live" or observation["meeting_status"] != "started":
        raise Conflict("recovery_ineligible", "The original broadcast or meeting cannot restart.")
    if observation["stream_status"] == "active" and observation["health_status"] != "noData":
        return observation
    if observation["stream_status"] not in {"ready", "inactive", "active"}:
        raise Conflict("recovery_ineligible", "YouTube did not confirm a recoverable ingest state.")
    try:
        _start_zoom_livestream(zoom_token, request["zoom_meeting_id"], stream, request["broadcast_id"])
    except ProviderFailure as exc:
        if exc.provider == "Zoom" and exc.status in {400, 401, 403, 404, 409, 422}:
            raise Conflict("restart_rejected", f"Zoom rejected the restart (HTTP {exc.status}).") from None
        raise
    return dict(observation, restart_requested=True)


def delete(yt_token, request, zoom_token=None):
    ref = request["event_ref"]
    broadcast = find_broadcast(yt_token, ref, request.get("broadcast_id"), include_finished=True)
    if broadcast is not None and life_cycle(broadcast) in ON_AIR:
        raise Conflict("broadcast_live", "The broadcast is or was live; it is not deleted.")
    bound = ((broadcast or {}).get("contentDetails") or {}).get("boundStreamId")
    stream = find_stream(yt_token, ref, request.get("stream_id"), bound)
    deleted = {"broadcast": False, "stream": False}
    if broadcast is not None:
        deleted["broadcast"] = _delete(yt_token, "liveBroadcasts", broadcast["id"])
    if stream is not None:
        deleted["stream"] = _delete(yt_token, "liveStreams", stream["id"])
    result = {"deleted": deleted}
    if request.get("zoom_meeting_id"):
        result["zoom_meeting_deleted"] = delete_meeting(zoom_token, ref, request["zoom_meeting_id"])
    return result


def delete_meeting(zoom_token, event_ref, meeting_id):
    """Delete only a meeting that carries our agenda marker and is still
    waiting; a caller-supplied (unmarked) or started meeting is left alone."""
    try:
        meeting = get_meeting(zoom_token, meeting_id)
        if not has_meeting_marker(meeting, event_ref) or meeting["status"] != "waiting":
            return False
        _zoom("DELETE", f"/meetings/{meeting_id}", zoom_token)
    except ProviderFailure as exc:
        if exc.status == 404:
            return False
        raise
    return True


def _delete(token, path, resource_id):
    try:
        _yt("DELETE", path, token, {"id": resource_id})
    except ProviderFailure as exc:
        if exc.status == 404:
            return False
        raise
    return True
