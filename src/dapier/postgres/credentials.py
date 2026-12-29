"""Credentials in PostgreSQL: always encrypted, with a key that PostgreSQL never sees.

The key file lives outside PostgreSQL and its backups:
{"active": "k1", "keys": {"k1": "<base64 of 32 bytes>"}}
"""

import base64
from functools import wraps
import hashlib
import json
import os
import stat

from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .table import PgDynamo, _map_strings, _paths, _project, _unescape, decode_item, encode_item


# The one partial update the application makes. Anything else is refused.
SLACK_UPDATE = "SET #value.signing_secret = :secret, updated_at = :now ADD version :one"
SLACK_CONDITION = (
    "provider = :slack AND attribute_type(#value.#token, :string) AND size(#value.#token) > :empty"
)


class CredentialError(RuntimeError):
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
            raise CredentialError(message)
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


class KeyFileError(RuntimeError):
    """The message never carries file content."""


def load_codec(path):
    """Refuse a key file that others could read or replace. Follow no symlink."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise KeyFileError("The credential key file cannot be opened") from None
    with os.fdopen(descriptor) as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid not in (0, os.geteuid())):
            raise KeyFileError("The credential key file must be private to its owner")
        codec = None
        try:
            document = json.load(handle)
            codec = CredentialCodec(document["active"], {
                name: base64.b64decode(key, validate=True) for name, key in document["keys"].items()})
        except Exception:
            pass
    if codec is None:
        raise KeyFileError("The credential key file is not valid")
    return codec


def create_key_file(path, name):
    """Write a new key once. Returns a fingerprint to compare with the escrow copy."""
    key = os.urandom(32)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump({"active": name, "keys": {name: base64.b64encode(key).decode()}}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    return fingerprint(key)


def fingerprint(key):
    return hashlib.sha256(b"dapier-credential-key\0" + key).hexdigest()[:16]


def check(connect, codec):
    """Open every credential before serving. Several callers read a storage error
    as "not configured", so a wrong key would otherwise look like missing setup."""
    keys, unreadable = {}, 0
    with connect() as connection:
        rows = connection.execute(
            "SELECT item, nul_escaped FROM dapier_v1.items WHERE source = 'CredentialsTable'").fetchall()
    for item, escaped in rows:
        try:
            item = _map_strings(item, _unescape) if escaped else item
            codec._open(item)
            name = item["value"]["M"]["key_id"]["S"]
            keys[name] = keys.get(name, 0) + 1
        except Exception:
            unreadable += 1
    if unreadable:
        raise KeyFileError(f"{unreadable} of {len(rows)} credentials cannot be opened with this key file")
    return keys


class CredentialDynamo(PgDynamo):
    """`PgDynamo` whose CredentialsTable is always encrypted."""

    def __init__(self, connect, codec):
        super().__init__(connect)
        self.codec = codec

    def Table(self, name):
        table = super().Table(name)
        return EncryptedCredentialTable(table, self.codec) if name == "CredentialsTable" else table

    def batch_get_item(self, *, RequestItems):
        if "CredentialsTable" in RequestItems:
            raise ValueError("Read credentials one at a time")
        return super().batch_get_item(RequestItems=RequestItems)
