import json
import os
from pathlib import Path

import boto3
import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("cryptography")

from src.dapier import store
from src.dapier.auth import api_tokens, device_sessions
from src.dapier.connections import credentials, tokens
from src.dapier.connections.providers import oauth_clients
from src.dapier.postgres.credentials import (
    CredentialDynamo, KeyFileError, check, create_key_file, load_codec,
)
from src.dapier.postgres.table import PgTable
from tools.pg_rehearsal.credential_store import main
from tools.pg_rehearsal.scratch import install_access

DATABASE = "dapier_cutover_rehearsal"
WORKER = "dapier_worker_rehearsal"
HERE = Path(__file__).parent


def connect():
    return psycopg.connect(dbname=DATABASE, connect_timeout=3)


def connect_worker():
    connection = connect()
    connection.execute(f"SET ROLE {WORKER}")
    connection.commit()
    return connection


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "keys.json"
    create_key_file(path, "k1")
    return path


@pytest.fixture
def app(key_file, monkeypatch):
    if (os.getenv("DAPIER_TEST_CUTOVER_PG") != "1" or os.getenv("PGHOST") != "127.0.0.1"
            or os.getenv("PGPORT") != "55605"):
        pytest.skip("requires the synthetic cutover database")
    with connect() as connection:
        connection.execute("DELETE FROM dapier_v1.items")
        connection.commit()
        connection.autocommit = True
        if connection.execute("SELECT to_regclass('dapier_v1.queue_config')").fetchone()[0] is None:
            connection.execute((HERE / "queue.sql").read_text())
        for name in ("service.sql", "expiry.sql"):
            connection.execute((HERE / name).read_text())
    codec = load_codec(key_file)

    def no_aws(*_, **__):
        raise AssertionError("the application reached for DynamoDB")

    def use(connection):
        store.use(CredentialDynamo(connection, codec))

    monkeypatch.setattr(boto3, "resource", no_aws)
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    monkeypatch.setattr(store, "_factory", None)

    for name in ("CredentialsTable", "ApiTokensTable", "DeviceSessionsTable"):
        monkeypatch.setenv({"CredentialsTable": "CREDENTIALS_TABLE", "ApiTokensTable": "API_TOKENS_TABLE",
                            "DeviceSessionsTable": "DEVICE_SESSIONS_TABLE"}[name], name)
    monkeypatch.delenv("DAPIER_SKIP_CONFIG_DB", raising=False)
    oauth_clients.invalidate_cache()
    use(connect)
    yield use
    oauth_clients.invalidate_cache()


@pytest.mark.parametrize("break_file", ["mode", "symlink", "content", "short", "missing"])
def test_unsafe_or_invalid_key_files_are_refused(key_file, break_file, tmp_path):
    path = key_file
    if break_file == "mode":
        path.chmod(0o640)
    elif break_file == "symlink":
        path = tmp_path / "link"
        path.symlink_to(key_file)
    elif break_file == "missing":
        path = tmp_path / "none"
    else:
        path.write_text("synthetic-marker" if break_file == "content"
                        else json.dumps({"active": "k1", "keys": {"k1": "c2hvcnQ="}}))
    with pytest.raises(KeyFileError) as error:
        load_codec(path)
    if break_file in ("content", "short"):
        # A chained parser error would hold the file's content.
        assert error.value.__context__ is None


def test_a_key_file_is_private_and_never_replaced(tmp_path, capsys):
    path = tmp_path / "new.json"
    main(["create", str(path), "--name", "k1"])
    content = path.read_text()
    printed = capsys.readouterr().out.strip()
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(printed) == 16 and json.loads(content)["keys"]["k1"] not in printed
    with pytest.raises(SystemExit):
        main(["create", str(path), "--name", "k2"])
    assert path.read_text() == content


