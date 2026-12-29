"""Verify and load one full Dapier snapshot into the isolated rehearsal database."""

import argparse
import base64
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
import gzip
import hashlib
import json
import multiprocessing
from multiprocessing.connection import wait
import re
import sys
import time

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


def worker(pipe):
    s3 = boto3.client("s3", region_name=REGION)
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

    def batches(self, source, parts, writing):
        jobs = iter(parts)
        active = set()

        def dispatch(pipe):
            part = next(jobs, None)
            if part is not None:
                pipe.send((source, part, writing))
                active.add(pipe)

        for _, pipe in self.workers:
            dispatch(pipe)
        while active:
            for pipe in wait(active):
                kind, data = pipe.recv()
                if kind == "error":
                    raise ImportRejected(data)
                yield kind, data
                if kind == "done":
                    active.remove(pipe)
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


def readback(conn, partition, source):
    hashes = defaultdict(hashlib.sha256)
    count = escaped_count = 0
    query = sql.SQL("""COPY (
        SELECT pk, sk, item, nul_escaped FROM {}
        WHERE source = {} ORDER BY pk, sk
    ) TO STDOUT""").format(partition, sql.Literal(source))
    with conn.cursor().copy(query) as copy:
        copy.set_types(["text", "text", "jsonb", "bool"])
        for pk, sk, item, escaped in copy.rows():
            if escaped:
                item = strings(item, decode)
            bucket, digest = fingerprint_entry(decode(pk), decode(sk), canonical(item))
            add_digest(hashes, bucket, digest)
            count += 1
            escaped_count += escaped
    return count, escaped_count, {bucket: digest.digest() for bucket, digest in hashes.items()}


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
    rows_out, escaped_out, actual = readback(conn, partition, source)
    require(count == rows_out and escaped_count == escaped_out and expected == actual, "target-mismatch")
    return source, count, rows_out, len(actual), escaped_count, time.monotonic() - started, bytes_in, compressed_bytes


def load(conn, descriptions, batches, schema="dapier_v1", progress=None):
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
        if fresh:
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
        if fresh:
            conn.execute(sql.SQL("CALL {}(true)").format(indexes))
        conn.execute(sql.SQL("ANALYZE {}").format(items))
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", choices=[REGION], default=REGION)
    parser.add_argument("--table-prefix", choices=["dapier-"], default="dapier-")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--status", action="store_true", help="check export completion only")
    args = parser.parse_args()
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
        dbname="dapier_rehearsal", autocommit=True
    ) as conn:
        def progress(report):
            print("Verified pending commit", report[0], report[2], f"{report[5]:.2f}s",
                  file=sys.stderr, flush=True)

        # Verify the large sources early to keep visible progress meaningful.
        descriptions = dict(sorted(descriptions.items(), key=lambda pair: -pair[1]["ItemCount"]))
        reports = load(conn, descriptions, lambda source, writing: pool.batches(
            source, manifests_by_source[source], writing), progress=progress)
    print("source rows_in rows_out matched_hash_ranges nul_escaped_rows seconds")
    for source, rows_in, rows_out, ranges, escaped, seconds, _, _ in reports:
        print(source, rows_in, rows_out, ranges, escaped, f"{seconds:.2f}")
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
