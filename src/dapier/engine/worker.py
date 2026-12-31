import json
import logging
import math
import os
import time
import uuid
from decimal import Decimal

from ..clock import now_iso
from ..connectors.ingress import normalize_event, processing_id
from ..triggers import failure_counts, inbox
from . import _run_connector, usage
from .logic_pkg import CompletedStep, RunSuspended, resume_chain, run_chain
from .history import is_redacted, redact
from .matching import all_workflows, matches
from .notify import notify_auto_pause, notify_failure


logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Parked runs: the envelope a suspended run leaves on the event queue
# (engine.logic_pkg's RunSuspended note has the scheme). The worker detects it
# before any trigger-event handling: it is not an event, it is a run.
RESUME_KEY = "dapier_resume"

# SQS DelaySeconds caps one parking hop at 15 minutes; a wait longer than
# that chains: every resume that lands before ``resume_at`` re-enqueues the
# continuation for the remainder (900 + 900 + ... until the moment has
# passed and the captured remainder replays).
MAX_DELAY_QUEUE_SECONDS = 900

# A workflow opts into retries with a top-level ``retry:`` mapping; attempts
# is the total try count (1 = a single attempt, the default) and
# backoff_seconds the SQS delay between tries. Values outside the bounds clamp.
RETRY_ATTEMPT_BOUNDS = (1, 5)
RETRY_BACKOFF_BOUNDS = (1, 900)
RETRY_DEFAULTS = {"attempts": 1, "backoff_seconds": 60}

# Steps the engine runs itself (engine.logic_pkg) rather than dispatching to a
# connector runner; their failures are configuration problems a repeat cannot
# fix, so they fall through to the failure path at once.
LOGIC_STEP_TYPES = frozenset({"filter", "condition", "delay", "paths", "for_each", "union"})

# Zapier-style auto-pause: after this many consecutive failed runs the
# workflow is paused (``auto_paused`` on the stored definition; matching
# refuses it like a disabled one) until an operator re-enables it. The YAML
# key ``auto_pause_after:`` overrides the count; ``0``/``false`` switches the
# trip wire off.
AUTO_PAUSE_DEFAULT = 5


def auto_pause_threshold(workflow):
    """The workflow's consecutive-failure trip wire: how many failed runs in
    a row pause it. The default AUTO_PAUSE_DEFAULT unless the definition's
    ``auto_pause_after:`` says otherwise; ``0``/``false`` disables (None)."""
    value = (workflow or {}).get("auto_pause_after")
    if value is None or value is True:
        return AUTO_PAUSE_DEFAULT
    if value is False:
        return None
    try:
        threshold = int(value)
    except (TypeError, ValueError):
        return AUTO_PAUSE_DEFAULT
    return threshold if threshold > 0 else None


def retry_policy(workflow):
    """The workflow's retry policy, clamped; None when it does not opt in.

    Without the key (or with a non-mapping value) a failed run behaves
    exactly as before: one attempt, then the failure path. Steps that handle
    their own failure (``on_fail``/``on_error``) never reach this policy —
    their author already decided what a failure means.
    """
    retry = (workflow or {}).get("retry")
    if not isinstance(retry, dict):
        return None
    return {
        "attempts": _clamp(retry.get("attempts", RETRY_DEFAULTS["attempts"]),
                           *RETRY_ATTEMPT_BOUNDS),
        "backoff_seconds": _clamp(retry.get("backoff_seconds", RETRY_DEFAULTS["backoff_seconds"]),
                                  *RETRY_BACKOFF_BOUNDS),
    }


def _clamp(value, low, high):
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError):
        return low


def _message_attempt(record):
    """The attempt counter this SQS message carries (0 = first pass).

    The counter travels as a message attribute so it never pollutes the
    event body: matching and replay read the body as pure trigger data.
    """
    try:
        return int(record["messageAttributes"]["retry_attempt"]["stringValue"])
    except (KeyError, TypeError, ValueError):
        return 0


def _notification_attempt(record):
    """Scheduled attempts plus this message's native queue deliveries."""
    try:
        receives = max(1, int((record.get("attributes") or {}).get("ApproximateReceiveCount", "1")))
    except (TypeError, ValueError):
        receives = 1
    return max(0, _message_attempt(record)) + receives


class LeaseBusy(Exception):
    """A redelivery hit a step whose processing lease is still live.

    Raised instead of silently skipping the step: the record goes back on
    the queue (batchItemFailure, no failure notice) and the next attempt
    either finds the step finished (dedupe: skip) or the lease expired
    (the first holder died; take over and run).
    """


def _note_email_event():
    """Feed EmailEventsQuietAlarm: one datapoint per email event consumed.

    Email intake breaks upstream leave no backlog to alarm on — nothing
    arrives, so every queue metric reads zero and healthy. Twelve quiet
    hours page the operator. Emission must never fail the record: an
    unexported datapoint is a missed alarm, a raised one is a dropped
    email.
    """
    try:
        from .. import store

        store.metrics().put_metric_data(
            Namespace="Dapier/Triggers",
            MetricData=[{"MetricName": "EmailEventsReceived",
                         "Value": 1, "Unit": "Count"}])
    except Exception:
        logger.info("email event metric emission failed", exc_info=True)


def normalize_payload(payload):
    """SES envelope unwrap, then per-connector normalization
    (src/dapier/connectors/ingress.py)."""
    if payload.get("Type") == "Notification" and isinstance(payload.get("Message"), str):
        payload = json.loads(payload["Message"])
    return normalize_event(payload)


def _execution_id(workflow_id, action_id, event):
    return f"{workflow_id}:{action_id}:{processing_id(event)}"


