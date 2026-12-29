\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = dapier_v1, pg_catalog;
SET LOCAL plpgsql.check_asserts = on;

CREATE TEMP TABLE queue_test_state (created boolean) ON COMMIT DROP;

DO $$
DECLARE
    message_id uuid;
BEGIN
    BEGIN
        INSERT INTO queue_test_state VALUES (true);
        message_id := queue_send('EventQueue', 'synthetic', '{}', 0, 'test:atomic', '{}');
        ASSERT message_id IS NOT NULL AND EXISTS (SELECT FROM queue_test_state),
            'state and enqueue in the same transaction';
        RAISE EXCEPTION USING ERRCODE = 'P0002';
    EXCEPTION WHEN no_data_found THEN
        NULL;
    END;
    ASSERT NOT EXISTS (SELECT FROM queue_test_state), 'rolled back state';
    ASSERT NOT EXISTS (SELECT FROM queue_messages WHERE id = message_id), 'rolled back enqueue';
    ASSERT NOT EXISTS (SELECT FROM queue_receipts WHERE dedupe_key = 'test:atomic'),
        'rolled back receipt';
END;
$$;

SAVEPOINT commit_pair;
INSERT INTO queue_test_state VALUES (true);
SELECT queue_send('EventQueue', 'synthetic', '{}', 0, 'test:atomic', '{}') IS NOT NULL AS queued
\gset
RELEASE SAVEPOINT commit_pair;

DO $$
DECLARE
    message_id uuid;
    delayed_id uuid;
    null_key_one uuid;
    null_key_two uuid;
    other_queue_id uuid;
    claimed queue_messages;
    first_token uuid;
    original_deadline timestamptz;
    before_claim timestamptz;
    sample_body text := E' { "synthetic" : "é" } \r\n\t';
    sample_attributes jsonb := '{"Fixture":{"DataType":"String","StringValue":"test"}}';
    sample_system jsonb := '{"SenderId":"synthetic","SentTimestamp":"0"}';
