"""Run synthetic workflow deliveries through the worker and rehearsal queue."""

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from hashlib import sha256
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import socket
import socketserver
import subprocess
import sys
import tempfile
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch

import boto3
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from src.dapier.postgres.table import PgDynamo


DATABASES = tuple(f"dapier_fixture_rehearsal_{number}" for number in range(1, 5))
QUEUE = "EventQueue"
TRUSTED = "AROA_FIXTURE:worker"
QUEUE_ARN = "arn:aws:sqs:eu-west-1:000000000000:fixture-events"
HERE = Path(__file__).resolve().parent
POOL = None
TABLE_ENV = {
    "CURSORS_TABLE": "CursorsTable",
    "DIGESTS_TABLE": "DigestsTable",
    "EXECUTIONS_TABLE": "ExecutionsTable",
    "STORAGE_TABLE": "StorageTable",
    "PUBLISHED_WORKFLOWS_TABLE": "PublishedWorkflowsTable",
    "TRIGGER_INBOX_TABLE": "TriggerInboxTable",
    "CREDENTIALS_TABLE": "CredentialsTable",
    "EMAIL_FROM_TABLE": "EmailFromTable",
    "TASK_USAGE_TABLE": "TaskUsageTable",
}


def run_isolated(arguments):
    """Use a fresh network namespace, forwarding only the fixture PG tunnel."""
    if os.environ.get("PGHOST") != "127.0.0.1" or os.environ.get("PGPORT") != "55605":
        raise RuntimeError("Load the fixture tunnel environment first")

    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.create_connection(("127.0.0.1", 55605), timeout=10) as pg:
                pg.settimeout(None)
                pg.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

                def copy(source, target):
                    try:
                        while chunk := source.recv(65536):
                            target.sendall(chunk)
                        target.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

                outbound = Thread(target=copy, args=(self.request, pg), daemon=True)
                outbound.start()
                copy(pg, self.request)
                outbound.join(timeout=10)

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    with tempfile.TemporaryDirectory(prefix="dapier-fixture-") as directory:
        path = str(Path(directory) / ".s.PGSQL.55605")
        with Server(path, Relay) as relay:
            thread = Thread(target=relay.serve_forever, daemon=True)
            thread.start()
            env = {**os.environ, "PGHOST": directory, "PYTHONDONTWRITEBYTECODE": "1",
                   "DAPIER_FIXTURE_PARENT_NET": os.readlink("/proc/self/ns/net")}
            env.pop("PGHOSTADDR", None)
            command = ["unshare", "--user", "--map-root-user", "--net", sys.executable,
                       "-m", "tools.pg_rehearsal.fixtures_dryrun", "--inside", *arguments]

            def run_shard(number, database):
                start = monotonic()
                result = subprocess.run(
                    [*command, "--shard", str(number)], env={**env, "PGDATABASE": database},
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                )
                return number, result, monotonic() - start

            try:
                status = 0
                with ThreadPoolExecutor(max_workers=len(DATABASES)) as executor:
                    jobs = [executor.submit(run_shard, number, database)
                            for number, database in enumerate(DATABASES, 1)]
                    for job in as_completed(jobs):
                        number, result, seconds = job.result()
                        print(f"Shard {number} took {seconds:.1f}s (exit {result.returncode})")
                        print(result.stdout, end="", flush=True)
                        status |= int(bool(result.returncode))
                return status
            finally:
                relay.shutdown()
                thread.join()


def check_isolation():
    if (not os.environ.get("DAPIER_FIXTURE_PARENT_NET")
            or os.environ["DAPIER_FIXTURE_PARENT_NET"] == os.readlink("/proc/self/ns/net")
            or not Path(os.environ.get("PGHOST", "")).is_absolute()
            or os.environ.get("PGDATABASE") not in DATABASES):
        raise RuntimeError("Run through the isolated fixture launcher")


