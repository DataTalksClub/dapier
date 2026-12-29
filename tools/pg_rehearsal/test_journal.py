import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from time import monotonic

import pytest

psycopg = pytest.importorskip("psycopg")

from psycopg.types.json import Jsonb

from tools.pg_rehearsal.import_snapshot import canonical, decode, strings
from tools.pg_rehearsal.journal_apply import (
    ForwardJournal, JournalGap, key_columns, reverse_requests, stored_image, suppress_reverse,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("DAPIER_TEST_JOURNAL") != "1", reason="Requires the staging journal rehearsal DB"
)
SOURCE = "StorageTable"
PARENT = "shardId-000000000001"
CHILD = "shardId-000000000002"
PARENT_KEY, CHILD_KEY = (SOURCE, PARENT), (SOURCE, CHILD)
INVENTORY = {CHILD_KEY: (PARENT,), PARENT_KEY: ()}
PREFIX = "journal-fixture-"
SEQUENCE_BASE = 10 ** 30


def connect():
    return psycopg.connect(
        dbname="dapier_journal_rehearsal", autocommit=True, connect_timeout=5,
        options="-c statement_timeout=5000 -c idle_in_transaction_session_timeout=15000",
    )


def image(key, value):
    return {
        "scope": {"S": PREFIX + key}, "key": {"S": "fixture"},
        "value": {"M": {"\0": {"S": value}, "\ue0000": {"N": "1.10"}}},
        "expires": {"N": "1000"},
    }


def keys(item):
    return {name: item[name] for name in ("scope", "key")}


def record(offset, old, new, *, ttl=False):
    event = "REMOVE" if new is None else "INSERT" if old is None else "MODIFY"
    stream = {
        "Keys": keys(new or old), "SequenceNumber": str(SEQUENCE_BASE + offset),
        "StreamViewType": "NEW_AND_OLD_IMAGES", "ApproximateCreationDateTime": 1000,
        "SizeBytes": 100,
    }
    if new is not None:
        stream["NewImage"] = new
    if old is not None:
        stream["OldImage"] = old
    row = {
        "eventID": f"synthetic-{offset}", "eventName": event, "eventVersion": "1.1",
        "eventSource": "aws:dynamodb", "awsRegion": "eu-west-1", "dynamodb": stream,
    }
    if ttl:
        row["userIdentity"] = {"type": "Service", "principalId": "dynamodb.amazonaws.com"}
    return row


def put(connection, *items):
    rows = []
    for item in items:
        pk, sk = key_columns(SOURCE, keys(item))
        stored, escaped = stored_image(item)
        rows.append({"pk": pk, "sk": sk, "item": stored, "escaped": escaped})
    connection.execute(
        """
        INSERT INTO dapier_v1.items(source, pk, sk, item, nul_escaped)
        SELECT %s, pk, sk, item, escaped FROM jsonb_to_recordset(%s)
            AS row(pk text, sk text, item jsonb, escaped boolean)
        ON CONFLICT (source, pk, sk) DO UPDATE SET item = excluded.item, nul_escaped = excluded.nul_escaped
        """,
        (SOURCE, Jsonb(rows)),
    )


def digest(items):
    return sha256(canonical(sorted(map(canonical, items))).encode()).hexdigest()


def target_digest(connection):
    rows = connection.execute(
        "SELECT item, nul_escaped FROM dapier_v1.items WHERE source = %s AND pk LIKE %s",
        (SOURCE, PREFIX + "%"),
    )
    return digest(strings(item, decode) if escaped else item for item, escaped in rows)


@pytest.fixture
def database():
    with connect() as connection:
        yield connection
        with connection.transaction():
            suppress_reverse(connection)
            connection.execute(
                "DELETE FROM dapier_v1.items WHERE source = %s AND pk LIKE %s", (SOURCE, PREFIX + "%")
            )
            connection.execute("DELETE FROM dapier_v1.reverse_journal WHERE source = %s", (SOURCE,))
            connection.execute("DELETE FROM dapier_v1.stream_records WHERE source = %s", (SOURCE,))
            connection.execute("DELETE FROM dapier_v1.stream_shards WHERE source = %s", (SOURCE,))


