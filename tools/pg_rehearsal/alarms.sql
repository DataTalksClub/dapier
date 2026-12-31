-- What the CloudWatch alarms in template.yaml watch today, for a host without SQS and
-- Lambda. Run it after queue.sql and before access.sql, which grants it.
BEGIN;

-- The application's own three metrics, one row per minute.
CREATE TABLE IF NOT EXISTS dapier_v1.metrics (
    name text NOT NULL CHECK (name IN ('EmailEventsReceived', 'EmailSenderPolicyRefused', 'TelegramWebhookUnhealthy')),
    minute timestamptz NOT NULL,
    total double precision NOT NULL,
    PRIMARY KEY (name, minute)
);

CREATE OR REPLACE FUNCTION dapier_v1.record_metric(name text, value double precision) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    INSERT INTO dapier_v1.metrics AS metric VALUES ($1, date_trunc('minute', clock_timestamp()), $2)
    ON CONFLICT ON CONSTRAINT metrics_pkey DO UPDATE SET total = metric.total + excluded.total
$$;

-- What was last reported, so a change is mailed once and survives a restart.
CREATE TABLE IF NOT EXISTS dapier_v1.alarms (
    name text PRIMARY KEY,
    active boolean NOT NULL,
    seen text NOT NULL DEFAULT '',
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS dapier_v1.alarm_check (
    only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    checked_at timestamptz NOT NULL
);

-- Counts and times only. No message, address or row leaves this function.
CREATE OR REPLACE FUNCTION dapier_v1.alarm_readings() RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT jsonb_build_object(
        'queues', (SELECT jsonb_object_agg(config.queue, (
            SELECT jsonb_build_object(
                -- How long a worker could have taken a message and did not. One that waits for its
                -- next try, or that a worker holds, is not late. An expired lease is.
                'oldest_seconds', extract(epoch FROM clock_timestamp() - min(visible_at)
                    FILTER (WHERE state IN ('ready', 'leased') AND visible_at <= clock_timestamp())),
                'waiting', count(*) FILTER (WHERE state = 'ready' AND visible_at <= clock_timestamp()),
                'broken', count(*) FILTER (WHERE state IN ('ready', 'leased') AND last_error IN
                    ('handler exception', 'job crashed', 'job timed out', 'refused tick')),
                'dead', count(*) FILTER (WHERE state = 'dead'),
                'last_dead', max(finished_at) FILTER (WHERE state = 'dead'))
            FROM dapier_v1.queue_messages AS message
            WHERE message.queue = config.queue AND message.state <> 'done'))
            FROM dapier_v1.queue_config AS config),
        -- A job that used its three attempts, until it succeeds again or a day has passed.
        'failed_jobs', (SELECT coalesce(jsonb_object_agg(last.rule, last.due_at), '{}') FROM (
            SELECT DISTINCT ON (rule) rule, due_at, state, attempts, lease_until
            FROM dapier_v1.schedule_occurrences WHERE starts_with(rule, 'job:')
            ORDER BY rule, due_at DESC) AS last
            WHERE last.due_at > now() - interval '1 day' AND last.attempts >= 3
                AND (last.state = 'failed' OR last.state = 'leased' AND last.lease_until < clock_timestamp())),
        'job_runner_seconds', (SELECT extract(epoch FROM clock_timestamp() - max(finished_at))
            FROM dapier_v1.schedule_occurrences WHERE rule = 'job:clean-up' AND state = 'done'),
        'metric_history_seconds', (SELECT extract(epoch FROM clock_timestamp() - min(minute)) FROM dapier_v1.metrics),
        'mail_12_hours', (SELECT coalesce(sum(total), 0) FROM dapier_v1.metrics
            WHERE name = 'EmailEventsReceived' AND minute > now() - interval '12 hours'),
        'refused_24_hours', (SELECT coalesce(sum(total), 0) FROM dapier_v1.metrics
            WHERE name = 'EmailSenderPolicyRefused' AND minute > now() - interval '24 hours'),
        -- The check runs every five minutes, so this holds two or three results.
        'telegram', (SELECT coalesce(jsonb_agg(total ORDER BY minute), '[]') FROM dapier_v1.metrics
            WHERE name = 'TelegramWebhookUnhealthy' AND minute > now() - interval '12 minutes'))
$$;

CREATE OR REPLACE FUNCTION dapier_v1.delete_old_metrics() RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DELETE FROM dapier_v1.metrics WHERE minute < now() - interval '3 days'
$$;

REVOKE ALL ON FUNCTION dapier_v1.record_metric(text, double precision), dapier_v1.alarm_readings(),
    dapier_v1.delete_old_metrics() FROM PUBLIC;

COMMIT;
