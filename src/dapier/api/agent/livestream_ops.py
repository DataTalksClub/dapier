"""Provider calls behind ``/api/agent/livestreams/*``: YouTube Live
(liveBroadcasts/liveStreams) and the Zoom meeting livestream settings.

Dapier only brokers the provider calls; the livestream state machine lives
in the DTC website. Every resource this module creates or reuses carries an
event marker — the broadcast description line ``dtc-event-ref: <ref>`` and
the stream title ``dtc-event-ref <ref>`` — and nothing without a matching
marker is reused, updated or deleted.

Secrets never leave this module: the stream ingestion address and stream
name (the Zoom ``stream_url``/``stream_key``) travel only from the YouTube
response into the Zoom request body, and Zoom's meeting ``start_url`` and
passcode are dropped on read. ``ProviderFailure`` carries the provider name
and HTTP status only — never a provider body.
"""

import json
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

YOUTUBE_API_URL = "https://www.googleapis.com/youtube/v3"
ZOOM_API_URL = "https://api.zoom.us/v2"

MARKER_PREFIX = "dtc-event-ref"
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

# Test seam: a callable ``(method, url, *, headers, body, timeout)``.
transport = None


class ProviderFailure(Exception):
    """A provider call failed; carries only the provider and HTTP status."""

    def __init__(self, provider, status):
        super().__init__(f"{provider} returned HTTP {status}" if status else f"{provider} unreachable")
        self.provider = provider
        self.status = status


def _send(provider, method, url, token, payload=None):
    send = transport
    if send is None:
        from ...engine.actions import base
        send = base._default_transport
    headers = {"authorization": f"Bearer {token}"}
    body = None
    if payload is not None:
        headers["content-type"] = "application/json"
        body = json.dumps(payload, separators=(",", ":")).encode()
    try:
        status, raw = send(method, url, headers=headers, body=body, timeout=15)
    except Exception as exc:
        status = getattr(exc, "code", None)
        if not isinstance(status, int):
            raise ProviderFailure(provider, None) from None
        raw = b""
    if status >= 300:
        raise ProviderFailure(provider, status)
    try:
        data = json.loads((raw or b"").decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _yt(method, path, token, query, payload=None):
    return _send("YouTube", method, f"{YOUTUBE_API_URL}/{path}?{urlencode(query)}", token, payload)


def _zoom(method, path, token, payload=None):
    return _send("Zoom", method, f"{ZOOM_API_URL}{path}", token, payload)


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
    return _oldest([item for item in _list_mine(token, "liveStreams", STREAM_PARTS)
                    if has_stream_marker(item, event_ref)])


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


def meeting_status(zoom_token, meeting_id):
    """Only the meeting's ``status``; host links and passcodes are dropped."""
    return str(_zoom("GET", f"/meetings/{meeting_id}", zoom_token).get("status") or "")


# --- operations ----------------------------------------------------------

def prepare(yt_token, zoom_token, request):
    ref = request["event_ref"]
    description = described(request["description"], ref)
    snippet = {"title": request["title"], "description": description,
               "scheduledStartTime": request["scheduled_start"]}
    broadcast = find_broadcast(yt_token, ref, request.get("broadcast_id"))
    if broadcast is None:
        broadcast = _yt("POST", "liveBroadcasts", yt_token, {"part": BROADCAST_PARTS}, {
            "snippet": snippet,
            "status": {"privacyStatus": request["privacy"], "selfDeclaredMadeForKids": False},
            "contentDetails": {"enableAutoStart": True, "enableAutoStop": True, "enableDvr": True},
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
    configure_zoom(zoom_token, request["zoom_meeting_id"], stream, broadcast_id)
    status = broadcast.get("status") or {}
    return {
        "broadcast_id": broadcast_id,
        "stream_id": stream_id,
        "watch_url": watch_url(broadcast_id),
        "studio_url": studio_url(broadcast_id),
        "life_cycle_status": life_cycle(broadcast) or None,
        "privacy": status.get("privacyStatus") or request["privacy"],
        "scheduled_start": utc((broadcast.get("snippet") or {}).get("scheduledStartTime"))
        or request["scheduled_start"],
        "zoom_meeting_id": request["zoom_meeting_id"],
        "zoom_livestream_configured": True,
    }


class NotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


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
    configure_zoom(zoom_token, meeting_id, stream, request["broadcast_id"])
    _zoom("PATCH", f"/meetings/{meeting_id}/livestream/status", zoom_token,
          {"action": "start", "settings": {"active_speaker_name": False}})
    return {"started": True, "meeting_status": status}


def check(yt_token, request):
    broadcast = get_broadcast(yt_token, request["broadcast_id"])
    if broadcast is None:
        raise NotFound("broadcast")
    stream_id = request.get("stream_id") or (broadcast.get("contentDetails") or {}).get("boundStreamId")
    stream = get_stream(yt_token, stream_id, "id,status") if stream_id else None
    stream_status = (stream or {}).get("status") or {}
    return {
        "life_cycle_status": life_cycle(broadcast) or None,
        "stream_status": stream_status.get("streamStatus"),
        "health_status": (stream_status.get("healthStatus") or {}).get("status"),
        "actual_start_time": (broadcast.get("snippet") or {}).get("actualStartTime"),
        "watch_url": watch_url(broadcast["id"]),
        "privacy": (broadcast.get("status") or {}).get("privacyStatus"),
    }


def delete(yt_token, request):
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
    return {"deleted": deleted}


def _delete(token, path, resource_id):
    try:
        _yt("DELETE", path, token, {"id": resource_id})
    except ProviderFailure as exc:
        if exc.status == 404:
            return False
        raise
    return True
