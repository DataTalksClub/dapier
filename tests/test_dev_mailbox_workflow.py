"""Tests verifying per-bot mailbox workflows and dev dual delivery.

Acceptance criteria (dev / tofu / orin / freelancer):
- mail to <bot>@dtcdev.click triggers <bot>-mailbox workflow, enabled
- <bot>-mailbox does NOT run an agent step, sends no email, and has no
  auto-reply (loop-safe: only storage_get / code / http_request / condition)
- <bot>-mailbox POSTs email details (from, to, subject, snippet, text, date,
  message_id, attachments metadata) to its Grok bot webhook as JSON, unless
  Hub's GrokBot usage export reports below_threshold on fresh evidence, in
  which case the role's sticky Hub session is notified instead (see
  test_grok_quota_fallback.py)
- Webhook URL and Bearer token are fetched dynamically from this workflow's
  storage (keys webhook_url / webhook_token, never hardcoded in YAML);
  missing keys fail fast with a clear error (no POST to an empty URL)
- Bearer token is accepted with or without a leading "Bearer " prefix
"""
from io import BytesIO
import json
from pathlib import Path
from unittest.mock import patch
import pytest
import yaml

from src.dapier.api.designer_store.validation import parse_workflow
from src.dapier.connectors.webhook import run_http_request
from src.dapier.engine.actions.code import run_code
from src.dapier.engine import matching

MAILBOXES = (
    ("dev-mailbox", "dev", "dev@dtcdev.click"),
    ("tofu-mailbox", "tofu", "tofu@dtcdev.click"),
    ("orin-mailbox", "orin", "orin@dtcdev.click"),
    ("freelancer-mailbox", "freelancer", "freelancer@dtcdev.click"),
)


def _load(workflow_id):
    wf_path = Path(__file__).parent.parent / f"workflows/{workflow_id}.yaml"
    return wf_path, yaml.safe_load(wf_path.read_text())


def _iter_steps(wf):
    """Top-level steps plus every step nested in condition/paths branches."""
    def walk(steps):
        for step in steps or []:
            yield step
            for branch in ("then", "else", "default"):
                yield from walk(step.get(branch))
            for path in step.get("paths") or []:
                yield from walk(path.get("actions"))
            for case in step.get("cases") or []:
                yield from walk(case.get("actions"))
    yield from walk(wf.get("actions"))


@pytest.mark.parametrize("workflow_id,route,address", MAILBOXES)
def test_bot_mailbox_definition(workflow_id, route, address):
    wf_path = Path(__file__).parent.parent / f"workflows/{workflow_id}.yaml"
    raw_yaml = wf_path.read_text()
    wf = parse_workflow(raw_yaml)

    assert wf["id"] == workflow_id
    assert wf["enabled"] is True

    triggers = wf.get("triggers", [])
    email_trigger = next((t for t in triggers if t.get("connector") == "email"), None)
    assert email_trigger is not None, f"{workflow_id} must have an email trigger"
    assert email_trigger["event"] == "message.received"
    assert email_trigger["filters"]["route"]["equals"] == route

    hook_trigger = next((t for t in triggers if t.get("connector") == "webhook"), None)
    assert hook_trigger is not None, f"{workflow_id} must keep its webhook trigger"
    assert hook_trigger["filters"]["hook"]["equals"] == route

    actions = wf.get("actions", [])
    action_types = [a.get("type") for a in actions]
    # Loop-safe: no agent, no email send, no auto-reply.
    assert "agent" not in action_types, f"{workflow_id} must not run an agent step"
    assert all("hub intake" not in str(a).lower() for a in actions)
    assert not any(str(t).startswith("email") and t != "email_content"
                   for t in action_types), f"{workflow_id} must not send email"
    assert "storage_get" in action_types
    assert "code" in action_types

    steps = list(_iter_steps(wf))
    http_actions = [a for a in steps if a.get("type") == "http_request"]
    assert http_actions, f"{workflow_id} must deliver over http_request"

    storage_keys = sorted(a.get("key") for a in actions if a.get("type") == "storage_get")
    if workflow_id == "dev-mailbox":
        expected_storage_keys = [
            "oncall_webhook_token", "oncall_webhook_url", "wake_state",
            "hub_api_token", "hub_messages_url", "hub_recipient",
            "hub_refresh_token", "hub_refresh_url",
        ]
        assert storage_keys == sorted(expected_storage_keys)
        assert next(a for a in actions if a.get("key") == "oncall_webhook_url")["secret"] is True
        assert next(a for a in actions if a.get("key") == "oncall_webhook_token")["secret"] is True
        assert next(a for a in actions if a.get("key") == "hub_api_token")["secret"] is True
        assert "secret" not in next(a for a in actions if a.get("key") == "hub_recipient")
        assert all(a.get("id") not in ("wake-webhook", "post-webhook") for a in steps)
    else:
        expected_storage_keys = [
            "webhook_token", "webhook_url",
            # GrokBot <1% quota fallback (Hub export + sticky-session notify).
            "hub_api_token", "hub_messages_url", "hub_recipient", "hub_usage_url",
            # Hub bearer rotation (access tokens expire hourly).
            "hub_refresh_token", "hub_refresh_url",
        ]
        assert storage_keys == sorted(expected_storage_keys)
        assert next(a for a in actions if a.get("key") == "webhook_url")["secret"] is True
        assert next(a for a in actions if a.get("key") == "hub_api_token")["secret"] is True
        assert "secret" not in next(a for a in actions if a.get("key") == "hub_recipient")
        webhook_action = next(a for a in http_actions if a.get("id") == "post-webhook")
        assert webhook_action["method"] == "POST"
        assert webhook_action["auth_type"] == "bearer"

    # Ensure no secrets or tokens are committed in the YAML
    assert "crsr_" not in raw_yaml
    assert "https://api2.cursor.sh" not in raw_yaml

    # The fail-fast guard must name this workflow's required storage keys.
    code_action = next(a for a in actions if a.get("type") == "code")
    assert workflow_id in code_action["code"]
    if workflow_id == "dev-mailbox":
        assert "oncall_webhook_url" in code_action["code"]
        assert "oncall_webhook_token" in code_action["code"]
    else:
        assert "webhook_url" in code_action["code"]
        assert "webhook_token" in code_action["code"]


def test_dev_mailbox_definition():
    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    raw_yaml = wf_path.read_text()
    wf = parse_workflow(raw_yaml)

    assert wf["id"] == "dev-mailbox"
    assert wf["enabled"] is True

    # Triggers verify email on route 'dev'
    triggers = wf.get("triggers", [])
    email_trigger = next((t for t in triggers if t.get("connector") == "email"), None)
    assert email_trigger is not None, "dev-mailbox must have an email trigger"
    assert email_trigger["event"] == "message.received"
    assert email_trigger["filters"]["route"]["equals"] == "dev"

    # Actions verify: NO agent step exists, NO retired wake-webhook/post-webhook
    actions = wf.get("actions", [])
    action_types = [a.get("type") for a in actions]
    assert "agent" not in action_types, "dev-mailbox must not run an agent step"
    assert all("hub intake" not in str(a).lower() for a in actions)

    # Actions must include storage_get, code format, and http_request
    assert "storage_get" in action_types
    assert "code" in action_types
    steps = list(_iter_steps(wf))
    assert [a["id"] for a in steps if a.get("type") == "http_request"] == [
        "post-oncall-ingest", "notify-hub-session",
        "refresh-hub-token", "retry-notify-hub-session",
    ]
    assert next(a for a in steps if a.get("id") == "post-oncall-ingest")["on_error"] == "continue"
    assert next(a for a in steps if a.get("id") == "notify-hub-session")["on_fail"] == "continue"
    assert next(a for a in steps if a.get("id") == "retry-notify-hub-session")["on_fail"] == "continue"
    oncall_action = next(a for a in steps if a.get("id") == "post-oncall-ingest")
    assert oncall_action["url"] == "{steps.get-oncall-url.output.value}"
    assert oncall_action["headers"]["X-Delivery-Id"] == "{steps.oncall-delivery-id.output.result}"
    assert oncall_action["auth_type"] == "bearer"
    verify_action = next(a for a in wf["actions"] if a.get("id") == "verify-delivery")
    assert verify_action["type"] == "code"

    # The classifier sits between payload formatting and delivery; the
    # retired Grok Bot wake-webhook leg is removed and wake events route
    # directly to the Developer Hub session (agent:dev).
    step_ids = [a["id"] for a in steps]
    assert "classify-email" in step_ids
    assert "wake-webhook" not in step_ids
    assert "post-webhook" not in step_ids
    assert step_ids.index("format-email") < step_ids.index("classify-email") \
        < step_ids.index("post-oncall-ingest")
    classify = next(a for a in steps if a.get("id") == "classify-email")
    assert "[principal-ping]" in classify["code"]
    route_action = next(a for a in wf["actions"] if a.get("id") == "route")
    assert route_action["when"] == {
        "steps.decide-grok-route.output.result.route": {"equals": "hub_session"}}
    assert [a.get("id") for a in route_action["then"]] == ["notify-hub-session"]
    assert route_action.get("else") == []

    # Ensure no secrets or tokens are committed in the YAML
    assert "crsr_" not in raw_yaml
    assert "https://api2.cursor.sh" not in raw_yaml


