"""Execute the shipped website member-joined workflow with mocked I/O, never live delivery."""
import json
from pathlib import Path

import pytest

from src.dapier.api.designer_store import parse_workflow
from plugins.slack.runners.member_join import run_slack_member_join_callback
from src.dapier.connectors.webhook import HttpError
from src.dapier.engine import logic_pkg as logic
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
    }, "slack-onboarding")
    return {"id": "slack:stable-delivery", "connector": "slack",
            "event": "workspace.member_joined", "data": data}


@pytest.fixture(autouse=True)
def no_backoff_sleep(monkeypatch):
    """The callback step's autoretry sleeps between tries; skip the waits."""
    from src.dapier.engine.logic_pkg import execution
    monkeypatch.setattr(execution.time, "sleep", lambda seconds: None)
    monkeypatch.setattr("plugins.slack.runners.member_join._token_for", lambda action: "fixture-slack-token")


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
    different_connection = event()
    different_connection["data"]["connection_id"] = "slack"
    assert not matches(flow, different_connection)


def delivery_runner(callback, slack=None, values=storage):
    def run(action, delivery, workflow_id, steps=None):
        if action["type"] == "storage_get":
            return values(action)
        assert action["type"] == "slack_member_join_callback"
        assert action["connection_id"] == "slack-onboarding"
        return run_slack_member_join_callback(
            action, delivery, steps=steps, slack_transport=slack, callback_transport=callback,
        )
    return run


def test_posts_event_email_to_the_storage_configured_url_without_slack_lookup():
    flow = workflow()
    requests = []
    results = []

    def callback(method, url, **kwargs):
        requests.append((method, url, kwargs))
        return 202, b'{"accepted":true}'

    def unused_slack(*args, **kwargs):
        pytest.fail("the signed event already contains email")

    logic.run_chain(flow["id"], flow["actions"], event(profile={"email": 'person{token}@example.test'}),
                    delivery_runner(callback, slack=unused_slack),
                    after_action=lambda *args, **kwargs: results.append(kwargs["output"]))
    method, url, request = requests[0]
    assert (method, url) == ("POST", URL)
    assert request["headers"]["authorization"] == "Bearer fixture-only-token"
    assert request["headers"]["content-type"] == "application/json"
    assert json.loads(request["body"]) == {
        "workspace_id": "T01ATQK62F8", "slack_user_id": "U0NEW",
        "event_id": "Ev0JOIN", "event_time": 1758900300,
        "email": 'person{token}@example.test'}
    assert results[-1]["email_source"] == "event"


def slack_reply(user):
    return json.dumps({"ok": True, "user": user}).encode()


def test_fetches_exact_slack_member_email_without_persisting_the_profile():
    flow = workflow()
    body = []
    results = []
    member = {"id": "U0NEW", "team_id": "T01ATQK62F8", "is_bot": False, "deleted": False,
              "profile": {"email": "joiner@example.test", "real_name": "Private Name"}}

    def slack(method, url, **kwargs):
        assert (method, url) == ("GET", "https://slack.com/api/users.info?user=U0NEW")
        assert kwargs["headers"]["authorization"] == "Bearer fixture-slack-token"
        assert kwargs["timeout"] == 5
        return 200, slack_reply(member)

    def callback(method, url, **kwargs):
        body.append(json.loads(kwargs["body"]))
        return 201, b'{"echo":"joiner@example.test","classification":"approved"}'

    logic.run_chain(flow["id"], flow["actions"], event(profile={}), delivery_runner(callback, slack),
                    after_action=lambda *args, **kwargs: results.append(kwargs["output"]))
    assert body[0]["email"] == "joiner@example.test"
    assert results[-1]["email_source"] == "lookup"
    assert results[-1]["status"] == 201
    assert "joiner@example.test" not in repr(results[-1])
    assert "Private Name" not in repr(results[-1])


