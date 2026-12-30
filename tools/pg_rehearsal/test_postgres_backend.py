"""The application's own store calls through `postgres.install`, and row expiry."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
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
        connection.execute(open(os.path.join(os.path.dirname(__file__), "expiry.sql")).read())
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

    PgTable(source, Recording).query(
        IndexName=index, KeyConditionExpression=Key(keys[0]).eq("x"), ScanIndexForward=False, Limit=50)
    (statement, params), = queries
    with database.transaction(force_rollback=True):
        database.execute("SET LOCAL enable_seqscan = off; SET LOCAL enable_bitmapscan = off")
        plan = "\n".join(line for line, in database.execute(sql.SQL("EXPLAIN ") + statement, params))
    assert f"using {name}" in plan
    assert "Incremental Sort" in plan or "Sort" not in plan or len(keys) == 1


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
