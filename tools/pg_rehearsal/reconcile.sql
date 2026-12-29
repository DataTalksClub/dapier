BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

WITH sources(source) AS (VALUES
    ('ExecutionsTable'), ('TriggerInboxTable'), ('CursorsTable'), ('AuditTable'),
    ('HostTasksTable'), ('GrantsTable'), ('StorageTable'), ('DeviceSessionsTable'),
    ('DigestsTable'), ('TaskUsageTable'), ('PaidApiUsageTable'), ('ConnectionsTable'),
    ('CredentialsTable'), ('EmailFromTable'), ('HookTriggersTable'),
    ('ScheduleTriggersTable'), ('PollTriggersTable'), ('PublishedWorkflowsTable'),
    ('ApiTokensTable')
), totals AS (
    SELECT source, count(*) AS rows,
        count(*) FILTER (WHERE ttl_epoch <= extract(epoch FROM transaction_timestamp())) AS expired,
        count(*) FILTER (WHERE nul_escaped) AS nul_escaped_items,
        count(*) FILTER (WHERE strpos(pk, U&'\E0000') > 0 OR strpos(sk, U&'\E0000') > 0)
            AS nul_escaped_keys,
        count(*) FILTER (WHERE strpos(pk, U&'\E000') > 0 OR strpos(sk, U&'\E000') > 0)
            AS any_escaped_keys
    FROM dapier_v1.items GROUP BY source
)
SELECT s.source, coalesce(t.rows, 0) AS rows, coalesce(t.expired, 0) AS expired_but_present,
    coalesce(t.nul_escaped_items, 0) AS nul_escaped_items,
    coalesce(t.nul_escaped_keys, 0) AS nul_escaped_keys,
    coalesce(t.any_escaped_keys, 0) AS any_escaped_keys
FROM sources AS s LEFT JOIN totals AS t USING (source) ORDER BY s.source;

SELECT CASE
    WHEN status IS NULL THEN '(missing)'
    WHEN status IN ('processing', 'completed', 'filtered', 'failed', 'delayed',
        'cancelled', 'reused', 'skipped') THEN status
    ELSE 'other-sha256:' || encode(sha256(convert_to(status, 'UTF8')), 'hex')
END AS execution_status, count(*)
FROM dapier_v1.executions GROUP BY 1 ORDER BY 1;

SELECT count(*) AS live_execution_leases FROM dapier_v1.executions
WHERE status NOT IN ('completed', 'filtered')
    AND lease_until >= floor(extract(epoch FROM transaction_timestamp()));

-- Synthetic parameters avoid returning or revealing any production keys.
EXPLAIN (COSTS OFF)
SELECT count(*) FROM dapier_v1.executions WHERE run_id = '__rehearsal__';

EXPLAIN (COSTS OFF)
SELECT count(*) FROM (
    SELECT started_at FROM dapier_v1.executions
    WHERE workflow_id = '__rehearsal__' AND started_at <= '9999-12-31'
    ORDER BY started_at DESC LIMIT 50
) AS recent;

EXPLAIN (COSTS OFF)
SELECT count(*) FROM (
    SELECT received_at FROM dapier_v1.trigger_inbox
    WHERE connector = '__rehearsal__' AND received_at <= '9999-12-31'
    ORDER BY received_at DESC LIMIT 50
) AS recent;

COMMIT;
