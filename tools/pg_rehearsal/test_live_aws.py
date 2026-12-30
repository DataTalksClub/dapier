"""Bridge, worker and render worker with a real AWS session, on a staging queue and prefix.

Skipped unless LIVE_QUEUE_URL, LIVE_BUCKET, LIVE_PREFIX and LIVE_BOX (the socket of a render
box) are set. The guard's own test needs none of them.
"""

from contextlib import contextmanager
from email.message import EmailMessage
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid

import boto3
import pytest

psycopg = pytest.importorskip("psycopg")

from src.dapier import postgres
from src.dapier.postgres.credentials import create_key_file
from src.dapier.postgres.table import PgDynamo
from src.dapier.triggers import email_from
from src.dapier.triggers.published_workflows import publish
from tools.pg_rehearsal import live_aws
from tools.pg_rehearsal.scratch import ROLES, install_access

DATABASE = "dapier_live_rehearsal"
RENDER = "dapier_render_rehearsal"
HERE = Path(__file__).parent
SETTINGS = ("LIVE_QUEUE_URL", "LIVE_BUCKET", "LIVE_PREFIX", "LIVE_BOX")


def test_the_guard_refuses_everything_outside_staging(monkeypatch):
    monkeypatch.setenv("LIVE_QUEUE_URL", "https://sqs/staging")
    monkeypatch.setenv("LIVE_BUCKET", "real")
    monkeypatch.setenv("LIVE_PREFIX", "staging/run")
    assert live_aws.checked("s3", "PutObject", {"Bucket": live_aws.BUCKET, "Key": "a/b"}) == {
        "Bucket": "real", "Key": "staging/run/a/b"}
    assert live_aws.checked("sqs", "ReceiveMessage", {"QueueUrl": "https://sqs/staging"})
    for service, operation, parameters in (
            ("s3", "PutObject", {"Bucket": "real", "Key": "a"}),
            ("s3", "GetObject", {"Bucket": live_aws.BUCKET, "Key": "../a"}),
            ("s3", "DeleteObject", {"Bucket": live_aws.BUCKET, "Key": "a"}),
            ("sqs", "ReceiveMessage", {"QueueUrl": "https://sqs/other"}),
            ("sqs", "PurgeQueue", {"QueueUrl": "https://sqs/staging"}),
            ("ses", "SendRawEmail", {}), ("sts", "AssumeRole", {}), ("dynamodb", "GetItem", {}),
            ("lambda", "Invoke", {}), ("events", "PutRule", {})):
        with pytest.raises(live_aws.Refused):
            live_aws.checked(service, operation, parameters)


def scalar(statement, *parameters):
    with postgres.connect() as connection:
        return connection.execute(statement, parameters or None).fetchone()[0]


def until(done, services, timeout=60):
    deadline = time.monotonic() + timeout
    while not (found := done()):
        assert time.monotonic() < deadline, "not reached in time"
        assert all(process.poll() is None for process in services), "a service stopped"
        time.sleep(0.2)
    return found


def left(sqs):
    """Messages in SQS, waiting or held by a consumer. AWS calls the numbers approximate."""
    found = sqs.get_queue_attributes(QueueUrl=os.environ["LIVE_QUEUE_URL"], AttributeNames=["All"])["Attributes"]
    return int(found["ApproximateNumberOfMessages"]) + int(found["ApproximateNumberOfMessagesNotVisible"])


@pytest.fixture
def live(tmp_path, monkeypatch):
    if os.getenv("PGDATABASE") != DATABASE or os.getenv("PGHOST") != "127.0.0.1" or not all(map(os.getenv, SETTINGS)):
        pytest.skip("needs the live rehearsal database and a staging queue, prefix and render box")
    monkeypatch.setattr(live_aws.BaseClient, "_make_api_call", live_aws.BaseClient._make_api_call)
    monkeypatch.setenv("LIVE_PREFIX", f"{os.environ['LIVE_PREFIX']}/{uuid.uuid4().hex[:8]}")
    live_aws.limit()
    with postgres.connect() as connection:
        connection.execute("SET statement_timeout = 0; SET client_min_messages = warning")
        connection.execute("DROP SCHEMA IF EXISTS dapier_v1 CASCADE")
        connection.execute(f"SET dapier.render_role = '{RENDER}'")
        for name in ("schema", "journal", "queue", "service", "expiry", "alarms", "render"):
            connection.execute((HERE / f"{name}.sql").read_text())
        install_access(connection)
    create_key_file(tmp_path / "keys", "k1")
    sqs = boto3.client("sqs")
    assert left(sqs) == 0, "an earlier run left messages. They expire after an hour"
    yield boto3.client("s3"), sqs, tmp_path


