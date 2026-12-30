"""Length-prefixed messages over a local socket. Standard library only: the render
box runs this file without the application."""
import json
import os
import socket
import stat
import struct
import time

MAX_BYTES = 6_000_000  # Lambda's limit for a synchronous call, so nothing grows by accident.
RESTART_SECONDS = 10  # How long a caller waits for a service that is being replaced.
LENGTH = struct.Struct("!I")


def send(connection, raw, *, limit=MAX_BYTES):
    if len(raw) > limit:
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


def receive(connection, *, limit=MAX_BYTES):
    size, = LENGTH.unpack(_read(connection, LENGTH.size))
    if size > limit:
        raise ValueError("Worker message is too large")
    return _read(connection, size)


def _connect(path, timeout):
    deadline = time.monotonic() + RESTART_SECONDS
    while True:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(timeout)
            connection.connect(path)
            return connection
        except (FileNotFoundError, ConnectionRefusedError):
            connection.close()  # Nothing was sent, so trying again is safe.
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
        except BaseException:
            connection.close()
            raise


def request(path, raw, *, timeout=65):
    with _connect(path, timeout) as connection:
        send(connection, raw)
        return json.loads(receive(connection))


def peer_uid(connection):
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", credentials)[1]


def listen(path):
    """Bind for the owner and group only. Replace a dead socket, never a live one."""
    path = str(path)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(existing.st_mode):
            raise RuntimeError("The socket path exists and is not a socket")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            try:
                probe.connect(path)
            except ConnectionRefusedError:
                os.unlink(path)
            else:
                raise RuntimeError("Another service is running on this socket")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    mask = os.umask(0o117)
    try:
        listener.bind(path)
    finally:
        os.umask(mask)
    listener.listen(16)
    return listener
