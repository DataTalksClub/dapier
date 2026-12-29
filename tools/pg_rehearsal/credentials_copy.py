"""In-memory rehearsal copy of credential tables and encrypted PgTable adapter."""

import argparse
import base64
from abc import ABC, abstractmethod
from functools import wraps
import hashlib
import json
import os

from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.types.json import Jsonb

from tools.pg_rehearsal.pg_table import (
    KEYS, _attribute, _escape, _has_nul, _map_strings, _project, _paths, _unescape,
    decode_item, encode_item,
)


SOURCES = ("CredentialsTable", "DeviceSessionsTable", "ApiTokensTable")
DB_NAME = "dapier_cutover_rehearsal"
SLACK_UPDATE = "SET #value.signing_secret = :secret, updated_at = :now ADD version :one"
SLACK_CONDITION = (
    "provider = :slack AND attribute_type(#value.#token, :string) AND size(#value.#token) > :empty"
)


class CredentialCopyError(RuntimeError):
    pass


def _safe(message, *, conditions=False):
    """Raise outside the handler so the original exception isn't retained."""
    def decorate(function):
        @wraps(function)
        def checked(*args, **kwargs):
            conflict = False
            try:
                return function(*args, **kwargs)
            except ClientError as error:
                conflict = conditions and error.response.get("Error", {}).get("Code") == (
                    "ConditionalCheckFailedException"
                )
            except Exception:
                pass
            if conflict:
                raise _conflict()
            raise CredentialCopyError(message)
        return checked
    return decorate


def _conflict():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                 "Message": "The conditional request failed"}}, "CredentialWrite")


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _b64(value):
    return base64.b64encode(value).decode("ascii")


def _from_b64(value):
    return base64.b64decode(value, validate=True)


def _aad(item, key_id):
    return _json(["dapier-credential-v1", key_id, item["credential_id"]["S"], item["version"]["N"]])


def _native_to_av(item):
    av, escaped = encode_item(item)
    return _map_strings(av, _unescape) if escaped else av


class CredentialCodec:
    @_safe("Invalid credential encryption key configuration")
    def __init__(self, active_key, keys):
        if active_key not in keys or any(len(key) != 32 for key in keys.values()):
            raise ValueError()
        self.active_key = active_key
        self._keys = {key_id: AESGCM(key) for key_id, key in keys.items()}

    @classmethod
    @_safe("Invalid credential encryption environment")
    def from_env(cls):
        keys = json.loads(os.environ["DAPIER_CREDENTIAL_KEYS"])
        return cls(os.environ["DAPIER_CREDENTIAL_ACTIVE_KEY"],
                   {key_id: _from_b64(key) for key_id, key in keys.items()})

    def _seal(self, item):
        key_id = self.active_key
        nonce = os.urandom(12)
        sealed = self._keys[key_id].encrypt(nonce, _json(item["value"]), _aad(item, key_id))
        return {**item, "value": {"M": {
            "key_id": {"S": key_id},
            "nonce": {"B": _b64(nonce)},
            "ciphertext": {"B": _b64(sealed)},
        }}}

    def _open(self, item):
        envelope = item["value"]["M"]
        key_id = envelope["key_id"]["S"]
        nonce = _from_b64(envelope["nonce"]["B"])
        if len(nonce) != 12:
            raise ValueError()
        sealed = _from_b64(envelope["ciphertext"]["B"])
        value = self._keys[key_id].decrypt(nonce, sealed, _aad(item, key_id))
        return {**item, "value": json.loads(value)}

    @_safe("Credential encryption failed")
    def encrypt(self, item):
        return decode_item(self._seal(_native_to_av(item)), False)

    @_safe("Credential authentication failed")
    def decrypt(self, item):
        return decode_item(self._open(_native_to_av(item)), False)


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
        raise CredentialCopyError("Credential copy requires --execute")
    if not isinstance(client, ScanFixture):
        raise CredentialCopyError("Credential copy requires an injected synthetic client")
    names = names if names is not None else {source: source for source in SOURCES}
    first, second = _read_pair(client, names)
    if first != second:
        raise CredentialCopyError("Credential scans differ. Nothing copied")
    return _write_copy(connect, second, codec)