BEGIN
    ASSERT (SELECT count(*) FROM queue_test_state) = 1, 'state survives savepoint release';
    ASSERT (SELECT count(*) FROM queue_messages WHERE dedupe_key = 'test:atomic') = 1,
        'enqueue survives savepoint release';

    message_id := queue_send('EventQueue', sample_body, sample_attributes, 0,
        'test:exact', sample_system);
    ASSERT message_id IS NOT NULL, 'first send';
    ASSERT queue_send('EventQueue', 'duplicate', '{}', 0, 'test:exact', '{}') IS NULL,
        'duplicate dedupe key';
    other_queue_id := queue_send('DropboxQueue', 'independent', '{}', 0, 'test:exact', '{}');
    ASSERT other_queue_id IS NOT NULL, 'dedupe is per queue';
    null_key_one := queue_send('EventQueue', 'synthetic', '{}', 0, NULL, '{}');
    null_key_two := queue_send('EventQueue', 'synthetic', '{}', 0, NULL, '{}');
    ASSERT null_key_one IS NOT NULL AND null_key_two IS NOT NULL AND null_key_one <> null_key_two,
        'null keys never collide';
    DELETE FROM queue_messages WHERE id IN (other_queue_id, null_key_one, null_key_two)
        OR (queue = 'EventQueue' AND dedupe_key = 'test:atomic');

    delayed_id := queue_send('EventQueue', 'delayed', '{}', 60, NULL, '{}');
    before_claim := clock_timestamp();
    SELECT * INTO STRICT claimed FROM queue_claim('EventQueue', 2);
    ASSERT claimed.id = message_id AND claimed.receive_count = 1, 'delayed message not claimed';
    ASSERT claimed.lease_until >= before_claim + interval '900 seconds'
        AND claimed.lease_until <= clock_timestamp() + interval '900 seconds', 'default lease';
    ASSERT convert_to(claimed.body, 'UTF8') = convert_to(sample_body, 'UTF8'), 'exact body bytes';
    ASSERT claimed.message_attributes = sample_attributes
        AND claimed.system_attributes = sample_system, 'exact attributes';
    first_token := claimed.lease_token;
    before_claim := clock_timestamp();
    ASSERT queue_extend(message_id, first_token, 120), 'active lease extension';
    SELECT lease_until INTO STRICT original_deadline FROM queue_messages WHERE id = message_id;
    ASSERT original_deadline >= before_claim + interval '120 seconds'
        AND original_deadline <= clock_timestamp() + interval '120 seconds', 'extension from now';
    ASSERT queue_nack(message_id, first_token, error => 'synthetic'), 'null-delay nack';
    ASSERT (SELECT visible_at FROM queue_messages WHERE id = message_id) = original_deadline,
        'nack uses the previous lease deadline';
    ASSERT NOT EXISTS (SELECT FROM queue_claim('EventQueue', 2)), 'nack remains invisible';
    ASSERT NOT queue_ack(message_id, first_token), 'nack invalidates token';

    UPDATE queue_messages SET visible_at = clock_timestamp() - interval '1 second'
    WHERE id = message_id OR id = delayed_id;
    FOR claimed IN SELECT * FROM queue_claim('EventQueue', 2, 60) LOOP
        IF claimed.id = delayed_id THEN
            ASSERT queue_ack(delayed_id, claimed.lease_token), 'claim after delay';
        ELSE
            ASSERT claimed.id = message_id AND claimed.receive_count = 2
                AND claimed.lease_token <> first_token, 'receive after nack';
            first_token := claimed.lease_token;
        END IF;
    END LOOP;
    ASSERT (SELECT state FROM queue_messages WHERE id = delayed_id) = 'done',
        'delayed message settled';

    UPDATE queue_messages SET visible_at = expired.at, lease_until = expired.at
    FROM (SELECT clock_timestamp() - interval '1 second' AS at) AS expired
    WHERE id = message_id;
    ASSERT NOT queue_ack(message_id, first_token), 'expired token cannot ack before takeover';
    ASSERT NOT queue_nack(message_id, first_token, 0), 'expired token cannot nack before takeover';
    ASSERT NOT queue_extend(message_id, first_token, 120), 'expired token cannot extend before takeover';

    SELECT * INTO STRICT claimed FROM queue_claim('EventQueue', 1, 60);
    ASSERT claimed.id = message_id AND claimed.receive_count = 3
        AND claimed.lease_token <> first_token, 'takeover issues new token';
    ASSERT NOT queue_ack(message_id, first_token), 'stale token cannot ack after takeover';
    ASSERT NOT queue_nack(message_id, first_token, 0), 'stale token cannot nack after takeover';
    ASSERT NOT queue_extend(message_id, first_token, 120), 'stale token cannot extend after takeover';
    ASSERT queue_nack(message_id, claimed.lease_token, 0), 'explicit zero-delay nack';
    SELECT * INTO STRICT claimed FROM queue_claim('EventQueue', 1, 60);
    ASSERT claimed.receive_count = 4, 'zero-delay nack permits immediate receive';
    ASSERT queue_ack(message_id, claimed.lease_token), 'current token acks';
    ASSERT NOT queue_ack(message_id, claimed.lease_token), 'cannot ack twice';

    DELETE FROM queue_messages WHERE id = message_id AND state = 'done';
    ASSERT queue_send('EventQueue', sample_body, '{}', 0, 'test:exact', '{}') IS NULL,
        'receipt survives message purge';
END;
$$;

DO $$
DECLARE
    config queue_config;
    message_id uuid;
    claimed queue_messages;
    total_swept integer;
    claimed_count integer;