def _run_id(workflow_id, event):
    """One run = one workflow's handling of one trigger event."""
    return f"{workflow_id}:{event.get('id', '')}"


# The trigger envelope every step records as its ``input``: capped higher
# than SQS resume envelopes so an ordinary webhook or email event (hook bodies
# run to 200 KB, email bodies to 60 KB apiece) still replays from run history —
# api/runs.replay_event refuses a truncated input. Events too big even for
# this keep that explicit refusal.
TRIGGER_INPUT_LIMIT = 65_000
# Step outputs in EXECUTIONS_TABLE are recovered by downstream steps on retry
# or replay (_quota_pending), so structured extractions (e.g. 20 sponsors with
# blurbs) and mailbox formatters that duplicate a 60 KB email body across
# ``text`` and ``text_body`` (~120 KB) must not be clipped on retry; 150 KB
# output + 65 KB input stays well under DynamoDB's 400 KB item limit.
STEP_OUTPUT_LIMIT = 150_000


def _trim(value, limit=6000):
    """Cap a captured step value so execution items stay far below the
    DynamoDB 400 KB limit; oversized values keep a JSON preview."""
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        text = json.dumps(str(value))
    if len(text) <= limit:
        return value
    return {"truncated": True, "preview": text[:limit]}


def _stored(value, limit=6000):
    """Trim a step value for an execution item and make it DynamoDB-safe:
    the resource API rejects Python floats (a decision step's confidence
    and probabilities), so they are written as Decimals."""
    text = json.dumps(_trim(redact(value), limit),
                      default=lambda v: _loaded(v) if isinstance(v, Decimal) else str(v))
    return json.loads(text, parse_float=Decimal)


