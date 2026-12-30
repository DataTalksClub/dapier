"""Integration tests against the dedicated synthetic service database."""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import socket
import threading
import time
from types import SimpleNamespace
import uuid

import boto3
import botocore.session
import pytest

pytest.importorskip("psycopg")
from psycopg import OperationalError
from psycopg.errors import InsufficientPrivilege
from psycopg.types.json import Jsonb

from src.dapier.postgres import worker as service
from src.dapier.postgres import Steady
from src.dapier.postgres.bridge import SqsBridge, serve
from tools.pg_rehearsal import staging
from tools.pg_rehearsal.scratch import allow_owner_to_send
from src.dapier.postgres.table import PgDynamo


ADAPTER = "tools.pg_rehearsal.test_worker_service"
DATABASES = "dapier_service_rehearsal_2", "dapier_service_rehearsal_4"  # two halves may run at once


def install(connection):
    """Staging adapter imported in the child after network isolation."""
    from src.dapier.connectors import registry
    from src.dapier.triggers.poll_sources import PollSource, register_source

    def fake_effect(action, event, workflow_id, *, steps=None):
        data = event["data"]
        effect = data.get("fixture_id", event.get("source")) or event["id"]
        attempts, = connection.execute(
            "INSERT INTO service_attempts(effect, pid) VALUES (%s, %s) RETURNING "
            "(SELECT count(*) + 1 FROM service_attempts WHERE effect = %s)",
            (effect, os.getpid(), effect),
        ).fetchone()
        behavior = data.get("behavior") if attempts == 1 else None
        if behavior == "crash":
            os.kill(os.getpid(), signal.SIGKILL)
        if behavior == "hang":
            time.sleep(20)
        if behavior == "short":
            time.sleep(0.35)
        if data.get("behavior") == "poison":
            raise ValueError("fixture poison")
        if behavior == "check_isolation":
            with pytest.raises(PermissionError):
                socket.socket()
            with pytest.raises(RuntimeError, match="Unconfigured staging AWS client"):
                boto3.client("ec2")
            with pytest.raises(RuntimeError, match="Unconfigured staging AWS client"):
                boto3.Session().client("ec2")
            with pytest.raises(RuntimeError, match="Direct botocore client construction"):
                botocore.session.Session().create_client("ec2")
            assert boto3.client("s3").get_object(Bucket="fixture", Key="fixture") == {"Body": b"fixture"}
        connection.execute("INSERT INTO service_effects VALUES (%s)", (effect,))
        return {"ok": True}

    registry.register(SimpleNamespace(type="service_fake", run=fake_effect))

    def fetch(item, cursor):
        if item["poll_id"] == "fail":
            raise RuntimeError("fixture fetch failure")
        return [{"id": "poll-item", "fixture_id": "poll-effect"}], "next-fixture-cursor"

    def resolve(account_id, **_):
        if account_id == "fail":
            raise RuntimeError("fixture resolver failure")
        connection.execute("INSERT INTO service_effects VALUES (%s)", (f"dropbox-{account_id}",))

    from src.dapier.triggers.intake import dropbox_resolver

    dropbox_resolver.resolve_account = resolve
    register_source(PollSource(
        "service-fixture", "service-poll", "item", "Fixture", None, fetch,
    ))
    return {"s3": SimpleNamespace(get_object=lambda **_: {"Body": b"fixture"})}


def query(statement, *params):
    with service.connect() as conn:
        cursor = conn.execute(statement, params or None)
        return cursor.fetchall() if cursor.description else None