BEGIN
    ASSERT (
        SELECT count(*) FROM queue_config WHERE (queue, visibility_seconds, max_receives) IN (
            ('EventQueue', 900, 5), ('DropboxQueue', 600, 5), ('RenderQueue', 300, 3)
        )
    ) = 3, 'queue configuration constants';
    FOR config IN SELECT * FROM queue_config
        WHERE queue IN ('EventQueue', 'DropboxQueue', 'RenderQueue')
    LOOP
        FOR position IN 1..3 LOOP
            PERFORM queue_send(config.queue, 'synthetic', '{}', 0, NULL, '{}');
        END LOOP;
        FOR attempt IN 1..config.max_receives LOOP
            claimed_count := 0;
            FOR claimed IN SELECT * FROM queue_claim(config.queue, 3) LOOP
                claimed_count := claimed_count + 1;
                ASSERT claimed.receive_count = attempt, 'receive count on retry';
                ASSERT claimed.lease_until > clock_timestamp()
                    + make_interval(secs => config.visibility_seconds - 1), 'configured visibility';
                message_id := claimed.id;
                IF attempt < config.max_receives OR claimed_count < 3 THEN
                    ASSERT queue_nack(claimed.id, claimed.lease_token, error => 'synthetic'),
                        'failure at configured receive count';
                END IF;
            END LOOP;
            ASSERT claimed_count = 3, 'all test messages received';
            ASSERT NOT EXISTS (SELECT FROM queue_claim(config.queue, 3)), 'leases still invisible';
            UPDATE queue_messages SET visible_at = expired.at,
                lease_until = CASE WHEN state = 'leased' THEN expired.at END
            FROM (SELECT clock_timestamp() - interval '1 second' AS at) AS expired
            WHERE queue = config.queue AND state IN ('ready', 'leased');
        END LOOP;
        ASSERT NOT EXISTS (SELECT FROM queue_claim(config.queue, 1)), 'exhausted rows not claimable';
        SELECT count(*) INTO total_swept FROM queue_messages
        WHERE queue = config.queue AND state = 'dead';
        ASSERT total_swept = 1, 'dead-letter sweep bounded by claim size';
        ASSERT NOT EXISTS (SELECT FROM queue_claim(config.queue, 3)), 'sweep remaining exhausted rows';
        ASSERT (SELECT count(*) FROM queue_messages WHERE queue = config.queue AND state = 'dead') = 3,
            'all exhausted rows dead';
        ASSERT queue_redrive(message_id), 'redrive a dead message';
        ASSERT NOT queue_redrive(message_id), 'cannot redrive a ready message';
        ASSERT EXISTS (
            SELECT FROM queue_messages WHERE id = message_id AND state = 'ready'
                AND receive_count = 0 AND finished_at IS NULL AND last_error IS NULL
        ), 'redrive resets delivery state';
        SELECT * INTO STRICT claimed FROM queue_claim(config.queue, 1);
        ASSERT claimed.id = message_id AND claimed.receive_count = 1, 'redrive can be claimed';
        ASSERT queue_ack(message_id, claimed.lease_token), 'ack redriven message';
    END LOOP;
END;
$$;

DO $$
DECLARE
    due timestamptz := date_trunc('minute', clock_timestamp());
    first_token uuid;
    next_token uuid;
BEGIN
    first_token := occurrence_claim('synthetic', due, 60);
    ASSERT first_token IS NOT NULL, 'first occurrence claim';
    ASSERT occurrence_claim('synthetic', due, 60) IS NULL, 'live occurrence lease';
    UPDATE schedule_occurrences SET lease_until = clock_timestamp() - interval '1 second'
    WHERE rule = 'synthetic' AND due_at = due;
    ASSERT NOT occurrence_finish('synthetic', due, first_token, true, NULL), 'expired occurrence';
    next_token := occurrence_claim('synthetic', due, 60);
    ASSERT next_token IS NOT NULL AND next_token <> first_token, 'occurrence takeover';
    ASSERT NOT occurrence_finish('synthetic', due, first_token, true, NULL), 'stale occurrence';
    ASSERT occurrence_finish('synthetic', due, next_token, false, 'synthetic'), 'failed occurrence';
    ASSERT EXISTS (SELECT FROM schedule_occurrences WHERE rule = 'synthetic' AND due_at = due
        AND state = 'failed' AND attempts = 2 AND last_error = 'synthetic'), 'failure recorded';
    next_token := occurrence_claim('synthetic', due, 60);
    ASSERT occurrence_finish('synthetic', due, next_token, true, NULL), 'complete occurrence';
    ASSERT occurrence_claim('synthetic', due, 60) IS NULL, 'completed occurrence cannot be reclaimed';
    ASSERT occurrence_claim('synthetic', due + interval '1 minute', 60) IS NOT NULL, 'new due time';
END;
$$;

ROLLBACK;
