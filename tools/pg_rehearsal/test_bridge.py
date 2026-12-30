import json
import socket
import sys
from unittest.mock import Mock, call

from botocore.exceptions import ReadTimeoutError
import pytest

pytest.importorskip("psycopg")

from src.dapier.postgres.bridge import SqsBridge, main, sqs_client

QUEUE_URL = "https://sqs.example.invalid/fixture"
QUEUE_ARN = "arn:aws:sqs:us-east-1:000000000000:fixture"


@pytest.fixture
def harness():
    events = Mock()
    events.sqs.get_queue_attributes.return_value = {"Attributes": {"QueueArn": QUEUE_ARN}}
    events.sqs.receive_message.return_value = {
        "Messages": [
            {
                "MessageId": "fixture",
                "ReceiptHandle": "first-handle",
                "Body": ' { "fixture" : true } \r\n',
                "Attributes": {"SenderId": "synthetic", "SentTimestamp": "0"},
                "MessageAttributes": {
                    "Name": {"DataType": "String", "StringValue": "synthetic"},
                    "Blob": {"DataType": "Binary", "BinaryValue": b"\x00\xff"},
                },
            }
        ]
    }
    bridge = SqsBridge(events.sqs, events.connect, QUEUE_URL, allow_consume=True)
    return events, bridge


def test_explicit_queue_and_opt_in(monkeypatch):
    sqs = Mock()
    connect = Mock()
    with pytest.raises(ValueError):
        SqsBridge(sqs, connect, QUEUE_URL)
    with pytest.raises(ValueError):
        SqsBridge(sqs, connect, "", allow_consume=True)
    assert sqs.mock_calls == []
    for argv in (["--queue-url", QUEUE_URL], ["--allow-consume"]):
        monkeypatch.setattr(sys, "argv", ["bridge.py", *argv])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2


def test_attributes_body_and_operation_order(harness):
    events, bridge = harness
    assert bridge.poll_once() == 1
    execute = events.connect.return_value.execute
    sql, (queue, body, attributes, dedupe, system) = execute.call_args.args
    assert "dapier_v1.queue_send(" in sql and queue == "EventQueue"
    assert body == ' { "fixture" : true } \r\n'
    assert dedupe == "sqs:fixture"
    assert json.loads(attributes) == {
        "Name": {"DataType": "String", "StringValue": "synthetic"},
        "Blob": {"DataType": "Binary", "BinaryValue": "AP8="},
    }
    assert json.loads(system) == {
        "SenderId": "synthetic",
        "SentTimestamp": "0",
        "eventSourceARN": QUEUE_ARN,
    }
    assert events.mock_calls == [
        call.sqs.get_queue_attributes(QueueUrl=QUEUE_URL, AttributeNames=["QueueArn"]),
        call.sqs.receive_message(
            QueueUrl=QUEUE_URL,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=20,
            AttributeNames=["SenderId", "SentTimestamp"],
            MessageAttributeNames=["All"],
        ),
        call.connect(),
        call.connect().execute(sql, (queue, body, attributes, dedupe, system)),
        call.connect().commit(),
        call.connect().close(),
        call.sqs.delete_message(QueueUrl=QUEUE_URL, ReceiptHandle="first-handle"),
    ]


def test_crash_before_commit(harness):
    events, bridge = harness
    events.connect.return_value.commit.side_effect = SystemExit
    with pytest.raises(SystemExit):
        bridge.poll_once()
    events.connect.return_value.execute.assert_called_once()
    events.connect.return_value.close.assert_called_once()
    events.sqs.delete_message.assert_not_called()


def test_crash_after_commit_and_redelivery(harness):
    events, bridge = harness
    connection = events.connect.return_value
    pending = []
    receipts = set()
    inserted = []

    def queue_send(_sql, params):
        pending.append(params[3])

    def commit():
        for key in pending:
            if key not in receipts:
                inserted.append(key)
                receipts.add(key)
        pending.clear()

    connection.execute.side_effect = queue_send
    connection.commit.side_effect = commit
    connection.close.side_effect = [SystemExit, None]
    with pytest.raises(SystemExit):
        bridge.poll_once()
    assert inserted == ["sqs:fixture"]
    events.sqs.delete_message.assert_not_called()

    events.sqs.receive_message.return_value["Messages"][0]["ReceiptHandle"] = "new-handle"
    assert bridge.poll_once() == 1
    assert inserted == ["sqs:fixture"]
    assert connection.commit.call_count == 2
    events.sqs.delete_message.assert_called_once_with(QueueUrl=QUEUE_URL, ReceiptHandle="new-handle")


def test_database_unavailable(harness):
    events, bridge = harness
    events.connect.side_effect = OSError("database unavailable")
    with pytest.raises(OSError):
        bridge.poll_once()
    events.sqs.delete_message.assert_not_called()


def test_empty_poll(harness):
    events, bridge = harness
    events.sqs.receive_message.return_value = {}
    assert bridge.poll_once() == 0
    events.connect.assert_not_called()
    events.sqs.delete_message.assert_not_called()


def test_a_lost_answer_ends_the_poll_without_a_hidden_retry(monkeypatch):
    """boto3's own defaults are 60 seconds and several attempts, and a stop would wait for them."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    with socket.create_server(("127.0.0.1", 0)) as silent:
        monkeypatch.setenv("AWS_ENDPOINT_URL", f"http://127.0.0.1:{silent.getsockname()[1]}")
        assert sqs_client().meta.config.read_timeout == 25
        client = sqs_client(longest=0.3)
        silent.settimeout(1)
        with pytest.raises(ReadTimeoutError):
            client.receive_message(QueueUrl=QUEUE_URL)
        silent.accept()[0].close()
        with pytest.raises(TimeoutError):  # no second attempt
            silent.accept()