@pytest.mark.parametrize("workflow_id,route,address", MAILBOXES)
def test_bot_mailbox_email_matching(workflow_id, route, address):
    _, wf = _load(workflow_id)
    event = {
        "connector": "email",
        "event": "message.received",
        "source": route,
        "data": {
            "route": route,
            "route_address": address,
            "sender": {"header": "Alexey Grigorev <alexey.s.grigoriev@gmail.com>",
                       "addresses": ["alexey.s.grigoriev@gmail.com"]},
            "recipients": {"to": address, "addresses": [address]},
            "subject": f"Ping {route} bot",
            "message_id": f"<{route}-ping-1@example.com>",
            "body": {"text": "Hello bot"},
        },
    }
    assert matching.matches(wf, event) is True


def test_dev_mailbox_email_matching():
    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    wf = yaml.safe_load(wf_path.read_text())

    event = {
        "connector": "email",
        "event": "message.received",
        "source": "dev",
        "data": {
            "route": "dev",
            "route_address": "dev@dtcdev.click",
            "sender": {"header": "Alexey Grigorev <alexey.s.grigoriev@gmail.com>",
                       "addresses": ["alexey.s.grigoriev@gmail.com"]},
            "recipients": {"to": "dev@dtcdev.click", "addresses": ["dev@dtcdev.click"]},
            "subject": "Ping Developer Bot",
            "message_id": "<dev-ping-1@example.com>",
            "body": {"text": "Hello bot"},
        }
    }
    assert matching.matches(wf, event) is True


@pytest.mark.parametrize("workflow_id,route,address", MAILBOXES)
def test_bot_mailbox_payload_shape(workflow_id, route, address):
    _, wf = _load(workflow_id)
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")
    long_text = "lorem ipsum dolor sit amet " * 30
    event = {
        "connector": "email",
        "data": {
            "from": "alexey@datatalks.club",
            "to": address,
            "subject": f"Hello {route}",
            "date": "2026-10-20T01:15:00+00:00",
            "message_id": f"<{route}-99@mail.test>",
            "body": {"text": long_text},
            "attachments": [
                {"filename": "a.txt", "content_type": "text/plain",
                 "size": 3, "checksum": "abc"},
            ],
        },
    }
    result = run_code(code_action, event)["result"]
    assert result["from"] == "alexey@datatalks.club"
    assert result["to"] == address
    assert result["subject"] == f"Hello {route}"
    assert result["date"] == "2026-10-20T01:15:00+00:00"
    assert result["message_id"] == f"<{route}-99@mail.test>"
    assert result["message-id"] == f"<{route}-99@mail.test>"
    assert result["text"] == long_text
    assert result["text_body"] == long_text
    assert result["snippet"] == " ".join(long_text.split())[:200]
    assert len(result["snippet"]) <= 200
    assert len(result["attachments"]) == 1
    assert result["attachments"][0]["filename"] == "a.txt"
    if workflow_id == "freelancer-mailbox":
        assert result["body"] == long_text
        assert result["thread_link"] == ""


def test_freelancer_mailbox_extracts_platform_thread_link():
    _, wf = _load("freelancer-mailbox")
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")
    body = (
        "New Upwork offer: review the thread at "
        "https://www.upwork.com/ab/messages/rooms/room_123 "
        "and reply when you can."
    )
    event = {
        "connector": "email",
        "data": {
            "from": "notifications@upwork.com",
            "to": "freelancer@dtcdev.click",
            "subject": "[TEST] Upwork offer",
            "body": {"text": body},
        },
    }
    result = run_code(code_action, event)["result"]
    assert result["body"] == body
    assert result["text"] == body
    assert result["thread_link"] == "https://www.upwork.com/ab/messages/rooms/room_123"


def test_freelancer_mailbox_has_scoped_gmail_poll_trigger():
    _, wf = _load("freelancer-mailbox")
    gmail = next((tr for tr in wf["triggers"] if tr.get("connector") == "gmail"), None)
    assert gmail is not None
    assert gmail["event"] == "message.received"
    assert gmail["filters"]["poll"]["equals"] == "freelancer-gmail"
    # Must not accept every gmail poll: bound_workflows treats a missing
    # poll filter as "all polls of this connector".
    assert list(gmail["filters"]) == ["poll"]
    types = [a.get("type") for a in _iter_steps(wf)]
    assert "gmail_send" not in types
    assert not any(t.startswith("gmail_") and t != "gmail_send" for t in types if t)


def test_freelancer_mailbox_matches_gmail_poll_event():
    _, wf = _load("freelancer-mailbox")
    event = {
        "connector": "gmail",
        "event": "message.received",
        "source": "freelancer-gmail",
        "data": {
            "poll": "freelancer-gmail",
            "id": "msg-abc",
            "item_id": "msg-abc",
            "from": "notifications@upwork.com",
            "to": "alexey.s.grigoriev@gmail.com",
            "subject": "You have a new offer",
            "text": "See https://www.upwork.com/ab/messages/rooms/room_9",
            "snippet": "See https://www.upwork.com/ab/messages/rooms/room_9",
        },
    }
    assert matching.matches(wf, event) is True
    other = dict(event, data={**event["data"], "poll": "some-other-gmail-poll"})
    assert matching.matches(wf, other) is False


def test_freelancer_mailbox_formats_gmail_poll_payload():
    _, wf = _load("freelancer-mailbox")
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")
    text = "New offer: https://www.fiverr.com/inbox/thread/42 please review."
    event = {
        "connector": "gmail",
        "data": {
            "id": "18f00gmailid",
            "thread_id": "18f00thread",
            "from": "Fiverr <noreply@fiverr.com>",
            "to": "alexey.s.grigoriev@gmail.com",
            "subject": "You have a new message",
            "date": "Sun, 29 Nov 2026 11:00:00 +0100",
            "snippet": "New offer: https://www.fiverr.com/inbox/thread/42",
            "text": text,
            "poll": "freelancer-gmail",
        },
    }
    result = run_code(code_action, event)["result"]
    assert result["from"] == "Fiverr <noreply@fiverr.com>"
    assert result["to"] == "alexey.s.grigoriev@gmail.com"
    assert result["subject"] == "You have a new message"
    assert result["message_id"] == "18f00gmailid"
    assert result["text"] == text
    assert result["body"] == text
    assert result["thread_link"] == "https://www.fiverr.com/inbox/thread/42"
    assert result["snippet"] == " ".join(text.split())[:200]


def test_freelancer_gmail_poll_definition():
    import json
    from src.dapier.triggers import poll_triggers, poll_sources
    body = json.loads((Path(__file__).parent.parent / "polls/freelancer-gmail.json").read_text())
    assert body["name"] == "freelancer-gmail"
    assert body["source"] == "gmail.messages"
    assert body["connection_id"] == "google-calendar"
    assert body["expression"] == "rate(1 minute)"
    assert "upwork.com" in body["query"]
    assert "fiverr.com" in body["query"]
    assert "contra.com" in body["query"]
    assert "malt.com" in body["query"]
    assert "malt.de" in body["query"]
    assert "freelancer.com" in body["query"]
    assert "actions" not in body
    item = poll_triggers.build_item(body, "op@example.test")
    assert item["poll_id"] == "freelancer-gmail"
    assert item["source"] == "gmail.messages"
    spec = poll_sources.resolve(item["source"])
    assert (spec.connector, spec.event) == ("gmail", "message.received")


def test_dev_mailbox_code_action_payload_formatting():
    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    wf = yaml.safe_load(wf_path.read_text())
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")

    event = {
        "connector": "email",
        "data": {
            "from": "alexey.s.grigoriev@gmail.com",
            "to": "dev@dtcdev.click",
            "subject": "Deploy Update",
            "date": "2026-10-20T01:15:00+00:00",
            "message_id": "<deploy-msg-99@mail.test>",
            "body": {
                "text": "Please review the latest build.",
                "html": "<p>Please review the latest build.</p>"
            },
            "attachments": [
                {
                    "filename": "build-log.txt",
                    "content_type": "text/plain",
                    "size": 4096,
                    "checksum": "abc123def456"
                }
            ]
        }
    }

    result = run_code(code_action, event)["result"]
    assert result["from"] == "alexey.s.grigoriev@gmail.com"
    assert result["to"] == "dev@dtcdev.click"
    assert result["subject"] == "Deploy Update"
    assert result["snippet"] == "Please review the latest build."
    assert result["date"] == "2026-10-20T01:15:00+00:00"
    assert result["message_id"] == "<deploy-msg-99@mail.test>"
    assert result["message-id"] == "<deploy-msg-99@mail.test>"
    assert result["text"] == "Please review the latest build."
    assert len(result["attachments"]) == 1
    assert result["attachments"][0]["filename"] == "build-log.txt"
    assert result["attachments"][0]["content_type"] == "text/plain"
    assert result["attachments"][0]["size"] == 4096
    assert result["attachments"][0]["checksum"] == "abc123def456"