@contextmanager
def connect(*, row_factory=None):
    check_isolation()
    with POOL.connection() as conn:
        original = conn.row_factory
        if row_factory is not None:
            conn.row_factory = row_factory
        try:
            yield conn
        finally:
            conn.row_factory = original


def apply_schema(database):
    check_isolation()
    with psycopg.connect(dbname=database, connect_timeout=10, autocommit=True) as conn:
        if conn.execute("SELECT to_regclass('dapier_v1.items')").fetchone()[0] is None:
            conn.execute((HERE / "schema.sql").read_text())
        if conn.execute("SELECT to_regclass('dapier_v1.queue_messages')").fetchone()[0] is None:
            conn.execute((HERE / "queue.sql").read_text())
        conn.execute((HERE / "service.sql").read_text())


def reset():
    with connect() as conn:
        conn.execute("TRUNCATE dapier_v1.items, dapier_v1.queue_messages, dapier_v1.queue_receipts")


class Queue:
    def send_message(self, *, QueueUrl, MessageBody, MessageAttributes=None, DelaySeconds=0):
        assert QueueUrl == QUEUE
        return {"MessageId": str(self.send(MessageBody, attributes=MessageAttributes, delay=DelaySeconds))}

    def send(self, body, *, attributes=None, trusted=True, delay=0):
        system = {"eventSourceARN": QUEUE_ARN if trusted else "untrusted",
                  "SenderId": TRUSTED if trusted else "untrusted", "SentTimestamp": "0"}
        return self.call("SELECT dapier_v1.queue_send(%s,%s,%s,%s,NULL,%s)", (
            QUEUE, body, Jsonb(attributes or {}), delay, Jsonb(system)),
        )

    def call(self, statement, params):
        with connect() as conn:
            return conn.execute(statement, params).fetchone()[0]

    def claim(self, count=1):
        with connect(row_factory=dict_row) as conn:
            return conn.execute("SELECT * FROM dapier_v1.queue_claim(%s,%s)", (QUEUE, count)).fetchall()

    def ack(self, row):
        return self.call("SELECT dapier_v1.queue_ack(%s,%s)", (row["id"], row["lease_token"]))

    def nack(self, row):
        return self.call("SELECT dapier_v1.queue_nack(%s,%s,NULL,'worker batch failure')",
                         (row["id"], row["lease_token"]))

    def advance(self, *, resume=False):
        with connect() as conn:
            conn.execute("""
                UPDATE dapier_v1.queue_messages
                SET visible_at = statement_timestamp() - interval '1 minute',
                    lease_until = CASE WHEN state = 'leased'
                                       THEN statement_timestamp() - interval '1 minute' END
                WHERE state IN ('ready', 'leased')
            """)
            if resume:
                conn.execute("""
                    UPDATE dapier_v1.queue_messages
                    SET body = jsonb_set(body::jsonb, '{dapier_resume,resume_at}', '1')::text
                    WHERE state = 'ready' AND body::jsonb ? 'dapier_resume'
                """)


