"""SQS's ``send_message`` on the PostgreSQL queue."""

import os

from psycopg.types.json import Jsonb

QUEUES = {"EVENT_QUEUE_URL": "EventQueue", "RENDER_QUEUE_URL": "RenderQueue", "DROPBOX_QUEUE_URL": "DropboxQueue"}
# SQS's own limits. A rollback sends unfinished messages back there.
MAX_DELAY = 900
MAX_BYTES = 1_048_576


class PgQueue:
    """The database decides from the role who the sender is and which queues it may use."""

    def __init__(self, connect):
        self.connect = connect

    def send_message(self, *, QueueUrl, MessageBody, MessageAttributes=None, DelaySeconds=0):
        if QueueUrl not in QUEUES.values():
            raise ValueError("Unknown queue")
        if not 0 <= DelaySeconds <= MAX_DELAY:
            raise ValueError("DelaySeconds must be between 0 and 900")
        if len(MessageBody.encode()) > MAX_BYTES:
            raise ValueError("The message is larger than SQS accepts")
        with self.connect() as connection:
            message, = connection.execute(
                "SELECT dapier_v1.service_send(%s,%s,%s,%s)",
                (QueueUrl, MessageBody, Jsonb(MessageAttributes or {}), DelaySeconds)).fetchone()
        return {"MessageId": str(message)}


def trust_local_senders():
    """Mail that Dapier itself puts back on the queue stays trusted, as on AWS (email_provenance.py).

    Only the worker and the API may do that. ``access.sql`` names the senders."""
    trusted = [name for name in os.environ.get("EMAIL_PUBLISHER_ROLE_IDS", "").split(",") if name]
    os.environ["EMAIL_PUBLISHER_ROLE_IDS"] = ",".join(dict.fromkeys([*trusted, "dapier-worker", "dapier-api"]))


def name_queues():
    """The application names a queue by its URL setting. Here the URL is the queue's name."""
    os.environ.update(QUEUES)
