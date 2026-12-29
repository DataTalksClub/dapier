"""Feed the rehearsal journal from DynamoDB Streams after explicit AWS opt-in."""

import argparse
import json
import re
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic, sleep

from botocore.exceptions import ClientError, ConnectionError, HTTPClientError
from psycopg.types.json import Jsonb

from .import_snapshot import ACCOUNT, KEYS
from .journal_apply import ForwardJournal, JournalGap, sequence_number

WARN_SECONDS = 3600
FAIL_SECONDS = 6 * WARN_SECONDS
THROTTLES = {"ThrottlingException", "LimitExceededException", "ProvisionedThroughputExceededException"}
TRANSIENT = THROTTLES | {"InternalServerError", "ServiceUnavailable", "ServiceUnavailableException"}
ARN = re.compile(r"arn:aws:dynamodb:([a-z0-9-]+):([0-9]{12}):table/[A-Za-z0-9_.-]+/stream/[A-Za-z0-9:T._-]+")


class ReaderError(RuntimeError):
    pass


class RetryPass(ReaderError):
    pass


class Trimmed(JournalGap):
    pass


@dataclass(frozen=True)
class Checkpoint:
    parents: tuple = ()
    head: int | None = None
    closed: bool = False
    trimmed: bool = False


@dataclass(frozen=True)
class Shard:
    raw_id: str
    parents: tuple
    ending: str | None


