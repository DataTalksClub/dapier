"""Run history: one run per workflow handling of a trigger event, with the
per-step flow (status, input, output, duration, error) between elements.

Replay re-injects a past run's original trigger event onto the event queue —
the same dispatch path every hook and custom event takes — so the rerun
lands in run history exactly like a normal run, for failed runs (retry) and
successful ones (replay) alike. Bulk replay-failed does the same for the
latest failed runs of one workflow, and replay-from-step skips the early
steps: a synthetic resume envelope (the worker's own park-and-continue
path) re-runs the workflow from a chosen step on, seeded with the recorded
outputs of everything before it.

Content search answers "which run carried X": the ``q`` filter matches the
recorded step input/output/error in the workflow history or global scan window.
PostgreSQL picks the steps that can match, so only those are read whole.

Failure resolution tracks what still needs action. A failed run is
*resolved* two ways: the operator says so (the Fixed button / ``runs
resolve``, stamped on the run's steps), or a later run of the same workflow
*completed* — the fix works, so the old failure is derived as recovered with
nothing written. Derived recovery is what makes a replay settle the failure
it was meant to fix: the rerun lands as a new run of the same workflow, and
the earlier failure drops out of the failure views on the next read. Only a
``completed`` rerun recovers — a ``filtered`` run never reached the step that
failed, so it proves nothing. Resolved runs keep their status and error and
stay in history; they just stop counting as problems.
"""
import csv
import io
import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from boto3.dynamodb.conditions import Attr, Key

from .. import store
from ..clock import parse_ts
from ..paging import decode_token, encode_token
from ..engine.history import redact
from botocore.exceptions import ClientError

GSI_NAME = "runs-by-run-id"
WORKFLOW_INDEX = "runs-by-workflow-started"

STEP_FIELDS = (
    "execution_id", "run_id", "workflow_id", "action_id", "action_type",
    "connector", "event_type", "correlation_id", "status", "started_at",
    "finished_at", "occurred_at", "duration_ms", "error", "input", "output",
    "expires_at", "retry_attempt", "resolved_at", "resolved_reason",
    "resolved_by",
)

DEFAULT_LIMIT = 25
MAX_LIMIT = 200

# The bounded CSV export: the list's filters, one call, capped rows — the
# same caps as the audit trail's export.
EXPORT_DEFAULT_ROWS = 1000
EXPORT_MAX_ROWS = 5000

# One row per run; the fields of run_summary, in CSV order.
CSV_COLUMNS = (
    "run_id", "workflow_id", "connector", "event_type", "status",
    "resolved", "resolved_reason", "had_skipped", "steps", "attempts",
    "failed_step", "delayed_until", "started_at", "finished_at",
    "duration_ms", "error",
)

# The list row's "what actually arrived" line: keys that carry the event's
# human payload, best first — an email subject outranks a telegram message,
# which outranks naming metadata (titles, senders) and arbitrary webhook
# strings. Ids and timestamps never win.
_SUMMARY_FIELDS = (
    "subject", "text", "body", "title", "preview", "message",
    "name", "from", "sender", "channel", "query", "command", "url",
)

# The bulk replay-failed cap: one call re-runs at most the latest 50 failed
# runs of the workflow, so a poison workflow cannot fan out unbounded work.
MAX_REPLAY_FAILED = 50

# Friendly status names over the stored run statuses (worst-step rollup in
# run_summary): success covers deliberate early exits, problems covers every
# failure shape *that still needs action*, resolved is the other half of that
# split (the failures something settled), and any other value matches a run
# status exactly. problems and resolved are complements over the failure
# statuses; a healthy run is in neither.
STATUS_ALIASES = {
    "success": ("completed", "filtered"),
    "problems": ("failed", "error"),
}
RESOLVED_STATUSES = ("failed", "error")

# Why a failure stopped counting as a problem. ``acknowledged`` is the
# operator pressing Fixed; ``recovered`` is derived from a later completed
# run of the same workflow and is never written.
RESOLVE_REASONS = ("acknowledged",)

# DynamoDB can't filter grouped runs server-side, so the list walks scan
# pages (never a whole table): page size and page count are both bounded.
#
# The page size is a constant, never derived from the caller's ``limit``. A
# window that grew with the requested page size meant asking for fewer rows
# searched *less* of the ledger, so a filtered list silently returned fewer
# matches — the newest failure could be invisible at the default limit and
# visible at a larger one, with nothing in the response to say so. How much
# history the list searches is a property of the ledger, not of the request.
SCAN_PAGE_SIZE = 300
MAX_SCAN_PAGES = 10

# A filtered call filters client-side, after the scan, so it has to read more
# raw executions to fill the same number of rows: double the page budget when
# any filter narrows the result. Without this, the narrowest and most
# important query — the failures list — would have the smallest window.
MAX_FILTERED_SCAN_PAGES = 20

# PostgreSQL reads a table in key order, which here is alphabetical by workflow, so a
# bounded scan would see only the first few workflows. There the window is the newest
# steps of every workflow instead, this many of each.
NEWEST_STEPS = 300
NEWEST_FILTERED_STEPS = 1000
NEWEST_OVERVIEW_STEPS = 150
# One workflow alone. A few have hundreds of thousands of steps, too many for one request.
NEWEST_WORKFLOW_STEPS = 5000
NEWEST_FILTERED_WORKFLOW_STEPS = 10000
# A run is listed at its first step. This much later it has recorded the others.
RUN_TIME = timedelta(hours=1)

# The delayed-run gate on workflow delete walks more pages than a list (a
# parked run can sit up to 90 days back), but still never reads the whole
# ledger: 60 pages of 300 covers the freshest ~18k executions, far past any
# delay young enough to still be parked (the ledger's TTL is 90 days).
MAX_DELAYED_SCAN_PAGES = 60


def delayed_runs(workflow_id, limit=25):
    """One workflow's runs with steps still parked on a delay, oldest first.

    The gate behind workflow delete: a deleted workflow's parked continuation
    would resume into a definition that no longer exists, so a delete refuses
    while any run is parked (the operator cancels or waits them out). A
    server-side filter on ``workflow_id`` + ``status`` keeps the walk cheap;
    each hit reports the wake-up moment the queue recorded.
    """
    table = _table()
    found = {}
    newest = _newest_items(300 * MAX_DELAYED_SCAN_PAGES, workflow_id=workflow_id)
    if newest is not None:
        parked = [item for item in newest[0] if item.get("status") == "delayed"]
        payloads = _step_payloads(parked)
        for item in parked:
            output = payloads.get(item["execution_id"], {}).get("output") or {}
            found.setdefault(run_id_of(item), {"run_id": run_id_of(item), "delayed_until": output.get("resume_at")})
        return sorted(found.values(), key=lambda run: run["run_id"])[:limit]
    kwargs = {
        "Limit": 300,
        "FilterExpression": Attr("workflow_id").eq(workflow_id) & Attr("status").eq("delayed"),
    }
    for _ in range(MAX_DELAYED_SCAN_PAGES):
        page = table.scan(**kwargs)
        for item in page.get("Items", []):
            run_id = run_id_of(item)
            if not run_id or run_id in found:
                continue
            found[run_id] = {
                "run_id": run_id,
                "delayed_until": (item.get("output") or {}).get("resume_at"),
            }
            if len(found) >= limit:
                return sorted(found.values(), key=lambda run: run["run_id"])
        last = page.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return sorted(found.values(), key=lambda run: run["run_id"])

# Content search serializes each step's recorded data into a match blob;
# this cap keeps one oversized (or truncated-preview) step from dominating
# the work, while leaving plenty for a needle like an order id.
SEARCH_BLOB_CAP = 20000
# How many steps a search looks at before it returns what it has.
SEARCH_STEPS = 1000
# Text that a recorded step and its match blob write in the same way.
PLAIN_TEXT = re.compile(r"[a-z0-9 !#$%&()*+./;<=>?@^_`|~-]+")
# Text that a blob has and a stored step may lack: field names, empty values and redaction.
BLOB_WORDS = ("workflow_id", "action_id", "connector", "event_type", "error", "input", "output",
              "null", "none", "true", "false", "<redacted len=")


