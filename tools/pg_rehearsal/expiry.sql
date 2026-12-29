-- What DynamoDB's time to live does today: delete rows some time after they expire.
-- Reads do not filter expired rows, the same as before. Run it after schema.sql and
-- journal.sql, and grant it to the role of src.dapier.postgres.expire only.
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

REVOKE ALL ON FUNCTION dapier_v1.delete_expired(integer) FROM PUBLIC;

COMMIT;