def _loaded(value):
    """Undo :func:`_stored` for a recovered output: the resource API reads
    numbers back as Decimals, which later steps' templating and JSON
    serialization do not accept."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: _loaded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_loaded(item) for item in value]
    return value


def _is_pending(workflow_id, action_id, event, action_type=None, retry_attempt=None):
    from .. import store
    from botocore.exceptions import ClientError

    table = store.table("EXECUTIONS_TABLE")
    now = int(time.time())
    item = {
        "execution_id": _execution_id(workflow_id, action_id, event),
        "run_id": _run_id(workflow_id, event),
        "workflow_id": workflow_id,
        "action_id": action_id,
        "connector": event.get("connector"),
        "event_type": event.get("event"),
        "correlation_id": event.get("correlation_id") or event.get("id"),
        "status": "processing",
        "started_at": now_iso(),
        "lease_until": now + 300,
        "expires_at": now + 90 * 86400,
        # Step telemetry for the run view: the action type and the event data
        # every action in the flow receives as its input. The input is the
        # trigger envelope, so it gets the replay-sized cap (run-history
        # replay re-injects it); outputs keep the small step cap.
        "input": _stored(event.get("data") or {}, limit=TRIGGER_INPUT_LIMIT),
    }
    if action_type:
        item["action_type"] = action_type
    if retry_attempt:
        # Run history shows the retry: this step record belongs to a later
        # attempt of the same event.
        item["retry_attempt"] = int(retry_attempt)
    if event.get("occurred_at"):
        item["occurred_at"] = event["occurred_at"]
    try:
        table.put_item(
            Item=item,
            ConditionExpression=("attribute_not_exists(execution_id) OR "
                                 "(#status <> :completed AND #status <> :filtered AND lease_until < :now)"),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":now": now, ":completed": "completed", ":filtered": "filtered"},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        # Another delivery of this event holds the step's lease. A step that
        # already finished is plain dedupe — skip it. One still processing
        # must not be passed over (the chain would run downstream steps on
        # missing outputs): raise so the record is retried until the lease
        # decides — holder finished → skip, holder died → lease expires and
        # this attempt takes over.
        existing = table.get_item(Key={"execution_id": item["execution_id"]}).get("Item") or {}
        if existing.get("status") in ("completed", "filtered"):
            return False
        raise LeaseBusy(
            f"step '{action_id}' of {workflow_id} is still processing a previous "
            "delivery of this event; the record will be retried"
        ) from None
    return True


def _mark_completed(workflow_id, action_id, event, output=None, duration_ms=None,
                    status="completed"):
    """Close out a step; ``status`` is ``completed`` or ``filtered`` (a filter
    stopped the chain — quiet, but visible in run history). A step that failed
    under ``on_error: continue|run`` also closes out here, as ``failed``: the
    step is handled, so the run goes on instead of failing."""
    from .. import store

    sets = ["#status = :status", "finished_at = :finished", "expires_at = :expires"]
    names = {"#status": "status"}
    values = {
        ":status": status,
        ":finished": now_iso(),
        ":expires": int(time.time()) + 90 * 86400,
    }
    if output is not None:
        sets.append("#output = :output")
        names["#output"] = "output"
        values[":output"] = _stored(output, limit=STEP_OUTPUT_LIMIT)
    if duration_ms is not None:
        sets.append("duration_ms = :duration")
        values[":duration"] = int(duration_ms)
    store.table("EXECUTIONS_TABLE").update_item(
        Key={"execution_id": _execution_id(workflow_id, action_id, event)},
        UpdateExpression="SET " + ", ".join(sets),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )
    if status == "completed" and os.environ.get("TASK_USAGE_TABLE"):
        try:
            usage.add_task(workflow_id)
        except Exception:
            # Usage is a metric, not a step outcome — a rollup failure must
            # never fail the run that produced the task.
            logger.info("task usage rollup failed", exc_info=True)


def _release_action(workflow_id, action_id, event, exc=None, duration_ms=None):
    from .. import store

    now = int(time.time())
    message = (str(exc) or exc.__class__.__name__) if exc is not None else "Action failed"
    sets = [
        "#status = :failed", "finished_at = :finished", "#error = :error",
        "lease_until = :lease", "expires_at = :expires",
    ]
    names = {"#status": "status", "#error": "error"}
    values = {
        ":failed": "failed",
        ":finished": now_iso(),
        ":error": message[:500],
        ":lease": now - 1,
        ":expires": now + 90 * 86400,
    }
    if duration_ms is not None:
        sets.append("duration_ms = :duration")
        values[":duration"] = int(duration_ms)
    store.table("EXECUTIONS_TABLE").update_item(
        Key={"execution_id": _execution_id(workflow_id, action_id, event)},
        UpdateExpression="SET " + ", ".join(sets),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def execute(event, before_action=None, after_action=None, on_action_error=None):
    """Match and run every workflow the event picks up — the worker's path.

    Same matching, same hooks, same dispatch as ``engine.execute`` (the
    test-run path, which must never park), plus the one thing the shared
    engine cannot do: a delay step past the inline sleep cap raises
    ``RunSuspended``, and the suspension only knows the chain it unwound
    from — here it is tagged with the workflow and event it parked, so the
    handler can leave the run's continuation on the queue (``_park_suspension``).
    The raise happens only after the sweep: every other matching workflow
    still runs, and extra suspensions park inline — one workflow's long
    delay must not silence its siblings (the handler completes the record,
    so nothing would re-deliver them). Matching, hooks and dispatch stay in
    lockstep with engine.execute.
    """
    matched = []
    suspended = []
    for workflow in all_workflows():
        if matches(workflow, event):
            matched.append(workflow["id"])
            try:
                run_chain(
                    workflow["id"], workflow.get("actions", []), event, _run_connector,
                    before_action=before_action,
                    after_action=after_action,
                    on_action_error=on_action_error,
                )
            except RunSuspended as susp:
                susp.workflow_id = workflow["id"]
                susp.event = event
                suspended.append(susp)
            else:
                # A completed run is a success (a filter stop counts too):
                # the consecutive-failure streak that trips the auto-pause
                # starts over. Best-effort — never a run's problem.
                failure_counts.reset(workflow["id"])
    if suspended:
        # The handler parks the one raised suspension and completes the
        # record — which would strand every other workflow this event
        # matched (no redelivery follows a completed record). So each
        # suspension beyond the first parks right here, and only the first
        # propagates. A failed inline park escapes past RunSuspended: the
        # record fails, the event re-runs, and leases skip the steps that
        # already ran — the same recovery the handler's park path relies on.
        for susp in suspended[1:]:
            _park_suspension(susp)
        raise suspended[0]
    return matched


def _sqs():
    from .. import store

    return store.queue()


def _enqueue_resume(workflow_id, event, resume_at, segments, step_outputs,
                    delay_action_id=None, *, paused_ids=None, queue=None):
    """Leave one parked run's continuation on the event queue.

    The parked delay step itself never re-runs: logic closed it out
    ``delayed`` through the after hook (run history shows the pause) and
    excluded it from the resume segments. ``paused_ids`` is every step the
    unwind closed out ``delayed`` (the delay itself, innermost, plus any
    branch/loop wrappers) — the resume closes them ``completed`` again once
    the run gets past the pause. The envelope carries the absolute
    ``resume_at`` — not a countdown — so chained hops stay exact no matter
    when each one lands; ``DelaySeconds`` is the remaining wait, capped at
    ``MAX_DELAY_QUEUE_SECONDS``.
    """
    remaining = max(float(resume_at) - time.time(), 0.0)
    chunk = int(min(math.ceil(remaining), MAX_DELAY_QUEUE_SECONDS))
    # Step outputs ride at the run-record cap: the resume envelope crosses
    # SQS (256 KB messages) and the event queue, and one oversized output
    # must not strand the whole continuation.
    trimmed_outputs = {
        action_id: {**entry, "output": _trim(entry.get("output"))}
        for action_id, entry in (step_outputs or {}).items()
        if isinstance(entry, dict)
    }
    body = json.dumps({
        RESUME_KEY: {
            "workflow_id": workflow_id,
            "event": event,
            "resume_at": float(resume_at),
            "delay_action_id": delay_action_id,
            "paused_ids": paused_ids or (
                [delay_action_id] if delay_action_id else []),
            "segments": segments,
            "step_outputs": trimmed_outputs,
            "run_id": _run_id(workflow_id, event or {}),
        }
    }, default=str)
    (queue if queue is not None else _sqs()).send_message(
        QueueUrl=os.environ["EVENT_QUEUE_URL"],
        MessageBody=body,
        DelaySeconds=chunk,
    )
    return chunk


def _park_suspension(susp, *, queue=None):
    """Park a run that hit a delay past the inline sleep cap.

    Not a failure: the suspension already closed the delay step out through
    the after hook, so parking is one enqueue of the continuation envelope.
    """
    return _enqueue_resume(
        susp.workflow_id, susp.event, susp.resume_at,
        susp.segments, susp.step_outputs, susp.delay_action_id,
        paused_ids=susp.paused_ids, queue=queue,
    )


def _run_steps(run_id):
    """The run's step records, read the way the runs API reads them: one GSI
    query over the same index api/runs.py groups runs by."""
    from boto3.dynamodb.conditions import Key

    from .. import store

    return store.table("EXECUTIONS_TABLE").query(
        IndexName="runs-by-run-id",
        KeyConditionExpression=Key("run_id").eq(str(run_id)),
    ).get("Items", [])


def _cancel_paused_step(workflow_id, action_id, event):
    """A suspended run that must not continue — its workflow was unpublished,
    disabled, or deleted, or an operator cancelled it — closes its parked
    steps out ``cancelled`` instead of ``completed``, so run history shows a
    deliberate stop, not a pause. The write is conditional on the step still
    being ``delayed``, so a resume landing on one side and an operator cancel
    on the other cannot double-write a step: exactly one of them wins."""
    if os.environ.get("EXECUTIONS_TABLE"):
        from .. import store
        from botocore.exceptions import ClientError

        try:
            store.table("EXECUTIONS_TABLE").update_item(
                Key={"execution_id": _execution_id(workflow_id, action_id, event)},
                UpdateExpression=("SET #status = :status, finished_at = :finished, "
                                  "expires_at = :expires"),
                ConditionExpression="#status = :delayed",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":status": "cancelled",
                    ":delayed": "delayed",
                    ":finished": now_iso(),
                    ":expires": int(time.time()) + 90 * 86400,
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            # The step is no longer parked (a sibling delivery resumed it, or
            # the cancel came from the other side): nothing left to close out.


def _pause_cancelled(workflow_id, event, run_id, paused):
    """Whether an operator cancelled the parked run while the envelope was in
    flight: one consistent read of the run's step records, and any paused
    step reading ``cancelled`` — api_cancel's mark — means the remainder must
    not run. The still-``delayed`` siblings close out ``cancelled`` too, and
    the caller drops the envelope. Steps the read cannot see (nothing
    recorded under the run yet) keep the replay as today: the check only ever
    stops a run it can see was cancelled."""
    if not run_id or not paused or not os.environ.get("EXECUTIONS_TABLE"):
        return False
    recorded = {str(item.get("action_id") or ""): item.get("status")
                for item in _run_steps(run_id)}
    if not any(recorded.get(action_id) == "cancelled" for action_id in paused):
        return False
    for action_id in paused:
        _cancel_paused_step(workflow_id, action_id, event)
    return True


def _close_paused_step(workflow_id, action_id, event, *, count_usage=False):
    """The resume arrived, so the run got past its pause: a step the unwind
    had closed out ``delayed`` reads ``completed`` again. Same record update
    as ``_mark_completed`` minus the output (the pause summary stays on the
    record); only the delay step itself counts a usage task — the wrappers
    merely carried the pause out of their branches.
    """
    if os.environ.get("EXECUTIONS_TABLE"):
        from .. import store

        store.table("EXECUTIONS_TABLE").update_item(
            Key={"execution_id": _execution_id(workflow_id, action_id, event)},
            UpdateExpression=("SET #status = :status, finished_at = :finished, "
                              "expires_at = :expires"),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":status": "completed",
                ":finished": now_iso(),
                ":expires": int(time.time()) + 90 * 86400,
            },
        )
    if count_usage and os.environ.get("TASK_USAGE_TABLE"):
        try:
            usage.add_task(workflow_id)
        except Exception:
            logger.info("task usage rollup failed", exc_info=True)


def _mark_reused(workflow_id, event, *, action_id, action_type=None, output=None):
    """Record a replayed-from-step run's earlier step as ``reused``.

    Replay-from-step (api/runs.py) resumes a run through this module's
    resume envelope with the earlier steps' recorded outputs seeded in —
    those steps do not run again, but the rerun's history should still show
    them: without a record the rerun would read as if the chain started at
    the replayed step. One row per reused step, status ``reused`` (a new
    rollup-invisible status: neither success nor failure — the run's own
    outcome comes from the steps that did re-execute), carrying the recorded
    output that was seeded into the ``steps`` context. Only envelopes that
    name ``reused_steps`` write anything: a delay resume's parked steps are
    real records already, never rewritten here.
    """
    if not os.environ.get("EXECUTIONS_TABLE") or not str(action_id or "").strip():
        return
    from .. import store

    now = int(time.time())
    item = {
        "execution_id": _execution_id(workflow_id, str(action_id), event),
        "run_id": _run_id(workflow_id, event),
        "workflow_id": workflow_id,
        "action_id": str(action_id),
        "connector": event.get("connector"),
        "event_type": event.get("event"),
        "correlation_id": event.get("correlation_id") or event.get("id"),
        "status": "reused",
        # Already expired on purpose: when the resumed segment re-executes a
        # step that also carries a reused marker (the from-step sits inside a
        # condition branch), _is_pending's takeover branch needs
        # ``lease_until < now`` to succeed. A row without the attribute can
        # never be taken over — a live case pinned this replay in LeaseBusy
        # until the record dead-lettered.
        "lease_until": now,
        "started_at": now_iso(),
        "finished_at": now_iso(),
        "expires_at": now + 90 * 86400,
        "input": _stored(event.get("data") or {}, limit=TRIGGER_INPUT_LIMIT),
    }
    if action_type:
        item["action_type"] = str(action_type)
    if output is not None:
        item["output"] = _stored(output, limit=STEP_OUTPUT_LIMIT)
    store.table("EXECUTIONS_TABLE").put_item(Item=item)


def _resume_run(resume, *, queue=None):
    """Continue a parked run from its ``dapier_resume`` envelope.

    An arrival can predate ``resume_at`` (the 900s cap chained the wait):
    the envelope goes straight back on the queue for the remainder and
    nothing runs early. Once the moment has passed, the run still answers to
    the workflow's current state — the fresh-event path re-matches on every
    delivery, so the parked continuation checks here instead: a workflow
    that was unpublished, disabled, auto-paused, or deleted cancels the
    parked steps and the envelope is consumed (no replay, no redrive), as
    does a run an operator cancelled in the meantime. Otherwise the paused
    steps close out
    ``completed`` (the pause is over) and the captured segments replay
    through the same conditional-write step leases as a fresh run, so
    redeliveries of the continuation stay safe; a further delay in the
    remainder suspends again and the handler parks the run once more.
    """
    workflow_id = str(resume.get("workflow_id") or "")
    event = resume.get("event")
    if not workflow_id or not isinstance(event, dict):
        logger.info("resume envelope carries nothing to run; dropping",
                    extra={"run_id": resume.get("run_id")})
        return None
    # A replay-from-step envelope carries the freshly minted replay event,
    # which for email carries the inbound contract; normalize it through
    # the same path as a fresh delivery so its templates read the routed
    # shape (a parked delay's event is already normalized and passes
    # through unchanged).
    event = normalize_payload(event)
    if float(resume.get("resume_at") or 0.0) > time.time():
        return _enqueue_resume(
            workflow_id, event, resume["resume_at"],
            resume.get("segments") or [], resume.get("step_outputs"),
            resume.get("delay_action_id"),
            paused_ids=resume.get("paused_ids"),
            queue=queue,
        )
    # Envelopes parked before ``paused_ids`` existed carry only
    # ``delay_action_id`` — close that one out rather than leaving a stale
    # ``delayed`` record behind.
    paused = [str(action_id) for action_id in
              (resume.get("paused_ids")
               or ([resume["delay_action_id"]] if resume.get("delay_action_id") else []))
              if action_id]
    workflow = next((candidate for candidate in all_workflows()
                     if candidate.get("id") == workflow_id), None)
    if workflow is None or not workflow.get("enabled", True) or workflow.get("auto_paused"):
        # Gone, disabled, or auto-paused while this run was parked: the
        # continuation must not run (a parked run succeeding past the pause
        # would read as the workflow still working).
        for action_id in paused:
            _cancel_paused_step(workflow_id, action_id, event)
        logger.info("suspended run dropped: workflow is gone, disabled or auto-paused",
                    extra={"run_id": resume.get("run_id"), "workflow_id": workflow_id})
        return None
    if _pause_cancelled(workflow_id, event,
                        resume.get("run_id") or _run_id(workflow_id, event), paused):
        logger.info("suspended run dropped: cancelled by an operator",
                    extra={"run_id": resume.get("run_id"), "workflow_id": workflow_id})
        return None
    if paused:
        for position, action_id in enumerate(paused):
            _close_paused_step(workflow_id, action_id, event,
                               count_usage=(position == 0))
    # A replay-from-step envelope (api/runs.py) lists the earlier steps it
    # seeded from history: record them as ``reused`` in the rerun's run
    # history before the remainder executes. Written only once the run is
    # actually going ahead — a dropped envelope (workflow gone, operator
    # cancel) records nothing.
    for reused in resume.get("reused_steps") or []:
        if not isinstance(reused, dict):
            continue
        output = reused.get("output")
        if (reused.get("action_type") == "storage_get" and isinstance(output, dict)
                and is_redacted(output.get("value"))):
            output = _run_connector({"type": "storage_get", "key": output["key"]},
                                    event, workflow_id)
            resume.setdefault("step_outputs", {})[reused["action_id"]] = {
                "status": "completed", "output": output, "secret": True}
        _mark_reused(workflow_id, event, action_id=reused.get("action_id"),
                     action_type=reused.get("action_type"),
                     output=reused.get("output"))
    try:
        result = resume_chain(
            workflow_id, resume.get("segments") or [], event, _run_connector,
            before_action=_quota_pending, after_action=_mark_completed,
            on_action_error=_release_action,
            step_outputs=resume.get("step_outputs") or {},
        )
    except RunSuspended as susp:
        # A chained wait (or another delay later in the remainder): the
        # unwound segments carry what is left; identify the run for the park.
        susp.workflow_id = workflow_id
        susp.event = event
        raise
    # The resumed run completed — a success for the streak counter, same as
    # a fresh run (engine.execute's reset).
    failure_counts.reset(workflow_id)
    return result


def _schedule_event(payload):
    """Normalize a schedule trigger fire into a dapier event.

    The EventBridge target input replaces the whole event, so the payload
    names the trigger and the fire's id and time are minted here.
    """
    schedule_id = payload["schedule_id"]
    fired_at = now_iso()
    return {
        "schema_version": "1.0",
        "id": f"{schedule_id}-{uuid.uuid4()}",
        "correlation_id": f"{schedule_id}-{fired_at}",
        "connector": "schedule",
        "event": "schedule.triggered",
        "source": schedule_id,
        "occurred_at": fired_at,
        "data": {
            "schedule": schedule_id,
            "utc_time": fired_at,
        },
    }


def _note_schedule_fire(event, outcome=None, matched=None, error=None):
    """Record a schedule fire on its schedule's history (the Schedules tab's
    "did it run?"). Only schedule events; best-effort, never raises."""
    if not isinstance(event, dict) or event.get("connector") != "schedule":
        return
    try:
        from ..triggers import schedule_triggers

        if outcome is None:
            outcome = schedule_triggers.RAN if matched else schedule_triggers.NO_LISTENERS
        schedule_triggers.record_fire(event, outcome, matched, error)
    except Exception:
        logger.warning("schedule fire not recorded", extra={"event_id": event.get("id")})


def _failed_workflow(exc):
    workflow = getattr(exc, "dapier_workflow", None)
    return [workflow] if workflow else []


def _poll_failure_event(event):
    """A minimal envelope naming a failed poll-trigger fire.

    The EventBridge target input is a constant (no per-fire id), so the
    notice id mints a uuid: each failed fire notifies once. The shape is
    what ``notify_failure``'s ingress path reads (connector ``poll`` with
    ``data.poll`` naming the trigger); there is no workflow behind the
    failure, so it resolves to the operator recipient.
    """
    poll_id = event.get("poll_id")
    return {
        "schema_version": "1.0",
        "id": str(uuid.uuid4()),
        "correlation_id": f"poll:{poll_id}",
        "connector": "poll",
        "event": "poll.failed",
        "source": poll_id,
        "data": {"poll": poll_id},
    }


def _quota_pending(workflow_id, action_id, event, action_type=None,
                   retry_attempt=None):
    """The worker's step gate: the account's monthly task budget first
    (``usage.enforce`` raises ``QuotaExceeded`` once it is spent, and
    ``_run_step`` fails the step like a connector), then the lease/dedupe
    check. Test runs enter through engine.execute without the worker's
    hooks, so editor tests neither burn tasks nor hit the limit.
    """
    usage.enforce(workflow_id)
    return _pending_or_completed(workflow_id, action_id, event, action_type,
                                 retry_attempt=retry_attempt)


def _pending_or_completed(workflow_id, action_id, event, action_type=None,
                          retry_attempt=None):
    """Claim the step or restore its output and control flow on redelivery."""
    pending = _is_pending(workflow_id, action_id, event, action_type,
                          retry_attempt=retry_attempt)
    if pending:
        return True
    from .. import store
    saved = store.table("EXECUTIONS_TABLE").get_item(
        Key={"execution_id": _execution_id(workflow_id, action_id, event)}, ConsistentRead=True,
    ).get("Item") or {}
    if saved.get("status") not in ("completed", "filtered"):
        raise LeaseBusy(f"completed step {action_id} was not available for recovery")
    return CompletedStep(saved.get("status", "completed"), _loaded(saved.get("output")))


def _attempt_hooks(attempt):
    """Step-telemetry hooks for one attempt of an event.

    Shape-identical to the plain hooks (first pass = attempt 0 = the default
    behavior); a later attempt marks its step records with the attempt number
    so run history shows the retry.
    """

    def before_action(workflow_id, action_id, event, action_type=None):
        return _quota_pending(workflow_id, action_id, event, action_type,
                              retry_attempt=attempt or None)

    return {
        "before_action": before_action,
        "after_action": _mark_completed,
        "on_action_error": _release_action,
    }


def _retry_policy_for_error(exc):
    """The workflow's retry policy for an action failure, or None."""
    workflow_id = getattr(exc, "dapier_workflow", None)
    if not workflow_id or getattr(exc, "dapier_step_type", "") in LOGIC_STEP_TYPES:
        return None, None
    workflow = next(
        (item for item in all_workflows() if item.get("id") == workflow_id), None)
    return workflow_id, retry_policy(workflow)


