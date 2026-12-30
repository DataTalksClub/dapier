"""The services of ``src/dapier/postgres`` with a real AWS session that can touch staging only.

    python -m tools.pg_rehearsal.live_aws bridge|worker|render_worker <the service's options>

Unlike ``staging.py`` nothing is fake: the clients, the signatures and the answers are AWS's.
Every call passes ``limit`` first. It allows the staging queue in LIVE_QUEUE_URL and one
prefix of the bucket in LIVE_BUCKET, LIVE_PREFIX, and refuses all else before a request is
made: no mail, no other queue, bucket, table or role. The application sees that prefix as a
bucket called ``staging-files``. This limits the program, not the session: it is no proof
of the permissions of a future role.
"""

import importlib
import logging
import os
import sys

from botocore.client import BaseClient

BUCKET = "staging-files"
QUEUE_CALLS = {"GetQueueAttributes", "ReceiveMessage", "DeleteMessage", "SendMessage"}
FILE_CALLS = {"GetObject", "HeadObject", "PutObject"}
logger = logging.getLogger("live_aws")


class Refused(RuntimeError):
    pass


def checked(service, operation, parameters):
    """The parameters to send, or ``Refused``."""
    if (service, operation) == ("sts", "GetCallerIdentity"):
        return parameters
    if service == "sqs" and operation in QUEUE_CALLS and parameters.get("QueueUrl") == os.environ["LIVE_QUEUE_URL"]:
        return parameters
    if service == "s3" and operation in FILE_CALLS and parameters.get("Bucket") == BUCKET:
        key = parameters["Key"]
        if ".." not in key.split("/"):
            return {**parameters, "Bucket": os.environ["LIVE_BUCKET"], "Key": f"{os.environ['LIVE_PREFIX']}/{key}"}
    raise Refused(f"{service} {operation} is outside staging")


def limit():
    """For this process and the jobs it forks."""
    if getattr(BaseClient._make_api_call, "limited", False):
        return
    call = BaseClient._make_api_call

    def limited(self, operation, parameters):
        service = self.meta.service_model.service_name
        try:
            parameters = checked(service, operation, parameters)
        except Refused:
            logger.warning("refused %s %s", service, operation)
            raise
        logger.info("called %s %s", service, operation)
        return call(self, operation, parameters)

    limited.limited = True
    BaseClient._make_api_call = limited


def main():
    service, *argv = sys.argv[1:]
    if service not in ("bridge", "worker", "render_worker"):
        raise SystemExit("unknown service")
    limit()
    logger.setLevel(logging.INFO)
    importlib.import_module(f"src.dapier.postgres.{service}").main(argv)


if __name__ == "__main__":
    main()