def _table():
    return store.table("EXECUTIONS_TABLE")


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def run_id_of(item):
    """The run an execution belongs to.

    Records written before run grouping lack run_id; execution_id is
    ``workflow:action:event`` so the run id falls out by dropping the middle.
    """
    if item.get("run_id"):
        return item["run_id"]
    parts = str(item.get("execution_id", "")).split(":")
    if len(parts) >= 3:
        return f"{parts[0]}:{parts[-1]}"
    return item.get("execution_id") or ""


def run_summary(run_id, items):
    """Roll a run's steps up to one list row: worst status wins.

    A ``filtered`` step finished the run on purpose (a filter stopped the
    chain), so it ranks as its own outcome between processing and completed.
    A ``delayed`` step means the run is parked on a long wait — the queue
    resumes it at the recorded moment (engine.worker) — and ranks the same
    way; once the resume has closed the paused steps out ``completed``, the
    rollup reads completed again. A ``cancelled`` step means a suspended run
    was deliberately stopped — its workflow went away, or an operator
    cancelled it — and the parked continuation was dropped: nothing resumes.

    A ``processing`` run whose every processing step lease has expired is
    not running: the worker died mid-step (a deploy, a crash, a timeout)
    and nothing will close the step out. The engine agrees - a redelivery
    takes an expired-lease step over - so such a run is flagged ``stalled``
    (additive, no new run status) with the step and the moment work last
    advanced.
    """
    items = [redact(item) for item in items]
    statuses = [item.get("status", "") for item in items]
    if any(status == "failed" for status in statuses):
        status = "failed"
    elif any(status == "processing" for status in statuses):
        status = "processing"
    elif any(status == "delayed" for status in statuses):
        status = "delayed"
    elif any(status == "cancelled" for status in statuses):
        status = "cancelled"
    elif any(status == "filtered" for status in statuses):
        status = "filtered"
    else:
        status = "completed"
    first = min(items, key=lambda item: (_time_key(item.get("started_at")),
                                         item.get("execution_id") or ""))
    started = str(first.get("started_at") or "")
    finished = max((str(item.get("finished_at") or "") for item in items), key=_time_key)
    failed = next((item for item in items if item.get("status") == "failed"), None)
    delayed = next((item for item in items if item.get("status") == "delayed"), None)
    errors = [item.get("error") for item in items if item.get("error")]
    # An operator's Fixed button stamps every step of the run, so the rollup
    # takes the latest stamp and its reason. ``recovered`` is applied later,
    # across runs, by _derive_recovered — nothing writes it.
    resolved_at = max((str(item.get("resolved_at") or "") for item in items),
                      default="")
    summary = {
        "run_id": run_id,
        "workflow_id": first.get("workflow_id") or run_id.split(":")[0],
        "connector": first.get("connector"),
        "event_type": first.get("event_type"),
        "event_summary": event_summary(first),
        "status": status,
        # A step absorbed by ``on_fail: continue`` reads ``skipped``: the run
        # still rolls up completed (the failure was absorbed), so the flag —
        # additive, no new run status — is how a list row surfaces the skip.
        "had_skipped": any(value == "skipped" for value in statuses),
        # Whether this failure still needs action. False for a healthy run;
        # for a failure, True until an operator marks it fixed or a later
        # run of the workflow completes (mark_resolved / _derive_recovered).
        "resolved": bool(resolved_at),
        "resolved_at": resolved_at or None,
        "resolved_reason": (max((str(item.get("resolved_reason") or "")
                                 for item in items), default="") or None),
        "resolved_by": (max((str(item.get("resolved_by") or "")
                             for item in items), default="") or None),
        "steps": len(items),
        "attempts": _max_attempts(items),
        "failed_step": failed.get("action_id") if failed else None,
        # The parked run's wake-up moment, from the delay step's output.
        "delayed_until": ((delayed.get("output") or {}).get("resume_at")
                          if delayed else None),
        "started_at": started or None,
        "finished_at": finished or None,
        "duration_ms": _sum_duration(items),
        "error": errors[0] if errors else None,
    }
    # Stalled = the run's open steps are ones no worker holds anymore. The lease is
    # the engine liveness marker (engine.worker._is_pending re-takes a step only once
    # its lease is past), so an expired lease on every processing step means a replay
    # or fresh delivery is the only way forward. Readers: the console pills
    # (format.js runStatusLine) and the CLI list; stalled_since is the step start,
    # i.e. the moment progress stopped.
    if status == "processing":
        pending = [item for item in items if item.get("status") == "processing"]
        if pending and not any(_int(item.get("lease_until")) > int(time.time())
                               for item in pending):
            stalled_step = pending[0]
            summary["stalled"] = True
            summary["stalled_step"] = stalled_step.get("action_id")
            summary["stalled_since"] = stalled_step.get("started_at")
    return summary


def event_summary(step):
    """One glanceable line for the list row: the event's informative text —
    an email subject, a telegram channel post, a webhook payload's title.
    Subject-shaped keys win over long anonymous strings; id and timestamp
    keys never win. None when the recorded data carries nothing readable."""
    data = step.get("input")
    if not isinstance(data, dict) or data.get("truncated"):
        return None
    best = None  # (rank, capped length, text) — key rank first, length breaks ties

    def visit(node, key):
        nonlocal best
        if isinstance(node, dict):
            for child_key, child in node.items():
                visit(child, str(child_key).strip().lower())
        elif isinstance(node, list):
            for child in node[:5]:
                visit(child, key)
        elif isinstance(node, str):
            text = " ".join(node.split())
            # Long is fine (a telegram channel post) — it gets truncated at
            # the end; only blobs (embedded attachments, huge payloads) are
            # skipped outright.
            if not 4 <= len(text) <= 5000:
                return
            if key in ("id", "update_id") or key.endswith(("_id", "_at", "_time")):
                return
            rank = 40 - _SUMMARY_FIELDS.index(key) if key in _SUMMARY_FIELDS else 0
            candidate = (rank, min(len(text), 120))
            if best is None or candidate > best[:2]:
                best = (*candidate, text)

    visit(data, "")
    if best is None:
        return None
    text = best[2]
    return text[:117] + "…" if len(text) > 120 else text


def _sum_duration(items):
    total = sum(_int(item.get("duration_ms")) or 0 for item in items)
    return total or None


def _max_attempts(items):
    """The highest recorded attempt across a run's steps (None = first pass)."""
    attempts = [_int(item.get("retry_attempt")) for item in items]
    return max([attempt for attempt in attempts if attempt], default=None)


def _step_view(item):
    view = {field: item.get(field) for field in STEP_FIELDS}
    view["duration_ms"] = _int(item.get("duration_ms"))
    view["expires_at"] = _int(item.get("expires_at"))
    view["retry_attempt"] = _int(item.get("retry_attempt"))
    return redact(view)


def _time_key(value):
    """Compare UTC instants across offsets, Z, and different precisions."""
    parsed = parse_ts(value)
    return parsed.isoformat(timespec="microseconds") if parsed else str(value or "")


def _sort_key(run):
    """Newest-first ordering with a run-id tiebreak, so paging is stable."""
    return (_time_key(run.get("started_at")), run.get("run_id") or "")


def _encode_token(run):
    """Opaque stateless page token: the last row's sort key."""
    return encode_token({"s": run.get("started_at") or "",
                         "r": run.get("run_id") or ""})


def _decode_token(token):
    """The ``(started_at, run_id)`` sort key behind a page token, or None."""
    data = decode_token(token)
    if not data:
        return None
    return (_time_key(data.get("s")), str(data.get("r") or ""))


def _out_of_window(started, since=None, before=None):
    """Whether a run start falls outside ``[since, before)``.

    since is inclusive, before exclusive. Both sides parse as timestamps
    when possible. Unparseable legacy values compare as written.
    """
    if not since and not before:
        return False
    moment, since_at, before_at = parse_ts(started), parse_ts(since), parse_ts(before)
    if moment is None or (since_at is None and since) or (before_at is None and before):
        if since and started < since:
            return True
        if before and started >= before:
            return True
        return False
    if since_at and moment < since_at:
        return True
    return bool(before_at and moment >= before_at)


