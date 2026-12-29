BEGIN;

CREATE SCHEMA IF NOT EXISTS dapier_v1;

CREATE TABLE dapier_v1.queue_config (
    queue text PRIMARY KEY,
    visibility_seconds integer NOT NULL CHECK (visibility_seconds > 0),
    max_receives integer NOT NULL CHECK (max_receives > 0),
    dlq text NOT NULL
);

INSERT INTO dapier_v1.queue_config VALUES
    ('EventQueue', 900, 5, 'DeadLetterQueue'),
    ('DropboxQueue', 600, 5, 'DropboxDeadLetterQueue'),
    ('RenderQueue', 300, 3, 'RenderDeadLetterQueue');

CREATE TABLE dapier_v1.queue_messages (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    queue text NOT NULL REFERENCES dapier_v1.queue_config,
    body text NOT NULL,
    message_attributes jsonb NOT NULL,
    system_attributes jsonb NOT NULL,
    dedupe_key text,
    state text NOT NULL DEFAULT 'ready' CHECK (state IN ('ready', 'leased', 'done', 'dead')),
    visible_at timestamptz NOT NULL,
    receive_count integer NOT NULL DEFAULT 0 CHECK (receive_count >= 0),
    lease_token uuid,
    lease_until timestamptz,
    enqueued_at timestamptz NOT NULL,
    finished_at timestamptz,
    last_error text,
    CHECK ((state = 'leased') = (lease_token IS NOT NULL)),
    CHECK ((state = 'leased') = (lease_until IS NOT NULL)),
    CHECK (state <> 'leased' OR visible_at = lease_until),
    CHECK ((state IN ('done', 'dead')) = (finished_at IS NOT NULL))
);

CREATE INDEX queue_available ON dapier_v1.queue_messages (queue, visible_at, id)
    WHERE state IN ('ready', 'leased');
CREATE INDEX queue_exhausted ON dapier_v1.queue_messages (queue, receive_count, visible_at, id)
    WHERE state IN ('ready', 'leased');

CREATE TABLE dapier_v1.queue_receipts (
    queue text NOT NULL REFERENCES dapier_v1.queue_config,
    dedupe_key text NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (queue, dedupe_key)
);

CREATE TABLE dapier_v1.schedule_occurrences (
    rule text NOT NULL,
    due_at timestamptz NOT NULL,
    state text NOT NULL CHECK (state IN ('leased', 'done', 'failed')),
    lease_token uuid,
    lease_until timestamptz,
    attempts integer NOT NULL CHECK (attempts > 0),
    finished_at timestamptz,
    last_error text,
    PRIMARY KEY (rule, due_at),
    CHECK ((state = 'leased') = (lease_token IS NOT NULL)),
    CHECK ((state = 'leased') = (lease_until IS NOT NULL)),
    CHECK ((state <> 'leased') = (finished_at IS NOT NULL))
);

CREATE FUNCTION dapier_v1.queue_send(
    queue text, body text, message_attributes jsonb, delay_seconds integer,
    dedupe_key text, system_attributes jsonb
) RETURNS uuid
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
DECLARE
    sent_at timestamptz;
    message_id uuid;
BEGIN
    IF delay_seconds IS NULL OR delay_seconds < 0 THEN
        RAISE EXCEPTION 'delay_seconds must be nonnegative';
    END IF;

    IF dedupe_key IS NOT NULL THEN
        INSERT INTO dapier_v1.queue_receipts (queue, dedupe_key)
        VALUES ($1, $5) ON CONFLICT DO NOTHING;
        IF NOT FOUND THEN
            RETURN NULL;
        END IF;
    END IF;

    sent_at := clock_timestamp();
    INSERT INTO dapier_v1.queue_messages (
        queue, body, message_attributes, visible_at, dedupe_key,
        system_attributes, enqueued_at
    )
    VALUES ($1, $2, coalesce($3, '{}'::jsonb), sent_at + make_interval(secs => $4),
        $5, coalesce($6, '{}'::jsonb), sent_at)
    RETURNING id INTO message_id;
    RETURN message_id;
