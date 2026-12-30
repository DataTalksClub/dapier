"""Helpers for the staging tests, which run as the owner of scratch databases."""

from pathlib import Path

import psycopg

HERE = Path(__file__).parent
SERVICES = ("worker", "api", "dropbox", "jobs", "scheduler", "bridge")
ROLES = {service: f"dapier_{service}_rehearsal" for service in SERVICES}


def like_production(connection):
    """Before schema.sql: functions are closed to everyone, as in the production database."""
    connection.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")


def as_superuser(connection, name):
    """Run one SQL file as the superuser of the scratch server, on the same database."""
    info = connection.info
    with psycopg.connect(host=info.host, port=info.port, dbname=info.dbname, user="postgres", autocommit=True) as admin:
        admin.execute((HERE / f"{name}.sql").read_text())


def allow_owner_to_send(connection):
    """Services never log in as the owner, so it is no known sender outside these tests."""
    connection.execute("""
        INSERT INTO dapier_v1.queue_senders SELECT session_user, queue, 'dapier-worker:test'
        FROM dapier_v1.queue_config ON CONFLICT DO NOTHING""")


def restricted(connect, service):
    """``connect``, with the session limited to the service's role."""
    def connection():
        opened = connect()
        opened.execute(f"SET ROLE {ROLES[service]}")
        return opened
    return connection


def install_access(connection, *services):
    """Row and queue access for the rehearsal roles of these services."""
    for service in services or SERVICES:
        connection.execute(f"SET dapier.{service}_role = '{ROLES[service]}'")
    if connection.info.transaction_status:
        connection.commit()
    connection.autocommit = True
    for name in ("alarms", "access"):
        connection.execute((HERE / f"{name}.sql").read_text())
    as_superuser(connection, "leakproof")
