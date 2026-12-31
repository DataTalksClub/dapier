"""Where the application's tables, queue and schedules live.

AWS is the default: DynamoDB, SQS and EventBridge. A host that runs on PostgreSQL sets
``DAPIER_STORE=postgres`` and calls ``postgres.install()``, which hands its tables
and queue to ``use()``, before it serves anything. Nothing falls back from one store to the other.
"""
import os

SETTING = "DAPIER_STORE"
_factory = None
_queue = None
_metrics = None


def _kind():
    kind = os.environ.get(SETTING) or "dynamodb"
    if kind not in ("dynamodb", "postgres"):
        raise RuntimeError(f"{SETTING} must be dynamodb or postgres")
    return kind


def use(factory, queue=None, metrics=None):
    """Install the PostgreSQL store: objects with ``Table(name)``, ``send_message`` and ``put_metric_data``."""
    global _factory, _queue, _metrics
    if _kind() != "postgres":
        raise RuntimeError(f"{SETTING}=postgres is required to use the PostgreSQL store")
    _factory, _queue, _metrics = factory, queue, metrics


def database():
    """The store itself, for the reads that span several tables or keys."""
    if _kind() == "dynamodb":
        import boto3

        return boto3.resource("dynamodb")
    if _factory is None:
        raise RuntimeError("The PostgreSQL store is selected but not installed")
    return _factory


def table(setting):
    """The table named by the environment variable ``setting``."""
    name = os.environ[setting]
    return database().Table(name)


def queue():
    """Something with SQS's ``send_message``. The queue URLs come from the environment."""
    if _kind() == "dynamodb":
        import boto3

        return boto3.client("sqs")
    if _queue is None:
        raise RuntimeError("The PostgreSQL queue is selected but not installed")
    return _queue


def metrics():
    """Something with CloudWatch's ``put_metric_data``, for the metrics that alarms watch."""
    if _kind() == "dynamodb":
        import boto3

        return boto3.client("cloudwatch")
    if _metrics is None:
        raise RuntimeError("The PostgreSQL metrics are selected but not installed")
    return _metrics


def workflow_pause():
    """The database's own ``pause(workflow_id, reason)``, or None where the caller publishes the pause.

    On PostgreSQL the worker may only read workflow definitions, and one function pauses them."""
    return database().pause_workflow if _kind() == "postgres" else None


def owns_schedules():
    """Whether the scheduler reads the trigger tables itself, so no EventBridge rule exists."""
    return _kind() == "postgres"
