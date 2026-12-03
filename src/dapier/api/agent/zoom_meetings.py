"""Meeting-only access to a shared Zoom account."""

import json
import re
from datetime import datetime

from ...auth import authz
from ...connections import records, tokens
from ...connectors import registry
from . import common


_SCOPES = {
    "create": "meeting:write:meeting",
    "update": "meeting:update:meeting",
    "delete": "meeting:delete:meeting",
}
_SETTINGS = '{"join_before_host":true,"approval_type":2,"waiting_room":false}'


def _action(connection_id, operation, body):
    action = {"type": f"zoom_{operation}_meeting", "connection_id": connection_id}
    data = {}
    if operation in ("update", "delete"):
        meeting_id = str(body.get("meeting_id") or "")
        if not re.fullmatch(r"[0-9]{1,20}", meeting_id):
            raise ValueError("A numeric Zoom meeting ID is required.")
        data["meeting_id"] = meeting_id
        action["meeting_id"] = "{meeting_id}"
    if operation in ("create", "update"):
        start = str(body.get("start_time") or "")
        try:
            if datetime.fromisoformat(start.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError
        except ValueError:
            raise ValueError("A start time with a UTC offset is required.") from None
        duration = body.get("duration")
        if type(duration) is not int or not 1 <= duration <= 1440:
            raise ValueError("Duration must be between 1 and 1440 minutes.")
        data.update(start_time=start, duration=duration)
        action.update(start_time="{start_time}", duration="{duration}", timezone="UTC")
    if operation == "create":
        topic = str(body.get("topic") or "").strip()[:200]
        if not topic:
            raise ValueError("A meeting topic is required.")
        data.update(topic=topic, settings=_SETTINGS)
        action.update(topic="{topic}", settings="{settings}")
    if operation == "delete":
        action["send_notifications"] = False
    return action, {"data": data}


def _missing_scopes(connection, operation):
    expected = _SCOPES.values() if operation in ("status", "create") else (_SCOPES[operation],)
    return sorted(set(expected) - set(connection.get("granted_scopes") or ()))


def route(event, connection_id, operation):
    subject, error = common.authenticate(event)
    if error:
        return error
    try:
        body = json.loads(event.get("body") or "{}")
        if not isinstance(body, dict):
            raise ValueError
        agent = authz.validate_agent(body.get("agent"))
    except (TypeError, ValueError):
        return common._json_response(400, {"error": "A valid agent is required."})
    connections, grants = common._tables()
    if (common._check_agent_binding(event, agent)
            or not authz.check_grant(grants, subject=subject, agent=agent,
                                     connection_id=connection_id, operation=authz.ZOOM_MEETINGS)):
        return common._json_response(403, {"error": "Zoom meeting access is not granted."})
    connection = records.get_connection(connections, connection_id)
    if not connection or connection.get("provider") != "zoom" or records.is_zoom_webhook(connection):
        return common._json_response(404, {"error": "Zoom API connection not found."})
    missing = _missing_scopes(connection, operation)
    if operation == "status":
        result = {
            "account": connection.get("account_title") or "",
            "missing_scopes": missing,
            "health": "not_connected",
        }
        if connection.get("status") == "connected" and not missing:
            try:
                tokens.get_access_token(connection)
                result["health"] = "ok"
            except (tokens.TokenError, records.BindingError):
                result["health"] = "unavailable"
        return common._no_store(common._json_response(200, result))
    if connection.get("status") != "connected" or missing:
        return common._json_response(409, {"error": "Zoom must be authorized for meeting management."})
    if not common._check_rate(subject, connection_id):
        return common._json_response(429, {"error": "Zoom meeting requests are rate-limited."})
    try:
        action, data = _action(connection_id, operation, body)
        result = registry.run_action(action, data)
        if operation == "create":
            meeting = result["meeting"]
            if not meeting.get("join_url") or not str(meeting.get("id") or "").isdigit():
                raise RuntimeError("Incomplete Zoom meeting response")
            result = {"meeting": {"id": meeting["id"], "join_url": meeting["join_url"]}}
    except ValueError as exc:
        return common._json_response(400, {"error": str(exc)})
    except registry.ProviderActionError as exc:
        if operation == "delete" and exc.status == 404:
            return common._json_response(200, {"deleted": False})
        common.audit.emit(connection_id, f"zoom.meeting.{operation}", subject, agent=agent,
                          outcome="error", error=f"Zoom HTTP {exc.status}")
        status = exc.status if exc.status in (401, 403, 404) else 502
        return common._json_response(status, {"error": f"Zoom returned HTTP {exc.status}."})
    except (RuntimeError, tokens.TokenError, records.BindingError) as exc:
        common.audit.emit(connection_id, f"zoom.meeting.{operation}", subject, agent=agent,
                          outcome="error", error=type(exc).__name__)
        return common._json_response(502, {"error": "Zoom meeting operation failed."})
    common.audit.emit(connection_id, f"zoom.meeting.{operation}", subject, agent=agent, outcome="ok")
    return common._no_store(common._json_response(200, result))
