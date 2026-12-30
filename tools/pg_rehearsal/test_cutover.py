"""The whole runbook in order, on synthetic rows: baseline, freeze, delta, credentials,
opening, work on PostgreSQL, rollback. AWS is moto and the freeze tests' fake stack."""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import itertools
import json
import os
from pathlib import Path
import time

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("cryptography")
boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from src.dapier import store
from src.dapier.connections import credentials
from tools.pg_rehearsal import credentials_copy, cutover_check, final_delta, staging
from src.dapier.postgres import worker
from src.dapier.postgres.bridge import SqsBridge
from src.dapier.postgres.expire import sweep
from src.dapier.postgres.credentials import CredentialDynamo, create_key_file, load_codec
from tools.pg_rehearsal.delta_apply import change
from tools.pg_rehearsal.import_snapshot import (
    ACCOUNT, BUCKET, KEYS, REGION, SOURCES, ImportRejected, canonical, decode, strings,
)
from tools.pg_rehearsal.journal_apply import wire_image
from tools.pg_rehearsal.queue_return import ReturnRefused, return_messages
from tools.pg_rehearsal.scratch import ROLES as SERVICE_ROLES, install_access, like_production, restricted as as_role
from tools.pg_rehearsal.reverse_apply import comparable, replay, sdk_value
from tools.pg_rehearsal.test_freeze import APPROVAL, finish_unfreeze, fixture as freeze_fixture  # noqa: F401

DATABASE = "dapier_dress_rehearsal"
WORKER, RENDER = "dapier_worker_rehearsal", "dapier_render_rehearsal"
ROLES = [RENDER, *SERVICE_ROLES.values()]
HERE = Path(__file__).parent
QUEUES = ("EventQueue", "RenderQueue", "DropboxQueue", "DeadLetterQueue")
CREDENTIALS = ("CredentialsTable", "ApiTokensTable", "DeviceSessionsTable")
TABLES = {source: source for source in KEYS}


@pytest.fixture
def database(monkeypatch):
    if (os.getenv("PGDATABASE") != DATABASE or os.getenv("PGHOST") != "127.0.0.1" or os.getenv("PGPORT") != "55605"):
        pytest.skip("load the dedicated dress rehearsal database environment")
    monkeypatch.setattr(credentials_copy, "DB_NAME", DATABASE)
    with worker.connect() as connection:
        connection.execute("DROP SCHEMA IF EXISTS dapier_v1 CASCADE")
        connection.execute("DROP TABLE IF EXISTS service_effects, service_attempts")
        connection.execute(f"SET dapier.render_role = '{RENDER}'")
        like_production(connection)
        for name in ("schema", "journal", "queue", "service", "render", "expiry"):
            connection.execute((HERE / f"{name}.sql").read_text())
        install_access(connection)
        connection.execute("""
            CREATE TABLE service_effects (effect text NOT NULL);
            CREATE TABLE service_attempts (effect text NOT NULL, pid integer NOT NULL);
            CREATE TABLE dapier_v1.snapshot_baseline (snapshot_time timestamptz, state text)""")
        connection.execute(f"GRANT SELECT, INSERT ON service_effects, service_attempts TO {WORKER}")
    return worker.connect


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with moto.mock_aws():
        dynamo = boto3.client("dynamodb", region_name="eu-west-1")
        for name, key in KEYS.items():
            names = [part for part in key if part]
            dynamo.create_table(
                TableName=name, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": n, "KeyType": t} for n, t in zip(names, ("HASH", "RANGE"))],
                AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in names])
        sqs = boto3.client("sqs", region_name="eu-west-1")
        yield dynamo, sqs, {name: sqs.create_queue(QueueName=name)["QueueUrl"] for name in QUEUES}