class Sandbox:
    def __init__(self):
        self.queue = Queue()
        self.db = PgDynamo(connect)
        self.objects = {}
        self.reads = 0
        self.effects = 0
        self.ses_effects = 0
        self.metrics = Counter()
        self.failures = 0
        self.attempts = 0
        self.entered = None
        self.release = None
        self.terminate = False

    def resource(self, service, **kwargs):
        assert service == "dynamodb"
        return self.db

    def client(self, service, **kwargs):
        if service == "sqs":
            return self.queue
        if service in {"s3", "ses", "cloudwatch"}:
            return self
        raise AssertionError("Unexpected AWS client")

    def get_object(self, *, Bucket, Key, **kwargs):
        self.reads += 1
        return {"Body": BytesIO(self.objects[Bucket, Key])}

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        self.objects[Bucket, Key] = Body
        return {}

    def send_email(self, **kwargs):
        self.ses_effects += 1
        return {"MessageId": "fixture-effect"}

    send_raw_email = send_email

    def put_metric_data(self, *, MetricData, **kwargs):
        for metric in MetricData:
            self.metrics[metric["MetricName"]] += 1

    def record_effect(self, action, event, workflow_id, steps=None):
        self.attempts += 1
        if self.terminate:
            raise WorkerTerminated
        if self.entered is not None:
            self.entered.set()
            assert self.release.wait(timeout=10), "duplicate fixture did not release first worker"
        if self.failures > 0:
            self.failures -= 1
            raise ValueError("fixture poison")
        if action["type"] == "email_send":
            from src.dapier.engine.actions.email import run_email_send
            result = run_email_send(action, event, ses=self, steps=steps)
        else:
            result = {"recorded": True}
        self.effects += 1
        return result

    def publish(self, *, connector="email", actions=None, **options):
        from src.dapier.triggers import published_workflows

        trigger = {"connector": connector, "event": "request"}
        if connector == "email":
            trigger.update(event="message.received", filters={"route": {"equals": "receiver"}})
        return published_workflows.publish({
            "id": "fixture", "enabled": True, "auto_pause_after": False, "notify": [],
            "trigger": trigger,
            "actions": actions or [{"type": "record_effect", "id": "post"}], **options,
        })

    def deliver(self, payload, *, trusted=True):
        return self.queue.send(json.dumps(payload), trusted=trusted)

    def consume(self, row=None):
        from src.dapier.engine import worker

        if row is None:
            row, = self.queue.claim()
        names = {"StringValue": "stringValue", "DataType": "dataType",
                 "BinaryValue": "binaryValue", "StringListValues": "stringListValues",
                 "BinaryListValues": "binaryListValues"}
        attributes = {name: {names[field]: value for field, value in attr.items()}
                      for name, attr in row["message_attributes"].items()}
        record = {"messageId": str(row["id"]), "body": row["body"],
                  "eventSourceARN": row["system_attributes"]["eventSourceARN"],
                  "attributes": {**row["system_attributes"], "ApproximateReceiveCount": str(row["receive_count"])},
                  "messageAttributes": attributes}
        failed = worker.handler({"Records": [record]}, None)["batchItemFailures"]
        if failed:
            assert failed == [{"itemIdentifier": str(row["id"])}]
            assert self.queue.nack(row)
        else:
            assert self.queue.ack(row)
        return not failed

    def rows(self, source):
        return self.db.Table(source).scan()["Items"]

    def snapshot(self, *, runs, effects, inbox, states, ses=0):
        with connect() as conn:
            run_count, inbox_count, queue_states = conn.execute("""
                SELECT
                    (SELECT count(DISTINCT item #>> '{run_id,S}') FROM dapier_v1.items
                     WHERE source = 'ExecutionsTable' AND item #>> '{run_id,S}' <> ''
                       AND item #>> '{kind,S}' IS DISTINCT FROM 'failure-notice'),
                    (SELECT count(*) FROM dapier_v1.items WHERE source = 'TriggerInboxTable'),
                    (SELECT jsonb_object_agg(state, count)
                     FROM (SELECT state, count(*) FROM dapier_v1.queue_messages GROUP BY state) messages)
            """).fetchone()
        actual = (run_count, self.effects, inbox_count, queue_states or {})
        assert actual == (runs, effects, inbox, states), f"unexpected counts: {actual}"
        assert self.ses_effects == ses
        return actual


def mail(*, sender="allowed@example.com", raw=False):
    payload = {"contract": "inbound-email", "version": 1, "event_id": "mail-fixture",
               "route": "receiver@example.com", "message_id": "<fixture@example.com>",
               "sender": {"header": sender, "addresses": [sender]}, "subject": "fixture",
               "recipients": {"matched": ["receiver@example.com"]},
               "raw_mime": {"bucket": "mail-source", "key": "fixture"}}
    if not raw:
        payload.update(body={"text": {"value": "fixture"}}, attachments=[])
    return payload


