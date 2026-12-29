import base64
from datetime import datetime, timezone
import gzip
import hashlib
import io
import os

import pytest

psycopg = pytest.importorskip("psycopg")

from tools.pg_rehearsal.import_snapshot import (
    CheckedReader, ImportRejected, canonical, checksum_matches, decode, encode, has_nul,
    load, load_paced, prepare, records, shard_batches, strings, WalPacer,
)
from tools.pg_rehearsal import import_snapshot


SOURCE = "ExecutionsTable"
SCHEMA = "rehearsal_import_test"
EXAMPLES = [
    {
        "execution_id": {"S": "key\0\ue000\n\t"},
        "number": {"N": "-1.0000000000000000000000000000000000001"},
        "numbers": {"NS": ["0.00001", "2.00"]},
        "binary": {"B": "AAEC/w=="},
        "binary_set": {"BS": ["AA==", "/w=="]},
        "str_set": {"SS": ["a\0", "b\ue0000", "literal\\u0000"]},
        "null": {"NULL": True},
        "nested": {"M": {"\0": {"L": [{"S": "\ue0000\ue000E\0"}, {"BOOL": False}]}}},
    },
    {"execution_id": {"S": "key\ue0000\ue000\n\t"}, "text": {"S": "literal\\u0000"}},
]


def shard(items):
    data = b"".join((canonical({"Item": item}) + "\n").encode() for item in items)
    compressed = gzip.compress(data)
    md5 = hashlib.md5(compressed, usedforsecurity=False).digest()
    part = {"md5Checksum": base64.b64encode(md5).decode(), "itemCount": len(items)}
    return CheckedReader(io.BytesIO(compressed)), part


def test_checksum():
    reader, part = shard(EXAMPLES)
    assert [item for item, _ in records(reader, part)] == EXAMPLES
    digest = reader.md5.digest()
    assert checksum_matches(digest, digest.hex().encode())
    assert checksum_matches(digest, base64.b64encode(digest))
    assert not checksum_matches(digest, b"wrong")
    reader, part = shard(EXAMPLES)
    part["md5Checksum"] = base64.b64encode(bytes(16)).decode()
    with pytest.raises(ImportRejected, match="shard-checksum"):
        list(records(reader, part))


def test_count_mismatch():
    reader, part = shard(EXAMPLES)
    part["itemCount"] -= 1
    with pytest.raises(ImportRejected, match="shard-count"):
        list(records(reader, part))


def test_nul_keys_are_distinct_and_round_trip():
    first, second = EXAMPLES
    first_key, _, escaped = prepare(SOURCE, first, True)
    second_key, _, escaped_second = prepare(SOURCE, second, True)
    assert escaped and not escaped_second
    assert first_key[0] != second_key[0]
    assert decode(first_key[0]) == first["execution_id"]["S"]
    assert decode(second_key[0]) == second["execution_id"]["S"]
    assert not has_nul(strings(first, encode))
    assert strings(strings(first, encode), decode) == first


@pytest.fixture
def database():
    if os.environ.get("DAPIER_IMPORT_PG_TEST") != "1":
        pytest.skip("set DAPIER_IMPORT_PG_TEST=1 with the rehearsal connection")
    with psycopg.connect(dbname="dapier_rehearsal", autocommit=True) as conn:
        with conn.transaction(force_rollback=True):
            conn.execute("""
                CREATE SCHEMA rehearsal_import_test;
                CREATE TABLE rehearsal_import_test.items (
                    source text COLLATE "C", pk text COLLATE "C", sk text COLLATE "C",
                    item jsonb NOT NULL, nul_escaped bool NOT NULL, PRIMARY KEY (source,pk,sk)
                ) PARTITION BY LIST (source);
                CREATE TABLE rehearsal_import_test.executionstable
                PARTITION OF rehearsal_import_test.items FOR VALUES IN ('ExecutionsTable');
                CREATE PROCEDURE rehearsal_import_test.snapshot_indexes(build bool)
                LANGUAGE SQL AS $$ SELECT 1 $$;
            """)
            yield conn


def import_items(database, items, count=None):
    if count is None:
        count = len(items)

    def batches(source, writing):
        reader, part = shard(items)
        yield from shard_batches(reader, part, source, writing)

    return load(database, {SOURCE: {"ItemCount": count}}, batches, schema=SCHEMA)


def test_idempotent_exact_attributes(database):
    first = import_items(database, EXAMPLES)[0]
    physical_rows = database.execute("""
        SELECT array_agg(ctid ORDER BY pk)::text FROM rehearsal_import_test.items
    """).fetchone()
    repeat = import_items(database, EXAMPLES)[0]
    assert first[:5] == repeat[:5] == (SOURCE, 2, 2, 2, 1)
    assert database.execute("""
        SELECT array_agg(ctid ORDER BY pk)::text FROM rehearsal_import_test.items
    """).fetchone() == physical_rows
    stored = database.execute("""
        SELECT item, nul_escaped FROM rehearsal_import_test.items ORDER BY nul_escaped DESC
    """).fetchall()
    decoded = [strings(item, decode) if escaped else item for item, escaped in stored]
    assert decoded == EXAMPLES
    assert decoded[0]["null"] == {"NULL": True}
    assert "null" not in decoded[1]


