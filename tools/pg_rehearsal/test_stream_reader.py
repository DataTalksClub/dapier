import os
from collections import Counter, defaultdict, deque
from dataclasses import replace
from hashlib import sha256
from threading import Barrier, Lock
from unittest.mock import patch

import pytest

pytest.importorskip("boto3")
psycopg = pytest.importorskip("psycopg")

from botocore.exceptions import ClientError
from psycopg.types.json import Jsonb

from tools.pg_rehearsal.import_snapshot import ACCOUNT, canonical, decode, strings
from tools.pg_rehearsal.journal_apply import (
    ForwardJournal, JournalGap, key_columns, sequence_number, stored_image, suppress_reverse,
)
from tools.pg_rehearsal.stream_reader import (
    FAIL_SECONDS, WARN_SECONDS, Checkpoint, PostgresCapture, ReaderError, StreamReader, Trimmed,
    main, parse_watermark, sandbox_client, watermark_json,
)

SOURCE = "StorageTable"
ARN = f"arn:aws:dynamodb:eu-west-1:{ACCOUNT}:table/synthetic/stream/2030-01-01T00:00:00.000"
SECOND_SOURCE = "CursorsTable"
SECOND_ARN = ARN.replace("/synthetic/", "/synthetic-second/")
STREAMS = {SOURCE: ARN}
FIRST_SEQ = 10 ** 30


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def shard(name, *, parent=None, closed=False):
    row = {"ShardId": name, "SequenceNumberRange": {"StartingSequenceNumber": str(FIRST_SEQ)}}
    if parent:
        row["ParentShardId"] = parent
    if closed:
        row["SequenceNumberRange"]["EndingSequenceNumber"] = str(FIRST_SEQ + 100)
    return row


def item(key, value):
    return {"scope": {"S": "stream-reader-fixture-" + key}, "key": {"S": "synthetic"},
            "payload": {"S": value}}


def record(offset, *, new=None, old=None):
    data = {
        "SequenceNumber": str(FIRST_SEQ + offset), "StreamViewType": "NEW_AND_OLD_IMAGES",
        "Keys": {name: (new or old)[name] for name in ("scope", "key")},
        "SizeBytes": 100, "ApproximateCreationDateTime": 1000,
    }
    if new is not None:
        data["NewImage"] = new
    if old is not None:
        data["OldImage"] = old
    return {
        "eventID": f"fixture-{offset}", "eventVersion": "1.1", "eventSource": "aws:dynamodb",
        "awsRegion": "eu-west-1", "eventName": "REMOVE" if new is None else "MODIFY" if old else "INSERT",
        "dynamodb": data,
    }


def api_error(code, method):
    return ClientError({"Error": {"Code": code, "Message": "synthetic"}}, method)


class FakeStreams:
    def __init__(self, shards):
        self.shards = shards
        self.extra_streams = {}
        self.pages = defaultdict(deque)
        self.tokens = {}
        self.describe_calls = []
        self.iterator_calls = []
        self.record_calls = []
        self.lock = Lock()
        self.parallel = None
        self.active_shards = set()
        self.max_parallel = 0

    def describe_stream(self, *, StreamArn, Limit, ExclusiveStartShardId=None):
        assert Limit == 100
        self.describe_calls.append(ExclusiveStartShardId)
        shards = self.shards if StreamArn == ARN else self.extra_streams[StreamArn]
        names = [entry["ShardId"] for entry in shards]
        offset = names.index(ExclusiveStartShardId) + 1 if ExclusiveStartShardId else 0
        description = {
            "StreamArn": StreamArn, "StreamStatus": "ENABLED", "StreamViewType": "NEW_AND_OLD_IMAGES",
            "Shards": shards[offset:offset + 1],
        }
        if offset + 1 < len(shards):
            description["LastEvaluatedShardId"] = names[offset]
        return {"StreamDescription": description}

    def _token(self, shard_id):
        token = f"fixture-token-{len(self.tokens)}"
        self.tokens[token] = shard_id
        return token

    def get_shard_iterator(self, *, StreamArn, ShardId, ShardIteratorType, SequenceNumber=None):
        with self.lock:
            self.iterator_calls.append((ShardId, ShardIteratorType, SequenceNumber))
            return {"ShardIterator": self._token(ShardId)}

    def get_records(self, *, ShardIterator, Limit):
        assert Limit == 1000
        with self.lock:
            shard_id = self.tokens[ShardIterator]
            assert shard_id not in self.active_shards
            self.active_shards.add(shard_id)
            self.max_parallel = max(self.max_parallel, len(self.active_shards))
            self.record_calls.append(shard_id)
        try:
            if self.parallel:
                self.parallel.wait(timeout=2)
            with self.lock:
                action = self.pages[shard_id].popleft() if self.pages[shard_id] else []
                if isinstance(action, str) and action not in {"terminal", "unchanged"}:
                    raise api_error(action, "GetRecords")
                if action == "terminal":
                    return {"Records": []}
                if action == "unchanged":
                    return {"Records": [], "NextShardIterator": ShardIterator}
                return {"Records": action, "NextShardIterator": self._token(shard_id)}
        finally:
            with self.lock:
                self.active_shards.remove(shard_id)


