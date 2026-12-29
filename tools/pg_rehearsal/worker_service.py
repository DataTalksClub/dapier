"""Linux staging supervisor for the real Dapier EventQueue handler."""

import argparse
from collections import Counter
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import importlib
import json
import logging
import os
from pathlib import Path
import signal
import tempfile
import time

import boto3
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .credential_store import CredentialDynamo, KeyFileError, check, load_codec
from .pg_table import KEYS, PgDynamo


LEASE_SECONDS = 900
HANDLERS = {"EventQueue": ("src.dapier.engine.worker", 900),
            "DropboxQueue": ("src.dapier.triggers.intake.dropbox_resolver", 600)}
QUEUE_ARN = "arn:aws:sqs:eu-west-1:000000000000:staging-events"
SENDER_ID = "AROA_STAGING:worker"
ATTRIBUTE_NAMES = {
    "StringValue": "stringValue",
    "DataType": "dataType",
    "BinaryValue": "binaryValue",
    "StringListValues": "stringListValues",
    "BinaryListValues": "binaryListValues",
}
SOURCES = ("bridge", "scheduler", "local")
BATCH_FAILURE = 10
HANDLER_EXCEPTION = 11
REFUSED_TICK = 12


class RefusedTick(ValueError):
    pass


def event_for(row, *, queue_arn, sender_id):
    body = row["body"]
    key = row["dedupe_key"] or ""
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    kind = payload.get("trigger") if isinstance(payload, dict) else None
    if key.startswith("tick:") or kind in ("poll", "schedule"):
        if kind in ("poll", "schedule"):
            target = payload.get(f"{kind}_id")
            due = payload.get("time")
            if (isinstance(target, str) and target and isinstance(due, str) and due
                    and payload.keys() == {"trigger", f"{kind}_id", "time"}
                    and key == f"tick:dapier-{kind}-{target}:{due}"):
                return payload
        raise RefusedTick("Missing scheduler origin or malformed tick")

    system = row["system_attributes"]
    attributes = {
        name: {ATTRIBUTE_NAMES[field]: value for field, value in attr.items()}
        for name, attr in row["message_attributes"].items()
    }
    return {"Records": [{
        "messageId": str(row["id"]),
        "receiptHandle": str(row["lease_token"]),
        "body": body,
        "eventSource": "aws:sqs",
        "eventSourceARN": system.get("eventSourceARN", "" if key.startswith("sqs:") else queue_arn),
        "attributes": {
            "SenderId": "" if key.startswith("sqs:") else sender_id,
            "SentTimestamp": str(int(row["enqueued_at"].timestamp() * 1000)),
            **{name: value for name, value in system.items() if name != "eventSourceARN"},
            "ApproximateReceiveCount": str(row["receive_count"]),
        },
        "messageAttributes": attributes,
    }]}


def connect():
    # An explicit value replaces PGOPTIONS, which can select the service's role.
    options = "-c statement_timeout=3000 -c lock_timeout=1500 " + os.environ.get("PGOPTIONS", "")
    return psycopg.connect(connect_timeout=3, autocommit=True, options=options)


class LocalSqs:
    def __init__(self, connection, queue_urls, queue_arn, sender_id):
        self.connection = connection
        self.queue_urls = queue_urls
        self.queue_arn = queue_arn
        self.sender_id = sender_id

    def send_message(self, *, QueueUrl, MessageBody, MessageAttributes=None, DelaySeconds=0):
        queue = self.queue_urls[QueueUrl]
        system = {"SenderId": self.sender_id}
        if queue == "EventQueue":
            system["eventSourceARN"] = self.queue_arn
        message, = self.connection.execute(
            "SELECT dapier_v1.queue_send(%s,%s,%s,%s,NULL,%s)",
            (queue, MessageBody, Jsonb(MessageAttributes or {}), DelaySeconds, Jsonb(system)),
        ).fetchone()
        return {"MessageId": str(message)}


