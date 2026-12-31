"""The alarms of a host, on a scratch database and under the role of the clock jobs."""

from datetime import datetime, timedelta, timezone
import json

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
pytest.importorskip("yaml")

from src.dapier import alarm_notify, postgres, store
from src.dapier.engine import worker as handler
from src.dapier.postgres import alarms
from src.dapier.postgres.jobs import ALL
from src.dapier.triggers import email_refusals, telegram_health
from tools.pg_rehearsal.test_services import as_role, command, database  # noqa: F401

QUIET = {"job-runner"}  # Nothing ran yet, so the job runner looks stopped.


@pytest.fixture
def check(database, monkeypatch):  # noqa: F811
    mails = []
    monkeypatch.setattr(alarms.alarm_notify, "send", lambda subject, body: mails.append((subject, body)))

    def run(**options):
        with as_role("jobs")() as connection:
            return set(alarms.step(connection, send=lambda *mail: mails.append(mail), **options))

    run.mails = mails
    return run


def runner_works(database, minutes=0):  # noqa: F811
    database.execute("""INSERT INTO dapier_v1.schedule_occurrences (rule, due_at, state, attempts, finished_at)
        VALUES ('job:clean-up', now() - make_interval(mins => %s), 'done', 1, now() - make_interval(mins => %s))
        ON CONFLICT DO NOTHING""", (minutes, minutes))


def message(database, queue="EventQueue", *, minutes=0, state="ready", error=None, count=1):  # noqa: F811
    database.execute("""
        INSERT INTO dapier_v1.queue_messages (queue, body, message_attributes, system_attributes, state, visible_at,
            enqueued_at, finished_at, last_error)
        SELECT %s, 'private text', '{}', '{}', %s, now() - make_interval(mins => %s), now() - make_interval(mins => %s),
            CASE WHEN %s IN ('done', 'dead') THEN clock_timestamp() END, %s FROM generate_series(1, %s)""",
        (queue, state, minutes, minutes, state, error, count))


def test_queue_alarms_are_mailed_once_and_end(database, check):  # noqa: F811
    assert check() == QUIET
    runner_works(database)
    assert check() == QUIET and check.mails[-1][1].startswith("OK job-runner")
    message(database, minutes=29)
    message(database, "DropboxQueue", minutes=31)
    message(database, count=99)
    message(database, minutes=600, state="done")
    # The hundredth waiting message, and a queue that has no alarm of this kind on AWS.
    assert check() == {"DropboxQueue-age", "EventQueue-depth"}
    assert check() == set() and len(check.mails) == 3
    database.execute("UPDATE dapier_v1.queue_messages SET state = 'done', finished_at = now()")
    assert check() == {"DropboxQueue-age", "EventQueue-depth"} and check.mails[-1][1].count("This is over") == 2
    message(database, "RenderQueue", state="dead")
    message(database, error="job crashed")
    message(database, error="shutdown grace expired")
    assert check() == {"RenderQueue-dead-letters", "EventQueue-worker-errors"}
    assert check() == set()
    # Another dead letter is news. The end of one is not.
    message(database, "RenderQueue", state="dead")
    assert check() == {"RenderQueue-dead-letters"} and "2 messages" in check.mails[-1][1]
    database.execute("DELETE FROM dapier_v1.queue_messages")
    assert check() == set()
    assert "private text" not in json.dumps(check.mails)