def _retry_policy_exhausted(exc, event, attempt):
    """True when the failing workflow has an explicit retry policy whose
    attempts are now spent.

    Once a workflow's own retry policy is exhausted, the worker has already
    run every configured attempt and notified the operator; returning the
    record in ``batchItemFailures`` would force it through five more native
    SQS visibility-timeout cycles (5 x 900s = 75 minutes) and trip
    EventQueueAgeAlarm on an already-finalized failure.
    """
    if not isinstance(event, dict) or not event.get("id"):
        return False
    _, policy = _retry_policy_for_error(exc)
    return bool(policy and attempt + 1 >= policy["attempts"])


def _schedule_retry(exc, event, attempt, *, queue=None):
    """Re-enqueue a failed action run when the workflow's retry policy has
    attempts left; True when the retry was scheduled.

    The event goes back on the queue with the policy's delay and the next
    attempt number as a message attribute, so the rerun enters through the
    normal dispatch path (completed steps stay leased out for a while). The
    record is then handled: no batch failure, no failure notification — the
    worker's failure path (notify, auto-pause) applies only once the attempts
    are exhausted. Only action failures retry: a logic-step failure is a
    configuration problem a repeat cannot fix, and a step that handles its
    own failure (on_fail/on_error) never reaches the worker at all.
    """
    if not isinstance(event, dict) or not event.get("id"):
        return False
    workflow_id, policy = _retry_policy_for_error(exc)
    if not policy or attempt + 1 >= policy["attempts"]:
        return False
    next_attempt = attempt + 1
    failed_step = getattr(exc, "dapier_step_id", None)
    if failed_step:
        _annotate_retry(workflow_id, failed_step, event, next_attempt)
    (queue if queue is not None else _sqs()).send_message(
        QueueUrl=os.environ["EVENT_QUEUE_URL"],
        MessageBody=json.dumps(event),
        DelaySeconds=policy["backoff_seconds"],
        MessageAttributes={
            "retry_attempt": {"DataType": "Number", "StringValue": str(next_attempt)},
        },
    )
    logger.info("retry scheduled", extra={
        "workflow_id": workflow_id, "event_id": event.get("id"),
        "attempt": next_attempt, "delay_seconds": policy["backoff_seconds"],
    })
    return True


