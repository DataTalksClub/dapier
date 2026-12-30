"""Delete what AWS deletes by itself: expired rows, and handled messages.

The job runner calls ``clean`` every few minutes. The command is for a run by hand."""

import argparse
from collections import Counter
import json

import psycopg
from psycopg import sql

from . import connect


def sweep(connection, *, batch=500, limit=100_000, function="delete_expired"):
    """Small transactions, so no writer waits long. ``limit`` bounds one run."""
    deleted = Counter()
    while deleted.total() < limit:
        rows = connection.execute(sql.SQL("SELECT source, deleted FROM dapier_v1.{}(%s)").format(
            sql.Identifier(function)), (batch,)).fetchall()
        deleted.update(dict(rows))
        if sum(number for _, number in rows) < batch:
            break
    return dict(deleted)


def clean(connection):
    return {**sweep(connection), **sweep(connection, function="delete_finished")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        with connect() as connection:
            print(json.dumps(clean(connection), sort_keys=True))
    except psycopg.Error as error:
        parser.exit(1, f"{type(error).__name__}\n")


if __name__ == "__main__":
    main()
