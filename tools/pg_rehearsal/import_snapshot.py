"""Verify and load one full Dapier snapshot into the isolated rehearsal database."""

import argparse
import base64
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
import gzip
import hashlib
import json
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

import boto3
import psycopg
from psycopg import sql

KEYS = {
    "ExecutionsTable": ("execution_id", None),
    "TriggerInboxTable": ("inbox_id", None),
    "CursorsTable": ("cursor_id", None),
    "AuditTable": ("audit_id", None),
    "HostTasksTable": ("task_id", None),
    "GrantsTable": ("connection_id", "grantee"),
    "StorageTable": ("scope", "key"),
    "DeviceSessionsTable": ("pk", None),
    "DigestsTable": ("scope", "key"),
    "TaskUsageTable": ("month", "workflow_id"),
    "PaidApiUsageTable": ("month", "request_key"),
    "ConnectionsTable": ("connection_id", None),
    "CredentialsTable": ("credential_id", None),
    "EmailFromTable": ("id", None),
    "HookTriggersTable": ("hook_id", None),
    "ScheduleTriggersTable": ("schedule_id", None),
    "PollTriggersTable": ("poll_id", None),
    "PublishedWorkflowsTable": ("workflow_id", None),
    "ApiTokensTable": ("token_hash", None),
}
SOURCES = KEYS.keys() - {"CredentialsTable", "DeviceSessionsTable", "ApiTokensTable"}
ACCOUNT = "817685572750"
REGION = "eu-west-1"
BUCKET = "dapier-backups-" + ACCOUNT
PREFIX = "sandbox-staging/track5"
MARK = "\ue000"
ESCAPE = re.compile(MARK + "([E0]?)")


# The rehearsal copy, and production, which takes only the paced load.
TARGETS = ("dapier_rehearsal", "dapier")


class ImportRejected(Exception):
    """Fixed diagnostic codes safe to print."""


def require(ok, code):
    if not ok:
        raise ImportRejected(code)


def exports(ddb, lines, table_prefix):
    pairs = [json.loads(line) for line in lines]
    require(len(pairs) == len(SOURCES) and set(dict(pairs)) == SOURCES, "source-set")
    for source, arn in pairs:
        table = f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{table_prefix}{source}"
        require(re.fullmatch(re.escape(table) + r"-[A-Za-z0-9]+/export/[A-Za-z0-9-]+", arn),
                "export-arn")
    with ThreadPoolExecutor(4) as pool:
        descriptions = list(pool.map(
            lambda pair: ddb.describe_export(ExportArn=pair[1])["ExportDescription"], pairs
        ))
    require(len({desc["ExportTime"] for desc in descriptions}) == 1, "mixed-snapshots")
    for (source, arn), desc in zip(pairs, descriptions, strict=True):
        expected_prefix = f"{PREFIX}/{int(desc['ExportTime'].timestamp())}/{source}"
        require(desc["ExportArn"] == arn and desc["TableArn"] == arn.split("/export/")[0],
                "export-table")
        require(desc["S3Bucket"] == BUCKET and desc["S3Prefix"] == expected_prefix,
                "export-location")
        require(desc["ExportType"] == "FULL_EXPORT" and desc["ExportFormat"] == "DYNAMODB_JSON",
                "export-format")
    return dict(zip((source for source, _ in pairs), descriptions, strict=True))


def get(s3, key):
    require(key.startswith(PREFIX + "/"), "object-prefix")
    return s3.get_object(Bucket=BUCKET, Key=key, ExpectedBucketOwner=ACCOUNT)["Body"]


def read(s3, key):
    with get(s3, key) as body:
        return body.read()


def checksum_matches(digest, checksum):
    return checksum in {digest.hex().encode(), base64.b64encode(digest)}


def manifest_data(s3, root, name):
    payload = read(s3, f"{root}{name}.json")
    try:
        checksum = read(s3, f"{root}{name}.md5").strip()
    except s3.exceptions.NoSuchKey:
        checksum = read(s3, f"{root}{name}.checksum").strip()
    require(checksum_matches(hashlib.md5(payload, usedforsecurity=False).digest(), checksum),
            "manifest-checksum")
    return payload


