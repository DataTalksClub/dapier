-- The render worker's whole view of the database: four functions and no table.
-- It can take render jobs and report on them. It cannot read events, credentials
-- or any other row. Run as the table owner, after queue.sql.
--   SET dapier.render_role = 'dapier_render';
BEGIN;

CREATE OR REPLACE FUNCTION dapier_v1.render_claim(max_messages integer)
RETURNS SETOF dapier_v1.queue_messages
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$ SELECT * FROM dapier_v1.queue_claim('RenderQueue', $1) $$;

-- The completion and the acknowledgement commit together, so a lost lease sends nothing.
CREATE OR REPLACE FUNCTION dapier_v1.render_finish(id uuid, lease_token uuid, completion text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF completion::json ->> 'schema' IS DISTINCT FROM 'html-renderer.completed.v1' THEN
        RAISE EXCEPTION 'not a render completion';
    END IF;
    PERFORM FROM dapier_v1.queue_messages AS message WHERE message.id = $1 AND message.queue = 'RenderQueue';
    IF NOT FOUND OR NOT dapier_v1.queue_ack($1, $2) THEN
        RETURN false;
    END IF;
    -- Without its own sender the event would carry the event worker's identity.
    PERFORM dapier_v1.queue_send('EventQueue', $3, '{}', 0, NULL, '{"SenderId": "renderer"}');
    RETURN true;
END;
$$;

CREATE OR REPLACE FUNCTION dapier_v1.render_fail(id uuid, lease_token uuid, delay_seconds integer, error text)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce((SELECT dapier_v1.queue_nack($1, $2, $3, $4) FROM dapier_v1.queue_messages AS message
                     WHERE message.id = $1 AND message.queue = 'RenderQueue'), false)
$$;

CREATE OR REPLACE FUNCTION dapier_v1.render_health(OUT oldest_seconds double precision, OUT dead bigint)
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXTRACT(EPOCH FROM clock_timestamp() - min(enqueued_at)
             FILTER (WHERE state IN ('ready', 'leased') AND visible_at <= statement_timestamp())),
           count(*) FILTER (WHERE state = 'dead')
    FROM dapier_v1.queue_messages WHERE queue = 'RenderQueue'
$$;

REVOKE ALL ON FUNCTION dapier_v1.render_claim(integer), dapier_v1.render_finish(uuid, uuid, text),
    dapier_v1.render_fail(uuid, uuid, integer, text), dapier_v1.render_health() FROM PUBLIC;

DO $$
BEGIN
    EXECUTE format('GRANT USAGE ON SCHEMA dapier_v1 TO %I', current_setting('dapier.render_role'));
    EXECUTE format('GRANT EXECUTE ON FUNCTION dapier_v1.render_claim(integer),
        dapier_v1.render_finish(uuid, uuid, text), dapier_v1.render_fail(uuid, uuid, integer, text),
        dapier_v1.render_health() TO %I', current_setting('dapier.render_role'));
END;
$$;

COMMIT;