WEBHOOK = {"id": "webhook-fixture", "connector": "webhook", "event": "request", "data": {}}


class WorkerTerminated(BaseException):
    """Simulate process loss without running the handler's exception cleanup."""


def allowed(s):
    s.publish(actions=[{"id": "post", "type": "email_send", "to": "receiver@example.com",
                        "subject": "fixture", "text": "fixture"}])
    s.deliver(mail())
    assert s.consume()
    assert s.ses_effects == 1
    assert s.rows("TriggerInboxTable")[0]["status"] == "matched"
    return s.snapshot(runs=1, effects=1, inbox=1, states={"done": 1}, ses=1)


def refused(s):
    s.publish()
    s.deliver(mail(sender="refused@example.com"))
    assert s.consume()
    row, = s.rows("TriggerInboxTable")
    assert row["status"] == "ignored" and row["error"] == "sender not allowed"
    assert s.metrics["EmailSenderPolicyRefused"] == 1
    return s.snapshot(runs=0, effects=0, inbox=1, states={"done": 1})


def invalid(s):
    from src.dapier.triggers.email_provenance import INVALID_PROVENANCE_ERROR

    s.publish()
    s.deliver(mail(raw=True), trusted=False)
    assert s.consume()
    row, = s.rows("TriggerInboxTable")
    assert row["status"] == "ignored" and row["error"] == INVALID_PROVENANCE_ERROR
    assert s.reads == 0
    return s.snapshot(runs=0, effects=0, inbox=1, states={"done": 1})


def duplicate(s):
    s.publish()
    s.deliver(mail())
    s.deliver(mail())
    first, second = s.queue.claim(2)
    s.entered, s.release = Event(), Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(s.consume, first)
        try:
            assert s.entered.wait(timeout=10)
            assert not s.consume(second)
        finally:
            s.release.set()
        assert running.result()
    s.snapshot(runs=1, effects=1, inbox=1, states={"done": 1, "ready": 1})
    s.queue.advance()
    assert s.consume()
    s.deliver(mail())
    assert s.consume()
    assert s.attempts == 1
    assert s.rows("TriggerInboxTable")[0]["status"] == "matched"
    return s.snapshot(runs=1, effects=1, inbox=1, states={"done": 3})


def attachment(s):
    parts = {"pièce-日本語.bin": bytes(range(256)) + b"\x00\xff",
             "second.bin": b"\xff\x00\xfe"}
    message = EmailMessage()
    message["From"] = "allowed@example.com"
    message["To"] = "receiver@example.com"
    message.set_content("before\0after", cte="base64")
    for filename, binary in parts.items():
        message.add_attachment(binary, maintype="application", subtype="octet-stream", filename=filename)
    s.objects["mail-source", "fixture"] = message.as_bytes()
    s.publish()
    s.deliver(mail(raw=True))
    assert s.consume()
    stored, = s.rows("TriggerInboxTable")
    assert s.reads == 1
    assert stored["data"]["body"]["text"]["value"].strip() == "before\0after"
    staged_parts = {part["filename"]: part for part in stored["data"]["attachments"]}
    assert len(stored["data"]["attachments"]) == 2 and staged_parts.keys() == parts.keys()
    for filename, binary in parts.items():
        staged = staged_parts[filename]
        digest = sha256(binary).hexdigest()
        assert staged["size"] == len(binary) and staged["checksum"] == f"sha256:{digest}"
        assert s.objects[staged["s3"]["bucket"], staged["s3"]["key"]] == binary
        print(f"attachment bytes={len(binary)} sha256={digest}")
    return s.snapshot(runs=1, effects=1, inbox=1, states={"done": 1})