class PostgresCapture:
    def __init__(self, connection):
        self.connection = connection
        self.journal = ForwardJournal(connection)

    def checkpoints(self):
        return {
            (source, shard): Checkpoint(
                tuple(parents), int(head) if head is not None else None, closed, trimmed,
            )
            for source, shard, parents, head, closed, trimmed in self.connection.execute(
                """
                SELECT source, shard, parents, captured_through, closed, trimmed
                FROM dapier_v1.stream_shards
                """
            )
        }

    def lock_reader(self):
        if not self.connection.execute(
            "SELECT pg_try_advisory_lock(529005, 2)"
        ).fetchone()[0]:
            raise ReaderError("A capture or fence process already holds the journal reader lock")

    def pass_ages(self, generations):
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS dapier_v1.stream_reader_passes (
                source text NOT NULL,
                generation text NOT NULL,
                observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                PRIMARY KEY (source, generation)
            )
            """
        )
        self.connection.execute(
            """
            INSERT INTO dapier_v1.stream_reader_passes (source, generation)
            SELECT key, value FROM jsonb_each_text(%s) ON CONFLICT DO NOTHING
            """,
            (Jsonb(generations),),
        )
        return {
            source: float(age) for source, age in self.connection.execute(
                """
                SELECT source, greatest(0, extract(epoch FROM clock_timestamp() - observed_at))
                FROM dapier_v1.stream_reader_passes AS pass
                JOIN jsonb_each_text(%s) AS configured(source, generation) USING (source, generation)
                """,
                (Jsonb(generations),),
            )
        }

    def complete_passes(self, generations):
        self.connection.execute(
            """
            UPDATE dapier_v1.stream_reader_passes AS pass SET observed_at = clock_timestamp()
            FROM jsonb_each_text(%s) AS configured(source, generation)
            WHERE (pass.source, pass.generation) = (configured.source, configured.generation)
            """,
            (Jsonb(generations),),
        )

    def register(self, inventory):
        self.journal.register(inventory)

    def capture(self, *args, **kwargs):
        return self.journal.capture(*args, **kwargs)

    def mark_trimmed(self, *args):
        self.journal.mark_trimmed(*args)


def validate_streams(streams):
    if not streams:
        raise ReaderError("At least one stream is required")
    regions = set()
    for source, arn in streams.items():
        match = ARN.fullmatch(arn)
        if source not in KEYS or match is None or match[2] != ACCOUNT:
            raise ReaderError("Every configured stream must belong to the sandbox AWS account")
        regions.add(match[1])
    if len(regions) != 1 or len(set(streams.values())) != len(streams):
        raise ReaderError("Configure distinct streams from one AWS region")
    return regions.pop()


class StreamReader:
    def __init__(
        self, client, capture, streams, *, workers=12, poll_interval=10,
        clock=monotonic, pause=sleep, monitor=lambda result: None,
    ):
        if workers < 1 or poll_interval <= 0:
            raise ValueError("Positive worker count and polling interval are required")
        validate_streams(streams)
        self.client = client
        self.capture = capture
        self.streams = dict(streams)
        self.generation = {source: sha256(arn.encode()).hexdigest() for source, arn in streams.items()}
        self.workers = workers
        self.poll_interval = poll_interval
        self.clock = clock
        self.pause = pause
        self.monitor = monitor
        self.observed = set()
        self.quiet = {}
        self.iterators = {}
        self.calls = 0
        self.successful_calls = 0
        self.call_lock = Lock()
        self.capture.lock_reader()
        self.checkpoints = self.capture.checkpoints()
        if any(state.trimmed for state in self.checkpoints.values()):
            raise Trimmed("A shard is marked trimmed. A new baseline is required.")
        if any(
            source not in streams or not shard.startswith(self.generation[source] + ":")
            for source, shard in self.checkpoints
        ):
            raise JournalGap("Configured stream set differs from saved journal checkpoints")
        ages = self.capture.pass_ages(self.generation)
        now = self.clock()
        self.last_complete = {source: now - ages[source] for source in streams}
        self.inventory = {}

    def _shard_key(self, source, shard):
        return self.generation[source] + ":" + shard

    def _request(self, method, **params):
        for retry in range(5):
            try:
                if method == "get_records":
                    with self.call_lock:
                        self.calls += 1
                result = getattr(self.client, method)(**params)
                if method == "get_records":
                    with self.call_lock:
                        self.successful_calls += 1
                return result
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code == "TrimmedDataAccessException":
                    raise Trimmed("A shard iterator was trimmed. A new baseline is required.") from None
                if code == "ExpiredIteratorException":
                    raise
                if code not in TRANSIENT:
                    raise ReaderError(f"{method} failed with {type(error).__name__}") from None
            except (ConnectionError, HTTPClientError):
                pass
            if retry < 4:
                self.pause(2 ** retry)
        raise RetryPass(f"{method} is temporarily unavailable")

    def _discover(self):
        inventory = {}
        for source, arn in self.streams.items():
            params = {"StreamArn": arn, "Limit": 100}
            cursors = set()
            while True:
                description = self._request("describe_stream", **params)["StreamDescription"]
                if (
                    description["StreamArn"] != arn or description["StreamStatus"] != "ENABLED"
                    or description["StreamViewType"] != "NEW_AND_OLD_IMAGES"
                ):
                    raise ReaderError("Expected the configured enabled stream with both images")
                for metadata in description["Shards"]:
                    shard = metadata["ShardId"]
                    parent = metadata.get("ParentShardId")
                    parents = (self._shard_key(source, parent),) if parent else ()
                    key = (source, self._shard_key(source, shard))
                    if key in inventory:
                        raise JournalGap("Shard inventory pages overlap")
                    inventory[key] = Shard(
                        shard, parents, metadata["SequenceNumberRange"].get("EndingSequenceNumber"),
                    )
                cursor = description.get("LastEvaluatedShardId")
                if not cursor:
                    break
                if cursor in cursors:
                    raise JournalGap("Shard inventory pagination stopped advancing")
                cursors.add(cursor)
                params["ExclusiveStartShardId"] = cursor
        return inventory

    def _refresh(self):
        inventory = self._discover()
        missing = self.checkpoints.keys() - inventory.keys()
        if any(not self.checkpoints[key].closed for key in missing):
            raise JournalGap("An unsealed shard disappeared from the inventory")
        if {source for source, _ in inventory} != self.streams.keys():
            raise JournalGap("A configured stream returned no shards")

        lineage = {key: shard.parents for key, shard in inventory.items()}
        lineage.update({key: self.checkpoints[key].parents for key in missing})
        if lineage != {key: state.parents for key, state in self.checkpoints.items()}:
            self.capture.register(lineage)
            for key, parents in lineage.items():
                self.checkpoints.setdefault(key, Checkpoint(parents))

        changed = inventory != self.inventory
        for key in inventory.keys() | self.inventory.keys():
            if inventory.get(key) != self.inventory.get(key):
                self.quiet.pop(key, None)
                self.observed.discard(key)
        self.inventory = inventory
        return changed

    def _open_iterator(self, key, shard, head):
        params = {
            "StreamArn": self.streams[key[0]], "ShardId": shard.raw_id,
            "ShardIteratorType": "TRIM_HORIZON",
        }
        if head is not None:
            params.update(ShardIteratorType="AFTER_SEQUENCE_NUMBER", SequenceNumber=str(head))
        return self._request("get_shard_iterator", **params)["ShardIterator"]

    def _fetch(self, key, shard, token, head):
        requested = token or self._open_iterator(key, shard, head)
        try:
            page = self._request("get_records", ShardIterator=requested, Limit=1000)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ExpiredIteratorException":
                raise
            requested = self._open_iterator(key, shard, head)
            try:
                page = self._request("get_records", ShardIterator=requested, Limit=1000)
            except ClientError:
                raise RetryPass("The replacement shard iterator expired") from None
        return requested, page

    def _accept(self, key, requested, page):
        next_token = page.get("NextShardIterator")
        records = page["Records"]
        closed = not next_token
        if records and next_token == requested:
            raise JournalGap("A nonempty iterator page did not advance")
        state = self.checkpoints[key]
        if records or closed:
            self.capture.capture(*key, after=state.head, records=records, closed=closed)
        if records:
            head = sequence_number(records[-1]["dynamodb"]["SequenceNumber"])
        else:
            head = state.head
        self.checkpoints[key] = Checkpoint(state.parents, head, closed)
        if closed:
            self.iterators.pop(key, None)
        else:
            self.iterators[key] = next_token

        self.quiet[key] = self.quiet.get(key, 0) + 1 if not records and next_token != requested else 0
        if closed or self.quiet[key]:
            self.observed.add(key)

    def _read_wave(self, pool, keys):
        ready = iter(keys)
        pending = {}

        def submit():
            key = next(ready, None)
            if key is not None:
                future = pool.submit(
                    self._fetch, key, self.inventory[key], self.iterators.get(key),
                    self.checkpoints[key].head,
                )
                pending[future] = key

        for _ in range(self.workers):
            submit()
        while pending:
            complete, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in complete:
                key = pending.pop(future)
                try:
                    requested, page = future.result()
                except Trimmed:
                    self.capture.mark_trimmed(*key)
                    raise
                except RetryPass:
                    self.quiet.pop(key, None)
                    self.observed.discard(key)
                else:
                    self._accept(key, requested, page)
                submit()

    def status(self):
        now = self.clock()
        ages = {source: int(now - stamp) for source, stamp in self.last_complete.items()}
        overall = max(ages.values())
        return {
            "source_pass_age_seconds": ages,
            "overall_pass_age_seconds": overall,
            "level": "error" if overall >= FAIL_SECONDS else "warning" if overall >= WARN_SECONDS else "ok",
            "get_records_calls": self.calls,
            "get_records_successes": self.successful_calls,
        }

    def _report(self):
        result = self.status()
        self.monitor(result)
        if result["level"] == "error":
            raise ReaderError("Stream capture has not completed a pass for six hours")

    def poll(self):
        """Read one page per available shard, then immediately visit freed children."""
        self._report()
        try:
            self._refresh()
        except RetryPass:
            self.quiet.clear()
            self._report()
            return False
        remaining = {key for key, state in self.checkpoints.items() if not state.closed}
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            while remaining:
                ready = sorted(
                    key for key in remaining
                    if all(self.checkpoints[key[0], parent].closed for parent in self.checkpoints[key].parents)
                )
                if not ready:
                    break
                self._read_wave(pool, ready)
                remaining.difference_update(ready)

        completed = {}
        for source in self.streams:
            open_shards = {
                key for key, state in self.checkpoints.items() if key[0] == source and not state.closed
            }
            if open_shards <= self.observed:
                completed[source] = self.generation[source]
                self.observed.difference_update(open_shards)
        if completed:
            self.capture.complete_passes(completed)
            self.last_complete.update(dict.fromkeys(completed, self.clock()))
        self._report()
        return True

    def run(self):
        while True:
            self.poll()
            self.pause(self.poll_interval)

    def fence(self, *, timeout=300):
        """Drain after writers have stopped and return the journal's watermark map."""
        if timeout <= 0:
            raise ValueError("Positive fence timeout is required")
        self.quiet.clear()
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            if self.poll() and all(
                state.closed or (self.inventory[key].ending is None and self.quiet.get(key, 0) >= 2)
                for key, state in self.checkpoints.items()
            ):
                try:
                    changed = self._refresh()
                except RetryPass:
                    self.quiet.clear()
                else:
                    if not changed and self.clock() < deadline:
                        return {key: state.head for key, state in self.checkpoints.items()}
            self.pause(min(self.poll_interval, max(0, deadline - self.clock())))
        raise ReaderError("The stream fence did not stabilize before its deadline")