def test_dev_mailbox_oncall_delivery_id_is_stable_and_separate_from_developer_payload():
    _, wf = _load("dev-mailbox")
    id_action = next(a for a in wf["actions"] if a.get("id") == "oncall-delivery-id")
    payload = {"message_id": "<stable-message-id@example.invalid>", "subject": "Alert"}
    steps = {"format-email": {"status": "completed", "output": {"result": payload}}}
    first = run_code(id_action, {"connector": "email", "data": {}}, steps=steps)["result"]
    second = run_code(id_action, {"connector": "email", "data": {}}, steps=steps)["result"]
    assert len(first) == 64
    assert first == second
    assert "delivery_id" not in payload


def test_dev_mailbox_code_action_with_s3_body_pointer():
    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    wf = yaml.safe_load(wf_path.read_text())
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")

    event = {
        "connector": "email",
        "data": {
            "sender": {"header": "Alexey <alexey@datatalks.club>", "addresses": ["alexey@datatalks.club"]},
            "recipients": {"to": "dev@dtcdev.click", "addresses": ["dev@dtcdev.click"]},
            "subject": "SES S3 Pointer Test",
            "date": "2026-10-20T02:00:00Z",
            "message_id": "<s3-msg-1@test>",
            "body": {
                "text": {
                    "content_type": "text/plain",
                    "s3": {"bucket": "inbound-mail", "key": "processed/body.plain"},
                    "size": 32
                }
            },
            "attachments": []
        }
    }

    with patch("boto3.client") as mock_client:
        mock_client.return_value.get_object.return_value = {
            "Body": BytesIO(b"Materialized text content from S3")
        }
        result = run_code(code_action, event)["result"]

    assert result["from"] == "Alexey <alexey@datatalks.club>"
    assert result["to"] == "dev@dtcdev.click"
    assert result["text"] == "Materialized text content from S3"


@pytest.mark.parametrize("workflow_id", ["tofu-mailbox", "orin-mailbox", "freelancer-mailbox"])
def test_bot_mailbox_http_request_delivery(workflow_id):
    _, wf = _load(workflow_id)
    http_action = next(a for a in _iter_steps(wf) if a.get("id") == "post-webhook")

    event = {"connector": "email", "data": {}}
    payload = {
        "from": "alexey@datatalks.club",
        "to": f"{workflow_id.split('-')[0]}@dtcdev.click",
        "subject": "Webhook test",
        "snippet": "Hello webhook",
        "date": "2026-10-20T02:00:00Z",
        "message_id": "<wh-1@test>",
        "message-id": "<wh-1@test>",
        "text": "Hello webhook",
        "text_body": "Hello webhook",
        "attachments": [],
    }
    steps = {
        "get-url": {"status": "completed", "output": {"value": "https://example.invalid/hook"}},
        "get-token": {"status": "completed", "output": {"value": "secret-token"}},
        "format-email": {"status": "completed", "output": {"result": payload}},
    }

    captured = {}
    def mock_transport(method, url, headers=None, body=None, timeout=None):
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = body
        return 200, b'{"received": true}', {"content-type": "application/json"}

    res = run_http_request(http_action, event, steps=steps, transport=mock_transport)
    assert res["status"] == 200
    assert res["body"] == {"received": True}
    assert captured["method"] == "POST"
    assert captured["url"] == "https://example.invalid/hook"
    assert captured["headers"]["authorization"] == "Bearer secret-token"
    assert captured["headers"]["content-type"] == "application/json"
    sent_data = json.loads(captured["body"].decode("utf-8"))
    assert sent_data["snippet"] == "Hello webhook"
    assert sent_data["text"] == "Hello webhook"


def test_dev_mailbox_hub_session_wake_delivery():
    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    wf = yaml.safe_load(wf_path.read_text())
    http_action = next(a for a in _iter_steps(wf) if a.get("id") == "notify-hub-session")

    event = {"connector": "email", "data": {}}
    steps = {
        "get-hub-messages-url": {"status": "completed", "output": {"value": "https://hub.dtcdev.click/api/messages"}},
        "get-hub-api-token": {"status": "completed", "output": {"value": "hub_test_secret_token"}},
        "get-hub-recipient": {"status": "completed", "output": {"value": "agent:dev"}},
        "oncall-delivery-id": {"status": "completed", "output": {"result": "c" * 64}},
    }

    captured = {}
    def mock_transport(method, url, headers=None, body=None, timeout=None):
        captured["method"] = method
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = body
        return 200, b'{"id": "msg-1"}', {"content-type": "application/json"}

    res = run_http_request(http_action, event, steps=steps, transport=mock_transport)
    assert res["status"] == 200
    assert res["body"] == {"id": "msg-1"}
    assert captured["method"] == "POST"
    assert captured["url"] == "https://hub.dtcdev.click/api/messages"
    assert captured["headers"]["authorization"] == "Bearer hub_test_secret_token"
    assert captured["headers"]["content-type"] == "application/json"
    sent_data = json.loads(captured["body"].decode("utf-8"))
    assert sent_data == {
        "recipient": "agent:dev",
        "body": "Hey, check your emails.",
        "key": "dapier-dev-" + "c" * 64,
    }


def test_dev_mailbox_oncall_http_request_delivery():
    _, wf = _load("dev-mailbox")
    action = next(a for a in _iter_steps(wf) if a.get("id") == "post-oncall-ingest")
    event = {"connector": "email", "data": {}}
    payload = {
        "from": "alexey@datatalks.club",
        "to": "dev@dtcdev.click",
        "subject": "[TEST] oncall delivery",
        "message_id": "<oncall-1@test>",
        "text": "Test alert",
    }
    steps = {
        "get-oncall-url": {"status": "completed", "output": {"value": "https://hub.dtcdev.click/webhooks/oncall"}},
        "get-oncall-token": {"status": "completed", "output": {"value": "private-test-token"}},
        "format-email": {"status": "completed", "output": {"result": payload}},
        "dev-payload": {"status": "completed", "output": {"result": payload}},
        "oncall-delivery-id": {"status": "completed", "output": {"result": "a" * 64}},
    }
    captured = {}

    def mock_transport(method, url, headers=None, body=None, timeout=None):
        captured.update(method=method, url=url, headers=headers, body=body)
        return 202, b'{"accepted": true}', {"content-type": "application/json"}

    result = run_http_request(action, event, steps=steps, transport=mock_transport)
    assert result["status"] == 202
    assert captured["method"] == "POST"
    assert captured["url"] == "https://hub.dtcdev.click/webhooks/oncall"
    assert captured["headers"]["authorization"] == "Bearer private-test-token"
    assert captured["headers"]["X-Delivery-Id"] == "a" * 64
    sent_data = json.loads(captured["body"].decode("utf-8"))
    assert sent_data["message_id"] == "<oncall-1@test>"
    assert "delivery_id" not in sent_data


def _verify_dev(steps):
    _, wf = _load("dev-mailbox")
    verify_action = next(a for a in wf["actions"] if a.get("id") == "verify-delivery")
    return run_code(verify_action, {"connector": "email", "data": {}}, steps=steps)


def _decide_step(route, reason="principal_ping"):
    return {"status": "completed", "output": {"result": {"route": route, "reason": reason}}}


def test_dev_mailbox_delivery_verifier_requires_ingest_and_routed_leg():
    """The verifier fails the run unless oncall ingest AND the routed Hub
    session leg both completed; a classifier-driven ``none`` route needs
    only the ingest."""
    completed = {"status": "completed", "output": {}}
    failed = {"status": "failed", "output": {}}
    # Hub session route taken, notify leg failed with a transient error.
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": {"status": "skipped", "output": {},
                                          "error": "http_request returned HTTP 503"},
        "decide-grok-route": _decide_step("hub_session"),
        "post-oncall-ingest": completed,
    }
    with pytest.raises(RuntimeError, match="notify-hub-session") as exc_info:
        _verify_dev(dict(steps))
    assert "notify-hub-session" in str(exc_info.value)
    # Hub session route taken, notify leg completed, ingest failed.
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": completed,
        "decide-grok-route": _decide_step("hub_session"),
        "post-oncall-ingest": failed,
    }
    with pytest.raises(RuntimeError, match="post-oncall-ingest"):
        _verify_dev(steps)
    # No decide output recorded at all (or retired "webhook" route).
    steps = {"post-oncall-ingest": completed}
    with pytest.raises(RuntimeError, match="decide-grok-route"):
        _verify_dev(steps)
    with pytest.raises(RuntimeError, match="decide-grok-route"):
        _verify_dev({"post-oncall-ingest": completed, "decide-grok-route": _decide_step("webhook")})
    # Everything completed on the hub_session route.
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": completed,
        "decide-grok-route": _decide_step("hub_session", "principal_ping"),
        "post-oncall-ingest": completed,
    }
    result = _verify_dev(steps)["result"]
    assert result["routed_to"] == "hub_session"
    assert result["decide_reason"] == "principal_ping"
    assert result["oncall_ingest"] == "completed"
    # Routine alert: no routed leg runs, only the ingest is required.
    steps = {
        "route": completed | {"output": {"branch": "else"}},
        "decide-grok-route": _decide_step("none", "routine_oncall_only:routine_alert"),
        "post-oncall-ingest": completed,
    }
    result = _verify_dev(steps)["result"]
    assert result["routed_to"] == "none"
    # The ingest fallback (Hub session woken because ingest failed) does not
    # mask the ingest failure: the run still fails loudly.
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": completed,
        "decide-grok-route": _decide_step("hub_session", "oncall_ingest_failed_fallback"),
        "post-oncall-ingest": failed | {"error": "http_request returned HTTP 503"},
    }
    with pytest.raises(RuntimeError, match="post-oncall-ingest"):
        _verify_dev(steps)


