"""Plan and enqueue due EventBridge-style ticks on the rehearsal database."""

import json
from datetime import datetime, timedelta, timezone

from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from src.dapier.triggers import schedule_times

from .import_snapshot import decode, strings

THREE_ATTEMPTS = 3
LEASE_SECONDS = 60


def latest_due(expression, now, anchor, *, cron_window, rate_grace):
    kind, schedule = schedule_times._parse(expression)
    if kind == "rate":
        if anchor is None:
            raise schedule_times.ExpressionError("A rate rule needs a saved anchor")
        period = timedelta(seconds=schedule)
        periods = (now - anchor) // period
        due = anchor + periods * period
        return due if periods > 0 and now - due <= rate_grace else None

    if schedule.tz_name.upper() != "UTC":
        raise schedule_times.ExpressionError("The rehearsal scheduler requires UTC cron")
    start = now - cron_window
    if anchor is not None:
        start = max(start, anchor)
    return max(schedule.fires(start, now), default=None)


def enqueue_tick(connection, rule, due, payload):
    connection.execute(
        "SELECT dapier_v1.queue_send('EventQueue', %s, '{}'::jsonb, 0, %s, '{}'::jsonb)",
        (json.dumps(payload), f"tick:{rule}:{due.isoformat()}"),
    )


class Scheduler:
    def __init__(
        self, connection, *, cron_window, clock=lambda: datetime.now(timezone.utc),
        rate_grace=timedelta(seconds=30), retry_delay=timedelta(seconds=60), enqueue=enqueue_tick,
    ):
        if cron_window <= timedelta(0) or not timedelta(0) <= rate_grace < timedelta(minutes=1):
            raise ValueError("Invalid cron catch-up window or rate grace")
        if retry_delay <= timedelta(0):
            raise ValueError("Positive retry delay is required")
        self.connection = connection
        self.cron_window = cron_window
        self.clock = clock
        self.rate_grace = rate_grace
        self.retry_delay = retry_delay
        self.enqueue = enqueue

    def tick(self):
        """One scheduler iteration. Returns counts of enqueues, failures and invalid rules."""
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("An aware scheduler clock is required")
        if self.connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("The scheduler needs an idle connection to commit independently")
        now = now.astimezone(timezone.utc)
        counts = {"enqueued": 0, "failed": 0, "invalid": 0}
        with self.connection.transaction():
            # Serialize scheduler decisions with other schedulers and disables.
            # Row locks also protect the absent-occurrence case before claim.
            rows = self.connection.execute(
                """
                SELECT source, item, nul_escaped FROM dapier_v1.items
                WHERE source IN ('PollTriggersTable', 'ScheduleTriggersTable')
                    AND coalesce((item #>> '{enabled,BOOL}')::boolean, true)
                ORDER BY source, pk
                FOR UPDATE
                """
            ).fetchall()

            plans = []
            payloads = {}
            for source, stored, escaped in rows:
                item = strings(stored, decode) if escaped else stored
                kind = "poll" if source == "PollTriggersTable" else "schedule"
                id_field = f"{kind}_id"
                rule_id = item[id_field]["S"]
                rule = f"dapier-{kind}-{rule_id}"
                anchor = schedule_times.parse_time(
                    item.get("updated_at", {}).get("S") or item.get("created_at", {}).get("S")
                )
                try:
                    due = latest_due(
                        item.get("expression", {}).get("S"), now, anchor,
                        cron_window=self.cron_window, rate_grace=self.rate_grace,
                    )
                except (schedule_times.ExpressionError, OverflowError):
                    counts["invalid"] += 1
                    continue
                plans.append({
                    "rule": rule, "due": due.isoformat() if due is not None else None,
                    "anchor": anchor.isoformat() if anchor is not None else None,
                })
                payloads[rule] = {"trigger": kind, id_field: rule_id}

            if plans:
                work = self._eligible_ticks(plans, now)
                for rule, moment in work:
                    payload = {**payloads[rule], "time": moment.isoformat()}
                    outcome = self._deliver(rule, moment, payload)
                    if outcome:
                        counts[outcome] += 1
        return counts

    def _eligible_ticks(self, plans, now):
        rows = self.connection.execute(
            """
            SELECT plan.rule, occurrence.due_at, occurrence.attempts, occurrence.state,
                   occurrence.finished_at, occurrence.lease_until, clock_timestamp()
            FROM jsonb_to_recordset(%s) AS plan(rule text, due timestamptz, anchor timestamptz)
            JOIN dapier_v1.schedule_occurrences AS occurrence USING (rule)
            WHERE occurrence.due_at = plan.due OR (
                occurrence.attempts < %s AND occurrence.state IN ('failed', 'leased')
                AND occurrence.due_at <= %s AND (plan.anchor IS NULL OR occurrence.due_at > plan.anchor)
            )
            """,
            (Jsonb(plans), THREE_ATTEMPTS, now),
        ).fetchall()
        eligible = {
            (plan["rule"], datetime.fromisoformat(plan["due"]))
            for plan in plans if plan["due"] is not None
        }
        for rule, moment, attempt, state, finished_at, lease_until, database_now in rows:
            key = (rule, moment)
            eligible.discard(key)
            if attempt >= THREE_ATTEMPTS or state == "done":
                continue
            if state == "failed" and now >= finished_at + self.retry_delay * (2 ** (attempt - 1)):
                eligible.add(key)
            if state == "leased" and lease_until <= database_now:
                eligible.add(key)
        return sorted(eligible)

    def _deliver(self, rule, due, payload):
        token = self.connection.execute(
            "SELECT dapier_v1.occurrence_claim(%s, %s, %s)", (rule, due, LEASE_SECONDS)
        ).fetchone()[0]
        if token is None:
            return None

        try:
            # A rollback here also undoes a partially executed enqueue. The
            # outer transaction retains the attempt and records its backoff.
            with self.connection.transaction():
                self.enqueue(self.connection, rule, due, payload)
        except Exception:
            outcome = "failed"
        else:
            outcome = "enqueued"

        ok = outcome == "enqueued"
        finished = self.connection.execute(
            "SELECT dapier_v1.occurrence_finish(%s, %s, %s, %s, %s)",
            (rule, due, token, ok, None if ok else "enqueue_failed"),
        ).fetchone()[0]
        if not finished:
            raise RuntimeError("The occurrence lease expired before scheduler settlement")
        return outcome
