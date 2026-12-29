import os
import random
import time

import pytest

pytest.importorskip("psycopg")
boto3 = pytest.importorskip("boto3")
moto = pytest.importorskip("moto")

from psycopg.types.json import Jsonb

from tools.pg_rehearsal.import_snapshot import canonical
from tools.pg_rehearsal.journal_apply import reverse_requests, suppress_reverse, wire_image
from tools.pg_rehearsal.reverse_apply import ReplayConflict, comparable, replay, sdk_value
from tools.pg_rehearsal.test_journal import SOURCE, connect, key_columns, keys, put

pytestmark = pytest.mark.skipif(
    os.environ.get("DAPIER_TEST_JOURNAL") != "1", reason="Requires the staging journal rehearsal DB")
TABLES = {SOURCE: "storage"}


def item(number, value):
    return {
        "scope": {"S": f"reverse-{number}\0"}, "key": {"S": "k\ue000"}, "n": {"N": f"{value}.50"},
        "body": {"M": {"blob": {"B": "AP8="}, "tags": {"SS": ["b", "a"]}, "list": {"L": [{"N": "1"}]}}},
    }


@pytest.fixture
def world():
    with moto.mock_aws(), connect() as conn, conn.transaction(force_rollback=True):
        client = boto3.client("dynamodb", region_name="eu-west-1",
                              aws_access_key_id="testing", aws_secret_access_key="testing")
        client.create_table(
            TableName="storage", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "scope", "KeyType": "HASH"}, {"AttributeName": "key", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("scope", "key")])
        baseline = [item(number, 0) for number in range(20)]
        with conn.transaction():
            suppress_reverse(conn)
            conn.execute("TRUNCATE dapier_v1.items")
            put(conn, *baseline)
            # SET LOCAL would last until the outer test transaction ends.
            conn.execute("SET LOCAL dapier.reverse_journal = 'on'")
        for row in baseline:
            client.put_item(TableName="storage", Item={k: sdk_value(v) for k, v in row.items()})
        rng = random.Random(3)
        for step in range(1, 201):
            row = item(rng.randrange(25), step)
            if rng.random() < 0.2:
                conn.execute("DELETE FROM dapier_v1.items WHERE source = %s AND pk = %s AND sk = %s",
                             (SOURCE, *key_columns(SOURCE, keys(row))))
            else:
                put(conn, row)
        yield conn, client


def states(conn, client):
    from tools.pg_rehearsal.import_snapshot import decode, strings
    ours = [strings(row, decode) if escaped else row for row, escaped in conn.execute(
        "SELECT item, nul_escaped FROM dapier_v1.items")]
    theirs = [wire_image(row) for row in client.scan(TableName="storage", ConsistentRead=True)["Items"]]
    return [sorted(canonical(comparable(row)) for row in side) for side in (ours, theirs)]


def assert_equal(conn, client):
    ours, theirs = states(conn, client)
    assert ours == theirs and ours


def test_replay_converges_and_repeats_as_a_no_op(world):
    conn, client = world
    applied, repeated = replay(conn, client, TABLES, lanes=4, page=30)
    assert applied > 100 and repeated == 0
    assert_equal(conn, client)
    assert replay(conn, client, TABLES, lanes=4, page=30) == (0, 0)
    with pytest.raises(ValueError, match="lane count"):
        replay(conn, client, TABLES, lanes=5)


@pytest.mark.parametrize("calls", [1, 7, 40, 111])
def test_a_killed_replay_continues_without_its_progress(world, calls):
    """The process dies after `calls` writes and before saving that page."""
    conn, client = world

    class Killed(BaseException):
        pass

    class Dying:
        left = calls

        def __getattr__(self, name):
            def call(**request):
                if name != "get_item":
                    if not self.left:
                        raise Killed
                    self.left -= 1
                return getattr(client, name)(**request)
            return call

    with pytest.raises(Killed):
        replay(conn, Dying(), TABLES, lanes=4, page=50)
    replay(conn, client, TABLES, lanes=4, page=50)
    assert_equal(conn, client)