def _wanted(run, workflow_id=None, status=None, since=None, before=None):
    """Whether one run summary passes the list filters."""
    if workflow_id and run.get("workflow_id") != workflow_id:
        return False
    if status == "resolved":
        # The other half of ``problems``: the failures something settled,
        # wherever the verdict came from. A healthy run has nothing to
        # resolve, so it is in neither set.
        if not (run.get("resolved") and run.get("status") in RESOLVED_STATUSES):
            return False
    elif status:
        if run.get("status") not in STATUS_ALIASES.get(status, (status,)):
            return False
        # ``problems`` is the actionable set: a failure an operator marked
        # fixed, or one a later completed run recovered, keeps its failed
        # status but is no longer a problem. Ask for the exact ``failed`` /
        # ``error`` status to see them all.
        if status == "problems" and run.get("resolved"):
            return False
    return not _out_of_window(run.get("started_at") or "", since=since, before=before)


# The attributes a list row is rolled up from (run_summary and run_id_of),
# without the recorded ``input``/``output`` payloads — the bulk of an
# execution item. Names are aliased: status/error are DynamoDB reserved words.
_LEAN_FIELDS = (
    "kind", "run_id", "execution_id", "workflow_id", "action_id", "connector",
    "event_type", "status", "started_at", "finished_at", "error",
    "resolved_at", "resolved_reason", "resolved_by", "retry_attempt",
    "duration_ms", "lease_until",
)
_LEAN_SCAN = {
    "ProjectionExpression": ", ".join(f"#f{i}" for i in range(len(_LEAN_FIELDS))),
    "ExpressionAttributeNames": {f"#f{i}": name for i, name in enumerate(_LEAN_FIELDS)},
}


def _newest_items(per_workflow, *, workflow_id=None, since=None, before=None):
    """The newest steps of every workflow, or of one, without their payloads: ``(items, bounded)``.

    None where the store cannot list the workflows of its index: DynamoDB.
    ``bounded`` says that a workflow has more steps than were read.
    """
    table = _table()
    values = getattr(table, "index_values", None)
    if values is None:
        return None

    def read(name):
        items = []
        condition = Key("workflow_id").eq(name)
        if before:
            condition &= Key("started_at").lt(str(before))
        kwargs = {"IndexName": WORKFLOW_INDEX, "KeyConditionExpression": condition, "ScanIndexForward": False}
        left = per_workflow
        while left:
            page = table.query(Limit=min(left, 500), **kwargs)
            found = page.get("Items", [])
            wanted = [item for item in found if not since or str(item["started_at"]) >= str(since)]
            items += wanted
            left -= len(found)
            if len(wanted) < len(found) or not page.get("LastEvaluatedKey"):
                return items, False
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return items, True

    if workflow_id:
        return read(workflow_id)
    with ThreadPoolExecutor(max_workers=3) as threads:  # A process of the API has four connections.
        parts = list(threads.map(read, values(WORKFLOW_INDEX)))
    return [item for items, _ in parts for item in items], any(bounded for _, bounded in parts)


def _workflow_window(workflow_id, filtered=False, until=None):
    """The steps of one workflow without payloads: ``(items, bounded)``. ``items`` is None without the index.

    All of them on DynamoDB. On PostgreSQL the newest, and where that is not the whole history also
    the newest before ``until``, so that every page and every date can be reached.
    """
    limit = NEWEST_FILTERED_WORKFLOW_STEPS if filtered else NEWEST_WORKFLOW_STEPS
    newest = _newest_items(limit, workflow_id=workflow_id)
    if newest is None:
        return _workflow_items(workflow_id), False
    items, bounded = newest
    if bounded and until:
        older, bounded = _newest_items(limit, workflow_id=workflow_id, before=(until + RUN_TIME).isoformat())
        # The first part stays: a later success there settles an older failure.
        items = list({item["execution_id"]: item for item in [*items, *older]}.values())
    return items, bounded


def _scan_items(filtered=False, lean=False, workflow_id=None, since=None, before=None):
    """The scanned window for a list call: ``(items, bounded)``.

    Each pull is bounded and the walk stops at the table's end or the page
    budget, whichever comes first — never the whole ledger. ``bounded`` says
    the budget ran out rather than the table ending, which is the caller's
    only honest signal that a filtered result may be incomplete: a clipped
    window that happened to match nothing is otherwise indistinguishable
    from a clean "no failures".

    ``filtered`` doubles the page budget (MAX_FILTERED_SCAN_PAGES), because
    filters are applied client-side after the scan and a narrow query needs a
    wider net to find the same number of rows.

    ``lean`` projects away the recorded step payloads (input/output) for
    callers that only count and label runs, such as the error digest: a
    20-page failure scan otherwise holds thousands of full payloads in memory.
    The rows then have no ``event_summary``/``delayed_until``.

    ``workflow_id``/``since``/``before`` are pushed to DynamoDB as a
    server-side FilterExpression when given: the scan still walks the same
    pages, but only matching executions travel back. A workflow-filtered list
    with a recent time range (the dev-mailbox CLI) otherwise pulls thousands
    of full payloads and times out before the API responds. Client-side
    filtering stays authoritative — the server filter is a conservative
    superset (legacy rows without ``workflow_id`` still come back).

    On PostgreSQL the window is the newest steps of every workflow (_newest_items).
    """
    # Whole steps are slow to read and to search, so there are fewer of them.
    newest = _newest_items(NEWEST_FILTERED_STEPS if filtered and lean else NEWEST_STEPS,
                           workflow_id=workflow_id, since=since, before=before)
    if newest is not None:
        return newest if lean else (_whole(newest[0]), newest[1])
    table = _table()
    items = []
    kwargs = {"Limit": SCAN_PAGE_SIZE, **(_LEAN_SCAN if lean else {})}
    filt = None
    if workflow_id:
        workflow_match = Attr("workflow_id").eq(workflow_id) | Attr("workflow_id").not_exists()
        filt = workflow_match if filt is None else (filt & workflow_match)
    if since:
        cond = Attr("started_at").gte(str(since))
        filt = cond if filt is None else (filt & cond)
    if before:
        cond = Attr("started_at").lt(str(before))
        filt = cond if filt is None else (filt & cond)
    if filt is not None:
        kwargs["FilterExpression"] = filt
    budget = MAX_FILTERED_SCAN_PAGES if filtered else MAX_SCAN_PAGES
    for _ in range(budget):
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        last = page.get("LastEvaluatedKey")
        if not last:
            return items, False
        kwargs["ExclusiveStartKey"] = last
    return items, True


def _workflow_items(workflow_id, max_pages=None, table=None):
    """Read the indexed workflow partition, newest first, including legacy steps.

    Date bounds apply to the run's first step. Applying either bound to the
    index would split runs whose steps straddle it and misclassify status.
    The index projects the fields needed to group and filter runs. Steps
    recorded before run_id already used workflow_id and started_at.
    ``max_pages`` stops the walk early for bounded callers (a prefix
    search); None reads the whole partition. ``table`` reuses one handle
    across a fan-out so every partition read shares its connections.
    """
    if table is None:
        table = _table()
    kwargs = {
        "IndexName": WORKFLOW_INDEX,
        "KeyConditionExpression": Key("workflow_id").eq(workflow_id),
        "ScanIndexForward": False,
    }
    items = []
    pages = 0
    try:
        while True:
            page = table.query(**kwargs)
            items.extend(page.get("Items", []))
            pages += 1
            if not page.get("LastEvaluatedKey"):
                return items
            if max_pages is not None and pages >= max_pages:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    except ClientError as exc:
        error = exc.response.get("Error", {})
        message = error.get("Message", "").lower()
        if error.get("Code") == "ResourceNotFoundException" or (
            error.get("Code") == "ValidationException"
            and ("backfilling" in message or "does not have the specified index" in message)
        ):
            return None
        raise


def _whole(steps):
    """The steps with every attribute, in the same order."""
    found = _step_payloads(steps, whole=True)
    return [found[step["execution_id"]] for step in steps if step["execution_id"] in found]


def _step_payloads(steps, whole=False):
    """Read input/output by primary key, including old steps without run_id."""
    db = store.database()
    name = os.environ["EXECUTIONS_TABLE"]
    payloads = {}
    for start in range(0, len(steps), 100):
        request = {name: {
            "Keys": [{"execution_id": step["execution_id"]} for step in steps[start:start + 100]],
            "ProjectionExpression": "execution_id, #input, #output",
            "ExpressionAttributeNames": {"#input": "input", "#output": "output"},
        }}
        if whole:
            request = {name: {"Keys": request[name]["Keys"]}}
        for attempt in range(6):
            result = db.batch_get_item(RequestItems=request)
            payloads.update((item["execution_id"], item)
                            for item in result.get("Responses", {}).get(name, []))
            request = result.get("UnprocessedKeys", {})
            if not request:
                break
            if attempt < 5:
                time.sleep(0.05 * 2 ** attempt)
        else:
            raise RuntimeError("Run history payload read did not complete")
    return payloads


