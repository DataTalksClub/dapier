"""Rollback: send what PostgreSQL still holds back to SQS.

The bridge deleted these messages from SQS, so an unfinished one exists only here.
Run it after the rows are replayed and before the AWS consumers resume.

SQS stamps the sender of the return, and Dapier trusts inbound mail partly by sender.
Mail that was not trusted with its original sender is therefore never sent back.
Delivery stays at least once: a crash between the send and the commit repeats a message.
"""

import argparse
import base64
from collections import Counter
import json
import math
import os

from psycopg.rows import dict_row

from src.dapier.postgres.worker import event_for

MAX_DELAY = 900  # SQS allows no longer delay.


class ReturnRefused(RuntimeError):
    pass


def attributes(stored):
    result = {}
    for name, value in stored.items():
        value = dict(value)
        if "BinaryValue" in value:
            value["BinaryValue"] = base64.b64decode(value["BinaryValue"])
        result[name] = {field: value[field] for field in ("DataType", "StringValue", "BinaryValue") if field in value}
    return result


def problem(row):
    """Why this message must stay, or None."""
    from src.dapier.triggers.email_provenance import has_valid_provenance

    if row["queue"] != "EventQueue":
        return None
    if (row["dedupe_key"] or "").startswith("tick:"):
        return "tick"  # EventBridge makes its own when its rules are enabled again.
    try:
        payload = json.loads(row["body"])
        record, = event_for({**row, "lease_token": None}, queue_arn=os.environ["INBOUND_EMAIL_QUEUE_ARN"])["Records"]
        trusted = not isinstance(payload, dict) or has_valid_provenance(payload, record)
    except Exception:
        return "unreadable"
    return None if trusted else "untrusted mail"


def return_messages(connection, sqs, urls, *, execute=False):
    """``urls`` maps queue names, and dead-letter names for dead messages, to SQS URLs."""
    cursor = connection.cursor(row_factory=dict_row)
    if cursor.execute("""SELECT 1 FROM dapier_v1.queue_messages
                             WHERE state = 'leased' AND lease_until > clock_timestamp() LIMIT 1""").fetchone():
        raise ReturnRefused("A worker still holds a message. Stop the workers or wait for the lease to end")
    report = Counter()
    rows = cursor.execute("""
        SELECT message.id, CASE WHEN state = 'dead' THEN config.dlq ELSE queue END AS destination
        FROM dapier_v1.queue_messages AS message JOIN dapier_v1.queue_config AS config USING (queue)
        WHERE state <> 'done' ORDER BY enqueued_at, id""").fetchall()
    missing = {row["destination"] for row in rows} - urls.keys()
    if missing:
        raise ReturnRefused("No SQS URL for " + ", ".join(sorted(missing)))
    for found in rows:
        with connection.transaction():
            row = cursor.execute("""
                SELECT *, EXTRACT(EPOCH FROM visible_at - clock_timestamp()) AS wait
                FROM dapier_v1.queue_messages WHERE id = %s AND state <> 'done' FOR UPDATE""", (found["id"],)).fetchone()
            if row is None:
                continue
            reason = problem(row)
            if reason:
                report["kept: " + reason] += 1
                continue
            report[found["destination"]] += 1
            if not execute:
                continue
            delay = 0 if row["state"] == "dead" else min(MAX_DELAY, max(0, math.ceil(row["wait"])))
            sqs.send_message(QueueUrl=urls[found["destination"]], MessageBody=row["body"], DelaySeconds=delay,
                             MessageAttributes=attributes(row["message_attributes"]))
            connection.execute("""
                UPDATE dapier_v1.queue_messages SET state = 'done', lease_token = NULL, lease_until = NULL,
                    finished_at = clock_timestamp(), last_error = 'returned to SQS' WHERE id = %s""", (row["id"],))
    return dict(report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", action="append", required=True, metavar="QUEUE=URL")
    parser.add_argument("--execute", action="store_true", help="without it, only count")
    args = parser.parse_args()
    if not os.environ.get("INBOUND_EMAIL_QUEUE_ARN"):
        parser.error("INBOUND_EMAIL_QUEUE_ARN is not set. Without it, trusted mail would be kept back")
    import boto3
    import psycopg

    from src.dapier.postgres.queue import trust_local_senders

    trust_local_senders()
    try:
        with psycopg.connect(autocommit=True) as connection:
            print(json.dumps(return_messages(connection, boto3.client("sqs"), dict(url.split("=", 1) for url in args.url),
                                             execute=args.execute), indent=2, sort_keys=True))
    except ReturnRefused as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"Queue return stopped ({type(error).__name__}). Run it again.\n")


if __name__ == "__main__":
    main()