END;
$$;

-- Commit the claim before processing. visible_at is also the lease deadline
-- while leased, so fresh messages and expired leases share one index.
CREATE FUNCTION dapier_v1.queue_claim(
    queue text, max_messages integer, lease_seconds integer DEFAULT NULL
) RETURNS SETOF dapier_v1.queue_messages
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
DECLARE
    sweep_at timestamptz := clock_timestamp();
    lease_duration integer;
    receive_limit integer;
BEGIN
    SELECT coalesce($3, config.visibility_seconds), config.max_receives
    INTO STRICT lease_duration, receive_limit
    FROM dapier_v1.queue_config AS config WHERE config.queue = $1;

    IF max_messages IS NULL OR max_messages < 1 OR lease_duration < 1 THEN
        RAISE EXCEPTION 'max_messages and lease_seconds must be positive';
    END IF;

    WITH expired AS (
        SELECT message.id
        FROM dapier_v1.queue_messages AS message
        WHERE message.queue = $1 AND message.state IN ('ready', 'leased')
            AND message.visible_at <= sweep_at AND message.receive_count >= receive_limit
        ORDER BY message.receive_count, message.visible_at, message.id
        LIMIT max_messages
        FOR UPDATE SKIP LOCKED
    )
    UPDATE dapier_v1.queue_messages AS message
    SET state = 'dead', lease_token = NULL, lease_until = NULL,
        finished_at = sweep_at
    FROM expired WHERE message.id = expired.id;

    RETURN QUERY
    WITH candidates AS MATERIALIZED (
        SELECT message.id
        FROM dapier_v1.queue_messages AS message
        WHERE message.queue = $1 AND message.state IN ('ready', 'leased')
            AND message.visible_at <= sweep_at AND message.receive_count < receive_limit
        ORDER BY message.visible_at, message.id
        LIMIT max_messages
        FOR UPDATE SKIP LOCKED
    ), deadlines AS MATERIALIZED (
        SELECT candidates.id, clock_timestamp() + make_interval(secs => lease_duration) AS deadline
        FROM candidates
    )
    UPDATE dapier_v1.queue_messages AS message
    SET state = 'leased', receive_count = message.receive_count + 1,
        lease_token = gen_random_uuid(), lease_until = deadlines.deadline,
        visible_at = deadlines.deadline
    FROM deadlines WHERE message.id = deadlines.id
    RETURNING message.*;
END;
$$;

CREATE FUNCTION dapier_v1.queue_ack(id uuid, lease_token uuid) RETURNS boolean
LANGUAGE sql
SET search_path = pg_catalog
AS $$
    WITH locked AS MATERIALIZED (
        SELECT message.id, message.lease_until
        FROM dapier_v1.queue_messages AS message
        WHERE message.id = $1 AND message.lease_token = $2
        FOR UPDATE
    ), settled AS (
        UPDATE dapier_v1.queue_messages AS message
        SET state = 'done', lease_token = NULL, lease_until = NULL,
            finished_at = clock_timestamp(), last_error = NULL
        FROM locked WHERE message.id = locked.id AND locked.lease_until > clock_timestamp()
        RETURNING 1
    )
    SELECT EXISTS (SELECT FROM settled);
$$;

