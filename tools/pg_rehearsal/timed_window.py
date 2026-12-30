"""The cutover window in real time, on synthetic rows: runbook steps 1 to 10 with a stopwatch.

prepare  build a baseline in PostgreSQL and the export files of a later second
run      freeze, wait, export, load, copy credentials, open, and clear the waiting messages

The commands under test are the real ones and use the real clock. AWS is replaced: its own
export time (--export-seconds), the file transfer (--copy-seconds) and its restore lag
(--restore-lag) are waits with the length given, and the report marks them. --speed shortens
all waits for a trial. Needs a scratch PostgreSQL on 127.0.0.1:55605 named dapier_window_rehearsal.
"""

import argparse
import base64
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import time

import boto3
import moto
import psycopg

from src.dapier import postgres
from src.dapier.postgres.bridge import SqsBridge
from src.dapier.postgres.credentials import create_key_file, load_codec
from src.dapier.postgres.table import PgDynamo
from src.dapier.triggers.published_workflows import publish

from . import credentials_copy, cutover_check, delta_apply, final_delta, import_snapshot as snapshot
from .freeze import FreezeError, WriterFreeze
from .import_snapshot import ACCOUNT, BUCKET, KEYS, REGION, SOURCES
from .scratch import ROLES, install_access, restricted
from .test_freeze import APPROVAL, AWS

DATABASE = "dapier_window_rehearsal"
HERE = Path(__file__).parent
SHARDS = 8
QUEUES = ("EventQueue", "RenderQueue", "DropboxQueue")
RENDER = "dapier_render_rehearsal"


# --- synthetic rows

