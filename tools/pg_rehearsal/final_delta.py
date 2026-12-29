"""The two exports at the freeze second, and their proof in PostgreSQL.

request  ask DynamoDB for both exports of every table; repeating it asks for nothing new
status   exit 0 when all are complete, 2 while they run
apply    load the incremental export and compare every row with the full one

The baseline time comes from PostgreSQL and the end from ``freeze.py verify``. Neither is typed twice.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import re
import uuid

import boto3
import psycopg

from . import import_snapshot as snapshot
from .delta_apply import apply_delta
from .import_snapshot import ACCOUNT, BUCKET, KEYS, PREFIX, REGION, SOURCES, ImportRejected, require

KINDS = ("full", "incremental")


def baseline(connection):
    row = connection.execute("SELECT snapshot_time, state FROM dapier_v1.snapshot_baseline").fetchone()
    require(row is not None and row[1] == "verified", "baseline-not-verified")
    return row[0]


def table_names(freeze_state):
    """Physical names from the freeze inventory, so every step covers the frozen tables."""
    found = {}
    for name in json.loads(Path(freeze_state).read_text())["original"]["tables"]:
        match = re.fullmatch(r"dapier-([A-Za-z]+)-[A-Za-z0-9]+", name)
        require(match and match[1] not in found, "table-name")
        found[match[1]] = name
    require(found.keys() == KEYS.keys(), "table-set")
    return found


def tables(freeze_state):
    """ARNs of the tables that are exported. Credential tables are copied directly."""
    return {source: f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{name}"
            for source, name in table_names(freeze_state).items() if source in SOURCES}


def prefix(kind, source, start, end):
    first, last = int(start.timestamp()), int(end.timestamp())
    return f"{PREFIX}/{last}/{source}" if kind == "full" else f"{PREFIX}/delta-{first}-{last}/{source}"


def request(ddb, arns, start, end):
    require(timedelta(minutes=15) <= end - start <= timedelta(hours=24), "delta-window")
    with ThreadPoolExecutor(8) as pool:
        def latest(arn):
            return ddb.describe_continuous_backups(TableName=arn)["ContinuousBackupsDescription"][
                "PointInTimeRecoveryDescription"]["LatestRestorableDateTime"]

        require(min(pool.map(latest, arns.values())) >= end, "freeze-second-not-restorable-yet")

        def ask(job):
            kind, source = job
            place = prefix(kind, source, start, end)
            what = {"ExportType": "FULL_EXPORT", "ExportTime": end} if kind == "full" else {
                "ExportType": "INCREMENTAL_EXPORT", "IncrementalExportSpecification": {
                    "ExportFromTime": start, "ExportToTime": end, "ExportViewType": "NEW_AND_OLD_IMAGES"}}
            # The same token returns the export already made, for eight hours.
            answer = ddb.export_table_to_point_in_time(
                TableArn=arns[source], S3Bucket=BUCKET, S3BucketOwner=ACCOUNT, S3Prefix=place, S3SseAlgorithm="AES256",
                ExportFormat="DYNAMODB_JSON", ClientToken=str(uuid.uuid5(uuid.NAMESPACE_URL, place)), **what)
            return kind, source, answer["ExportDescription"]["ExportArn"]

        return list(pool.map(ask, [(kind, source) for kind in KINDS for source in sorted(arns)]))


def describe(ddb, jobs):
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(lambda job: ddb.describe_export(ExportArn=job[2])["ExportDescription"], jobs))
    require(not [desc for desc in found if desc["ExportStatus"] == "FAILED"], "export-failed")
    result = {kind: {} for kind in KINDS}
    for (kind, source, _), desc in zip(jobs, found, strict=True):
        result[kind][source] = desc
    require(all(result[kind].keys() == SOURCES for kind in KINDS), "source-set")
    return result, all(desc["ExportStatus"] == "COMPLETED" for desc in found)


def incremental_records(s3, desc, start, end):
    root = desc["ExportManifest"].rsplit("/", 1)[0] + "/"
    summary = json.loads(snapshot.manifest_data(s3, root, "manifest-summary"))
    window = tuple(datetime.fromisoformat(summary[name]) for name in ("exportFromTime", "exportToTime"))
    require(summary["exportType"] == "INCREMENTAL_EXPORT" and summary["tableArn"] == desc["TableArn"]
            and summary["itemCount"] == desc["ItemCount"] and window == (start, end), "delta-summary")
    parts = [json.loads(line) for line in snapshot.manifest_data(s3, root, "manifest-files").splitlines()]
    require(sum(part["itemCount"] for part in parts) == desc["ItemCount"], "delta-manifest-count")
    for part in parts:
        with snapshot.get(s3, part["dataFileS3Key"]) as body:
            reader, count = snapshot.CheckedReader(body), 0
            with gzip.GzipFile(fileobj=reader) as lines:
                for line in lines:
                    count += 1
                    yield json.loads(line)
            require(snapshot.checksum_matches(reader.md5.digest(), part["md5Checksum"].encode()), "delta-checksum")
            require(count == part["itemCount"], "delta-count")


def apply(connection, found, end, *, workers=2):
    start = baseline(connection)
    s3 = snapshot.export_files()
    full = found["full"]
    require({desc["ExportTime"] for desc in full.values()} == {end}, "full-export-time")
    parts = {source: snapshot.manifests(s3, desc) for source, desc in full.items()}
    with snapshot.ShardPool(workers) as pool:
        # Digest before the transaction, so rows stay locked only while they change.
        expected = {source: (full[source]["ItemCount"], [
            digest for kind, data in pool.batches(source, parts[source], False) if kind == "batch" for digest in data[0]])
            for source in full}
    connection.execute("SET lock_timeout = '10s'")
    connection.execute("SET statement_timeout = '15min'")
    return apply_delta(connection, list(full), lambda source: incremental_records(
        s3, found["incremental"][source], start, end), expected.__getitem__, start=start, end=end)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("request", "status", "apply"))
    parser.add_argument("--freeze-second", required=True, type=int)
    parser.add_argument("--exports", type=Path, required=True, help="file that keeps the export ARNs")
    parser.add_argument("--freeze-state", type=Path, help="state file of freeze.py, for request")
    parser.add_argument("--execute", action="store_true", help="required for request")
    args = parser.parse_args()
    end = datetime.fromtimestamp(args.freeze_second, timezone.utc)
    ddb = boto3.client("dynamodb", region_name=REGION)
    try:
        if args.command == "request":
            require(args.execute and args.freeze_state, "request-needs-execute-and-freeze-state")
            with psycopg.connect(autocommit=True) as connection:
                start = baseline(connection)
            jobs = request(ddb, tables(args.freeze_state), start, end)
            args.exports.write_text(json.dumps(jobs))
            print(f"Requested {len(jobs)} exports, {start.isoformat()} to {end.isoformat()}")
            return
        found, complete = describe(ddb, json.loads(args.exports.read_text()))
        if args.command == "status" or not complete:
            print("Complete" if complete else "Exports are still running")
            parser.exit(0 if complete else 2)
        with psycopg.connect(autocommit=True) as connection:
            report = apply(connection, found, end)
        print("source written deleted rows")
        for source, numbers in report.items():
            print(source, *numbers)
        print("Every row equals the full export at", end.isoformat())
    except ImportRejected as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