def manifests(s3, desc):
    root = desc["S3Prefix"] + "/AWSDynamoDB/" + desc["ExportArn"].rsplit("/", 1)[-1] + "/"
    summary_key = root + "manifest-summary.json"
    files_key = root + "manifest-files.json"
    require(desc["ExportManifest"] in {summary_key, files_key}, "export-manifest-path")
    summary = json.loads(manifest_data(s3, root, "manifest-summary"))
    require(summary["exportArn"] == desc["ExportArn"] and summary["tableArn"] == desc["TableArn"]
            and summary["itemCount"] == desc["ItemCount"]
            and summary["manifestFilesS3Key"] == files_key and summary["s3Bucket"] == BUCKET
            and summary["s3Prefix"] == desc["S3Prefix"]
            and summary["outputFormat"] == "DYNAMODB_JSON"
            and datetime.fromisoformat(summary["exportTime"]) == desc["ExportTime"], "summary")
    parts = [json.loads(line) for line in manifest_data(s3, root, "manifest-files").splitlines()]
    names = [part["dataFileS3Key"] for part in parts]
    require(len(names) == len(set(names)) and all(
        re.fullmatch(re.escape(root) + r"data/[A-Za-z0-9_-]+\.json\.gz", name) for name in names
    ), "shard-path")
    require(sum(part["itemCount"] for part in parts) == desc["ItemCount"], "manifest-count")
    return parts


class CheckedReader:
    def __init__(self, stream):
        self.stream = stream
        self.md5 = hashlib.md5(usedforsecurity=False)
        self.bytes_read = 0

    def read(self, size=-1):
        block = self.stream.read(size)
        self.md5.update(block)
        self.bytes_read += len(block)
        return block


def records(reader, part):
    count = 0
    with gzip.GzipFile(fileobj=reader) as stream:
        for line in stream:
            count += 1
            yield json.loads(line)["Item"], len(line)
    require(reader.md5.digest() == base64.b64decode(part["md5Checksum"], validate=True),
            "shard-checksum")
    require(count == part["itemCount"], "shard-count")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def encode(text):
    return text.replace(MARK, MARK + "E").replace("\0", MARK + "0")


def decode(text):
    return ESCAPE.sub(lambda match: {"E": MARK, "0": "\0"}[match[1]], text)


def strings(value, transform):
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, list):
        return [strings(element, transform) for element in value]
    if isinstance(value, dict):
        return {transform(key): strings(element, transform) for key, element in value.items()}
    return value


def has_nul(value):
    if isinstance(value, str):
        return "\0" in value
    if isinstance(value, list):
        return any(has_nul(element) for element in value)
    if isinstance(value, dict):
        return any("\0" in key or has_nul(element) for key, element in value.items())
    return False


def fingerprint_entry(pk, sk, item_json):
    digest = hashlib.sha256(f"[{canonical(pk)},{canonical(sk)},{item_json}]".encode()).digest()
    return hashlib.sha256(pk.encode()).digest()[0], digest


def copy_field(value):
    return value.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def prepare(source, item, writing):
    pk_attr, sk_attr = KEYS[source]
    pk = item[pk_attr]["S"]
    sk = item[sk_attr]["S"] if sk_attr else ""
    require(isinstance(pk, str) and pk and isinstance(sk, str) and (sk or not sk_attr), "key-type")
    original = canonical(item)
    escaped = "\\u0000" in original and has_nul(item)
    stored_pk, stored_sk = encode(pk), encode(sk)
    bucket, digest = fingerprint_entry(pk, sk, original)
    key_digest = (stored_pk, stored_sk, bucket, digest)
    if not writing:
        return key_digest, b"", escaped
    payload = canonical(strings(item, encode)) if escaped else original
    line = "\t".join(map(copy_field, (source, stored_pk, stored_sk, payload, "t" if escaped else "f")))
    return key_digest, (line + "\n").encode(), escaped


def run_shard(s3, source, part, writing):
    with get(s3, part["dataFileS3Key"]) as body:
        reader = CheckedReader(body)
        yield from shard_batches(reader, part, source, writing)
        yield "done", reader.bytes_read