def replay(s):
    from src.dapier.api import runs

    s.publish()
    message = EmailMessage()
    message["From"] = "allowed@example.com"
    message["To"] = "receiver@example.com"
    message.set_content("fixture")
    s.objects["mail-source", "fixture"] = message.as_bytes()
    s.deliver(mail(raw=True))
    assert s.consume()
    original, = s.rows("ExecutionsTable")
    original_inbox, = s.rows("TriggerInboxTable")
    status, result = runs.api_replay(original["run_id"])
    assert status == 202, f"replay status={status}"
    assert result["event_id"] != original_inbox["inbox_id"]
    assert s.consume()
    assert original in s.rows("ExecutionsTable")
    assert original_inbox in s.rows("TriggerInboxTable")
    assert result["run_id"] in {row["run_id"] for row in s.rows("ExecutionsTable")}
    return s.snapshot(runs=2, effects=2, inbox=2, states={"done": 2})


def timeout(s):
    from src.dapier.engine import worker

    s.publish(connector="webhook")
    s.deliver(WEBHOOK)
    stale, = s.queue.claim()
    s.terminate = True
    try:
        s.consume(stale)
    except WorkerTerminated:
        pass
    else:
        raise AssertionError("worker reached the queue settlement path")
    s.terminate = False
    assert s.queue.claim() == []
    try:
        worker._is_pending("fixture", "post", WEBHOOK)
    except worker.LeaseBusy:
        pass
    else:
        raise AssertionError("live step lease was taken")
    s.queue.advance()
    execution, = s.rows("ExecutionsTable")
    s.db.Table("ExecutionsTable").update_item(
        Key={"execution_id": execution["execution_id"]},
        UpdateExpression="SET lease_until = :expired",
        ExpressionAttributeValues={":expired": 1},
    )
    takeover, = s.queue.claim()
    assert takeover["receive_count"] == 2 and takeover["lease_token"] != stale["lease_token"]
    assert not s.queue.ack(stale) and not s.queue.nack(stale)
    assert s.consume(takeover) and s.attempts == 2
    completed, = s.rows("ExecutionsTable")
    assert completed["status"] == "completed"
    assert not s.queue.ack(stale)
    return s.snapshot(runs=1, effects=1, inbox=1, states={"done": 1})


def dlq(s):
    s.publish(connector="webhook")
    s.failures = 5
    message_id = s.deliver(WEBHOOK)
    for expected in range(1, 6):
        row, = s.queue.claim()
        assert row["receive_count"] == expected
        assert not s.consume(row)
        s.queue.advance()
    assert s.queue.claim() == []
    s.snapshot(runs=1, effects=0, inbox=1, states={"dead": 1})
    with connect() as conn:
        dead, = conn.execute(
            "SELECT id, receive_count FROM dapier_v1.queue_messages WHERE state='dead'"
        ).fetchall()
        assert dead == (message_id, 5)
    assert s.queue.call("SELECT dapier_v1.queue_redrive(%s)", (message_id,))
    ready, = s.queue.claim()
    assert ready["id"] == message_id and ready["receive_count"] == 1
    assert s.consume(ready) and s.attempts == 6
    return s.snapshot(runs=1, effects=1, inbox=1, states={"done": 1})


def retry_delay(s):
    s.publish(connector="webhook", retry={"attempts": 2, "backoff_seconds": 30},
              actions=[{"id": "post", "type": "record_effect"},
                       {"id": "wait", "type": "delay", "seconds": 300},
                       {"id": "finish", "type": "record_effect"}])
    s.failures = 1
    s.deliver(WEBHOOK)
    assert s.consume()
    assert s.queue.claim() == []
    s.snapshot(runs=1, effects=0, inbox=1, states={"done": 1, "ready": 1})
    s.queue.advance()
    retry, = s.queue.claim()
    assert retry["message_attributes"]["retry_attempt"] == {"DataType": "Number", "StringValue": "1"}
    assert s.consume(retry)
    assert s.queue.claim() == []
    assert any(step["status"] == "delayed" for step in s.rows("ExecutionsTable"))
    assert any(step.get("retry_attempt") == 1 for step in s.rows("ExecutionsTable"))
    s.snapshot(runs=1, effects=1, inbox=1, states={"done": 2, "ready": 1})
    s.queue.advance(resume=True)
    assert s.consume()
    assert all(step["status"] == "completed" for step in s.rows("ExecutionsTable"))
    assert len(s.rows("ExecutionsTable")) == s.attempts == 3
    return s.snapshot(runs=1, effects=2, inbox=1, states={"done": 3})