class MemoryCapture:
    def __init__(self, clock=lambda: 0):
        self.state = {}
        self.captured = []
        self.clock = clock
        self.passes = {}

    def lock_reader(self):
        pass

    def checkpoints(self):
        return dict(self.state)

    def pass_ages(self, generations):
        now = self.clock()
        return {
            source: now - self.passes.setdefault((source, generation), now)
            for source, generation in generations.items()
        }

    def complete_passes(self, generations):
        self.passes.update(dict.fromkeys(generations.items(), self.clock()))

    def register(self, inventory):
        if any((source, parent) not in inventory for (source, _), parents in inventory.items() for parent in parents):
            raise JournalGap("Missing parent shard")
        for key, parents in inventory.items():
            state = self.state.setdefault(key, Checkpoint(parents))
            assert state.parents == parents

    def capture(self, source, shard_id, *, after, records, closed):
        key = source, shard_id
        state = self.state[key]
        assert after == state.head
        head = sequence_number(records[-1]["dynamodb"]["SequenceNumber"]) if records else after
        self.state[key] = replace(state, head=head, closed=closed)
        self.captured.extend(records)

    def mark_trimmed(self, *key):
        self.state[key] = replace(self.state[key], trimmed=True)


def reader_for(client, capture=None, *, clock=None, **options):
    clock = clock or Clock()
    return StreamReader(client, capture or MemoryCapture(), STREAMS, clock=clock, pause=clock.advance, **options)


def test_pagination_split_and_retirement():
    client = FakeStreams([shard("parent"), shard("sibling")])
    reader = reader_for(client, workers=1)
    reader.poll()
    assert client.describe_calls == [None, "parent"]
    assert client.record_calls == ["parent", "sibling"]

    client.shards = [shard("child", parent="parent"), shard("parent", closed=True), shard("sibling")]
    client.pages["parent"].extend(([record(1, new=item("parent", "fixture"))], "terminal"))
    client.record_calls.clear()
    reader.poll()
    assert client.describe_calls[-3:] == [None, "child", "parent"]
    assert client.record_calls == ["parent", "sibling"]
    reader.poll()
    assert client.record_calls[-3:] == ["parent", "sibling", "child"]
    assert client.iterator_calls[-1] == ("child", "TRIM_HORIZON", None)

    client.shards = [shard("child", parent="parent"), shard("sibling")]
    reader.poll()
    assert len(reader.checkpoints) == 3
    client.shards.pop()
    with pytest.raises(JournalGap, match="unsealed"):
        reader.poll()


def test_bounded_parallelism_and_one_active_call_per_shard():
    client = FakeStreams([shard(f"shard-{index}") for index in range(4)])
    client.parallel = Barrier(2)
    reader_for(client, workers=2).poll()
    assert client.max_parallel == 2
    assert Counter(client.record_calls) == Counter(f"shard-{index}" for index in range(4))


def test_restart_and_expiry_resume_after_durable_head():
    client = FakeStreams([shard("one")])
    capture = MemoryCapture()
    client.pages["one"].extend(([record(1, new=item("one", "fixture"))],))
    reader_for(client, capture).poll()
    assert client.iterator_calls == [("one", "TRIM_HORIZON", None)]

    client.pages["one"].extend(("ExpiredIteratorException", [record(2, new=item("two", "fixture"))]))
    reader = reader_for(client, capture)
    reader.poll()
    assert client.iterator_calls[-2:] == [("one", "AFTER_SEQUENCE_NUMBER", str(FIRST_SEQ + 1))] * 2
    assert [state.head for state in capture.state.values()] == [FIRST_SEQ + 2]
    assert reader.status()["get_records_calls"] == 2
    assert reader.status()["get_records_successes"] == 1