def shard_batches(reader, part, source, writing):
    digests, payload, escaped_count, bytes_in = [], bytearray(), 0, 0
    for item, size in records(reader, part):
        digest, line, escaped = prepare(source, item, writing)
        digests.append(digest)
        payload.extend(line)
        escaped_count += escaped
        bytes_in += size
        if bytes_in >= 1024 * 1024 or len(digests) >= 1024:
            yield "batch", (digests, payload, escaped_count, bytes_in)
            digests, payload, escaped_count, bytes_in = [], bytearray(), 0, 0
    if digests:
        yield "batch", (digests, payload, escaped_count, bytes_in)


class Folder:
    """Export files already on disk, for a loading host without AWS access."""
    exceptions = SimpleNamespace(NoSuchKey=FileNotFoundError)

    def __init__(self, path):
        self.path = Path(path)

    def get_object(self, *, Key, **_):
        return {"Body": open(self.path / Key, "rb")}


def export_files():
    folder = os.environ.get("DAPIER_EXPORT_FOLDER")
    return Folder(folder) if folder else boto3.client("s3", region_name=REGION)


def worker(pipe):
    s3 = export_files()
    while True:
        job = pipe.recv()
        if job is None:
            return
        try:
            for message in run_shard(s3, *job):
                pipe.send(message)
        except Exception as exc:
            code = str(exc) if isinstance(exc, ImportRejected) else type(exc).__name__
            pipe.send(("error", code))
            return


class ShardPool:
    def __init__(self, size):
        self.size = size
        self.workers = []

    def __enter__(self):
        context = multiprocessing.get_context("spawn")
        for _ in range(self.size):
            parent, child = context.Pipe()
            process = context.Process(target=worker, args=(child,), daemon=True)
            process.start()
            child.close()
            self.workers.append((process, parent))
        return self

    def __exit__(self, error_type, error, traceback):
        for process, pipe in self.workers:
            if error_type is not None:
                process.terminate()
            else:
                pipe.send(None)
            pipe.close()
        for process, _ in self.workers:
            process.join()
            process.close()

    def batches(self, source, parts, writing, checkpoint=False):
        jobs = iter(parts)
        active = {}

        def dispatch(pipe):
            part = next(jobs, None)
            if part is not None:
                pipe.send((source, part, writing))
                active[pipe] = (part["dataFileS3Key"], 0)

        for _, pipe in self.workers:
            dispatch(pipe)
        while active:
            for pipe in wait(active):
                kind, data = pipe.recv()
                if kind == "error":
                    raise ImportRejected(data)
                if checkpoint and kind == "batch":
                    shard, index = active[pipe]
                    data = ((shard, index), data)
                    active[pipe] = (shard, index + 1)
                yield kind, data
                if kind == "done":
                    del active[pipe]
                    dispatch(pipe)


def add_digest(hashes, bucket, digest):
    hashes[bucket].update(digest)


def expected_hashes(entries):
    hashes = defaultdict(hashlib.sha256)
    previous = None
    entries.sort()
    for pk, sk, bucket, digest in entries:
        require(previous != (pk, sk), "duplicate-key")
        previous = pk, sk
        add_digest(hashes, bucket, digest)
    return {bucket: digest.digest() for bucket, digest in hashes.items()}


def digest_rows(rows):
    started = time.monotonic()
    hashes = defaultdict(hashlib.sha256)
    count = escaped_count = size = 0
    for pk, sk, item_text, escaped in rows:
        size += len(item_text.encode())
        item = json.loads(item_text)
        if escaped:
            item = strings(item, decode)
        bucket, digest = fingerprint_entry(decode(pk), decode(sk), canonical(item))
        add_digest(hashes, bucket, digest)
        count += 1
        escaped_count += escaped
    return (count, escaped_count, {bucket: digest.digest() for bucket, digest in hashes.items()},
            size, time.monotonic() - started)


