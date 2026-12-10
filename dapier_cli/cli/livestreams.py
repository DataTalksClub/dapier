"""The `dapier livestreams` noun: the typed event-livestream broker."""

from .. import commands

GROUPS = ("livestreams",)
OPERATIONS = ("status", "prepare", "start", "check", "delete")


def register(sub):
    p = sub.add_parser("livestreams",
                       help="Event livestreams on YouTube + Zoom (stream keys stay server-side)")
    ops = p.add_subparsers(dest="command", required=True)
    for name in OPERATIONS:
        op = ops.add_parser(name, help=f"POST /api/agent/livestreams/{name}")
        op.add_argument("--agent", required=True, help="Agent holding the livestream grant")
        op.add_argument("--youtube-connection", required=True, help="YouTube connection ID")
        op.add_argument("--zoom-connection", required=True, help="Zoom API connection ID")
        if name in ("prepare", "delete"):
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
        if name in ("start", "check"):
            op.add_argument("--broadcast-id", required=True)
        else:
            op.add_argument("--broadcast-id", default=None)
        if name == "start":
            op.add_argument("--stream-id", required=True)
        else:
            op.add_argument("--stream-id", default=None)


def run(args, api_url, debug, child=None):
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
    return commands.livestreams_call(api_url, args.command, body, debug=debug)