@contextmanager
def running(folder, *services, queue_arn=""):
    """The real commands, each under its own database role."""
    box = os.environ["LIVE_BOX"]
    options = {"bridge": ("--queue-url", os.environ["LIVE_QUEUE_URL"], "--allow-consume"),
               "worker": ("--key-file", folder / "keys", "--health-file", folder / "worker.json"),
               "render_worker": ("--box", box, "--health-file", folder / "render.json")}
    roles = {**ROLES, "render_worker": RENDER}
    processes = {}
    try:
        for name in services:
            processes[name] = subprocess.Popen(
                [sys.executable, "-m", "tools.pg_rehearsal.live_aws", name, *map(str, options[name])],
                stderr=open(folder / f"{name}.log", "a"), env={
                    **os.environ, "PGOPTIONS": f"-c role={roles[name]}", "DAPIER_SKIP_CONFIG_DB": "1",
                    "INBOUND_EMAIL_QUEUE_ARN": queue_arn, "RENDER_ARTIFACTS_BUCKET": live_aws.BUCKET,
                    "MAIL_BUCKET": live_aws.BUCKET, "DAPIER_EMAIL_SENDER": "sender@example.com",
                    "HOOKS_BASE_URL": "https://dapier.example"})
        yield processes
        for process in processes.values():
            process.terminate()
        assert {name: process.wait(40) for name, process in processes.items()} == dict.fromkeys(processes, 0)
    finally:
        for process in processes.values():
            process.kill()
            process.wait()


def calls(folder, name):
    """What the guard logged: "called s3 GetObject" or "refused ses SendEmail"."""
    lines = [line.split(" ", 2)[-1] for line in (folder / f"{name}.log").read_text().splitlines()]
    return {line for line in lines if line.startswith(("called ", "refused "))}