def readback(conn, partition, source, paged=False):
    query = sql.SQL("""SELECT pk, sk, item::text, nul_escaped FROM {}
        WHERE source = {} ORDER BY pk, sk""").format(partition, sql.Literal(source))
    if paged:
        # A server-side cursor bounds each statement by rows fetched.
        with conn.cursor(name="snapshot_readback") as cursor:
            cursor.itersize = 256 if source == "TriggerInboxTable" else 1024
            cursor.execute(query)
            return digest_rows(cursor)
    with conn.cursor().copy(sql.SQL("COPY ({}) TO STDOUT").format(query)) as copy:
        copy.set_types(["text", "text", "text", "bool"])
        return digest_rows(copy.rows())


def load_source(conn, schema, source, count, batches, fresh):
    started = time.monotonic()
    partition = sql.Identifier(schema, source.lower())
    copy_context = (nullcontext(None) if not fresh or not count else conn.cursor().copy(
        sql.SQL("COPY {} (source,pk,sk,item,nul_escaped) FROM STDIN").format(partition)
    ))
    entries = []
    escaped_count = bytes_in = compressed_bytes = 0
    with copy_context as copy:
        for kind, data in batches(copy is not None):
            if kind == "done":
                compressed_bytes += data
                continue
            digests, payload, escaped, size = data
            entries.extend(digests)
            escaped_count += escaped
            bytes_in += size
            if copy is not None:
                copy.write(payload)
    require(len(entries) == count, "source-count")
    expected = expected_hashes(entries)
    del entries
    rows_out, escaped_out, actual, read_bytes, read_seconds = readback(conn, partition, source)
    require(count == rows_out and escaped_count == escaped_out and expected == actual, "target-mismatch")
    return (source, count, rows_out, len(actual), escaped_count, time.monotonic() - started,
            bytes_in, compressed_bytes, read_bytes, read_seconds)


def load(conn, descriptions, batches, schema="dapier_v1", progress=None, defer_indexes=True):
    require(conn.info.dbname == "dapier_rehearsal", "wrong-database")
    items = sql.Identifier(schema, "items")
    indexes = sql.Identifier(schema, "snapshot_indexes")
    reports = []
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '10s'")
        conn.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(items))
        if descriptions.keys() == SOURCES:
            excluded = sorted(KEYS.keys() - SOURCES)
            extra_sensitive = conn.execute(sql.SQL(
                "SELECT EXISTS (SELECT FROM {} WHERE source = ANY(%s))"
            ).format(items), (excluded,)).fetchone()[0]
            require(not extra_sensitive, "excluded-partition-not-empty")
        fresh = not conn.execute(sql.SQL("SELECT EXISTS (SELECT FROM {})").format(items)).fetchone()[0]
        if fresh and defer_indexes:
            conn.execute(sql.SQL("CALL {}(false)").format(indexes))
        for source, description in descriptions.items():
            try:
                result = load_source(conn, schema, source, description["ItemCount"],
                                     lambda writing: batches(source, writing), fresh)
            except Exception:
                print("Verification phase failed for", source, file=sys.stderr, flush=True)
                raise
            reports.append(result)
            if progress is not None:
                progress(result)
        if fresh and defer_indexes:
            conn.execute(sql.SQL("CALL {}(true)").format(indexes))
        conn.execute(sql.SQL("ANALYZE {}").format(items))
    return reports


WAL_LSN = "SELECT (pg_current_wal_lsn() - '0/0'::pg_lsn)::bigint"
WAL_LIMIT = 200_000_000
WAL_RESERVE = 40_000_000
TARGET_BATCH_BYTES = 4 * 1024 * 1024


class WalPacer:
    def __init__(self, measure, clock=time.monotonic, sleep=time.sleep, limit=WAL_LIMIT):
        self.measure = measure
        self.clock = clock
        self.sleep = sleep
        self.limit = limit
        self.samples = deque()
        self.peak_window = 0

    def sample(self):
        lsn = self.measure()
        now = self.clock()
        self.samples.append((now, lsn))
        # Keep the last sample at or before the window, a conservative bound.
        while len(self.samples) > 1 and self.samples[1][0] <= now - 60:
            self.samples.popleft()
        started, oldest = self.samples[0]
        self.peak_window = max(self.peak_window, lsn - oldest)
        return lsn, now - started, lsn - oldest

    def before_write(self):
        while True:
            lsn, age, growth = self.sample()
            if age >= 60 and growth < self.limit - WAL_RESERVE:
                return lsn
            self.sleep(2)

    def after_write(self, previous):
        lsn, _, growth = self.sample()
        require(lsn - previous < WAL_RESERVE and growth < self.limit, "wal-budget-exceeded")