def _stored_text(query):
    """The longest part of a search that every matching step has in the store, or ""."""
    parts = [part.strip() for part in PLAIN_TEXT.findall(query)]
    return max((part for part in parts if BLOB_WORDS[-1][1:-1] not in part
                and not any(part in word for word in BLOB_WORDS)), key=len, default="")


def _search_runs(rows, grouped, query, limit):
    """The first ``limit`` + 1 rows whose recorded data has the query, in order.

    The store says which steps can match, where it is able to (PostgreSQL), so only
    those runs are read whole. _search_blob has the last word.
    """
    text, containing = _stored_text(query), getattr(_table(), "containing", None)
    if not text or containing is None:
        return _hydrate_workflow_runs(rows, grouped, query, limit)
    matches, part, steps = [], [], []
    for position, row in enumerate(rows, 1):
        part.append(row)
        steps += [step["execution_id"] for step in grouped[row["run_id"]]]
        if len(steps) < SEARCH_STEPS and position < len(rows):
            continue
        found = containing(steps, text)
        possible = [row for row in part if text in row["run_id"].lower()
                    or any(step["execution_id"] in found for step in grouped[row["run_id"]])]
        matches += _hydrate_workflow_runs(possible, grouped, query, limit - len(matches))
        if len(matches) > limit:
            break
        part, steps = [], []
    return matches


def _hydrate_workflow_runs(rows, grouped, query, limit):
    """Hydrate candidates in order until the page and its lookahead are full."""
    matches = []
    for start in range(0, len(rows), 20):
        candidates = rows[start:start + 20]
        payloads = _step_payloads([step for row in candidates for step in grouped[row["run_id"]]])
        for row in candidates:
            run_id = row["run_id"]
            steps = [{**step, **payloads.get(step["execution_id"], {})}
                     for step in grouped[run_id]]
            if query and query not in _search_blob(run_id, steps):
                continue
            full = run_summary(run_id, steps)
            row["event_summary"] = full["event_summary"]
            row["delayed_until"] = full["delayed_until"]
            matches.append(row)
            if len(matches) > limit:
                return matches
    return matches


def _hydrate_page(page_runs):
    """Fill display-only fields for a lean-scanned page.

    A lean scan drops ``input``/``output`` to keep the window transfer small;
    the list rows still carry the console/CLI ``event_summary`` line and the
    parked-run ``delayed_until`` moment, which both need those payloads. One
    GSI query per page row (``limit`` rows, not the whole window) rebuilds
    just those two fields from the run's full steps. Failures keep the lean
    row — the scan already proved the run exists.
    """
    if not page_runs:
        return page_runs
    table = _table()
    for run in page_runs:
        run_id = run.get("run_id")
        if not run_id:
            continue
        try:
            full_items = table.query(
                IndexName=GSI_NAME,
                KeyConditionExpression=Key("run_id").eq(run_id),
            ).get("Items", [])
        except Exception:
            continue
        if not full_items:
            continue
        try:
            full = run_summary(run_id, full_items)
        except Exception:
            continue
        run["event_summary"] = full.get("event_summary")
        if full.get("delayed_until") is not None:
            run["delayed_until"] = full.get("delayed_until")
        else:
            run.pop("delayed_until", None)
    return page_runs


