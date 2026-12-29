"""Staging worker for RenderQueue: files and queue here, the browser in the render box.

``process_job`` from banner-generator keeps its rules for sizes, reuse and never
overwriting another job's output. Only its rendering step is replaced.
"""

import argparse
import ctypes
import hashlib
import importlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import time

from src.dapier.engine import rpc_socket

from .render_box import MAX_HTML, MAX_OUTPUT, OPTIONS
from .worker_service import BATCH_FAILURE, HANDLER_EXCEPTION, Supervisor, connect

SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def boxed(path, timeout):
    """``render_document`` that asks the render box."""
    def render_document(html, job, output):
        options = {name: getattr(job, name) for name in OPTIONS}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(str(path))
            rpc_socket.send(connection, json.dumps(options).encode())
            rpc_socket.send(connection, html.encode(), limit=MAX_HTML)
            status = rpc_socket.receive(connection)
            document = rpc_socket.receive(connection, limit=MAX_OUTPUT)
        if status != b"ok":
            raise RuntimeError("The render box refused the document")
        output.write_bytes(document)
        return output

    return render_document


class NamedJob:
    """S3 for one job. Dapier's job IDs contain colons, which the renderer refuses, so
    it works with a hash. Stored files keep the real ID, as the live renderer writes it."""

    def __init__(self, s3, real, safe):
        self.s3, self.real, self.safe = s3, real, safe
        self.exceptions, self.get_object = s3.exceptions, s3.get_object

    def head_object(self, **kwargs):
        found = self.s3.head_object(**kwargs)
        metadata = dict(found.get("Metadata") or {})
        if metadata.get("render-job-id") == self.real:
            metadata["render-job-id"] = self.safe
        return {**found, "Metadata": metadata}

    def put_object(self, *, Metadata, **kwargs):
        return self.s3.put_object(Metadata={**Metadata, "render-job-id": self.real}, **kwargs)


def process(payload, s3, render_document):
    from banner_generator import html_renderer_handler as renderer

    real = str(payload["job_id"])
    safe = real if SAFE_ID.fullmatch(real) else hashlib.sha256(real.encode()).hexdigest()
    renderer.render_document = render_document
    return {**renderer.process_job({**payload, "job_id": safe}, s3=NamedJob(s3, real, safe)), "job_id": real}


def run_render(row, parent, deadline, adapter, box, box_timeout):
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
        os._exit(HANDLER_EXCEPTION)
    signal.setitimer(signal.ITIMER_REAL, max(0.000001, deadline - time.monotonic()))
    try:
        logging.disable(logging.CRITICAL)
        s3 = importlib.import_module(adapter).install(None)["s3"]
        completion = process(json.loads(row["body"]), s3, boxed(box, box_timeout))
        with connect() as connection:
            finished, = connection.execute("SELECT dapier_v1.render_finish(%s,%s,%s)",
                                           (row["id"], row["lease_token"], json.dumps(completion))).fetchone()
        code = 0 if finished else BATCH_FAILURE
    except BaseException:
        code = HANDLER_EXCEPTION
    os._exit(code)


class RenderSupervisor(Supervisor):
    LEASE = 300
    ACK = "SELECT %s::uuid, %s::uuid"  # The job already acknowledged with its completion.
    NACK = "SELECT dapier_v1.render_fail(%s,%s,%s,%s)"
    HEALTH = "SELECT * FROM dapier_v1.render_health()"

    def __init__(self, *, box, adapter, jobs=1, timeout=180, box_timeout=170, **options):
        super().__init__(adapter=adapter, jobs=jobs, timeout=timeout, **options)
        self.box = box
        self.box_timeout = box_timeout

    def _messages(self, cursor, slots):
        return cursor.execute("SELECT *, 'render' AS source FROM dapier_v1.render_claim(%s)",
                              (self.jobs - len(self.active),)).fetchall()

    def _run_job(self, row, parent, deadline):
        run_render(row, parent, deadline, self.adapter, self.box, self.box_timeout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--health-file", required=True, type=Path)
    parser.add_argument("--box", required=True, type=Path, help="socket of the render box")
    parser.add_argument("--adapter", required=True, help="trusted staging module that supplies S3")
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    try:
        RenderSupervisor(**vars(args)).run()
    except Exception as error:
        parser.exit(1, f"Render worker stopped ({type(error).__name__}).\n")


if __name__ == "__main__":
    main()