@pytest.mark.parametrize("leg_status", ["skipped", "failed"])
@pytest.mark.parametrize("code", [401, 403])
def test_dev_mailbox_verifier_tolerates_unrefreshable_hub_auth_rejection(code, leg_status):
    """When the stored Hub device grant is expired or revoked and token
    refresh could not renew it, queue retries cannot fix the credential —
    record the rejected wake rather than failing every wake run (including
    direct [oncall-down] health pages) into a retry storm."""
    completed = {"status": "completed", "output": {}}
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": {
            "status": leg_status, "output": {},
            "error": f"http_request returned HTTP {code}"},
        "decide-grok-route": _decide_step("hub_session", "principal_ping"),
        "post-oncall-ingest": completed,
    }
    result = _verify_dev(steps)["result"]
    assert result["routed_to"] == "hub_session"
    assert result["oncall_ingest"] == "completed"
    assert result["developer_wake"] == f"rejected (http_request returned HTTP {code})"
    # Direct [oncall-down] health pages skip oncall ingest and also complete cleanly.
    page_steps = {
        **steps,
        "classify-email": {"status": "completed", "output": {
            "result": {"wake": True, "reason": "oncall_health_page", "deliver_oncall": False}}},
        "decide-grok-route": _decide_step("hub_session", "oncall_health_page"),
    }
    page_steps.pop("post-oncall-ingest")
    page_result = _verify_dev(page_steps)["result"]
    assert page_result["oncall_ingest"] == "skipped"
    assert page_result["developer_wake"] == f"rejected (http_request returned HTTP {code})"
    # The mail is not in Hub either: an ingest failure still fails the run.
    steps["post-oncall-ingest"] = {"status": "failed", "output": {},
                                   "error": "http_request returned HTTP 503"}
    with pytest.raises(RuntimeError, match="post-oncall-ingest") as exc_info:
        _verify_dev(steps)
    assert "notify-hub-session" not in str(exc_info.value)


def test_dev_mailbox_verifier_accepts_retried_hub_notify_after_token_refresh():
    completed = {"status": "completed", "output": {}}
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": {
            "status": "skipped", "output": {},
            "error": "http_request returned HTTP 401"},
        "hub-token-rotate.then.store-hub-tokens.then.retry-notify-hub-session": completed,
        "decide-grok-route": _decide_step("hub_session", "oncall_health_page"),
        "classify-email": {"status": "completed", "output": {
            "result": {"wake": True, "reason": "oncall_health_page", "deliver_oncall": False}}},
        "principal-delivery-check": {"status": "completed", "output": {
            "result": {"developer_wake": "completed", "work_handler": ""}}},
    }
    result = _verify_dev(steps)["result"]
    assert result["routed_to"] == "hub_session"
    assert result["oncall_ingest"] == "skipped"
    assert result["developer_wake"] == "completed"


@pytest.mark.parametrize("error", [
    "http_request returned HTTP 400",
    "http_request returned HTTP 404",
    "http_request returned HTTP 503",
    "http_request returned HTTP 429",
    "http_request returned HTTP 408",
    "The read operation timed out",
])
def test_dev_mailbox_verifier_keeps_transient_or_malformed_hub_notify_loud(error):
    completed = {"status": "completed", "output": {}}
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": {
            "status": "skipped", "output": {}, "error": error},
        "decide-grok-route": _decide_step("hub_session", "principal_ping"),
        "post-oncall-ingest": completed,
    }
    with pytest.raises(RuntimeError, match="notify-hub-session"):
        _verify_dev(steps)


def test_dev_mailbox_verifier_counts_oncall_409_as_already_delivered():
    """A retry whose first attempt reached Hub gets 409 delivery_id_conflict
    (same X-Delivery-Id, different body digest): the email is already in
    Hub's queue, so the run must not fail into 900s queue redeliveries."""
    completed = {"status": "completed", "output": {}}
    steps = {
        "route": completed | {"output": {"branch": "then"}},
        "route.then.notify-hub-session": completed,
        "decide-grok-route": _decide_step("hub_session"),
        "post-oncall-ingest": {"status": "failed", "output": {},
                               "error": "http_request returned HTTP 409"},
    }
    result = _verify_dev(steps)["result"]
    assert result["oncall_ingest"] == "already_delivered"
    # Any other ingest failure still fails the run.
    steps["post-oncall-ingest"] = {"status": "failed", "output": {},
                                   "error": "The read operation timed out"}
    with pytest.raises(RuntimeError, match="post-oncall-ingest"):
        _verify_dev(steps)


# --- classify-email: wake vs routine buckets ---------------------------------


def _classify(subject, text="", from_="alerts@dtcdev.click", data=None):
    _, wf = _load("dev-mailbox")
    action = next(a for a in _iter_steps(wf) if a.get("id") == "classify-email")
    payload = {"from": from_, "to": "dev@dtcdev.click", "subject": subject,
               "snippet": " ".join(str(text).split())[:200], "text": text,
               "message_id": "<classify-1@test>", "attachments": []}
    steps = {"format-email": {"status": "completed", "output": {"result": payload}}}
    return run_code(action, {"connector": "email", "data": data or {}}, steps=steps)["result"]


@pytest.mark.parametrize("address", ["alexey@datatalks.club", "alexey.s.grigoriev@gmail.com"])
def test_dev_classifier_wakes_on_principal_mail(address):
    header = f'"Grigorev, Alexey" <{address.upper()}>'
    assert _classify("Quick question", from_=header, data={
        "route": "dev", "sender": {"header": header, "addresses": [address.upper()]},
        "recipients": {"matched": ["dev@dtcdev.click"]},
        "message_id": "<CAJx1@mail.gmail.com>",
    }) == {"wake": True, "reason": "principal_mail", "principal": True}


@pytest.mark.parametrize("extra", [
    # DataTalks.Club Academy signup confirmation to a plus-addressed test inbox.
    {"recipients": {"matched": ["dev+academytest-fea404c8@dtcdev.click"]},
     "message_id": "<010201a23108d056@eu-west-1.amazonses.com>"},
    # SES-originated automation carrying Alexey's From header, even to plain dev@.
    {"recipients": {"matched": ["dev@dtcdev.click"]},
     "message_id": "<010201a230f51717@eu-west-1.amazonses.com>"},
    # Plus-addressed personal-looking mail is still not dev@ itself.
    {"recipients": {"matched": ["dev+orin@dtcdev.click"]}, "message_id": "<x@mail.gmail.com>"},
])
def test_dev_classifier_automated_or_plus_addressed_mail_is_not_principal(extra):
    data = {"route": "dev", "sender": {"addresses": ["alexey@datatalks.club"]}, **extra}
    result = _classify("Confirm Your Email to Get the Recording", data=data)
    assert result["wake"] is False and result["reason"] == "routine_alert"
    assert "principal" not in result


def test_dev_classifier_principal_mail_wins_over_routine_and_wake_markers():
    data = {"route": "dev", "sender": {"addresses": ["alexey.s.grigoriev@gmail.com"]},
            "recipients": {"matched": ["dev@dtcdev.click"]}, "message_id": "<a@mail.gmail.com>"}
    result = _classify("Fwd: Meeting assets are ready! [principal-ping]", data=data)
    assert result["reason"] == "principal_mail"
    assert result["principal"] is True


_DRILL_SENDER = {"route": "dev", "sender": {"addresses": ["no-reply@dtcdev.click"]},
                 "recipients": {"matched": ["dev@dtcdev.click"]},
                 "message_id": "<010201a2drill@eu-west-1.amazonses.com>"}
_PRINCIPAL = {"route": "dev", "sender": {"addresses": ["alexey.s.grigoriev@gmail.com"]},
              "recipients": {"matched": ["dev@dtcdev.click"]}, "message_id": "<p@mail.gmail.com>"}