def _export_window(max_rows, workflow_id=None):
    """The scanned window for an export: paged scan pulls sized so the row
    cap is plausibly covered.

    Executions group into runs (a run is usually several steps), so the
    execution budget is twice the row cap. The walk still stops at the
    table's end, and a filtered export may clip early — the same
    bounded-window trade the list makes.
    """
    newest = _newest_items(max_rows * 2 if workflow_id else NEWEST_FILTERED_STEPS, workflow_id=workflow_id)
    if newest is not None:
        return _whole(newest[0])
    table = _table()
    items = []
    kwargs = {"Limit": 600}
    for _ in range(max(MAX_SCAN_PAGES, -(-max_rows * 2 // 600) + 1)):
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        last = page.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def _grouped(items):
    """The scan window's executions keyed by run, in recorded order."""
    grouped = {}
    for item in items:
        if item.get("kind") == "failure-notice":
            continue
        grouped.setdefault(run_id_of(item), []).append(item)
    return grouped


def _group_runs(items):
    return [run_summary(run_id, group) for run_id, group in _grouped(items).items()]


def _derive_recovered(runs):
    """Mark the failed runs a later completed run of the same workflow fixed.

    This is what makes a replay settle the failure it was meant to fix, and
    it is derived rather than written: the rerun lands in history as an
    ordinary completed run of the same workflow, and from then on the older
    failure reads as ``recovered`` on every read — no worker write, no
    bookkeeping to lose, and every already-fixed failure in the ledger
    corrects itself the moment the fix is exercised.

    Only ``completed`` recovers. A ``filtered`` rerun stopped before the
    step that failed, so it proves the trigger still matches and nothing
    more; a ``processing`` or ``delayed`` one has not finished judging. An
    operator's own stamp (``acknowledged``) always wins, and a failure with
    no later completed run of its workflow stays unresolved — that is the
    whole point: it still needs action.

    Recovery is derived within the caller's time window, before the
    status filter and page cursor are applied.
    """
    recovered_at = {}
    for run in runs:
        if run.get("status") != "completed":
            continue
        workflow_id = run.get("workflow_id")
        started = run.get("started_at") or ""
        if _time_key(started) > _time_key(recovered_at.get(workflow_id)):
            recovered_at[workflow_id] = started
    for run in runs:
        if run.get("resolved") or run.get("status") not in RESOLVED_STATUSES:
            continue
        fixing = recovered_at.get(run.get("workflow_id"))
        if not fixing or _time_key(fixing) <= _time_key(run.get("started_at")):
            continue
        run["resolved"] = True
        run["resolved_at"] = fixing
        run["resolved_reason"] = "recovered"
    return runs


def _search_blob(run_id, items):
    """The lowercase text one run's content search matches against.

    Every step's identifying fields plus its recorded input, output, and
    error — the data the run actually handled — serialized once per list
    call that carries a ``q``. Runs whose steps never recorded data still
    match on the run id itself.
    """
    parts = [str(run_id)]
    for item in items:
        parts.append(json.dumps(
            redact({field: item.get(field) for field in
             ("workflow_id", "action_id", "connector", "event_type",
              "error", "input", "output")}),
            default=str,
        )[:SEARCH_BLOB_CAP])
    return json.dumps(parts, default=str).lower()


def activity(limit=25):
    """The overview's three views of one window: newest steps, newest runs, and
    each workflow's newest run."""
    window = _newest_items(NEWEST_OVERVIEW_STEPS) or _scan_items(filtered=True, lean=True)
    # execution_id is ``workflow:action:event``, so its order is not chronological.
    steps = sorted(window[0], key=lambda item: (str(item.get("started_at") or ""), str(item.get("execution_id") or "")),
                   reverse=True)
    return {"executions": _whole(steps[:limit]), "runs": recent(limit, window=window),
            "latest_runs": latest_by_workflow(window)}


def recent(limit=25, workflow_id=None, status=None, since=None, before=None,
           lean=False, window=None):
    """The most recent runs, newest first, optionally filtered.

    Workflow history is queried by workflow; the global scan is bounded.
    Runs beyond that scan window stay reachable through api_get. Failure-notice
    bookkeeping items (written by the worker's notification path) never
    group into the list. Filters narrow the scanned window client-side,
    like the grouping itself — a filter matching only runs older than the
    window returns nothing.
    """
    status_code, payload = api_list(limit, workflow_id=workflow_id, status=status,
                                    since=since, before=before, lean=lean, window=window)
    return payload["runs"] if status_code == 200 else []


def latest_by_workflow(window=None):
    """``{workflow_id: run summary}``: each workflow's newest run in the
    scanned window.

    The overview's recent-runs block is the newest N runs across every
    workflow, so one chatty workflow fills it and every quieter one reads
    "No runs yet". This asks per workflow instead, over the bounded
    global scan with the larger filtered page budget.
    """
    items, _ = window or _scan_items(filtered=True, lean=True)
    grouped = _grouped(items)
    runs = [run_summary(run_id, group) for run_id, group in grouped.items()]
    _derive_recovered(runs)
    latest = {}
    for run in runs:
        workflow_id = run.get("workflow_id")
        if workflow_id and (workflow_id not in latest
                            or _sort_key(run) > _sort_key(latest[workflow_id])):
            latest[workflow_id] = run
    return latest


def api_list(limit=25, workflow_id=None, status=None, since=None, before=None,
             q=None, next_token=None, lean=False, window=None):
    """The list response: runs plus a ``paging`` block.

    ``next`` carries the last returned row's sort key; the follow-up call
    passes it back as ``next_token`` and the window starts strictly after
    that row, so filters and paging compose. ``q`` is content search: a
    case-insensitive substring match over each run's recorded step data
    (input, output, error) and ids, so "which run carried order #1234"
    answers from history. The shape is backward compatible — ``runs`` is
    unchanged, ``paging`` is additive.

    Every row carries its resolution (``resolved``, ``resolved_at``,
    ``resolved_reason``), derived before filtering so a replay that fixed a
    failure takes it out of ``problems`` on the next read. ``problems`` and
    ``resolved`` are the two halves of the failure set: what still needs
    action, and what something settled.

    ``paging.bounded`` flags a window the scan budget clipped: with a filter
    applied, the rows are the ones that matched inside the window, not proof
    that no others exist. The console's page note and the CLI footer say so,
    because "no failures" and "no failures in the part we looked at" are
    different answers and only the caller knows which one it got.

    ``window`` is a lean window that the caller has already read.

    Every caller sees every run: there are no per-identity views.
    """
    limit = max(1, min(_int(limit) or DEFAULT_LIMIT, MAX_LIMIT))
    token_key = _decode_token(next_token) if next_token else None
    if next_token and token_key is None:
        return 400, {"error": "Invalid page token"}
    query = str(q or "").strip().lower()
    narrowed = bool(workflow_id or status or since or before or query)
    items, clipped = None, False
    if workflow_id:
        until = min(filter(None, map(parse_ts, (before, token_key and token_key[0]))), default=None)
        items, clipped = _workflow_window(workflow_id, bool(status or since or query), until)
    if query and items is None and not window:
        # Without payloads: _search_runs reads those of the runs that can match.
        newest = _newest_items(NEWEST_FILTERED_STEPS, since=since, before=before)
        if newest:
            items, clipped = newest
    indexed = items is not None
    if not indexed:
        # Keep the bounded global path, also used during index creation.
        # Workflow date filters must still be applied after grouping.
        items, clipped = window or _scan_items(filtered=narrowed, lean=not query,
                                     workflow_id=workflow_id,
                                     since=since if not workflow_id else None,
                                     before=before if not workflow_id else None)
    grouped = _grouped(items)
    summaries = [run_summary(run_id, group) for run_id, group in grouped.items()]
    runs = [run for run in summaries
            if _wanted(run, workflow_id=workflow_id, since=since, before=before)]
    _derive_recovered(runs)
    runs = [run for run in runs
            if _wanted(run, status=status)
            and (token_key is None or _sort_key(run) < token_key)]
    runs.sort(key=_sort_key, reverse=True)
    if indexed and (query or not lean):
        runs = (_search_runs(runs, grouped, query, limit) if query
                else _hydrate_workflow_runs(runs[:limit + 1], grouped, query, limit))
    elif query:
        runs = [run for run in runs
                if query in _search_blob(run["run_id"], grouped[run["run_id"]])]
    page = runs[:limit]
    more = len(runs) > limit
    if window and not lean:
        _hydrate_workflow_runs(page, grouped, "", limit)  # One read, not one for each run.
    elif not indexed and not query and not lean:
        _hydrate_page(page)
    return 200, {
        "runs": page,
        "paging": {
            "next": _encode_token(page[-1]) if more and page else None,
            "limit": limit,
            "filtered": bool(narrowed or next_token),
            "bounded": clipped,
        },
    }


def runs_to_csv(rows):
    """The run rows as CSV text: one header row, one row per run."""
    def cell(value):
        if value is None:
            return ""
        if value is True:
            return "true"
        if value is False:
            return "false"
        return str(value)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([cell(row.get(column)) for column in CSV_COLUMNS])
    return buffer.getvalue()


def api_export(max_rows=EXPORT_DEFAULT_ROWS, workflow_id=None, status=None,
               since=None, before=None, q=None, now=None):
    """The filtered run history as CSV: ``(status, payload)``.

    Same filters as api_list (including content search and resolution),
    newest first, capped at ``max_rows`` rows (``truncated`` flags the
    clip). Returns ``{filename, count, truncated, csv}`` — the caller
    decides delivery (CLI file write, console download), like the audit
    trail's export.
    """
    try:
        max_rows = max(1, min(int(max_rows), EXPORT_MAX_ROWS))
    except (TypeError, ValueError):
        max_rows = EXPORT_DEFAULT_ROWS
    grouped = _grouped(_export_window(max_rows, workflow_id))
    rows = [run_summary(run_id, group) for run_id, group in grouped.items()]
    _derive_recovered(rows)
    rows = [row for row in rows
            if _wanted(row, workflow_id=workflow_id, status=status,
                       since=since, before=before)]
    query = str(q or "").strip().lower()
    if query:
        rows = [row for row in rows
                if query in _search_blob(row["run_id"], grouped[row["run_id"]])]
    rows.sort(key=_sort_key, reverse=True)
    truncated = len(rows) > max_rows
    page = rows[:max_rows]
    stamp = datetime.fromtimestamp(int(now if now is not None else time.time()),
                                   timezone.utc)
    return 200, {
        "filename": f"dapier-runs-{stamp:%Y%m%d-%H%M%S}.csv",
        "count": len(page),
        "truncated": truncated,
        "csv": runs_to_csv(page),
    }


def _order_steps_hierarchically(items):
    """Ensure nested branch/loop child steps always follow their parent step.

    On a retried run a parent branching step may carry a newer ``started_at``
    than an already-completed child step, which would sort the child before
    its parent under a pure timestamp sort. Grouping each step under its
    nearest recorded ancestor preserves sibling ``(started_at, execution_id)``
    order while guaranteeing parents precede their children.
    """
    if len(items) <= 1:
        return items
    known_ids = {
        str(item.get("action_id") or "")
        for item in items
        if str(item.get("action_id") or "")
    }
    children_by_parent = {}
    roots = []
    for item in items:
        action_id = str(item.get("action_id") or "")
        parent_id = None
        if action_id:
            candidates = [
                candidate for candidate in known_ids
                if candidate != action_id and (
                    action_id.startswith(f"{candidate}.")
                    or action_id.startswith(f"{candidate}[")
                )
            ]
            if candidates:
                parent_id = max(candidates, key=len)
        if parent_id is not None:
            children_by_parent.setdefault(parent_id, []).append(item)
        else:
            roots.append(item)

    ordered = []
    visited = set()

    def _emit(item):
        item_id = id(item)
        if item_id in visited:
            return
        visited.add(item_id)
        ordered.append(item)
        action_id = str(item.get("action_id") or "")
        if action_id and action_id in children_by_parent:
            for child in children_by_parent.pop(action_id):
                _emit(child)

    for root in roots:
        _emit(root)
    for item in items:
        _emit(item)
    return ordered


def _run_items(run_id):
    """One run's stored steps, oldest first: ``(status, payload)``.

    The read behind api_get, split out so the replay and cancel paths —
    which run in a loop over up to MAX_REPLAY_FAILED runs and never need
    the list's cross-run derivation — don't pay for the extra scan it costs.
    """
    items = _table().query(
        IndexName=GSI_NAME,
        KeyConditionExpression=Key("run_id").eq(run_id),
    ).get("Items", [])
    if not items:
        # Rows written before run grouping carry no run_id for the GSI to
        # index; the fallback scan sees only those (they age out with the
        # 90-day TTL once run_id-written rows dominate the table).
        items = [
            item for item in _table().scan(
                FilterExpression="attribute_not_exists(run_id)", Limit=500,
            ).get("Items", [])
            if run_id_of(item) == run_id
        ]
    items.sort(key=lambda item: (str(item.get("started_at") or ""), str(item.get("execution_id") or "")))
    return _order_steps_hierarchically(items)


def _match_run_id(candidate, raw, workflow_hint, fragment):
    """Whether one stored run id answers a short or event-form lookup."""
    if candidate == raw:
        return True
    if workflow_hint:
        # ``workflow:prefix``: the event part starts with the fragment.
        if not candidate.startswith(workflow_hint + ":"):
            return False
        event = candidate[len(workflow_hint) + 1:]
        return event == fragment or event.startswith(fragment)
    # Bare input: the full run id starts with it, or the event part (after
    # the workflow prefix) equals it or starts with it.
    if ":" in candidate:
        event = candidate.split(":", 1)[1]
        if event == raw or event.startswith(raw):
            return True
    return candidate.startswith(raw)


def _inbox_runs(event_id):
    """Candidate ``workflow:event`` ids from the inbox row's matched list.

    A deleted workflow leaves runs no workflow list names anymore; the
    inbox row that fanned the event out still links them.
    """
    from ..triggers import inbox as inbox_store

    try:
        row = inbox_store.stored(event_id)
    except Exception:
        return []
    if not row:
        return []
    return [f"{workflow}:{event_id}" for workflow in (row.get("matched") or [])
            if workflow]


def _bare_matches(raw):
    """Distinct run ids whose event part equals or starts with ``raw``.

    Each workflow's indexed partition is read newest-first but at most
    ``_BARE_PREFIX_PAGES`` pages (the same source the workflow list uses,
    bounded to fit the API response budget), so a bare short prefix finds
    runs weeks old that the scan window no longer reaches. Partitions fan
    out over a thread pool — sequential reads exceed the budget once every
    workflow's history is walked. Falls back to the scan window when the
    workflow store or the index is unavailable.
    """
    try:
        workflow_ids = sorted({str(workflow.get("id") or "")
                               for workflow in _workflows_now()})
    except Exception:
        workflow_ids = []
    workflow_ids = [workflow_id for workflow_id in workflow_ids if workflow_id]
    if not workflow_ids:
        return sorted({run_id for run_id in _resolution_pool(None)
                       if _match_run_id(run_id, raw, None, raw)})

    def _partition_matches(workflow_id):
        try:
            items = _workflow_items(workflow_id, max_pages=_BARE_PREFIX_PAGES,
                                    table=table)
        except Exception:
            return []
        if items is None:
            return []
        return [run_id_of(item) for item in items
                if item.get("kind") != "failure-notice"
                and run_id_of(item)
                and _match_run_id(run_id_of(item), raw, workflow_id, raw)]

    # One handle for the whole fan-out: every partition read shares its
    # connections (the HTTP pool behind one handle fits the worker count).
    table = _table()
    with ThreadPoolExecutor(max_workers=min(10, len(workflow_ids))) as pool:
        partitions = pool.map(_partition_matches, workflow_ids)
    return sorted({run_id for runs in partitions for run_id in runs})


def _resolution_pool(workflow_hint):
    """Distinct run ids to match a short/event-form lookup against.

    A workflow-qualified lookup reads that workflow's indexed
    partition (the same source the workflow list uses); anything
    else searches the bounded scan window the filtered list walks, so an
    old run outside the window still reads as not found rather than as a
    wrong run.
    """
    if workflow_hint:
        items, _ = _workflow_window(workflow_hint, filtered=True)
        if items is not None:
            return sorted({run_id_of(item) for item in items
                           if item.get("kind") != "failure-notice" and run_id_of(item)})
    window, _ = _scan_items(filtered=True, lean=True)
    return sorted({run_id_of(item) for item in window
                   if item.get("kind") != "failure-notice" and run_id_of(item)})


# Cap the ambiguity error's run list: the count says how many matched, the
# sample says which shape they are.
_AMBIGUOUS_MATCHES_SHOWN = 10

# Bare-prefix fan-out reads each workflow partition newest-first but stops
# after this many index pages per workflow: a bounded prefix search that
# fits the API response budget. Two 1 MB pages of lean index rows cover
# weeks of history for even the busiest workflows; older runs stay
# reachable through their full id (exact GSI hit) or a workflow:prefix
# form (which reads more of one partition).
_BARE_PREFIX_PAGES = 2


def _resolve_run(raw):
    """The stored run behind exact, event-form, or short-prefix input.

    Returns ``(200, {"run_id": canonical, "items": steps})``. An exact
    ``workflow:event`` hit answers from the GSI; a full bare event id
    answers from its inbox row; a short prefix matches newest-first
    against the workflow partitions (bounded per workflow, more of the
    partition for a ``workflow:prefix`` form) when it names exactly one
    run. Several matches are a 409 naming them instead of a 404 hiding
    them; no match stays a 404.
    """
    raw = str(raw or "").strip()
    if not raw:
        return 400, {"error": "run_id is required"}
    items = _run_items(raw)
    if items:
        return 200, {"run_id": raw, "items": items}
    if ":" in raw:
        workflow_hint, fragment = (part.strip() for part in raw.split(":", 1))
        if not workflow_hint or not fragment:
            return 404, {"error": "Run not found"}
        matches = [run_id for run_id in _resolution_pool(workflow_hint)
                   if _match_run_id(run_id, raw, workflow_hint, fragment)]
    else:
        # A full event id answers straight from its inbox row (one read
        # plus one GSI query per matched workflow), skipping the fan-out;
        # the row's matched list is the complete set of runs for that
        # event. Anything else fans out over the workflow partitions.
        inbox_candidates = _inbox_runs(raw)
        if inbox_candidates:
            matches = [candidate for candidate in inbox_candidates
                       if _run_items(candidate)]
        else:
            matches = _bare_matches(raw)
    if len(matches) == 1:
        run_id = matches[0]
        return 200, {"run_id": run_id, "items": _run_items(run_id)}
    if len(matches) > 1:
        shown = matches[:_AMBIGUOUS_MATCHES_SHOWN]
        extra = (f" (showing {len(shown)} of {len(matches)})"
                 if len(matches) > len(shown) else "")
        return 409, {"error": f"Ambiguous run id '{raw}'; matches {len(matches)} runs: "
                              f"{', '.join(shown)}{extra}",
                     "matches": shown}
    return 404, {"error": "Run not found"}


def api_get(run_id):
    """One run's step-by-step flow: status, input, output, duration, error.

    Accepts the full ``workflow:event`` id, a bare event id (the form the
    inbox links), or a unique short prefix of either (``workflow:prefix``
    included). An ambiguous prefix names its matches instead of 404ing.
    """
    status, payload = _resolve_run(run_id)
    if status != 200:
        return status, payload
    run_id = payload["run_id"]
    items = payload["items"]
    run = run_summary(run_id, items)
    # Derive recovery for this one run too, so the detail view and the list
    # agree on whether it still needs action. The GSI already gave us this
    # run; the recovering evidence is whatever completed run of the same
    # workflow the list scan reads, so reuse that bounded walk.
    if not run.get("resolved") and run.get("status") in RESOLVED_STATUSES:
        window, _ = _scan_items(filtered=True, lean=True, workflow_id=run.get("workflow_id"))
        candidates = _derive_recovered([run] + _group_runs(window))
        run = next((row for row in candidates if row["run_id"] == run_id), run)
    return 200, {
        "run": run,
        "steps": [_step_view(item) for item in items],
    }


def _raw_pointer(data):
    """The raw-copy pointer a recorded event data carries, if any: either a
    live ``s3``/``raw_mime`` reference or the pointer staged inside a
    clipping preview."""
    from ..triggers import inbox as inbox_store

    if not isinstance(data, dict):
        return None
    return (data.get("s3") or data.get("raw_mime")
            or inbox_store.pointer_from_preview(data.get("preview")))


def _replay_data(data, original_event_id, steps=()):
    """Full trigger data for a clipped step input, rebuilt from the raw
    email copy a pointer names. Returns ``(data, None)``, or
    ``(None, error)`` — no pointer, unreadable copy — and the caller keeps
    its explicit replay refusal.

    The first recorded step's input is checked first, then every later
    step: an event re-executed against a re-pointed envelope keeps its
    original clipped trigger in the early steps while later steps record
    the full data, raw pointer included (live case: the Oct 14 Lidl invoice
    ran clipped, was replayed from raw/recovery, and only the dataops step
    carried the ``raw_mime`` reference)."""
    from ..triggers import inbox as inbox_store
    from ..triggers.intake import email_ingress

    pointer = _raw_pointer(data)
    if not pointer:
        for step in steps:
            pointer = _raw_pointer(step.get("input")
                                   if isinstance(step, dict) else None)
            if pointer:
                break
    if not pointer:
        item = inbox_store.stored(original_event_id) or {}
        pointer = _raw_pointer(item.get("data") or {})
    if not pointer:
        return None, "The original event data was too large to store; it cannot be replayed"
    full, error = email_ingress.replay_data(pointer)
    if error:
        return None, f"The stored raw email {error}; it cannot be replayed"
    return full, None


def replay_event(run_id, steps):
    """Rebuild the original trigger envelope from a run's stored steps.

    Every step of a run records the same event data as its input, so the
    first step with data carries the trigger. The replay gets a fresh event
    id (a fresh run in history) while ``correlation_id`` keeps the original
    event id, tying the rerun to the run it came from. A clipped input
    rehydrates from the raw email copy its inbox row points at.

    Returns ``(event, None)``, or ``(None, error)`` when the stored steps
    cannot be replayed.
    """
    original_event_id = run_id.split(":", 1)[1] if ":" in run_id else run_id
    first = next(
        (step for step in steps if step.get("input") not in (None, "", {}, [])),
        None,
    )
    if first is None:
        return None, "This run's event data was not recorded; it cannot be replayed"
    data = first.get("input")
    if isinstance(data, dict) and data.get("truncated"):
        data, error = _replay_data(data, original_event_id, steps)
        if error:
            return None, error
    event_id = f"replay-{uuid.uuid4()}"
    event = {
        "schema_version": "1.0",
        "id": event_id,
        "correlation_id": original_event_id,
        "connector": first.get("connector"),
        "event": first.get("event_type"),
        "source": first.get("connector"),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "data": data if isinstance(data, dict) else {},
    }
    if event["connector"] == "email" and event["event"] == "message.received":
        # A routed email flow matches on the route label the intake
        # resolves and reads attachments the intake staged from the raw
        # copy — neither lives in the recorded flat data, so without the
        # contract a replayed email matches no workflow at all (the live
        # 2026-10-15 case). The worker's email normalizer re-runs on the
        # contract and rebuilds the rich event; data stays for the
        # trigger-sample view.
        from ..triggers.intake import email_ingress

        event.update(email_ingress.contract_fields(event["data"], event_id))
    return event, None


def _queue():
    return store.queue()


def _resume_key():
    from ..engine.worker import RESUME_KEY

    return RESUME_KEY


def _workflows_now():
    from ..engine.matching import all_workflows

    return all_workflows()


def _known_step(actions, steps, from_step):
    """Whether ``from_step`` names a real step: recorded in the run, or
    nested anywhere in the workflow's current definition (a branch body, a
    loop body, an error branch)."""
    if any(step.get("action_id") == from_step for step in steps):
        return True

    def walk(chain):
        for action in chain or []:
            if not isinstance(action, dict):
                continue
            if str(action.get("id") or "") == from_step:
                return True
            for value in action.values():
                if isinstance(value, list) and walk(
                        [item for item in value if isinstance(item, dict)]):
                    return True
        return False

    return walk(actions)


def _resume_from_step(run_id, run, steps, from_step, event):
    """The worker resume envelope that re-runs a run from one step on.

    The worker already knows how to continue a parked run: a resume
    envelope carries the remaining chain segments and the accumulated step
    outputs, and the engine replays them through the same step leases as a
    fresh run. Replay-from-step is that path with the pieces rebuilt from
    history: the tail of the workflow's current definition from the chosen
    step onward, every step recorded before it seeded into ``step_outputs``
    (so templates still read ``{steps.<id>.output.*}``), and the fresh
    event the run replay always mints — a new run in history tied to the
    original by correlation id.

    Returns ``(resume_body, None)``, or ``(None, (status, payload))`` when
    the workflow or the step cannot start a replay.
    """
    workflow_id = run.get("workflow_id") or run_id.split(":", 1)[0]
    workflow = next((candidate for candidate in _workflows_now()
                     if candidate.get("id") == workflow_id), None)
    if workflow is None:
        return None, (404, {"error": f"Workflow '{workflow_id}' no longer exists; "
                                     "it cannot be replayed from a step"})
    if not workflow.get("enabled", True):
        return None, (409, {"error": f"Workflow '{workflow_id}' is disabled; "
                                     "enable it before replaying from a step"})
    actions = workflow.get("actions") or []
    position = next((index for index, action in enumerate(actions)
                     if str(action.get("id") or index) == from_step), None)
    if position is None:
        # An id known to the run (or nested in the definition) can name a
        # real step that cannot start a chain — a conflict, not a miss. An
        # id unknown to both is simply not there: 404.
        if not _known_step(actions, steps, from_step):
            return None, (404, {"error": f"Step '{from_step}' is unknown to run "
                                         f"'{run_id}' and workflow '{workflow_id}'"})
        return None, (409, {"error": f"Step '{from_step}' is not a top-level step of "
                                     f"workflow '{workflow_id}'; only top-level "
                                     "steps can start a replay"})
    # Seed every step recorded before the chosen one started (the rerun
    # re-executes the chosen step and everything after); a chosen step the
    # original run never reached seeds everything, the rerun starts fresh
    # there. The same steps ride along as ``reused_steps`` so the resume
    # records them in the rerun's history — they did not run again, the
    # rerun picked up their recorded outputs.
    chosen = next((step for step in steps if step.get("action_id") == from_step), None)
    moment = str(chosen.get("started_at") or "") if chosen else ""
    step_outputs = {}
    reused_steps = []
    for step in steps:
        action_id = str(step.get("action_id") or "")
        if not action_id or (moment and str(step.get("started_at") or "") >= moment):
            continue
        output = step.get("output") if isinstance(step.get("output"), dict) else {}
        entry = {"status": step.get("status") or "completed", "output": output}
        if step.get("error"):
            entry["error"] = step.get("error")
        step_outputs[action_id] = entry
        reused_steps.append({"action_id": action_id,
                             "action_type": step.get("action_type"),
                             "output": output})
    return {
        "workflow_id": workflow_id,
        "event": event,
        "resume_at": time.time(),
        "delay_action_id": None,
        "paused_ids": [],
        "segments": [{"steps": actions[position:], "prefix": "", "scope": None}],
        "step_outputs": step_outputs,
        "reused_steps": reused_steps,
        "run_id": f"{workflow_id}:{event['id']}",
    }, None


def api_replay(run_id, *, queue=None, from_step=None):
    """Re-execute a past run by re-injecting its original trigger event.

    The rebuilt envelope is published to the event queue, so the worker
    picks it up through the normal path: workflows are matched afresh and
    the rerun is recorded in run history like any other run. Asynchronous,
    hence 202; the response projects the replayed run's id from the
    original run's workflow.

    With ``from_step`` (a top-level step id), the early steps do not run
    again — the envelope is a synthetic resume (the worker's own
    park-and-continue path) carrying the workflow from that step onward
    plus the recorded outputs of everything before it, so a long chain can
    be retried at the step that failed without re-firing the trigger and
    the paid-for early actions.
    """
    run_id = str(run_id or "").strip()
    from_step = str(from_step or "").strip()
    if not run_id:
        return 400, {"error": "run_id is required"}
    status, resolved = _resolve_run(run_id)
    if status != 200:
        return status, resolved
    run_id = resolved["run_id"]
    items = resolved["items"]
    payload = {"run": run_summary(run_id, items),
               "steps": [_step_view(item) for item in items]}
    steps = payload.get("steps") or []
    event, error = replay_event(run_id, steps)
    if error:
        return 409, {"error": error}
    if from_step:
        resume, error = _resume_from_step(run_id, payload.get("run") or {},
                                          steps, from_step, event)
        if error:
            return error
        message = {_resume_key(): resume}
    else:
        message = event
    (queue or _queue()).send_message(
        QueueUrl=os.environ["EVENT_QUEUE_URL"],
        MessageBody=json.dumps(message, default=str),
    )
    workflow_id = (payload.get("run") or {}).get("workflow_id") or run_id.split(":", 1)[0]
    response = {
        "accepted": True,
        "replayed_from": run_id,
        "event_id": event["id"],
        "run_id": f"{workflow_id}:{event['id']}",
    }
    if from_step:
        response["from_step"] = from_step
    return 202, response


def api_cancel(run_id):
    """Cancel a suspended run: its parked steps close out ``cancelled``.

    The durable record of a suspension is the run history itself — a parked
    run's delay steps read ``delayed`` until the queue resumes it — so
    cancelling means flipping every still-``delayed`` step of the run to
    ``cancelled``. Each write is conditional on the step still being parked
    (the same conditional-update style the worker's close-out uses), so a
    resume landing at the same moment cannot double-write a step: exactly
    one side wins, and the worker drops the envelope when it finds the pause
    cancelled. The response carries the rolled-up run after the flip; a run
    with nothing parked is not suspended, hence the 409.
    """
    run_id = str(run_id or "").strip()
    if not run_id:
        return 400, {"error": "run_id is required"}
    status, payload = api_get(run_id)
    if status != 200:
        return status, payload
    run_id = (payload.get("run") or {}).get("run_id") or run_id
    parked = [step for step in payload.get("steps") or []
              if step.get("status") == "delayed"]
    if not parked:
        return 409, {"error": "Run is not suspended; nothing to cancel"}
    table = _table()
    cancelled = 0
    for step in parked:
        try:
            table.update_item(
                Key={"execution_id": step.get("execution_id")},
                UpdateExpression=("SET #status = :cancelled, finished_at = :finished, "
                                  "expires_at = :expires"),
                ConditionExpression="#status = :delayed",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":cancelled": "cancelled",
                    ":delayed": "delayed",
                    ":finished": datetime.now(timezone.utc).isoformat(),
                    ":expires": int(datetime.now(timezone.utc).timestamp()) + 90 * 86400,
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            continue  # a resume (or a second cancel) already settled the step
        cancelled += 1
    _, refreshed = api_get(run_id)
    return 200, {
        "accepted": True,
        "run_id": run_id,
        "cancelled": cancelled,
        "run": refreshed.get("run") or {},
    }


def api_resolve(run_id, *, note=None, by=None):
    """Mark a failed run fixed: it stops counting as a problem.

    The counterpart to the failure views — an operator saying "this is
    handled" about a failure nothing will ever re-derive away. A dead
    workflow's last run, a negative test that is supposed to fail, a
    one-off event whose cause is gone: none of them get a later completed
    run, so only an explicit mark retires them.

    Like api_cancel, the durable record is the run history itself: the
    stamp lands on every step of the run, and run_summary rolls it up, so
    the mark survives whatever the scan window does. Steps are written
    unconditionally and the write is idempotent — pressing the button twice
    stamps the same moment twice rather than racing, and a second press
    reports ``already_resolved`` instead of failing.

    Only a failure can be resolved (a healthy run has nothing to retire),
    hence 409. The write never changes a step's status: a resolved run still
    reads ``failed`` with its error in history — it just leaves the
    actionable sets.
    """
    run_id = str(run_id or "").strip()
    if not run_id:
        return 400, {"error": "run_id is required"}
    status, payload = api_get(run_id)
    if status != 200:
        return status, payload
    run = payload.get("run") or {}
    run_id = run.get("run_id") or run_id
    if run.get("status") not in RESOLVED_STATUSES:
        return 409, {"error": f"Run '{run_id}' is {run.get('status') or 'unknown'}; "
                              "only a failed run can be marked fixed"}
    if run.get("resolved"):
        return 200, {
            "resolved": True,
            "already_resolved": True,
            "run_id": run_id,
            "resolved_at": run.get("resolved_at"),
            "resolved_reason": run.get("resolved_reason"),
            "run": run,
        }
    moment = datetime.now(timezone.utc).isoformat()
    table = _table()
    written = 0
    for step in payload.get("steps") or []:
        key = step.get("execution_id")
        if not key:
            continue
        table.update_item(
            Key={"execution_id": key},
            UpdateExpression=("SET resolved_at = :at, resolved_reason = :reason, "
                              "resolved_by = :by"),
            ExpressionAttributeValues={
                ":at": moment,
                ":reason": "acknowledged",
                ":by": str(by or "unknown"),
            },
        )
        written += 1
    _, refreshed = api_get(run_id)
    return 200, {
        "resolved": True,
        "already_resolved": False,
        "run_id": run_id,
        "steps": written,
        "resolved_at": moment,
        "resolved_reason": "acknowledged",
        "note": str(note) if note else None,
        "run": refreshed.get("run") or {},
    }


def api_replay_failed(workflow_id, *, queue=None):
    """Replay the latest failed runs of one workflow, Zapier-style.

    Enumerates the workflow's failed runs through the same filtered list the
    operator sees (bounded to MAX_REPLAY_FAILED) and re-injects each through
    api_replay. Failures already resolved are left alone — a run the operator
    marked fixed, or one a completed rerun recovered, is not what "replay
    failed" is for. Runs whose event data was never recorded, or only as a
    truncated preview, are skipped with a reason instead of failing the
    batch. Asynchronous like a single replay, hence 202.
    """
    workflow_id = str(workflow_id or "").strip()
    if not workflow_id:
        return 400, {"error": "workflow_id is required"}
    status, payload = api_list(MAX_REPLAY_FAILED, workflow_id=workflow_id,
                               status="problems")
    if status != 200:
        return status, payload
    results = []
    replayed = 0
    for run in payload["runs"]:
        run_status, run_payload = api_replay(run["run_id"], queue=queue)
        if run_status == 202:
            replayed += 1
            results.append({
                "run_id": run["run_id"],
                "replayed": True,
                "new_run_id": run_payload.get("run_id"),
            })
        else:
            results.append({
                "run_id": run["run_id"],
                "replayed": False,
                "reason": run_payload.get("error") or f"replay returned {run_status}",
            })
    return 202, {
        "accepted": True,
        "workflow_id": workflow_id,
        "replayed": replayed,
        "skipped": len(results) - replayed,
        "runs": results,
    }


def api_trigger_sample(workflow_id):
    """The trigger input an author can fill ``{trigger.*}`` templates from.

    The most recent run for ``workflow`` carries its recorded trigger input
    (the same envelope rebuild the replay button uses), which is exactly
    what autofill should offer — the workflow's real last event, not an
    example. With no runs at all, the fall back is the trigger-discovery
    sample for the workflow's own connector (live fetch, then the newest
    recorded run of that connector, then a documented example), so a
    never-run workflow still gets realistic shapes. A workflow driven by a
    stored poll trigger names that poll to the live branch, so the sample
    comes off the real bucket/sheet/channel rather than the documented
    example. Neither source applies — unknown workflow, or a connector
    nothing can sample — is a 404.

    Behind ``GET /api/admin|agent/triggers/sample?workflow=<id>``.
    """
    workflow_id = str(workflow_id or "").strip()
    if not workflow_id:
        return 400, {"error": "workflow is required"}
    status, payload = api_list(DEFAULT_LIMIT, workflow_id=workflow_id)
    newest = next(iter(payload.get("runs") or []), None)
    if newest:
        got_status, detail = api_get(newest["run_id"])
        if got_status == 200:
            envelope, error = replay_event(newest["run_id"], detail.get("steps") or [])
            if envelope is not None and not error:
                return 200, {
                    "workflow": workflow_id,
                    "source": "history",
                    "run_id": newest["run_id"],
                    "connector": envelope.get("connector"),
                    "event": envelope.get("event"),
                    "occurred_at": newest.get("started_at"),
                    "data": envelope.get("data") if isinstance(envelope.get("data"), dict) else {},
                }
    from . import overview

    trigger = next(
        (workflow.get("trigger") or {} for workflow in overview._workflows()
         if workflow.get("id") == workflow_id),
        {},
    )
    connector = str(trigger.get("connector") or "").strip()
    if not connector:
        return 404, {"error": f"no runs recorded for workflow '{workflow_id}'"}
    from ..connectors import trigger_discovery

    try:
        discovered = trigger_discovery.discover(
            connector, kind="sample",
            event=trigger.get("event") or None)
    except trigger_discovery.DiscoveryNotFound as exc:
        return 404, {"error": str(exc)}
    except trigger_discovery.DiscoveryUpstream as exc:
        return 502, {"error": str(exc)}
    except ValueError as exc:
        return 400, {"error": str(exc)}
    sample = discovered.get("sample") or {}
    return 200, {
        "workflow": workflow_id,
        "source": discovered.get("source") or "discovery",
        "connector": discovered.get("connector"),
        "event": discovered.get("event"),
        "occurred_at": sample.get("occurred_at"),
        "data": sample.get("data") if isinstance(sample.get("data"), dict) else {},
    }