class BridgeInterrupted(Exception):
    """Simulate the bridge dying after PostgreSQL commits."""


class FixtureSqs:
    def __init__(self, arn, body, *, attributes=None, interrupt=False, sender="fixture-sns"):
        self.arn = arn
        self.body = body
        self.attributes = attributes or {}
        self.interrupt = interrupt
        self.sender = sender
        self.receives = 0
        self.deletes = 0
        self.message_id = sha256(f"{arn}:{body}".encode()).hexdigest()

    def get_queue_attributes(self, *, QueueUrl, AttributeNames):
        assert QueueUrl == QUEUE and AttributeNames == ["QueueArn"]
        return {"Attributes": {"QueueArn": self.arn}}

    def receive_message(self, **kwargs):
        assert kwargs["QueueUrl"] == QUEUE
        assert kwargs["AttributeNames"] == ["SenderId", "SentTimestamp"]
        assert kwargs["MessageAttributeNames"] == ["All"]
        if self.deletes:
            return {}
        self.receives += 1
        return {"Messages": [{
            "MessageId": self.message_id,
            "ReceiptHandle": str(self.receives),
            "Body": self.body,
            "Attributes": {"SenderId": self.sender, "SentTimestamp": "0"},
            "MessageAttributes": self.attributes,
        }]}

    def delete_message(self, *, QueueUrl, ReceiptHandle):
        assert QueueUrl == QUEUE and ReceiptHandle == str(self.receives)
        if self.interrupt:
            self.interrupt = False
            raise BridgeInterrupted
        self.deletes += 1


def signed_notification(topic, body):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture.example.com")])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                   .sign(key, hashes.SHA256()))
    notification = {
        "Type": "Notification", "Message": body, "MessageId": "fixture-sns",
        "Timestamp": now.isoformat(), "TopicArn": topic, "SignatureVersion": "2",
        "SigningCertURL": "https://sns.eu-west-1.amazonaws.com/SimpleNotificationService-fixture.pem",
    }
    fields = ("Message", "MessageId", "Timestamp", "TopicArn", "Type")
    signed_bytes = "".join(f"{field}\n{notification[field]}\n" for field in fields).encode()
    signature = key.sign(signed_bytes, padding.PKCS1v15(), hashes.SHA256())
    notification["Signature"] = base64.b64encode(signature).decode("ascii")
    return notification, certificate.public_bytes(serialization.Encoding.PEM)


