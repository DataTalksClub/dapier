"""Offline change capture and reverse request planning for the PostgreSQL rehearsal."""

import base64
import re

from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from .import_snapshot import KEYS, canonical, decode, encode, has_nul, strings


class JournalGap(ValueError):
    """The available stream history cannot prove continuity."""


def key_columns(source, keys):
    pk_attr, sk_attr = KEYS[source]
    values = [keys[name]["S"] for name in (pk_attr, sk_attr) if name]
    if not all(isinstance(value, str) and value for value in values):
        raise ValueError("Invalid stream key type")
    return encode(values[0]), encode(values[1]) if sk_attr else ""


def stored_image(item):
    escaped = has_nul(item)
    return (strings(item, encode) if escaped else item), escaped


def suppress_reverse(connection):
    """Call inside the baseline or forward replay transaction."""
    connection.execute("SET LOCAL dapier.reverse_journal = 'off'")


def sequence_number(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,40}", value) or int(value) == 0:
        raise ValueError("Invalid Streams sequence number")
    return int(value)


def wire_image(value):
    """Keep JSON wire values, including base64 for SDK-decoded blobs."""
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, dict):
        return {key: wire_image(element) for key, element in value.items()}
    if isinstance(value, list):
        return [wire_image(element) for element in value]
    return value


def parse_record(source, record):
    event = record["eventName"]
    data = record["dynamodb"]
    if record["eventSource"] != "aws:dynamodb" or data["StreamViewType"] != "NEW_AND_OLD_IMAGES":
        raise ValueError("Expected a DynamoDB record with new and old images")
    keys = data["Keys"]
    if set(keys) != {name for name in KEYS[source] if name}:
        raise ValueError("Stream key attributes do not match partition schema")
    key_columns(source, keys)
    new, old = data.get("NewImage"), data.get("OldImage")
    if (new is not None, old is not None) != {
        "INSERT": (True, False), "MODIFY": (True, True), "REMOVE": (False, True)
    }.get(event):
        raise ValueError("Stream images do not match the event type")
    for image in (new, old):
        if image is not None and any(image.get(name) != value for name, value in keys.items()):
            raise ValueError("Stream image key does not match the record key")
    identity = record.get("userIdentity") or {}
    ttl = event == "REMOVE" and identity.get("type") == "Service" and (
        identity.get("principalId") == "dynamodb.amazonaws.com"
    )
    return (
        sequence_number(data["SequenceNumber"]), event, canonical(keys),
        canonical(wire_image(new)) if new is not None else None,
        canonical(wire_image(old)) if old is not None else None, ttl,
    )