class EncryptedCredentialTable:
    """The subset of the Table interface used by connections/credentials.py."""

    def __init__(self, table, codec):
        self.table = table
        self.codec = codec

    def _visible(self, item, projection, names):
        paths = _paths(projection, names)
        if paths is None or any(path[0] == "value" for path in paths):
            item = self.codec.decrypt(item)
        return _project(item, paths)

    @_safe("Credential read failed")
    def get_item(self, *, ProjectionExpression=None, ExpressionAttributeNames=None, **kwargs):
        result = self.table.get_item(**kwargs)
        if "Item" in result:
            result["Item"] = self._visible(result["Item"], ProjectionExpression, ExpressionAttributeNames)
        return result

    @_safe("Credential scan failed")
    def scan(self, *, ProjectionExpression=None, ExpressionAttributeNames=None,
             ExclusiveStartKey=None, Limit=None):
        result = self.table.scan(ExclusiveStartKey=ExclusiveStartKey, Limit=Limit)
        result["Items"] = [
            self._visible(item, ProjectionExpression, ExpressionAttributeNames)
            for item in result["Items"]
        ]
        return result

    @_safe("Credential write failed", conditions=True)
    def put_item(self, *, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        if ConditionExpression not in {None, "attribute_not_exists(credential_id) OR version = :expected"}:
            raise ValueError()
        return self.table.put_item(Item=self.codec.encrypt(Item), ConditionExpression=ConditionExpression,
                                   ExpressionAttributeValues=ExpressionAttributeValues)

    @_safe("Credential delete failed")
    def delete_item(self, *, Key):
        return self.table.delete_item(Key=Key)

    def _replace(self, item, value, **changes):
        update = {**item, **changes, "value": value}
        self.table.put_item(
            Item=self.codec.encrypt(update),
            ConditionExpression="#value = :old AND version = :version",
            ExpressionAttributeNames={"#value": "value"},
            ExpressionAttributeValues={":old": item["value"], ":version": item["version"]},
        )

    @_safe("Credential update failed", conditions=True)
    def update_item(self, *, Key, UpdateExpression, ConditionExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues):
        values = ExpressionAttributeValues
        if (
            UpdateExpression != SLACK_UPDATE or ConditionExpression != SLACK_CONDITION
            or ExpressionAttributeNames != {"#value": "value", "#token": "token"}
            or (values[":one"], values[":slack"], values[":string"], values[":empty"]) != (1, "slack", "S", 0)
        ):
            raise ValueError()
        while True:
            sealed = self.table.get_item(Key=Key).get("Item")
            if not sealed or sealed.get("provider") != "slack":
                raise _conflict()
            item = self.codec.decrypt(sealed)
            token = item["value"].get("token") if isinstance(item["value"], dict) else None
            if not isinstance(token, str) or not token:
                raise _conflict()
            try:
                self._replace(sealed, {**item["value"], "signing_secret": values[":secret"]},
                              updated_at=values[":now"], version=item["version"] + 1)
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                continue
            return {}


    @_safe("Credential re-encryption failed", conditions=True)
    def rotate_value(self, key):
        item = self.table.get_item(Key=key).get("Item")
        if item is None or item["value"]["key_id"] == self.codec.active_key:
            return False
        self._replace(item, self.codec.decrypt(item)["value"])
        return True


def main(argv=None, *, client=None, connect=None, codec=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.execute and (connect is None or codec is None):
            raise CredentialCopyError("Credential copy requires an injected synthetic client, connection and codec")
        copy_credentials(client, connect, codec, execute=args.execute)
    except CredentialCopyError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
