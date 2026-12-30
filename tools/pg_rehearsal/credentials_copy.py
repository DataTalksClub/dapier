"""Copy the credential tables into PostgreSQL and encrypt them on the way.

    python -m tools.pg_rehearsal.credentials_copy --execute --freeze-state STATE --key-file KEYS

It reads DynamoDB only after `freeze.py verify` accepted the freeze recorded in STATE, and
writes to the database named dapier. It can be repeated until the first service starts.
"""

import argparse
from abc import ABC, abstractmethod
import hashlib
import json
from pathlib import Path

import boto3
import psycopg
from psycopg.types.json import Jsonb

from src.dapier.postgres.credentials import CredentialError, KeyFileError, _json, _safe, load_codec
from src.dapier.postgres.table import KEYS, _attribute, _escape, _has_nul, _map_strings, _unescape
from tools.pg_rehearsal.final_delta import table_names
from tools.pg_rehearsal.import_snapshot import REGION


SOURCES = ("CredentialsTable", "DeviceSessionsTable", "ApiTokensTable")
DB_NAME = "dapier_cutover_rehearsal"
LIVE_DB_NAME = "dapier"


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


class LiveTables:
    """Scans of the three credential tables of a frozen stack, and nothing else."""

    def __init__(self, freeze_state, client=None):
        if json.loads(Path(freeze_state).read_text())["phase"] != "frozen":
            raise CredentialError("Credential copy requires a frozen stack")
        names = table_names(freeze_state)
        self.names = {source: names[source] for source in SOURCES}
        self._client = client or boto3.client("dynamodb", region_name=REGION)

    def scan(self, **kwargs):
        if kwargs["TableName"] not in self.names.values():
            raise ValueError()
        return self._client.scan(**kwargs)


def _allowed_target(conn, live):
    if live:
        # A service that already ran has changed rows that this copy would throw away.
        return conn.info.dbname == LIVE_DB_NAME and conn.execute(
            "SELECT NOT EXISTS (SELECT FROM dapier_v1.reverse_journal)").fetchone()[0]
    return conn.info.dbname == DB_NAME and conn.info.hostaddr == "127.0.0.1" and conn.info.port == 55605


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
def _write_copy(connect, tables, codec, live):
    with connect() as conn, conn.transaction():
        if not _allowed_target(conn, live):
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
    live = isinstance(client, LiveTables)
    if not live and not isinstance(client, ScanFixture):
        raise CredentialError("Credential copy requires an injected synthetic client or a frozen stack")
    names = client.names if live else names if names is not None else {source: source for source in SOURCES}
    first, second = _read_pair(client, names)
    if first != second:
        raise CredentialError("Credential scans differ. Nothing copied")
    return _write_copy(connect, second, codec, live)


def main(argv=None, *, client=None, connect=None, codec=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--freeze-state", type=Path, help="state file of freeze.py")
    parser.add_argument("--key-file", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.execute and args.freeze_state and args.key_file:
            client = LiveTables(args.freeze_state, client)
            codec = load_codec(args.key_file)
            connect = connect or (lambda: psycopg.connect(connect_timeout=10))
        elif args.execute and (connect is None or codec is None):
            raise CredentialError("Credential copy requires --freeze-state and --key-file")
        print(json.dumps(copy_credentials(client, connect, codec, execute=args.execute)))
    except (CredentialError, KeyFileError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
