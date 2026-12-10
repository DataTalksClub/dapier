"""storage_get / storage_set / storage_delete / storage_find /
storage_claim: per-workflow key-value state in DynamoDB.

Zapier's Storage: cross-run memory for a workflow. Every item lives under
the workflow's own partition — partition key ``scope`` is the workflow id,
sort key ``key`` is the stored key — so one table serves every workflow and
no workflow can read another's values. An item carries ``value`` (a string),
``updated_at`` (ISO) and, when the set asked for a TTL, ``expires`` (epoch
seconds — the table's TTL attribute; DynamoDB deletes expired items in the
background).

``storage_claim`` is the one conditional write: several runs racing to
handle the same thing (a webhook and a mail about one recording, retries of
either) call it on one key, exactly the first wins, and the others read
``claimed: false``. A claim is a lease — ``lease_until`` epoch seconds — so
a run that dies mid-work never strands the key: once the lease passes, the
next caller takes it over.

The table name comes from the ``STORAGE_TABLE`` environment variable; the
runners raise a clear ValueError when it is unset, and when a run somehow
arrives without a workflow id (the scope).
"""
import os
import time
from datetime import datetime, timezone

from .templating import render

FIND_DEFAULT_LIMIT = 20
FIND_MAX_LIMIT = 50


def _table():
    """The workflow-state table named by ``STORAGE_TABLE``."""
    name = str(os.environ.get("STORAGE_TABLE") or "").strip()
    if not name:
        raise ValueError(
            "the storage actions need the STORAGE_TABLE environment variable "
            "(the DynamoDB table that holds per-workflow key-value state)")
    import boto3

    return boto3.resource("dynamodb").Table(name)


def _scope(workflow_id):
    """The workflow's id as the item's partition key."""
    scope = str(workflow_id or "").strip()
    if not scope:
        raise ValueError("storage actions need a workflow id to scope the values to")
    return scope


def _key(action, runner, event=None, steps=None):
    """The action's ``key``, template-rendered like its value.

    A literal key renders to itself; a templated one ({recording_uuid},
    {steps.lookup.output.row}) addresses one item per event, which is what
    per-item locks and per-occurrence records need.
    """
    key = render(str(action.get("key") or "").strip(), event, steps).strip()
    if not key:
        raise ValueError(f"{runner} requires a key")
    return key


def _kv_key(key, *, allow_empty=False):
    key = str(key or "").strip()
    if not key and not allow_empty:
        raise ValueError("storage actions need a non-empty key")
    return key


def _ttl(ttl_seconds):
    """``ttl_seconds`` as an int, or None when unset (see Action: number field)."""
    if ttl_seconds is None or (isinstance(ttl_seconds, str) and not ttl_seconds.strip()):
        return None
    try:
        ttl = int(ttl_seconds)
    except (TypeError, ValueError):
        raise ValueError("storage_set ttl_seconds must be a whole number of seconds")
    if ttl < 1:
        raise ValueError("storage_set ttl_seconds must be at least 1")
    return ttl


def _lease_seconds(lease_seconds):
    """``lease_seconds`` as a positive whole number, or None when unset."""
    if lease_seconds is None or (isinstance(lease_seconds, str) and not lease_seconds.strip()):
        return None
    try:
        value = float(lease_seconds)
    except (TypeError, ValueError):
        value = 0.0
    if not value.is_integer() or value < 1:
        raise ValueError("storage_claim lease_seconds must be a whole number of seconds, at least 1")
    return int(value)


# The plain KV layer under the runners: the /api/*/storage endpoints drive
# the same table and rules through these, so console, CLI and runs cannot
# drift apart (UI/CLI parity — AGENTS.md).

def kv_get(scope, key):
    """The stored item for ``key`` under ``scope``, or None."""
    return _table().get_item(
        Key={"scope": _scope(scope), "key": _kv_key(key)}, ConsistentRead=True).get("Item") or None