def test_only_a_message_that_no_worker_takes_is_late(database, check):  # noqa: F811
    def later(minutes):
        database.execute("""UPDATE dapier_v1.queue_messages SET enqueued_at = enqueued_at - make_interval(mins => %s),
            visible_at = visible_at - make_interval(mins => %s),
            lease_until = lease_until - make_interval(mins => %s)""", (minutes,) * 3)

    def claim(seconds):
        return database.execute("SELECT id, lease_token FROM dapier_v1.queue_claim('EventQueue', 1, %s)", (seconds,)).fetchone()

    runner_works(database)
    check()
    message(database, minutes=29)
    # Fails and waits 15 minutes for each next try, for over an hour in all.
    for _ in range(3):
        assert database.execute("SELECT dapier_v1.queue_nack(%s, %s, 900, 'handler batch failure')", claim(900)).fetchone()[0]
        assert check() == set()
        later(16)
        assert check() == set()
    # A worker holds it. Then that worker stops and no other one takes it.
    claim(900)
    later(14)
    assert check() == set()
    later(30)
    assert check() == set()
    later(2)
    assert check() == {"EventQueue-age"} and "ready for 31 minutes" in check.mails[-1][1]
    claim(900)
    assert check() == {"EventQueue-age"} and check.mails[-1][1].startswith("OK EventQueue-age")
    # An old dead letter that is put back starts to wait now.
    database.execute("""UPDATE dapier_v1.queue_messages SET state = 'dead', lease_token = NULL, lease_until = NULL,
        finished_at = now()""")
    assert check() == {"EventQueue-dead-letters"}
    database.execute("SELECT dapier_v1.queue_redrive(id) FROM dapier_v1.queue_messages")
    assert check() == set()


def test_a_mail_that_failed_is_sent_by_the_next_check(database, check, monkeypatch):  # noqa: F811
    def down(*_):
        raise RuntimeError("SES is away")

    with pytest.raises(RuntimeError):
        with as_role("jobs")() as connection:
            alarms.step(connection, send=down)
    assert check() == QUIET
    # Two services at once: the second leaves the check to the first.
    database.execute("DELETE FROM dapier_v1.alarms")
    with as_role("jobs")() as other, other.transaction():
        other.execute("SELECT pg_advisory_xact_lock(hashtext('dapier_v1.alarms'))")
        assert check() == set()
    assert check() == QUIET


def test_failed_jobs_and_missed_schedules(database, check):  # noqa: F811
    runner_works(database)
    now = datetime.now(timezone.utc)
    failed = "INSERT INTO dapier_v1.schedule_occurrences (rule, due_at, state, attempts, finished_at) VALUES (%s,%s,'failed',%s,now())"
    database.execute(failed, ("job:ErrorDigestFunction", now, 2))
    assert check() == set()
    database.execute(failed, ("job:ConnectionDigestFunction", now, 3))
    assert check() == {"failed-jobs"} and "ConnectionDigestFunction" in check.mails[-1][1]
    assert "ErrorDigest" not in check.mails[-1][1]
    database.execute("""INSERT INTO dapier_v1.schedule_occurrences (rule, due_at, state, attempts, finished_at)
        VALUES ('job:ConnectionDigestFunction', now() + interval '1 second', 'done', 1, now())""")
    assert check() == set()

    table = store.table("SCHEDULE_TRIGGERS_TABLE")
    saved = now - timedelta(hours=3)
    for name, fields in {"works": {}, "stuck": {}, "paused": {"enabled": False}, "new": {"updated_at": now.isoformat()}}.items():
        table.put_item(Item={"schedule_id": name, "expression": "rate(10 minutes)", "updated_at": saved.isoformat(), **fields})
    due = alarms.latest_due("rate(10 minutes)", now - alarms.LATE, saved, cron_window=alarms.LOOK_BACK, rate_grace=alarms.LOOK_BACK)
    done = "INSERT INTO dapier_v1.schedule_occurrences (rule, due_at, state, attempts, finished_at) VALUES (%s,%s,'done',1,now())"
    database.execute(done, ("dapier-schedule-works", due))
    assert check(now=now) == {"missed-schedules"}
    assert "dapier-schedule-stuck." in check.mails[-1][1] and "works" not in check.mails[-1][1]
    database.execute(done, ("dapier-schedule-stuck", due))
    assert check(now=now) == {"missed-schedules"} and check.mails[-1][1].startswith("OK")


