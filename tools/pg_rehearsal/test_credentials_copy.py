from copy import deepcopy
from decimal import Decimal
import json
import os
from pathlib import Path
import traceback

from boto3.dynamodb.types import TypeSerializer
import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("cryptography")

from src.dapier.connections import credentials
from src.dapier.postgres.credentials import CredentialCodec, CredentialError, EncryptedCredentialTable
from tools.pg_rehearsal.credentials_copy import DB_NAME, SOURCES, LiveTables, ScanFixture, copy_credentials, main
from src.dapier.postgres.table import KEYS, PgTable


SECRET = "synthetic-plaintext-fixture"
SIGNING_SECRET = "synthetic-slack-signing-fixture"
OTHER_SECRET = "synthetic-second-plaintext-fixture"


def _keys():
    return {"old": b"a" * 32, "new": b"b" * 32}


def _credential(identifier, token, *, provider="slack"):
    return {"credential_id": identifier, "provider": provider, "version": Decimal("1"), "value": {
        "token": token, "representation": [None, b"\x00\xff", Decimal("1.10"), {"set-b", "set-a"}],
        "nul\0": "preserve\ue0000\0",
    }}


ROWS = {
    "CredentialsTable": [_credential("slack", SECRET), _credential("other", OTHER_SECRET)],
    "DeviceSessionsTable": [{"pk": "session#fixture-digest", "ttl": Decimal("42")},
                            {"pk": "session#fixture-two", "ttl": Decimal("43")}],
    "ApiTokensTable": [{"token_hash": "fixture-digest", "token_prefix": "dap_fixture"},
                       {"token_hash": "fixture-digest-two", "revoked": True}],
}


class Source(ScanFixture):
    def __init__(self, *, changed=False, poison=False):
        self.calls = []
        self.changed = changed
        self.poison = poison

    def scan(self, TableName, ConsistentRead, ExclusiveStartKey=None):
        assert ConsistentRead is True
        self.calls.append((TableName, ExclusiveStartKey is not None))
        if self.poison:
            raise RuntimeError(SECRET)
        index = 0 if ExclusiveStartKey is None else 1
        item = deepcopy(ROWS[TableName][index])
        if self.changed and TableName == "CredentialsTable" and len(self.calls) == 7:
            item["value"]["token"] = OTHER_SECRET
        serializer = TypeSerializer()
        packed = {key: serializer.serialize(value) for key, value in item.items()}
        result = {"Items": [packed]}
        if index == 0:
            pk = KEYS[TableName][0]
            result["LastEvaluatedKey"] = {pk: packed[pk]}
        return result


def _connect():
    return psycopg.connect(dbname=DB_NAME, connect_timeout=3)


@pytest.fixture
def database():
    if not os.getenv("DAPIER_TEST_CUTOVER_PG"):
        pytest.skip("requires the opted-in scratch PostgreSQL instance")
    with _connect() as conn:
        assert (conn.info.dbname, conn.info.hostaddr, conn.info.port) == (DB_NAME, "127.0.0.1", 55605)
        if conn.execute("SELECT to_regclass('dapier_v1.items')").fetchone()[0] is None:
            conn.execute(Path(__file__).with_name("schema.sql").read_text())
        conn.execute("DELETE FROM dapier_v1.items WHERE source = ANY(%s)", (list(SOURCES),))
    return _connect


def _assert_clean(text):
    assert all(secret not in text for secret in (SECRET, OTHER_SECRET, SIGNING_SECRET))


def test_guards_and_sanitized_errors(capsys, caplog):
    with pytest.raises(CredentialError, match="requires --execute"):
        copy_credentials(Source(), None, None)
    with pytest.raises(CredentialError, match="synthetic client"):
        copy_credentials(object(), None, None, execute=True)
    with pytest.raises(SystemExit) as result:
        main(["--execute"])
    assert result.value.code == 1
    assert "requires --freeze-state and --key-file" in capsys.readouterr().err
    with pytest.raises(CredentialError, match="scan failed") as result:
        copy_credentials(Source(poison=True), None, None, execute=True)
    assert result.value.__context__ is None
    _assert_clean("".join(traceback.format_exception(result.value)))
    _assert_clean(caplog.text)


def _frozen(tmp_path, phase="frozen"):
    state = tmp_path / f"{phase}.json"
    state.write_text(json.dumps({"phase": phase, "original": {"tables": [f"dapier-{name}-Fixture1" for name in KEYS]}}))
    return state


