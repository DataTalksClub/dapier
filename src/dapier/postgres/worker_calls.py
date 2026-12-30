"""The service for the API's synchronous worker calls.

It replaces the Lambda call in ``engine/runtime_rpc.py`` with a local socket. Each
request runs the real worker handler in its own process, with a time limit.
"""

import argparse
import ctypes
import json
import logging
import os
from pathlib import Path
import select
import signal
import time

from ..engine import rpc_socket
from ..engine.rpc_socket import listen, peer_uid
from ..engine.runtime_rpc import OPERATIONS
from ..http import _json_default
from . import Steady, connect, log_to_stderr, open_key_file
from .credentials import KeyFileError
from .worker import serve_from_postgres

logger = logging.getLogger(__name__)
FAILED = {"rpc_error": "Worker could not complete the connection operation"}
UNKNOWN = {"rpc_error": "Unknown worker operation"}


def answer(connection, prepare, codec):
    try:
        event = json.loads(rpc_socket.receive(connection))
    except ValueError:
        return FAILED
    # The worker handler also takes queue records, polls and schedules. Those
    # must never arrive through this socket.
    operation = event.get("dapier_rpc") if isinstance(event, dict) else None
    if not isinstance(operation, str) or operation not in OPERATIONS or "Records" in event or "trigger" in event:
        return UNKNOWN
    steady = Steady(connect)
    with steady.connection() as database:
        serve_from_postgres(codec, steady.connection)
        if prepare:
            prepare(database)
        from ..engine.worker import handler

        return handler(event, None)


def run_request(connection, parent, timeout, prepare, codec):
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
            os._exit(1)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        try:
            reply = json.dumps(answer(connection, prepare, codec), default=_json_default).encode()
        except Exception as error:
            # Requests and replies carry tokens and message text, so only the kind.
            logger.error("worker call failed: %s", type(error).__name__)
            reply = json.dumps(FAILED).encode()
        try:
            rpc_socket.send(connection, reply)
        except ValueError:
            rpc_socket.send(connection, json.dumps(FAILED).encode())
    except BaseException:
        os._exit(1)
    os._exit(0)


class RpcService:
    def __init__(self, listener, *, allowed_uids, jobs=4, timeout=60, prepare=None, codec=None):
        if jobs < 1 or not 0 < timeout <= 300 or not allowed_uids:
            raise ValueError("Invalid job count, timeout or caller list")
        self.listener = listener
        self.allowed_uids = frozenset(allowed_uids)
        self.jobs = jobs
        self.timeout = timeout
        self.prepare = prepare
        self.codec = codec
        self.active = set()
        self.stopping = False

    def stop(self, *_):
        self.stopping = True

    def _reap(self):
        for pid in list(self.active):
            if os.waitpid(pid, os.WNOHANG)[0]:
                self.active.remove(pid)

    def step(self, wait=0.05):
        """Returns False when no caller waits."""
        self._reap()
        if len(self.active) >= self.jobs:
            time.sleep(wait)  # Callers wait in the socket's backlog.
            return True
        if not select.select([self.listener], [], [], wait)[0]:
            return False
        connection, _ = self.listener.accept()
        with connection:
            if peer_uid(connection) not in self.allowed_uids:
                return True
            parent = os.getpid()
            pid = os.fork()
            if pid == 0:
                self.listener.close()
                run_request(connection, parent, self.timeout, self.prepare, self.codec)
            self.active.add(pid)
        return True

    def run(self):
        handlers = {sig: signal.signal(sig, self.stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            # Each request has its own time limit, so the drain is bounded.
            while not self.stopping:
                self.step()
            # Nobody can connect once the path is gone. Who already has still gets an answer.
            Path(self.listener.getsockname()).unlink(missing_ok=True)
            while self.step() or self.active:
                pass
        finally:
            self.listener.close()
            for sig, previous in handlers.items():
                signal.signal(sig, previous)


def main(argv=None, **options):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--allow-uid", required=True, type=int, action="append", help="user ID of the API process")
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args(argv)
    log_to_stderr()
    try:
        codec = open_key_file(args.key_file)
        RpcService(listen(args.socket), allowed_uids=args.allow_uid, jobs=args.jobs, timeout=args.timeout,
                   codec=codec, **options).run()
    except KeyFileError as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"Worker call service stopped ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
