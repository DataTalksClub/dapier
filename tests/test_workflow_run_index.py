"""Workflow history against the deployed DynamoDB key schema."""
import json
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import boto3
import pytest
import yaml
from botocore.exceptions import ClientError
from moto import mock_aws

from dapier_cli import commands
from src.dapier.api import agent
from src.dapier.api import runs


@pytest.fixture
def table(monkeypatch):
    # Load the actual schema so tests catch projection and key drift.
    template = yaml.load(Path("template.yaml").read_text(), Loader=yaml.BaseLoader)
    schema = template["Resources"]["ExecutionsTable"]["Properties"]
    monkeypatch.setenv("EXECUTIONS_TABLE", "executions")
    with mock_aws():
        yield boto3.resource("dynamodb").create_table(
            TableName="executions", **{key: schema[key] for key in
                                      ("AttributeDefinitions", "KeySchema",
                                       "GlobalSecondaryIndexes", "BillingMode")}
        )


def _step(event, action, when, *, workflow="quiet", status="completed", **fields):
    return {"execution_id": f"{workflow}:{action}:{event}", "workflow_id": workflow,
            "run_id": f"{workflow}:{event}", "started_at": when,
            "action_id": action, "status": status, **fields}


def test_workflow_history_crosses_index_pages_and_groups_before_filtering(table, monkeypatch):
    since, before = "2026-12-11T21:40:00Z", "2026-12-12T00:00:00Z"
    steps = [
        _step("new", "start", "2026-12-11T23:00:00.500Z",
              input={"subject": "Synthetic input"}, duration_ms=10),
        _step("new", "later", "2026-12-12T00:05:00+00:00",
              status="failed", output={"marker": "Synthetic Needle"}, duration_ms=20),
        _step("recovery", "start", "2026-12-11T23:30:00+00:00"),
        _step("outside", "start", "2026-12-12T00:00:00+00:00"),
        _step("tie-z", "start", "2026-12-11T21:40:00.000000+00:00",
              status="filtered"),
        _step("legacy", "start", "2026-12-11T22:40:00+01:00",
              input={"subject": "Legacy input"}),
        _step("old", "start", "2026-12-11T21:39:59+00:00"),
        _step("old", "later", "2026-12-11T21:41:00Z"),
    ]
    del next(step for step in steps if step["run_id"] == "quiet:legacy")["run_id"]
    # More unrelated records than the workflow scan's entire old budget.
    with table.batch_writer() as writer:
        for i in range(runs.SCAN_PAGE_SIZE * runs.MAX_FILTERED_SCAN_PAGES + 1):
            writer.put_item(Item=_step(f"noise-{i}", "start", since, workflow="noisy"))
        for step in steps:
            writer.put_item(Item=step)

    index_pages = []

    class WorkflowTable:
        def query(self, **kwargs):
            assert kwargs["IndexName"] == runs.WORKFLOW_INDEX
            index_pages.append(kwargs.get("ExclusiveStartKey"))
            return table.query(Limit=2, **kwargs)

    monkeypatch.setattr(runs, "_table", WorkflowTable)
    filters = {"workflow_id": "quiet", "since": since, "before": before}
    _, first = runs.api_list(2, **filters)
    assert first["paging"]["bounded"] is False
    assert len(index_pages) >= 4
    assert index_pages[0] is None
    assert all(index_pages[1:])
    assert [row["run_id"] for row in first["runs"]] == ["quiet:recovery", "quiet:new"]
    run = first["runs"][1]
    assert (run["status"], run["steps"], run["duration_ms"], run["failed_step"]) == (
        "failed", 2, 30, "later")
    assert run["event_summary"] == "Synthetic input"
    assert run["resolved_reason"] == "recovered"
    assert first["paging"]["next"]
    _, last = runs.api_list(2, next_token=first["paging"]["next"], **filters)
    assert [row["run_id"] for row in last["runs"]] == ["quiet:tie-z", "quiet:legacy"]
    assert last["runs"][1]["event_summary"] == "Legacy input"
    assert last["paging"]["next"] is None
    _, found = runs.api_list(status="resolved", q="sYNthetic needle", **filters)
    assert [row["run_id"] for row in found["runs"]] == ["quiet:new"]
    _, success = runs.api_list(status="success", **filters)
    assert [row["run_id"] for row in success["runs"]] == [
        "quiet:recovery", "quiet:tie-z", "quiet:legacy"]
    _, problems = runs.api_list(status="problems", **filters)
    assert problems["runs"] == []
    _, as_of = runs.api_list(workflow_id="quiet", status="problems",
                            since=since, before="2026-12-11T23:30:00Z")
    assert [row["run_id"] for row in as_of["runs"]] == ["quiet:new"]


def test_ordinary_cli_follows_the_agent_indexed_page_token(table, monkeypatch, capsys):
    for event in ("first", "second"):
        table.put_item(Item=_step(event, "start", "2026-12-11T21:40:00Z"))
    agent.reset_rate_limits()
    monkeypatch.setenv("OPERATOR_EMAILS", "operator@example.test")
    monkeypatch.setenv("AUTH_CLI_CLIENT_ID", "cli-client")
    monkeypatch.setattr(agent, "verify_id_token", lambda *args, **kwargs: {
        "sub": "operator", "email": "operator@example.test",
    })

    def call(_url, method, path, **kwargs):
        url = urlsplit(path)
        response = agent.route({
            "headers": {"authorization": "Bearer synthetic"},
            "queryStringParameters": dict(parse_qsl(url.query)),
        }, method, url.path)
        assert response["statusCode"] == 200
        return json.loads(response["body"])

    monkeypatch.setattr(commands.api, "call", call)
    args = {"limit": 1, "workflow": "quiet", "since": "2026-12-11T21:40:00Z"}
    assert commands.runs_list("https://example.test", **args) == 0
    first = capsys.readouterr().out
    assert "quiet:second" in first
    assert "quiet:first" not in first
    token = first.split("next page: ", 1)[1].split()[0]
    assert commands.runs_list("https://example.test", next_token=token, **args) == 0
    last = capsys.readouterr().out
    assert "quiet:first" in last
    assert "next page:" not in last
    assert "clipped" not in first + last


@pytest.mark.parametrize("reason", [
    "Cannot read from backfilling global secondary index",
    "The table does not have the specified index",
])
def test_unavailable_index_uses_bounded_scan_and_reports_partial(monkeypatch, reason):
    calls = []

    class CreatingTable:
        def query(self, **kwargs):
            raise ClientError({"Error": {"Code": "ValidationException", "Message": reason}}, "Query")

        def scan(self, **kwargs):
            calls.append(kwargs)
            return {"Items": [], "LastEvaluatedKey": {"execution_id": str(len(calls))}}

    monkeypatch.setattr(runs, "_table", CreatingTable)
    status, page = runs.api_list(workflow_id="quiet", since="2026-12-11")
    assert status == 200
    assert len(calls) == runs.MAX_FILTERED_SCAN_PAGES
    assert page["runs"] == []
    assert page["paging"]["bounded"] is True


def test_index_query_permission_error_is_not_treated_as_an_empty_history(monkeypatch):
    class DeniedTable:
        def query(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "Query")

    monkeypatch.setattr(runs, "_table", DeniedTable)
    with pytest.raises(ClientError, match="AccessDeniedException"):
        runs.api_list(workflow_id="quiet")
