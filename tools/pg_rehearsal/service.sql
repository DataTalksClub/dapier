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

COMMIT;
