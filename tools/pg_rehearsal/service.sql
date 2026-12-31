BEGIN;

CREATE OR REPLACE FUNCTION dapier_v1.event_queue_source(key text)
RETURNS text
LANGUAGE sql IMMUTABLE
SET search_path = pg_catalog
AS $$
    SELECT CASE WHEN starts_with(key, 'sqs:') THEN 'bridge'
                WHEN starts_with(key, 'tick:') THEN 'scheduler'
                ELSE 'local' END;
$$;

-- Grant EXECUTE only to the scheduler publisher. This capability is checked
-- by the trigger as the inserting role, including inserts through queue_send.
CREATE OR REPLACE FUNCTION dapier_v1.authorize_scheduler_tick()
RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    NULL;
END;
$$;

REVOKE ALL ON FUNCTION dapier_v1.authorize_scheduler_tick() FROM PUBLIC;

CREATE OR REPLACE FUNCTION dapier_v1.check_scheduler_tick()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF NEW.queue = 'EventQueue' AND starts_with(NEW.dedupe_key, 'tick:') THEN
        PERFORM dapier_v1.authorize_scheduler_tick();
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER scheduler_tick_origin
    BEFORE INSERT OR UPDATE OF dedupe_key, queue ON dapier_v1.queue_messages
    FOR EACH ROW EXECUTE FUNCTION dapier_v1.check_scheduler_tick();

-- Keep the queue_claim lease and DLQ semantics, but rank on metadata so a
-- source is skipped before its body or attributes are returned to a worker.
CREATE OR REPLACE FUNCTION dapier_v1.event_queue_claim(max_messages integer, source_slots jsonb)
RETURNS SETOF dapier_v1.queue_messages
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF max_messages IS NULL OR max_messages < 1 THEN
        RAISE EXCEPTION 'max_messages must be positive';
    END IF;

    RETURN QUERY
    WITH settings AS MATERIALIZED (
        SELECT clock_timestamp() AS now, max_receives
        FROM dapier_v1.queue_config WHERE queue = 'EventQueue'
    ), expired AS MATERIALIZED (
        SELECT message.id
        FROM dapier_v1.queue_messages AS message, settings
        WHERE message.queue = 'EventQueue' AND message.state IN ('ready', 'leased')
          AND message.visible_at <= settings.now AND message.receive_count >= settings.max_receives
        ORDER BY message.receive_count, message.visible_at, message.id
        LIMIT max_messages
        FOR UPDATE OF message SKIP LOCKED
    ), dead AS (
        UPDATE dapier_v1.queue_messages AS message
        SET state = 'dead', lease_token = NULL, lease_until = NULL,
            finished_at = (SELECT now FROM settings)
        FROM expired WHERE message.id = expired.id
    ), candidates AS MATERIALIZED (
        SELECT eligible.id
        FROM settings, jsonb_each_text(source_slots) AS slot(source, capacity)
        CROSS JOIN LATERAL (
            SELECT message.id, message.visible_at
            FROM dapier_v1.queue_messages AS message
            WHERE message.queue = 'EventQueue' AND message.state IN ('ready', 'leased')
              AND message.visible_at <= settings.now AND message.receive_count < settings.max_receives
              AND dapier_v1.event_queue_source(message.dedupe_key) = slot.source
            ORDER BY message.visible_at, message.id
            LIMIT least(max_messages, slot.capacity::integer)
            FOR UPDATE OF message SKIP LOCKED
        ) AS eligible
        ORDER BY eligible.visible_at, eligible.id
        LIMIT max_messages
    ), deadlines AS MATERIALIZED (
        SELECT id, clock_timestamp() + interval '900 seconds' AS deadline FROM candidates
    )
    UPDATE dapier_v1.queue_messages AS message
    SET state = 'leased', receive_count = receive_count + 1,
        lease_token = gen_random_uuid(), lease_until = deadlines.deadline, visible_at = deadlines.deadline
    FROM deadlines WHERE message.id = deadlines.id
    RETURNING message.*;
END;
$$;

-- Which role may send to which queue, and the sender its messages carry. Inbound mail is
-- trusted partly by sender, so the database stamps it, as SQS does. A caller cannot choose it.
CREATE TABLE IF NOT EXISTS dapier_v1.queue_senders (
    role name NOT NULL,
    queue text NOT NULL REFERENCES dapier_v1.queue_config,
    sender text NOT NULL CHECK (sender ~ '^[^:]+:[^:]+$'),
    PRIMARY KEY (role, queue)
);