def test_the_applications_metrics(database, check, monkeypatch):  # noqa: F811
    runner_works(database)
    check()
    with pytest.MonkeyPatch.context() as patch:
        # The real senders of all three metrics, under the roles that send them.
        patch.setattr(store, "_metrics", postgres.PgMetrics(as_role("worker")))
        handler._note_email_event()
        handler._note_email_event()
        patch.setattr(store, "_metrics", postgres.PgMetrics(as_role("jobs")))
        email_refusals.heartbeat({}, None)
        telegram_health._put_metric(1)
    rows = dict(database.execute("SELECT name, total FROM dapier_v1.metrics").fetchall())
    assert rows == {"EmailEventsReceived": 2, "EmailSenderPolicyRefused": 0, "TelegramWebhookUnhealthy": 1}
    # One bad result, and no history of twelve hours yet.
    assert check() == set()
    past = "INSERT INTO dapier_v1.metrics SELECT %s, date_trunc('minute', now()) - make_interval(mins => %s), %s"
    database.execute(past, ("TelegramWebhookUnhealthy", 5, 1))
    assert check() == {"telegram-webhook"}
    database.execute("DELETE FROM dapier_v1.metrics WHERE name <> 'EmailSenderPolicyRefused'")
    database.execute(past, ("EmailSenderPolicyRefused", 13 * 60, 0))
    assert check() == {"no-email"} and "bridge" in check.mails[-1][1]  # Telegram's check is silent: still an alarm.
    database.execute(past, ("EmailSenderPolicyRefused", 30, 1))
    database.execute(past, ("EmailEventsReceived", 30, 1))
    monkeypatch.setattr(email_refusals, "alarm_details", lambda: "recipient: shop")
    assert check() == {"no-email", "email-refused"} and "recipient: shop" in check.mails[-1][1]
    database.execute(past, ("EmailSenderPolicyRefused", 5 * 24 * 60, 0))
    check()
    assert database.execute("SELECT count(*) FROM dapier_v1.metrics WHERE minute < now() - interval '3 days'").fetchone() == (0,)
    with as_role("scheduler")() as connection, pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("SELECT dapier_v1.record_metric('EmailEventsReceived', 1)")


def test_the_job_runner_notices_when_the_checks_stop(database, check):  # noqa: F811
    def watch():
        with as_role("jobs")() as connection:
            return alarms.watch(connection, send=lambda *mail: check.mails.append(mail))

    assert "alarm-watch" in ALL
    assert (watch(), watch()) == (True, False)  # Once an hour.
    check()
    database.execute("DELETE FROM dapier_v1.items")
    assert watch() is False
    database.execute("UPDATE dapier_v1.alarm_check SET checked_at = now() - interval '11 minutes'")
    assert watch() is True and check.mails[-1][0] == "[dapier] alarm: alarm-checks"


def test_the_command_runs_and_survives_a_refused_mail(database):  # noqa: F811
    from tools.pg_rehearsal.test_services import wait_for

    def checked():
        return database.execute("SELECT count(*) FROM dapier_v1.alarm_check").fetchone()[0]

    runner_works(database)
    with command("alarms", "jobs") as process:
        wait_for(checked, process)
    # With an alarm and no SES it keeps running, and reports nothing as sent.
    database.execute("DELETE FROM dapier_v1.alarm_check; DELETE FROM dapier_v1.schedule_occurrences; DELETE FROM dapier_v1.alarms")
    with command("alarms", "jobs") as process:
        assert "alarm check retries" in process.stderr.readline()
    assert checked() == 0 and database.execute("SELECT count(*) FROM dapier_v1.alarms").fetchone() == (0,)


def test_the_mail_goes_to_the_operator(monkeypatch):
    sent = []
    monkeypatch.setenv("DAPIER_NOTIFY_EMAIL", "operator@example.com")
    monkeypatch.setenv("DAPIER_NOTIFY_EXTRA_EMAILS", "outside@example.com")
    monkeypatch.setenv("DAPIER_ALERT_SENDER", "alerts@example.com")
    monkeypatch.setattr("src.dapier.engine.notify.ses_client", lambda: type("Ses", (), {
        "send_email": lambda self, **mail: sent.append(mail)})())
    assert alarm_notify.send("[dapier] alarm: x", "body") == ["operator@example.com", "outside@example.com"]
    assert sent[0]["Message"]["Subject"]["Data"] == "[dapier] alarm: x"