@pytest.mark.parametrize("data,subject,text", [
    # The allowlisted dev-drill sender: plain canaries and legacy simulate tags.
    (_DRILL_SENDER, "[drill] fallback canary", ""),
    (_DRILL_SENDER, "[DRILL] fallback canary", ""),
    (_DRILL_SENDER, "[drill] [drill:grok-fail] fallback canary", ""),
    (_DRILL_SENDER, "[drill] [drill:route-none] alert canary", ""),
    (_DRILL_SENDER, "[DRILL] [hub-drain-down] Hub2 oncall drain unhealthy", ""),
    (_DRILL_SENDER, "[DRILL] [OUTAGE] prod down", ""),
    (_DRILL_SENDER, "[drill] [drill:grok-fail] [USER-FACING] checkout broken", ""),
    (_DRILL_SENDER, "[drill] [drill:route-none] UF_user_flow_5xx firing", ""),
    (_DRILL_SENDER, "[drill] Alarm: \"dapier-api-5xx\" -> ALARM", ""),
    # Principal mail to plain dev@ carrying a drill marker.
    (_PRINCIPAL, "[DRILL] [OUTAGE] prod down", ""),
    (_PRINCIPAL, "[drill] please ignore", ""),
    (_PRINCIPAL, "Quick question", "drill=true"),
    # Bot protocol and principal-ping mail with the marker only in the body.
    (None, "[bot-msg] [OUTAGE] relay test", "drill=true"),
    (None, "[bot-msg] hello", "[OBS DRILL] canary"),
    (None, "[principal-ping] [USER-FACING] x", 'drill="true"'),
    (None, "[hub-drain-down] Hub2 oncall drain stalled", "drill=true"),
])
def test_dev_classifier_drill_never_wakes_whoever_sends_it(data, subject, text):
    result = _classify(subject, text=text, data=data)
    assert result == {"wake": False, "reason": "drill_alert", "kind": "drill_alert"}


def test_decide_drill_alert_never_falls_back_to_developer_wake():
    failed = {"status": "failed", "output": {}, "error": "http_request returned HTTP 503"}
    drill = {"wake": False, "reason": "drill_alert", "kind": "drill_alert"}
    result = _decide(drill, failed)
    assert result["route"] == "none"
    assert result["reason"] == "oncall_ingest_failed_drill_ops_only"
    # Non-drill mail keeps the fail-safe Developer Hub session wake fallback.
    routine = _decide({"wake": False, "reason": "routine_alert"}, failed)
    assert (routine["route"], routine["reason"]) == ("hub_session", "oncall_ingest_failed_fallback")


def test_dev_classifier_drill_sender_without_a_marker_is_routine():
    result = _classify("no drill marker", data=_DRILL_SENDER)
    assert result["wake"] is False and "principal" not in result


def test_dev_classifier_wakes_developer_when_the_hub_drain_is_down():
    assert _classify("[hub-drain-down] Hub2 oncall drain stalled") == {
        "wake": True, "reason": "hub_drain_down"}


@pytest.mark.parametrize("event", ["DOWN", "ESCALATION", "RECOVERED"])
def test_oncall_health_page_bypasses_the_drain_and_wakes_developer_hub_session(event):
    data = {"route": "dev", "sender": {"addresses": ["alerts@dtcdev.click"]},
            "recipients": {"matched": ["dev@dtcdev.click"]}}
    subject = f"[oncall-down] {event} — Hetzner oncall inbox"
    classification = _classify(subject, data=data)
    assert classification == {"wake": True, "reason": "oncall_health_page", "deliver_oncall": False}
    assert _decide(classification) == {"route": "hub_session", "reason": "oncall_health_page",
                                       "recipient": "agent:dev"}
    assert _decide(classification, hub_configured=False) == {
        "route": "none", "reason": "hub_wake_not_configured", "recipient": ""}
    assert not _classify(subject, data={**data, "sender": {"addresses": ["other@example.com"]}})["wake"]
    assert not _classify(subject, text="[DRILL]", data=data)["wake"]


def _dev_payload(classification):
    _, wf = _load("dev-mailbox")
    action = next(a for a in wf["actions"] if a.get("id") == "dev-payload")
    payload = {"from": "a@b", "subject": "S", "message_id": "<m@x>", "text": "T"}
    steps = {"format-email": {"status": "completed", "output": {"result": payload}},
             "classify-email": {"status": "completed", "output": {"result": classification}}}
    return run_code(action, {"connector": "email", "data": {}}, steps=steps)["result"]


def test_dev_payload_marks_principal_mail_for_the_hetzner_work_session():
    marked = _dev_payload({"wake": True, "reason": "principal_mail", "principal": True})
    assert marked["dev_work"]["handler"] == "hetzner_session"
    assert "drill" not in marked["dev_work"]
    assert "do not do the task yourself" in marked["dev_work"]["note"]
    assert marked["subject"] == "S"
    routine = _dev_payload({"wake": False, "reason": "routine_alert"})
    assert routine == {"from": "a@b", "subject": "S", "message_id": "<m@x>", "text": "T"}


def _decide(classification, ingest=None, *, hub_configured=True):
    _, wf = _load("dev-mailbox")
    action = next(a for a in wf["actions"] if a.get("id") == "decide-grok-route")
    steps = {"classify-email": {"status": "completed", "output": {"result": classification}},
             "post-oncall-ingest": ingest or {"status": "completed", "output": {}}}
    if hub_configured:
        steps.update({
            "get-hub-messages-url": {"status": "completed", "output": {"value": "https://hub.dtcdev.click/api/messages"}},
            "get-hub-api-token": {"status": "completed", "output": {"value": "hub-token"}},
            "get-hub-recipient": {"status": "completed", "output": {"value": "agent:dev"}},
        })
    return run_code(action, {"connector": "email", "data": {}}, steps=steps)["result"]


def test_decide_drill_alert_routes_nowhere():
    result = _decide({"wake": False, "reason": "drill_alert", "kind": "drill_alert"})
    assert result["route"] == "none"
    assert _decide({"wake": True, "reason": "principal_mail", "principal": True})["route"] == "hub_session"


def _principal_check(classification, decide, extra=None):
    _, wf = _load("dev-mailbox")
    action = next(a for a in wf["actions"] if a.get("id") == "principal-delivery-check")
    steps = {"classify-email": {"status": "completed", "output": {"result": classification}},
             "decide-grok-route": _decide_step(*decide),
             "format-email": {"status": "completed", "output": {"result": {
                 "from": "Alexey <alexey@datatalks.club>", "subject": "Please fix X"}}},
             "oncall-delivery-id": {"status": "completed", "output": {"result": "a" * 64}},
             "post-oncall-ingest": {"status": "completed", "output": {}}}
    steps.update(extra or {})
    return run_code(action, {"connector": "email", "data": {}}, steps=steps)["result"]


def test_principal_mail_routed_nowhere_alerts_dev_and_alexey():
    principal = {"wake": True, "reason": "principal_mail", "principal": True}
    result = _principal_check(principal, ("none", "hub_wake_not_configured"))
    assert result["alert"] is True
    assert "[dev-mail-undelivered]" in result["subject"]
    assert "route=none" in result["text"]
    assert result["work_handler"] == "hetzner_session"
    assert result["developer_wake"] == "not_delivered"
    # Failed Hub session wake leg also alerts; the ingest failure says no session was requested.
    failed = _principal_check(principal, ("hub_session",), {
        "route.then.notify-hub-session": {"status": "skipped", "output": {}, "error": "HTTP 401"},
        "post-oncall-ingest": {"status": "failed", "output": {}, "error": "HTTP 503"}})
    assert failed["alert"] is True
    assert "NOT requested" in failed["text"]
    assert failed["work_handler"] == "none"
    delivered = _principal_check(principal, ("hub_session",), {
        "route.then.notify-hub-session": {"status": "completed", "output": {}}})
    assert delivered["alert"] is False
    assert delivered["developer_wake"] == "completed"
    # Retried wake after hourly Hub token refresh also counts as delivered.
    refreshed = _principal_check(principal, ("hub_session",), {
        "route.then.notify-hub-session": {"status": "skipped", "output": {}, "error": "HTTP 401"},
        "hub-token-rotate.then.store-hub-tokens.then.retry-notify-hub-session": {
            "status": "completed", "output": {}}})
    assert refreshed["alert"] is False
    assert refreshed["developer_wake"] == "completed"


def test_routine_mail_routed_nowhere_does_not_alert():
    result = _principal_check({"wake": False, "reason": "routine_alert"},
                              ("none", "routine_oncall_only:routine_alert"))
    assert result["alert"] is False
    assert result["work_handler"] == ""


def test_drill_alert_never_triggers_the_principal_alert():
    result = _principal_check({"wake": False, "reason": "drill_alert", "kind": "drill_alert"},
                              ("none", "routine_oncall_only:drill_alert"))
    assert result["alert"] is False
    assert result["work_handler"] == ""