def test_source_count_rolls_back(database):
    with pytest.raises(ImportRejected, match="source-count"):
        import_items(database, EXAMPLES, count=3)
    assert database.execute("SELECT count(*) FROM rehearsal_import_test.items").fetchone()[0] == 0


def test_duplicate_keys(database):
    duplicate = [EXAMPLES[0], EXAMPLES[0]]
    with pytest.raises(psycopg.errors.UniqueViolation):
        import_items(database, duplicate)
    import_items(database, EXAMPLES)
    with pytest.raises(ImportRejected, match="duplicate-key"):
        import_items(database, duplicate)


def test_changed_target_detected(database):
    import_items(database, EXAMPLES)
    database.execute("""
        UPDATE rehearsal_import_test.items SET item = item - 'null' WHERE nul_escaped
    """)
    with pytest.raises(ImportRejected, match="target-mismatch"):
        import_items(database, EXAMPLES)
    assert database.execute("""
        SELECT count(*) FROM rehearsal_import_test.items WHERE item ? 'null'
    """).fetchone()[0] == 0


def test_extra_target_detected(database):
    import_items(database, EXAMPLES)
    with pytest.raises(ImportRejected, match="target-mismatch"):
        import_items(database, EXAMPLES[:1])
    assert database.execute("""
        SELECT count(*) FROM rehearsal_import_test.items
    """).fetchone()[0] == 2


def test_wal_pacer_uses_a_rolling_cluster_lsn_window():
    time_now = 0
    wal = 0

    def sleep(seconds):
        nonlocal time_now
        time_now += seconds

    pacer = WalPacer(lambda: wal, lambda: time_now, sleep)
    assert pacer.before_write() == 0
    assert time_now == 60
    for _ in range(5):
        before = pacer.before_write()
        wal += 33_000_000
        pacer.after_write(before)
    assert pacer.peak_window == 165_000_000
    before = pacer.before_write()
    assert time_now >= 120
    wal += 41_000_000
    with pytest.raises(ImportRejected, match="wal-budget-exceeded"):
        pacer.after_write(before)


class Unpaced:
    def before_write(self):
        return None

    def after_write(self, previous):
        pass


def test_paced_commit_resume_and_verify(database, monkeypatch):
    sizes = [len(prepare(SOURCE, item, True)[1]) for item in EXAMPLES]
    monkeypatch.setattr(import_snapshot, "TARGET_BATCH_BYTES", max(sizes))
    description = {
        "ItemCount": len(EXAMPLES), "ExportArn": "synthetic-export",
        "ExportTime": datetime(2026, 12, 29, tzinfo=timezone.utc),
    }

    def batches(source, interrupt=False, items=EXAMPLES):
        for index, item in enumerate(items):
            reader, part = shard([item])
            for kind, data in shard_batches(reader, part, source, True):
                yield kind, ((f"synthetic-shard-{index}", 0), data)
            if index == 1 and interrupt:
                raise ImportRejected("synthetic-interruption")
            yield "done", reader.bytes_read

    def run(batches_fn):
        return load_paced(database, {SOURCE: description}, batches_fn, Unpaced(), schema=SCHEMA)

    def state():
        return database.execute("SELECT state FROM rehearsal_import_test.snapshot_baseline").fetchone()[0]

    with pytest.raises(ImportRejected, match="synthetic-interruption"):
        run(lambda source: batches(source, interrupt=True))
    assert state() == "loading"
    assert database.execute("SELECT count(*) FROM rehearsal_import_test.items").fetchone()[0] == 1

    changed = [{**EXAMPLES[0], "null": {"BOOL": False}}, EXAMPLES[1]]
    with pytest.raises(ImportRejected, match="checkpoint-digest-mismatch"):
        run(lambda source: batches(source, items=changed))
    assert state() == "loading"
    assert run(batches)[0][:5] == (SOURCE, 2, 2, 2, 1)
    assert state() == "verified"
    assert run(batches)[0][:5] == (SOURCE, 2, 2, 2, 1)
    assert database.execute("SELECT count(*) FROM rehearsal_import_test.snapshot_batches").fetchone()[0] == 2

    description["ExportArn"] = "different-export"
    with pytest.raises(ImportRejected, match="baseline-identity-mismatch"):
        run(batches)
    assert state() == "verified"
    description["ExportArn"] = "synthetic-export"
    database.execute("UPDATE rehearsal_import_test.items SET item = item - 'null' WHERE nul_escaped")
    with pytest.raises(ImportRejected, match="target-mismatch"):
        run(batches)
    assert state() == "loading"