def _annotate_retry(workflow_id, action_id, event, attempt):
    """Mark the failed step with the attempt the retry will run, so history
    shows the pending retry even before it fires."""
    from .. import store

    store.table("EXECUTIONS_TABLE").update_item(
        Key={"execution_id": _execution_id(workflow_id, action_id, event)},
        UpdateExpression="SET retry_attempt = :attempt",
        ExpressionAttributeValues={":attempt": int(attempt)},
    )


def _failed_event_id(payload):
    """The event id a failed record was working on, for the failure counter's
    redelivery guard: a plain trigger event's id, or the id inside a parked
    run's continuation envelope (whose body is not itself an event)."""
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get(RESUME_KEY), dict):
        return (payload[RESUME_KEY].get("event") or {}).get("id")
    return payload.get("id")


def _auto_pause_on_failure(exc, payload):
    """Count a finalized failed run; pause the workflow when the streak trips.

    Runs where the failure path runs — retries exhausted, the record about to
    fail and its failure notice about to go out. The counter (triggers.
    failure_counts, the cursors table) counts once per failed event — the
    redeliveries of the failed record never count — and at the workflow's
    ``auto_pause_after`` threshold the stored definition gains ``auto_paused``
    (api.designer_store.api_auto_pause), which the matcher refuses like a
    disabled workflow. True when this failure did the pausing, so the caller
    sends the auto-pause notice (notify.notify_auto_pause) after the failure
    email. Everything here is best-effort bookkeeping: an unconfigured
    counter, a workflow that only exists as a stored trigger (nothing to
    pause), or a publish hiccup must never turn a failed run into a broken
    failure path.
    """
    workflow_id = getattr(exc, "dapier_workflow", None)
    if not workflow_id:
        return False
    try:
        workflow = next((item for item in all_workflows()
                         if item.get("id") == workflow_id), None)
        if workflow is None:
            return False
        threshold = auto_pause_threshold(workflow)
        if threshold is None:
            return False
        from ..api import designer_store

        error = str(exc) or exc.__class__.__name__
        count, tripped = failure_counts.record_failure(
            workflow_id, error,
            event_id=_failed_event_id(payload), threshold=threshold)
        if not tripped:
            return False
        logger.info("auto-pausing workflow after %d consecutive failed runs",
                    count, extra={"workflow_id": workflow_id})
        return designer_store.api_auto_pause(workflow_id, error=error) is not None
    except Exception:
        logger.info("auto-pause bookkeeping failed", exc_info=True)
        return False


