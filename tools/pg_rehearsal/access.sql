-- Row and queue access per service, copied from the IAM policies in template.yaml.
-- Without it every process with a database login could read API tokens and replace
-- operator credentials, which IAM prevents today. The deployment creates the roles and
-- passes their names. A service that is not named is left as it is:
--   SET dapier.worker_role = 'dapier_worker';      also api, dropbox, jobs, scheduler, bridge
-- The table owner and superusers bypass these policies: no service may log in
-- as the owner. Run it after schema.sql, queue.sql, service.sql, expiry.sql
-- and alarms.sql. The alarm service uses the role of the clock jobs.
BEGIN;

ALTER TABLE dapier_v1.items ENABLE ROW LEVEL SECURITY;
ALTER TABLE dapier_v1.queue_messages ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    -- write: read, insert, update and delete. keep: written but not deleted.
    -- limited: insert and update of rows whose key has one of these prefixes, and
    -- with limited_delete also their delete.
    services jsonb := $j${
        "worker": {
            "read": ["CredentialsTable", "ConnectionsTable", "HookTriggersTable", "PollTriggersTable",
                     "PublishedWorkflowsTable", "EmailFromTable"],
            "write": ["ExecutionsTable", "TriggerInboxTable", "CursorsTable", "StorageTable", "DigestsTable",
                      "TaskUsageTable", "ScheduleTriggersTable"],
            "keep": ["PaidApiUsageTable"],
            "limited": {"CredentialsTable": ["oauth#"]},
            "consume": "EventQueue", "send": ["EventQueue", "RenderQueue"]},
        "api": {
            "read": ["CursorsTable", "TaskUsageTable"],
            "write": ["ConnectionsTable", "ExecutionsTable", "GrantsTable", "AuditTable", "EmailFromTable",
                      "HookTriggersTable", "ApiTokensTable", "DeviceSessionsTable", "ScheduleTriggersTable",
                      "PollTriggersTable", "PublishedWorkflowsTable", "StorageTable", "DigestsTable",
                      "TriggerInboxTable"],
            "keep": ["PaidApiUsageTable", "CredentialsTable"],
            "limited": {"CursorsTable": ["poll#", "seen#poll#", "seen#hook#"], "CredentialsTable": ["oauth#"]}, "limited_delete": true,
            "send": ["EventQueue", "DropboxQueue", "RenderQueue"]},
        "dropbox": {
            "read": [], "write": ["ConnectionsTable", "CursorsTable"], "keep": ["CredentialsTable"],
            "consume": "DropboxQueue", "send": ["EventQueue"]},
        "jobs": {
            "read": ["ExecutionsTable", "ConnectionsTable", "CredentialsTable", "HookTriggersTable",
                     "TriggerInboxTable", "PublishedWorkflowsTable", "ScheduleTriggersTable", "PollTriggersTable"],
            "write": ["CursorsTable"], "keep": []},
        "scheduler": {"origin": "tick:"},
        "bridge": {"origin": "sqs:"}
    }$j$;
    service text;
    rules jsonb;
    role text;
    name text;
    readable text[];
    writable text[];
    kept text[];
    prefixes text;