CREATE OR REPLACE FUNCTION dapier_v1.service_send(
    queue text, body text, message_attributes jsonb, delay_seconds integer
) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    -- current_user is the owner in here. This is the role the session selected, or its login.
    caller name := coalesce(nullif(current_setting('role'), 'none'), session_user);
    stamped text;
BEGIN
    SELECT allowed.sender INTO stamped FROM dapier_v1.queue_senders AS allowed
    WHERE allowed.role = caller AND allowed.queue = $1;
    IF stamped IS NULL THEN
        RAISE EXCEPTION '% may not send to %', caller, $1 USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN dapier_v1.queue_send($1, $2, $3, $4, NULL, jsonb_build_object('SenderId', stamped));
END;
$$;

-- The scheduler's view of the trigger tables: enabled rows, locked so that a pause and a
-- tick cannot cross. Its role needs no other access to the rows.
CREATE OR REPLACE FUNCTION dapier_v1.schedule_rules()
RETURNS TABLE (source text, item jsonb, nul_escaped boolean)
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT rule.source, rule.item, rule.nul_escaped FROM dapier_v1.items AS rule
    WHERE rule.source IN ('PollTriggersTable', 'ScheduleTriggersTable')
        AND coalesce((rule.item #>> '{enabled,BOOL}')::boolean, true)
    ORDER BY rule.source, rule.pk
    FOR UPDATE
$$;

-- The worker pauses a workflow that keeps failing. It may only read definitions, so this
-- sets the pause and nothing else: no step, owner or on/off switch changes. It writes what
-- published_workflows.publish writes. NULL: no such live workflow, or it is paused already.
CREATE OR REPLACE FUNCTION dapier_v1.pause_workflow(workflow_id text, reason text) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    stamp jsonb := jsonb_build_object('S', to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'));
    live jsonb;
    escaped boolean;
    revision integer;
BEGIN
    SELECT row.item, row.nul_escaped INTO live, escaped FROM dapier_v1.items AS row
    WHERE row.source = 'PublishedWorkflowsTable' AND row.pk = $1 AND row.sk = ''
        AND NOT row.item ?| ARRAY['version_of', 'draft_of'] AND row.item #> '{workflow,M,id}' IS NOT NULL
        AND (row.item #>> '{workflow,M,auto_paused,BOOL}') IS DISTINCT FROM 'true'
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    revision := coalesce((live #>> '{revision,N}')::integer, 0) + 1;
    live := jsonb_set(live, '{workflow,M}', (live #> '{workflow,M}') || jsonb_build_object(
            'auto_paused', '{"BOOL": true}'::jsonb, 'auto_paused_at', stamp,
            'auto_paused_reason', jsonb_build_object('S', left($2, 500))))
        || jsonb_build_object('revision', jsonb_build_object('N', revision::text), 'updated_at', stamp,
            'published_by', '{"S": "auto-pause"}'::jsonb);
    UPDATE dapier_v1.items AS row SET item = live
    WHERE row.source = 'PublishedWorkflowsTable' AND row.pk = $1 AND row.sk = '';
    INSERT INTO dapier_v1.items (source, pk, sk, item, nul_escaped)
    VALUES ('PublishedWorkflowsTable', $1 || '#v' || revision, '', jsonb_build_object(
        'workflow_id', jsonb_build_object('S', $1 || '#v' || revision), 'version_of', jsonb_build_object('S', $1),
        'revision', live -> 'revision', 'workflow', live -> 'workflow',
        'enabled', coalesce(live -> 'enabled', '{"BOOL": true}'::jsonb), 'published_by', live -> 'published_by',
        'owner', coalesce(live -> 'owner', '{"S": ""}'::jsonb), 'published_at', stamp, 'cause', '{"S": "auto-pause"}'::jsonb), escaped)
    ON CONFLICT (source, pk, sk) DO UPDATE SET item = EXCLUDED.item, nul_escaped = EXCLUDED.nul_escaped;
    RETURN revision;
END;
$$;

REVOKE ALL ON FUNCTION dapier_v1.service_send(text, text, jsonb, integer), dapier_v1.schedule_rules(),
    dapier_v1.pause_workflow(text, text) FROM PUBLIC;

COMMIT;
