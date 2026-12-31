"""API server, scheduler and clock jobs as services, each under its own database role."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import boto3
from botocore.exceptions import ClientError
import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
yaml = pytest.importorskip("yaml")

from src.dapier import jobs as clock_jobs, postgres, store
from src.dapier.auth import device_sessions
from src.dapier.engine import worker as engine_worker
from src.dapier.postgres.credentials import CredentialDynamo, create_key_file, load_codec
from src.dapier.postgres.jobs import CleanUp, Runner
from src.dapier.postgres.table import KEYS, PgDynamo
from src.dapier.triggers import hook_triggers, published_workflows
from src.dapier.triggers.published_workflows import publish
from src.dapier.postgres import worker
from tools.pg_rehearsal import staging
from tools.pg_rehearsal.scratch import ROLES, install_access, like_production, restricted

DATABASES = "dapier_api_rehearsal_db", "dapier_alarm_rehearsal_db"  # test_alarms.py may run at the same time
HERE = Path(__file__).parent
CREDENTIAL_KEYS = ("oauth#", "poll#", "seen#poll#", "seen#hook#", "system:hub-sessions", "other#")


@pytest.fixture
def database(monkeypatch, tmp_path):
    if (os.getenv("PGDATABASE") not in DATABASES or os.getenv("PGHOST") != "127.0.0.1" or os.getenv("PGPORT") != "55605"):
        pytest.skip("load the dedicated services rehearsal database environment")
    monkeypatch.setattr(os, "environ", dict(os.environ))
    # A child process gets this environment. No AWS call can leave the machine.
    os.environ.update(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION="eu-west-1",
                      AWS_ENDPOINT_URL="http://127.0.0.1:9", AWS_EC2_METADATA_DISABLED="true", AWS_MAX_ATTEMPTS="1",
                      DAPIER_EMAIL_SENDER="sender@example.com", DAPIER_NOTIFY_EMAIL="operator@example.com",
                      HOOKS_BASE_URL="https://dapier.example")
    monkeypatch.setattr(store, "_factory", None)
    monkeypatch.setattr(store, "_queue", None)
    with postgres.connect() as connection:
        connection.execute("SET statement_timeout = 0; SET client_min_messages = warning")
        connection.execute("DROP SCHEMA IF EXISTS dapier_v1 CASCADE; DROP TABLE IF EXISTS service_effects, service_attempts")
        like_production(connection)
        for name in ("schema", "journal", "queue", "service", "expiry"):
            connection.execute((HERE / f"{name}.sql").read_text())
        connection.execute("""CREATE TABLE service_effects (effect text NOT NULL);
            CREATE TABLE service_attempts (effect text NOT NULL, pid integer NOT NULL)""")
        connection.execute(f"GRANT SELECT, INSERT ON service_effects, service_attempts TO {ROLES['worker']}, {ROLES['dropbox']}")
        install_access(connection)
        create_key_file(tmp_path / "keys", "k1")
        postgres.install(load_codec(tmp_path / "keys"))
        yield connection


def as_role(service):
    return restricted(postgres.connect, service)


@contextmanager
def command(module, service, *options):
    process = subprocess.Popen([sys.executable, "-m", f"src.dapier.postgres.{module}", *map(str, options)],
                               env={**os.environ, "PGOPTIONS": f"-c role={ROLES[service]}"},
                               stderr=subprocess.PIPE, text=True)
    try:
        yield process
        process.terminate()
        _, log = process.communicate(timeout=20)
        assert process.returncode == 0, log
    finally:
        process.kill()
        process.communicate()


def wait_for(found, process=None, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := found():
            return result
        assert process is None or process.poll() is None, process.communicate()[1]
        time.sleep(0.03)
    raise AssertionError("not reached in time")


def work(tmp_path, done, service="worker", **options):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(worker, "connect", as_role(service))
        supervisor = staging.supervisor(health_file=tmp_path / "health.json",
                                               adapter="tools.pg_rehearsal.test_worker_service", **options)
        try:
            wait_for(lambda: supervisor.step() or (done() and not supervisor.active))
        finally:
            supervisor.stopping = 0
            supervisor.step()


def test_a_request_becomes_a_run_and_a_schedule_lives_only_in_the_database(database, tmp_path):
    for connector, event in (("webhook", "request.received"), ("schedule", "schedule.triggered")):
        publish({"id": f"on-{connector}", "enabled": True, "notify": [], "auto_pause_after": False,
                 "trigger": {"connector": connector, "event": event},
                 "actions": [{"id": "effect", "type": "service_fake"}]})
    status, hook = hook_triggers.api_save({"name": "shop", "kind": "webhook"}, "operator")
    assert status == 200, hook
    hook_token = store.table("HOOK_TRIGGERS_TABLE").get_item(Key={"hook_id": "shop"})["Item"]["token"]
    token = next(value for value in device_sessions.create_session("subject", "fixture@example.com")
                 if str(value).startswith(device_sessions.PREFIX))
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]

    def ask(method, path, body=None, bearer=token):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        connection.request(method, path, json.dumps(body) if body is not None else None, {
            "Content-Type": "application/json", **({"Authorization": f"Bearer {bearer}"} if bearer else {})})
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def up():
        try:
            return ask("GET", "/health", bearer=None)[0] == 200
        except OSError:
            return False

    def count(statement):
        return database.execute(statement).fetchone()[0]

    effects = "SELECT count(*) FROM service_effects"
    ticks = "SELECT count(*) FROM dapier_v1.schedule_occurrences WHERE state = 'done'"
    due = """UPDATE dapier_v1.items SET item = jsonb_set(item, '{updated_at,S}', '"2026-01-01T00:00:00+00:00"')
             WHERE source = 'ScheduleTriggersTable'"""
    with command("api_server", "api", "--key-file", tmp_path / "keys", "--port", port, "--processes", 2) as api:
        wait_for(up, api)
        assert ask("GET", "/api/agent/schedule-triggers", bearer=None)[0] == 401
        assert ask("POST", "/hooks/webhook/shop", {"order": 1}, hook_token)[0] == 202
        sender, = database.execute("SELECT system_attributes ->> 'SenderId' FROM dapier_v1.queue_messages").fetchone()
        assert sender == "dapier-api:host"
        work(tmp_path, lambda: count(effects) == 1)

        path = "/api/agent/schedule-triggers"
        assert ask("PUT", path, {"name": "tick", "expression": "cron(0 9 ? * MON * Europe/Berlin)"})[0] == 400
        status, saved = ask("PUT", path, {"name": "tick", "expression": "cron(* * * * ? *)"})
        assert (status, saved["created"]) == (200, True)
        database.execute(due)
        lost = """SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity
                  WHERE datname = current_database() AND pid <> pg_backend_pid() AND backend_type = 'client backend'"""
        with command("scheduler", "scheduler") as scheduler:
            wait_for(lambda: count(ticks), scheduler)
            # Every open connection is lost, as in a database restart. Both services go on.
            assert count(lost) >= 2
            assert [ask("GET", path)[0] for _ in range(4)] == [200] * 4
            database.execute("DELETE FROM dapier_v1.schedule_occurrences; DELETE FROM dapier_v1.queue_receipts;"
                             "DELETE FROM dapier_v1.queue_messages WHERE state = 'ready'")
            wait_for(lambda: count(ticks), scheduler)
        work(tmp_path, lambda: count(effects) == 2)
        status, listed = ask("GET", path)
        fires = listed["schedules"][0]["fires"]
        assert fires[0]["outcome"] == "ran" and fires[0]["runs"][0]["workflow_id"] == "on-schedule"

        # A paused schedule stays silent, but "run now" still works.
        assert ask("POST", f"{path}/tick/pause")[0] == 200
        database.execute("DELETE FROM dapier_v1.schedule_occurrences")
        database.execute(due)
        from src.dapier.postgres.scheduler import Scheduler

        def tick():
            with as_role("scheduler")() as connection:
                return Scheduler(connection, cron_window=timedelta(minutes=5)).tick()["enqueued"]

        assert tick() == 0
        assert ask("POST", f"{path}/tick/run")[0] == 202
        work(tmp_path, lambda: count(effects) == 3)
        assert ask("POST", f"{path}/tick/resume")[0] == 200
        database.execute(due)
        assert (tick(), tick()) == (1, 0)
        assert ask("DELETE", f"{path}?name=tick")[0] == 200
        assert tick() == 0


class Template(yaml.SafeLoader):
    pass


Template.add_multi_constructor("!", lambda loader, suffix, node: node.value if isinstance(node.value, str) else None)


def iam():
    """What template.yaml lets each service do: {service: {(table, action, key prefix or None)}}."""
    resources = yaml.load((HERE.parents[1] / "template.yaml").read_text(), Template)["Resources"]
    crud = {"GetItem": "read", "Scan": "read", "Query": "read", "PutItem": "write", "DeleteItem": "delete"}

    def grants(policies):
        for policy in policies:
            for kind, allowed in (("DynamoDBReadPolicy", {"read"}), ("DynamoDBCrudPolicy", {"read", "write", "delete"})):
                if kind in policy:
                    yield from ((policy[kind]["TableName"], action, None) for action in allowed)
            statements = policy.get("PolicyDocument", policy).get("Statement", [])
            for statement in statements if isinstance(statements, list) else [statements]:
                actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
                targets = statement["Resource"] if isinstance(statement["Resource"], list) else [statement["Resource"]]
                keys = [pattern for operator in (statement.get("Condition") or {}).values()
                        for pattern in operator.get("dynamodb:LeadingKeys", [])]
                for target in targets:
                    table = str(target).removesuffix(".Arn")
                    for action in actions:
                        if action.startswith("dynamodb:") and table in KEYS and action[9:] in crud:
                            yield from ((table, crud[action[9:]], key.rstrip("*")) for key in keys or [""])

    def of(*names):
        found = {(table, action, prefix or None) for name in names for table, action, prefix in grants(
            resources[name]["Properties"]["Policies"])}
        return {grant for grant in found if grant[2] is None or (*grant[:2], None) not in found}

    return {"worker": of("WorkerFunction"), "api": of("ApiExecutionRole"), "dropbox": of("DropboxResolverFunction"),
            "jobs": of(*clock_jobs.JOBS)}


def test_database_access_equals_the_iam_policies(database):
    """Every table and action, tried under each role and compared with template.yaml."""
    insert = "INSERT INTO dapier_v1.items(source, pk, sk, item, nul_escaped) VALUES (%s, %s, %s, %s, false) RETURNING 1"

    def row(source, name):
        values = (name, *("k" for _ in KEYS[source][1:]))
        return source, name, "".join(values[1:]), json.dumps({key: {"S": value} for key, value in zip(KEYS[source], values)})

    for source in KEYS:
        for prefix in CREDENTIAL_KEYS:
            database.execute(insert, row(source, prefix + "old"))
    expected = iam()
    for service in ("worker", "api", "dropbox", "jobs", "scheduler", "bridge"):
        found = set()
        with as_role(service)() as connection:
            for source in KEYS:
                for action, statement in {
                        "read": "SELECT 1 FROM dapier_v1.items WHERE source = %s AND pk = %s", "write": insert,
                        "delete": "DELETE FROM dapier_v1.items WHERE source = %s AND pk = %s RETURNING 1"}.items():
                    allowed = set()
                    for prefix in CREDENTIAL_KEYS:
                        with connection.transaction(force_rollback=True):
                            try:
                                with connection.transaction():
                                    values = row(source, prefix + "new") if action == "write" else (source, prefix + "old")
                                    if connection.execute(statement, values).fetchone():
                                        allowed.add(prefix)
                            except psycopg.errors.InsufficientPrivilege:
                                pass
                    found |= {(source, action, None)} if len(allowed) == len(CREDENTIAL_KEYS) else {
                        (source, action, prefix) for prefix in allowed}
        # A PostgreSQL upsert has to see the row it replaces. IAM's PutItem does not.
        upsert = {("PaidApiUsageTable", "read", None)} if service == "worker" else set()
        assert found - upsert == expected.get(service, set()), service


def test_deleting_a_connection_deletes_its_credential_or_fails(database):
    from src.dapier.connections import credentials, records

    def connection_with_token(name):
        credentials.put_credential(f"oauth#{name}", {"token": "pasted"}, provider="telegram")
        records.put_connection(store.table("CONNECTIONS_TABLE"), {
            "connection_id": name, "provider": "telegram", "status": "connected", "version": 1})

    def left(name):
        return bool(credentials.get_credential_record(f"oauth#{name}")), bool(
            records.get_connection(store.table("CONNECTIONS_TABLE"), name))

    connection_with_token("first")
    connection_with_token("second")
    codec = store._factory.codec
    owner = store._factory
    # The API may. The worker can read credentials but not delete them, and is told so.
    for service, name, status, after in (("api", "first", 200, (False, False)), ("worker", "second", 500, (True, True))):
        store.use(CredentialDynamo(as_role(service), codec))
        assert records.api_delete_connection(store.table("CONNECTIONS_TABLE"), name, usage={})[0] == status
        store.use(owner)
        assert left(name) == after
    with pytest.raises(ClientError, match="AccessDenied"):
        PgDynamo(as_role("worker")).Table("ConnectionsTable").delete_item(Key={"connection_id": "second"})
    PgDynamo(as_role("worker")).Table("ConnectionsTable").delete_item(Key={"connection_id": "missing"})


def refused(connect, statement, *params):
    with connect() as connection:
        try:
            return connection.execute(statement, params).fetchone() in (None, (0,))
        except psycopg.errors.InsufficientPrivilege:
            return True


def test_only_the_worker_may_pause_a_workflow_and_only_pause_it(database, monkeypatch):
    workflow = {"id": "flaky", "enabled": True, "auto_pause_after": 2, "notify": [],
                "trigger": {"connector": "webhook", "event": "request"}, "actions": [{"id": "a", "type": "service_fake"}]}
    first = published_workflows.publish(workflow, operator="person")
    published_workflows.publish({**workflow, "id": "other"}, operator="person")
    published_workflows.save_draft(workflow, base_revision=1)
    monkeypatch.setattr(store, "_factory", PgDynamo(as_role("worker")))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        published_workflows.publish(workflow, previous=first)

    failure = ValueError("boom\x00")
    failure.dapier_workflow = "flaky"
    assert [engine_worker._auto_pause_on_failure(failure, {"id": event}) for event in ("1", "1", "2", "3")] == [
        False, False, True, False]
    live = published_workflows.get_item("flaky")
    extra = {key: live["workflow"].pop(key) for key in ("auto_paused", "auto_paused_at", "auto_paused_reason")}
    assert extra["auto_paused"] is True and extra["auto_paused_reason"] == "boom"
    assert datetime.fromisoformat(extra["auto_paused_at"]).utcoffset() == timedelta(0)
    assert live["workflow"] == workflow and live["enabled"] is True
    assert (live["revision"], live["owner"], live["published_by"]) == (2, "person", "auto-pause")
    version = published_workflows.list_versions("flaky")[0]
    assert (version["revision"], version["owner"], version["cause"]) == (2, "person", "auto-pause")
    assert version["workflow"]["auto_paused"] is True and version["published_at"] == live["updated_at"]
    assert not published_workflows.get_item("other")["workflow"].get("auto_paused")

    pause = PgDynamo(as_role("worker")).pause_workflow
    assert [pause(name, "again") for name in ("flaky", "missing", "flaky#v1", "flaky#draft")] == [None] * 4
    for service in ("api", "dropbox", "jobs", "scheduler", "bridge"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            PgDynamo(as_role(service)).pause_workflow("other", "no")


def test_each_service_reaches_only_its_own_queue(database):
    send = "SELECT dapier_v1.queue_send(%s, '{}', '{}', 0, %s, '{}')"
    for queue in ("EventQueue", "DropboxQueue", "RenderQueue"):
        database.execute(send, (queue, None))
    may = {
        "worker": {"consume EventQueue", "send EventQueue", "send RenderQueue"},
        "api": {"send EventQueue", "send RenderQueue", "send DropboxQueue"},
        "dropbox": {"consume DropboxQueue", "send EventQueue"},
        "scheduler": {"key tick:", "rules"}, "bridge": {"key sqs:"}, "jobs": {"clean"},
    }
    for service, allowed in may.items():
        attempts = {
            **{f"send {queue}": ("SELECT dapier_v1.service_send(%s, '{}', '{}', 0)", queue)
               for queue in ("EventQueue", "DropboxQueue", "RenderQueue")},
            **{f"consume {queue}": ("SELECT count(*) FROM dapier_v1.queue_claim(%s, 1)", queue)
               for queue in ("EventQueue", "DropboxQueue", "RenderQueue")},
            **{f"key {key}": (send, "EventQueue", key + service) for key in ("tick:", "sqs:", "")},
            "rules": ("SELECT count(*) >= 0 FROM dapier_v1.schedule_rules()",),
            "clean": ("SELECT count(*) >= 0 FROM dapier_v1.delete_expired(1), dapier_v1.delete_finished(1)",),
            "journal": ("SELECT count(*) >= 0 FROM dapier_v1.reverse_journal",),
            "senders": ("UPDATE dapier_v1.queue_senders SET sender = 'a:b' RETURNING 1",),
        }
        assert {name for name, attempt in attempts.items() if not refused(as_role(service), *attempt)} == allowed, service
    assert dict(database.execute("SELECT DISTINCT role, sender FROM dapier_v1.queue_senders").fetchall()) == {
        ROLES[service]: f"dapier-{service}:host" for service in ("worker", "api", "dropbox")}


def test_the_dropbox_resolver_and_the_bridge_work_under_their_roles(database, tmp_path):
    from src.dapier.postgres.bridge import SqsBridge
    from tools.pg_rehearsal.test_worker_service import FakeBridgeQueue

    for queue in ("DropboxQueue", "EventQueue"):
        fake = FakeBridgeQueue({"connector": "dropbox", "event": "account.changed", "data": {"account_id": "good"}})
        assert SqsBridge(fake, as_role("bridge"), "fixture", allow_consume=True, queue=queue).poll_once() == 1
        assert fake.deleted
    work(tmp_path, lambda: database.execute("SELECT effect FROM service_effects").fetchall() == [("dropbox-good",)],
         "dropbox", queue="DropboxQueue")
    assert database.execute("SELECT queue, state FROM dapier_v1.queue_messages ORDER BY queue").fetchall() == [
        ("DropboxQueue", "done"), ("EventQueue", "ready")]


def test_the_clock_jobs_run_once_and_failures_are_retried(database, tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    store.table("EXECUTIONS_TABLE").put_item(Item={
        "execution_id": "broken:step:e1", "workflow_id": "broken", "action_id": "step", "status": "failed",
        "run_id": "broken:e1", "event_id": "e1", "error": "fixture failure", "started_at": now.isoformat(),
        "finished_at": now.isoformat(), "updated_at": now.isoformat()})
    calls = tmp_path / "calls"
    calls.touch()

    class Client:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, method):
            def call(**_):
                with calls.open("a") as output:
                    output.write(f"{self.name}.{method}\n")
                return {"MessageId": "fixture"}
            return call

    class Broken(CleanUp):
        def run(self):
            with calls.open("a") as output:
                output.write("broken\n")
            raise RuntimeError

    class Hanging(CleanUp):
        def run(self):
            time.sleep(20)

    # 07:31 today or yesterday, so both digests are due.
    clock = [now.replace(hour=7, minute=31)]
    jobs = {**clock_jobs.JOBS, "clean-up": CleanUp("rate(5 minutes)", "", 60),
            "broken": Broken("cron(0 7 * * ? *)", "", 5), "hanging": Hanging("cron(0 7 * * ? *)", "", 1)}
    codec = load_codec(tmp_path / "keys")
    runners = [Runner(codec, jobs=jobs, connect=as_role("jobs"), clock=lambda: clock[0],
                      prepare=lambda: setattr(boto3, "client", lambda name, **_: Client(name))) for _ in range(2)]

    def settle():
        for runner in runners:
            runner.step()
        wait_for(lambda: not any(runner.step(start=False) or runner.active for runner in runners))

    def states():
        return {rule.removeprefix("job:"): (state, attempts, error) for rule, state, attempts, error in database.execute(
            "SELECT rule, state, attempts, last_error FROM dapier_v1.schedule_occurrences").fetchall()}

    settle()
    assert states() == {**{name: ("done", 1, None) for name in clock_jobs.JOBS}, "clean-up": ("done", 1, None),
                        "broken": ("failed", 1, "failed"), "hanging": ("failed", 1, "timed out")}
    sent = calls.read_text().split()
    assert sent.count("ses.send_email") == 1 and not any(name.startswith("cloudwatch") for name in sent)
    assert {name for name, in database.execute("SELECT name FROM dapier_v1.metrics").fetchall()} == {
        "EmailSenderPolicyRefused", "TelegramWebhookUnhealthy"}
    # The clock moves past each retry delay. Finished jobs do not run again.
    database.execute("UPDATE dapier_v1.schedule_occurrences SET finished_at = %s WHERE state = 'failed'", (clock[0],))
    settle()
    assert states()["broken"][1] == 1
    for expected in (2, 3, 3):
        database.execute("UPDATE dapier_v1.schedule_occurrences SET finished_at = %s WHERE state = 'failed'",
                         (clock[0] - timedelta(minutes=5),))
        settle()
        assert states()["broken"][1] == states()["hanging"][1] == expected
    assert calls.read_text().split().count("broken") == 3
    assert calls.read_text().split().count("ses.send_email") == 1


def test_handled_messages_go_and_receipts_outlive_sqs(database):
    ages = {"new": 0, "day": 2, "fortnight": 14.5, "old": 16}
    for state in ("done", "dead", "ready"):
        for name, days in ages.items():
            database.execute("""
                INSERT INTO dapier_v1.queue_messages (queue, body, message_attributes, system_attributes, state,
                    visible_at, enqueued_at, finished_at) VALUES ('EventQueue', %s, '{}', '{}', %s, now(), now(),
                    CASE WHEN %s <> 'ready' THEN now() - make_interval(secs => %s) END)""",
                (f"{state} {name}", state, state, days * 86400))
    for name, days in ages.items():
        database.execute("INSERT INTO dapier_v1.queue_receipts VALUES ('EventQueue', %s, now() - make_interval(secs => %s))",
                         (name, days * 86400))
    with as_role("jobs")() as connection:
        from src.dapier.postgres.expire import clean

        assert clean(connection) == {"queue_messages": 5, "queue_receipts": 1}
    left = {body for body, in database.execute("SELECT body FROM dapier_v1.queue_messages")}
    assert left == {"done new", "dead new", "dead day", *(f"ready {name}" for name in ages)}
    assert {key for key, in database.execute("SELECT dedupe_key FROM dapier_v1.queue_receipts")} == {"new", "day", "fortnight"}