class ForwardJournal:
    """The caller supplies a trusted shard inventory and iterator-page boundaries.

    A new capture session starts at a pre-baseline position. Only batches read
    from that iterator (or resumed immediately after the durable cursor) can
    advance the capture head. Sequence numbers are ordered but not contiguous.
    """

    def __init__(self, connection):
        self.connection = connection

    def _transaction(self):
        if self.connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("The journal needs an idle connection to commit independently")
        return self.connection.transaction()

    def _lock(self):
        self.connection.execute("LOCK dapier_v1.stream_shards IN SHARE ROW EXCLUSIVE MODE")

    def register(self, inventory):
        """Install an authoritative inventory mapping (source, shard) to parent IDs."""
        with self._transaction():
            self._lock()
            known = self._shards()
            if set(known) - set(inventory):
                raise JournalGap("Shard disappeared from inventory")
            lineage = {key: tuple(sorted(parents)) for key, parents in inventory.items()}
            self._ordered(lineage)
            additions = []
            for (source, shard), parents in lineage.items():
                if source not in KEYS or not shard:
                    raise ValueError("Invalid source or shard")
                previous = known.get((source, shard))
                if previous is not None and tuple(previous[0]) != parents:
                    raise JournalGap("Shard lineage changed")
                if previous is None:
                    additions.append({"source": source, "shard": shard, "parents": parents})
            if additions:
                self.connection.execute(
                    """
                    INSERT INTO dapier_v1.stream_shards (source, shard, parents)
                    SELECT source, shard, parents FROM jsonb_to_recordset(%s)
                        AS entry(source text, shard text, parents text[])
                    """,
                    (Jsonb(additions),),
                )

    def mark_trimmed(self, source, shard):
        """Persist a TrimmedDataAccessException or equivalent loss of the iterator."""
        with self._transaction():
            self._lock()
            result = self.connection.execute(
                "UPDATE dapier_v1.stream_shards SET trimmed = true WHERE source = %s AND shard = %s",
                (source, shard),
            )
            if result.rowcount != 1:
                raise JournalGap("Unknown shard")

    def capture(self, source, shard, *, after, records, closed=False):
        """Store one verified iterator page and its checkpoint atomically."""
        parsed = [parse_record(source, record) for record in records]
        sequences = [row[0] for row in parsed]
        if sequences != sorted(set(sequences)) or (
            sequences and after is not None and sequences[0] <= after
        ):
            raise JournalGap("An iterator page is out of order")

        with self._transaction():
            self._lock()
            state = self.connection.execute(
                """
                SELECT captured_through, closed, trimmed FROM dapier_v1.stream_shards
                WHERE source = %s AND shard = %s
                """,
                (source, shard),
            ).fetchone()
            if state is None or state[2]:
                raise JournalGap("Unknown or trimmed shard")
            head, sealed, _ = state
            if after != head or sealed:
                if (
                    (sealed or not closed) and sequences and head is not None
                    and sequences[-1] <= head and (not closed or sequences[-1] == head)
                ):
                    stored = self.connection.execute(
                        """
                        SELECT sequence_number, event_name, keys::text, new_image::text,
                               old_image::text, ttl_removal
                        FROM dapier_v1.stream_records WHERE source = %s AND shard = %s
                            AND sequence_number <= %s AND (%s::numeric IS NULL OR sequence_number > %s)
                        ORDER BY sequence_number
                        """,
                        (source, shard, sequences[-1], after, after),
                    ).fetchall()
                    if stored == parsed:
                        return 0
                if sealed and closed and after == head and not parsed:
                    return 0
                raise JournalGap("Iterator page does not continue the captured head")

            if parsed:
                with self.connection.cursor().copy(
                    """
                    COPY dapier_v1.stream_records
                        (source, shard, sequence_number, event_name, keys, new_image, old_image, ttl_removal)
                    FROM STDIN
                    """
                ) as copy:
                    for row in parsed:
                        copy.write_row((source, shard, *row))
            self.connection.execute(
                """
                UPDATE dapier_v1.stream_shards SET captured_through = %s, closed = %s
                WHERE source = %s AND shard = %s
                """,
                (sequences[-1] if sequences else head, closed, source, shard),
            )
        return len(parsed)

    def apply(self, watermark, *, batch_size=1000):
        """Apply up to a batch per shard and return the committed record count."""
        if batch_size < 1:
            raise ValueError("Expected a positive replay batch size")
        with self._transaction():
            self._lock()
            state = self._shards()
            if set(watermark) != set(state) or not state:
                raise JournalGap("Fence watermark does not cover the shard inventory")
            order = self._ordered({key: row[0] for key, row in state.items()})
            if any(row[4] for row in state.values()):
                raise JournalGap("A shard iterator was trimmed")

            targets = []
            for key, target in watermark.items():
                parents, captured, applied, _, _ = state[key]
                if applied is not None and (target is None or target < applied):
                    raise JournalGap("Watermark precedes the applied checkpoint")
                if target is None:
                    continue
                if captured is None or target > captured:
                    raise JournalGap("Watermark exceeds the captured history")
                for parent in parents:
                    parent_key = (key[0], parent)
                    if not state[parent_key][3] or watermark[parent_key] != state[parent_key][1]:
                        raise JournalGap("Child watermark needs a complete parent shard")
                targets.append({"source": key[0], "shard": key[1], "sequence_number": target})

            matched = self.connection.execute(
                """
                SELECT count(*) FROM jsonb_to_recordset(%s)
                    AS fence(source text, shard text, sequence_number numeric)
                JOIN dapier_v1.stream_records USING (source, shard, sequence_number)
                """,
                (Jsonb(targets),),
            ).fetchone()[0]
            if matched != len(targets):
                raise JournalGap("Watermark record is absent")

            suppress_reverse(self.connection)
            checkpoints = {key: row[2] for key, row in state.items()}
            total = 0
            for key in order:
                limit = watermark[key]
                checkpoint = checkpoints[key]
                if checkpoint == limit or any(
                    checkpoints[key[0], parent] != watermark[key[0], parent]
                    for parent in state[key][0]
                ):
                    continue
                records = self.connection.execute(
                    """
                    SELECT sequence_number, keys, new_image FROM dapier_v1.stream_records
                    WHERE source = %s AND shard = %s AND sequence_number <= %s
                        AND (%s::numeric IS NULL OR sequence_number > %s)
                    ORDER BY sequence_number LIMIT %s
                    """,
                    (*key, limit, checkpoint, checkpoint, batch_size),
                ).fetchall()
                if not records:
                    raise JournalGap("No records before a pending watermark")
                self._apply_batch(key[0], records)
                checkpoints[key] = records[-1][0]
                self.connection.execute(
                    """
                    UPDATE dapier_v1.stream_shards SET applied_through = %s
                    WHERE source = %s AND shard = %s
                    """,
                    (checkpoints[key], *key),
                )
                total += len(records)
        return total

    def _shards(self):
        return {
            (source, shard): (parents, captured, applied, closed, trimmed)
            for source, shard, parents, captured, applied, closed, trimmed in self.connection.execute(
                """
                SELECT source, shard, parents, captured_through, applied_through, closed, trimmed
                FROM dapier_v1.stream_shards ORDER BY source, shard
                """
            )
        }

    @staticmethod
    def _ordered(lineage):
        ordered = []
        complete = set()
        visiting = set()

        def visit(key):
            if key in complete:
                return
            if key in visiting or key not in lineage:
                raise JournalGap("Missing or cyclic parent shard")
            visiting.add(key)
            for parent in lineage[key]:
                visit((key[0], parent))
            visiting.remove(key)
            complete.add(key)
            ordered.append(key)

        for key in lineage:
            visit(key)
        return ordered

    def _apply_batch(self, source, records):
        # The last full image in sequence order supersedes earlier images for
        # this key within this transaction, including a delete then recreate.
        images = {key_columns(source, keys): image for _, keys, image in records}
        deletes, upserts = [], []
        for (pk, sk), image in images.items():
            entry = {"pk": pk, "sk": sk}
            if image is None:
                deletes.append(entry)
            else:
                entry["item"], entry["escaped"] = stored_image(image)
                upserts.append(entry)
        if deletes:
            self.connection.execute(
                """
                DELETE FROM dapier_v1.items AS item
                USING jsonb_to_recordset(%s) AS delta(pk text, sk text)
                WHERE item.source = %s AND (item.pk, item.sk) = (delta.pk, delta.sk)
                """,
                (Jsonb(deletes), source),
            )
        if upserts:
            self.connection.execute(
                """
                INSERT INTO dapier_v1.items (source, pk, sk, item, nul_escaped)
                SELECT %s, pk, sk, item, escaped FROM jsonb_to_recordset(%s)
                    AS delta(pk text, sk text, item jsonb, escaped boolean)
                ON CONFLICT (source, pk, sk) DO UPDATE
                SET item = excluded.item, nul_escaped = excluded.nul_escaped
                """,
                (source, Jsonb(upserts)),
            )


