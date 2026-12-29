"""Credential key file, start-up check and table factory for the application.

The key file lives outside PostgreSQL and its backups:
{"active": "k1", "keys": {"k1": "<base64 of 32 bytes>"}}
"""

import argparse
import base64
import hashlib
import json
import os
import stat

import psycopg

from .credentials_copy import CredentialCodec, EncryptedCredentialTable
from .import_snapshot import decode, strings
from .pg_table import PgDynamo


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
            item = strings(item, decode) if escaped else item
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="write a new key file")
    create.add_argument("path")
    create.add_argument("--name", required=True, help="key ID stored with each row")
    verify = commands.add_parser("check", help="open every stored credential and print counts per key")
    verify.add_argument("path")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            print(create_key_file(args.path, args.name))
        else:
            print(json.dumps(check(lambda: psycopg.connect(connect_timeout=10), load_codec(args.path))))
    except FileExistsError:
        parser.exit(1, "The key file already exists\n")
    except (KeyFileError, OSError, psycopg.Error) as error:
        parser.exit(1, f"{error if isinstance(error, KeyFileError) else type(error).__name__}\n")


if __name__ == "__main__":
    main()