def inbound_bridge(s):
    from src.dapier.triggers import email_provenance
    from src.dapier.postgres.bridge import SqsBridge

    def bridge(client):
        return SqsBridge(client, lambda: psycopg.connect(connect_timeout=10), QUEUE, allow_consume=True)

    def reject(expected_rows):
        assert s.consume()
        rows = s.rows("TriggerInboxTable")
        assert sum(row["status"] == "ignored" and row["error"] == email_provenance.INVALID_PROVENANCE_ERROR
                   for row in rows) == expected_rows

    s.publish(retry={"attempts": 2, "backoff_seconds": 30})
    message = EmailMessage()
    message.set_content("fixture")
    s.objects["mail-source", "fixture"] = message.as_bytes()
    raw_body = json.dumps(mail(raw=True))
    wrong_queue = FixtureSqs(QUEUE_ARN + "-other", raw_body)
    assert bridge(wrong_queue).poll_once() == wrong_queue.deletes == 1
    reject(1)
    assert s.reads == 0
    s.snapshot(runs=0, effects=0, inbox=1, states={"done": 1})

    raw = FixtureSqs(QUEUE_ARN, raw_body, interrupt=True)
    try:
        bridge(raw).poll_once()
    except BridgeInterrupted:
        pass
    else:
        raise AssertionError("bridge never reached the injected interruption")
    assert raw.deletes == 0
    row, = s.queue.claim()
    assert row["body"] == raw_body
    assert row["system_attributes"] == {
        "SenderId": "fixture-sns", "SentTimestamp": "0", "eventSourceARN": QUEUE_ARN,
    }
    assert s.consume(row)
    assert bridge(raw).poll_once() == raw.deletes == 1 and raw.receives == 2
    assert s.queue.claim() == []
    s.snapshot(runs=1, effects=1, inbox=1, states={"done": 2})

    topic = "arn:aws:sns:eu-west-1:000000000000:fixture-email"
    signed, cert = signed_notification(topic, json.dumps({**mail(raw=True), "event_id": "signed-fixture"}))
    altered_body = signed["Message"].replace('"subject": "fixture"', '"subject": "fixturE"', 1)
    assert len(altered_body) == len(signed["Message"])
    assert sum(left != right for left, right in zip(altered_body.encode(), signed["Message"].encode())) == 1
    altered = {**signed, "Message": altered_body}

    def fetch_certificate(_, url, *, timeout):
        assert url == signed["SigningCertURL"] and timeout == 5
        return BytesIO(cert)

    email_provenance._certificate.cache_clear()
    try:
        with patch.dict(os.environ, {"INBOUND_EMAIL_TOPICS": topic}), patch(
            "urllib.request.OpenerDirector.open", autospec=True, side_effect=fetch_certificate,
        ) as fetch:
            bad = FixtureSqs(wrong_queue.arn, json.dumps(altered))
            assert bridge(bad).poll_once() == bad.deletes == 1
            reject(2)
            assert s.reads == 1
            s.snapshot(runs=1, effects=1, inbox=2, states={"done": 3})

            valid = FixtureSqs(wrong_queue.arn, json.dumps(signed))
            assert bridge(valid).poll_once() == valid.deletes == 1
            assert s.consume()
            assert fetch.call_count == 1 and s.reads == 2
            s.snapshot(runs=2, effects=2, inbox=2, states={"done": 4})
    finally:
        email_provenance._certificate.cache_clear()

    failing = FixtureSqs(QUEUE_ARN, json.dumps({**mail(), "event_id": "retry-fixture"}))
    assert bridge(failing).poll_once() == failing.deletes == 1
    s.failures = 1
    with patch.object(s.queue, "send_message", return_value={"MessageId": "fixture-retry"}) as send:
        assert s.consume()
        send.assert_called_once()
        retry_request = send.call_args.kwargs
    attributes = {"retry_attempt": {"DataType": "Number", "StringValue": "1"}}
    assert retry_request["QueueUrl"] == QUEUE and retry_request["DelaySeconds"] == 30
    assert retry_request["MessageAttributes"] == attributes
    s.snapshot(runs=3, effects=2, inbox=3, states={"done": 5})

    retry = FixtureSqs(QUEUE_ARN, retry_request["MessageBody"], attributes=attributes, sender=TRUSTED)
    assert bridge(retry).poll_once() == retry.deletes == 1
    row, = s.queue.claim()
    assert row["message_attributes"] == attributes
    assert s.consume(row)
    assert sum(step.get("retry_attempt") == 1 for step in s.rows("ExecutionsTable")) == 1
    assert s.attempts == 4 and s.queue.claim() == []
    return s.snapshot(runs=3, effects=3, inbox=3, states={"done": 6})