@pytest.fixture
def database():
    if (os.getenv("PGDATABASE") not in DATABASES or os.getenv("PGHOST") != "127.0.0.1"
            or os.getenv("PGPORT") != "55605"):
        pytest.skip("load the dedicated service rehearsal database environment")
    here = Path(__file__).parent
    with service.connect() as conn:
        for table, script in (("items", "schema.sql"), ("queue_messages", "queue.sql")):
            if conn.execute("SELECT to_regclass(%s)", (f"dapier_v1.{table}",)).fetchone()[0] is None:
                conn.execute((here / script).read_text())
        conn.execute((here / "service.sql").read_text())
        conn.execute("""
            CREATE TABLE IF NOT EXISTS service_effects (effect text NOT NULL);
            CREATE TABLE IF NOT EXISTS service_attempts (effect text NOT NULL, pid integer NOT NULL);
            TRUNCATE dapier_v1.items, dapier_v1.queue_messages, dapier_v1.queue_receipts,
                dapier_v1.schedule_occurrences, service_effects, service_attempts
        """)
        allow_owner_to_send(conn)


def publish(workflow, connector, event):
    from src.dapier.triggers.published_workflows import publish as save

    save({"id": workflow, "enabled": True, "notify": [], "auto_pause_after": False,
          "trigger": {"connector": connector, "event": event},
          "actions": [{"id": "effect", "type": "service_fake"}]},
         table_ref=PgDynamo(service.connect).Table("PublishedWorkflowsTable"))


def send(effect, *, bridge=False, behavior=None):
    body = {"id": effect, "connector": "webhook", "event": "request",
            "data": {"fixture_id": effect, "behavior": behavior}}
    statement = "SELECT dapier_v1.queue_send('EventQueue',%s,'{}',0,%s,'{}')"
    params = (json.dumps(body), f"sqs:{effect}" if bridge else None)
    return query(statement, *params)[0][0]


