"""Forward Slack workspace join events through an authenticated HTTP callback."""
import json
import time
from urllib import error, request
from urllib.parse import urlsplit

from plugins.slack.runners.slack import _slack_rpc, _token_for
from src.dapier.connectors.webhook import run_http_request
from src.dapier.engine.actions.templating import render
from src.dapier.engine.actions.webhook import HttpError, retry_after_seconds

_SLACK_USER_INFO = "https://slack.com/api/users.info"


def _profile_email(member, workspace_id, member_id):
    if (not isinstance(member, dict) or member.get("id") != member_id
            or member.get("team_id") != workspace_id or member.get("deleted")
            or member.get("is_bot") or member.get("is_app_user")):
        return None
    profile = member.get("profile")
    email = profile.get("email") if isinstance(profile, dict) else None
    if isinstance(email, str):
        return email.strip() or None
    return None


def _lookup_email(action, workspace_id, member_id, transport):
    try:
        token = _token_for(action)
    except Exception:
        return None, "lookup_failed"
    for attempt in range(2):
        try:
            result = _slack_rpc(_SLACK_USER_INFO, token, {"user": member_id},
                                method="GET", timeout=5, transport=transport)
        except RuntimeError:
            if attempt == 0:
                time.sleep(0.5)
            continue
        if not isinstance(result, dict) or result.get("ok") is not True:
            return None, "lookup_failed"
        email = _profile_email(result.get("user"), workspace_id, member_id)
        return email, "lookup" if email else "unavailable"
    # The signed join remains actionable if Slack's separate profile API
    # is temporarily unavailable. The website records it for review.
    return None, "lookup_failed"


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _callback_transport(method, url, *, headers, body, timeout):
    opener = request.build_opener(_NoRedirect())
    outbound = request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(outbound, timeout=timeout) as response:
            return response.status, response.read()
    except error.HTTPError as response:
        with response:
            raise HttpError(f"http_request returned HTTP {response.code}", status=response.code,
                            retry_after=retry_after_seconds(response.headers)) from response


def run_slack_member_join_callback(action, event, *, steps=None, slack_transport=None,
                                   callback_transport=None):
    """Enrich and send within one action so the profile and resolved email stay out of outputs."""
    url = render(action.get("url"), event, steps).strip()
    if not url:
        raise ValueError("Slack join callback needs a non-empty url")
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username or target.password:
        raise ValueError("Slack join callback needs an HTTPS url without login credentials")
    bearer = render(action.get("auth_token"), event, steps).strip()
    if not bearer or bearer.lower() == "bearer":
        raise ValueError("Slack join callback needs a bearer token")
    data = event.get("data")
    if (event.get("connector") != "slack" or event.get("event") != "workspace.member_joined"
            or not isinstance(data, dict) or data.get("type") != "team_join"
            or data.get("connection_id") != action.get("connection_id")
            or data.get("is_bot") is not False or data.get("deleted") is not False):
        raise ValueError("Slack join callback requires an active human workspace join from its connection")
    workspace_id = str(data.get("team_id") or "")
    member_id = str(data.get("user_id") or "")
    event_id = str(data.get("event_id") or "")
    if not (workspace_id and member_id and event_id):
        raise ValueError("workspace.member_joined needs team_id, user_id and event_id")
    email = str(data.get("email") or "").strip() or None
    source = "event"
    if not email:
        email, source = _lookup_email(action, workspace_id, member_id, slack_transport)
    payload = {"workspace_id": workspace_id, "slack_user_id": member_id,
               "event_id": event_id, "event_time": data.get("event_time"), "email": email}
    # Substitute one value for the entire serialized body. Literal braces and
    # other characters in Slack data must never be treated as template syntax.
    callback_event = {**event, "data": {**data, "callback_body": json.dumps(payload)}}
    result = run_http_request(
        {"method": "POST", "url": action["url"], "auth_type": "bearer",
         "auth_token": action["auth_token"], "content_type": "application/json",
         "body": "{callback_body}", "timeout_seconds": action.get("timeout_seconds", 15)},
        callback_event, steps=steps, transport=callback_transport or _callback_transport,
    )
    return {"status": result["status"], "email_source": source}