FIXTURE_GROUPS = (
    (dlq, allowed, attachment),
    (retry_delay, timeout, invalid),
    (inbound_bridge, refused),
    (duplicate, replay),
)
PARITY_GROUPS = (
    ("test_delayed_run_cancellation", "test_stale_step_worker_cannot_overwrite_takeover",
     "test_types_projection_and_pages", "test_unsupported_expressions_raise"),
    ("test_application_leases_and_deduplication", "test_out_of_order_duplicate_failures",
     "test_expired_seen_claim_under_contention"),
    ("test_publication_oauth_and_auto_pause", "test_secondary_indexes_and_batch_get"),
    ("test_concurrent_claims_and_append",),
)


def run_fixtures(fixtures):
    from src.dapier.engine import worker
    from src.dapier.triggers import email_from

    failed = 0
    for fixture in fixtures:
        reset()
        sandbox = Sandbox()
        env = {**TABLE_ENV, "EVENT_QUEUE_URL": QUEUE, "EMAIL_PUBLISHER_ROLE_IDS": "AROA_FIXTURE",
               "INBOUND_EMAIL_QUEUE_ARN": QUEUE_ARN, "MAIL_BUCKET": "mail-staging",
               "TRIGGER_EMAIL_DOMAIN": "example.com", "DAPIER_EMAIL_SENDER": "sender@example.com",
               "DAPIER_NOTIFY_EMAIL": "", "DAPIER_NOTIFY_EXTRA_EMAILS": "",
               "AWS_EC2_METADATA_DISABLED": "true", "DAPIER_SKIP_CONFIG_DB": "1"}
        with patch.dict(os.environ, env), patch.object(boto3, "resource", sandbox.resource), \
                patch.object(boto3, "client", sandbox.client), \
                patch.object(worker, "_run_connector", sandbox.record_effect):
            email_from._write_policy(sandbox.db.Table("EmailFromTable"), email_from._route_id("receiver"),
                                     {"mode": "allowlist", "addresses": ["allowed@example.com"]})
            try:
                runs, effects, inbox, states = fixture(sandbox)
            except Exception:
                failed += 1
                print(f"{fixture.__name__}: FAIL", flush=True)
                import traceback
                traceback.print_exc()
            else:
                print(f"{fixture.__name__}: runs={runs} effects={effects} inbox={inbox} queue={states}", flush=True)
    print(f"fixtures passed={len(fixtures) - failed} failed={failed}", flush=True)
    return bool(failed)


def main():
    global POOL
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--shard", type=int, choices=range(1, 5), help=argparse.SUPPRESS)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--parity", action="store_true", help="run the parity cases")
    modes.add_argument("--all", action="store_true", help="run the worker fixtures and parity cases")
    args = parser.parse_args()
    if not args.inside:
        return run_isolated(["--parity"] if args.parity else ["--all"] if args.all else [])
    if args.shard is None or os.environ.get("PGDATABASE") != DATABASES[args.shard - 1]:
        parser.error("fixture shard database does not match the launcher")
    group = args.shard - 1
    os.environ.update(AWS_EC2_METADATA_DISABLED="true", AWS_DEFAULT_REGION="eu-west-1",
                      AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
                      DAPIER_SKIP_CONFIG_DB="1")
    logging.disable(logging.CRITICAL)
    database = DATABASES[group]
    apply_schema(database)
    with ConnectionPool(kwargs={"dbname": database, "connect_timeout": 10, "autocommit": True},
                        min_size=1, max_size=12) as pool:
        POOL = pool
        failures = run_fixtures(FIXTURE_GROUPS[group]) if not args.parity else 0
        if args.parity or args.all:
            import pytest
            tests = [f"{HERE / 'test_pg_table.py'}::{name}" for name in PARITY_GROUPS[group]]
            parity = pytest.main(["-q", "-rxX", "--assert=plain", "--tb=short",
                                  "-p", "no:cacheprovider", *tests])
            return int(bool(failures or parity))
        return failures


if __name__ == "__main__":
    sys.modules["tools.pg_rehearsal.fixtures_dryrun"] = sys.modules[__name__]
    sys.exit(main())