class LiveSource(Source):
    def scan(self, TableName, **kwargs):
        return super().scan(TableName.split("-")[1], **kwargs)


def test_the_live_copy_needs_a_frozen_stack_and_reads_only_credential_tables(tmp_path):
    for phase in ("freezing", "opened", "restored"):
        with pytest.raises(CredentialError, match="frozen stack"):
            LiveTables(_frozen(tmp_path, phase), LiveSource())
    live = LiveTables(_frozen(tmp_path), LiveSource())
    with pytest.raises(ValueError):
        live.scan(TableName="dapier-ExecutionsTable-Fixture1", ConsistentRead=True)


def test_the_live_copy_refuses_every_other_database(tmp_path):
    class Connection:
        class info:
            dbname, hostaddr, port = DB_NAME, "127.0.0.1", 55605

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def transaction(self):
            return self

        def execute(self, *_):
            raise AssertionError("no statement may reach another database")

    with pytest.raises(CredentialError, match="rolled back"):
        copy_credentials(LiveTables(_frozen(tmp_path), LiveSource()), Connection,
                         CredentialCodec("old", _keys()), execute=True)


def test_the_live_copy_can_be_repeated_until_a_service_wrote(database, tmp_path, monkeypatch):
    monkeypatch.setattr("tools.pg_rehearsal.credentials_copy.LIVE_DB_NAME", DB_NAME)
    copy = lambda: copy_credentials(LiveTables(_frozen(tmp_path), LiveSource()), connect,
                                    CredentialCodec("old", _keys()), execute=True)

    def connect():
        # A private journal: other tests share the real one.
        conn = database()
        conn.execute("CREATE TEMP TABLE reverse_journal ON COMMIT PRESERVE ROWS AS SELECT 1 AS position WHERE %s", (wrote,))
        execute = conn.execute
        conn.execute = lambda sql, *args: execute(sql.replace("dapier_v1.reverse_journal", "pg_temp.reverse_journal"), *args)
        conn.commit()
        return conn

    wrote = False
    assert copy() == copy() == {source: 2 for source in SOURCES}
    wrote = True
    with pytest.raises(CredentialError, match="rolled back"):
        copy()


def test_authenticated_binding_tampering_and_rotation():
    keys = _keys()
    old = CredentialCodec("old", keys)
    a, b = ROWS["CredentialsTable"]
    first, second = old.encrypt(a), old.encrypt(b)
    assert old.encrypt(a)["value"] != first["value"]
    assert old.decrypt(first) == a
    assert old.decrypt(second) == b
    mutated = deepcopy(first)
    ciphertext = mutated["value"]["ciphertext"].value
    mutated["value"]["ciphertext"] = bytes([ciphertext[0] ^ 1]) + ciphertext[1:]
    invalid = [mutated, {**first, "value": second["value"]}, {**first, "version": Decimal("2")}]
    for item in invalid:
        with pytest.raises(CredentialError, match="authentication failed") as result:
            old.decrypt(item)
        assert result.value.__context__ is None
        _assert_clean("".join(traceback.format_exception(result.value)))
    wrong_key = CredentialCodec("old", {"old": keys["new"]})
    with pytest.raises(CredentialError, match="authentication failed"):
        wrong_key.decrypt(first)
    rotating = CredentialCodec("new", keys)
    rotated = rotating.encrypt(rotating.decrypt(first))
    assert rotated["value"]["key_id"] == "new"
    assert CredentialCodec("new", {"new": keys["new"]}).decrypt(rotated) == a


def test_second_scan_change_never_connects():
    client = Source(changed=True)

    def unexpected_connect():
        pytest.fail("the two reads differed")
    with pytest.raises(CredentialError, match="scans differ"):
        copy_credentials(client, unexpected_connect, CredentialCodec("old", _keys()), execute=True)
    assert len(client.calls) == 12