BEGIN
    FOR service, rules IN SELECT * FROM jsonb_each(services) LOOP
        role := current_setting('dapier.' || service || '_role', true);
        CONTINUE WHEN coalesce(role, '') = '';
        FOR name IN SELECT policyname FROM pg_policies WHERE schemaname = 'dapier_v1'
                AND starts_with(policyname, service || '_') AND tablename = 'items' LOOP
            EXECUTE format('DROP POLICY %I ON dapier_v1.items', name);
        END LOOP;
        FOR name IN SELECT policyname FROM pg_policies WHERE schemaname = 'dapier_v1'
                AND starts_with(policyname, service || '_') AND tablename = 'queue_messages' LOOP
            EXECUTE format('DROP POLICY %I ON dapier_v1.queue_messages', name);
        END LOOP;
        EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA dapier_v1 FROM %I', role);
        EXECUTE format('GRANT USAGE ON SCHEMA dapier_v1 TO %I', role);
        -- A database may withhold new functions from PUBLIC, and production does. These run with
        -- the rights of the caller, so the tables above still decide what a service can do.
        FOR name IN SELECT oid::regprocedure::text FROM pg_proc WHERE pronamespace = 'dapier_v1'::regnamespace
                AND prokind = 'f' AND NOT prosecdef AND proname <> 'authorize_scheduler_tick' LOOP
            EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO %I', name, role);
        END LOOP;


        IF rules ? 'write' THEN
            readable := ARRAY(SELECT jsonb_array_elements_text(rules -> 'read'));
            writable := ARRAY(SELECT jsonb_array_elements_text(rules -> 'write'));
            kept := ARRAY(SELECT jsonb_array_elements_text(rules -> 'keep'));
            SELECT coalesce(string_agg(format('(source = %L AND starts_with(pk, %L))', key, prefix), ' OR '), 'false')
            INTO prefixes FROM jsonb_each(rules -> 'limited'), jsonb_array_elements_text(value) AS prefix;
            EXECUTE format('CREATE POLICY %I ON dapier_v1.items FOR SELECT TO %I USING (source = ANY(%L))',
                           service || '_read', role, readable || writable || kept);
            EXECUTE format('CREATE POLICY %I ON dapier_v1.items FOR INSERT TO %I WITH CHECK (source = ANY(%L) OR %s)',
                           service || '_insert', role, writable || kept, prefixes);
            EXECUTE format('CREATE POLICY %I ON dapier_v1.items FOR UPDATE TO %I USING (source = ANY(%L) OR %s)',
                           service || '_update', role, writable || kept, prefixes);
            EXECUTE format('CREATE POLICY %I ON dapier_v1.items FOR DELETE TO %I USING (source = ANY(%L) OR %s)',
                           service || '_delete', role, writable,
                           CASE WHEN rules ? 'limited_delete' THEN prefixes ELSE 'false' END);
            -- No grant on the partitions: policies do not apply to direct partition access.
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON dapier_v1.items TO %I', role);
        END IF;

        IF rules ? 'consume' THEN
            EXECUTE format('CREATE POLICY %I ON dapier_v1.queue_messages FOR SELECT TO %I USING (queue = %L)',
                           service || '_read', role, rules ->> 'consume');
            EXECUTE format('CREATE POLICY %I ON dapier_v1.queue_messages FOR UPDATE TO %I USING (queue = %L)',
                           service || '_update', role, rules ->> 'consume');
            EXECUTE format('GRANT SELECT, UPDATE ON dapier_v1.queue_messages TO %I', role);
            EXECUTE format('GRANT SELECT ON dapier_v1.queue_config, dapier_v1.schedule_occurrences TO %I', role);
        END IF;
        DELETE FROM dapier_v1.queue_senders AS allowed WHERE allowed.role = current_setting(
            'dapier.' || service || '_role');
        IF rules ? 'send' THEN
            INSERT INTO dapier_v1.queue_senders
            SELECT role, queue, format('dapier-%s:host', service) FROM jsonb_array_elements_text(rules -> 'send') AS queue;
            EXECUTE format('GRANT EXECUTE ON FUNCTION dapier_v1.service_send(text, text, jsonb, integer) TO %I', role);
        END IF;

        -- The bridge and the scheduler add messages of their own origin and read no others.
        IF rules ? 'origin' THEN
            EXECUTE format('CREATE POLICY %I ON dapier_v1.queue_messages FOR SELECT TO %I USING (starts_with(dedupe_key, %L))',
                           service || '_read', role, rules ->> 'origin');
            EXECUTE format('CREATE POLICY %I ON dapier_v1.queue_messages FOR INSERT TO %I WITH CHECK (starts_with(dedupe_key, %L))',
                           service || '_insert', role, rules ->> 'origin');
            EXECUTE format('GRANT SELECT, INSERT ON dapier_v1.queue_messages TO %I', role);
            EXECUTE format('GRANT INSERT ON dapier_v1.queue_receipts TO %I', role);
        END IF;
        IF service IN ('scheduler', 'jobs') THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE ON dapier_v1.schedule_occurrences TO %I', role);
        END IF;
        IF service = 'scheduler' THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION dapier_v1.schedule_rules(),
                            dapier_v1.authorize_scheduler_tick() TO %I', role);
        ELSIF service = 'jobs' THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION dapier_v1.delete_expired(integer),
                            dapier_v1.delete_finished(integer), dapier_v1.alarm_readings(),
                            dapier_v1.delete_old_metrics() TO %I', role);
            EXECUTE format('GRANT SELECT, INSERT, UPDATE ON dapier_v1.alarms, dapier_v1.alarm_check TO %I', role);
        END IF;
        IF service = 'worker' THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION dapier_v1.pause_workflow(text, text) TO %I', role);
        END IF;
        IF service IN ('worker', 'jobs') THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION dapier_v1.record_metric(text, double precision) TO %I', role);
        END IF;
    END LOOP;
END;
$$;

COMMIT;