def wait_until(predicate, *, step=None, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if step:
            step()
        if result := predicate():
            return result
        time.sleep(0.015)
    raise AssertionError("fixture condition did not become true before deadline")


def states():
    return dict(query("SELECT state, count(*) FROM dapier_v1.queue_messages GROUP BY state"))


def effects():
    return Counter(effect for effect, in query("SELECT effect FROM service_effects"))


def expire():
    # Advance both the 900s queue lease and the real handler's 300s step lease.
    query("""
        UPDATE dapier_v1.queue_messages
        SET visible_at = statement_timestamp() - interval '1 second',
            lease_until = CASE WHEN state = 'leased' THEN statement_timestamp() - interval '1 second' END
        WHERE state IN ('leased', 'ready')
    """)
    query("""
        UPDATE dapier_v1.items
        SET item = jsonb_set(item, '{lease_until}', '{"N":"1"}')
        WHERE source = 'ExecutionsTable' AND item #>> '{status,S}' = 'processing'
    """)


@contextmanager
def local_supervisor(tmp_path, **options):
    supervisor = staging.supervisor(health_file=tmp_path / "health.json", adapter=ADAPTER, **options)
    try:
        yield supervisor
    finally:
        supervisor.stopping = 0
        supervisor.step()


@contextmanager
def remote_supervisor(tmp_path, **options):
    pid = os.fork()
    if pid == 0:
        try:
            staging.supervisor(health_file=tmp_path / "health.json", adapter=ADAPTER,
                               interval=0.02, **options).run()
        except BaseException:
            os._exit(1)
        os._exit(0)
    try:
        yield pid
    finally:
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if not waited:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def test_four_jobs_two_hundred_exact_effects(database, tmp_path):
    publish("webhook-fixture", "webhook", "request")
    labels = [f"delivery-{i}" for i in range(200)]
    with service.connect() as conn, conn.transaction(), conn.pipeline():
        # No client-side raw message reads are needed to classify either group.
        for i, effect in enumerate(labels):
            body = json.dumps({"id": effect, "connector": "webhook", "event": "request",
                               "data": {"fixture_id": effect}})
            conn.execute("SELECT dapier_v1.queue_send('EventQueue',%s,'{}',0,%s,'{}')",
                         (body, f"sqs:{effect}" if i % 2 else None))
    start = time.monotonic()
    with local_supervisor(tmp_path) as supervisor:
        supervisor.step()
        assert len(supervisor.active) == 4
        wait_until(lambda: states() == {"done": 200}, step=supervisor.step, timeout=47)
    assert effects() == Counter(labels)
    assert query("SELECT min(receive_count), max(receive_count) FROM dapier_v1.queue_messages") == [(1, 1)]
    print(f"200 deliveries, 200 effects, 4 job slots, {time.monotonic() - start:.2f} seconds")


@pytest.mark.parametrize(("behavior", "reason"), [("crash", "job crashed"), ("hang", "job timed out")])
def test_job_loss_retry(database, tmp_path, behavior, reason):
    publish("webhook-fixture", "webhook", "request")
    lost = send("lost", behavior=behavior)
    send("independent", bridge=True, behavior="check_isolation")
    with local_supervisor(tmp_path, jobs=2, timeout=1.5) as supervisor:
        wait_until(lambda: states() == {"done": 1, "ready": 1}, step=supervisor.step)
        assert query("SELECT receive_count, last_error, visible_at > now() "
                     "FROM dapier_v1.queue_messages WHERE id = %s", lost) == [(1, reason, True)]
        assert effects() == {"independent": 1}
        expire()
        wait_until(lambda: states() == {"done": 2}, step=supervisor.step)
    assert effects() == {"lost": 1, "independent": 1}
    assert query("SELECT count(*) FROM service_attempts WHERE effect = 'lost'") == [(2,)]


def test_sigterm_drains_and_releases_unfinished_job(database, tmp_path):
    publish("webhook-fixture", "webhook", "request")
    send("quick", behavior="short")
    send("blocked", bridge=True, behavior="hang")
    with remote_supervisor(tmp_path, jobs=2, grace=0.8) as pid:
        wait_until(lambda: query("SELECT count(*) = 2 FROM service_attempts") == [(True,)])
        send("after-stop", bridge=True, behavior="short")
        os.kill(pid, signal.SIGTERM)
        wait_until(lambda: states() == {"done": 1, "ready": 2})
        assert effects() == {"quick": 1}
        assert query("SELECT receive_count, last_error, visible_at <= now() "
                     "FROM dapier_v1.queue_messages WHERE state = 'ready' ORDER BY receive_count") == [
            (0, None, True), (1, "shutdown grace expired", True),
        ]
    expire()
    with local_supervisor(tmp_path, jobs=2) as supervisor:
        wait_until(lambda: states() == {"done": 3}, step=supervisor.step)
    assert effects() == {"quick": 1, "blocked": 1, "after-stop": 1}


def test_sigkill_supervisor_kills_job_and_lease_recovers(database, tmp_path):
    publish("webhook-fixture", "webhook", "request")
    send("orphan", behavior="hang")
    with remote_supervisor(tmp_path, jobs=1) as parent:
        rows = wait_until(lambda: query("SELECT pid FROM service_attempts"))
        child, = rows[0]
        os.kill(parent, signal.SIGKILL)

        def child_exited():
            stat = Path(f"/proc/{child}/stat")
            try:
                return stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"
            except FileNotFoundError:
                return True

        wait_until(child_exited)
        assert effects() == {}
        assert states() == {"leased": 1}
    expire()
    with local_supervisor(tmp_path, jobs=1) as supervisor:
        wait_until(lambda: states() == {"done": 1}, step=supervisor.step)
    assert effects() == {"orphan": 1}
    assert query("SELECT receive_count FROM dapier_v1.queue_messages") == [(2,)]


def test_poison_message_reaches_dlq(database, tmp_path):
    publish("webhook-fixture", "webhook", "request")
    send("poison", behavior="poison")
    with local_supervisor(tmp_path) as supervisor:
        for receive in range(1, 6):
            wait_until(lambda: query("SELECT state, receive_count, last_error "
                                     "FROM dapier_v1.queue_messages") == [
                ("ready", receive, "handler batch failure"),
            ], step=supervisor.step)
            expire()
        wait_until(lambda: states() == {"dead": 1}, step=supervisor.step)
        supervisor._health(time.monotonic())
    health = json.loads((tmp_path / "health.json").read_text())
    assert health["dlq_count"] == 1 and health["last_claim_at"] and health["running_jobs"] == 0
    assert health["oldest_visible_message_age_seconds"] is None
    assert effects() == {}
    assert query("SELECT count(*) FROM service_attempts") == [(5,)]


class FakeBridgeQueue:
    def __init__(self, body):
        self.body = body
        self.deleted = False

    def get_queue_attributes(self, **kwargs):
        return {"Attributes": {"QueueArn": staging.QUEUE_ARN}}

    def receive_message(self, **kwargs):
        return {"Messages": [{
            "MessageId": "tick:dapier-poll-poll:any", "Body": json.dumps(self.body),
            "ReceiptHandle": "fixture",
            "Attributes": {"SenderId": "sns-fixture", "SentTimestamp": "1"},
            "MessageAttributes": {"dedupe_key": {"DataType": "String", "StringValue": "tick:fixture"}},
        }]}

    def delete_message(self, **kwargs):
        self.deleted = True


def test_real_schedule_poll_and_forged_bridge_tick(database, tmp_path):
    from src.dapier.postgres.scheduler import Scheduler, enqueue_tick

    publish("schedule-fixture", "schedule", "schedule.triggered")
    publish("poll-fixture", "service-poll", "item")
    db = PgDynamo(service.connect)
    now = datetime.now(timezone.utc)
    rate = {"expression": "rate(1 minute)", "created_at": (now - timedelta(minutes=1)).isoformat()}
    db.Table("ScheduleTriggersTable").put_item(Item={"schedule_id": "schedule", **rate})
    for name in ("poll", "fail"):
        db.Table("PollTriggersTable").put_item(Item={
            "poll_id": name, "source": "service-fixture", "cursor_mode": "next_cursor", **rate,
        })
    poll = {"trigger": "poll", "poll_id": "poll", "time": now.isoformat()}
    forged = FakeBridgeQueue(poll)
    assert SqsBridge(forged, service.connect, "fixture", allow_consume=True).poll_once() == 1
    assert forged.deleted
    with service.connect() as conn:
        assert Scheduler(conn, cron_window=timedelta(minutes=1), clock=lambda: now).tick() == {
            "enqueued": 3, "failed": 0, "invalid": 0,
        }
        enqueue_tick(conn, "dapier-poll-uncommitted", now,
                     {"trigger": "poll", "poll_id": "uncommitted", "time": now.isoformat()})
    with local_supervisor(tmp_path) as supervisor:
        wait_until(lambda: query("SELECT count(*) FROM dapier_v1.queue_messages "
                                 "WHERE state = 'ready' AND last_error IS NOT NULL") == [(3,)]
                   and states() == {"done": 2, "ready": 3}, step=supervisor.step)
    assert effects() == {"schedule": 1, "poll-effect": 1}
    assert query("SELECT last_error FROM dapier_v1.queue_messages WHERE state = 'ready' "
                 "ORDER BY last_error") == [("handler exception",), ("refused tick",), ("refused tick",)]
    assert query("SELECT count(*) FROM dapier_v1.items WHERE source = 'CursorsTable' "
                 "AND item::text LIKE '%next-fixture-cursor%'") == [(1,)]


def test_source_slots_leave_capacity_for_later_source(database, tmp_path):
    publish("webhook-fixture", "webhook", "request")
    for number in range(8):
        send(f"bulk-{number}", bridge=True, behavior="hang")
    with local_supervisor(tmp_path, source_slots={"bridge": 2}) as supervisor:
        supervisor.step()
        assert len(supervisor.active) == 2
        assert query("SELECT count(*) FROM dapier_v1.queue_messages WHERE receive_count = 0") == [(6,)]
        assert json.loads((tmp_path / "health.json").read_text())["oldest_visible_message_age_seconds"] >= 0
        send("later")
        wait_until(lambda: states() == {"ready": 6, "leased": 2, "done": 1}, step=supervisor.step)
        assert effects() == {"later": 1}
        assert len(supervisor.active) == 2
        assert query("SELECT count(*) FROM dapier_v1.queue_messages WHERE receive_count = 0") == [(6,)]


@pytest.mark.parametrize("filtered", [False, True])
def test_claim_at_existing_queue_contract(database, filtered):
    def claim(capacity=2):
        columns = "id, lease_token, receive_count, lease_until = visible_at, " \
                  "lease_until - clock_timestamp() BETWEEN interval '895 seconds' AND interval '900 seconds'"
        if filtered:
            return query(f"SELECT {columns} FROM dapier_v1.event_queue_claim(%s,%s)",
                         capacity, Jsonb({"local": capacity}))
        return query(f"SELECT {columns} FROM dapier_v1.queue_claim('EventQueue',%s)", capacity)

    poison = send("exhausted")
    expired = send("expired")
    query("UPDATE dapier_v1.queue_messages SET receive_count = 4 WHERE id = %s", poison)
    delayed = query("SELECT dapier_v1.queue_send('EventQueue','{}',NULL,300,NULL,NULL)")[0][0]
    with service.connect() as conn, conn.transaction():
        conn.execute("SELECT id FROM dapier_v1.queue_messages WHERE id = %s FOR UPDATE", (poison,))
        [(message, token, count, matches, lease)] = claim(1)
        assert (message, count, matches, lease) == (expired, 1, True, True)
    query("UPDATE dapier_v1.queue_messages SET visible_at = now() - interval '1 second', "
          "lease_until = now() - interval '1 second' WHERE id = %s", expired)
    reclaimed = {row[0]: row[1:] for row in claim()}
    assert set(reclaimed) == {expired, poison}
    new_token, count, matches, lease = reclaimed[expired]
    assert new_token != token and (count, matches, lease) == (2, True, True)
    assert query("SELECT dapier_v1.queue_ack(%s,%s), dapier_v1.queue_ack(%s,%s)",
                 expired, token, expired, new_token) == [(False, True)]
    assert reclaimed[poison][1:] == (5, True, True)
    assert query("SELECT dapier_v1.queue_nack(%s,%s,0,'fixture')", poison, reclaimed[poison][0]) == [(True,)]
    assert claim() == []
    assert query("SELECT state, last_error FROM dapier_v1.queue_messages WHERE id = %s", poison) == [
        ("dead", "fixture"),
    ]
    assert query("SELECT state, receive_count FROM dapier_v1.queue_messages WHERE id = %s", delayed) == [
        ("ready", 0),
    ]


def test_dropbox_queue_has_its_own_consumer(database, tmp_path):
    send("event")
    for account in ("good", "fail"):
        query("SELECT dapier_v1.queue_send('DropboxQueue',%s,'{}',0,NULL,'{}')", json.dumps(
            {"connector": "dropbox", "event": "account.changed", "data": {"account_id": account}}))
    with local_supervisor(tmp_path, queue="DropboxQueue") as supervisor:
        wait_until(lambda: not supervisor.active and effects() and query(
            "SELECT 1 FROM dapier_v1.queue_messages WHERE last_error IS NOT NULL"), step=supervisor.step)
    assert effects() == Counter(["dropbox-good"])
    rows = query("""SELECT queue, body LIKE '%fail%', state, last_error,
                           round(extract(epoch FROM visible_at - enqueued_at) / 600) FROM dapier_v1.queue_messages""")
    assert set(rows) == {("EventQueue", False, "ready", None, 0), ("DropboxQueue", False, "done", None, 1),
                         ("DropboxQueue", True, "ready", "handler batch failure", 1)}


def test_publisher_role_cannot_reserve_scheduler_origin(database):
    # The scratch database owner can SET ROLE pg_database_owner without
    # creating a login. All stand-in grants are rolled back.
    with service.connect() as conn, conn.transaction(force_rollback=True):
        conn.execute("GRANT USAGE ON SCHEMA dapier_v1 TO pg_database_owner")
        conn.execute("GRANT INSERT, SELECT ON dapier_v1.queue_messages, dapier_v1.queue_receipts "
                     "TO pg_database_owner")
        conn.execute("SET LOCAL ROLE pg_database_owner")
        send_sql = "SELECT dapier_v1.queue_send('EventQueue','{}',NULL,0,%s,NULL)"
        assert conn.execute(send_sql, ("sqs:bridge-fixture",)).fetchone()[0]
        with pytest.raises(InsufficientPrivilege, match="authorize_scheduler_tick"), conn.transaction():
            conn.execute(send_sql, ("tick:dapier-poll-poll:fixture",))
        conn.execute("RESET ROLE")
        conn.execute("GRANT EXECUTE ON FUNCTION dapier_v1.authorize_scheduler_tick() TO pg_database_owner")
        conn.execute("SET LOCAL ROLE pg_database_owner")
        assert conn.execute(send_sql, ("tick:dapier-poll-poll:fixture",)).fetchone()[0]


def test_sqs_shape():
    message_id, token = uuid.uuid4(), uuid.uuid4()
    body = '{ "connector": "webhook" }'
    row = {
        "id": message_id, "lease_token": token, "dedupe_key": "sqs:received", "body": body,
        "enqueued_at": datetime.now(timezone.utc), "receive_count": 3,
        "message_attributes": {"retry_attempt": {"DataType": "Number", "StringValue": "1"}},
        "system_attributes": {"SenderId": "role:fixture", "SentTimestamp": "44", "eventSourceARN": "record-arn"},
    }
    assert service.event_for(row, queue_arn="default") == {"Records": [{
        "messageId": str(message_id), "receiptHandle": str(token), "eventSource": "aws:sqs",
        "eventSourceARN": "record-arn", "body": body,
        "attributes": {"SenderId": "role:fixture", "SentTimestamp": "44", "ApproximateReceiveCount": "3"},
        "messageAttributes": {"retry_attempt": {"dataType": "Number", "stringValue": "1"}},
    }]}


def test_a_lost_database_neither_stops_the_worker_nor_repeats_a_job(database, tmp_path, monkeypatch):
    publish("webhook-fixture", "webhook", "request")
    send("quick", behavior="short")
    away, connect = tmp_path / "away", service.connect

    def sometimes():
        if away.exists():
            raise OperationalError("fixture outage")
        return connect()

    monkeypatch.setattr(service, "connect", sometimes)
    with remote_supervisor(tmp_path, jobs=2) as pid:
        wait_until(lambda: query("SELECT count(*) FROM service_attempts") == [(1,)])
        away.touch()  # The job holds its connection. The supervisor cannot settle it now.
        time.sleep(1.5)
        assert os.waitpid(pid, os.WNOHANG) == (0, 0)
        away.unlink()
        wait_until(lambda: states() == {"done": 1})
    assert effects() == {"quick": 1} and query("SELECT receive_count FROM dapier_v1.queue_messages") == [(1,)]


def test_a_job_opens_a_dropped_connection_again(database):
    steady = Steady(service.connect)
    with steady.connection() as first, steady.connection() as nested:
        assert first is nested
        lost = first.info.backend_pid
    query("SELECT pg_terminate_backend(%s)", lost)
    time.sleep(0.2)
    steady.used -= 60
    with steady.connection() as second:
        assert second.execute("SELECT pg_backend_pid()").fetchone()[0] != lost


def test_the_bridge_goes_on_after_errors_and_stops_when_told():
    stop, polls = threading.Event(), []

    def poll():
        polls.append(1)
        if len(polls) < 3:
            raise OperationalError("fixture outage")
        stop.set()

    opened = []
    serve(lambda: opened.append(1) or SimpleNamespace(poll_once=poll), stop, pause=0.01)
    assert (len(opened), len(polls)) == (1, 3)