def test_principal_alert_mails_dev_and_alexey_from_alerts():
    _, wf = _load("dev-mailbox")
    alert = next(a for a in wf["actions"] if a.get("id") == "principal-alert")
    assert alert["when"] == {"steps.principal-delivery-check.output.result.alert": {"equals": True}}
    send = alert["then"][0]
    assert send["type"] == "email_send"
    assert send["sender"] == "alerts@dtcdev.click"
    assert [a.strip() for a in send["to"].split(",")] == ["dev@dtcdev.click", "alexey.s.grigoriev@gmail.com"]
    ids = [a["id"] for a in wf["actions"]]
    assert ids.index("route") < ids.index("principal-delivery-check") < ids.index("principal-alert") \
        < ids.index("verify-delivery")


@pytest.mark.parametrize("data", [
    {"route": "dev", "sender": {"addresses": ["alexey@datatalks.club.example.test"]}},
    {"route": "dev", "sender": {"addresses": ["other@example.test", "alexey@datatalks.club"]}},
    {"hook": "dev", "body": {"from": "alexey@datatalks.club"}},
])
def test_dev_classifier_uses_the_single_normalized_mail_sender(data):
    assert _classify("Routine alert", from_="alexey@datatalks.club", data=data) == {
        "wake": False, "reason": "routine_alert",
    }


def test_dev_classifier_wakes_on_principal_ping():
    """[principal-ping] mail from Hub always wakes the Developer webhook."""
    result = _classify("[principal-ping] Hub could not recover intake 82ce8bb6",
                       "Intake c993dc0a exhausted its retries; check hub.dtcdev.click.")
    assert result == {"wake": True, "reason": "principal_ping"}


@pytest.mark.parametrize("subject", [
    "[bot-msg] H-0001 v1 hermes->dev ping (protocol test, no task)",
    "Re: [BOT-MSG] H-0002 v1 hermes->dev",
])
def test_dev_classifier_wakes_on_bot_msg(subject):
    """[bot-msg] mail (Hermes relay) wakes like a principal-ping."""
    assert _classify(subject, "ping", from_="hermes@dtcdev.click") == {"wake": True, "reason": "bot_msg"}


@pytest.mark.parametrize("subject,text", [
    ("[infra] prod is down: API returns 502 for all users", ""),
    ("[infra] production release follower failed",
     "the follower cannot reach production: prod down for users"),
    ("Site is down — dtcdev.click unreachable", "healthcheck returns 503"),
    ("website is down again", "status page: full outage"),
    ("[outage] checkout unavailable", "users cannot complete orders"),
    ("[user-facing] course signup broken", "prod is down for students"),
])
def test_dev_classifier_wakes_on_user_facing_outage(subject, text):
    result = _classify(subject, text)
    assert result["wake"] is True
    assert result["reason"].startswith("user_facing_outage:")


@pytest.mark.parametrize("subject,text", [
    ("[infra] production release follower failed",
     "release follower poller failed after 3 attempts: HTTP 503 from cms"),
    ("[infra] CMP release poller failed", "poller run 123 failed"),
    ("CMP workers alarm", "5 CMP workers failed their liveness probes"),
    ("[hetzner-disk-check] WARN (disk-data)", "disk-data usage at 91%"),
    ("[contabo-deadman] FAIL (svc-contabo)", "heartbeat missed for 15 minutes"),
    ("[contabo-deadman] RECOVERED (svc-contabo)", "heartbeat resumed"),
    ("[telegram-relay] heartbeat missed", "relay deadman fired"),
    ("[infra] GitHub Actions failed: deploy.yml run 4210", "job test failed on main"),
    ("[digest] daily alert digest", "6 routine alerts in the last 24 hours"),
    ("[dapier] Run failed: dev-mailbox", "A dapier run failed."),
    ("[telegram-relay] heartbeat OK", "relay alive"),
    ("Confirm your email to get the materials: Slides and recording",
     "click the link to confirm"),
    ("Re: question about the course", "thanks for the details"),
])
def test_dev_classifier_keeps_routine_alerts_off_the_webhook(subject, text):
    """Routine alerts (infra/CMP workers/release follower/poller, deadman
    FAIL/RECOVERED, telegram relay heartbeat, disk WARN, GitHub Actions
    failures, digests, dapier failure notices) and ordinary mail stay in
    the routine bucket: oncall ingest only, no Developer webhook wake."""
    assert _classify(subject, text) == {"wake": False, "reason": "routine_alert"}


@pytest.mark.parametrize("workflow_id", [
    "dev-mailbox",
    "orin-mailbox",
    "tofu-mailbox",
    "freelancer-mailbox",
])
def test_mailbox_workflows_retry_failed_delivery_before_queue_redelivery(workflow_id):
    from src.dapier.engine.worker import retry_policy

    _, wf = _load(workflow_id)
    parse_workflow(yaml.safe_dump(wf))
    policy = retry_policy(wf)
    assert policy is not None
    assert policy["attempts"] >= 2
    # Each retry must re-enqueue well under the 900s visibility timeout / EventQueueAgeAlarm.
    assert policy["backoff_seconds"] < 900


@pytest.mark.parametrize("token_value", [
    "secret-token",
    "Bearer secret-token",
    "bearer secret-token",
    "  Bearer secret-token  ",
])
def test_http_request_bearer_accepts_optional_bearer_prefix(token_value):
    _, wf = _load("dev-mailbox")
    http_action = next(a for a in _iter_steps(wf) if a.get("id") == "post-oncall-ingest")
    event = {"connector": "email", "data": {}}
    steps = {
        "get-oncall-url": {"status": "completed", "output": {"value": "https://example.invalid/hook"}},
        "get-oncall-token": {"status": "completed", "output": {"value": token_value}},
        "dev-payload": {"status": "completed", "output": {"result": {"hi": 1}}},
        "oncall-delivery-id": {"status": "completed", "output": {"result": "a" * 64}},
    }
    captured = {}
    def mock_transport(method, url, headers=None, body=None, timeout=None):
        captured["headers"] = headers
        return 200, b'{}', {"content-type": "application/json"}
    run_http_request(http_action, event, steps=steps, transport=mock_transport)
    assert captured["headers"]["authorization"] == "Bearer secret-token"


@pytest.mark.parametrize("workflow_id,route,url_step,url_key,token_step,token_key", [
    ("dev-mailbox", "dev", "get-oncall-url", "oncall_webhook_url", "get-oncall-token", "oncall_webhook_token"),
    ("tofu-mailbox", "tofu", "get-url", "webhook_url", "get-token", "webhook_token"),
    ("orin-mailbox", "orin", "get-url", "webhook_url", "get-token", "webhook_token"),
    ("freelancer-mailbox", "freelancer", "get-url", "webhook_url", "get-token", "webhook_token"),
])
def test_bot_mailbox_guard_missing_storage_keys(workflow_id, route, url_step, url_key, token_step, token_key):
    """Unprovisioned primary delivery URL/token fail fast with a clear error.

    Regression test for the EventDeadLetterAlarm: with the storage keys
    never set, storage_get returns "", and without this guard the workflow
    POSTed to an empty URL — every mail failed five redeliveries
    into the DLQ. The guard names the missing keys so the failure notice
    says what to provision.
    """
    _, wf = _load(workflow_id)
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")

    event = {
        "connector": "email",
        "data": {"from": "a@example.com", "subject": "hi", "body": {"text": "hi"}},
    }
    steps = {
        url_step: {"status": "completed", "output": {"key": url_key, "value": "", "found": False}},
        token_step: {"status": "completed", "output": {"key": token_key, "value": "", "found": False}},
    }
    with pytest.raises(RuntimeError, match=f"{url_key}.*{token_key}"):
        run_code(code_action, event, steps=steps)
    # The error names this workflow so the operator knows which storage to set.
    try:
        run_code(code_action, event, steps=steps)
    except RuntimeError as exc:
        assert workflow_id in str(exc)


@pytest.mark.parametrize("workflow_id,route,url_step,url_key,token_step,token_key", [
    ("dev-mailbox", "dev", "get-oncall-url", "oncall_webhook_url", "get-oncall-token", "oncall_webhook_token"),
    ("tofu-mailbox", "tofu", "get-url", "webhook_url", "get-token", "webhook_token"),
    ("orin-mailbox", "orin", "get-url", "webhook_url", "get-token", "webhook_token"),
    ("freelancer-mailbox", "freelancer", "get-url", "webhook_url", "get-token", "webhook_token"),
])
@pytest.mark.parametrize("bad_url", ["crsr_test-not-a-real-secret", "ftp://example.invalid/hook"])
def test_bot_mailbox_guard_rejects_non_http_webhook_url(workflow_id, route, url_step, url_key, token_step, token_key, bad_url):
    """A credential key or other scheme cannot reach the webhook URL slot."""
    _, wf = _load(workflow_id)
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")

    event = {
        "connector": "email",
        "data": {"from": "a@example.com", "subject": "hi", "body": {"text": "hi"}},
    }
    steps = {
        url_step: {"status": "completed", "output": {"key": url_key, "value": bad_url, "found": True}},
        token_step: {"status": "completed", "output": {"key": token_key, "value": "test-token", "found": True}},
    }
    with pytest.raises(RuntimeError, match=f"{url_key}.*http:// or https:// URL") as exc_info:
        run_code(code_action, event, steps=steps)
    assert workflow_id in str(exc_info.value)
    assert bad_url not in str(exc_info.value)


