"""The API service of a host: ``api.server`` with the tables and queue in PostgreSQL."""

import argparse
import os
from pathlib import Path

from ..api import server
from . import install, log_to_stderr, open_key_file, pool
from .credentials import KeyFileError


def application(codec, *, connections=4):
    """What each process runs once: its own connections, then the application."""
    def prepare():
        install(codec, pool(connections).connection)
        # Imported last: the router takes its queue from the store when it loads.
        from ..api import router

        return router.handler

    return prepare


def starts(prepare):
    """Whether a process can serve. Tried before the service takes a connection it could not answer."""
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            prepare()
            code = 0
        except BaseException as error:
            server.logger.error("API cannot start: %s", type(error).__name__)
        finally:
            os._exit(code)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--address", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--processes", type=int, default=8)
    parser.add_argument("--connections", type=int, default=4, help="database connections of one process")
    parser.add_argument("--seconds", type=float, default=30, help="time limit of one request, 30 on Lambda")
    args = parser.parse_args()
    log_to_stderr()
    try:
        codec = open_key_file(args.key_file)
    except KeyFileError as error:
        parser.exit(1, f"{error}\n")
    prepare = application(codec, connections=args.connections)
    if not starts(prepare):
        parser.exit(1)
    server.Server(server.listen(args.address, args.port), prepare, processes=args.processes,
                  seconds=args.seconds).run()


if __name__ == "__main__":
    main()
