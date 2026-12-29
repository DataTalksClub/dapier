"""Copy the credential tables into PostgreSQL and encrypt them on the way.

Rehearsal only: it accepts synthetic clients and refuses a live one.
"""

import argparse
from abc import ABC, abstractmethod
import hashlib

from psycopg.types.json import Jsonb

from src.dapier.postgres.credentials import CredentialError, _json, _safe
from src.dapier.postgres.table import KEYS, _attribute, _escape, _has_nul, _map_strings, _unescape


SOURCES = ("CredentialsTable", "DeviceSessionsTable", "ApiTokensTable")
DB_NAME = "dapier_cutover_rehearsal"


def rollback_image(codec):
    """For `reverse_apply.replay`: the journal keeps ciphertext, DynamoDB gets the original shape."""
    @_safe("Credential authentication failed")
    def image(source, item):
        return codec._open(item) if source == "CredentialsTable" else item
    return image


class ScanFixture(ABC):
    """Synthetic source only. Raw boto clients have no rehearsal entry point."""

    @abstractmethod
    def scan(self, **kwargs):
        raise NotImplementedError


def _canonical_json_av(av):
    tag, value = next(iter(av.items()))
    if tag in {"SS", "NS", "BS"}:
        return {tag: sorted(value)}
    if tag == "M":
        return {tag: {key: _canonical_json_av(child) for key, child in value.items()}}
    if tag == "L":
        return {tag: [_canonical_json_av(child) for child in value]}
    return av


def _scan(client, names):
    tables = {}
    for source in SOURCES:
        items = tables[source] = {}
        request = {"TableName": names[source], "ConsistentRead": True}
        while True:
            page = client.scan(**request)
            for raw in page["Items"]:
                item = {key: _canonical_json_av(_attribute(av, encode=True)) for key, av in raw.items()}
                pk = _escape(item[KEYS[source][0]]["S"])
                if not pk or pk in items:
                    raise ValueError()
                items[pk] = item
            if not page.get("LastEvaluatedKey"):
                break
            if page["LastEvaluatedKey"] == request.get("ExclusiveStartKey"):
                raise ValueError()
            request["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return tables


def _digest(items):
    return hashlib.sha256(_json(items)).digest()


@_safe("Credential scan failed")
def _read_pair(client, names):
    return _scan(client, names), _scan(client, names)


@_safe("Credential copy failed and was rolled back")
def _write_copy(connect, tables, codec):
    with connect() as conn, conn.transaction():
        if conn.info.dbname != DB_NAME or conn.info.hostaddr != "127.0.0.1" or conn.info.port != 55605:
            raise ValueError()
        # DynamoDB already holds these rows. Recording them would make a rollback
        # replay the copy itself.
        conn.execute("SET LOCAL dapier.reverse_journal = 'off'")
        conn.execute("LOCK TABLE dapier_v1.items IN SHARE ROW EXCLUSIVE MODE")
        conn.execute("DELETE FROM dapier_v1.items WHERE source = ANY(%s)", (list(SOURCES),))
        for source, items in tables.items():
            for pk, item in items.items():
                stored = codec._seal(item) if source == "CredentialsTable" else item
                escaped = _has_nul(stored)
                if escaped:
                    stored = _map_strings(stored, _escape)
                conn.execute(
                    "INSERT INTO dapier_v1.items(source,pk,sk,item,nul_escaped) VALUES (%s,%s,'',%s,%s)",
                    (source, pk, Jsonb(stored), escaped),
                )
        for source, expected in tables.items():
            readback = {}
            rows = conn.execute(
                "SELECT pk,item,nul_escaped FROM dapier_v1.items WHERE source=%s", (source,),
            )
            for pk, stored, escaped in rows:
                if escaped:
                    stored = _map_strings(stored, _unescape)
                readback[pk] = codec._open(stored) if source == "CredentialsTable" else stored
            if _digest(expected) != _digest(readback):
                raise ValueError()
    return {source: len(items) for source, items in tables.items()}


def copy_credentials(client, connect, codec, *, execute=False, names=None):
    if not execute:
        raise CredentialError("Credential copy requires --execute")
    if not isinstance(client, ScanFixture):
        raise CredentialError("Credential copy requires an injected synthetic client")
    names = names if names is not None else {source: source for source in SOURCES}
    first, second = _read_pair(client, names)
    if first != second:
        raise CredentialError("Credential scans differ. Nothing copied")
    return _write_copy(connect, second, codec)


def main(argv=None, *, client=None, connect=None, codec=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.execute and (connect is None or codec is None):
            raise CredentialError("Credential copy requires an injected synthetic client, connection and codec")
        copy_credentials(client, connect, codec, execute=args.execute)
    except CredentialError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