def test_dev_mailbox_guard_missing_storage_keys():
    """Unprovisioned oncall_webhook_url/oncall_webhook_token fail fast with a clear error."""
    from src.dapier.engine.actions.code import run_code

    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    wf = yaml.safe_load(wf_path.read_text())
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")

    event = {
        "connector": "email",
        "data": {"from": "a@example.com", "subject": "hi", "body": {"text": "hi"}},
    }
    steps = {
        "get-oncall-url": {"status": "completed", "output": {"key": "oncall_webhook_url", "value": "", "found": False}},
        "get-oncall-token": {"status": "completed", "output": {"key": "oncall_webhook_token", "value": "", "found": False}},
    }
    with pytest.raises(RuntimeError, match="oncall_webhook_url.*oncall_webhook_token"):
        run_code(code_action, event, steps=steps)


def test_dev_mailbox_guard_configured_keys_pass():
    """Provisioned keys let the format step run (guard only fires when set)."""
    from src.dapier.engine.actions.code import run_code

    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    wf = yaml.safe_load(wf_path.read_text())
    code_action = next(a for a in wf["actions"] if a.get("type") == "code")

    event = {
        "connector": "email",
        "data": {"from": "a@example.com", "subject": "hi", "body": {"text": "hi"}},
    }
    steps = {
        "get-oncall-url": {"status": "completed", "output": {"key": "oncall_webhook_url", "value": "https://example.invalid/hook", "found": True}},
        "get-oncall-token": {"status": "completed", "output": {"key": "oncall_webhook_token", "value": "secret", "found": True}},
    }
    result = run_code(code_action, event, steps=steps)["result"]
    assert result["from"] == "a@example.com"
    assert result["subject"] == "hi"


def test_http_request_empty_url_fails_fast():
    """An unrendered/empty http_request URL raises a clear error, not a
    downstream urllib failure after the event is already mid-flight."""
    import pytest

    wf_path = Path(__file__).parent.parent / "workflows/dev-mailbox.yaml"
    wf = yaml.safe_load(wf_path.read_text())
    http_action = next(a for a in _iter_steps(wf) if a.get("id") == "post-oncall-ingest")

    event = {"connector": "email", "data": {}}
    steps = {
        "get-oncall-url": {"status": "completed", "output": {"value": ""}},
        "get-oncall-token": {"status": "completed", "output": {"value": ""}},
        "dev-payload": {"status": "completed", "output": {"result": {}}},
        "oncall-delivery-id": {"status": "completed", "output": {"result": "a" * 64}},
    }
    with pytest.raises(ValueError, match="non-empty url"):
        run_http_request(http_action, event, steps=steps)


@pytest.mark.parametrize("token", ["Bearer", "Bearer ", "bearer\t"])
def test_empty_bearer_header_fails_before_transport(token):
    def transport(*args, **kwargs):
        pytest.fail("empty bearer credentials must never make a request")
    with pytest.raises(ValueError, match="bearer auth needs"):
        run_http_request({"url": "https://example.invalid/hook", "auth_type": "bearer",
                          "auth_token": token}, {}, transport=transport)


def test_hermes_relay_dev_workflow_is_fixed_sender_recipient_and_forces_prefix():
    _, wf = _load("hermes-relay-dev")
    assert wf["enabled"] is True
    assert wf["trigger"]["filters"] == {"hook": {"equals": "hermes-relay-dev"}}
    assert [a["id"] for a in wf["actions"]] == ["send"]
    send = wf["actions"][0]
    assert send["type"] == "email_send"
    assert send["sender"] == "hermes@dtcdev.click"
    assert send["to"] == "dev@dtcdev.click"
    assert send["subject"].startswith("[bot-msg] ")
    assert not any(k in send for k in ("cc", "bcc", "reply_to"))
    parse_workflow(yaml.safe_dump(wf))


# --- GAP-01 / N5 / N7: drill guard, user-facing wake dedupe, hysteresis -------


def _classify_state(subject, text="", state=None, data=None, message_id="<classify-1@test>",
                    from_addr="alerts@dtcdev.click"):
    """Classify with an explicit wake_state blob; returns the full result."""
    _, wf = _load("dev-mailbox")
    action = next(a for a in _iter_steps(wf) if a.get("id") == "classify-email")
    payload = {"from": from_addr, "to": "dev@dtcdev.click", "subject": subject,
               "text": text, "message_id": message_id, "attachments": []}
    steps = {"format-email": {"status": "completed", "output": {"result": payload}},
             "get-wake-state": {"status": "completed", "output": {
                 "value": json.dumps(state) if state is not None else ""}}}
    return run_code(action, {"connector": "email", "data": data or {}}, steps=steps)["result"]


def _next_state(result):
    return json.loads(result["state"]) if result.get("state") else {}


@pytest.mark.parametrize("subject,text", [
    ("[DRILL] [OUTAGE] prod is down", ""),
    ("[OBS DRILL FIRING] UF_user_flow_5xx (drill=true)", "alert body"),
    ("[OBS DRILL] F4_no_healthy_backend", ""),
    ("[OBS FIRING] UF_site_5xx_any", 'labels: drill="true"'),
    ("[canary-drill] [USER-FACING] signup broken", ""),
    ("[contabo-deadman] FAIL (ext-website)", "DRILL=1 drill=true"),
    ("[DRILL] [hub-drain-down] Hub2 oncall drain unhealthy", ""),
])
def test_dev_classifier_drill_is_hard_excluded_even_with_outage_markers(subject, text):
    result = _classify_state(subject, text)
    assert result["wake"] is False
    assert result["kind"] == "drill_alert"
    assert result["reason"] == "drill_alert"
    assert "state" not in result  # a drill never opens an incident


@pytest.mark.parametrize("marker", [
    "[drill]", "[DRILL:grok-fail]", "[OBS DRILL]", "drill=true", 'drill="true"', "[canary-drill]",
])
@pytest.mark.parametrize("data", [None, _PRINCIPAL, _DRILL_SENDER])
def test_dev_classifier_drill_marker_beyond_wake_text_cutoff_still_never_wakes(marker, data):
    # Wake matching reads the first 4,000 body characters; the drill guard
    # reads the whole body, so a marker after a long body is still a drill.
    text = "x" * 4000 + "\n" + marker
    for subject in ("[OUTAGE] prod is down", "[bot-msg] [USER-FACING] checkout broken",
                    "[hub-drain-down] Hub2 oncall drain stalled"):
        result = _classify(subject, text=text, data=data)
        assert result == {"wake": False, "reason": "drill_alert", "kind": "drill_alert"}
        state_result = _classify_state(subject, text)
        assert state_result["wake"] is False
        assert state_result["kind"] == "drill_alert"
        assert "state" not in state_result


def test_dev_classifier_long_outage_body_without_drill_marker_still_wakes():
    result = _classify_state("[OUTAGE] prod is down", "x" * 8000)
    assert result["wake"] is True
    assert result["kind"] != "drill_alert"


@pytest.mark.parametrize("subject", [
    "[OUTAGE] prod is down",
    "[USER-FACING] signup failing",
    "[contabo-deadman] FAIL (ext-website)",
    "[contabo-deadman] FAIL (deadman)",
    "[coolify-healthcheck] FAIL (svc-cmp)",
    "[OBS FIRING] UF_user_flow_5xx (contabo-a)",
    "[OBS FIRING] UF_site_5xx_any",
    "[OBS FIRING] UF_app_5xx_any",
    "[OBS FIRING] F4_no_healthy_backend",
    "[OBS FIRING] F4_prod_service_no_healthy_backend",
    "[OBS FIRING] F4_catchall_503_burst",
    "[OBS FIRING] F4_all_backends_down",
    "[OBS FIRING] F4_5xx_rate_high",
    'ALARM: "cf-5xx-website" in EU (Ireland)',
    'ALARM: "academy-signup-5xx" in EU (Ireland)',
    'ALARM: "dataops-api-5xx" in EU (Ireland)',
    'ALARM: "dapier-api-5xx" in EU (Ireland)',
])
def test_dev_classifier_wakes_on_every_user_facing_marker(subject):
    result = _classify_state(subject)
    assert result["wake"] is True, subject
    assert result["kind"] == "outage"
    assert result["reason"].startswith("user_facing_outage:")
    assert len(_next_state(result)["wake"]) == 1


@pytest.mark.parametrize("subject,text", [
    ("[OBS WARN] A2_disk_warn (hetzner)", "disk 91%"),
    ("[contabo-deadman] FAIL (svc-contabo)", "heartbeat missed"),   # sub-threshold: infra
    ("[hetzner-disk-check] WARN (disk-data)", "usage 91%"),
    ("[OBS FIRING] F4_cpu_pressure_high", "psi 0.4"),
])
def test_dev_classifier_infra_warnings_stay_ops_only(subject, text):
    result = _classify_state(subject, text)
    assert result == {"wake": False, "reason": "routine_alert"}