def test_a_mail_becomes_a_document_through_real_sqs_and_s3(live):
    s3, sqs, folder = live
    event = f"mail:{uuid.uuid4().hex}"
    url, table = os.environ["LIVE_QUEUE_URL"], PgDynamo(postgres.connect).Table
    arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    email_from._write_policy(table("EmailFromTable"), email_from._route_id("receiver"),
                             {"mode": "allowlist", "addresses": ["allowed@example.com"]})
    publish({"id": "make-pdf", "enabled": True, "notify": [], "auto_pause_after": False,
             "trigger": {"connector": "email", "event": "message.received", "filters": {"route": {"equals": "receiver"}}},
             "actions": [{"id": "pdf", "type": "render_html_to_pdf", "input_field": "html"}]},
            table_ref=table("PublishedWorkflowsTable"))
    publish({"id": "pdf-made", "enabled": True, "notify": [], "auto_pause_after": False,
             # Only for the first document, or it would answer its own.
             "trigger": {"connector": "renderer", "event": "job.completed", "filters": {"job_id": {"equals": f"{event}:make-pdf:pdf"}}},
             "actions": [{"id": "again", "type": "render_html_to_pdf", "input_value": "<p>Checksum {checksum}</p>",
                          "output_key": "rendered/second.pdf"}]}, table_ref=table("PublishedWorkflowsTable"))

    mail = EmailMessage()
    mail["From"], mail["To"], mail["Subject"] = "allowed@example.com", "receiver@example.com", "Receipt"
    mail.set_content("Receipt 42")
    mail.add_alternative("<h1>Receipt 42</h1><p>Grüße, 12 €</p>", subtype="html")
    mail.add_attachment(b"a,b\n1,2\n", maintype="text", subtype="csv", filename="rows.csv")
    s3.put_object(Bucket=live_aws.BUCKET, Key="raw/mail", Body=mail.as_bytes())
    sqs.send_message(QueueUrl=url, MessageBody=json.dumps({
        "contract": "inbound-email", "version": 1, "event_id": event, "route": "receiver@example.com",
        "message_id": "<m@example.com>", "subject": "Receipt", "recipients": {"matched": ["receiver@example.com"]},
        "sender": {"header": "allowed@example.com", "addresses": ["allowed@example.com"]},
        "raw_mime": {"bucket": live_aws.BUCKET, "key": "raw/mail"}}),
        MessageAttributes={"Blob": {"DataType": "Binary", "BinaryValue": b"\0\xff"}})

    states = "SELECT jsonb_object_agg(queue || ' ' || state, n) FROM (SELECT queue, state, count(*) n FROM dapier_v1.queue_messages GROUP BY 1, 2) q"
    with running(folder, "bridge", "worker", "render_worker", queue_arn=arn) as services:
        until(lambda: scalar("SELECT count(*) = 2 FROM dapier_v1.queue_messages WHERE queue = 'RenderQueue' AND state = 'done'"),
              services.values(), 90)
        until(lambda: scalar("SELECT count(*) FROM dapier_v1.queue_messages WHERE state <> 'done'") == 0, services.values(), 60)
        print(scalar(states))

    from pypdf import PdfReader

    made = s3.get_object(Bucket=live_aws.BUCKET, Key=f"rendered/{event}.pdf")
    document = made["Body"].read()
    text = PdfReader(io.BytesIO(document)).pages[0].extract_text()
    assert "Receipt 42" in text and "Grüße, 12 €" in text
    assert made["Metadata"]["render-job-id"] == f"{event}:make-pdf:pdf" and made["ContentType"] == "application/pdf"
    assert made["Metadata"]["sha256"] == hashlib.sha256(document).hexdigest()
    second = s3.get_object(Bucket=live_aws.BUCKET, Key="rendered/second.pdf")["Body"].read()
    assert made["Metadata"]["sha256"][:20] in PdfReader(io.BytesIO(second)).pages[0].extract_text()
    message, = postgres_row("SELECT body::jsonb FROM dapier_v1.queue_messages WHERE body LIKE %s AND queue = 'RenderQueue'", f'%"{event}:make-pdf:pdf", "input"%')
    attachment, = message["context"]["source_event"]["data"]["attachments"]
    kept = s3.get_object(**{name.title(): value for name, value in attachment["s3"].items()})["Body"].read()
    assert kept == b"a,b\n1,2\n" and attachment["checksum"] == f"sha256:{hashlib.sha256(kept).hexdigest()}"

    # What the bridge keeps of SQS's own fields: the sender AWS vouches for, and the queue.
    # Only the role before the colon decides about trust. Each client may have its own session.
    role = boto3.client("sts").get_caller_identity()["UserId"].split(":")[0]
    system, attributes = postgres_row("SELECT system_attributes, message_attributes FROM dapier_v1.queue_messages WHERE dedupe_key LIKE 'sqs:%'")
    assert system["SenderId"].split(":")[0] == role and system["eventSourceARN"] == arn and attributes["Blob"]["BinaryValue"] == "AP8="
    assert left(sqs) == 0
    for name in ("bridge", "worker", "render_worker"):
        found = calls(folder, name)
        print(name, sorted(found))
        assert found and not [line for line in found if line.startswith("refused ")]


def postgres_row(statement, *parameters):
    with postgres.connect() as connection:
        return connection.execute(statement, parameters or None).fetchone()


def test_the_bridge_survives_a_kill_and_a_stop_with_real_sqs(live):
    _, sqs, folder = live
    url, number = os.environ["LIVE_QUEUE_URL"], 30
    for n in range(number):
        sqs.send_message(QueueUrl=url, MessageBody=json.dumps({"n": n}))
    stored = lambda: scalar("SELECT count(*) FROM dapier_v1.queue_messages")  # noqa: E731
    began = time.monotonic()
    with running(folder, "bridge") as services:
        until(lambda: stored() >= 10, services.values())
        services["bridge"].send_signal(signal.SIGKILL)
        services["bridge"].wait()
        killed = stored()
        services.clear()
    with running(folder, "bridge") as services:
        # What the killed one held comes back after SQS's own visibility timeout, stored or not.
        until(lambda: stored() == number and left(sqs) == 0, services.values(), 60)
        print(f"{number} messages in {time.monotonic() - began:.1f} s, killed at {killed}")
        time.sleep(1)
        stopping = time.monotonic()
        services["bridge"].terminate()
        assert services["bridge"].wait(25) == 0
        print(f"stopped in {time.monotonic() - stopping:.1f} s, inside a long poll")
    assert scalar("SELECT count(DISTINCT body) = count(*) FROM dapier_v1.queue_messages")
