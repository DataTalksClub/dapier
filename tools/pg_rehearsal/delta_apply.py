"""Bring a verified baseline to the freeze second from an incremental export.

The delta, its proof against a full export of the same second, and the new
baseline time commit together. A mismatch rolls everything back.
"""

from psycopg import sql

from .import_snapshot import (
    KEYS, canonical, encode, expected_hashes, has_nul, readback, require, strings,
)


def change(source, record):
    """Return one staged row. A record without a new image is a delete."""
    pk_attr, sk_attr = KEYS[source]
    keys = record["Keys"]
    require(keys.keys() == {pk_attr, sk_attr} - {None}, "delta-key-shape")
    pk, sk = keys[pk_attr]["S"], keys[sk_attr]["S"] if sk_attr else ""
    item = record.get("NewImage")
    if item is None:
        # An item created and deleted inside the window can carry keys only.
        return encode(pk), encode(sk), None, False
    require(all(item.get(name) == value for name, value in keys.items()), "delta-key-mismatch")
    escaped = has_nul(item)
    return encode(pk), encode(sk), canonical(strings(item, encode) if escaped else item), escaped


def apply_delta(conn, sources, changes, expected, *, start, end, schema="dapier_v1"):
    """Apply changes(source) and verify against expected(source) -> (count, digests)."""
    items = sql.Identifier(schema, "items")
    baseline = sql.Identifier(schema, "snapshot_baseline")
    report = {}
    with conn.transaction():
        # DynamoDB already holds these rows. Recording them would make a rollback
        # replay the copy itself.
        conn.execute("SET LOCAL dapier.reverse_journal = 'off'")
        conn.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(items))
        current = conn.execute(sql.SQL(
            "SELECT snapshot_time, state FROM {} FOR UPDATE"
        ).format(baseline)).fetchone()
        require(current == (start, "verified"), "delta-baseline-mismatch")
        require(start < end, "delta-window")
        conn.execute("""
            CREATE TEMP TABLE delta (
                source text COLLATE "C", pk text COLLATE "C", sk text COLLATE "C",
                item jsonb, nul_escaped boolean, PRIMARY KEY (source, pk, sk)
            ) ON COMMIT DROP
        """)
        with conn.cursor().copy("COPY delta FROM STDIN") as copy:
            for source in sources:
                for record in changes(source):
                    copy.write_row((source, *change(source, record)))
        conn.execute("ANALYZE delta")
        for source in sources:
            deleted = conn.execute(sql.SQL("""
                DELETE FROM {} t USING delta d WHERE d.source = {source} AND t.source = {source}
                AND (t.pk, t.sk) = (d.pk, d.sk) AND d.item IS NULL
            """).format(items, source=sql.Literal(source))).rowcount
            written = conn.execute(sql.SQL("""
                INSERT INTO {} AS t (source, pk, sk, item, nul_escaped)
                SELECT source, pk, sk, item, nul_escaped FROM delta
                WHERE source = {} AND item IS NOT NULL
                ON CONFLICT (source, pk, sk) DO UPDATE
                SET item = excluded.item, nul_escaped = excluded.nul_escaped
                WHERE (t.item, t.nul_escaped) IS DISTINCT FROM (excluded.item, excluded.nul_escaped)
            """).format(items, sql.Literal(source))).rowcount
            report[source] = written, deleted
        mismatched = []
        for source in sources:
            count, digests = expected(source)
            rows, _, actual, _, _ = readback(
                conn, sql.Identifier(schema, source.lower()), source, paged=True)
            report[source] += (rows,)
            if rows != count or actual != expected_hashes(digests):
                mismatched.append(source)
        require(not mismatched, "delta-mismatch:" + ",".join(mismatched))
        conn.execute(sql.SQL("UPDATE {} SET snapshot_time = %s").format(baseline), (end,))
    return report
