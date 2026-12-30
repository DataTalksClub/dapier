import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

psycopg = pytest.importorskip("psycopg")

from psycopg.types.json import Jsonb

from tools.pg_rehearsal.journal_apply import suppress_reverse
from src.dapier.postgres.scheduler import Scheduler, enqueue_tick, latest_due

MINUTE = timedelta(minutes=1)
WINDOW = 10 * MINUTE
GRACE = timedelta(seconds=15)
PREFIX = "scheduler-fixture-"
REHEARSAL_DB = "dapier_journal_rehearsal"
STAGING_ONLY = pytest.mark.skipif(
    os.environ.get("DAPIER_TEST_JOURNAL") != "1", reason="Requires the staging journal rehearsal DB"
)


def connect():
    return psycopg.connect(
        dbname=REHEARSAL_DB, autocommit=True, connect_timeout=5,
        options="-c statement_timeout=5000 -c idle_in_transaction_session_timeout=15000",
    )


def fixed_time(hour, minute, second=0):
    return datetime(2030, 3, 10, hour, minute, second, tzinfo=timezone.utc)


def due(expression, now, anchor=None, *, window=WINDOW):
    return latest_due(expression, now, anchor, cron_window=window, rate_grace=GRACE)


def test_rate_only_fires_current_tick():
    anchor = fixed_time(8, 0)
    assert due("rate(5 minutes)", fixed_time(8, 14), anchor) is None
    assert due("rate(5 minutes)", fixed_time(8, 15, 10), anchor) == fixed_time(8, 15)
    assert due("rate(5 minutes)", fixed_time(8, 15, 16), anchor) is None
    assert due("rate(5 minutes)", fixed_time(8, 1), anchor) is None
    assert due("rate(1 hour)", fixed_time(9, 0), anchor) == fixed_time(9, 0)
    day = anchor + timedelta(days=1)
    assert due("rate(1 day)", day, anchor) == day


def test_a_long_rate_does_not_lose_its_tick_to_a_short_outage():
    anchor = fixed_time(8, 0)
    day = anchor + timedelta(days=1)
    assert due("rate(1 day)", day + 9 * MINUTE, anchor) == day
    assert due("rate(1 day)", day + 11 * MINUTE, anchor) is None


def test_cron_latest_catch_up_and_window():
    expr = "cron(0/4 8 ? MAR SUN 2030)"
    assert due(expr, fixed_time(8, 11)) == fixed_time(8, 8)
    assert due(expr, fixed_time(8, 11), window=2 * MINUTE) is None
    assert due(expr, fixed_time(8, 11), anchor=fixed_time(8, 9)) is None
    assert due("cron(0 8 L MAR ? 2030)", fixed_time(8, 11)) is None
    assert due("cron(0 8 ? MAR SUN#2 2030)", fixed_time(8, 1)) == fixed_time(8, 0)


@pytest.fixture
def database():
    with connect() as connection:
        connection.execute((Path(__file__).parent / "service.sql").read_text())
        yield connection
        with connection.transaction():
            suppress_reverse(connection)
            connection.execute(
                """
                DELETE FROM dapier_v1.items
                WHERE source IN ('PollTriggersTable', 'ScheduleTriggersTable') AND pk LIKE %s
                """,
                (PREFIX + "%",),
            )
            for table in ("queue_messages", "queue_receipts"):
                connection.execute(
                    f"DELETE FROM dapier_v1.{table} WHERE dedupe_key LIKE %s OR dedupe_key LIKE %s",
                    (f"tick:dapier-poll-{PREFIX}%", f"tick:dapier-schedule-{PREFIX}%"),
                )
            connection.execute(
                "DELETE FROM dapier_v1.schedule_occurrences WHERE rule LIKE %s OR rule LIKE %s",
                (f"dapier-poll-{PREFIX}%", f"dapier-schedule-{PREFIX}%"),
            )


def install(connection, *rules):
    rows = []
    for kind, name, expression, anchor, enabled in rules:
        identifier = PREFIX + name
        item = {
            f"{kind}_id": {"S": identifier}, "expression": {"S": expression},
            "updated_at": {"S": anchor.isoformat()},
        }
        if enabled is not None:
            item["enabled"] = {"BOOL": enabled}
        source = "ScheduleTriggersTable" if kind == "schedule" else "PollTriggersTable"
        rows.append({"source": source, "pk": identifier, "item": item})
    with connection.transaction():
        suppress_reverse(connection)
        connection.execute(
            """
            INSERT INTO dapier_v1.items(source, pk, sk, item)
            SELECT source, pk, '', item FROM jsonb_to_recordset(%s)
                AS trigger(source text, pk text, item jsonb)
            """,
            (Jsonb(rows),),
        )


def messages(connection):
    return connection.execute(
        """
        SELECT body::jsonb FROM dapier_v1.queue_messages
        WHERE dedupe_key LIKE %s OR dedupe_key LIKE %s ORDER BY dedupe_key
        """,
        (f"tick:dapier-poll-{PREFIX}%", f"tick:dapier-schedule-{PREFIX}%"),
    ).fetchall()


