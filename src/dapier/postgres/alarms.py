"""Mail the operator when Dapier on a host is in trouble, as the CloudWatch alarms do on AWS.

A change is mailed once, through SES, to the operator addresses. If the mail fails, the
next check tries again. This service and the job runner watch each other: a runner that
stopped is an alarm here, and the runner's ``AlarmWatch`` job mails if the checks stop.
"""

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging

import psycopg

from .. import alarm_notify
from ..triggers import schedule_times
from . import connect, install, log_to_stderr
from .scheduler import latest_due, until_stopped

logger = logging.getLogger(__name__)
# The same limits as template.yaml.
OLDEST_SECONDS, WAITING = 1800, 100
RUNNER_SECONDS = 20 * 60  # The clean-up job runs every five minutes.
LATE, LOOK_BACK = timedelta(minutes=5), timedelta(hours=1)
WATCH_SECONDS = 10 * 60


@dataclass(frozen=True)
class Alarm:
    name: str
    active: bool
    reason: str
    seen: str = ""  # When this changes during an alarm, it is mailed again.
    recovery: bool = True  # Whether the end is mailed too.


def missed_ticks(connection, now):
    """Enabled triggers whose last tick, five minutes ago or more, never reached the queue."""
    rows = connection.execute("""
        SELECT source, pk, item #>> '{expression,S}', coalesce(item #>> '{updated_at,S}', item #>> '{created_at,S}')
        FROM dapier_v1.items WHERE source IN ('PollTriggersTable', 'ScheduleTriggersTable')
            AND coalesce((item #>> '{enabled,BOOL}')::boolean, true)""").fetchall()
    missed = []
    for source, name, expression, saved in rows:
        rule = f"dapier-{'poll' if source == 'PollTriggersTable' else 'schedule'}-{name}"
        try:
            due = latest_due(expression, now - LATE, schedule_times.parse_time(saved), cron_window=LOOK_BACK,
                             rate_grace=LOOK_BACK)
        except (schedule_times.ExpressionError, OverflowError):
            missed.append(rule)
            continue
        if due and not connection.execute("""SELECT 1 FROM dapier_v1.schedule_occurrences
                WHERE rule = %s AND due_at = %s AND state = 'done'""", (rule, due)).fetchone():
            missed.append(rule)
    return sorted(missed)


def evaluate(readings, missed):
    """Every alarm, active or not."""
    history = readings["metric_history_seconds"] or 0
    for queue, found in sorted(readings["queues"].items()):
        oldest = found["oldest_seconds"] or 0
        yield Alarm(f"{queue}-age", oldest >= OLDEST_SECONDS,
                    f"A message in {queue} is ready for {oldest / 60:.0f} minutes and no worker took it. "
                    "Is the worker for this queue running?")
        yield Alarm(f"{queue}-depth", found["waiting"] >= WAITING, f"{found['waiting']} messages wait in {queue}.")
        yield Alarm(f"{queue}-dead-letters", found["dead"] > 0,
                    f"{found['dead']} messages in {queue} failed every attempt. They are kept for 14 days.",
                    seen=str(found["last_dead"]), recovery=False)
        yield Alarm(f"{queue}-worker-errors", found["broken"] > 0,
                    f"{found['broken']} messages in {queue} crashed, timed out or raised an error. They are tried again.",
                    recovery=False)
    jobs = readings["failed_jobs"]
    yield Alarm("failed-jobs", bool(jobs), "These clock jobs failed three times: " + ", ".join(
        name.removeprefix("job:") for name in sorted(jobs)) + ".", seen=json.dumps(jobs, sort_keys=True), recovery=False)
    silent = readings["job_runner_seconds"]
    yield Alarm("job-runner", silent is None or silent > RUNNER_SECONDS,
                "The clean-up job has not finished for 20 minutes. Is the job runner running?")
    yield Alarm("missed-schedules", bool(missed), "These triggers did not fire in time: "
                + ", ".join(missed[:20]) + ". Is the scheduler running?", seen=json.dumps(missed))
    yield Alarm("no-email", history > 12 * 3600 and readings["mail_12_hours"] == 0,
                "No email reached the workflow engine for 12 hours. Check SES, the intake function, SQS and the bridge.")
    yield Alarm("email-refused", readings["refused_24_hours"] > 0,
                "Mail to an enabled workflow address was refused because of its sender.", recovery=False)
    results = readings["telegram"]
    yield Alarm("telegram-webhook", history > 12 * 60 and not results or len(results) >= 2 and min(results) >= 1,
                "Telegram does not deliver to a trigger, or its check stopped. "
                "Run `dapier webhooks telegram-health`.")