def reverse_requests(connection, tables, *, after=0, limit=1000, image=None):
    """Plan a page of requests. Check expected_previous under the rollback fence.

    `image(source, item)` converts a stored row to its DynamoDB form in memory.
    """
    if limit < 1:
        raise ValueError("Expected a positive export limit")
    rows = connection.execute(
        """
        SELECT position, source, old_image, old_escaped, new_image, new_escaped
        FROM dapier_v1.reverse_journal WHERE position > %s ORDER BY position LIMIT %s
        """,
        (after, limit),
    ).fetchall()
    for position, source, old, old_escaped, new, new_escaped in rows:
        old = strings(old, decode) if old_escaped else old
        new = strings(new, decode) if new_escaped else new
        if image is not None:
            old, new = (row if row is None else image(source, row) for row in (old, new))
        key = {name: (new if new is not None else old)[name] for name in KEYS[source] if name}
        request = {"TableName": tables[source]}
        if old is None:
            request["ConditionExpression"] = "attribute_not_exists(#pk)"
            request["ExpressionAttributeNames"] = {"#pk": KEYS[source][0]}
        else:
            names, values, conditions = {}, {}, []
            for index, name in enumerate(sorted(set(old) | set(new or {}))):
                alias, value = f"#a{index}", f":a{index}"
                names[alias] = name
                if name in old:
                    values[value] = old[name]
                    conditions.append(f"{alias} = {value}")
                else:
                    conditions.append(f"attribute_not_exists({alias})")
            expression = " AND ".join(conditions)
            if len(expression.encode()) > 4096 or len(conditions) - 1 > 300:
                raise ValueError("Previous image exceeds the DynamoDB condition expression limit")
            request.update(
                ConditionExpression=expression, ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )

        if new is None:
            operation = "DeleteItem"
            request["Key"] = key
        else:
            operation = "PutItem"
            request["Item"] = new
        yield {
            "position": position, "source": source, "operation": operation, "request": request,
            "key": key, "expected_previous": old,
        }