def start_baseline(conn, schema, descriptions):
    baseline = sql.Identifier(schema, "snapshot_baseline")
    checkpoints = sql.Identifier(schema, "snapshot_batches")
    items = sql.Identifier(schema, "items")
    timestamp = next(iter(descriptions.values()))["ExportTime"]
    identities = {source: desc["ExportArn"] for source, desc in descriptions.items()}
    conn.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {} (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            snapshot_time timestamptz NOT NULL,
            export_identities jsonb NOT NULL,
            state text NOT NULL CHECK (state IN ('loading', 'verified'))
        )
    """).format(baseline))
    conn.execute(sql.SQL("""
        CREATE TABLE IF NOT EXISTS {} (
            source text NOT NULL, shard text NOT NULL, batch integer NOT NULL,
            digest bytea NOT NULL, PRIMARY KEY (source, shard, batch)
        )
    """).format(checkpoints))
    conn.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(items))
    existing = conn.execute(sql.SQL(
        "SELECT snapshot_time, export_identities FROM {}"
    ).format(baseline)).fetchone()
    if existing is None:
        require(not conn.execute(sql.SQL("SELECT EXISTS (SELECT FROM {})").format(items)).fetchone()[0],
                "target-items-without-baseline")
        conn.execute(sql.SQL("""
            INSERT INTO {} (snapshot_time, export_identities, state) VALUES (%s, %s::jsonb, 'loading')
        """).format(baseline), (timestamp, canonical(identities)))
    else:
        require(existing == (timestamp, identities), "baseline-identity-mismatch")
        conn.execute(sql.SQL(
            "UPDATE {} SET state = 'loading' WHERE state = 'verified'"
        ).format(baseline))


def commit_batches(conn, partition, checkpoints, source, buffered, pacer):
    if not buffered:
        return
    before = pacer.before_write()
    with conn.transaction():
        with conn.cursor().copy(sql.SQL(
            "COPY {} (source,pk,sk,item,nul_escaped) FROM STDIN"
        ).format(partition)) as copy:
            for _, _, _, payload in buffered:
                copy.write(payload)
        with conn.cursor() as cursor:
            cursor.executemany(sql.SQL(
                "INSERT INTO {} (source, shard, batch, digest) VALUES (%s, %s, %s, %s)"
            ).format(checkpoints), [(source, shard, batch, digest) for shard, batch, digest, _ in buffered])
    pacer.after_write(before)


def resume_source(conn, schema, source, count, batches, pacer):
    started = time.monotonic()
    partition = sql.Identifier(schema, source.lower())
    checkpoints = sql.Identifier(schema, "snapshot_batches")
    saved = {(shard, batch): digest for shard, batch, digest in conn.execute(sql.SQL(
        "SELECT shard, batch, digest FROM {} WHERE source = %s"
    ).format(checkpoints), (source,))}
    buffered, entries = [], []
    buffered_size = escaped_count = bytes_in = compressed_bytes = 0
    for kind, data in batches:
        if kind == "done":
            compressed_bytes += data
            continue
        key, (digests, payload, escaped, size) = data
        entries.extend(digests)
        escaped_count += escaped
        bytes_in += size
        digest = hashlib.sha256(payload).digest()
        if key in saved:
            require(saved.pop(key) == digest, "checkpoint-digest-mismatch")
            continue
        require(len(payload) <= TARGET_BATCH_BYTES, "batch-payload-too-large")
        if buffered_size + len(payload) > TARGET_BATCH_BYTES:
            commit_batches(conn, partition, checkpoints, source, buffered, pacer)
            buffered, buffered_size = [], 0
        buffered.append((*key, digest, payload))
        buffered_size += len(payload)
    require(len(entries) == count and not saved, "checkpoint-or-source-count")
    hashes = expected_hashes(entries)
    commit_batches(conn, partition, checkpoints, source, buffered, pacer)
    return hashes, escaped_count, bytes_in, compressed_bytes, time.monotonic() - started


def load_paced(conn, descriptions, batches, pacer, schema="dapier_v1", progress=None):
    require(conn.info.dbname in TARGETS, "wrong-database")
    items = sql.Identifier(schema, "items")
    baseline = sql.Identifier(schema, "snapshot_baseline")
    lock = conn.execute("SELECT hashtextextended(current_database() || ':' || %s, 0)",
                        (schema,)).fetchone()[0]
    require(conn.execute("SELECT pg_try_advisory_lock(%s)", (lock,)).fetchone()[0],
            "another-importer-running")
    try:
        before = pacer.before_write()
        with conn.transaction():
            start_baseline(conn, schema, descriptions)
        pacer.after_write(before)

        expected = {}
        for source, description in descriptions.items():
            expected[source] = resume_source(conn, schema, source, description["ItemCount"],
                                             batches(source), pacer)
            if progress is not None:
                progress("Checkpointed pending verification", source, description["ItemCount"])

        reports = []
        with conn.transaction():
            conn.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE").format(items))
            if descriptions.keys() == SOURCES:
                excluded = sorted(KEYS.keys() - SOURCES)
                require(not conn.execute(sql.SQL(
                    "SELECT EXISTS (SELECT FROM {} WHERE source = ANY(%s))"
                ).format(items), (excluded,)).fetchone()[0], "excluded-partition-not-empty")
            for source, description in descriptions.items():
                hashes, escaped, size, compressed, write_seconds = expected[source]
                count, escaped_out, actual, read_bytes, read_seconds = readback(
                    conn, sql.Identifier(schema, source.lower()), source, paged=True)
                require(count == description["ItemCount"] and escaped == escaped_out
                        and hashes == actual, "target-mismatch")
                reports.append((source, count, count, len(actual), escaped,
                                write_seconds + read_seconds, size, compressed, read_bytes, read_seconds))
                if progress is not None:
                    progress("Verified pending baseline commit", source, count)
            before = pacer.before_write()
            conn.execute(sql.SQL("UPDATE {} SET state = 'verified'").format(baseline))
        pacer.after_write(before)
        return reports
    finally:
        if not conn.closed:
            conn.execute("SELECT pg_advisory_unlock(%s)", (lock,))


def relation_bytes(conn, schema):
    return conn.execute("""
        SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0)::bigint
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relkind = 'r'
    """, (schema,)).fetchone()[0]


def benchmark(conn, descriptions, batches, progress):
    schema = "dapier_wal_benchmark"
    require(conn.info.dbname == "dapier_rehearsal" and staging_connection(conn),
            "benchmark-staging-only")
    require(not conn.execute("SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)",
                             (schema,)).fetchone()[0], "benchmark-schema-already-exists")
    before_wal = conn.execute(WAL_LSN).fetchone()[0]
    ddl = Path(__file__).with_name("schema.sql").read_text().replace("dapier_v1", schema)
    conn.execute(ddl)
    try:
        before_disk = relation_bytes(conn, schema)
        reports = load(conn, descriptions, batches, schema=schema, progress=progress,
                       defer_indexes=False)
        wal = conn.execute(WAL_LSN).fetchone()[0] - before_wal
        disk = relation_bytes(conn, schema)
    finally:
        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    require(not conn.execute("SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)",
                             (schema,)).fetchone()[0], "benchmark-schema-cleanup")
    print("benchmark_cluster_wal_bytes", wal, "scratch_relation_bytes", disk,
          "scratch_growth_bytes", disk - before_disk, "scratch_schema_removed", 1)
    return reports


def staging_connection(conn):
    return conn.info.host == "127.0.0.1" and conn.info.port == 55605


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", choices=[REGION], default=REGION)
    parser.add_argument("--table-prefix", choices=["dapier-"], default="dapier-")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--wal-limit-mb", type=int, choices=(160, 200), default=200,
                        help="rolling WAL limit in decimal MB for paced loads")
    parser.add_argument("--status", action="store_true", help="check export completion only")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--benchmark", action="store_true", help="measure a full load in a disposable staging schema")
    mode.add_argument("--paced", action="store_true", help="resume a WAL-paced target baseline")
    args = parser.parse_args()
    if args.paced:
        require(os.environ.get("PGHOST") and os.environ.get("PGPORT")
                and os.environ["PGPORT"] != "55605", "paced-target-environment-required")
    target = os.environ.get("PGDATABASE", TARGETS[0]) if args.paced else TARGETS[0]
    require(target in TARGETS, "wrong-database")
    started = time.monotonic()
    ddb = boto3.client("dynamodb", region_name=args.region)
    descriptions = exports(ddb, sys.stdin, args.table_prefix)
    statuses = [desc["ExportStatus"] for desc in descriptions.values()]
    require(set(statuses) <= {"COMPLETED", "IN_PROGRESS"}, "export-failed")
    complete = statuses.count("COMPLETED")
    print(f"Exports complete {complete}/{len(statuses)}", flush=True)
    if args.status:
        return 0 if complete == len(statuses) else 2
    require(complete == len(statuses), "export-incomplete")

    s3 = boto3.client("s3", region_name=args.region)
    with ThreadPoolExecutor(4) as pool:
        manifests_by_source = dict(zip(descriptions, pool.map(
            lambda desc: manifests(s3, desc), descriptions.values()
        ), strict=True))
    with ShardPool(args.workers) as pool, psycopg.connect(
        dbname=target, autocommit=True
    ) as conn:
        require(args.paced or staging_connection(conn), "use-paced-mode-outside-staging")

        def progress(report):
            print("Verified pending commit", report[0], report[2], f"{report[5]:.2f}s",
                  file=sys.stderr, flush=True)

        # Verify the large sources early to keep visible progress meaningful.
        descriptions = dict(sorted(descriptions.items(), key=lambda pair: -pair[1]["ItemCount"]))

        def batches(source, writing):
            return pool.batches(source, manifests_by_source[source], writing)

        if args.benchmark:
            reports = benchmark(conn, descriptions, batches, progress)
        elif args.paced:
            conn.execute("SET lock_timeout = '10s'")
            conn.execute("SET statement_timeout = '15min'")
            conn.execute("SET synchronous_commit = on")
            wal_start = conn.execute(WAL_LSN).fetchone()[0]
            pacer = WalPacer(lambda: conn.execute(WAL_LSN).fetchone()[0],
                             limit=args.wal_limit_mb * 1_000_000)

            def paced_progress(phase, source, count):
                print(phase, source, count, file=sys.stderr, flush=True)

            print("Establishing the WAL observation window", file=sys.stderr, flush=True)
            reports = load_paced(conn, descriptions, lambda source: pool.batches(
                source, manifests_by_source[source], True, checkpoint=True), pacer, progress=paced_progress)
            print("cluster_wal_bytes", conn.execute(WAL_LSN).fetchone()[0] - wal_start,
                  "sampled_wal_window_upper_bound_bytes", pacer.peak_window)
        else:
            reports = load(conn, descriptions, batches, progress=progress)
    print("source rows_in rows_out matched_hash_ranges nul_escaped_rows seconds readback_MB_per_s")
    for source, rows_in, rows_out, ranges, escaped, seconds, _, _, read_bytes, read_seconds in reports:
        print(source, rows_in, rows_out, ranges, escaped, f"{seconds:.2f}",
              f"{read_bytes / read_seconds / 1e6:.2f}")
    read_bytes = sum(report[8] for report in reports)
    read_seconds = sum(report[9] for report in reports)
    print("readback_json_bytes", read_bytes, "readback_seconds", f"{read_seconds:.2f}",
          "readback_MB_per_s", f"{read_bytes / read_seconds / 1e6:.2f}")
    print("uncompressed_bytes", sum(report[6] for report in reports),
          "compressed_bytes", sum(report[7] for report in reports),
          "wall_seconds", f"{time.monotonic() - started:.2f}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # AWS and PostgreSQL exceptions may contain private request or row data.
        code = str(exc) if isinstance(exc, ImportRejected) else type(exc).__name__
        print("Import aborted", code, getattr(exc, "sqlstate", ""), file=sys.stderr)
        sys.exit(1)
