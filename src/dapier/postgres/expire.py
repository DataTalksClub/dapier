"""Delete expired rows, in place of DynamoDB's time to live. Run it every few minutes."""

import argparse
from collections import Counter
import json

import psycopg

from . import connect


def sweep(connection, *, batch=500, limit=100_000):
    """Small transactions, so no writer waits long. ``limit`` bounds one run."""
    deleted = Counter()
    while deleted.total() < limit:
        rows = connection.execute("SELECT source, deleted FROM dapier_v1.delete_expired(%s)", (batch,)).fetchall()
        deleted.update(dict(rows))
        if sum(number for _, number in rows) < batch:
            break
    return dict(deleted)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        with connect() as connection:
            print(json.dumps(sweep(connection), sort_keys=True))
    except psycopg.Error as error:
        parser.exit(1, f"{type(error).__name__}\n")


if __name__ == "__main__":
    main()