def _emit_failure_notice(exc, event, *, paused=False):
    """Best-effort operator email; a send failure must not hide the run error."""
    try:
        notify_failure(exc, event)
        if paused:
            notify_auto_pause(exc, event)
    except Exception:
        logger.exception("failure notice failed")


def _report_unmatched_zoom(event):
    """Record a failed execution and alert the operator when a Zoom event
    matches no workflow, so unmatched Zoom deliveries never drop silently."""
    exc = RuntimeError(f"Zoom event '{event.get('event')}' matched no workflow")
    logger.error("zoom event matched no workflow", extra={
        "event": event.get("event"), "event_id": event.get("id"),
    })
    if os.environ.get("EXECUTIONS_TABLE"):
        try:
            from .. import store

            now = int(time.time())
            stamp = now_iso()
            item = {
                "execution_id": _execution_id("zoom-unmatched", "match-workflow", event),
                "run_id": _run_id("zoom-unmatched", event),
                "workflow_id": "zoom-unmatched",
                "action_id": "match-workflow",
                "action_type": "trigger",
                "connector": event.get("connector"),
                "event_type": event.get("event"),
                "correlation_id": event.get("correlation_id") or event.get("id"),
                "status": "failed",
                "error": str(exc)[:500],
                "started_at": stamp,
                "finished_at": stamp,
                "lease_until": now - 1,
                "expires_at": now + 90 * 86400,
                "input": _stored(event.get("data") or {}, limit=TRIGGER_INPUT_LIMIT),
            }
            if event.get("occurred_at"):
                item["occurred_at"] = event["occurred_at"]
            store.table("EXECUTIONS_TABLE").put_item(
                Item=item,
            )
        except Exception:
            logger.warning("recording unmatched zoom failure failed",
                           extra={"event_id": event.get("id")}, exc_info=True)
    _emit_failure_notice(exc, event)