@pytest.mark.parametrize("last", ["update", "delete"])
def test_rows_that_expired_on_aws_do_not_stop_the_replay(world, last):
    """DynamoDB keeps expiring rows while PostgreSQL extends them."""
    conn, client = world
    row = {**item(90, 1), "expires": {"N": str(int(time.time()) - 60)}}
    put(conn, row)
    replay(conn, client, TABLES, lanes=4)
    client.delete_item(TableName="storage", Key={k: sdk_value(v) for k, v in keys(row).items()})
    for value in (2, 3):
        put(conn, {**item(90, value), "expires": {"N": str(int(time.time()) + 3600 * value)}})
    if last == "delete":
        conn.execute("DELETE FROM dapier_v1.items WHERE source = %s AND pk = %s AND sk = %s",
                     (SOURCE, *key_columns(SOURCE, keys(row))))
    replay(conn, client, TABLES, lanes=4)
    assert_equal(conn, client)


def test_a_missing_row_that_had_not_expired_still_stops_the_replay(world):
    conn, client = world
    row = {**item(91, 1), "expires": {"N": str(int(time.time()) + 3600)}}
    put(conn, row)
    replay(conn, client, TABLES, lanes=4)
    client.delete_item(TableName="storage", Key={k: sdk_value(v) for k, v in keys(row).items()})
    put(conn, item(91, 2))
    with pytest.raises(ReplayConflict):
        replay(conn, client, TABLES, lanes=4)


def test_a_foreign_write_stops_the_replay(world):
    conn, client = world
    key = next(reverse_requests(conn, TABLES, limit=1))["key"]
    foreign = {**{name: sdk_value(value) for name, value in key.items()}, "foreign": {"BOOL": True}}
    client.put_item(TableName="storage", Item=foreign)
    with pytest.raises(ReplayConflict):
        replay(conn, client, TABLES, lanes=4)


def test_credentials_return_decrypted_while_the_journal_stays_encrypted():
    pytest.importorskip("cryptography")
    from src.dapier.postgres.credentials import CredentialCodec, CredentialError
    from tools.pg_rehearsal.credentials_copy import rollback_image
    source = "CredentialsTable"
    codec = CredentialCodec("one", {"one": b"1" * 32, "two": b"2" * 32})
    rotated = CredentialCodec("two", {"one": b"1" * 32, "two": b"2" * 32})

    def row(version):
        return {"credential_id": {"S": "c"}, "version": {"N": str(version)},
                "value": {"M": {"token": {"S": f"synthetic-secret-{version}"}}}}

    def read(client):
        return wire_image(client.get_item(
            TableName="credentials", Key={"credential_id": {"S": "c"}}, ConsistentRead=True)["Item"])

    with moto.mock_aws(), connect() as conn, conn.transaction(force_rollback=True):
        client = boto3.client("dynamodb", region_name="eu-west-1",
                              aws_access_key_id="testing", aws_secret_access_key="testing")
        client.create_table(
            TableName="credentials", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "credential_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "credential_id", "AttributeType": "S"}])
        client.put_item(TableName="credentials", Item=row(1))
        with conn.transaction():
            suppress_reverse(conn)
            conn.execute("TRUNCATE dapier_v1.items")
            conn.execute("INSERT INTO dapier_v1.items (source, pk, sk, item, nul_escaped) VALUES (%s, 'c', '', %s, false)",
                         (source, Jsonb(codec._seal(row(1)))))
            conn.execute("SET LOCAL dapier.reverse_journal = 'on'")
        # A refresh, a key rotation that leaves the value alone, and another refresh.
        for key, version in ((codec, 2), (rotated, 2), (rotated, 3)):
            conn.execute("UPDATE dapier_v1.items SET item = %s WHERE source = %s", (Jsonb(key._seal(row(version))), source))
        journal, = conn.execute("SELECT string_agg(j::text, '') FROM dapier_v1.reverse_journal j").fetchone()
        assert "ciphertext" in journal and "synthetic-secret" not in journal

        with pytest.raises(CredentialError):
            replay(conn, client, {source: "credentials"}, image=rollback_image(CredentialCodec("x", {"x": b"3" * 32})))
        assert read(client) == row(1)
        assert replay(conn, client, {source: "credentials"}, image=rollback_image(rotated)) == (3, 0)
        assert read(client) == row(3)