def kv_set(scope, key, value, ttl_seconds=None):
    """Store ``value`` (already rendered) under ``key``; returns the item."""
    item = {
        "scope": _scope(scope),
        "key": _kv_key(key),
        "value": str(value),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    ttl = _ttl(ttl_seconds)
    if ttl is not None:
        item["expires"] = int(time.time()) + ttl
    _table().put_item(Item=item)
    return item


def kv_delete(scope, key):
    """Remove ``key``; True when an item was actually there."""
    response = _table().delete_item(
        Key={"scope": _scope(scope), "key": _kv_key(key)}, ReturnValues="ALL_OLD")
    return bool(response.get("Attributes"))


def _epoch(value):
    """A stored number as an int (DynamoDB hands numbers back as Decimal)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _conditional_put(item, condition, names, values):
    """``put_item`` under a condition; False when the condition failed."""
    from botocore.exceptions import ClientError

    try:
        _table().put_item(Item=item, ConditionExpression=condition,
                          ExpressionAttributeNames=names,
                          **({"ExpressionAttributeValues": values} if values else {}))
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return False
    return True


def kv_claim(scope, key, value, ttl_seconds=None, lease_seconds=None):
    """Store ``value`` under ``key`` unless something holds it.

    Returns ``(item, claimed)``. An absent key is claimed with one
    conditional put. A present key is held for good when it was written
    without a lease (a plain ``kv_set``), and held until ``lease_until``
    otherwise; once that moment has passed the claim is taken over with a
    compare-and-swap on the stale lease value, so two callers that both see
    it expired still cannot both win. ``lease_seconds`` omitted writes a
    claim that never lapses.

    Every expression names only attributes the call has just seen, so a
    plain-set item or a concurrently deleted one reads as "held" rather
    than an expression error.
    """
    now = int(time.time())
    lease = _lease_seconds(lease_seconds)
    item = {
        "scope": _scope(scope),
        "key": _kv_key(key),
        "value": str(value),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "lease_until": HELD_FOR_GOOD if lease is None else now + lease,
    }
    ttl = _ttl(ttl_seconds)
    if ttl is not None:
        item["expires"] = now + ttl
    if _conditional_put(item, "attribute_not_exists(#s)", {"#s": "scope"}, {}):
        return item, True
    holder = kv_get(scope, key) or {}
    stale = _epoch(holder.get("lease_until"))
    if stale is None or stale > now:
        return holder, False
    took = _conditional_put(
        item, "#l = :seen", {"#l": "lease_until"}, {":seen": stale})
    if not took:
        return kv_get(scope, key) or holder, False
    return item, True


# ``lease_until`` of a claim written without ``lease_seconds``: 2100-01-01.
HELD_FOR_GOOD = 4102444800


def kv_find(scope, prefix, limit=None):
    """Items under ``scope`` whose key starts with ``prefix``, ascending by key."""
    count = FIND_MAX_LIMIT if limit is None else max(1, min(int(limit), FIND_MAX_LIMIT))
    from boto3.dynamodb.conditions import Key

    condition = Key("scope").eq(_scope(scope))
    prefix = _kv_key(prefix, allow_empty=True)
    # DynamoDB rejects an empty string in a key condition, so "no prefix"
    # (every key in the scope) is the partition match alone.
    if prefix:
        condition = condition & Key("key").begins_with(prefix)
    response = _table().query(KeyConditionExpression=condition, Limit=count)
    return response.get("Items") or []


def _rendered_value(action, event, steps, runner="storage_set"):
    """``value`` as a stored string, template-rendered like the sheets actions."""
    raw = action.get("value")
    if raw is None:
        raise ValueError(f"{runner} requires a value")
    return render(raw, event, steps) if isinstance(raw, str) else str(raw)


def run_storage_get(action, event, workflow_id, steps=None):
    """Read this workflow's value for ``key``.

    A missing key is a result, not an error:
    ``{"key": ..., "value": "", "found": False}``.
    """
    key = _key(action, "storage_get", event, steps)
    item = kv_get(workflow_id, key) or {}
    return {"key": key, "value": str(item.get("value") or ""), "found": bool(item)}


def run_storage_set(action, event, workflow_id, steps=None):
    """Store ``value`` under ``key`` for this workflow (overwrite is a plain put).

    ``value`` is template-rendered from the event and earlier steps; optional
    ``ttl_seconds`` stamps ``expires`` = now + ttl so the table's TTL cleans
    the item up. Output: ``{"key", "stored": True}`` plus ``expires`` when set.
    """
    key = _key(action, "storage_set", event, steps)
    ttl = _ttl(action.get("ttl_seconds"))
    item = kv_set(workflow_id, key, _rendered_value(action, event, steps), ttl)
    output = {"key": key, "stored": True}
    if ttl is not None:
        output["expires"] = item["expires"]
    return output


def run_storage_claim(action, event, workflow_id, steps=None):
    """Claim ``key`` for this run: the first caller stores ``value``.

    ``claimed: true`` means this run now owns the key and carries on;
    ``claimed: false`` hands back the holder's stored ``value`` instead, so
    a later run can tell "already finished" (the holder records the
    outcome) from "another run is still on it" and retry later.
    ``lease_seconds`` bounds how long a claim holds after its run goes
    silent; omit it for a claim that never lapses. ``ttl_seconds`` cleans
    the item up afterwards like ``storage_set``.
    """
    key = _key(action, "storage_claim", event, steps)
    item, claimed = kv_claim(workflow_id, key,
                             _rendered_value(action, event, steps, "storage_claim"),
                             ttl_seconds=action.get("ttl_seconds"),
                             lease_seconds=action.get("lease_seconds"))
    output = {"key": key, "claimed": claimed,
              "lease_until": _epoch(item.get("lease_until"))}
    if not claimed:
        output["value"] = str(item.get("value") or "")
    return output


def run_storage_delete(action, event, workflow_id, steps=None):
    """Remove ``key`` from this workflow's values.

    ``deleted`` reports whether an item was actually there — deleting a
    missing key is fine.
    """
    key = _key(action, "storage_delete", event, steps)
    return {"key": key, "deleted": kv_delete(workflow_id, key)}


def _find_limit(action):
    raw = str(action.get("limit") or "").strip()
    if not raw:
        return FIND_DEFAULT_LIMIT
    try:
        limit = int(raw)
    except ValueError:
        raise ValueError("storage_find limit must be a whole number")
    if limit < 1:
        raise ValueError("storage_find limit must be at least 1")
    return min(limit, FIND_MAX_LIMIT)


def run_storage_find(action, event, workflow_id, steps=None):
    """List this workflow's keys under ``prefix``, ascending by key.

    One Query (scope equals the workflow, key begins with the prefix), capped
    by ``limit`` (default 20, at most 50). Output: ``{"items": [{"key",
    "value"}...], "count"}``.
    """
    prefix = render(str(action.get("prefix") or "").strip(), event, steps).strip()
    if not prefix:
        raise ValueError("storage_find requires a prefix")
    items = kv_find(workflow_id, prefix, _find_limit(action))
    return {
        "items": [
            {"key": str(item.get("key") or ""), "value": str(item.get("value") or "")}
            for item in items
        ],
        "count": len(items),
    }