class Exports:
    """DynamoDB's export API, writing its real file layout into a folder."""

    def __init__(self, folder, before, after, latest):
        self.folder, self.rows, self.latest = folder, {"FULL_EXPORT": after, "INCREMENTAL_EXPORT": before}, latest
        self.made, self.damage, self.numbers = {}, None, itertools.count()  # requests come in parallel

    def describe_continuous_backups(self, TableName):
        return {"ContinuousBackupsDescription": {"PointInTimeRecoveryDescription": {
            "LatestRestorableDateTime": self.latest}}}

    def _lines(self, kind, source):
        after, before = self.rows["FULL_EXPORT"][source], self.rows["INCREMENTAL_EXPORT"][source]
        if kind == "FULL_EXPORT":
            return [{"Item": item} for item in after.values()]
        return [{"Keys": {name: (after.get(key) or before[key])[name] for name in KEYS[source] if name},
                 **({"NewImage": after[key]} if key in after else {}),
                 **({"OldImage": before[key]} if key in before else {})}
                for key in before.keys() | after.keys() if before.get(key) != after.get(key)]

    def _write(self, key, data):
        path = self.folder / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def export_table_to_point_in_time(self, *, TableArn, S3Prefix, ClientToken, ExportType, ExportTime=None,
                                      IncrementalExportSpecification=None, **_):
        if ClientToken in self.made:
            return {"ExportDescription": self.made[ClientToken]}
        number = f"{next(self.numbers):014d}-export"
        root, arn = f"{S3Prefix}/AWSDynamoDB/{number}/", f"{TableArn}/export/{number}"
        lines = self._lines(ExportType, S3Prefix.rsplit("/", 1)[-1])
        if (ExportType, S3Prefix.rsplit("/", 1)[-1]) == self.damage:
            lines = lines[1:]
        data = gzip.compress("".join(json.dumps(line) + "\n" for line in lines).encode())
        shard = f"{root}data/shard.json.gz"
        self._write(shard, data)
        window = IncrementalExportSpecification or {}
        summary = {"exportArn": arn, "tableArn": TableArn, "itemCount": len(lines), "s3Bucket": BUCKET,
                   "manifestFilesS3Key": root + "manifest-files.json", "s3Prefix": S3Prefix, "exportType": ExportType,
                   "outputFormat": "DYNAMODB_JSON", "exportTime": ExportTime and ExportTime.isoformat(),
                   **{name[0].lower() + name[1:]: window[name].isoformat()
                      for name in ("ExportFromTime", "ExportToTime") if name in window}}
        part = {"dataFileS3Key": shard, "itemCount": len(lines),
                "md5Checksum": base64.b64encode(hashlib.md5(data).digest()).decode()}
        for name, payload in (("manifest-summary", summary), ("manifest-files", part)):
            payload = json.dumps(payload).encode()
            self._write(f"{root}{name}.json", payload)
            self._write(f"{root}{name}.md5", base64.b64encode(hashlib.md5(payload).digest()))
        self.made[ClientToken] = {
            "ExportArn": arn, "ExportStatus": "COMPLETED", "ExportManifest": root + "manifest-summary.json",
            "TableArn": TableArn, "S3Prefix": S3Prefix, "ItemCount": len(lines), "ExportTime": ExportTime}
        return {"ExportDescription": self.made[ClientToken]}

    def describe_export(self, ExportArn):
        found, = (made for made in self.made.values() if made["ExportArn"] == ExportArn)
        return {"ExportDescription": found}


class Source(credentials_copy.ScanFixture):
    def __init__(self, dynamo):
        self.dynamo = dynamo

    def scan(self, **request):
        return self.dynamo.scan(**request)


def row(source, name, **fields):
    keys = {part: {"S": f"{name}-{part}"} for part in KEYS[source] if part}
    return {**keys, **{field: {"S": value} for field, value in fields.items()}}


def key_of(source, item):
    return tuple(item[part]["S"] for part in KEYS[source] if part)


def dynamo_rows(dynamo, source):
    return {key_of(source, item): item for item in map(wire_image, dynamo.scan(
        TableName=source, ConsistentRead=True)["Items"])}


def assert_equal(connect, dynamo, codec):
    with connect() as connection:
        for source in KEYS:
            ours = [strings(item, decode) if escaped else item for item, escaped in connection.execute(
                "SELECT item, nul_escaped FROM dapier_v1.items WHERE source = %s", (source,))]
            if source == "CredentialsTable":
                ours = [codec._open(item) for item in ours]
            assert sorted(canonical(comparable(item)) for item in ours) == sorted(
                canonical(comparable(item)) for item in dynamo_rows(dynamo, source).values()), source