def watermark_json(watermark):
    # Sequence values can exceed a JSON client's exact integer range.
    return [
        {"source": source, "shard": shard, "sequence_number": str(head) if head is not None else None}
        for (source, shard), head in sorted(watermark.items())
    ]


def parse_watermark(rows):
    watermark = {}
    for entry in rows:
        key = (entry["source"], entry["shard"])
        if key in watermark:
            raise ValueError("Duplicate shard in watermark")
        value = entry["sequence_number"]
        watermark[key] = sequence_number(value) if value is not None else None
    return watermark


def sandbox_client(session, *, region):
    from botocore.config import Config

    config = Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=10)
    identity = session.client("sts", region_name=region, config=config).get_caller_identity()
    if identity.get("Account") != ACCOUNT:
        raise ReaderError("AWS credentials must belong to the sandbox account")
    return session.client("dynamodbstreams", region_name=region, config=config)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["capture", "fence"])
    parser.add_argument("--allow-aws", action="store_true", required=True)
    parser.add_argument("--stream", action="append", required=True, metavar="SOURCE=STREAM_ARN")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--poll-interval", type=float, default=10)
    parser.add_argument("--fence-timeout", type=float, default=300)
    args = parser.parse_args(argv)
    try:
        streams = dict(pair.split("=", 1) for pair in args.stream)
        if len(streams) != len(args.stream):
            raise ReaderError("Duplicate logical source")
        region = validate_streams(streams)
        if args.workers < 1 or not 0 < args.poll_interval < float("inf") or not 0 < args.fence_timeout < float("inf"):
            raise ReaderError("Invalid polling parameters")
    except (ReaderError, ValueError):
        parser.exit(2, "Invalid stream reader configuration. Use sandbox stream ARNs.\n")

    import boto3
    import psycopg

    def monitor(status):
        print(json.dumps(status, sort_keys=True), file=sys.stderr, flush=True)

    reader = None
    try:
        client = sandbox_client(boto3.Session(), region=region)
        with psycopg.connect(dbname="dapier_journal_rehearsal", autocommit=True, connect_timeout=5) as conn:
            reader = StreamReader(
                client, PostgresCapture(conn), streams, workers=args.workers,
                poll_interval=args.poll_interval, monitor=monitor,
            )
            if args.command == "fence":
                print(json.dumps(watermark_json(reader.fence(timeout=args.fence_timeout))))
            else:
                reader.run()
    except (ReaderError, JournalGap) as error:
        if reader is not None:
            monitor(reader.status())
        parser.exit(1, f"Stream reader stopped: {error}\n")
    except KeyboardInterrupt:
        if reader is not None:
            monitor(reader.status())
        parser.exit(130, "Stream reader interrupted.\n")
    except Exception as error:
        parser.exit(1, f"Stream reader stopped ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
