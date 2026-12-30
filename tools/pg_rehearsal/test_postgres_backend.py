"""The application's own store calls through `postgres.install`, and row expiry."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
import os
import time

import pytest

psycopg = pytest.importorskip("psycopg")
ConnectionPool = pytest.importorskip("psycopg_pool").ConnectionPool

from boto3.dynamodb.conditions import Key
from psycopg import sql

from src.dapier import postgres, store
from src.dapier.connections import credentials
from src.dapier.postgres.credentials import CredentialCodec
from src.dapier.postgres.expire import sweep
from src.dapier.postgres.table import PgDynamo, PgTable
from src.dapier.triggers import poll_status
from tools.pg_rehearsal.journal_apply import suppress_reverse
from tools.pg_rehearsal.reverse_apply import EXPIRY
from tools.pg_rehearsal.test_journal import connect

pytestmark = pytest.mark.skipif(
    os.environ.get("DAPIER_TEST_JOURNAL") != "1", reason="Requires the staging journal rehearsal DB")
ROLE = "dapier_render_rehearsal"  # exists already and may not touch any table row


def clear(connection):
    with connection.transaction():
        suppress_reverse(connection)
        connection.execute("TRUNCATE dapier_v1.items, dapier_v1.reverse_journal")


@pytest.fixture
def database(monkeypatch):
    with connect() as connection:
        for name in ("schema", "expiry"):
            connection.execute(open(os.path.join(os.path.dirname(__file__), f"{name}.sql")).read())
        clear(connection)
        monkeypatch.setattr(store, "_factory", None)
        monkeypatch.setattr(os, "environ", dict(os.environ))
        yield connection
        clear(connection)


def test_a_pool_serves_concurrent_calls_and_credentials_stay_encrypted(database):
    with ConnectionPool(kwargs={**database.info.get_parameters(), "password": os.environ["PGPASSWORD"],
                                "autocommit": True}, min_size=1, max_size=4) as pool:
        postgres.install(CredentialCodec("k", {"k": b"k" * 32}), pool.connection)

        def count(_):
            store.table("CURSORS_TABLE").update_item(
                Key={"cursor_id": "shared"}, UpdateExpression="ADD n :one", ExpressionAttributeValues={":one": 1})

        with ThreadPoolExecutor(12) as threads:
            list(threads.map(count, range(120)))
        assert store.table("CURSORS_TABLE").get_item(Key={"cursor_id": "shared"})["Item"]["n"] == 120
        store.table("CREDENTIALS_TABLE").put_item(Item={
            "credential_id": "oauth#1", "version": 1, "value": {"token": "plain-secret"}})
        assert credentials._table().get_item(Key={"credential_id": "oauth#1"})["Item"]["value"]["token"] == "plain-secret"
    stored, = database.execute("SELECT string_agg(item::text, '') FROM dapier_v1.items").fetchone()
    journal, = database.execute("SELECT string_agg(new_image::text, '') FROM dapier_v1.reverse_journal").fetchone()
    assert "plain-secret" not in stored + journal


def test_failed_poll_checks_are_counted_and_a_good_one_clears_them(database):
    poll_status.record("orders", found=1, table_ref=PgTable("CursorsTable", connect))
    for error in ("HTTP 500", "HTTP 502"):
        assert poll_status.record("orders", error=error, table_ref=PgTable("CursorsTable", connect))
    status = poll_status.get("orders", table_ref=PgTable("CursorsTable", connect))
    assert (status["failures"], status["last_error"], status["last_new_count"]) == (2, "HTTP 502", 1)
    assert poll_status.record("orders", table_ref=PgTable("CursorsTable", connect))
    assert poll_status.get("orders", table_ref=PgTable("CursorsTable", connect))["failures"] == 0


def test_only_expired_rows_go_and_the_rollback_journal_records_them(database):
    now = int(time.time())
    postgres.install(None, connect)
    for source, attribute in EXPIRY.items():
        table = store.table(postgres.setting(source))
        for name, expires in {"old": now - 5, "new": now + 3600, "ancient": now - 6 * 365 * 86400, "text": str(now - 5),
                              "none": None}.items():
            table.put_item(Item={**{key: name for key in table.keys},
                                 **({attribute: expires} if expires is not None else {})})
    for number in range(25):
        store.table("AUDIT_TABLE").put_item(Item={"audit_id": f"bulk-{number}", "expires_at": now - 5})
    store.table("CONNECTIONS_TABLE").put_item(Item={"connection_id": "c", "expires_at": now - 5})
    start, = database.execute("SELECT max(position) FROM dapier_v1.reverse_journal").fetchone()

    assert sum(sweep(database, batch=4, limit=8).values()) == 8
    sweep(database, batch=4)
    assert sweep(database) == {}
    left = database.execute("SELECT source, array_agg(pk ORDER BY pk) FROM dapier_v1.items GROUP BY source").fetchall()
    assert dict(left) == {**dict.fromkeys(EXPIRY, ["ancient", "new", "none", "text"]), "ConnectionsTable": ["c"]}
    assert database.execute("SELECT count(*), count(new_image) FROM dapier_v1.reverse_journal WHERE position > %s",
                            (start,)).fetchone() == (len(EXPIRY) + 25, 0)


def test_a_row_extended_while_the_sweep_runs_survives(database):
    now = int(time.time())
    postgres.install(None, connect)
    table = store.table("CURSORS_TABLE")
    table.put_item(Item={"cursor_id": "busy", "expires_at": now - 5})
    with ThreadPoolExecutor(1) as thread, connect() as writer:
        with writer.transaction():
            writer.execute("""UPDATE dapier_v1.items SET item = jsonb_set(item, '{expires_at,N}', to_jsonb(%s::text))
                WHERE source = 'CursorsTable' AND pk = 'busy'""", (str(now + 3600),))
            running = thread.submit(sweep, database)
            time.sleep(0.5)
            assert not running.done()
        assert running.result(timeout=5) == {}
    assert "Item" in table.get_item(Key={"cursor_id": "busy"})


@pytest.mark.parametrize("source, index, keys, name", [
    ("ExecutionsTable", "runs-by-run-id", ("run_id",), "executions_by_run_idx"),
    ("ExecutionsTable", "runs-by-workflow-started", ("workflow_id", "started_at"), "executions_by_workflow_idx"),
    ("TriggerInboxTable", "by-connector-received", ("connector", "received_at"), "inbox_by_connector_idx"),
    ("HostTasksTable", "by-status", ("status",), "host_tasks_by_status_idx"),
    ("AuditTable", "by-time", (), "audit_by_time_idx"),
])
def test_index_queries_read_one_page_in_index_order(database, source, index, keys, name):
    """A sort over the whole partition took over 20 s on a full-size copy."""
    queries = []

    class Recording:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def execute(self, statement, params):
            queries.append((statement, params))
            return database.execute(statement, params)

    if keys:
        PgTable(source, Recording).query(
            IndexName=index, KeyConditionExpression=Key(keys[0]).eq("x"), ScanIndexForward=False, Limit=50)
    else:
        PgTable(source, Recording).newest(index, Limit=50, ExclusiveStartKey={"timestamp": "2026", "audit_id": "x"})
    (statement, params), = queries
    with database.transaction(force_rollback=True):
        if not keys:  # Without rows, reading and sorting the whole table looks as cheap.
            suppress_reverse(database)
            database.execute("""
                INSERT INTO dapier_v1.items (source, pk, sk, item)
                SELECT 'AuditTable', 'c#' || n, '', jsonb_build_object('audit_id', jsonb_build_object('S', 'c#' || n),
                    'timestamp', jsonb_build_object('S', (timestamptz '2026-01-01Z' + n * interval '1 minute')::text))
                FROM generate_series(1, 20000) AS n""")
            database.execute("ANALYZE dapier_v1.audittable")
        database.execute("SET LOCAL enable_seqscan = off; SET LOCAL enable_bitmapscan = off")
        plan = "\n".join(line for line, in database.execute(sql.SQL("EXPLAIN ") + statement, params))
    assert f"using {name}" in plan
    assert "Incremental Sort" in plan or "Sort" not in plan or len(keys) == 1
    if not keys:
        assert "Index Cond" in plan  # A page starts at its place, not at the top.


def test_run_history_sees_the_newest_steps_of_every_workflow(database, monkeypatch):
    """A bounded scan in key order showed only the first workflows of the alphabet."""
    from src.dapier.api import runs

    table = PgTable("ExecutionsTable", lambda: nullcontext(database))

    monkeypatch.setenv("EXECUTIONS_TABLE", "ExecutionsTable")
    monkeypatch.setattr(runs.store, "database", lambda: PgDynamo(lambda: nullcontext(database)))
    monkeypatch.setattr(runs.store, "table", lambda name: table)
    for name, minutes, status in (("a-chatty", range(40), "completed"), ("m-quiet", (5, 6), "completed"),
                                  ("z-last", (41, 42), "failed"), ("z-parked", (1,), "delayed")):
        for minute in minutes:
            table.put_item(Item={
                "execution_id": f"{name}:s:{minute}", "run_id": f"{name}:{minute}", "workflow_id": name, "action_id": "s",
                "status": status, "started_at": f"2026-12-30T10:{minute:02}:00", "finished_at": f"2026-12-30T10:{minute:02}:01",
                "input": {"subject": f"mail {minute}"}, "output": {"resume_at": "2027-01-01T00:00:00"}})
    assert table.index_values("runs-by-workflow-started") == ["a-chatty", "m-quiet", "z-last", "z-parked"]
    monkeypatch.setattr(runs, "NEWEST_OVERVIEW_STEPS", 10)
    monkeypatch.setattr(runs, "NEWEST_STEPS", 10)
    seen = runs.activity(5)
    newest = ["z-last:42", "z-last:41", "a-chatty:39", "a-chatty:38", "a-chatty:37"]
    assert [row["run_id"] for row in seen["runs"]] == newest
    assert [step["run_id"] for step in seen["executions"]] == newest
    assert seen["executions"][0]["input"] == {"subject": "mail 42"} and seen["runs"][0]["event_summary"] == "mail 42"
    assert {name: run["run_id"] for name, run in seen["latest_runs"].items()} == {
        "a-chatty": "a-chatty:39", "m-quiet": "m-quiet:6", "z-last": "z-last:42", "z-parked": "z-parked:1"}
    assert [row["run_id"] for row in runs.recent(5)] == newest
    assert [row["run_id"] for row in runs.recent(9, status="problems", since="2026-12-30T10:42")] == ["z-last:42"]
    assert [row["run_id"] for row in runs.recent(2, before="2026-12-30T10:05")] == ["a-chatty:4", "a-chatty:3"]
    assert runs.delayed_runs("z-parked") == [{"run_id": "z-parked:1", "delayed_until": "2027-01-01T00:00:00"}]
    assert runs.delayed_runs("a-chatty") == []
    assert runs.api_list(5)[1]["paging"]["bounded"] is True


def test_run_search_finds_what_a_search_of_every_whole_step_finds(database, monkeypatch):
    from decimal import Decimal

    from src.dapier.api import runs

    table = PgTable("ExecutionsTable", lambda: nullcontext(database))
    monkeypatch.setenv("EXECUTIONS_TABLE", "ExecutionsTable")
    monkeypatch.setattr(runs.store, "database", lambda: PgDynamo(lambda: nullcontext(database)))
    monkeypatch.setattr(runs.store, "table", lambda name: table)
    inputs = [{"subject": "Order #1234 for Ada"}, {"note": 'She said "yes, now" \\ C:\\temp\nnext line'},
              {"total": Decimal("5.50"), "tags": ["a", "b c"], "paid": True, "gone": None}, {"api_token": "hidden-value"},
              {"name": "M\u00fcnchen caf\u00e9"}, {"odd": "with\0nul Order"}, {"empty": {}, "url": "https://x.example/a?b=1&c=2"}]
    items = []
    for number, data in enumerate(inputs * 3):
        for action in ("first", "last"):
            items.append({
                "execution_id": f"w{number % 2}:{action}:{number}", "run_id": f"w{number % 2}:{number}", "workflow_id": f"w{number % 2}",
                "action_id": action, "status": "failed" if number % 3 == 0 else "completed",
                "started_at": f"2026-12-30T10:{number:02}:00", "error": "Boom 42: bad gateway" if number == 4 else None,
                "input": data, "output": {"ok": number} if action == "last" else None})
            table.put_item(Item=items[-1])
    grouped = runs._grouped(items)
    whole = lambda query: [run for run in sorted(grouped, key=lambda run: -int(run.split(":")[1]))
                           if query.lower() in runs._search_blob(run, grouped[run])]
    seen = lambda query, **filters: [run["run_id"] for run in runs.api_list(100, q=query, **filters)[1]["runs"]]
    read = []
    payloads = runs._step_payloads
    monkeypatch.setattr(runs, "_step_payloads", lambda steps, **kwargs: read.extend(steps) or payloads(steps, **kwargs))
    queries = ["order #1234", "ORDER", "ada", "5.50", "b c", "she said", "yes, now", '"yes', "temp", "c:", "next line", "hidden-value",
               "redacted", "redacted len=12", "api_token", "m\u00fcnchen", "caf", "nul", "x.example/a?b=1&c=2", "boom 42: bad", "gateway",
               "w1:3", "w0", "input", "null", "true", "error", "ok", "a", "zz-nothing", "\\", "_", "%"]
    for step_limit in (1000, 3):  # In one part, and across the borders of many.
        monkeypatch.setattr(runs, "SEARCH_STEPS", step_limit)
        for query in queries:
            assert seen(query) == whole(query), query
            assert seen(query, workflow_id="w1") == [run for run in whole(query) if run[:3] == "w1:"], query
            assert seen(query, status="problems") == [run["run_id"] for run in runs.api_list(100, status="problems")[1]["runs"]
                                                      if run["run_id"] in whole(query)], query
        pages, token = [], None
        while True:
            _, page = runs.api_list(2, q="order", next_token=token)
            pages += [run["run_id"] for run in page["runs"]]
            token = page["paging"]["next"]
            if not token:
                break
        assert pages == whole("order") and len(pages) == 6
    assert not seen("hidden-value") and seen("gateway") == ["w0:4"]
    read.clear()
    # Only the odd rows are read, whose stored text differs from the recorded one.
    assert seen("zz-nothing") == [] and {int(step["run_id"][3:]) % 7 for step in read} == {5}
    assert runs.api_list(100, q="order #1234")[1]["runs"][0]["event_summary"] == "Order #1234 for Ada"


def test_a_workflow_with_a_long_history_is_listed_in_parts(database, monkeypatch):
    """Three workflows had up to 400,000 steps, and their lists ran into the time limit."""
    from src.dapier.api import runs

    table = PgTable("ExecutionsTable", lambda: nullcontext(database))
    monkeypatch.setenv("EXECUTIONS_TABLE", "ExecutionsTable")
    monkeypatch.setattr(runs.store, "database", lambda: PgDynamo(lambda: nullcontext(database)))
    monkeypatch.setattr(runs.store, "table", lambda name: table)
    for number in range(40):  # A run every 15 minutes. Its second step comes a minute after the first.
        for action, minute in (("first", 0), ("last", 1)):
            table.put_item(Item={
                "execution_id": f"busy:{action}:{number:02}", "run_id": f"busy:{number:02}", "workflow_id": "busy", "action_id": action,
                "started_at": f"2026-12-30T{number // 4:02}:{number % 4 * 15 + minute:02}:00+00:00", "input": {"subject": f"mail {number}"},
                "status": "failed" if action == "last" and number in (3, 39) else "completed"})
    read = []
    query = table.query
    monkeypatch.setattr(table, "query", lambda **kwargs: read.append(1) or query(**kwargs))

    def pages(**filters):
        found, token = [], None
        while True:
            _, page = runs.api_list(3, workflow_id="busy", next_token=token, **filters)
            found += page["runs"]
            token = page["paging"]["next"]
            if not token:
                return found, page["paging"]["bounded"]

    whole, bounded = pages()
    assert [run["run_id"] for run in whole] == [f"busy:{number:02}" for number in range(39, -1, -1)] and not bounded
    assert {run["steps"] for run in whole} == {2} and whole[0]["event_summary"] == "mail 39"
    assert whole[36]["resolved_reason"] == "recovered" and not whole[0]["resolved"]
    monkeypatch.setattr(runs, "NEWEST_WORKFLOW_STEPS", 20)
    monkeypatch.setattr(runs, "NEWEST_FILTERED_WORKFLOW_STEPS", 20)
    assert pages() == (whole, False)  # The last page has reached the start.
    read.clear()
    status, first = runs.api_list(3, workflow_id="busy")
    assert first["runs"] == whole[:3] and first["paging"]["bounded"] and len(read) == 1
    listed = lambda **filters: [run["run_id"] for run in runs.api_list(3, workflow_id="busy", **filters)[1]["runs"]]
    assert listed(before="2026-12-30T01:00") == ["busy:03", "busy:02", "busy:01"]
    assert listed(before="2026-12-30T01:00", status="failed") == ["busy:03"]
    assert listed(before="2026-12-30T01:00", q="mail 2") == ["busy:02"] and listed(q="mail 2") == []
    assert runs.api_list(3, workflow_id="busy", q="mail 2")[1]["paging"]["bounded"] is True  # It says that it is not proof.
    assert runs._resolve_run("busy:38")[1]["run_id"] == "busy:38" and runs._resolve_run("busy:02")[0] == 200


def test_the_audit_list_walks_back_in_time(database, monkeypatch):
    """Keys start with the connection, so a bounded scan showed only the first ones of the alphabet."""
    from src.dapier import audit

    table = PgTable("AuditTable", lambda: nullcontext(database))
    for connection, minutes in (("a", range(30)), ("z", range(30, 60))):
        for minute in minutes:
            for number in range(2):  # Two events in the same second.
                table.put_item(Item={
                    "audit_id": f"{connection}#{minute:02}#{number}", "connection_id": connection, "action": "connect",
                    "actor_subject": "op", "outcome": "error" if minute == 3 else "ok",
                    "timestamp": f"2026-12-30T10:{minute:02}:00+00:00"})

    def seen(**filters):
        return [event["audit_id"] for event in audit.api_recent(table=table, **filters)[1]["events"]]

    expected = [f"{'a' if minute < 30 else 'z'}#{minute:02}#{number}" for minute in range(59, -1, -1) for number in (1, 0)]
    assert seen(limit=3) == expected[:3]
    listed, token = [], None
    while True:
        _, page = audit.api_recent(limit=7, next_token=token, table=table)
        listed += [event["audit_id"] for event in page["events"]]
        token = page["paging"]["next"]
        if not token:
            break
    assert listed == expected
    assert seen(outcome="error") == ["a#03#1", "a#03#0"]
    monkeypatch.setattr(audit, "NEWEST_PAGE", 4)  # The filters reach events far behind the first page.
    assert seen(connection_id="a", limit=2) == ["a#29#1", "a#29#0"]
    assert seen(connection_id="A") == [] and seen(actor="nobody") == []
    assert seen(action="CONN", limit=1) == [] and seen(action="Connect", limit=1) == expected[:1]
    assert seen(outcome="error", action="conn", query="ERR") == [] and seen(query="op  ERR") == ["a#03#1", "a#03#0"]
    assert seen(connection_id="a", limit=100) == expected[60:]
    # Queries of 7 minutes: the same answers across their borders, and over empty ones.
    monkeypatch.setattr(audit, "WEEK", timedelta(minutes=7))
    before = "2026-12-30T11:30"
    assert seen(limit=200, before=before) == expected
    assert seen(outcome="error", before=before) == ["a#03#1", "a#03#0"] and seen(outcome="none", before=before) == []
    assert seen(since="2026-12-30T10:20", before=before, limit=200) == expected[:80]
    assert seen(since="2026-12-30T10:58", before="2026-12-30T12:59+02:00") == ["z#58#1", "z#58#0"]
    status, export = audit.api_export(max_rows=5, table=table)
    assert (status, export["count"], export["truncated"]) == (200, 5, True) and expected[4] in export["csv"]


def test_the_inbox_list_shows_the_newest_events_of_every_connector(database, monkeypatch):
    from src.dapier.triggers import inbox

    table = PgTable("TriggerInboxTable", lambda: nullcontext(database))
    monkeypatch.setattr(inbox, "SCAN_WINDOW_ITEMS", 4)
    for name, connector, minutes in (("0", "email", range(20)), ("slack:", "slack", (5, 21)), ("z", "webhook", (22,))):
        for minute in minutes:
            table.put_item(Item={"inbox_id": f"{name}{minute:02}", "connector": connector, "event": "e",
                                 "status": "failed" if minute == 21 else "matched", "received_at": f"2026-12-30T10:{minute:02}:00+00:00"})
    expected = ["z22", "slack:21", "019", "018", "017"]
    first = inbox.api_list(limit=3, table_ref=table)[1]
    assert [event["inbox_id"] for event in first["events"]] == expected[:3]
    second = inbox.api_list(limit=2, next_token=first["paging"]["next"], table_ref=table)[1]
    assert [event["inbox_id"] for event in second["events"]] == expected[3:]
    assert [event["inbox_id"] for event in inbox.api_list(outcome="failed", table_ref=table)[1]["events"]] == ["slack:21"]
    assert first["paging"]["filtered"] is False


def test_the_sweeper_role_can_do_nothing_else(database):
    with database.transaction(force_rollback=True):
        database.execute(f"GRANT USAGE ON SCHEMA dapier_v1 TO {ROLE}")
        database.execute(f"SET LOCAL ROLE {ROLE}")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), database.transaction():
            sweep(database)
        database.execute("RESET ROLE")
        database.execute(f"GRANT EXECUTE ON FUNCTION dapier_v1.delete_expired(integer) TO {ROLE}")
        database.execute(f"SET LOCAL ROLE {ROLE}")
        assert sweep(database) == {}
        with pytest.raises(psycopg.errors.InsufficientPrivilege), database.transaction():
            database.execute("SELECT FROM dapier_v1.items")