def install_aws(connection, adapter, queue_arn, sender_id, codec=None):
    from botocore.session import Session

    for table in KEYS:
        env = "TRIGGER_INBOX_TABLE" if table == "TriggerInboxTable" else "".join(
            ("_" if i and char.isupper() else "") + char.upper() for i, char in enumerate(table)
        )
        os.environ[env] = table
    os.environ["DAPIER_SKIP_CONFIG_DB"] = "1"
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    os.environ["INBOUND_EMAIL_QUEUE_ARN"] = queue_arn
    # This process is the worker. With either switch set it would call itself.
    os.environ.pop("WORKER_FUNCTION_ARN", None)
    os.environ.pop("WORKER_RPC_SOCKET", None)
    os.environ.setdefault("EMAIL_PUBLISHER_ROLE_IDS", sender_id.split(":")[0])

    @contextmanager
    def reuse_connection():
        yield connection

    from src.dapier import store

    os.environ[store.SETTING] = "postgres"
    store.use(CredentialDynamo(reuse_connection, codec) if codec else PgDynamo(reuse_connection))
    for name in ("EVENT_QUEUE_URL", "RENDER_QUEUE_URL", "DROPBOX_QUEUE_URL"):
        os.environ.setdefault(name, {"EVENT_QUEUE_URL": "EventQueue", "RENDER_QUEUE_URL": "RenderQueue",
                                    "DROPBOX_QUEUE_URL": "DropboxQueue"}[name])
    sqs = LocalSqs(connection, {
        os.environ["EVENT_QUEUE_URL"]: "EventQueue",
        os.environ["RENDER_QUEUE_URL"]: "RenderQueue",
        os.environ["DROPBOX_QUEUE_URL"]: "DropboxQueue",
    }, queue_arn, sender_id)
    clients = {}

    def client(service_name, *args, **kwargs):
        if service_name == "sqs":
            return sqs
        try:
            return clients[service_name]
        except KeyError:
            raise RuntimeError(f"Unconfigured staging AWS client: {service_name}") from None

    def resource(service_name, *args, **kwargs):
        raise RuntimeError(f"Unconfigured staging AWS resource: {service_name}")

    boto3.client = client
    boto3.resource = resource
    # Session methods need to consume self. Direct botocore construction is
    # rejected so it cannot load credentials or build a real AWS client.
    boto3.Session.client = lambda _, service_name, *a, **kw: client(service_name, *a, **kw)
    boto3.Session.resource = lambda _, service_name, *a, **kw: resource(service_name, *a, **kw)

    def reject_botocore(*args, **kwargs):
        raise RuntimeError("Direct botocore client construction is blocked in staging")

    Session.create_client = reject_botocore
    if adapter:
        clients.update(importlib.import_module(adapter).install(connection))


def isolate_network():
    """Only the already-open PostgreSQL socket remains usable in a job."""
    seccomp = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    context = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("Could not initialize staging seccomp")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        for name in (b"socket", b"connect", b"io_uring_setup"):
            syscall = seccomp.seccomp_syscall_resolve_name(name)
            if seccomp.seccomp_rule_add(context, deny, syscall, 0) != 0:
                raise RuntimeError("Could not configure staging seccomp")
        if seccomp.seccomp_load(context) != 0:
            raise RuntimeError("Could not apply staging seccomp")
    finally:
        seccomp.seccomp_release(context)


def run_job(row, parent, deadline, adapter, queue_arn, sender_id, codec=None, queue="EventQueue"):
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:  # PR_SET_PDEATHSIG
        os._exit(HANDLER_EXCEPTION)
    signal.setitimer(signal.ITIMER_REAL, max(0.000001, deadline - time.monotonic()))
    try:
        event = event_for(row, queue_arn=queue_arn, sender_id=sender_id)
        with connect() as connection:
            if "Records" not in event:
                kind = event["trigger"]
                rule = f"dapier-{kind}-{event[f'{kind}_id']}"
                try:
                    due = datetime.fromisoformat(event["time"])
                except ValueError:
                    raise RefusedTick("Invalid scheduler time") from None
                if due.tzinfo is None or connection.execute(
                    "SELECT 1 FROM dapier_v1.schedule_occurrences "
                    "WHERE rule = %s AND due_at = %s AND state = 'done'", (rule, due),
                ).fetchone() is None:
                    raise RefusedTick("No committed scheduler occurrence")
            isolate_network()
            logging.disable(logging.CRITICAL)
            install_aws(connection, adapter, queue_arn, sender_id, codec)
            result = importlib.import_module(HANDLERS[queue][0]).handler(event, None)
        code = BATCH_FAILURE if result.get("batchItemFailures") else 0
    except RefusedTick:
        code = REFUSED_TICK
    except BaseException:
        code = HANDLER_EXCEPTION
    os._exit(code)


