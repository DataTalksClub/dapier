"""Dapier's tables on PostgreSQL, for hosts that run without Lambda.

A service calls ``install`` before it serves anything. The Lambda functions never
import this package and do not ship its driver (extra ``postgres``).
"""

import os
import re

import psycopg

from .. import store
from .credentials import CredentialDynamo, check, load_codec
from .queue import PgQueue, name_queues, trust_local_senders
from .table import KEYS


def _settings():
    # An explicit value replaces PGOPTIONS, which can select the service's role.
    options = "-c statement_timeout=3000 -c lock_timeout=1500 " + os.environ.get("PGOPTIONS", "")
    return {"connect_timeout": 3, "autocommit": True, "options": options}


def connect():
    """One short-lived connection from the ``PG*`` variables."""
    return psycopg.connect(**_settings())


def pool(size):
    """Connections kept between calls, for a process that serves many. Open it after a fork."""
    from psycopg_pool import ConnectionPool

    # The check costs one round trip and replaces a connection the server has dropped.
    return ConnectionPool(kwargs=_settings(), min_size=1, max_size=size, timeout=5, open=True,
                          check=ConnectionPool.check_connection)


def setting(source):
    """The environment variable that names a table: ApiTokensTable is API_TOKENS_TABLE."""
    return re.sub(r"(?<!^)([A-Z])", r"_\1", source).upper()


def open_key_file(path, connect=connect):
    """The codec, once every stored credential opened with it."""
    codec = load_codec(path)
    check(connect, codec)
    return codec


def install(codec, connect=connect):
    """Serve every table and queue from PostgreSQL. ``connect`` may be a pool's ``connection``.

    A service that needs no credentials passes None, and its credentials table then
    refuses every call.
    """
    os.environ[store.SETTING] = "postgres"
    os.environ.update({setting(source): source for source in KEYS})
    name_queues()
    trust_local_senders()
    store.use(CredentialDynamo(connect, codec), PgQueue(connect))
