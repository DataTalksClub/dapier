"""The `dapier livestreams` noun: the typed event-livestream broker."""

import base64
from pathlib import Path
from urllib.parse import urlencode

from .. import commands

GROUPS = ("livestreams",)
OPERATIONS = ("status", "prepare", "start", "check", "delete", "thumbnail")
# The broker accepts a PNG or JPEG cover of at most 2 MB.
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
IMAGE_MAX_BYTES = 2 * 1024 * 1024


def register(sub):
    p = sub.add_parser("livestreams",
                       help="Event livestreams on YouTube + Zoom (stream keys stay server-side)")
    ops = p.add_subparsers(dest="command", required=True)
    for name in OPERATIONS:
        op = ops.add_parser(name, help=f"POST /api/agent/livestreams/{name}")
        op.add_argument("--agent", required=True, help="Agent holding the livestream grant")
        op.add_argument("--youtube-connection", required=True, help="YouTube connection ID")
        op.add_argument("--zoom-connection", required=True, help="Zoom API connection ID")
        if name in ("prepare", "delete", "thumbnail"):
            op.add_argument("--event-ref", required=True, help="Event marker, e.g. dtc-event-<uuid>")
        if name == "start":
            op.add_argument("--zoom-meeting-id", required=True)
        elif name == "prepare":
            op.add_argument("--zoom-meeting-id", default=None,
                            help="Existing meeting; omit to reuse/create the event's meeting "
                                 "(needs the --zoom-* schedule)")
            op.add_argument("--zoom-topic", default=None)
            op.add_argument("--zoom-start-time", default=None, help="ISO-8601 with a UTC offset")
            op.add_argument("--zoom-duration", type=int, default=None, help="Minutes, 15-480")
            op.add_argument("--zoom-timezone", default=None, help="IANA zone, e.g. Europe/Berlin")
        elif name == "delete":
            op.add_argument("--zoom-meeting-id", default=None,
                            help="Also delete this meeting if it carries the event marker "
                                 "and has not started")
        if name == "prepare":
            op.add_argument("--title", required=True)
            op.add_argument("--description", default="")
            op.add_argument("--scheduled-start", required=True, help="ISO-8601 with a UTC offset")
            op.add_argument("--privacy", choices=("public", "unlisted", "private"), default="public")
            op.add_argument("--image", default=None,
                            help="Event poster (PNG/JPEG, at most 2 MB): the broadcast is created "
                                 "with it as its cover")
        elif name == "thumbnail":
            op.add_argument("--image", required=True,
                            help="PNG/JPEG cover (at most 2 MB) for the event's broadcast")
        if name in ("start", "check", "thumbnail"):
            op.add_argument("--broadcast-id", required=True)
        else:
            op.add_argument("--broadcast-id", default=None)
        if name == "start":
            op.add_argument("--stream-id", required=True)
        else:
            op.add_argument("--stream-id", default=None)
    link = ops.add_parser(
        "host-launch-link",
        help="Print the operator console link that opens a rehearsal's Zoom meeting as host",
        description="Prints GET /api/admin/livestreams/host-launch for one isolated "
                    "rehearsal. Open it in a browser signed in to the Dapier console as an "
                    "operator; Dapier redirects straight into the Zoom host seat only when "
                    "the meeting carries that rehearsal's marker. The link holds no secret "
                    "and this command never fetches the Zoom host link itself.")
    link.add_argument("--rehearsal", required=True, help="Website rehearsal UUID")
    link.add_argument("--zoom-meeting-id", required=True)
    link.add_argument("--zoom-connection", required=True, help="Zoom API connection ID")


def host_launch_link(args, api_url):
    query = urlencode({"rehearsal": args.rehearsal.strip().lower(),
                       "meeting": args.zoom_meeting_id.strip(),
                       "connection": args.zoom_connection.strip()})
    print(f"{api_url.rstrip('/')}/api/admin/livestreams/host-launch?{query}")
    return 0


def run(args, api_url, debug, child=None):
    if args.command == "host-launch-link":
        return host_launch_link(args, api_url)
    body = {"agent": args.agent, "youtube_connection_id": args.youtube_connection,
            "zoom_connection_id": args.zoom_connection}
    for field in ("event_ref", "zoom_meeting_id", "title", "description", "scheduled_start",
                  "privacy", "broadcast_id", "stream_id"):
        value = getattr(args, field, None)
        if value is not None and (value != "" or field == "description"):
            body[field] = value
    create = {"topic": getattr(args, "zoom_topic", None),
              "start_time": getattr(args, "zoom_start_time", None),
              "duration_minutes": getattr(args, "zoom_duration", None),
              "timezone": getattr(args, "zoom_timezone", None)}
    if any(value is not None for value in create.values()):
        body["zoom_create"] = create
    image = getattr(args, "image", None)
    if image:
        content_type, encoded = _poster(image)
        body["content_type"], body["image_b64"] = content_type, encoded
    return commands.livestreams_call(api_url, args.command, body, debug=debug)


def _poster(path):
    """``(content_type, image_b64)`` of a PNG or JPEG file; exits with a message otherwise."""
    content_type = IMAGE_TYPES.get(Path(path).suffix.lower())
    if not content_type:
        raise SystemExit(f"--image must be a .png or .jpg file: {path}")
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise SystemExit(f"Cannot read {path}: {exc}") from None
    if len(data) > IMAGE_MAX_BYTES:
        raise SystemExit(f"--image must be at most 2 MB: {path}")
    return content_type, base64.b64encode(data).decode("ascii")