def test_throttling_backoff_and_get_records_call_counts():
    clock = Clock()
    client = FakeStreams([shard("one")])
    client.pages["one"].extend(("LimitExceededException", "ThrottlingException", []))
    reader = reader_for(client, clock=clock)
    reader.poll()
    assert clock() == 3
    assert reader.status()["get_records_calls"] == 3
    assert reader.status()["get_records_successes"] == 1
    assert reader.status()["overall_pass_age_seconds"] == 0


def test_trim_is_persisted_and_restarts_stop():
    client = FakeStreams([shard("one")])
    capture = MemoryCapture()
    client.pages["one"].append("TrimmedDataAccessException")
    with pytest.raises(Trimmed, match="new baseline"):
        reader_for(client, capture).poll()
    assert [state.trimmed for state in capture.state.values()] == [True]
    with pytest.raises(Trimmed):
        reader_for(client, capture)
    assert len(client.record_calls) == 1


def test_trim_exits_cli_with_nonzero_status(capsys):
    client = FakeStreams([shard("one")])
    capture = MemoryCapture()
    client.pages["one"].append("TrimmedDataAccessException")
    module = "tools.pg_rehearsal.stream_reader"
    with (
        patch("boto3.Session"),
        patch("psycopg.connect"),
        patch(module + ".sandbox_client", return_value=client),
        patch(module + ".PostgresCapture", return_value=capture),
        pytest.raises(SystemExit) as stopped,
    ):
        main(["capture", "--allow-aws", "--stream", f"{SOURCE}={ARN}"])
    assert stopped.value.code == 1
    assert [state.trimmed for state in capture.state.values()] == [True]
    output = capsys.readouterr()
    assert output.out == ""
    assert "new baseline" in output.err
    assert ARN not in output.err


def test_fence_empty_shard_and_late_record_reset():
    clock = Clock()
    client = FakeStreams([shard("one"), shard("empty"), shard("closed", closed=True)])
    client.pages["one"].extend(([], [record(1, new=item("one", "fixture"))], [], []))
    client.pages["empty"].extend(("unchanged", [], [], []))
    client.pages["closed"].append("terminal")
    reader = reader_for(client, clock=clock, workers=1)
    watermark = reader.fence()
    assert sorted(str(value) for value in watermark.values()) == [str(FIRST_SEQ + 1), "None", "None"]
    assert parse_watermark(watermark_json(watermark)) == watermark
    assert Counter(client.record_calls) == {"one": 4, "empty": 4, "closed": 1}
    assert clock() == 30


def test_fence_relists_and_reads_new_children():
    client = FakeStreams([shard("parent")])
    original = client.describe_stream

    def discover(**params):
        if len(client.describe_calls) == 2:
            client.shards = [shard("parent", closed=True), shard("child", parent="parent")]
            client.pages["parent"].append("terminal")
            client.pages["child"].append([record(1, new=item("late", "fixture"))])
        return original(**params)

    client.describe_stream = discover
    watermark = reader_for(client, workers=1).fence()
    assert sorted(str(value) for value in watermark.values()) == [str(FIRST_SEQ + 1), "None"]
    assert client.record_calls == ["parent", "parent", "parent", "child", "child", "child"]


def test_lag_alerts_per_source_and_overall():
    clock = Clock()
    monitor = []
    client = FakeStreams([shard("one")])
    client.extra_streams[SECOND_ARN] = [shard("quiet")]
    streams = {**STREAMS, SECOND_SOURCE: SECOND_ARN}
    capture = MemoryCapture(clock)
    reader = StreamReader(client, capture, streams, clock=clock, pause=clock.advance, monitor=monitor.append)
    reader.poll()
    clock.advance(WARN_SECONDS)
    client.pages["one"].append("unchanged")
    reader.poll()
    assert monitor[-1]["level"] == "warning"
    assert monitor[-1]["source_pass_age_seconds"] == {SOURCE: WARN_SECONDS, SECOND_SOURCE: 0}
    assert monitor[-1]["overall_pass_age_seconds"] == WARN_SECONDS
    clock.advance(FAIL_SECONDS - WARN_SECONDS)
    reader = StreamReader(client, capture, streams, clock=clock, pause=clock.advance, monitor=monitor.append)
    with pytest.raises(ReaderError, match="six hours"):
        reader.poll()
    assert monitor[-1]["level"] == "error"