@STAGING_ONLY
def test_restart_late_in_the_minute_enqueues_the_latest_poll_tick_once(database):
    tick = fixed_time(8, 21, 4)
    install(database, ("poll", "restart", "rate(1 minute)", tick - 3 * MINUTE, True))
    scheduler = Scheduler(database, cron_window=WINDOW, clock=lambda: tick + timedelta(seconds=31))

    assert scheduler.tick()["enqueued"] == 1
    assert scheduler.tick()["enqueued"] == 0
    assert messages(database) == [
        ({"trigger": "poll", "poll_id": PREFIX + "restart", "time": tick.isoformat()},),
    ]


@STAGING_ONLY
def test_two_schedulers_enqueue_each_enabled_tick_once(database):
    now = fixed_time(8, 21, 10)
    anchor = fixed_time(7, 56)
    install(
        database,
        ("poll", "same", "rate(5 minutes)", anchor, True),
        ("schedule", "same", "cron(0/5 * * * ? *)", anchor, None),
        ("schedule", "disabled", "cron(* * * * ? *)", anchor, False),
    )
    start = Barrier(2)

    def run():
        with connect() as other:
            scheduler = Scheduler(other, clock=lambda: now, cron_window=WINDOW)
            start.wait(timeout=5)
            return scheduler.tick()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(run) for _ in range(2)]
        counts = [result.result(timeout=10) for result in results]
    assert sorted(result["enqueued"] for result in counts) == [0, 2]
    assert messages(database) == [
        ({"trigger": "poll", "poll_id": PREFIX + "same", "time": fixed_time(8, 21).isoformat()},),
        ({"trigger": "schedule", "schedule_id": PREFIX + "same", "time": fixed_time(8, 20).isoformat()},),
    ]
    assert database.execute(
        """
        SELECT count(*), max(attempts) FROM dapier_v1.schedule_occurrences
        WHERE rule LIKE %s OR rule LIKE %s
        """,
        (f"dapier-poll-{PREFIX}%", f"dapier-schedule-{PREFIX}%"),
    ).fetchone() == (2, 1)


@STAGING_ONLY
def test_crash_rolls_back_enqueue_and_occurrence(database):
    now = fixed_time(8, 21)
    install(database, ("poll", "crash", "rate(5 minutes)", now - 5 * MINUTE, True))
    rule = f"dapier-poll-{PREFIX}crash"

    def crash(connection, *args):
        enqueue_tick(connection, *args)
        raise SystemExit(1)

    with pytest.raises(SystemExit):
        Scheduler(database, cron_window=WINDOW, clock=lambda: now, enqueue=crash).tick()
    assert messages(database) == []
    assert database.execute(
        "SELECT count(*) FROM dapier_v1.schedule_occurrences WHERE rule = %s", (rule,)
    ).fetchone() == (0,)

    assert Scheduler(database, cron_window=WINDOW, clock=lambda: now).tick()["enqueued"] == 1
    assert Scheduler(database, cron_window=WINDOW, clock=lambda: now).tick()["enqueued"] == 0
    assert len(messages(database)) == 1


@STAGING_ONLY
@pytest.mark.parametrize("eventual_success", [False, True])
def test_three_attempts_and_backoff(database, eventual_success):
    now = database.execute("SELECT clock_timestamp()").fetchone()[0]
    now = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    interval = timedelta(seconds=75)
    expression = f"cron({now.minute} {now.hour} * * ? *)"
    install(database, ("schedule", "retry", expression, now - MINUTE, True))
    rule = f"dapier-schedule-{PREFIX}retry"
    calls = 0

    def send_then_fail(connection, *args):
        nonlocal calls
        calls += 1
        enqueue_tick(connection, *args)
        if not (eventual_success and calls == 3):
            raise RuntimeError("synthetic enqueue failure")

    scheduler = Scheduler(
        database, cron_window=WINDOW, clock=lambda: now, retry_delay=interval, enqueue=send_then_fail,
    )

    def occurrence():
        return database.execute(
            "SELECT state, attempts, finished_at FROM dapier_v1.schedule_occurrences WHERE rule = %s",
            (rule,),
        ).fetchone()

    assert scheduler.tick()["failed"] == 1
    state, attempts, finished = occurrence()
    assert (state, attempts) == ("failed", 1)
    assert messages(database) == []
    now = finished + interval - timedelta(microseconds=1)
    assert scheduler.tick()["failed"] == 0
    now += timedelta(microseconds=1)
    assert scheduler.tick()["failed"] == 1
    state, attempts, finished = occurrence()
    assert (state, attempts) == ("failed", 2)
    assert messages(database) == []
    now = finished + 2 * interval - timedelta(microseconds=1)
    assert scheduler.tick()["failed"] == 0
    now += timedelta(microseconds=1)
    assert scheduler.tick()["enqueued" if eventual_success else "failed"] == 1
    assert occurrence()[:2] == ("done" if eventual_success else "failed", 3)
    now += 10 * interval
    assert scheduler.tick() == {"enqueued": 0, "failed": 0, "invalid": 0}
    assert calls == 3
    assert len(messages(database)) == int(eventual_success)
