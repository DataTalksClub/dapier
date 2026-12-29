from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("psycopg")

from tools.pg_rehearsal.delta_apply import apply_delta, change
from tools.pg_rehearsal.import_snapshot import ImportRejected, canonical, prepare
from tools.pg_rehearsal.test_import import EXAMPLES, SCHEMA, SOURCE, database, import_items  # noqa: F401

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
END = START + timedelta(hours=1)
BASE = [*EXAMPLES, {"execution_id": {"S": "gone"}}, {"execution_id": {"S": "same"}, "n": {"N": "1"}}]
CHANGED = {**EXAMPLES[1], "text": {"S": "new\0"}}
ADDED = {"execution_id": {"S": "added"}, "n": {"N": "2.00"}}
AFTER = [EXAMPLES[0], CHANGED, BASE[3], ADDED]


def record(new=None, old=None):
    images = {name: image for name, image in (("NewImage", new), ("OldImage", old)) if image}
    return {"Keys": {"execution_id": (new or old)["execution_id"]}, **images}


CHANGES = [record(CHANGED, EXAMPLES[1]), record(ADDED), record(old=BASE[2]), record(BASE[3], BASE[3]),
           # Created and deleted inside the window: the baseline never held it.
           {"Keys": {"execution_id": {"S": "brief"}}}]


def run(database, changes, after, start=START):
    return apply_delta(
        database, [SOURCE], lambda source: changes,
        lambda source: (len(after), [prepare(SOURCE, item, False)[0] for item in after]),
        start=start, end=END, schema=SCHEMA)


@pytest.fixture
def baseline(database):  # noqa: F811
    import_items(database, BASE)
    database.execute("CREATE TABLE rehearsal_import_test.snapshot_baseline (snapshot_time timestamptz, state text)")
    database.execute("INSERT INTO rehearsal_import_test.snapshot_baseline VALUES (%s, 'verified')", (START,))
    return database


def state(conn):
    rows = conn.execute("SELECT pk, item::text FROM rehearsal_import_test.items ORDER BY pk").fetchall()
    return rows, conn.execute("SELECT snapshot_time FROM rehearsal_import_test.snapshot_baseline").fetchone()[0]


def test_delta_matches_the_later_snapshot(baseline):
    assert run(baseline, CHANGES, AFTER) == {SOURCE: (2, 1, 4)}
    assert state(baseline)[1] == END
    with pytest.raises(ImportRejected, match="delta-baseline-mismatch"):
        run(baseline, CHANGES, AFTER)


@pytest.mark.parametrize("dropped", [0, 1, 2])
def test_a_missing_change_rolls_everything_back(baseline, dropped):
    before = state(baseline)
    with pytest.raises(ImportRejected, match="delta-mismatch:ExecutionsTable"):
        run(baseline, CHANGES[:dropped] + CHANGES[dropped + 1:], AFTER)
    assert state(baseline) == before


def test_delta_must_start_at_the_baseline(baseline):
    with pytest.raises(ImportRejected, match="delta-baseline-mismatch"):
        run(baseline, CHANGES, AFTER, start=START - timedelta(seconds=1))


def test_rejects_malformed_records():
    with pytest.raises(ImportRejected, match="delta-key-mismatch"):
        change(SOURCE, {"Keys": {"execution_id": {"S": "a"}}, "NewImage": {"execution_id": {"S": "b"}}})
    with pytest.raises(ImportRejected, match="delta-key-shape"):
        change(SOURCE, {"Keys": {"inbox_id": {"S": "a"}}, "OldImage": {}})
    assert change(SOURCE, record(CHANGED))[3] and "\\u0000" not in canonical(change(SOURCE, record(CHANGED))[2])