def test_pg_copy_replacement_round_trip_and_dump(database, monkeypatch, capsys, caplog):
    codec = CredentialCodec("old", _keys())
    client = Source()
    PgTable("ApiTokensTable", database).put_item(Item={"token_hash": "stale-fixture"})
    assert copy_credentials(client, database, codec, execute=True) == {source: 2 for source in SOURCES}
    assert client.calls == [(source, continuation) for _ in range(2) for source in SOURCES
                            for continuation in (False, True)]
    for source in SOURCES:
        backend = PgTable(source, database)
        table = EncryptedCredentialTable(backend, codec) if source == "CredentialsTable" else backend
        actual = table.scan()["Items"]
        assert sorted(actual, key=lambda row: row[KEYS[source][0]]) == sorted(
            ROWS[source], key=lambda row: row[KEYS[source][0]],
        )
    table = EncryptedCredentialTable(PgTable("CredentialsTable", database), codec)
    monkeypatch.setattr(credentials, "_table", lambda: table)
    assert credentials.get_credential("slack")["token"] == SECRET
    assert credentials.credential_status("slack")["configured"]
    assert "token" in credentials.credential_shapes()[1]["keys"]
    assert credentials.update_slack_signing_secret("slack", SIGNING_SECRET)
    assert credentials.get_credential_record("slack")["version"] == 2
    assert credentials.get_credential("slack")["signing_secret"] == SIGNING_SECRET
    assert not credentials.update_slack_signing_secret("missing", SIGNING_SECRET)
    credentials.put_credential("empty", {"token": ""}, provider="slack")
    assert not credentials.update_slack_signing_secret("empty", SIGNING_SECRET)
    credentials.delete_credential("empty")
    with pytest.raises(credentials.VersionConflict):
        credentials.put_credential_if_version("slack", {"token": OTHER_SECRET}, provider="slack",
                                              expected_version=1)
    credentials.put_credential_if_version("slack", {"token": SECRET}, provider="slack", expected_version=2)
    assert credentials.update_slack_signing_secret("slack", SIGNING_SECRET)
    rotating = EncryptedCredentialTable(table.table, CredentialCodec("new", _keys()))
    assert rotating.rotate_value({"credential_id": "slack"})
    assert not rotating.rotate_value({"credential_id": "slack"})
    new_only = EncryptedCredentialTable(table.table, CredentialCodec("new", {"new": _keys()["new"]}))
    assert new_only.get_item(Key={"credential_id": "slack"})["Item"]["value"]["token"] == SECRET
    with database() as conn:
        for source in SOURCES:
            raw_rows = conn.execute("SELECT * FROM dapier_v1.items WHERE source=%s", (source,)).fetchall()
            _assert_clean(repr(raw_rows))
            assert len(raw_rows) == 2
            with conn.cursor().copy(
                f"COPY (SELECT source,pk,sk,item,nul_escaped FROM dapier_v1.{source.lower()}) TO STDOUT"
            ) as export:
                dumped = b"".join(bytes(row) for row in export).decode()
            assert len(dumped.splitlines()) == 2
            _assert_clean(dumped)
    captured = capsys.readouterr()
    _assert_clean(captured.out + captured.err + caplog.text)


def test_copy_rolls_back_if_readback_differs(database, monkeypatch):
    codec = CredentialCodec("old", _keys())
    table = PgTable("ApiTokensTable", database)
    before = {"token_hash": "existing-fixture"}
    table.put_item(Item=before)
    original_open = codec._open

    def corrupt_readback(item):
        decrypted = original_open(item)
        decrypted["value"] = {"S": OTHER_SECRET}
        return decrypted

    monkeypatch.setattr(codec, "_open", corrupt_readback)
    with pytest.raises(CredentialError, match="rolled back") as result:
        copy_credentials(Source(), database, codec, execute=True)
    assert table.scan()["Items"] == [before]
    assert PgTable("CredentialsTable", database).scan()["Items"] == []
    assert PgTable("DeviceSessionsTable", database).scan()["Items"] == []
    _assert_clean("".join(traceback.format_exception(result.value)))


def test_slack_update_rechecks_condition_after_conflicting_write(database, monkeypatch):
    codec = CredentialCodec("old", _keys())
    backend = PgTable("CredentialsTable", database)
    table = EncryptedCredentialTable(backend, codec)
    monkeypatch.setattr(credentials, "_table", lambda: table)
    credentials.put_credential("slack", {"token": SECRET}, provider="slack")
    real_put = backend.put_item

    def racing_put(**kwargs):
        real_put(Item=codec.encrypt(_credential("slack", "", provider="slack")))
        return real_put(**kwargs)

    monkeypatch.setattr(backend, "put_item", racing_put)
    assert not credentials.update_slack_signing_secret("slack", SIGNING_SECRET)
    assert credentials.get_credential("slack")["token"] == ""
