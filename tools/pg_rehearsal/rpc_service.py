"""Staging service for the API's synchronous worker calls.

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

from src.dapier.engine import rpc_socket
from src.dapier.engine.rpc_socket import listen, peer_uid
from src.dapier.engine.runtime_rpc import OPERATIONS
from src.dapier.http import _json_default

from src.dapier.postgres.credentials import KeyFileError
from src.dapier.postgres import connect, open_key_file
from .worker_service import QUEUE_ARN, SENDER_ID, install_aws, isolate_network

FAILED = {"rpc_error": "Worker could not complete the connection operation"}
UNKNOWN = {"rpc_error": "Unknown worker operation"}


def answer(connection, adapter, codec):
    try:
        event = json.loads(rpc_socket.receive(connection))
    except ValueError:
        return FAILED
    # The worker handler also takes queue records, polls and schedules. Those
    # must never arrive through this socket.
    operation = event.get("dapier_rpc") if isinstance(event, dict) else None
    if not isinstance(operation, str) or operation not in OPERATIONS or "Records" in event or "trigger" in event:
        return UNKNOWN
    with connect() as database:
        isolate_network()
        install_aws(database, adapter, QUEUE_ARN, SENDER_ID, codec)
        from src.dapier.engine.worker import handler

        return handler(event, None)


def run_request(connection, parent, timeout, adapter, codec):
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
            os._exit(1)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        # Requests and replies carry tokens and message text.
        logging.disable(logging.CRITICAL)
        try:
            reply = json.dumps(answer(connection, adapter, codec), default=_json_default).encode()
        except Exception:
            reply = json.dumps(FAILED).encode()
        try:
            rpc_socket.send(connection, reply)
        except ValueError:
            rpc_socket.send(connection, json.dumps(FAILED).encode())
    except BaseException:
        os._exit(1)
    os._exit(0)


class RpcService:
    def __init__(self, listener, *, allowed_uids, jobs=4, timeout=60, adapter=None, codec=None):
        if jobs < 1 or not 0 < timeout <= 300 or not allowed_uids:
            raise ValueError("Invalid job count, timeout or caller list")
        self.listener = listener
        self.allowed_uids = frozenset(allowed_uids)
        self.jobs = jobs
        self.timeout = timeout
        self.adapter = adapter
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
        self._reap()
        if self.stopping or len(self.active) >= self.jobs:
            time.sleep(wait)  # Callers wait in the socket's backlog.
            return
        if not select.select([self.listener], [], [], wait)[0]:
            return
        connection, _ = self.listener.accept()
        with connection:
            if peer_uid(connection) not in self.allowed_uids:
                return
            parent = os.getpid()
            pid = os.fork()
            if pid == 0:
                self.listener.close()
                run_request(connection, parent, self.timeout, self.adapter, self.codec)
            self.active.add(pid)

    def run(self):
        handlers = {sig: signal.signal(sig, self.stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            # Each request has its own time limit, so the drain is bounded.
            while not self.stopping or self.active:
                self.step()
        finally:
            self.listener.close()
            for sig, previous in handlers.items():
                signal.signal(sig, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--allow-uid", required=True, type=int, action="append", help="user ID of the API process")
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--adapter", help="trusted staging module, as in worker_service")
    args = parser.parse_args()
    try:
        codec = open_key_file(args.key_file)
        RpcService(listen(args.socket), allowed_uids=args.allow_uid, jobs=args.jobs, timeout=args.timeout,
                   adapter=args.adapter, codec=codec).run()
    except KeyFileError as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"Worker RPC service stopped ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