def refusals():
    from ..triggers.email_refusals import alarm_details

    try:
        return "\n\n" + alarm_details()
    except Exception as error:  # The alarm matters more than its details.
        return f"\n\nThe details could not be read ({type(error).__name__})."


def step(connection, *, now=None, send=alarm_notify.send):
    """One check. Returns the names that were mailed."""
    now = now or datetime.now(timezone.utc)
    with connection.transaction():
        # A second copy of this service waits for the first to stop.
        if not connection.execute("SELECT pg_try_advisory_xact_lock(hashtext('dapier_v1.alarms'))").fetchone()[0]:
            return []
        readings, = connection.execute("SELECT dapier_v1.alarm_readings()").fetchone()
        before = {name: (active, seen) for name, active, seen in connection.execute(
            "SELECT name, active, seen FROM dapier_v1.alarms").fetchall()}
        news, lines = [], []
        for alarm in evaluate(readings, missed_ticks(connection, now)):
            was, seen = before.get(alarm.name, (False, ""))
            if alarm.active == was and (not alarm.active or alarm.seen == seen):
                continue
            news.append(alarm)
            if alarm.active:
                lines.append((alarm.name, f"ALARM {alarm.name}\n{alarm.reason}"
                              + (refusals() if alarm.name == "email-refused" else "")))
            elif alarm.recovery:
                lines.append((alarm.name, f"OK {alarm.name}\nThis is over."))
        if lines:
            names = ", ".join(name for name, _ in lines)
            send(f"[dapier] alarm: {names}"[:200], "\n\n".join(text for _, text in lines) + "\n")
        # Saved after the mail. A crash in between repeats the mail and never loses it.
        for alarm in news:
            connection.execute("""INSERT INTO dapier_v1.alarms (name, active, seen) VALUES (%s,%s,%s)
                ON CONFLICT (name) DO UPDATE SET active = excluded.active, seen = excluded.seen,
                    changed_at = clock_timestamp()""", (alarm.name, alarm.active, alarm.seen))
        connection.execute("""INSERT INTO dapier_v1.alarm_check (checked_at) VALUES (clock_timestamp())
            ON CONFLICT (only_row) DO UPDATE SET checked_at = excluded.checked_at""")
        connection.execute("SELECT dapier_v1.delete_old_metrics()")
    return [name for name, _ in lines]


def watch(connection, *, send=alarm_notify.send):
    """The other direction, run by the job runner. Mails once an hour while the checks are silent."""
    from ..triggers import seen

    age, = connection.execute(
        "SELECT extract(epoch FROM clock_timestamp() - max(checked_at)) FROM dapier_v1.alarm_check").fetchone()
    if age is not None and age < WATCH_SECONDS:
        return False
    hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    if not seen.claim("alarm-watch", hour, ttl_days=2):
        return False
    send("[dapier] alarm: alarm-checks", "ALARM alarm-checks\nThe alarm service has not checked anything for "
         "10 minutes. Until it runs again, no other Dapier alarm is sent.\n")
    return True


def serve(stop, *, interval=60, connect=connect):
    while not stop.is_set():
        try:
            with connect() as connection:
                mailed = step(connection)
            if mailed:
                logger.info("alarms mailed: %s", ", ".join(mailed))
        except Exception as error:
            logger.warning("alarm check retries after %s", type(error).__name__)
        stop.wait(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="print the active alarms, mail nothing, fail if there are any")
    args = parser.parse_args()
    log_to_stderr()
    if args.once:
        try:
            with connect() as connection:
                readings, = connection.execute("SELECT dapier_v1.alarm_readings()").fetchone()
                missed = missed_ticks(connection, datetime.now(timezone.utc))
        except psycopg.Error as error:
            parser.exit(2, f"{type(error).__name__}\n")
        active = [alarm for alarm in evaluate(readings, missed) if alarm.active]
        print("\n".join(f"{alarm.name}: {alarm.reason}" for alarm in active) or "no alarms")
        parser.exit(1 if active else 0)
    # Reads trigger and inbox rows for the refusal details, and no credentials.
    install(None)
    until_stopped(serve)


if __name__ == "__main__":
    main()
