"""Turn HTML into a document, in a container with no network and no credentials.

Emails from outside are rendered here, and the renderer runs Chromium without its
sandbox. This process therefore gets the HTML and the page options, and nothing else.
Request: options as JSON, then the HTML. Reply: ``ok`` or an error name, then the bytes.
"""

import argparse
import json
import os
from pathlib import Path
import signal
import tempfile
import time

from src.dapier.engine import rpc_socket

MAX_HTML = 8 * 1024 * 1024  # The renderer's own input limit.
MAX_OUTPUT = 64 * 1024 * 1024
OPTIONS = ("format", "viewport", "image", "pdf")


def render(options, html):
    from banner_generator.html_renderer import RenderJob, render_document

    nowhere = {"bucket": "none", "key": "none"}
    job = RenderJob.from_dict({**{name: options[name] for name in OPTIONS if name in options},
                               "schema": "html-renderer.job.v1", "job_id": "box", "input": nowhere, "output": nowhere})
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "output"
        render_document(html.decode("utf-8"), job, output)
        return output.read_bytes()


def serve_one(connection, render):
    try:
        options = json.loads(rpc_socket.receive(connection))
        output = render(options, rpc_socket.receive(connection, limit=MAX_HTML))
        status = b"ok"
    except Exception as error:
        status, output = type(error).__name__.encode(), b""
    rpc_socket.send(connection, status)
    rpc_socket.send(connection, output, limit=MAX_OUTPUT)


def serve(listener, *, allowed_uid, timeout, render=render):
    """One request at a time, each in its own process group so Chromium dies with it."""
    while True:
        connection, _ = listener.accept()
        with connection:
            if rpc_socket.peer_uid(connection) != allowed_uid:
                continue
            pid = os.fork()
            if pid == 0:
                try:
                    os.setsid()
                    listener.close()
                    serve_one(connection, render)
                except BaseException:
                    os._exit(1)
                os._exit(0)
        deadline = time.monotonic() + timeout
        while not os.waitpid(pid, os.WNOHANG)[0]:
            if time.monotonic() > deadline:
                os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                break
            time.sleep(0.02)
        try:
            os.killpg(pid, signal.SIGKILL)  # Whatever a failed browser left behind.
        except ProcessLookupError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--allow-uid", required=True, type=int, help="user ID of the render worker")
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    serve(rpc_socket.listen(args.socket), allowed_uid=args.allow_uid, timeout=args.timeout)


if __name__ == "__main__":
    main()
