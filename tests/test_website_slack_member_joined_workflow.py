"""Execute the shipped website member-joined workflow with mocked I/O, never live delivery."""
import json
from pathlib import Path

import pytest

from src.dapier.api.designer_store import parse_workflow
from src.dapier.connectors.webhook import HttpError, run_http_request
from src.dapier.engine import logic_pkg as logic
from src.dapier.engine.actions.code import run_code
from src.dapier.engine.matching import matches
from src.dapier.triggers.intake import slack_events

ROOT = Path(__file__).resolve().parents[1]
URL = "https://website.example.test/api/slack/member-joined"


def workflow():
    return parse_workflow((ROOT / "workflows/website-slack-member-joined.yaml").read_text())


def event(**user):
    """A workspace.member_joined envelope shaped exactly like the intake's."""
    data = slack_events.event_data({
        "team_id": "T01ATQK62F8", "event_id": "Ev0JOIN", "event_time": 1758900300,
        "event": {"type": "team_join", "event_ts": "1758900300.000700",
                  "user": {"id": "U0NEW", "team_id": "T01ATQK62F8", "is_bot": False,
                           "deleted": False,
                           "profile": {"email": 'dev+"joiner"@dtcdev.click'}, **user}},
    }, "slack")
    return {"id": "slack:stable-delivery", "connector": "slack",
            "event": "workspace.member_joined", "data": data}


@pytest.fixture(autouse=True)
def no_backoff_sleep(monkeypatch):
    """The callback step's autoretry sleeps between tries; skip the waits."""
    from src.dapier.engine.logic_pkg import execution
    monkeypatch.setattr(execution.time, "sleep", lambda seconds: None)


def storage(action):
    return {"value": {"website-url": URL,
                      "website-authorization": "fixture-only-token"}[action["id"]]}


def test_trigger_matches_only_human_workspace_joins_in_the_dtc_workspace():
    flow = workflow()
    assert matches(flow, event())
    assert not matches(flow, event(is_bot=True))
    assert not matches(flow, event(deleted=True))
    other = event()
    other["data"]["team_id"] = "T0OTHER"
    assert not matches(flow, other)
    channel_join = {**event(), "event": "member.joined"}
    assert not matches(flow, channel_join)


def test_posts_the_member_to_the_storage_configured_url_with_bearer_token():
    flow = workflow()
    requests = []

    def transport(method, url, **kwargs):
        requests.append((method, url, kwargs))
        return 202, b'{"accepted":true}'

    def runner(action, delivery, workflow_id, steps=None):
        if action["type"] == "storage_get":
            return storage(action)
        if action["type"] == "code":
            return run_code(action, delivery, steps=steps)
        if action["type"] == "http_request":
            return run_http_request(action, delivery, steps=steps, transport=transport)
        pytest.fail(f"unexpected action {action['type']}")

    logic.run_chain(flow["id"], flow["actions"], event(), runner)
    method, url, request = requests[0]
    assert (method, url) == ("POST", URL)
    assert request["headers"]["authorization"] == "Bearer fixture-only-token"
    assert request["headers"]["content-type"] == "application/json"
    assert json.loads(request["body"]) == {
        "workspace_id": "T01ATQK62F8", "slack_user_id": "U0NEW",
        "event_id": "Ev0JOIN", "event_time": 1758900300,
        "email": 'dev+"joiner"@dtcdev.click'}


def test_missing_email_posts_null_and_missing_storage_fails_before_network():
    flow = workflow()
    bodies = []

    def runner(action, delivery, workflow_id, steps=None, values=None):
        if action["type"] == "storage_get":
            return values(action) if values else storage(action)
        if action["type"] == "code":
            return run_code(action, delivery, steps=steps)
        return run_http_request(action, delivery, steps=steps,
                                transport=lambda *a, **k: bodies.append(k["body"]) or (200, b"{}"))

    logic.run_chain(flow["id"], flow["actions"], event(profile={}), runner)
    assert json.loads(bodies[0])["email"] is None

    def unset(action):
        return {"value": ""}

    with pytest.raises(ValueError, match="non-empty url"):
        logic.run_chain(flow["id"], flow["actions"], event(),
                        lambda *a, **k: runner(*a, **k, values=unset))
    assert len(bodies) == 1


def test_website_error_fails_the_step_for_retry():
    flow = workflow()

    def runner(action, delivery, workflow_id, steps=None):
        if action["type"] == "storage_get":
            return storage(action)
        if action["type"] == "code":
            return run_code(action, delivery, steps=steps)
        return run_http_request(action, delivery, steps=steps,
                                transport=lambda *a, **k: (503, b"{}"))

    calls = []

    def counted(*args, **kwargs):
        calls.append(args[0]["id"])
        return runner(*args, **kwargs)

    with pytest.raises(HttpError, match="HTTP 503"):
        logic.run_chain(flow["id"], flow["actions"], event(), counted)
    assert calls.count("website-callback") == 4  # one try + three autoretries
    assert workflow()["retry"] == {"attempts": 4, "backoff_seconds": 60}
    assert workflow()["actions"][-1]["autoretry"]["attempts"] == 3
    assert workflow()["actions"][1]["secret"] is True