@pytest.mark.parametrize("lookup_response,source", [
    ((200, b'{"ok":false,"error":"missing_scope"}'), "lookup_failed"),
    ((200, b'{"ok":true,"user":{"id":"U0WRONG","team_id":"T01ATQK62F8","profile":{"email":"x@example.test"}}}'), "unavailable"),
    ((200, b'{"ok":true,"user":{"id":"U0NEW","team_id":"T0WRONG","profile":{"email":"x@example.test"}}}'), "unavailable"),
    ((200, b'{"ok":true,"user":{"id":"U0NEW","team_id":"T01ATQK62F8","deleted":true,"profile":{"email":"x@example.test"}}}'), "unavailable"),
    ((200, b'{"ok":true,"user":{"id":"U0NEW","team_id":"T01ATQK62F8","profile":{}}}'), "unavailable"),
    (None, "lookup_failed"),
])
def test_unusable_lookup_still_delivers_the_join_for_review(lookup_response, source):
    flow = workflow()
    body = []
    results = []

    def slack(method, url, **kwargs):
        if lookup_response is None:
            raise TimeoutError
        return lookup_response

    def callback(method, url, **kwargs):
        body.append(json.loads(kwargs["body"]))
        return 201, b'{"classification":"review"}'

    logic.run_chain(flow["id"], flow["actions"], event(profile={}), delivery_runner(callback, slack),
                    after_action=lambda *args, **kwargs: results.append(kwargs["output"]))
    assert body[0]["email"] is None
    assert results[-1]["email_source"] == source


def test_retries_a_transient_slack_lookup_before_recording_missing_email():
    flow = workflow()
    calls = []
    member = {"id": "U0NEW", "team_id": "T01ATQK62F8", "profile": {"email": "joiner@example.test"}}

    def slack(method, url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise TimeoutError
        return 200, slack_reply(member)

    def callback(method, url, **kwargs):
        assert json.loads(kwargs["body"])["email"] == "joiner@example.test"
        return 201, b"{}"

    logic.run_chain(flow["id"], flow["actions"], event(profile={}), delivery_runner(callback, slack))
    assert len(calls) == 2


def test_missing_storage_fails_before_network():
    flow = workflow()

    def unused(*args, **kwargs):
        pytest.fail("missing callback configuration must fail before network")

    with pytest.raises(ValueError, match="non-empty url"):
        logic.run_chain(flow["id"], flow["actions"], event(profile={}),
                        delivery_runner(unused, slack=unused, values=lambda action: {"value": ""}))


@pytest.mark.parametrize("event_change", [
    {"connector": "webhook"},
    {"event": "member.joined"},
    {"data": {"connection_id": "slack"}},
    {"data": {"type": "member_joined_channel"}},
    {"data": {"is_bot": True}},
    {"data": {"deleted": True}},
])
def test_untrusted_event_cannot_trigger_a_slack_lookup_or_callback(event_change):
    flow = workflow()
    delivery = event(profile={})
    if "data" in event_change:
        delivery["data"].update(event_change["data"])
    else:
        delivery.update(event_change)

    def unused(*args, **kwargs):
        pytest.fail("untrusted event must fail before network")

    with pytest.raises(ValueError, match="active human workspace join"):
        logic.run_chain(flow["id"], flow["actions"], delivery, delivery_runner(unused, slack=unused))


def test_website_error_fails_the_step_for_retry():
    flow = workflow()
    calls = []

    def callback(*args, **kwargs):
        calls.append(args[1])
        return 503, b"{}"

    with pytest.raises(HttpError, match="HTTP 503"):
        logic.run_chain(flow["id"], flow["actions"], event(), delivery_runner(callback))
    assert calls == [URL] * 4  # one try + three autoretries
    assert workflow()["retry"] == {"attempts": 4, "backoff_seconds": 60}
    assert workflow()["actions"][-1]["autoretry"]["attempts"] == 3
    assert workflow()["actions"][1]["secret"] is True