def test_aws_opt_in_and_sandbox_credentials(monkeypatch, capsys):
    import boto3

    class FakeSession:
        services = []

        def client(self, name, **options):
            self.services.append(name)
            assert name == "sts"
            return self

        def get_caller_identity(self):
            return {"Account": "000000000000"}

    fake = FakeSession()
    monkeypatch.setattr(boto3, "Session", lambda: fake)

    with pytest.raises(SystemExit) as missing:
        main(["capture", "--stream", f"{SOURCE}={ARN}"])
    assert missing.value.code == 2
    assert fake.services == []
    with pytest.raises(SystemExit) as wrong_arn:
        main(["capture", "--allow-aws", "--stream", f"{SOURCE}={ARN.replace(ACCOUNT, '000000000000')}"])
    assert wrong_arn.value.code == 2
    assert fake.services == []
    with pytest.raises(ReaderError, match="credentials"):
        sandbox_client(fake, region="eu-west-1")
    assert fake.services == ["sts"]
    assert ARN not in capsys.readouterr().err


def test_fence_times_out_without_two_advancing_empties():
    client = FakeStreams([shard("one")])
    client.pages["one"].extend(["unchanged"] * 10)
    with pytest.raises(ReaderError, match="deadline"):
        reader_for(client).fence(timeout=25)
    assert len(client.record_calls) == 3


@pytest.mark.skipif(os.environ.get("DAPIER_TEST_STREAM_READER") != "1", reason="Requires staging PostgreSQL")
def test_full_postgres_digest_after_restart_and_fence():
    client = FakeStreams([shard("parent", closed=True), shard("child", parent="parent")])
    prior = item("same\0", "prior")
    baseline = item("same\0", "baseline")
    final = item("same\0", "final\0\ue0000")

    def connect():
        return psycopg.connect(dbname="dapier_journal_rehearsal", autocommit=True, connect_timeout=5)

    try:
        with connect() as database:
            client.pages["parent"].append([record(10, new=prior)])
            reader_for(client, PostgresCapture(database)).poll()
            pk, sk = key_columns(SOURCE, {name: baseline[name] for name in ("scope", "key")})
            encoded, escaped = stored_image(baseline)
            with database.transaction():
                suppress_reverse(database)
                database.execute(
                    "INSERT INTO dapier_v1.items(source, pk, sk, item, nul_escaped) VALUES (%s, %s, %s, %s, %s)",
                    (SOURCE, pk, sk, Jsonb(encoded), escaped),
                )

        with connect() as restarted:
            client.pages["parent"].extend(([record(20, old=prior, new=baseline)], "terminal"))
            client.pages["child"].extend(([record(1, old=baseline), record(2, new=final)], [], []))
            reader = reader_for(client, PostgresCapture(restarted), workers=2)
            with connect() as concurrent:
                with pytest.raises(ReaderError, match="reader lock"):
                    reader_for(client, PostgresCapture(concurrent))
            watermark = parse_watermark(watermark_json(reader.fence()))
            assert client.iterator_calls[1] == ("parent", "AFTER_SEQUENCE_NUMBER", str(FIRST_SEQ + 10))
            journal = ForwardJournal(restarted)
            assert journal.apply(watermark) == 4
            assert journal.apply(watermark) == 0
            readback = restarted.execute(
                "SELECT item, nul_escaped FROM dapier_v1.items WHERE source = %s AND pk = %s AND sk = %s",
                (SOURCE, pk, sk),
            ).fetchall()

            def digest(images):
                return sha256(canonical(images).encode()).hexdigest()

            assert digest([strings(row, decode) if escaped else row for row, escaped in readback]) == digest([final])
    finally:
        with connect() as database, database.transaction():
            suppress_reverse(database)
            generation = sha256(ARN.encode()).hexdigest() + ":%"
            database.execute(
                "DELETE FROM dapier_v1.items WHERE source = %s AND pk LIKE 'stream-reader-fixture-%%'", (SOURCE,),
            )
            for table in ("stream_records", "stream_shards"):
                database.execute(
                    f"DELETE FROM dapier_v1.{table} WHERE source = %s AND shard LIKE %s", (SOURCE, generation),
                )
            database.execute(
                "DELETE FROM dapier_v1.stream_reader_passes WHERE source = %s AND generation = %s",
                (SOURCE, sha256(ARN.encode()).hexdigest()),
            )