def test_overlap_restart_child_order_and_watermarks(database, monkeypatch):
    prior = image("same\0", "prior")
    baseline = image("same\0", "baseline\0")
    recreated = image("same\0", "recreated\ue0000")
    ttl = image("ttl", "expired")
    fence = image("same\0", "at fence")
    final = image("same\0", "later")

    journal = ForwardJournal(database)
    journal.register(INVENTORY)
    child_records = [record(2, recreated, fence), record(10, fence, final)]
    parent_records = [
        record(20, None, prior), record(31, prior, baseline), record(40, baseline, None),
        record(55, None, recreated), record(89, ttl, None, ttl=True),
    ]
    assert journal.capture(SOURCE, PARENT, after=None, records=parent_records[:1]) == 1
    with database.transaction():
        suppress_reverse(database)
        put(database, baseline, ttl)

    assert journal.capture(SOURCE, CHILD, after=None, records=child_records) == 2
    assert journal.capture(
        SOURCE, PARENT, after=SEQUENCE_BASE + 20, records=parent_records[1:], closed=True,
    ) == 4
    assert journal.capture(SOURCE, PARENT, after=None, records=parent_records, closed=True) == 0
    assert database.execute(
        "SELECT count(*) FROM dapier_v1.stream_records WHERE ttl_removal"
    ).fetchone() == (1,)

    watermark = {PARENT_KEY: SEQUENCE_BASE + 89, CHILD_KEY: SEQUENCE_BASE + 2}
    with pytest.raises(JournalGap, match="complete parent"):
        journal.apply({**watermark, PARENT_KEY: SEQUENCE_BASE + 55})

    original = journal._apply_batch

    def crash_after_items(*args):
        original(*args)
        raise RuntimeError("synthetic replay interruption")

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_apply_batch", crash_after_items)
        with pytest.raises(RuntimeError, match="interruption"):
            journal.apply(watermark, batch_size=3)
    assert target_digest(database) == digest([baseline, ttl])
    assert database.execute(
        "SELECT count(*) FROM dapier_v1.stream_shards WHERE applied_through IS NOT NULL"
    ).fetchone() == (0,)

    assert journal.apply(watermark, batch_size=3) == 3
    assert target_digest(database) == digest([ttl])
    with connect() as restarted:
        replay = ForwardJournal(restarted)
        assert replay.apply(watermark, batch_size=3) == 3
        assert target_digest(restarted) == digest([fence])
        assert replay.apply(watermark) == 0
        assert replay.apply({**watermark, CHILD_KEY: SEQUENCE_BASE + 10}) == 1
        assert target_digest(restarted) == digest([final])
    assert database.execute("SELECT count(*) FROM dapier_v1.reverse_journal").fetchone() == (0,)


def test_gap_checks(database):
    journal = ForwardJournal(database)
    with pytest.raises(JournalGap, match="Missing"):
        journal.register({CHILD_KEY: (PARENT,)})
    journal.register(INVENTORY)
    with pytest.raises(JournalGap, match="inventory"):
        journal.register({PARENT_KEY: ()})
    with pytest.raises(JournalGap, match="cover"):
        journal.apply({PARENT_KEY: None})
    with pytest.raises(JournalGap, match="continue"):
        journal.capture(SOURCE, PARENT, after=SEQUENCE_BASE + 1, records=[])
    initial = image("gap", "synthetic")
    journal.capture(SOURCE, PARENT, after=None, records=[record(20, None, initial)], closed=True)
    with pytest.raises(JournalGap, match="absent"):
        journal.apply({PARENT_KEY: SEQUENCE_BASE + 19, CHILD_KEY: None})
    journal.mark_trimmed(SOURCE, CHILD)
    with pytest.raises(JournalGap, match="trimmed"):
        journal.apply({PARENT_KEY: SEQUENCE_BASE + 20, CHILD_KEY: None})
    assert target_digest(database) == digest([])


def apply_dry_run(state, change):
    request = change["request"]
    key = canonical(change["key"])
    current = state.get(key)
    assert current == change["expected_previous"]
    for condition in request["ConditionExpression"].split(" AND "):
        names = request["ExpressionAttributeNames"]
        if condition.startswith("attribute_not_exists("):
            attr = names[condition[len("attribute_not_exists("):-1]]
            assert attr not in (current or {})
        else:
            alias, value = condition.split(" = ")
            assert current[names[alias]] == request["ExpressionAttributeValues"][value]

    if change["operation"] == "PutItem":
        state[key] = request["Item"]
    else:
        assert canonical(request["Key"]) == key
        del state[key]


def test_reverse_round_trip(database):
    baseline = image("existing", "baseline\ue000")
    updated = {**image("existing", "updated\0"), "added": {"NULL": True}}
    inserted = {**image("new\0", "inserted"), "binary": {"B": "AP8="}}
    with database.transaction():
        suppress_reverse(database)
        put(database, baseline)

    with pytest.raises(RuntimeError, match="synthetic rollback"), database.transaction():
        put(database, image("rollback", "synthetic"))
        raise RuntimeError("synthetic rollback")

    with database.transaction():
        put(database, updated, inserted)
        database.execute(
            "DELETE FROM dapier_v1.storagetable WHERE pk = %s AND sk = %s",
            key_columns(SOURCE, keys(updated)),
        )

    pages = list(reverse_requests(database, {SOURCE: "fixture"}, limit=2))
    changes = pages + list(reverse_requests(database, {SOURCE: "fixture"}, after=pages[-1]["position"]))
    assert [change["operation"] for change in changes] == ["PutItem", "PutItem", "DeleteItem"]
    state = {canonical(keys(baseline)): baseline}
    for change in changes:
        apply_dry_run(state, change)
    assert digest(state.values()) == target_digest(database) == digest([inserted])


def test_reverse_concurrent_commit_order(database):
    first = image("first", "synthetic")
    second = image("second", "synthetic")
    with connect() as other, ThreadPoolExecutor(max_workers=1) as pool:
        def second_writer():
            with other.transaction():
                put(other, second)

        with database.transaction():
            put(database, first)
            writing = pool.submit(second_writer)
            deadline = monotonic() + 3
            while monotonic() < deadline:
                blocked = database.execute(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                    (other.info.backend_pid,),
                ).fetchone()[0]
                if blocked:
                    break
            else:
                pytest.fail("The second writer never waited for the journal lock")

        writing.result(timeout=5)

    changes = list(reverse_requests(database, {SOURCE: "fixture"}))
    assert len(changes) == 2
    assert [change["request"]["Item"] for change in changes] == [first, second]
    assert changes[0]["position"] < changes[1]["position"]