def words(size=4_000_000):
    pick = random.Random(7)
    vocabulary = ["".join(pick.choices("abcdefghijklmnopqrstuvwxyz", k=pick.randint(3, 11))) for _ in range(3000)]
    return " ".join(pick.choices(vocabulary, k=size // 8))


def item(source, number, version, size, text):
    pick = random.Random(f"{source}/{number}/{version}")
    start = pick.randrange(len(text) - size - 1)
    row = {name: {"S": f"{name}-{number:08d}"} for name in KEYS[source] if name}
    return {**row, "version": {"N": str(version)}, "status": {"S": "succeeded"}, "expires_at": {"N": "4000000000"},
            "ok": {"BOOL": True}, "detail": {"M": {"text": {"S": text[start:start + size]}, "tags": {"L": [{"S": "a"}, {"NULL": True}]}}}}


def build(job):
    """One shard: rows of the baseline into PostgreSQL, rows of the freeze second into a file."""
    source, shard, spec, folder = job
    text = words()
    rows, size = spec["rows"], max(20, spec["bytes"] - 230)
    deleted, changed = spec.get("deleted", 0), spec.get("changed", 0)
    records, count = [], 0
    target = folder / source / f"{shard}.json.gz"
    with psycopg.connect(autocommit=True) as connection, gzip.open(target, "wb", compresslevel=6) as output:
        connection.execute("SET dapier.reverse_journal = 'off'")
        with connection.cursor().copy("COPY dapier_v1.items (source,pk,sk,item,nul_escaped) FROM STDIN") as copy:
            for number in range(shard, rows + spec.get("new", 0), SHARDS):
                before = item(source, number, 1, size, text) if number < rows else None
                after = before
                if number < deleted:
                    after = None
                elif number < deleted + changed or number >= rows:
                    after = item(source, number, 2, size, text)
                if before:
                    copy.write(snapshot.prepare(source, before, True)[1])
                if after:
                    output.write(json.dumps({"Item": after}).encode() + b"\n")
                    count += 1
                if after is not before:
                    keys = {name: (after or before)[name] for name in KEYS[source] if name}
                    records.append({"Keys": keys, **({"NewImage": after} if after else {}), **({"OldImage": before} if before else {})})
    with gzip.open(folder / source / f"delta-{shard}.json.gz", "wb") as output:
        for record in records:
            output.write(json.dumps(record).encode() + b"\n")
    return source, {str(target.name): count, f"delta-{shard}.json.gz": len(records)}


def prepare(args):
    sizes = json.loads(args.sizes.read_text())
    assert sizes.keys() == SOURCES
    for source in sizes:
        (args.folder / source).mkdir(parents=True)
    with postgres.connect() as connection:
        assert connection.info.dbname == DATABASE and connection.info.port == 55605
        connection.execute("SET statement_timeout = 0")
        connection.execute(f"SET dapier.render_role = '{RENDER}'")
        for name in ("schema", "journal", "queue", "service", "expiry", "alarms", "render"):
            connection.execute((HERE / f"{name}.sql").read_text())
        install_access(connection)
        connection.execute("""CREATE TABLE service_effects (effect text NOT NULL);
            CREATE TABLE service_attempts (effect text NOT NULL, pid integer NOT NULL);
            CREATE TABLE dapier_v1.snapshot_baseline (snapshot_time timestamptz, state text)""")
        connection.execute(f"GRANT SELECT, INSERT ON service_effects, service_attempts TO {ROLES['worker']}")
        # Real workflow rows, so that the opened service has something to match.
        for number in range(sizes["PublishedWorkflowsTable"]["rows"] // 2):
            publish({"id": f"flow-{number}", "enabled": number == 0, "notify": [], "auto_pause_after": False,
                     "trigger": {"connector": "webhook", "event": "request" if number == 0 else f"other-{number}"},
                     "actions": [{"id": "effect", "type": "service_fake"}]},
                    table_ref=PgDynamo(postgres.connect).Table("PublishedWorkflowsTable"))
        flows = connection.execute("SELECT item FROM dapier_v1.items WHERE source = 'PublishedWorkflowsTable'").fetchall()
        connection.execute("DELETE FROM dapier_v1.reverse_journal")
    with gzip.open(args.folder / "PublishedWorkflowsTable/0.json.gz", "wb") as output:
        output.writelines(json.dumps({"Item": row}).encode() + b"\n" for row, in flows)
    gzip.open(args.folder / "PublishedWorkflowsTable/delta-0.json.gz", "wb").close()
    counts = {source: {} for source in sizes}
    counts["PublishedWorkflowsTable"] = {"0.json.gz": len(flows), "delta-0.json.gz": 0}
    jobs = [(source, shard, spec, args.folder) for source, spec in sizes.items() if source != "PublishedWorkflowsTable"
            for shard in range(SHARDS)]
    with ProcessPoolExecutor(args.processes) as pool:
        for source, found in pool.map(build, sorted(jobs, key=lambda job: -job[2]["rows"] * job[2]["bytes"])):
            counts[source].update(found)
    (args.folder / "counts.json").write_text(json.dumps(counts))
    with postgres.connect() as connection:
        connection.execute("SET statement_timeout = 0")
        connection.execute("VACUUM ANALYZE dapier_v1.items")
        print("rows", connection.execute("SELECT count(*) FROM dapier_v1.items").fetchone()[0], "database",
              connection.execute("SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0])
    print("export files", sum(path.stat().st_size for path in args.folder.rglob("*.gz")), "bytes")


# --- AWS stand-ins

class Stack(AWS):
    """The fake stack of test_freeze.py with Dapier's tables and its longest function limit."""

    def __init__(self, longest):
        super().__init__()
        self.reserved.update({"rehearsal-EmailIngressFunction-A1": None, "rehearsal-AlarmNotifyFunction-B2": None, "backup": None})
        self.longest = longest

    def list_stack_resources(self, NextToken=None, **_):
        return {"StackResourceSummaries": [
            *({"ResourceType": "AWS::Lambda::Function", "PhysicalResourceId": name} for name in self.reserved),
            *({"ResourceType": "AWS::DynamoDB::Table", "PhysicalResourceId": f"dapier-{name}-ABC123"} for name in KEYS),
            {"ResourceType": "AWS::Events::Rule", "PhysicalResourceId": "fixed"}]}

    def get_function_configuration(self, FunctionName):
        found = super().get_function_configuration(FunctionName)
        return {**found, "Timeout": self.longest} if FunctionName == "backup" else found


class Exports:
    """The export API: the prepared files under real names, complete after the given time."""

    def __init__(self, folder, target, clock, lag, seconds):
        self.folder, self.target, self.clock, self.lag, self.seconds = folder, target, clock, lag, seconds
        self.counts = json.loads((folder / "counts.json").read_text())
        self.made = {}

    def describe_continuous_backups(self, TableName):
        latest = datetime.fromtimestamp(self.clock() - self.lag, timezone.utc)
        return {"ContinuousBackupsDescription": {"PointInTimeRecoveryDescription": {"LatestRestorableDateTime": latest}}}

    def export_table_to_point_in_time(self, *, TableArn, S3Prefix, ClientToken, ExportType, ExportTime=None,
                                      IncrementalExportSpecification=None, **_):
        if ClientToken in self.made:
            return {"ExportDescription": self.made[ClientToken]}
        source, full = S3Prefix.rsplit("/", 1)[-1], ExportType == "FULL_EXPORT"
        number = hashlib.md5(S3Prefix.encode()).hexdigest()[:14] + "-window"
        root, arn = f"{S3Prefix}/AWSDynamoDB/{number}/", f"{TableArn}/export/{number}"
        (self.target / root / "data").mkdir(parents=True)
        parts = []
        for name, count in self.counts[source].items():
            if name.startswith("delta-") != full and count:
                key = f"{root}data/{name}"
                data = (self.folder / source / name).read_bytes()
                os.link(self.folder / source / name, self.target / key)
                parts.append({"dataFileS3Key": key, "itemCount": count,
                              "md5Checksum": base64.b64encode(hashlib.md5(data).digest()).decode()})
        total = sum(part["itemCount"] for part in parts)
        window = IncrementalExportSpecification or {}
        summary = {"exportArn": arn, "tableArn": TableArn, "itemCount": total, "s3Bucket": BUCKET, "s3Prefix": S3Prefix,
                   "manifestFilesS3Key": root + "manifest-files.json", "exportType": ExportType, "outputFormat": "DYNAMODB_JSON",
                   "exportTime": ExportTime and ExportTime.isoformat(),
                   **{name[0].lower() + name[1:]: window[name].isoformat() for name in ("ExportFromTime", "ExportToTime") if name in window}}
        for name, payload in (("manifest-summary", json.dumps(summary)), ("manifest-files", "\n".join(map(json.dumps, parts)))):
            (self.target / f"{root}{name}.json").write_text(payload)
            (self.target / f"{root}{name}.md5").write_bytes(base64.b64encode(hashlib.md5(payload.encode()).digest()))
        self.made[ClientToken] = {
            "ExportArn": arn, "ExportManifest": root + "manifest-summary.json", "TableArn": TableArn, "S3Prefix": S3Prefix,
            "ItemCount": total, "ExportTime": ExportTime, "asked": self.clock()}
        return {"ExportDescription": self.made[ClientToken]}

    def describe_export(self, ExportArn):
        found, = (made for made in self.made.values() if made["ExportArn"] == ExportArn)
        return {"ExportDescription": {**found, "ExportStatus": "COMPLETED" if self.clock() - found["asked"] >= self.seconds
                                      else "IN_PROGRESS"}}


class Credentials(credentials_copy.ScanFixture):
    def __init__(self, number):
        self.items = {"CredentialsTable": [
            {"credential_id": {"S": f"oauth#{n}"}, "provider": {"S": "p"}, "version": {"N": "1"}, "updated_at": {"S": "t"},
             "value": {"M": {"token": {"S": f"synthetic-{n}"}}}} for n in range(number)]}
        for source in ("DeviceSessionsTable", "ApiTokensTable"):
            self.items[source] = [{KEYS[source][0]: {"S": f"{n:064d}"}} for n in range(number)]

    def scan(self, *, TableName, **_):
        return {"Items": self.items[TableName]}


# --- the window

class Stopwatch:
    def __init__(self, clock):
        self.clock, self.steps, self.started = clock, [], clock()

    @contextmanager
    def step(self, name, kind="measured"):
        began = self.clock()
        yield
        self.add(name, began - self.started, self.clock() - began, kind)

    def add(self, name, at, seconds, kind):
        self.steps.append({"step": name, "at": round(at, 1), "seconds": round(seconds, 1), "kind": kind})
        print(f"{at / 60:6.1f} min  {seconds:8.1f} s  {kind:9} {name}", flush=True)


def gate(name, **options):
    failed = [found for found in cutover_check.run(name, postgres.connect, roles=[RENDER, *ROLES.values()], **options) if not found["ok"]]
    assert not failed, failed


def service(folder, module, role, *options, staging=False):
    command = ["tools.pg_rehearsal.staging", module, "--adapter", "tools.pg_rehearsal.test_worker_service"] if staging else [
        f"src.dapier.postgres.{module}"]
    return subprocess.Popen(
        [sys.executable, "-m", *command, *map(str, options)], stderr=open(folder / f"{module}.log", "w"), env={
            **os.environ, "PGOPTIONS": f"-c role={ROLES[role]}", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_ENDPOINT_URL": "http://127.0.0.1:9", "AWS_EC2_METADATA_DISABLED": "true", "AWS_MAX_ATTEMPTS": "1",
            "AWS_DEFAULT_REGION": REGION, "DAPIER_EMAIL_SENDER": "sender@example.com", "HOOKS_BASE_URL": "https://dapier.example"})


def until(done, services=(), timeout=300, pause=0.1):
    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, "not reached in time"
        assert all(process.poll() is None for process in services), "a service stopped"
        time.sleep(pause)


def scalar(statement):
    with postgres.connect() as connection:
        return connection.execute(statement).fetchone()[0]


def run(args):
    real = time.time()
    clock = lambda: real + (time.time() - real) * args.speed  # noqa: E731
    nap = lambda seconds: time.sleep(seconds / args.speed)  # noqa: E731
    target = args.folder / f"window-{int(real)}"
    target.mkdir()
    os.environ["DAPIER_EXPORT_FOLDER"] = str(target)
    credentials_copy.DB_NAME = DATABASE
    create_key_file(target / "keys", "k1")
    codec = load_codec(target / "keys")
    start = datetime.fromtimestamp(int(real - args.baseline_hours * 3600), timezone.utc)
    with postgres.connect() as connection:
        connection.execute("DELETE FROM dapier_v1.snapshot_baseline")
        connection.execute("INSERT INTO dapier_v1.snapshot_baseline VALUES (%s, 'verified')", (start,))
    gate("ready", now=datetime.fromtimestamp(real, timezone.utc))

    with moto.mock_aws():
        sqs = boto3.client("sqs", region_name=REGION, aws_access_key_id="testing", aws_secret_access_key="testing")
        urls = {name: sqs.create_queue(QueueName=name)["QueueUrl"] for name in QUEUES}
        stack = Stack(args.longest)
        stack.state = target / "freeze.json"
        control = WriterFreeze(lambda name: stack, "rehearsal", stack.state, region=REGION, clock=clock)
        exports = Exports(args.folder, target, clock, args.restore_lag, args.export_seconds)
        watch = Stopwatch(clock)
        with watch.step("1 freeze"):
            fenced = control.run("freeze", **APPROVAL)["fenced_at"]
        # Work that was running writes until shortly before the limit.
        stack.write_minute = fenced + args.longest - 60
        for number in range(args.messages):
            sqs.send_message(QueueUrl=urls["EventQueue"], MessageBody=json.dumps({
                "id": f"waited-{number}", "connector": "webhook", "event": "request", "data": {"fixture_id": f"waited-{number}"}}))
        with watch.step("2 verify until it returns the freeze second", "real wait"):
            while True:
                try:
                    second = control.run("verify")["freeze_second"]
                    break
                except FreezeError:
                    nap(10)
        end = datetime.fromtimestamp(second, timezone.utc)
        watch.add("  of it: until the freeze second itself", 0, second - watch.started, "real wait")
        arns = final_delta.tables(stack.state)
        with watch.step("3 request the exports, once the second can be restored"):
            while True:
                try:
                    jobs = final_delta.request(exports, arns, start, end)
                    break
                except snapshot.ImportRejected as error:
                    assert str(error) == "freeze-second-not-restorable-yet"
                    nap(5)
        with watch.step("4 exports run in AWS", "modelled"):
            while not (found := final_delta.describe(exports, jobs))[1]:
                nap(5)
        with watch.step("4 copy the files to the loading host", "modelled"):
            nap(args.copy_seconds)

        marks, compared = [], []
        apply_delta, readback = final_delta.apply_delta, delta_apply.readback

        def marked(*positional, **options):
            marks.append(time.monotonic())
            return apply_delta(*positional, **options)

        def timed(*positional, **options):
            began = time.monotonic()
            try:
                return readback(*positional, **options)
            finally:
                compared.append(time.monotonic() - began)

        final_delta.apply_delta, delta_apply.readback = marked, timed
        at, began = clock() - watch.started, time.monotonic()
        with postgres.connect() as connection:
            wal = connection.execute(snapshot.WAL_LSN).fetchone()[0]
            report = final_delta.apply(connection, found[0], end)
            wal = connection.execute(snapshot.WAL_LSN).fetchone()[0] - wal
        done = time.monotonic()
        watch.add("5 digest the full export", at, marks[0] - began, "measured")
        watch.add("5 apply the changes", at + marks[0] - began, done - marks[0] - sum(compared), "measured")
        watch.add("5 compare every row", at + done - began - sum(compared), sum(compared), "measured")
        with watch.step("6 copy the credential tables, twice"):
            for _ in range(2):
                credentials_copy.copy_credentials(Credentials(args.credentials), postgres.connect, codec, execute=True)
        with watch.step("7 verify the freeze again"):
            assert control.run("verify")["freeze_second"] == second
        with watch.step("8 gate: open"):
            gate("open", freeze_second=end, codec=codec)
        closed = clock() - watch.started

        services = []
        keys = ("--key-file", target / "keys")
        try:
            with watch.step("9 start the services until the API answers"):
                services += [service(target, "worker", "worker", *keys, "--health-file", target / "health.json", staging=True),
                             service(target, "worker_calls", "worker", *keys, "--socket", target / "calls", "--allow-uid", os.getuid(), staging=True),
                             service(target, "scheduler", "scheduler"), service(target, "jobs", "jobs", *keys),
                             service(target, "api_server", "api", *keys, "--port", args.port)]

                def answers():
                    try:
                        connection = http.client.HTTPConnection("127.0.0.1", args.port, timeout=5)
                        connection.request("GET", "/health")
                        return connection.getresponse().status == 200
                    except OSError:
                        return False

                until(answers, services)
            watch.add("API refused, from freeze to first answer", 0, clock() - watch.started, "total")
            with watch.step(f"9 bridge {args.messages} waiting messages"):
                receive = sqs.receive_message
                sqs.receive_message = lambda **request: receive(**{**request, "WaitTimeSeconds": 0})
                bridge = SqsBridge(sqs, restricted(postgres.connect, "bridge"), urls["EventQueue"], allow_consume=True)
                while bridge.poll_once():
                    pass
            with watch.step("9 worker finishes them"):
                until(lambda: scalar("SELECT count(*) FROM service_effects") >= args.messages, services)
            with watch.step("10 release the mail intake"):
                assert len(control.run("release", **APPROVAL)["released"]) == 2
            until(lambda: scalar("SELECT count(*) FROM dapier_v1.schedule_occurrences WHERE rule = 'job:clean-up' AND state = 'done'"), services)
        finally:
            for process in services:
                process.terminate()
            codes = [process.wait(60) for process in services]
        assert codes == [0] * len(services), codes
        assert scalar("SELECT count(DISTINCT effect) = count(*) FROM service_effects")
    result = {"rows": sum(row[2] for row in report.values()), "written": sum(row[0] for row in report.values()),
              "deleted": sum(row[1] for row in report.values()), "wal_bytes": wal, "speed": args.speed,
              "freeze_to_open_gate_seconds": round(closed, 1), "messages": args.messages, "steps": watch.steps}
    args.report.write_text(json.dumps(result, indent=1))
    print(json.dumps({name: value for name, value in result.items() if name != "steps"}))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("prepare", "run"))
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--sizes", type=Path, help='per table: {"rows", "bytes", "new", "changed", "deleted"}')
    parser.add_argument("--processes", type=int, default=8)
    parser.add_argument("--report", type=Path, default=Path("window.json"))
    parser.add_argument("--speed", type=float, default=1)
    parser.add_argument("--longest", type=int, default=900, help="longest function limit in the stack")
    parser.add_argument("--restore-lag", type=int, default=300)
    parser.add_argument("--export-seconds", type=int, default=167)
    parser.add_argument("--copy-seconds", type=int, default=60)
    parser.add_argument("--baseline-hours", type=float, default=20)
    parser.add_argument("--messages", type=int, default=500)
    parser.add_argument("--credentials", type=int, default=50)
    parser.add_argument("--port", type=int, default=18080)
    args = parser.parse_args()
    args.folder = args.folder.resolve()
    {"prepare": prepare, "run": run}[args.command](args)


if __name__ == "__main__":
    main()