def test_dev_classifier_wake_dedupe_flap_and_cooldown():
    subject = "[contabo-deadman] FAIL (ext-website)"
    first = _classify_state(subject, message_id="<m1@t>")
    assert first["wake"] is True
    state = _next_state(first)
    # Repeat of the same open incident inside 60m: suppressed, no state write.
    repeat = _classify_state(subject + " again", state=state, message_id="<m2@t>")
    assert repeat["wake"] is False
    assert repeat["kind"] == "outage_dedupe"
    assert repeat["reason"].startswith("user_facing_dedupe:")
    assert "state" not in repeat
    # A queue redelivery of the very message that opened the incident still wakes.
    assert _classify_state(subject, state=state, message_id="<m1@t>")["wake"] is True
    # A different incident (another service) wakes immediately.
    other = _classify_state("[contabo-deadman] FAIL (ext-courses)", state=state, message_id="<m3@t>")
    assert other["wake"] is True
    assert len(_next_state(other)["wake"]) == 2
    # After 60m the same incident wakes again (reminder) and re-stamps the entry.
    (key, entry), = state["wake"].items()
    old = {"wake": {key: {**entry, "at": "2026-01-01T00:00:00+00:00"}}}
    # An entry older than the 6h window is pruned; a 61m-old one re-wakes.
    from datetime import datetime, timedelta, timezone
    stale = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat(timespec="seconds")
    again = _classify_state(subject, state={"wake": {key: {**entry, "at": stale}}}, message_id="<m4@t>")
    assert again["wake"] is True
    assert _next_state(again)["wake"][key]["at"] != stale
    pruned = _classify_state(subject, state=old, message_id="<m5@t>")
    assert pruned["wake"] is True


def test_dev_classifier_recovery_wakes_only_for_an_open_incident():
    opened = _classify_state("[contabo-deadman] FAIL (ext-website)")
    state = _next_state(opened)
    recovered = _classify_state("[contabo-deadman] RECOVERED (ext-website)", state=state)
    assert recovered["wake"] is True
    assert recovered["kind"] == "outage_recovered"
    assert "wake" not in _next_state(recovered)
    # Unrelated recovery, or a recovery with nothing open, stays routine.
    assert _classify_state("[contabo-deadman] RECOVERED (ext-courses)", state=state)["wake"] is False
    assert _classify_state("[contabo-deadman] RECOVERED (ext-website)")["wake"] is False
    # A fresh failure after the recovery is a new incident and wakes again.
    assert _classify_state("[contabo-deadman] FAIL (ext-website)", state=_next_state(recovered))["wake"] is True


def test_dev_classifier_telegram_relay_deadman_hysteresis():
    from datetime import datetime, timedelta, timezone
    subject = "[dapier-alert] telegram-relay-deadman"
    state = None
    delivered = []
    for _ in range(5):
        result = _classify_state(subject, state=state)
        assert result["wake"] is False                      # infra: never wakes
        delivered.append(result.get("deliver_oncall") is not False)
        state = _next_state(result)
    # Mails 1-2 suppressed, the 3rd opens the episode, the rest are suppressed.
    assert delivered == [False, False, True, False, False]
    assert state["relay"]["open"] is True
    # Green < 5m after the last failure keeps the episode open (suppressed).
    green = _classify_state("[dapier-alert] telegram-relay-deadman RECOVERED", state=state)
    assert green["deliver_oncall"] is False
    # Green >= 5m after the last failure closes it and delivers one recovery.
    old = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(timespec="seconds")
    state["relay"]["last"] = old
    closed = _classify_state("[dapier-alert] telegram-relay-deadman RECOVERED", state=state)
    assert closed["kind"] == "relay_deadman_recovered"
    assert "deliver_oncall" not in closed
    assert "relay" not in _next_state(closed)
    # 24h reminder: an open episode older than 24h delivers one reminder.
    day = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(timespec="seconds")
    reminder = _classify_state(subject, state={"relay": {"fails": 9, "open": True, "opened": day,
                                                         "last": datetime.now(timezone.utc).isoformat(timespec="seconds")}})
    assert reminder["kind"] == "relay_deadman_reminder"
    # A stale streak (>2h gap) starts over rather than opening an episode.
    stale = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds")
    restart = _classify_state(subject, state={"relay": {"fails": 2, "open": False, "opened": "", "last": stale}})
    assert restart["deliver_oncall"] is False
    assert _next_state(restart)["relay"]["fails"] == 1


def test_telegram_relay_deadman_workflow_is_disabled_and_real_payload_matches_hysteresis():
    from datetime import datetime, timedelta, timezone
    wf_path, raw = _load("telegram-relay-deadman")
    wf = parse_workflow(wf_path.read_text())
    assert wf["id"] == "telegram-relay-deadman"
    assert wf["enabled"] is False

    down_subject = "CRITICAL: Telegram relay heartbeat missing (Grok Bot box)"
    recovered_subject = "RECOVERED: Telegram relay heartbeat is back (Grok Bot box)"
    sender = "telegram-relay-deadman@dapier.dtcdev.click"
    state = None
    delivered = []
    for i in range(4):
        result = _classify_state(
            down_subject,
            text="No heartbeat from the telegram-bridge supervisor on the Grok Bot box since 2026-12-12T18:07:16+00:00",
            state=state,
            message_id=f"<telegram-relay-deadman-down-{i}@dapier.dtcdev.click>",
            from_addr=sender,
        )
        assert result["wake"] is False
        delivered.append(result.get("deliver_oncall") is not False)
        state = _next_state(result)
    assert delivered == [False, False, True, False]
    assert state["relay"]["open"] is True

    state["relay"]["last"] = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat(timespec="seconds")
    closed = _classify_state(
        recovered_subject,
        text="The telegram-bridge supervisor heartbeat resumed.",
        state=state,
        message_id="<telegram-relay-deadman-recovered-1@dapier.dtcdev.click>",
        from_addr=sender,
    )
    assert closed["wake"] is False
    assert closed["kind"] == "relay_deadman_recovered"
    assert "deliver_oncall" not in closed
    assert "relay" not in _next_state(closed)


def test_dev_classifier_plus_addressed_flood_is_quarantined_after_three():
    data = {"route": "dev", "sender": {"addresses": ["relay@datatalks.club"]},
            "recipients": {"matched": ["dev+relay131k-abc123@dtcdev.click"]},
            "message_id": "<x@mail.example>"}
    state = None
    outcomes = []
    for i in range(6):
        result = _classify_state("relay test", state=state, data=data)
        assert result["wake"] is False
        outcomes.append(result.get("deliver_oncall") is not False)
        state = _next_state(result)
    assert outcomes == [True, True, True, False, False, False]
    # Another sender or another tag family has its own budget.
    other = {**data, "sender": {"addresses": ["someone@example.test"]}}
    assert _classify_state("relay test", state=state, data=other).get("deliver_oncall") is not False
    # SES-automated academy test inboxes are not metered.
    ses = {**data, "recipients": {"matched": ["dev+academytest-1@dtcdev.click"]},
           "message_id": "<a@eu-west-1.amazonses.com>"}
    assert "state" not in _classify_state("Confirm", state=None, data=ses)


def test_dev_mailbox_gates_oncall_ingest_and_saves_wake_state():
    _, wf = _load("dev-mailbox")
    ids = [a["id"] for a in wf["actions"]]
    assert ids.index("get-wake-state") < ids.index("classify-email") < ids.index("save-wake-state") \
        < ids.index("oncall-ingest-gate")
    save = next(a for a in wf["actions"] if a["id"] == "save-wake-state")
    assert save["when"] == {"steps.classify-email.output.result.state_changed": {"equals": True}}
    assert save["then"][0]["key"] == "wake_state"
    gate = next(a for a in wf["actions"] if a["id"] == "oncall-ingest-gate")
    assert gate["when"] == {"steps.classify-email.output.result.deliver_oncall": {"equals": False}}
    assert gate["then"] == []
    assert [a["id"] for a in gate["else"]] == ["post-oncall-ingest"]


def test_dev_mailbox_verifier_accepts_a_suppressed_oncall_ingest():
    completed = {"status": "completed", "output": {}}
    steps = {"classify-email": {"status": "completed", "output": {"result": {
                 "wake": False, "deliver_oncall": False, "kind": "plus_address_quarantine"}}},
             "decide-grok-route": _decide_step("none"), "route": completed}
    assert _verify_dev(steps)["result"]["oncall_ingest"] == "skipped"
    # Without the suppression flag a missing ingest still fails the run.
    steps["classify-email"]["output"]["result"] = {"wake": False}
    with pytest.raises(RuntimeError, match="post-oncall-ingest"):
        _verify_dev(steps)
    # The gated ingest step id is honoured too.
    steps["oncall-ingest-gate.else.post-oncall-ingest"] = completed
    assert _verify_dev(steps)["result"]["oncall_ingest"] == "completed"
