"""Check the direct-add mark workflow without contacting Slack or the website."""

import json
from pathlib import Path

from src.dapier.api.designer_store import parse_workflow
from src.dapier.connectors.webhook import run_http_request
from src.dapier.engine.matching import matches


def test_reports_a_confirmed_direct_addition_to_the_website():
    path = Path(__file__).resolve().parents[1] / "workflows/website-slack-direct-addition.yaml"
    workflow = parse_workflow(path.read_text())
    body = {"email": 'person{example}@example.test', "added_at": "2026-12-24T23:58:00Z"}
    event = {
        "connector": "webhook",
        "event": "request.received",
        "data": {"hook": "website-slack-direct-addition", "body": body},
    }
    assert matches(workflow, event)
    assert not matches(workflow, {**event, "data": {**event["data"], "hook": "other"}})

    storage, record = workflow["actions"]
    assert storage["type"] == "storage_get"
    assert storage["secret"] is True
    assert record["type"] == "http_request"

    def transport(method, url, *, headers, body: bytes, timeout):
        assert method == "POST"
        assert url == "https://datatalks.club/api/slack/direct-addition"
        assert headers["authorization"] == "Bearer fixture-only-token"
        assert json.loads(body) == event["data"]["body"]
        assert timeout == 10
        return 200, b'{"status":"recorded"}'

    result = run_http_request(
        record, event,
        steps={storage["id"]: {"output": {"value": "fixture-only-token"}}},
        transport=transport,
    )
    assert result["body"] == {"status": "recorded"}
