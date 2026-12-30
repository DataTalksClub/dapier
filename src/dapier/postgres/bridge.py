"""Move messages from one SQS queue to its PostgreSQL queue, one process per queue.

It deletes a message from SQS only after PostgreSQL has it, and a message that comes
twice is stored once. Run it only against a queue whose Lambda consumer is off.
"""

import argparse
import base64
import json
import logging
from contextlib import closing

from . import connect, log_to_stderr
from .scheduler import until_stopped

logger = logging.getLogger(__name__)
QUEUES = ("EventQueue", "RenderQueue", "DropboxQueue")


class SqsBridge:
    def __init__(self, sqs, connect, queue_url, *, allow_consume=False, queue="EventQueue"):
        if not allow_consume or not queue_url:
            raise ValueError("An explicit queue URL and --allow-consume are required")
        if queue not in QUEUES:
            raise ValueError("Unknown destination queue")
        self.queue = queue
        self.sqs = sqs
        self.connect = connect
        self.queue_url = queue_url
        self.queue_arn = sqs.get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]

    def poll_once(self):
        received = self.sqs.receive_message(
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=20,
            AttributeNames=["SenderId", "SentTimestamp"],
            MessageAttributeNames=["All"],
        )
        for message in received.get("Messages", []):
            system_attributes = {
                **message.get("Attributes", {}),
                "eventSourceARN": self.queue_arn,
            }
            with closing(self.connect()) as connection:
                connection.execute(
                    "SELECT dapier_v1.queue_send(%s, %s, %s::jsonb, 0, %s, %s::jsonb)",
                    (
                        self.queue,
                        message["Body"],
                        json.dumps(message.get("MessageAttributes", {}), default=encode_binary),
                        "sqs:" + message["MessageId"],
                        json.dumps(system_attributes),
                    ),
                )
                connection.commit()
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"])
        return len(received.get("Messages", []))


def sqs_client(longest=25):
    """An answer that got lost ends the poll soon after its 20 seconds. ``serve`` tries again."""
    import boto3
    from botocore.config import Config

    return boto3.client("sqs", config=Config(connect_timeout=5, read_timeout=longest, retries={"total_max_attempts": 1}))


def serve(open_bridge, stop, *, pause=5, longest=60):
    """Poll until ``stop`` is set. SQS keeps the messages while either side is away."""
    bridge, wait = None, pause
    while not stop.is_set():
        try:
            bridge = bridge or open_bridge()
            bridge.poll_once()
            wait = pause
        except Exception as error:
            logger.warning("bridge retries after %s", type(error).__name__)
            stop.wait(wait)
            wait = min(wait * 2, longest)


def encode_binary(value):
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    raise TypeError("Unsupported SQS attribute type")


def main(argv=None, *, sqs=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--queue-url", required=True)
    parser.add_argument("--queue", choices=QUEUES, default="EventQueue", help="destination in PostgreSQL")
    parser.add_argument("--allow-consume", required=True, action="store_true")
    args = parser.parse_args(argv)
    if not args.queue_url:
        parser.error("--queue-url must be nonempty")

    def open_bridge():
        return SqsBridge(sqs or sqs_client(), connect, args.queue_url,
                         allow_consume=args.allow_consume, queue=args.queue)

    log_to_stderr()
    # A stop waits for the running poll: 20 seconds, or 25 if the answer is lost.
    until_stopped(lambda stop: serve(open_bridge, stop))


if __name__ == "__main__":
    main()
