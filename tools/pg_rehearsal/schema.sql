BEGIN;
CREATE SCHEMA IF NOT EXISTS dapier_v1;

CREATE TABLE IF NOT EXISTS dapier_v1.items (
    source text COLLATE "C" NOT NULL,
    pk text COLLATE "C" NOT NULL,
    sk text COLLATE "C" NOT NULL DEFAULT '',
    item jsonb NOT NULL CHECK (jsonb_typeof(item) = 'object'),
    nul_escaped boolean NOT NULL DEFAULT false,
    ttl_epoch numeric GENERATED ALWAYS AS (
        (CASE source
            WHEN 'ExecutionsTable' THEN item #>> '{expires_at,N}'
            WHEN 'TriggerInboxTable' THEN item #>> '{expires_at,N}'
            WHEN 'CursorsTable' THEN item #>> '{expires_at,N}'
            WHEN 'AuditTable' THEN item #>> '{expires_at,N}'
            WHEN 'HostTasksTable' THEN item #>> '{expires_at,N}'
            WHEN 'GrantsTable' THEN item #>> '{expires_at,N}'
            WHEN 'StorageTable' THEN item #>> '{expires,N}'
            WHEN 'DeviceSessionsTable' THEN item #>> '{ttl,N}'
        END)::numeric
    ) STORED,
    PRIMARY KEY (source, pk, sk)
) PARTITION BY LIST (source);

-- Keys reserve the escape marker even in unescaped items, so a literal
-- marker followed by 0 never collides with an encoded NUL key.
CREATE OR REPLACE FUNCTION dapier_v1.item_key(item jsonb, attr text, escaped boolean)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT CASE WHEN jsonb_typeof(item -> attr -> 'S') = 'string' THEN
        CASE WHEN escaped THEN item -> attr ->> 'S'
             ELSE replace(item -> attr ->> 'S', U&'\E000', U&'\E000E') END
    END
$$;

DO $$
DECLARE
    spec record;
    partition_name text;
    sort_check text;
