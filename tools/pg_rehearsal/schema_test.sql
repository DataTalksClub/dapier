BEGIN;

DO $$
DECLARE
    spec record;
    key_value text := '__track5_schema_test__';
    stored_item jsonb;
BEGIN
    IF (SELECT count(*) FROM pg_inherits
        WHERE inhparent = 'dapier_v1.items'::regclass) <> 19 THEN
        RAISE EXCEPTION 'expected 19 source partitions';
    END IF;
    FOR spec IN SELECT * FROM (VALUES
        ('ExecutionsTable', 'execution_id', NULL, 'expires_at'),
        ('TriggerInboxTable', 'inbox_id', NULL, 'expires_at'),
        ('CursorsTable', 'cursor_id', NULL, 'expires_at'),
        ('AuditTable', 'audit_id', NULL, 'expires_at'),
        ('HostTasksTable', 'task_id', NULL, 'expires_at'),
        ('GrantsTable', 'connection_id', 'grantee', 'expires_at'),
        ('StorageTable', 'scope', 'key', 'expires'),
        ('DeviceSessionsTable', 'pk', NULL, 'ttl'),
        ('DigestsTable', 'scope', 'key', NULL),
        ('TaskUsageTable', 'month', 'workflow_id', NULL),
        ('PaidApiUsageTable', 'month', 'request_key', NULL),
        ('ConnectionsTable', 'connection_id', NULL, NULL),
        ('CredentialsTable', 'credential_id', NULL, NULL),
        ('EmailFromTable', 'id', NULL, NULL),
        ('HookTriggersTable', 'hook_id', NULL, NULL),
        ('ScheduleTriggersTable', 'schedule_id', NULL, NULL),
        ('PollTriggersTable', 'poll_id', NULL, NULL),
        ('PublishedWorkflowsTable', 'workflow_id', NULL, NULL),
        ('ApiTokensTable', 'token_hash', NULL, NULL)
    ) AS sources(source, pk_attr, sk_attr, ttl_attr)
    LOOP
        stored_item := jsonb_build_object(spec.pk_attr, jsonb_build_object('S', key_value));
        IF spec.sk_attr IS NOT NULL THEN
            stored_item := stored_item || jsonb_build_object(spec.sk_attr, '{"S":"test"}'::jsonb);
        END IF;
        IF spec.ttl_attr IS NOT NULL THEN
            stored_item := stored_item || jsonb_build_object(spec.ttl_attr, '{"N":"123.45"}'::jsonb);
        END IF;
        INSERT INTO dapier_v1.items(source, pk, sk, item)
        VALUES (spec.source, key_value, CASE WHEN spec.sk_attr IS NULL THEN '' ELSE 'test' END, stored_item);
        IF NOT EXISTS (
            SELECT FROM dapier_v1.items WHERE source = spec.source AND pk = key_value
                AND ttl_epoch IS NOT DISTINCT FROM CASE WHEN spec.ttl_attr IS NOT NULL THEN 123.45 END
        ) THEN
            RAISE EXCEPTION 'incorrect TTL projection';
        END IF;
        BEGIN
            INSERT INTO dapier_v1.items(source, pk, sk, item)
            VALUES (spec.source, key_value || '_wrong',
                CASE WHEN spec.sk_attr IS NULL THEN '' ELSE 'test' END, stored_item);
            RAISE EXCEPTION 'mismatched hash key accepted';
        EXCEPTION WHEN check_violation THEN NULL;
        END;
        BEGIN
            INSERT INTO dapier_v1.items(source, pk, sk, item)
            VALUES (spec.source, key_value, 'wrong', stored_item);
            RAISE EXCEPTION 'mismatched sort key accepted';
        EXCEPTION WHEN check_violation THEN NULL;
        END;
        BEGIN
            INSERT INTO dapier_v1.items(source, pk, sk, item)
            VALUES (spec.source, key_value || '_missing',
                CASE WHEN spec.sk_attr IS NULL THEN '' ELSE 'test' END, stored_item - spec.pk_attr);
            RAISE EXCEPTION 'absent key accepted';
        EXCEPTION WHEN check_violation THEN NULL;
        END;
    END LOOP;

    INSERT INTO dapier_v1.items(source, pk, item, nul_escaped) VALUES
        ('ExecutionsTable', U&'\E0000', jsonb_build_object('execution_id',
            jsonb_build_object('S', U&'\E0000')), true),
        ('ExecutionsTable', U&'\E000E0', jsonb_build_object('execution_id',
            jsonb_build_object('S', U&'\E0000')), false);

    IF NOT EXISTS (SELECT FROM dapier_v1.executions WHERE execution_id = key_value AND ttl_epoch = 123.45)
        OR NOT EXISTS (SELECT FROM dapier_v1.trigger_inbox WHERE inbox_id = key_value AND ttl_epoch = 123.45)
        OR NOT EXISTS (SELECT FROM dapier_v1.cursors WHERE cursor_id = key_value AND ttl_epoch = 123.45)
        OR NOT EXISTS (SELECT FROM dapier_v1.published_workflows WHERE workflow_id = key_value)
        OR NOT EXISTS (SELECT FROM dapier_v1.poll_triggers WHERE poll_id = key_value)
        OR NOT EXISTS (SELECT FROM dapier_v1.schedule_triggers WHERE schedule_id = key_value) THEN
        RAISE EXCEPTION 'expected synthetic keys in typed views';
    END IF;

    IF EXISTS (
        SELECT FROM information_schema.columns
        WHERE table_schema = 'dapier_v1' AND table_name = 'api_tokens'
            AND column_name IN ('token_hash', 'token_prefix', 'token', 'item', 'pk')
    ) THEN
        RAISE EXCEPTION 'API token projection exposes token material';
    END IF;

    IF (SELECT count(*) FROM pg_indexes WHERE schemaname = 'dapier_v1'
        AND indexname IN ('executions_by_run_idx', 'executions_by_workflow_idx',
            'inbox_by_connector_idx', 'host_tasks_by_status_idx', 'audit_by_time_idx',
            'executionstable_ttl_idx', 'triggerinboxtable_ttl_idx', 'cursorstable_ttl_idx',
            'audittable_ttl_idx', 'hosttaskstable_ttl_idx', 'grantstable_ttl_idx',
            'storagetable_ttl_idx', 'devicesessionstable_ttl_idx')) <> 13 THEN
        RAISE EXCEPTION 'expected 13 secondary indexes';
    END IF;
END
$$;

ROLLBACK;
