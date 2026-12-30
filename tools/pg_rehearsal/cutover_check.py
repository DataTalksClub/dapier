"""Database side of the cutover gates. Reads only, and never contacts AWS.

ready     before the window: everything is installed and the baseline is usable
open      before the first PostgreSQL writer: the copy is complete and nothing ran yet
rollback  before AWS resumes: every change is replayed and no message is left behind
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from src.dapier.postgres.credentials import KeyFileError, check as open_credentials, load_codec

FUNCTIONS = ("queue_claim", "event_queue_claim", "queue_send", "render_claim", "record_reverse_journal",
             "delete_expired", "delete_finished", "service_send", "schedule_rules",
             "record_metric", "alarm_readings")
CREDENTIAL_TABLES = ("CredentialsTable", "ApiTokensTable", "DeviceSessionsTable")
# DynamoDB exports an incremental window of 15 minutes to 24 hours.
WINDOW = timedelta(minutes=15), timedelta(hours=24)


def installed(connection, roles):
    found = {name for name, in connection.execute(
        "SELECT proname FROM pg_proc WHERE pronamespace = to_regnamespace('dapier_v1')")}
    yield "functions installed", not set(FUNCTIONS) - found, sorted(set(FUNCTIONS) - found)
    off = [name for name, in connection.execute("""
        SELECT part.relid::text FROM pg_partition_tree('dapier_v1.items') AS part
        WHERE part.isleaf AND NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid = part.relid
            AND tgname = 'record_reverse_journal' AND tgenabled = 'O')""")]
    yield "rollback journal active on every table", not off, off
    secured, = connection.execute("""SELECT bool_and(relrowsecurity) FROM pg_class
        WHERE oid IN ('dapier_v1.items'::regclass, 'dapier_v1.queue_messages'::regclass)""").fetchone()
    yield "row security on", secured, None
    known = {name: strong for name, strong in connection.execute("""
        SELECT rolname, rolsuper OR rolbypassrls OR pg_has_role(oid, (SELECT relowner FROM pg_class
            WHERE oid = 'dapier_v1.items'::regclass), 'MEMBER') FROM pg_roles WHERE rolname = ANY(%s)""", (roles,))}
    wrong = sorted(role for role in roles if known.get(role, True))
    yield "service roles exist and cannot bypass row security", bool(roles) and not wrong, wrong
    # A database may withhold new functions from PUBLIC. Then only the grants of access.sql count.
    # The render role is left out: render.sql gives it its own four functions.
    refused = [f"{role} {name}" for role, name in connection.execute("""
        SELECT rolname, proname FROM pg_roles, pg_proc WHERE rolname = ANY(%s) AND rolname !~ 'render'
            AND pronamespace = to_regnamespace('dapier_v1') AND prokind = 'f' AND NOT prosecdef
            AND proname <> 'authorize_scheduler_tick' AND NOT has_function_privilege(pg_roles.oid, pg_proc.oid, 'EXECUTE')
        ORDER BY 1, 2""", (roles,))]
    yield "service roles may call the functions", not refused, refused[:5]
    fast, = connection.execute("""SELECT bool_and(proleakproof) FROM pg_proc
        WHERE pronamespace = to_regnamespace('dapier_v1') AND proname = 'item_key'""").fetchone()
    yield "row security can use the indexes (leakproof.sql)", fast, None


def count(connection, statement):
    return connection.execute(statement).fetchone()[0]


def baseline(connection):
    return connection.execute("SELECT snapshot_time, state FROM dapier_v1.snapshot_baseline").fetchone()


def ready(connection, *, roles, now, **_):
    yield from installed(connection, roles)
    moment, state = baseline(connection) or (None, "missing")
    yield "baseline verified", state == "verified", state
    age = now - moment if moment else None
    yield "baseline between 15 minutes and 24 hours old", bool(age) and WINDOW[0] <= age <= WINDOW[1], str(age)
    yield from untouched(connection)


def untouched(connection):
    for name in ("reverse_journal", "queue_messages", "queue_receipts", "schedule_occurrences"):
        rows = count(connection, f"SELECT count(*) FROM dapier_v1.{name}")
        yield f"{name} empty", rows == 0, rows


def opening(connection, *, roles, freeze_second, codec, connect, **_):
    yield from installed(connection, roles)
    moment, state = baseline(connection) or (None, "missing")
    yield "data proven at the freeze second", (moment, state) == (freeze_second, "verified"), str(moment)
    yield from untouched(connection)
    for source in CREDENTIAL_TABLES:
        rows = connection.execute("SELECT count(*) FROM dapier_v1.items WHERE source = %s", (source,)).fetchone()[0]
        yield f"{source} copied", rows > 0, rows
    try:
        yield "every credential opens", True, open_credentials(connect, codec)
    except KeyFileError as error:
        yield "every credential opens", False, str(error)


def rollback(connection, **_):
    last = count(connection, "SELECT coalesce(max(position), 0) FROM dapier_v1.reverse_journal")
    if last and count(connection, "SELECT to_regclass('dapier_v1.reverse_progress') IS NULL"):
        reached = 0
    else:
        reached = last and count(connection, """
            SELECT CASE WHEN count(*) = max(lanes) THEN min(position) ELSE 0 END FROM dapier_v1.reverse_progress""")
    yield "every change replayed", (reached or 0) >= last, f"{reached or 0} of {last}"
    left = dict(connection.execute("""
        SELECT queue || ' ' || state, count(*) FROM dapier_v1.queue_messages WHERE state <> 'done'
            AND NOT starts_with(coalesce(dedupe_key, ''), 'tick:') GROUP BY 1""").fetchall())
    yield "no message left in PostgreSQL", not left, left


GATES = {"ready": ready, "open": opening, "rollback": rollback}


def run(gate, connect, **options):
    with connect() as connection:
        connection.execute("SET default_transaction_read_only = on")
        return [{"check": name, "ok": bool(ok), "found": found}
                for name, ok, found in GATES[gate](connection, connect=connect, **options)]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("gate", choices=GATES)
    parser.add_argument("--role", action="append", default=[], help="database role of a service; repeat for each")
    parser.add_argument("--freeze-second", type=int, help="as returned by freeze.py verify")
    parser.add_argument("--key-file", type=Path)
    args = parser.parse_args()
    if args.gate == "open" and not (args.freeze_second and args.key_file):
        parser.error("open needs --freeze-second and --key-file")
    import psycopg

    try:
        results = run(args.gate, lambda: psycopg.connect(autocommit=True, connect_timeout=10), roles=args.role,
                      now=datetime.now(timezone.utc), codec=load_codec(args.key_file) if args.key_file else None,
                      freeze_second=datetime.fromtimestamp(args.freeze_second or 0, timezone.utc))
    except KeyFileError as error:
        parser.exit(1, f"{error}\n")
    except psycopg.Error as error:
        parser.exit(1, f"Check stopped ({type(error).__name__}).\n")
    print(json.dumps(results, indent=2, default=str))
    failed = [result["check"] for result in results if not result["ok"]]
    parser.exit(1 if failed else 0, "NO-GO: " + "; ".join(failed) + "\n" if failed else "GO\n")


if __name__ == "__main__":
    main()