def test_application_code_runs_unchanged_on_encrypted_storage(app):
    credentials.put_credential("oauth#c1", {"access_token": "synthetic-access", "refresh_token": "r"},
                               provider="google")
    assert tokens.stored_value("c1")["access_token"] == "synthetic-access"
    status, _ = oauth_clients.api_save_client("google", "synthetic-client", "synthetic-client-secret")
    assert status == 200 and oauth_clients.get("google") == ("synthetic-client", "synthetic-client-secret")
    credentials.put_credential_if_version("oauth#c1", {"access_token": "synthetic-second"},
                                          provider="google", expected_version=1)
    assert {row["credential_id"]: row["keys"] for row in credentials.credential_shapes()} == {
        "oauth#c1": ["access_token"], "oauth-client#google": ["client_id", "client_secret"]}

    status, created = api_tokens.create({"token_id": "t1", "agent": "a1"}, "synthetic-operator")
    assert status == 200 and api_tokens.verify(created["token"])["token_id"] == "t1"
    assert api_tokens.revoke("t1")[0] == 200 and api_tokens.verify(created["token"]) is None

    bearer, _ = device_sessions.create_session("subject", "fixture@example.com")
    renewed, _ = device_sessions.refresh(bearer)
    assert device_sessions.refresh(bearer) is None
    assert device_sessions.resolve(renewed)["subject"] == "subject" and device_sessions.revoke(renewed)

    with connect() as connection:
        stored, = connection.execute("SELECT string_agg(item::text, '') FROM dapier_v1.items").fetchone()
    for secret in ("synthetic-access", "synthetic-second", "synthetic-client-secret",
                   created["token"], bearer, renewed):
        assert secret not in stored


def test_the_start_up_check_catches_a_wrong_key(app, key_file, tmp_path):
    credentials.put_credential("oauth-client#google", {"client_id": "i", "client_secret": "s"}, provider="google")
    assert check(connect, load_codec(key_file)) == {"k1": 1}
    other = tmp_path / "other.json"
    create_key_file(other, "k1")
    with pytest.raises(KeyFileError, match="1 of 1"):
        check(connect, load_codec(other))
    # The reason for the check: the application reports a wrong key as missing setup.
    store.use(CredentialDynamo(connect, load_codec(other)))
    assert oauth_clients.status("google")["configured"] is False


def test_the_worker_role_keeps_its_iam_limits(app):
    with connect() as connection:
        if connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (WORKER,)).fetchone() is None:
            pytest.skip("requires the worker rehearsal role")
        install_access(connection, "worker")
    credentials.put_credential("slack", {"token": "synthetic-operator"}, provider="slack")
    credentials.put_credential("oauth#c1", {"access_token": "old"}, provider="google")
    api_tokens.create({"token_id": "t1", "agent": "a1"}, "synthetic-operator")
    device_sessions.create_session("subject", "fixture@example.com")

    app(connect_worker)
    assert credentials.get_credential("slack")["token"] == "synthetic-operator"
    credentials.put_credential_if_version("oauth#c1", {"access_token": "new"}, provider="google", expected_version=1)
    credentials.put_credential("oauth#c2", {"access_token": "first"}, provider="google")
    for name in ("slack", "oauth-client#google"):
        with pytest.raises(Exception, match="Credential write failed"):
            credentials.put_credential(name, {"token": "replaced"}, provider="slack")
    # Row security skips the rows of a refused DELETE. The store turns that into an error.
    for name in ("slack", "oauth#c1"):
        with pytest.raises(Exception, match="Credential delete failed"):
            credentials.delete_credential(name)
    for source in ("ApiTokensTable", "DeviceSessionsTable", "GrantsTable", "AuditTable"):
        assert PgTable(source, connect_worker).scan()["Items"] == []
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        PgTable("ApiTokensTable", connect_worker).put_item(Item={"token_hash": "forged"})
    with connect_worker() as connection, pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute("SELECT * FROM dapier_v1.apitokenstable")
    PgTable("ExecutionsTable", connect_worker).put_item(Item={"execution_id": "e1"})
    with connect_worker() as connection:
        connection.execute("SELECT dapier_v1.service_send('EventQueue','{}','{}',0)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT dapier_v1.queue_send('EventQueue','{}','{}',0,NULL,'{}')")

    app(connect)
    assert credentials.get_credential("slack")["token"] == "synthetic-operator"
    assert credentials.get_credential("oauth#c1")["access_token"] == "new"
