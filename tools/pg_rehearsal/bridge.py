"""Rehearsal SQS poller. Run it only against a queue authorized for consumption."""

import argparse
import base64
import json
from contextlib import closing


class SqsBridge:
    def __init__(self, sqs, connect, queue_url, *, allow_consume=False):
        if not allow_consume or not queue_url:
            raise ValueError("An explicit queue URL and --allow-consume are required")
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
                    "SELECT dapier_v1.queue_send('EventQueue', %s, %s::jsonb, 0, %s, %s::jsonb)",
                    (
                        message["Body"],
                        json.dumps(message.get("MessageAttributes", {}), default=encode_binary),
                        "sqs:" + message["MessageId"],
                        json.dumps(system_attributes),
                    ),
                )
                connection.commit()
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"])
        return len(received.get("Messages", []))


def encode_binary(value):
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    raise TypeError("Unsupported SQS attribute type")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue-url", required=True)
    parser.add_argument("--allow-consume", required=True, action="store_true")
    args = parser.parse_args()
    if not args.queue_url:
        parser.error("--queue-url must be nonempty")

    import boto3
    import psycopg

    try:
        bridge = SqsBridge(
            boto3.client("sqs"), psycopg.connect, args.queue_url, allow_consume=args.allow_consume
        )
        while True:
            bridge.poll_once()
    except Exception as error:
        parser.exit(1, f"Queue bridge stopped ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
