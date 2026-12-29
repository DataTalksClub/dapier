import json
import socket
import threading
from decimal import Decimal

import pytest

from src.dapier.engine import rpc_socket, runtime_rpc

pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs local sockets")


@pytest.fixture
def serve(tmp_path, monkeypatch):
    path = str(tmp_path / "rpc")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)
    monkeypatch.setenv("WORKER_RPC_SOCKET", path)
    monkeypatch.setenv("WORKER_FUNCTION_ARN", "must-not-be-used")
    threads = []

    def start(reply):
        def run():
            connection, _ = listener.accept()
            with connection:
                reply(connection, json.loads(rpc_socket.receive(connection)))
        threads.append(threading.Thread(target=run))
        threads[-1].start()

    yield start
    for thread in threads:
        thread.join(5)
    listener.close()


def test_the_socket_wins_and_carries_dynamodb_numbers(serve):
    serve(lambda connection, event: rpc_socket.send(connection, json.dumps({"seen": event}).encode()))
    assert runtime_rpc.delegated()
    assert runtime_rpc.call("connection-test", connection={"version": Decimal(1)}) == {
        "seen": {"dapier_rpc": "connection-test", "connection": {"version": 1}}}


@pytest.mark.parametrize("reply", [
    lambda connection, event: None,
    lambda connection, event: rpc_socket.send(connection, b"[]"),
    lambda connection, event: rpc_socket.send(connection, b"not json"),
    lambda connection, event: connection.sendall(rpc_socket.LENGTH.pack(rpc_socket.MAX_BYTES + 1)),
])
def test_a_broken_reply_is_one_clear_error(serve, reply):
    serve(reply)
    with pytest.raises(ValueError, match="could not complete"):
        runtime_rpc.call("connection-test")


def test_a_worker_error_reaches_the_caller(serve):
    serve(lambda connection, event: rpc_socket.send(connection, b'{"rpc_error": "LLM connection not found"}'))
    with pytest.raises(ValueError, match="LLM connection not found"):
        runtime_rpc.call("connection-token", connection_id="x")


def test_a_missing_service_does_not_fall_back_to_lambda(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_RPC_SOCKET", str(tmp_path / "none"))
    monkeypatch.setenv("WORKER_FUNCTION_ARN", "must-not-be-used")
    with pytest.raises(ValueError, match="could not complete"):
        runtime_rpc.call("connection-test")