def gate(name, connect, **options):
    return {result["check"]: result["found"] for result in cutover_check.run(name, connect, roles=ROLES, **options)
            if not result["ok"]}


def scalar(connect, statement):
    with connect() as connection:
        return connection.execute(statement).fetchone()[0]


@contextmanager
def restricted(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("PGOPTIONS", f"-c role={WORKER}")
        yield


def work(tmp_path, codec, done, monkeypatch):
    """The real worker, under the restricted database role."""
    with restricted(monkeypatch):
        supervisor = staging.supervisor(health_file=tmp_path / "health.json", codec=codec,
                                               adapter="tools.pg_rehearsal.test_worker_service")
        try:
            deadline = time.monotonic() + 20
            while not done() or supervisor.active:
                supervisor.step()
                assert time.monotonic() < deadline, "the worker did not finish"
                time.sleep(0.02)
        finally:
            supervisor.stopping = 0
            supervisor.step()


def webhook(name, **data):
    return json.dumps({"id": name, "connector": "webhook", "event": "request", "data": {"fixture_id": name, **data}})


def test_the_runbook_in_order(database, aws, freeze_fixture, tmp_path, monkeypatch):  # noqa: F811
    connect, (dynamo, sqs, urls), (stack, control) = database, aws, freeze_fixture
    from src.dapier.triggers.published_workflows import publish

    create_key_file(tmp_path / "keys", "k1")
    codec = load_codec(tmp_path / "keys")

    def put(source, item):
        dynamo.put_item(TableName=source, Item={name: sdk_value(value) for name, value in item.items()})

    # Live state and its baseline, two hours before the window.
    for source in KEYS:
        if source not in CREDENTIALS:
            for name in ("kept", "changed", "removed"):
                put(source, row(source, name, text="nul\0" if name == "kept" else "old"))
    for name in ("oauth#google", "slack"):
        put("CredentialsTable", {"credential_id": {"S": name}, "provider": {"S": "p"}, "version": {"N": "1"},
                                 "updated_at": {"S": "t"}, "value": {"M": {"token": {"S": f"secret-{name}"}}}})
    for source in CREDENTIALS[1:]:
        put(source, row(source, "live"))
    for name in ("lapsed", "extended"):
        put("CursorsTable", {"cursor_id": {"S": name}, "expires_at": {"N": "1700000000"}})
    publish({"id": "flow", "enabled": True, "notify": [], "auto_pause_after": False,
             "trigger": {"connector": "webhook", "event": "request"},
             "actions": [{"id": "effect", "type": "service_fake"}]},
            table_ref=boto3.resource("dynamodb", region_name="eu-west-1").Table("PublishedWorkflowsTable"))
    now = datetime.fromtimestamp(stack.now, timezone.utc)
    start = now - timedelta(hours=2)
    before = {source: dynamo_rows(dynamo, source) for source in SOURCES}
    with connect() as connection, connection.transaction():
        connection.execute("SET LOCAL dapier.reverse_journal = 'off'")
        for source, items in before.items():
            for item in items.values():
                keys = {name: item[name] for name in KEYS[source] if name}
                connection.execute("INSERT INTO dapier_v1.items(source, pk, sk, item, nul_escaped) VALUES (%s,%s,%s,%s,%s)",
                                   (source, *change(source, {"Keys": keys, "NewImage": item})))
        connection.execute("INSERT INTO dapier_v1.snapshot_baseline VALUES (%s, 'verified')", (start,))
    assert gate("ready", connect, now=now) == {}
    assert "baseline between 15 minutes and 24 hours old" in gate("ready", connect, now=now + timedelta(days=1))

    # AWS keeps working until the freeze. Messages wait in all three queues.
    for source in SOURCES:
        put(source, row(source, "changed", text="new"))
        put(source, row(source, "added", text="new"))
        dynamo.delete_item(TableName=source, Key={part: {"S": f"removed-{part}"} for part in KEYS[source] if part})
    settings = stack.snapshot()
    control.run("freeze", **APPROVAL)
    for name, body in (("EventQueue", webhook("waited")), ("RenderQueue", '{"job_id": "waited"}'), ("DropboxQueue", "{}")):
        sqs.send_message(QueueUrl=urls[name], MessageBody=body,
                         MessageAttributes={"Blob": {"DataType": "Binary", "BinaryValue": b"\0\xff"}})
    stack.now += 3600
    freeze_second = control.run("verify")["freeze_second"]
    end = datetime.fromtimestamp(freeze_second, timezone.utc)

    # Final delta and credentials. The second copy stands for a repeated step.
    after = {source: dynamo_rows(dynamo, source) for source in SOURCES}
    state_file = tmp_path / "inventory.json"
    state_file.write_text(json.dumps({"original": {"tables": [f"dapier-{source}-ABC123" for source in KEYS]}}))
    arns = final_delta.tables(state_file)
    assert arns["AuditTable"] == f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/dapier-AuditTable-ABC123"
    assert final_delta.table_names(state_file)["ApiTokensTable"] == "dapier-ApiTokensTable-ABC123"
    options = dict(freeze_second=end, codec=codec)
    assert "data proven at the freeze second" in gate("open", connect, **options)

    def delta(folder, damage=None):
        exporter = Exports(tmp_path / folder, before, after, end - timedelta(seconds=1))
        exporter.damage = damage
        monkeypatch.setenv("DAPIER_EXPORT_FOLDER", str(exporter.folder))
        with connect() as connection:
            assert final_delta.baseline(connection) == start
            with pytest.raises(ImportRejected, match="not-restorable-yet"):
                final_delta.request(exporter, arns, start, end)
            exporter.latest = end
            jobs = final_delta.request(exporter, arns, start, end)
            assert final_delta.request(exporter, arns, start, end) == jobs and len(exporter.made) == 32
            found, complete = final_delta.describe(exporter, jobs)
            assert complete
            return final_delta.apply(connection, found, end)

    # An export that misses one change is refused, and nothing of it stays.
    with pytest.raises(ImportRejected, match="delta-mismatch:AuditTable"):
        delta("damaged", damage=("INCREMENTAL_EXPORT", "AuditTable"))
    assert "data proven at the freeze second" in gate("open", connect, **options)
    assert set(delta("exports").values()) == {(2, 1, 3), (2, 1, 5)}  # the workflow and its version
    assert "CredentialsTable copied" in gate("open", connect, **options)
    for _ in range(2):
        credentials_copy.copy_credentials(Source(dynamo), connect, codec, execute=True)
    assert control.run("verify")["freeze_second"] == freeze_second
    assert gate("open", connect, **options) == {}
    create_key_file(tmp_path / "wrong", "k1")
    assert list(gate("open", connect, freeze_second=end, codec=load_codec(tmp_path / "wrong"))) == [
        "every credential opens"]
    assert_equal(connect, dynamo, codec)

    # Open: bridge every queue, let the restricted worker run, refresh a token.
    for name in ("EventQueue", "RenderQueue", "DropboxQueue"):
        monkeypatch.setattr(sqs, "receive_message", lambda real=type(sqs).receive_message, **request: real(
            sqs, **{**request, "WaitTimeSeconds": 0}))
        assert SqsBridge(sqs, as_role(connect, "bridge"), urls[name], allow_consume=True, queue=name).poll_once() == 1
    work(tmp_path, codec, lambda: scalar(connect, "SELECT count(*) FROM service_effects") == 1, monkeypatch)
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    monkeypatch.setenv("CREDENTIALS_TABLE", "CredentialsTable")
    monkeypatch.setattr(store, "_factory", None)
    with restricted(monkeypatch):
        store.use(CredentialDynamo(connect, codec))
        credentials.put_credential_if_version("oauth#google", {"token": "refreshed"}, provider="p", expected_version=1)
        with connect() as connection:
            for statement in ("SELECT * FROM dapier_v1.reverse_journal", "DELETE FROM dapier_v1.reverse_journal",
                              "SET dapier.reverse_journal = 'off'; DELETE FROM dapier_v1.items WHERE source = 'StorageTable'"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    connection.execute(statement)
    assert scalar(connect, "SELECT count(*) FROM dapier_v1.reverse_journal") >= 2
    assert "refreshed" not in scalar(connect, "SELECT string_agg(new_image::text, '') FROM dapier_v1.reverse_journal")

    # Expiry goes on at both ends. AWS drops a row that PostgreSQL has extended.
    with connect() as connection:
        connection.execute("""UPDATE dapier_v1.items SET item = jsonb_set(item, '{expires_at,N}', '"4000000000"')
                              WHERE source = 'CursorsTable' AND pk = 'extended'""")
        assert sweep(connection) == {"CursorsTable": 1}
    dynamo.delete_item(TableName="CursorsTable", Key={"cursor_id": {"S": "extended"}})

    # Rollback with unfinished work: a delayed event, a dead one, untrusted mail and a tick.
    mail = json.dumps({"connector": "email", "event": "message.received", "id": "forged"})
    with connect() as connection:
        for body, delay, key, system in (
                (webhook("unfinished"), 600, None, {"SenderId": "x"}), (webhook("dead"), 0, None, {"SenderId": "x"}),
                (mail, 0, "sqs:forged", {"SenderId": "AIDASTRANGER", "eventSourceARN": staging.QUEUE_ARN}),
                (mail.replace("forged", "genuine"), 0, "sqs:genuine", {"SenderId": "AROATRUSTED:intake", "eventSourceARN": staging.QUEUE_ARN}),
                ('{"trigger": "poll"}', 0, "tick:rule:time", {})):
            connection.execute("SELECT dapier_v1.queue_send('EventQueue',%s,'{}',%s,%s,%s)",
                               (body, delay, key, json.dumps(system)))
        connection.execute("""UPDATE dapier_v1.queue_messages SET state = 'dead', finished_at = now()
                              WHERE body LIKE '%"dead"%'""")
        monkeypatch.setenv("EMAIL_PUBLISHER_ROLE_IDS", "AROATRUSTED")
        monkeypatch.setenv("INBOUND_EMAIL_QUEUE_ARN", staging.QUEUE_ARN)
        assert set(gate("rollback", connect)) == {"every change replayed", "no message left in PostgreSQL"}
        applied, _ = replay(connection, dynamo, TABLES, image=credentials_copy.rollback_image(codec))
        assert applied == scalar(connect, "SELECT count(*) FROM dapier_v1.reverse_journal")
        assert_equal(connect, dynamo, codec)
        assert dynamo_rows(dynamo, "CredentialsTable")[("oauth#google",)]["value"] == {"M": {"token": {"S": "refreshed"}}}

        claimed = connection.execute("SELECT id, lease_token FROM dapier_v1.queue_claim('DropboxQueue', 1)").fetchone()
        with pytest.raises(ReturnRefused, match="still holds"):
            return_messages(connection, sqs, urls, execute=True)
        connection.execute("SELECT dapier_v1.queue_nack(%s,%s,0,'x')", claimed)
        expected = {"EventQueue": 2, "RenderQueue": 1, "DropboxQueue": 1, "DeadLetterQueue": 1,
                    "kept: untrusted mail": 1, "kept: tick": 1}
        assert return_messages(connection, sqs, urls) == expected
        assert return_messages(connection, sqs, urls, execute=True) == expected
        assert return_messages(connection, sqs, urls, execute=True) == {"kept: untrusted mail": 1, "kept: tick": 1}
    assert gate("rollback", connect) == {"no message left in PostgreSQL": {"EventQueue ready": 1}}  # the untrusted mail

    counts = {name: sqs.get_queue_attributes(QueueUrl=urls[name], AttributeNames=["All"])["Attributes"] for name in QUEUES}
    assert [(counts[name]["ApproximateNumberOfMessages"], counts[name]["ApproximateNumberOfMessagesDelayed"])
            for name in QUEUES] == [("1", "1"), ("1", "0"), ("1", "0"), ("1", "0")]
    message, = sqs.receive_message(QueueUrl=urls["RenderQueue"], MessageAttributeNames=["All"], WaitTimeSeconds=0)["Messages"]
    assert message["Body"] == '{"job_id": "waited"}' and message["MessageAttributes"]["Blob"]["BinaryValue"] == b"\0\xff"
    finish_unfreeze(control)
    assert stack.snapshot() == settings
