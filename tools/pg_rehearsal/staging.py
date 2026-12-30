"""The services of ``src/dapier/postgres`` with AWS replaced and the network closed.

    python -m tools.pg_rehearsal.staging worker --adapter my.module <the service's options>

An adapter is a trusted module whose ``install(connection)`` returns fake AWS clients.
"""

import ctypes
import errno
import functools
import importlib
import logging
import os
import sys

from src.dapier.postgres import render_worker, worker, worker_calls

QUEUE_ARN = "arn:aws:sqs:eu-west-1:000000000000:staging-events"


def isolate_network():
    """Only the already-open PostgreSQL socket remains usable in a job."""
    seccomp = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    context = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("Could not initialize staging seccomp")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO
        for name in (b"socket", b"connect", b"io_uring_setup"):
            syscall = seccomp.seccomp_syscall_resolve_name(name)
            if seccomp.seccomp_rule_add(context, deny, syscall, 0) != 0:
                raise RuntimeError("Could not configure staging seccomp")
        if seccomp.seccomp_load(context) != 0:
            raise RuntimeError("Could not apply staging seccomp")
    finally:
        seccomp.seccomp_release(context)


def fakes(adapter=None):
    """A ``prepare`` for the worker and the call service."""
    def prepare(connection):
        import boto3
        from botocore.session import Session

        isolate_network()
        logging.disable(logging.CRITICAL)
        os.environ.update(DAPIER_SKIP_CONFIG_DB="1", AWS_EC2_METADATA_DISABLED="true",
                          INBOUND_EMAIL_QUEUE_ARN=QUEUE_ARN)
        clients = {}

        def client(service_name, *args, **kwargs):
            try:
                return clients[service_name]
            except KeyError:
                raise RuntimeError(f"Unconfigured staging AWS client: {service_name}") from None

        def resource(service_name, *args, **kwargs):
            raise RuntimeError(f"Unconfigured staging AWS resource: {service_name}")

        boto3.client = client
        boto3.resource = resource
        # Session methods need to consume self. Direct botocore construction is
        # rejected so it cannot load credentials or build a real AWS client.
        boto3.Session.client = lambda _, service_name, *a, **kw: client(service_name, *a, **kw)
        boto3.Session.resource = lambda _, service_name, *a, **kw: resource(service_name, *a, **kw)

        def reject_botocore(*args, **kwargs):
            raise RuntimeError("Direct botocore client construction is blocked in staging")

        Session.create_client = reject_botocore
        if adapter:
            clients.update(importlib.import_module(adapter).install(connection))

    return prepare


def files(adapter):
    logging.disable(logging.CRITICAL)
    return importlib.import_module(adapter).install(None)["s3"]


def supervisor(*, adapter=None, **options):
    return worker.Supervisor(prepare=fakes(adapter), **{"queue_arn": QUEUE_ARN, **options})


def calls(listener, *, adapter=None, **options):
    return worker_calls.RpcService(listener, prepare=fakes(adapter), **options)


def renderer(*, adapter, **options):
    return render_worker.RenderSupervisor(files=functools.partial(files, adapter), **options)


def main():
    service, flag, adapter, *argv = sys.argv[1:]
    if flag != "--adapter":
        raise SystemExit("--adapter comes first")
    os.environ.setdefault("INBOUND_EMAIL_QUEUE_ARN", QUEUE_ARN)
    if service == "render_worker":
        render_worker.main(argv, files=functools.partial(files, adapter))
    else:
        {"worker": worker, "worker_calls": worker_calls}[service].main(argv, prepare=fakes(adapter))


if __name__ == "__main__":
    main()
