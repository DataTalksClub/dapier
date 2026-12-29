"""Where the application's tables live.

DynamoDB is the default. A host that runs on PostgreSQL sets
``DAPIER_STORE=postgres`` and calls ``postgres.install()``, which hands its table
factory to ``use()``, before it serves anything. Nothing falls back from one store to the other.
"""
import os

SETTING = "DAPIER_STORE"
_factory = None


def _kind():
    kind = os.environ.get(SETTING) or "dynamodb"
    if kind not in ("dynamodb", "postgres"):
        raise RuntimeError(f"{SETTING} must be dynamodb or postgres")
    return kind


def use(factory):
    """Install the PostgreSQL table factory: an object with ``Table(name)``."""
    global _factory
    if _kind() != "postgres":
        raise RuntimeError(f"{SETTING}=postgres is required to use the PostgreSQL store")
    _factory = factory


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