BEGIN
    FOR spec IN SELECT * FROM (VALUES
        ('ExecutionsTable', 'execution_id', NULL),
        ('TriggerInboxTable', 'inbox_id', NULL),
        ('CursorsTable', 'cursor_id', NULL),
        ('AuditTable', 'audit_id', NULL),
        ('HostTasksTable', 'task_id', NULL),
        ('GrantsTable', 'connection_id', 'grantee'),
        ('StorageTable', 'scope', 'key'),
        ('DeviceSessionsTable', 'pk', NULL),
        ('DigestsTable', 'scope', 'key'),
        ('TaskUsageTable', 'month', 'workflow_id'),
        ('PaidApiUsageTable', 'month', 'request_key'),
        ('ConnectionsTable', 'connection_id', NULL),
        ('CredentialsTable', 'credential_id', NULL),
        ('EmailFromTable', 'id', NULL),
        ('HookTriggersTable', 'hook_id', NULL),
        ('ScheduleTriggersTable', 'schedule_id', NULL),
        ('PollTriggersTable', 'poll_id', NULL),
        ('PublishedWorkflowsTable', 'workflow_id', NULL),
        ('ApiTokensTable', 'token_hash', NULL)
    ) AS keys(source, pk_attr, sk_attr)
    LOOP
        partition_name := lower(spec.source);
        sort_check := CASE WHEN spec.sk_attr IS NULL THEN 'sk = '''''
            ELSE format('sk <> '''' AND sk = dapier_v1.item_key(item, %L, nul_escaped)', spec.sk_attr)
        END;
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS dapier_v1.%I PARTITION OF dapier_v1.items
             (CONSTRAINT item_keys CHECK (
                 (pk <> '''' AND pk = dapier_v1.item_key(item, %L, nul_escaped) AND %s) IS TRUE
             )) FOR VALUES IN (%L)',
            partition_name, spec.pk_attr, sort_check, spec.source
        );
    END LOOP;
END
$$;

CREATE OR REPLACE PROCEDURE dapier_v1.snapshot_indexes(build boolean)
LANGUAGE plpgsql AS $$
DECLARE
    spec record;
BEGIN
    -- The same expressions as src/dapier/postgres/table.py filters and sorts by.
    -- Otherwise PostgreSQL reads and sorts every run of a workflow for one page.
    FOR spec IN SELECT name, partition_name, (
        SELECT format('(%s)', string_agg(
            format('(dapier_v1.item_key(item, %L, nul_escaped) COLLATE "C")', attr), ', ' ORDER BY position))
        FROM unnest(attrs) WITH ORDINALITY AS key(attr, position)
    ) AS keys, (
        SELECT string_agg(format('dapier_v1.item_key(item, %L, nul_escaped) IS NOT NULL', attr), ' AND ')
        FROM unnest(attrs) AS attr
    ) AS predicate FROM (VALUES
        ('executions_by_run_idx', 'executionstable', ARRAY['run_id']),
        ('executions_by_workflow_idx', 'executionstable', ARRAY['workflow_id', 'started_at']),
        ('inbox_by_connector_idx', 'triggerinboxtable', ARRAY['connector', 'received_at']),
        ('host_tasks_by_status_idx', 'hosttaskstable', ARRAY['status']),
        ('audit_by_time_idx', 'audittable', ARRAY['timestamp'])
    ) AS indexes(name, partition_name, attrs)
    UNION ALL
    SELECT partition_name || '_ttl_idx', partition_name, '(ttl_epoch)', 'ttl_epoch IS NOT NULL'
    FROM unnest(ARRAY['executionstable', 'triggerinboxtable', 'cursorstable',
        'audittable', 'hosttaskstable', 'grantstable', 'storagetable', 'devicesessionstable'])
        AS partitions(partition_name)
    LOOP
        IF build THEN
            EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON dapier_v1.%I %s WHERE %s',
                spec.name, spec.partition_name, spec.keys, spec.predicate);
        ELSE
            EXECUTE format('DROP INDEX IF EXISTS dapier_v1.%I', spec.name);
        END IF;
    END LOOP;
END
$$;

CALL dapier_v1.snapshot_indexes(true);

CREATE OR REPLACE VIEW dapier_v1.executions AS
SELECT pk AS execution_id, (item #>> '{run_id,S}') COLLATE "C" AS run_id,
    (item #>> '{workflow_id,S}') COLLATE "C" AS workflow_id,
    item #>> '{action_id,S}' AS action_id, item #>> '{connector,S}' AS connector,
    item #>> '{status,S}' AS status, (item #>> '{started_at,S}') COLLATE "C" AS started_at,
    item #>> '{finished_at,S}' AS finished_at,
    (item #>> '{lease_until,N}')::numeric AS lease_until, ttl_epoch
FROM dapier_v1.executionstable;

CREATE OR REPLACE VIEW dapier_v1.trigger_inbox AS
SELECT pk AS inbox_id, (item #>> '{connector,S}') COLLATE "C" AS connector,
    item #>> '{event,S}' AS event, item #>> '{status,S}' AS status,
    (item #>> '{received_at,S}') COLLATE "C" AS received_at,
    item #>> '{processed_at,S}' AS processed_at, ttl_epoch
FROM dapier_v1.triggerinboxtable;

CREATE OR REPLACE VIEW dapier_v1.cursors AS
SELECT pk AS cursor_id, item #>> '{cursor,S}' AS cursor,
    item #>> '{updated_at,S}' AS updated_at, ttl_epoch
FROM dapier_v1.cursorstable;

CREATE OR REPLACE VIEW dapier_v1.published_workflows AS
SELECT pk AS workflow_id, item #>> '{version_of,S}' AS version_of,
    (item #>> '{revision,N}')::numeric AS revision, (item #>> '{enabled,BOOL}')::boolean AS enabled,
    item #>> '{created_at,S}' AS created_at, item #>> '{updated_at,S}' AS updated_at
FROM dapier_v1.publishedworkflowstable;

CREATE OR REPLACE VIEW dapier_v1.api_tokens AS
SELECT item #>> '{token_id,S}' AS token_id, item #>> '{agent,S}' AS agent,
    item #>> '{subject,S}' AS subject, item #>> '{created_at,S}' AS created_at,
    item #>> '{last_used_at,S}' AS last_used_at, item #>> '{revoked_at,S}' AS revoked_at
FROM dapier_v1.apitokenstable;

CREATE OR REPLACE VIEW dapier_v1.poll_triggers AS
SELECT pk AS poll_id, item #>> '{expression,S}' AS expression,
    (item #>> '{enabled,BOOL}')::boolean AS enabled,
    item #>> '{source,S}' AS source, item #>> '{cursor_mode,S}' AS cursor_mode,
    (item #>> '{max_items,N}')::numeric AS max_items
FROM dapier_v1.polltriggerstable;

CREATE OR REPLACE VIEW dapier_v1.schedule_triggers AS
SELECT pk AS schedule_id, item #>> '{expression,S}' AS expression,
    (item #>> '{enabled,BOOL}')::boolean AS enabled,
    item #>> '{created_at,S}' AS created_at, item #>> '{updated_at,S}' AS updated_at
FROM dapier_v1.scheduletriggerstable;

COMMIT;
