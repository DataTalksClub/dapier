"""One JSON request and one JSON reply over a local socket."""
import json
import socket
import struct

MAX_BYTES = 6_000_000  # Lambda's limit for a synchronous call, so nothing grows by accident.
LENGTH = struct.Struct("!I")


def send(connection, raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("Worker message is too large")
    connection.sendall(LENGTH.pack(len(raw)) + raw)


def _read(connection, size):
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(min(65536, size - len(data)))
        if not chunk:
            raise ConnectionError("Worker connection closed early")
        data += chunk
    return bytes(data)


def receive(connection):
    size, = LENGTH.unpack(_read(connection, LENGTH.size))
    if size > MAX_BYTES:
        raise ValueError("Worker message is too large")
    return _read(connection, size)


def request(path, raw, *, timeout=65):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        connection.connect(path)
        send(connection, raw)
        return json.loads(receive(connection))