@dataclass
class Job:
    row: dict
    deadline: float


class Supervisor:
    LEASE = LEASE_SECONDS
    ACK = "SELECT dapier_v1.queue_ack(%s,%s)"
    NACK = "SELECT dapier_v1.queue_nack(%s,%s,%s,%s)"
    HEALTH = """
        SELECT EXTRACT(EPOCH FROM clock_timestamp() - min(enqueued_at)
                 FILTER (WHERE state IN ('ready', 'leased') AND visible_at <= statement_timestamp())),
               count(*) FILTER (WHERE state = 'dead')
        FROM dapier_v1.queue_messages WHERE queue = %(queue)s
    """

    def __init__(self, *, health_file, jobs=4, source_slots=None, timeout=300, grace=30,
                 adapter=None, interval=0.1, queue_arn=QUEUE_ARN, sender_id=SENDER_ID, codec=None, queue="EventQueue"):
        self.queue = queue
        if queue != "EventQueue":
            self.LEASE = HANDLERS[queue][1]
        max_slots = max(1, jobs - 1)
        if jobs < 1 or not 0 < timeout <= 300 or not 0 <= grace < self.LEASE or interval <= 0:
            raise ValueError("Invalid job count, timeout, grace or interval")
        self.slots = {source: max_slots for source in SOURCES}
        if source_slots:
            if source_slots.keys() - self.slots.keys() or any(
                not 1 <= limit <= max_slots for limit in source_slots.values()
            ):
                raise ValueError("Source limits must leave a slot for other sources")
            self.slots.update(source_slots)
        self.health_file = Path(health_file)
        self.jobs = jobs
        self.timeout = timeout
        self.grace = grace
        self.interval = interval
        self.adapter = adapter
        self.codec = codec
        self.queue_arn = queue_arn
        self.sender_id = sender_id
        self.active = {}
        self.last_claim = None
        self.stopping = None
        self.next_health = 0

    def stop(self, *_):
        if self.stopping is None:
            self.stopping = time.monotonic() + self.grace

    def _messages(self, cursor, slots):
        if self.queue != "EventQueue":
            return cursor.execute("SELECT *, 'local' AS source FROM dapier_v1.queue_claim(%s,%s)",
                                  (self.queue, self.jobs - len(self.active))).fetchall()
        return cursor.execute(
            "SELECT message.*, dapier_v1.event_queue_source(message.dedupe_key) AS source "
            "FROM dapier_v1.event_queue_claim(%s,%s) AS message",
            (self.jobs - len(self.active), Jsonb(slots)),
        ).fetchall()

    def _run_job(self, row, parent, deadline):
        run_job(row, parent, deadline, self.adapter, self.queue_arn, self.sender_id, self.codec, self.queue)

    def _claim(self):
        used = Counter(job.row["source"] for job in self.active.values())
        slots = {source: limit - used[source] for source, limit in self.slots.items()}
        before = time.monotonic()
        with connect() as connection, connection.cursor(row_factory=dict_row) as cursor:
            rows = self._messages(cursor, slots)
        if rows:
            self.last_claim = datetime.now(timezone.utc).isoformat()
        parent = os.getpid()
        requeue = []
        for row in rows:
            if self.stopping is not None:
                requeue.append((row, 0, "supervisor stopping"))
                continue
            deadline = min(time.monotonic() + self.timeout, before + self.LEASE)
            try:
                pid = os.fork()
            except OSError:
                requeue.append((row, 0, "job start failed"))
                continue
            if pid == 0:
                self._run_job(row, parent, deadline)
            self.active[pid] = Job(row, deadline)
        return requeue

    def _reap(self, now):
        finished = []
        killed = {}
        for pid, job in list(self.active.items()):
            ready, status = os.waitpid(pid, os.WNOHANG)
            if ready:
                code = os.waitstatus_to_exitcode(status)
                reason = {0: None, BATCH_FAILURE: "handler batch failure",
                          HANDLER_EXCEPTION: "handler exception", REFUSED_TICK: "refused tick",
                          -signal.SIGALRM: "job timed out"}
                finished.append((job.row, None, reason.get(code, "job crashed")))
                del self.active[pid]
            elif self.stopping is not None and now >= self.stopping:
                killed[pid] = (job.row, 0, "shutdown grace expired")
            elif now >= job.deadline:
                killed[pid] = (job.row, None, "job timed out")

        # Signal the entire overdue set before reaping or making any visible.
        for pid in killed:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for pid, outcome in killed.items():
            os.waitpid(pid, 0)
            finished.append(outcome)
            del self.active[pid]
        return finished

    def _settle(self, finished):
        if not finished:
            return
        with connect() as connection, connection.transaction(), connection.pipeline():
            for row, delay, error in finished:
                identity = (row["id"], row["lease_token"])
                if error is None:
                    connection.execute(self.ACK, identity)
                else:
                    connection.execute(self.NACK, (*identity, delay, error))

    def _health(self, now):
        with connect() as connection:
            age, dead = connection.execute(self.HEALTH, {"queue": self.queue}).fetchone()
        status = {
            "running_jobs": len(self.active),
            "jobs_by_source": dict(Counter(job.row["source"] for job in self.active.values())),
            "last_claim_at": self.last_claim,
            "oldest_visible_message_age_seconds": float(age) if age is not None else None,
            "dlq_count": dead,
        }
        with tempfile.NamedTemporaryFile(mode="w", dir=self.health_file.parent, delete=False) as output:
            json.dump(status, output)
        os.replace(output.name, self.health_file)
        self.next_health = now + 1

    def step(self):
        now = time.monotonic()
        self._settle(self._reap(now))
        if self.stopping is None and len(self.active) < self.jobs:
            self._settle(self._claim())
        if now >= self.next_health:
            self._health(now)

    def run(self):
        handlers = {sig: signal.signal(sig, self.stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            while self.stopping is None or self.active:
                self.step()
                if self.stopping is None or self.active:
                    time.sleep(self.interval)
            self._health(time.monotonic())
        finally:
            # Unexpected supervisor errors leave unacknowledged leases for recovery.
            for pid in self.active:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.waitpid(pid, 0)
            for sig, previous in handlers.items():
                signal.signal(sig, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--health-file", required=True, type=Path)
    parser.add_argument("--queue", choices=list(HANDLERS), default="EventQueue")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--grace", type=float, default=30)
    parser.add_argument("--adapter", help="trusted Python module exposing install(connection) -> AWS client fakes")
    parser.add_argument("--source-slots", type=json.loads, help='JSON object such as {"bridge": 2}')
    parser.add_argument("--key-file", type=Path, help="credential key file; every stored credential must open")
    args = vars(parser.parse_args())
    key_file = args.pop("key_file")
    queue_arn = os.environ.get("INBOUND_EMAIL_QUEUE_ARN", QUEUE_ARN)
    sender_id = os.environ.get("DAPIER_STAGING_SENDER_ID", SENDER_ID)
    os.environ.setdefault("INBOUND_EMAIL_QUEUE_ARN", queue_arn)
    try:
        codec = load_codec(key_file) if key_file else None
        if codec:
            check(connect, codec)
        Supervisor(**args, codec=codec, queue_arn=queue_arn, sender_id=sender_id).run()
    except KeyFileError as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"Worker supervisor stopped ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
