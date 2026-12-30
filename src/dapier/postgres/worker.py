"""Run the queue handlers on a Linux host: EventQueue or DropboxQueue, one per process.

Each message gets its own process with a time limit. The supervisor claims, settles and
reports. A crash or a kill leaves the message to its lease, as on SQS.
"""

import argparse
from collections import Counter
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib
import json
import logging
import os
from pathlib import Path
import signal
import tempfile
import time

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import Steady, connect, install, log_to_stderr, open_key_file
from .credentials import KeyFileError

logger = logging.getLogger(__name__)
LEASE_SECONDS = 900
HANDLERS = {"EventQueue": ("src.dapier.engine.worker", 900),
            "DropboxQueue": ("src.dapier.triggers.intake.dropbox_resolver", 600)}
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


def event_for(row, *, queue_arn):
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
            "SenderId": "",  # the message brings its own, or nothing trusts it
            "SentTimestamp": str(int(row["enqueued_at"].timestamp() * 1000)),
            **{name: value for name, value in system.items() if name != "eventSourceARN"},
            "ApproximateReceiveCount": str(row["receive_count"]),
        },
        "messageAttributes": attributes,
    }]}


def serve_from_postgres(codec, connect):
    """Tables and queue in PostgreSQL, for a process that is the worker itself."""
    # With either switch set it would call itself.
    os.environ.pop("WORKER_FUNCTION_ARN", None)
    os.environ.pop("WORKER_RPC_SOCKET", None)
    install(codec, connect)


def run_job(row, parent, deadline, prepare, queue_arn, codec=None, queue="EventQueue"):
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:  # PR_SET_PDEATHSIG
        os._exit(HANDLER_EXCEPTION)
    signal.setitimer(signal.ITIMER_REAL, max(0.000001, deadline - time.monotonic()))
    try:
        event = event_for(row, queue_arn=queue_arn)
        steady = Steady(connect)
        with steady.connection() as connection:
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
            serve_from_postgres(codec, steady.connection)
            if prepare:
                prepare(connection)
            result = importlib.import_module(HANDLERS[queue][0]).handler(event, None)
        code = BATCH_FAILURE if result.get("batchItemFailures") else 0
    except RefusedTick:
        code = REFUSED_TICK
    except BaseException as error:
        # The text of an error can hold a token or an address.
        logger.error("%s job failed: %s", queue, type(error).__name__)
        code = HANDLER_EXCEPTION
    os._exit(code)


@dataclass
class Job:
    row: dict
    deadline: float


class Supervisor:
    """``prepare(connection)`` runs in each job before the handler. Staging replaces AWS there."""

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
                 prepare=None, interval=0.1, queue_arn="", codec=None, queue="EventQueue"):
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
        self.prepare = prepare
        self.codec = codec
        self.queue_arn = queue_arn
        self.active = {}
        self.finished = []  # Kept until PostgreSQL has them.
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
        run_job(row, parent, deadline, self.prepare, self.queue_arn, self.codec, self.queue)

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
        self.finished += self._reap(now)
        self._settle(self.finished)
        self.finished = []
        if self.stopping is None and len(self.active) < self.jobs:
            self._settle(self._claim())
        if now >= self.next_health:
            self._health(now)

    def run(self):
        handlers = {sig: signal.signal(sig, self.stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            while self.stopping is None or self.active:
                try:
                    self.step()
                except psycopg.Error as error:
                    # Running jobs go on. What cannot be settled in time comes back by its lease.
                    logger.warning("worker retries after %s", type(error).__name__)
                    time.sleep(1)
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


def main(argv=None, **options):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--health-file", required=True, type=Path)
    parser.add_argument("--queue", choices=list(HANDLERS), default="EventQueue")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--grace", type=float, default=30)
    parser.add_argument("--source-slots", type=json.loads, help='JSON object such as {"bridge": 2}')
    parser.add_argument("--key-file", required=True, type=Path, help="every stored credential must open with it")
    args = vars(parser.parse_args(argv))
    # Inbound mail is trusted only from this queue. Bridged messages carry its ARN.
    queue_arn = os.environ.get("INBOUND_EMAIL_QUEUE_ARN", "")
    if args["queue"] == "EventQueue" and not queue_arn:
        parser.error("INBOUND_EMAIL_QUEUE_ARN is not set")
    log_to_stderr()
    try:
        codec = open_key_file(args.pop("key_file"))
        Supervisor(**args, codec=codec, queue_arn=queue_arn, **options).run()
    except KeyFileError as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"Worker supervisor stopped ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