CREATE FUNCTION dapier_v1.queue_nack(
    id uuid, lease_token uuid, delay_seconds integer DEFAULT NULL, error text DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF delay_seconds < 0 THEN
        RAISE EXCEPTION 'delay_seconds must be nonnegative';
    END IF;

    WITH locked AS MATERIALIZED (
        SELECT message.id, message.lease_until
        FROM dapier_v1.queue_messages AS message
        WHERE message.id = $1 AND message.lease_token = $2
        FOR UPDATE
    )
    UPDATE dapier_v1.queue_messages AS message
    SET state = 'ready', lease_token = NULL, lease_until = NULL, last_error = $4,
        visible_at = coalesce(clock_timestamp() + make_interval(secs => $3), locked.lease_until)
    FROM locked WHERE message.id = locked.id AND locked.lease_until > clock_timestamp();
    RETURN FOUND;
END;
$$;

CREATE FUNCTION dapier_v1.queue_extend(id uuid, lease_token uuid, seconds integer)
RETURNS boolean
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    IF seconds IS NULL OR seconds < 1 THEN
        RAISE EXCEPTION 'seconds must be positive';
    END IF;

    WITH locked AS MATERIALIZED (
        SELECT message.id, message.lease_until
        FROM dapier_v1.queue_messages AS message
        WHERE message.id = $1 AND message.lease_token = $2
        FOR UPDATE
    ), checked AS MATERIALIZED (
        SELECT locked.*, clock_timestamp() AS checked_at FROM locked
    )
    UPDATE dapier_v1.queue_messages AS message
    SET visible_at = checked.checked_at + make_interval(secs => $3),
        lease_until = checked.checked_at + make_interval(secs => $3)
    FROM checked WHERE message.id = checked.id AND checked.lease_until > checked.checked_at;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION dapier_v1.queue_redrive(id uuid) RETURNS boolean
LANGUAGE sql
SET search_path = pg_catalog
AS $$
    WITH redriven AS (
        UPDATE dapier_v1.queue_messages AS message
        SET state = 'ready', receive_count = 0, visible_at = clock_timestamp(),
            finished_at = NULL, last_error = NULL
        WHERE message.id = $1 AND message.state = 'dead'
        RETURNING 1
    )
    SELECT EXISTS (SELECT FROM redriven);
$$;

CREATE FUNCTION dapier_v1.occurrence_claim(rule text, due_at timestamptz, lease_seconds integer)
RETURNS uuid
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
DECLARE
    token uuid;
BEGIN
    IF lease_seconds IS NULL OR lease_seconds < 1 THEN
        RAISE EXCEPTION 'lease_seconds must be positive';
    END IF;

    INSERT INTO dapier_v1.schedule_occurrences AS occurrence
        (rule, due_at, state, lease_token, lease_until, attempts)
    VALUES ($1, $2, 'leased', gen_random_uuid(),
        clock_timestamp() + make_interval(secs => $3), 1)
    ON CONFLICT ON CONSTRAINT schedule_occurrences_pkey DO UPDATE
    SET state = 'leased', lease_token = excluded.lease_token,
        lease_until = clock_timestamp() + make_interval(secs => $3),
        attempts = occurrence.attempts + 1, finished_at = NULL
    WHERE occurrence.state = 'failed' OR occurrence.lease_until <= clock_timestamp()
    RETURNING occurrence.lease_token INTO token;
    RETURN token;
END;
$$;

CREATE FUNCTION dapier_v1.occurrence_finish(
    rule text, due_at timestamptz, token uuid, ok boolean, error text
) RETURNS boolean
LANGUAGE sql
SET search_path = pg_catalog
AS $$
    WITH locked AS MATERIALIZED (
        SELECT occurrence.rule, occurrence.due_at, occurrence.lease_until
        FROM dapier_v1.schedule_occurrences AS occurrence
        WHERE occurrence.rule = $1 AND occurrence.due_at = $2 AND occurrence.lease_token = $3
        FOR UPDATE
    ), settled AS (
        UPDATE dapier_v1.schedule_occurrences AS occurrence
        SET state = CASE WHEN $4 THEN 'done' ELSE 'failed' END,
            lease_token = NULL, lease_until = NULL, finished_at = clock_timestamp(),
            last_error = CASE WHEN $4 THEN NULL ELSE $5 END
        FROM locked
        WHERE occurrence.rule = locked.rule AND occurrence.due_at = locked.due_at
            AND locked.lease_until > clock_timestamp() AND $4 IS NOT NULL
        RETURNING 1
    )
    SELECT EXISTS (SELECT FROM settled);
$$;

COMMIT;
