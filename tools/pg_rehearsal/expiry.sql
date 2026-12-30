-- What AWS cleans up by itself today. First DynamoDB's time to live: delete rows some time after they expire.
-- Reads do not filter expired rows, the same as before. Run it after schema.sql,
-- journal.sql and queue.sql, and grant it to the role of src.dapier.postgres.expire only.
BEGIN;

-- Runs as the owner: no service may delete from all of these tables.
CREATE OR REPLACE FUNCTION dapier_v1.delete_expired(batch integer DEFAULT 500)
RETURNS TABLE (source text, deleted bigint)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH due AS (
        SELECT item.source, item.pk, item.sk FROM dapier_v1.items AS item
        WHERE item.source = ANY(ARRAY['ExecutionsTable', 'TriggerInboxTable', 'CursorsTable', 'AuditTable',
                'HostTasksTable', 'GrantsTable', 'StorageTable', 'DeviceSessionsTable'])
            AND item.ttl_epoch <= extract(epoch FROM now())
            -- DynamoDB keeps a row whose expiry is more than five years old.
            AND item.ttl_epoch > extract(epoch FROM now() - interval '5 years')
        LIMIT batch FOR UPDATE SKIP LOCKED
    ), gone AS (
        DELETE FROM dapier_v1.items AS item USING due
        WHERE item.source = due.source AND item.pk = due.pk AND item.sk = due.sk
        RETURNING item.source
    )
    SELECT gone.source, count(*) FROM gone GROUP BY gone.source
$$;

-- Then SQS: a handled message disappears and a dead one is kept for a while. A receipt
-- must outlive SQS's longest retention, 14 days, or a redelivered message runs twice.
CREATE INDEX IF NOT EXISTS queue_finished ON dapier_v1.queue_messages (finished_at)
    WHERE state IN ('done', 'dead');
CREATE INDEX IF NOT EXISTS queue_receipts_age ON dapier_v1.queue_receipts (first_seen_at);

CREATE OR REPLACE FUNCTION dapier_v1.delete_finished(batch integer DEFAULT 500)
RETURNS TABLE (source text, deleted bigint)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH done AS (
        DELETE FROM dapier_v1.queue_messages WHERE id IN (
            SELECT id FROM dapier_v1.queue_messages
            WHERE state IN ('done', 'dead') AND finished_at < now() - interval '1 day'
                AND (state = 'done' OR finished_at < now() - interval '14 days')
            LIMIT batch FOR UPDATE SKIP LOCKED) RETURNING 1
    ), receipts AS (
        DELETE FROM dapier_v1.queue_receipts WHERE (queue, dedupe_key) IN (
            SELECT queue, dedupe_key FROM dapier_v1.queue_receipts
            WHERE first_seen_at < now() - interval '15 days'
            LIMIT batch FOR UPDATE SKIP LOCKED) RETURNING 1
    ), occurrences AS (
        DELETE FROM dapier_v1.schedule_occurrences WHERE (rule, due_at) IN (
            SELECT rule, due_at FROM dapier_v1.schedule_occurrences
            WHERE state <> 'leased' AND finished_at < now() - interval '15 days'
            LIMIT batch FOR UPDATE SKIP LOCKED) RETURNING 1
    )
    SELECT * FROM (SELECT 'queue_messages', count(*) FROM done
        UNION ALL SELECT 'queue_receipts', count(*) FROM receipts
        UNION ALL SELECT 'schedule_occurrences', count(*) FROM occurrences) AS result(name, number)
    WHERE number > 0
$$;

REVOKE ALL ON FUNCTION dapier_v1.delete_expired(integer), dapier_v1.delete_finished(integer) FROM PUBLIC;

COMMIT;
