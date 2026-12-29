"""Compare the rehearsal adapter with moto using the application's state calls."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from threading import Barrier

import pytest

if not os.environ.get("DAPIER_FIXTURE_PARENT_NET"):
    pytest.skip("run through fixtures_dryrun --parity", allow_module_level=True)

import boto3
from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import Binary
from botocore.exceptions import ClientError
from moto import mock_aws

from tools.pg_rehearsal.fixtures_dryrun import TABLE_ENV, WEBHOOK, connect, reset
from tools.pg_rehearsal.pg_table import INDEXES, KEYS, WORKFLOW_PROJECTION, PgDynamo
from src.dapier.api import runs
from src.dapier.connections import credentials
from src.dapier.engine import worker
from src.dapier.engine.actions import digests, storage
from src.dapier.triggers import failure_counts, inbox, published_workflows, seen


def moto_resource():
    resource = boto3.resource("dynamodb")
    for source in set(TABLE_ENV.values()) | {"GrantsTable"}:
        def key_schema(keys):
            return [{"AttributeName": name, "KeyType": kind}
                    for name, kind in zip(keys, ("HASH", "RANGE"))]

        attributes = set(KEYS[source])
        indexes = []
        for (table, name), keys in INDEXES.items():
            if table != source:
                continue
            attributes.update(keys)
            projection = {"ProjectionType": "ALL"}
            if name == "runs-by-workflow-started":
                projection = {"ProjectionType": "INCLUDE", "NonKeyAttributes": [
                    attr for attr in WORKFLOW_PROJECTION if attr not in (*KEYS[source], *keys)
                ]}
            indexes.append({"IndexName": name, "KeySchema": key_schema(keys), "Projection": projection})
        resource.create_table(
            TableName=source, KeySchema=key_schema(KEYS[source]), BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": name, "AttributeType": "S"}
                                  for name in sorted(attributes)],
            **({"GlobalSecondaryIndexes": indexes} if indexes else {}),
        )
    return resource


def configure(monkeypatch, resource):
    for name, value in TABLE_ENV.items():
        monkeypatch.setenv(name, value)

    def fake_resource(service, **kwargs):
        assert service == "dynamodb"
        return resource

    monkeypatch.setattr(boto3, "resource", fake_resource)


def run_on_both(monkeypatch, script):
    with mock_aws(), monkeypatch.context() as context:
        moto = moto_resource()
        configure(context, moto)
        reference = script(moto)
    reset()
    with monkeypatch.context() as context:
        pg = PgDynamo(connect)
        configure(context, pg)
        actual = script(pg)
    assert actual == reference, "PostgreSQL and moto observations differ"
    return actual


def test_application_leases_and_deduplication(monkeypatch):
    def script(db):
        table = db.Table("ExecutionsTable")
        assert worker._is_pending("fixture", "post", WEBHOOK)
        with pytest.raises(worker.LeaseBusy):
            worker._is_pending("fixture", "post", WEBHOOK)
        key = {"execution_id": worker._execution_id("fixture", "post", WEBHOOK)}
        table.update_item(Key=key, UpdateExpression="SET lease_until = :old",
                          ExpressionAttributeValues={":old": 1})
        take_over = worker._is_pending("fixture", "post", WEBHOOK)
        worker._mark_completed("fixture", "post", WEBHOOK)
        completed = not worker._is_pending("fixture", "post", WEBHOOK)
        assert worker._is_pending("fixture", "filter", WEBHOOK)
        worker._mark_completed("fixture", "filter", WEBHOOK, status="filtered")
        filtered = not worker._is_pending("fixture", "filter", WEBHOOK)
        first = inbox.record(WEBHOOK)
        duplicate = inbox.record({**WEBHOOK, "event": "unexpected-overwrite"})
        inbox.complete(duplicate, ["fixture"])
        row = db.Table("TriggerInboxTable").get_item(Key={"inbox_id": first})["Item"]
        seen_claims = [seen.claim("scope", value, now=100) for value in ("a.b", "b", "a.b")]
        assert len(db.Table("CursorsTable").get_item(Key={"cursor_id": seen.scope_id("scope")})["Item"]["seen"]) == 2

        _, fresh = storage.kv_claim("scope", "lease", "initial", lease_seconds=20)
        _, held = storage.kv_claim("scope", "lease", "blocked", lease_seconds=20)
        stored, = db.Table("StorageTable").scan()["Items"]
        db.Table("StorageTable").update_item(
            Key={name: stored[name] for name in KEYS["StorageTable"]},
            UpdateExpression="SET lease_until = :old", ExpressionAttributeValues={":old": 1})
        _, reclaimed = storage.kv_claim("scope", "lease", "replacement", lease_seconds=20)
        appends = [digests.digests_append("scope", "digest", [n]) for n in (1, 2)]
        flushed = digests.digests_claim("scope", "digest")
        empty = digests.digests_claim("scope", "digest")
        return (take_over, completed, filtered, row["event"] == WEBHOOK["event"],
                row["status"] == inbox.RECEIVED,
                seen_claims, fresh, held, reclaimed, appends, flushed, empty)

    assert run_on_both(monkeypatch, script) == (
        True, True, True, True, True, [True, True, False], True, False, True, [1, 2], [1, 2], [],
    )


def test_publication_oauth_and_auto_pause(monkeypatch):
    def script(db):
        workflow = {"id": "fixture", "enabled": True, "auto_pause_after": 2,
                    "trigger": {"connector": "webhook", "event": "request"}}
        first = published_workflows.publish(workflow, only_if_absent=True)
        with pytest.raises(ClientError, match="ConditionalCheckFailedException"):
            published_workflows.publish(workflow, only_if_absent=True)
        second = published_workflows.publish(workflow, previous=first, expected_revision=1)
        with pytest.raises(ClientError, match="ConditionalCheckFailedException"):
            published_workflows.publish(workflow, previous=first, expected_revision=1)

        credentials.put_credential_if_version("fixture", {"token": "synthetic"}, provider="slack",
                                              expected_version=0)
        updated = credentials.update_slack_signing_secret("fixture", "synthetic")
        with pytest.raises(credentials.VersionConflict):
            credentials.put_credential_if_version("fixture", {}, provider="slack", expected_version=1)
        cred_version = credentials.get_credential_record("fixture")["version"]

        failure = ValueError("fixture failure")
        failure.dapier_workflow = "fixture"
        paused = [worker._auto_pause_on_failure(failure, {**WEBHOOK, "id": event})
                  for event in ("failure-1", "failure-1", "failure-2")]
        state = published_workflows.get_item("fixture")
        failures = failure_counts.count("fixture")
        return second["revision"], updated, cred_version, paused, state["workflow"]["auto_paused"], failures

    assert run_on_both(monkeypatch, script) == (2, True, 2, [False, False, True], True, 2)


class KnownApplicationRace(AssertionError):
    """The backends agreed, and the known application invariant failed."""


@pytest.mark.xfail(strict=True, raises=KnownApplicationRace,
                   reason="the resume close-out can overwrite an intervening cancellation")
def test_delayed_run_cancellation(monkeypatch):
    def script(db):
        event = WEBHOOK
        worker._is_pending("fixture", "wait", event)
        worker._mark_completed("fixture", "wait", event, status="delayed")
        run_id = worker._run_id("fixture", event)
        assert not worker._pause_cancelled("fixture", event, run_id, ["wait"])
        status, _ = runs.api_cancel(run_id)
        again, _ = runs.api_cancel(run_id)
        cancelled = worker._run_steps(run_id)[0]["status"]
        # Interleaving: the resume's earlier read saw delayed, then cancel won.
        worker._close_paused_step("fixture", "wait", event)
        after_resume = worker._run_steps(run_id)[0]["status"]
        return status, again, cancelled, after_resume

    status, again, cancelled, after_resume = run_on_both(monkeypatch, script)
    assert (status, again, cancelled) == (200, 409, "cancelled")
    if after_resume == "completed":
        raise KnownApplicationRace("resume overwrote cancellation on both PostgreSQL and moto")
    assert after_resume == "cancelled"


@pytest.mark.xfail(strict=True, raises=KnownApplicationRace,
                   reason="step completion lacks a lease fence")
def test_stale_step_worker_cannot_overwrite_takeover(monkeypatch):
    def script(db):
        table = db.Table("ExecutionsTable")
        key = {"execution_id": worker._execution_id("fixture", "post", WEBHOOK)}
        assert worker._is_pending("fixture", "post", WEBHOOK)
        table.update_item(Key=key, UpdateExpression="SET lease_until = :old",
                          ExpressionAttributeValues={":old": 1})
        assert worker._is_pending("fixture", "post", WEBHOOK)
        worker._mark_completed("fixture", "post", WEBHOOK, output={"takeover": True})
        worker._mark_completed("fixture", "post", WEBHOOK, output={"takeover": False})
        return table.get_item(Key=key)["Item"]["output"]["takeover"]

    takeover = run_on_both(monkeypatch, script)
    if takeover is False:
        raise KnownApplicationRace("stale worker overwrote the step output on both backends")
    assert takeover is True


def test_out_of_order_duplicate_failures(monkeypatch):
    def script(db):
        table = db.Table("CursorsTable")
        return [
            failure_counts.record_failure("fixture", "failure", event_id=event, threshold=3,
                                          table_ref=table, now=100)
            for event in ("a", "b", "a")
        ]

    # The current guard remembers the most recently counted event ID.
    assert run_on_both(monkeypatch, script) == [(1, False), (2, False), (3, True)]


def test_expired_seen_claim_under_contention(monkeypatch):
    def script(db):
        table = db.Table("CursorsTable")
        now = 100_000
        assert seen.claim("scope", "expired", now=100, ttl_days=1, table_ref=table)
        assert seen.claim("scope", "sibling", now=now, table_ref=table)
        both_read_expired = Barrier(2)

        class InterleavedReads:
            def __getattr__(self, name):
                return getattr(table, name)

            def get_item(self, **kwargs):
                result = table.get_item(**kwargs)
                both_read_expired.wait(timeout=15)
                return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            wins = list(pool.map(
                lambda _: seen.claim("scope", "expired", now=now, table_ref=InterleavedReads()),
                range(2),
            ))
        row = table.get_item(Key={"cursor_id": seen.scope_id("scope")})["Item"]["seen"]
        return sum(wins), len(row), row.get("expired", 0) > now, row.get("sibling", 0) > now

    # Both contenders can read the old expiry before either replaces it.
    assert run_on_both(monkeypatch, script) == (2, 2, True, True)


def test_types_projection_and_pages(monkeypatch):
    def script(db):
        table = db.Table("GrantsTable")
        value = {"decimal": Decimal("12.340"), "binary": Binary(b"\x00\xff"),
                 "binary_set": {Binary(b"\x01"), Binary(b"\x02")}, "numbers": {Decimal("1.2")},
                 "strings": {"fixture"}, "nil": None, "nested": {"name": "\ue0000\0"}}
        for rank, grantee in enumerate(("a", "b", "c")):
            table.put_item(Item={"connection_id": "scope", "grantee": grantee, "rank": rank, **value})
        key = {"connection_id": "scope", "grantee": "a"}
        assert table.get_item(Key=key)["Item"]["nested"] == value["nested"]
        projected = table.get_item(
            Key=key, ProjectionExpression="#nested.#name, #nil",
            ExpressionAttributeNames={"#nested": "nested", "#name": "name", "#nil": "nil"})["Item"]
        assert projected == {"nested": value["nested"], "nil": None}
        page = table.query(
            KeyConditionExpression="connection_id = :scope",
            FilterExpression=Attr("rank").gte(1),
            ExpressionAttributeValues={":scope": "scope"},
            ProjectionExpression="grantee", Limit=1)
        assert page["Count"] == 0 and page["ScannedCount"] == 1
        assert page["LastEvaluatedKey"] == key
        descending = table.query(KeyConditionExpression=Key("connection_id").eq("scope"),
                                 ScanIndexForward=False, Limit=1)
        rest = table.query(KeyConditionExpression=Key("connection_id").eq("scope"),
                           ScanIndexForward=False, ExclusiveStartKey=descending["LastEvaluatedKey"])
        assert [row["grantee"] for row in [*descending["Items"], *rest["Items"]]] == ["c", "b", "a"]
        first = table.scan(Limit=1)
        second = table.scan(ExclusiveStartKey=first["LastEvaluatedKey"])
        assert first["ScannedCount"] == 1 and second["ScannedCount"] == 2
        with pytest.raises(ClientError, match="ConditionalCheckFailedException"):
            table.delete_item(Key=key, ConditionExpression=Attr("rank").eq(1))
        old = table.delete_item(Key=key, ConditionExpression=Attr("rank").eq(0),
                                ReturnValues="ALL_OLD")["Attributes"]
        assert isinstance(old["decimal"], Decimal)
        assert {field: old[field] for field in value} == value
        return first["ScannedCount"], second["ScannedCount"], len(rest["Items"]), len(old["binary_set"])

    assert run_on_both(monkeypatch, script) == (1, 2, 2, 2)


def test_secondary_indexes_and_batch_get(monkeypatch):
    def script(db):
        table = db.Table("ExecutionsTable")
        for position in range(3):
            table.put_item(Item={"execution_id": str(position), "workflow_id": "fixture",
                                 "started_at": f"2026-01-0{position + 1}", "status": "completed",
                                 "input": {"synthetic": True}})
        table.put_item(Item={"execution_id": "sparse", "workflow_id": "fixture"})
        first = table.query(IndexName="runs-by-workflow-started",
                            KeyConditionExpression=Key("workflow_id").eq("fixture"),
                            ScanIndexForward=False, Limit=1)
        rest = table.query(IndexName="runs-by-workflow-started",
                           KeyConditionExpression=Key("workflow_id").eq("fixture"),
                           ScanIndexForward=False, ExclusiveStartKey=first["LastEvaluatedKey"])
        items = [*first["Items"], *rest["Items"]]
        payloads = runs._step_payloads(items)
        return len(items), [item["execution_id"] for item in items], sum("input" in item for item in items), len(payloads)

    assert run_on_both(monkeypatch, script) == (3, ["2", "1", "0"], 0, 3)


def test_unsupported_expressions_raise(monkeypatch):
    reset()
    table = PgDynamo(connect).Table("GrantsTable")
    with pytest.raises(ValueError):
        table.scan(FilterExpression="attribute_exists(connection_id) OR nonsense()")
    with pytest.raises(ValueError):
        table.get_item(Key={"connection_id": "fixture", "grantee": "fixture"},
                       ProjectionExpression="some[0]")


def test_concurrent_claims_and_append(monkeypatch):
    reset()
    db = PgDynamo(connect)
    configure(monkeypatch, db)
    racers = 12

    def race(action):
        start = Barrier(racers)

        def compete(number):
            start.wait(timeout=10)
            return action(number)

        with ThreadPoolExecutor(max_workers=racers) as pool:
            return list(pool.map(compete, range(racers)))

    def step(_):
        try:
            return worker._is_pending("fixture", "post", WEBHOOK)
        except worker.LeaseBusy:
            return False

    assert sum(race(step)) == 1
    assert sum(race(lambda _: seen.claim("scope", "one", now=100))) == 1
    assert all(race(lambda number: seen.claim("scope", f"sibling.{number}", now=100)))
    cursor = db.Table("CursorsTable").get_item(Key={"cursor_id": seen.scope_id("scope")})["Item"]
    assert len(cursor["seen"]) == 13

    storage.kv_claim("scope", "lease", "original", lease_seconds=60)
    old, = db.Table("StorageTable").scan()["Items"]
    db.Table("StorageTable").update_item(
        Key={name: old[name] for name in KEYS["StorageTable"]},
        UpdateExpression="SET lease_until = :old", ExpressionAttributeValues={":old": 1})
    assert sum(race(lambda _: storage.kv_claim("scope", "lease", "new", lease_seconds=60)[1])) == 1
    counts = race(lambda n: digests.digests_append("scope", "digest", [n]))
    assert sorted(counts) == list(range(1, racers + 1))
    drained = [batch for batch in race(lambda _: digests.digests_claim("scope", "digest")) if batch]
    assert len(drained) == 1 and sorted(drained[0]) == list(range(racers))
