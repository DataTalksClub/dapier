"""Replay the reverse journal into DynamoDB after PostgreSQL is fenced.

Changes to one key stay in journal order on one lane, and lanes run in parallel.
Each lane stores its position, so a stopped replay continues where it was.
"""

import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from botocore.exceptions import ClientError

from .import_snapshot import canonical
from .journal_apply import reverse_requests, wire_image

SETS = {"SS", "NS", "BS"}


class ReplayConflict(RuntimeError):
    """DynamoDB holds a value that neither side of the journal entry explains."""


def sdk_value(value):
    """Convert one JSON AttributeValue to the form boto3 clients accept."""
    (kind, data), = value.items()
    if kind == "B":
        return {"B": base64.b64decode(data)}
    if kind == "BS":
        return {"BS": [base64.b64decode(element) for element in data]}
    if kind == "M":
        return {"M": {name: sdk_value(element) for name, element in data.items()}}
    if kind == "L":
        return {"L": [sdk_value(element) for element in data]}
    return value


def comparable(value):
    """DynamoDB keeps neither set order nor trailing zeros in numbers."""
    if isinstance(value, dict):
        if len(value) == 1:
            (kind, data), = value.items()
            if kind == "N" and isinstance(data, str):
                return {"N": str(Decimal(data).normalize())}
            if kind == "NS" and isinstance(data, list):
                return {"NS": sorted(str(Decimal(element).normalize()) for element in data)}
            if kind in SETS and isinstance(data, list):
                return {kind: sorted(data)}
        return {name: comparable(element) for name, element in value.items()}
    if isinstance(value, list):
        return [comparable(element) for element in value]
    return value


def lane_of(change, lanes):
    text = change["request"]["TableName"] + canonical(change["key"])
    return hashlib.sha256(text.encode()).digest()[0] % lanes


def sdk_request(change):
    request = dict(change["request"])
    for name in ("Item", "Key", "ExpressionAttributeValues"):
        if name in request:
            request[name] = {key: sdk_value(value) for key, value in request[name].items()}
    return request


def current_image(client, change):
    key = {name: sdk_value(value) for name, value in change["key"].items()}
    item = client.get_item(
        TableName=change["request"]["TableName"], Key=key, ConsistentRead=True).get("Item")
    return comparable(wire_image(item))


def apply_lane(client, changes):
    """Yield (position, applied) in order. A killed run can have applied more of
    the page than it recorded, so a row may already be several changes ahead."""
    ahead = {}
    for index, change in enumerate(changes):
        key = change["request"]["TableName"], canonical(change["key"])
        if change["position"] <= ahead.get(key, 0):
            yield change["position"], False
            continue
        call = client.put_item if change["operation"] == "PutItem" else client.delete_item
        try:
            call(**sdk_request(change))
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            current = current_image(client, change)
            matches = [
                later["position"] for later in changes[index:]
                if (later["request"]["TableName"], canonical(later["key"])) == key
                and comparable(later["request"].get("Item")) == current
            ]
            if not matches:
                raise ReplayConflict(f"position {change['position']}") from None
            # Later changes are conditional, so the first match is always safe.
            ahead[key] = matches[0]
            yield change["position"], False
        else:
            yield change["position"], True


def replay(connection, client, tables, *, lanes=16, page=2000, image=None):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS dapier_v1.reverse_progress (
            lane integer PRIMARY KEY, lanes integer NOT NULL, position bigint NOT NULL
        )
    """)
    done = {lane: position for lane, saved, position in connection.execute(
        "SELECT lane, lanes, position FROM dapier_v1.reverse_progress") if saved == lanes}
    saved_lanes = connection.execute(
        "SELECT count(*) FROM dapier_v1.reverse_progress WHERE lanes <> %s", (lanes,)).fetchone()[0]
    if saved_lanes:
        raise ValueError("Continue with the lane count the replay started with")
    after = min(done.values()) if len(done) == lanes else 0
    applied = repeated = 0

    def run(lane, changes):
        count = 0
        position = done.get(lane, 0)
        try:
            for position, new in apply_lane(client, changes):
                count += new
            return lane, position, count, None
        except Exception as error:
            return lane, position, count, error

    with ThreadPoolExecutor(lanes) as pool:
        while changes := list(reverse_requests(
                connection, tables, after=after, limit=page, image=image)):
            work = [[] for _ in range(lanes)]
            for change in changes:
                lane = lane_of(change, lanes)
                if change["position"] > done.get(lane, 0):
                    work[lane].append(change)
            results = list(pool.map(run, range(lanes), work))
            last = changes[-1]["position"]
            errors = [error for *_, error in results if error]
            for lane, position, count, error in results:
                done[lane] = position if error else max(position, last)
                applied += count
                repeated += 0 if error else len(work[lane]) - count
                connection.execute("""
                    INSERT INTO dapier_v1.reverse_progress VALUES (%s, %s, %s)
                    ON CONFLICT (lane) DO UPDATE SET position = excluded.position
                """, (lane, lanes, done[lane]))
            if errors:
                raise errors[0]
            after = last
    return applied, repeated