def _poll_now(message):
    """Run one manual poll check; failures are logged and notified like a
    scheduled fire's, never re-raised (no SQS retry of an operator click)."""
    from ..triggers import poll_triggers

    try:
        return poll_triggers.run_poll_now(message)
    except Exception as exc:
        logger.exception("poll now failed", extra={"poll_id": (message or {}).get("poll_id")})
        _emit_failure_notice(exc, _poll_failure_event({"poll_id": (message or {}).get("poll_id")}))
        return None


def handler(event, _context):
    if isinstance(event, dict) and event.get("dapier_rpc"):
        from .runtime_rpc import dispatch
        try:
            return dispatch(event)
        except Exception as exc:
            # Provider implementations redact credential and token details.
            return {"rpc_error": str(exc)}
    if isinstance(event, dict) and event.get("trigger") == "poll" and event.get("poll_id"):
        # EventBridge invokes the function directly (dapier-poll-* rules):
        # fetch one page, emit each new item as its own event.
        try:
            from ..triggers import poll_triggers

            poll_triggers.fire(event["poll_id"])
        except Exception as exc:
            logger.exception("poll trigger failed", extra={"poll_id": event.get("poll_id")})
            _emit_failure_notice(exc, _poll_failure_event(event))
            raise
        return {"executed": event["poll_id"]}
    if isinstance(event, dict) and event.get("trigger") == "schedule" and event.get("schedule_id"):
        # EventBridge invokes the function directly: the target input names
        # the trigger, and the envelope carries the fire's id and time.
        normalized = None
        try:
            normalized = _schedule_event(event)
            matched = execute(
                normalized,
                **_attempt_hooks(0),
            )
        except RunSuspended as susp:
            # The run parked on a long delay; the continuation re-enters
            # through the event queue when the wait is over. Not a failure.
            _note_schedule_fire(normalized, matched=[susp.workflow_id])
            _park_suspension(susp)
        except Exception as exc:
            logger.exception("schedule trigger failed", extra={"schedule_id": event.get("schedule_id")})
            if not _schedule_retry(exc, normalized, 0):
                _note_schedule_fire(normalized, "failed", _failed_workflow(exc), exc)
                _emit_failure_notice(exc, normalized,
                                     paused=_auto_pause_on_failure(exc, normalized))
                raise
            _note_schedule_fire(normalized, "retrying", _failed_workflow(exc), exc)
        else:
            _note_schedule_fire(normalized, matched=matched)
        return {"executed": event["schedule_id"]}
    failures = []
    for record in event.get("Records", []):
        payload = None
        inbox_id = None
        attempt = _message_attempt(record)
        try:
            payload = json.loads(record["body"])
            if (isinstance(payload, dict) and "connector" not in payload
                    and isinstance(payload.get("poll_now"), dict)):
                # Poll now (POST …/poll-triggers/<name>/check): one manual
                # fire. Not a trigger event, so no inbox row of its own (the
                # items it finds get theirs). A failed check is recorded in
                # the poll's health row and not retried — the operator asked
                # once, the schedule keeps going.
                _poll_now(payload["poll_now"])
                continue
            if (isinstance(payload, dict) and "connector" not in payload
                    and isinstance(payload.get(RESUME_KEY), dict)):
                # A parked run's continuation, not a trigger event: no inbox
                # record, no matching — the captured remainder replays as-is.
                _resume_run(payload[RESUME_KEY])
                continue
            from ..triggers import email_provenance

            if not email_provenance.has_valid_provenance(payload, record):
                # Do not normalize: that can fetch raw MIME and stage files.
                # Retain only the envelope for operator inspection.
                untrusted = payload
                if payload.get("Type") == "Notification":
                    untrusted = json.loads(payload["Message"])
                if untrusted.get("contract") == "inbound-email":
                    untrusted = {"id": untrusted.get("event_id"), "connector": "email",
                                 "event": "message.received", "data": untrusted}
                inbox_id = inbox.record(untrusted)
                inbox.ignore(inbox_id, error=email_provenance.INVALID_PROVENANCE_ERROR)
                logger.warning("inbound email ignored: invalid provenance; event_id=%s; "
                               "no workflow ran; use dapier workflows test for synthetic events",
                               untrusted.get("id"))
                continue
            payload = normalize_payload(payload)
            if payload.get("connector") == "email":
                _note_email_event()
            inbox_id = inbox.record(payload)
            from ..triggers.email_from import rejected as _sender_rejected

            if _sender_rejected(payload):
                from ..triggers import email_refusals

                inbox.ignore(inbox_id, error="sender not allowed")
                email_refusals.signal(payload)
                continue
            matched = execute(
                payload,
                **_attempt_hooks(attempt),
            )
        except LeaseBusy as exc:
            # Not a failure: the event is already being handled. Requeue for
            # the lease to decide, quietly.
            logger.info("step lease busy; requeueing record", extra={
                "message_id": record.get("messageId"), "reason": str(exc)})
            inbox.complete(inbox_id, None, error="requeued: a delivery is still in flight")
            failures.append({"itemIdentifier": record.get("messageId")})
        except RunSuspended as susp:
            # The run parked on a long delay. The continuation re-enters
            # through the event queue when the wait is over; a park that
            # cannot enqueue fails the record so the event re-runs (leases
            # dedupe the steps that already ran, the delay suspends again).
            logger.info("run parked on a long delay", extra={
                "message_id": record.get("messageId"), "run_id": susp.workflow_id})
            try:
                _park_suspension(susp)
            except Exception as park_exc:
                logger.exception("parking suspended run failed",
                                 extra={"message_id": record.get("messageId")})
                inbox.complete(inbox_id, None, error=park_exc)
                failures.append({"itemIdentifier": record.get("messageId")})
            else:
                inbox.complete(inbox_id, [susp.workflow_id])
                _note_schedule_fire(payload, matched=[susp.workflow_id])
        except Exception as exc:
            logger.exception("workflow record failed", extra={"message_id": record.get("messageId")})
            if _schedule_retry(exc, payload, attempt):
                # The retry owns the record now: no batch failure, no failure
                # notice. The inbox row notes the pending attempt; the retry's
                # own close-out rewrites it (matched, or the final failure).
                inbox.complete(inbox_id, None, error="retry scheduled: a later "
                               "attempt is pending on the event queue")
                _note_schedule_fire(payload, "retrying", _failed_workflow(exc), exc)
                continue
            inbox.complete(inbox_id, None, error=exc)
            _note_schedule_fire(payload, "failed", _failed_workflow(exc), exc)
            exhausted = _retry_policy_exhausted(exc, payload, attempt)
            # Workflow retry counters count scheduled attempts; native queue
            # receives count redeliveries when no workflow retry took over.
            # When an explicit retry policy is exhausted, finalize and notify
            # now rather than returning batchItemFailures into the 900s SQS
            # visibility-timeout redrive loop.
            failed_attempts = _notification_attempt(record)
            if exhausted or failed_attempts >= 3:
                # The streak counts events, not deliveries: only the first
                # delivery that gets here counts. The counter knows just its
                # last event, so events retried in turn would count again.
                first = exhausted or failed_attempts == 3 or failed_attempts == _message_attempt(record) + 1
                _emit_failure_notice(exc, payload,
                                     paused=first and _auto_pause_on_failure(exc, payload))
            if not exhausted:
                failures.append({"itemIdentifier": record.get("messageId")})
        else:
            inbox.complete(inbox_id, matched)
            _note_schedule_fire(payload, matched=matched)
            if payload.get("connector") == "zoom" and not matched:
                _report_unmatched_zoom(payload)
    return {"batchItemFailures": failures}
