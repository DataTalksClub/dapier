-- Row access for the worker, copied from WorkerFunction's IAM policies in
-- template.yaml. Without it every process with a database login could read
-- API tokens and replace operator credentials, which IAM prevents today.
-- The deployment creates the role and passes its name:
--   SET dapier.worker_role = 'dapier_worker';
-- The table owner and superusers bypass these policies: no service may log in
-- as the owner. Run it after schema.sql, queue.sql and service.sql.
BEGIN;

ALTER TABLE dapier_v1.items ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    worker text := current_setting('dapier.worker_role');
    readable text[] := ARRAY['CredentialsTable', 'ConnectionsTable', 'HookTriggersTable',
        'PollTriggersTable', 'PublishedWorkflowsTable', 'EmailFromTable'];
    writable text[] := ARRAY['ExecutionsTable', 'TriggerInboxTable', 'CursorsTable', 'StorageTable',
        'DigestsTable', 'TaskUsageTable', 'PaidApiUsageTable', 'ScheduleTriggersTable'];
    -- Provider tokens expire during unattended runs, so refreshes are allowed.
    refresh text := $p$(source = 'CredentialsTable' AND starts_with(pk, 'oauth#'))$p$;
    name text;
BEGIN
    FOREACH name IN ARRAY ARRAY['worker_read', 'worker_insert', 'worker_update', 'worker_delete'] LOOP
        EXECUTE format('DROP POLICY IF EXISTS %I ON dapier_v1.items', name);
    END LOOP;
    EXECUTE format('CREATE POLICY worker_read ON dapier_v1.items FOR SELECT TO %I USING (source = ANY(%L))',
                   worker, readable || writable);
    EXECUTE format('CREATE POLICY worker_insert ON dapier_v1.items FOR INSERT TO %I
                    WITH CHECK (source = ANY(%L) OR %s)', worker, writable, refresh);
    EXECUTE format('CREATE POLICY worker_update ON dapier_v1.items FOR UPDATE TO %I
                    USING (source = ANY(%L) OR %s)', worker, writable, refresh);
    EXECUTE format('CREATE POLICY worker_delete ON dapier_v1.items FOR DELETE TO %I USING (source = ANY(%L))',
                   worker, array_remove(writable, 'PaidApiUsageTable'));
    -- No grant on the partitions: policies do not apply to direct partition access.
    EXECUTE format('GRANT USAGE ON SCHEMA dapier_v1 TO %I', worker);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON dapier_v1.items, dapier_v1.queue_messages,
                    dapier_v1.queue_receipts TO %I', worker);
    EXECUTE format('GRANT SELECT ON dapier_v1.queue_config, dapier_v1.schedule_occurrences TO %I', worker);
END;
$$;

COMMIT;
