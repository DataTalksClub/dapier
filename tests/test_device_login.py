"""CLI sign-in on the agent API.

Human sign-in runs on the shared DTC issuer (oauth.dtcdev.click): the API
accepts the issuer's access tokens bound to the Dapier resource, the old
Dapier pairing routes answer 410, /device redirects to the issuer's page,
and legacy ``dapd_`` device sessions keep resolving, rotating and revoking.
"""

import json
import re
import time

import pytest

from src.dapier.api import agent as agent_api
from src.dapier.auth import device_sessions


_EXPRESSION_WORDS = {
    "SET", "REMOVE", "ADD", "DELETE", "AND", "OR", "NOT", "BETWEEN", "IN",
    "attribute_exists", "attribute_not_exists", "attribute_type",
    "begins_with", "contains", "size", "if_not_exists",
}


def _check_expression(expression, names):
    """Every attribute in an expression must be a #placeholder.

    Real DynamoDB rejects reserved words (session, ttl, status …) used bare;
    moto accepts them — the bug that once made every live approval fail with
    "Unknown or expired code". So the store below enforces what moto does not.
    """
    for word in re.findall(r"[#:]?[A-Za-z_][A-Za-z0-9_]*", expression or ""):
        if word.startswith(("#", ":")) or word in _EXPRESSION_WORDS:
            continue
        if word not in set((names or {}).values()):
            raise ValueError(f"bare attribute in expression: {word}")


class StrictTable:
    """A moto DynamoDB table (real conditional-write semantics) behind the
    placeholder check above. ``items`` is a read-only snapshot by key."""

    def __init__(self, table):
        self._table = table

    def put_item(self, **kwargs):
        return self._table.put_item(**kwargs)

    def get_item(self, **kwargs):
        return self._table.get_item(**kwargs)

    def delete_item(self, **kwargs):
        return self._table.delete_item(**kwargs)

    def update_item(self, **kwargs):
        names = kwargs.get("ExpressionAttributeNames")
        _check_expression(kwargs.get("UpdateExpression"), names)
        _check_expression(kwargs.get("ConditionExpression"), names)
        return self._table.update_item(**kwargs)

    @property
    def name(self):
        return self._table.name

    @property
    def meta(self):
        client = self._table.meta.client

        class _Client:
            def transact_write_items(self, TransactItems):
                for entry in TransactItems:
                    (_, spec), = entry.items()
                    names = spec.get("ExpressionAttributeNames")
                    _check_expression(spec.get("UpdateExpression"), names)
                    _check_expression(spec.get("ConditionExpression"), names)
                return client.transact_write_items(TransactItems=TransactItems)

        class _Meta:
            pass

        _Meta.client = _Client()
        return _Meta()

    @property
    def items(self):
        return {item["pk"]: item for item in self._table.scan()["Items"]}

    def expire(self, pk):
        self._table.update_item(Key={"pk": pk}, UpdateExpression="SET #t = :t",
                                ExpressionAttributeNames={"#t": "ttl"},
                                ExpressionAttributeValues={":t": int(time.time()) - 1})


@pytest.fixture(autouse=True)
def clean_rate_limits():
    agent_api.reset_rate_limits()
    yield
    agent_api.reset_rate_limits()


@pytest.fixture
def store(monkeypatch):
    import boto3
    from moto import mock_aws

    with mock_aws():
        table = boto3.resource("dynamodb", region_name="eu-west-1").create_table(
            TableName="device-sessions", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}])
        strict = StrictTable(table)
        monkeypatch.setattr(device_sessions, "table", lambda: strict)
        yield strict


def _device_event(path, body=None, source_ip="10.0.0.1", method="POST"):
    event = {
        "requestContext": {"http": {"method": method, "path": path, "sourceIp": source_ip}},
        "headers": {},
    }
    if body is not None:
        event["body"] = json.dumps(body)
    return event



# --- Shared-issuer access tokens -------------------------------------------

ISSUER = "https://oauth.dtcdev.click"
RESOURCE = "https://dapier.dtcdev.click"


@pytest.fixture(scope="module")
def rsa_key():
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def issuer(monkeypatch, rsa_key):
    """Sign tokens like oauth.dtcdev.click and serve its key to the API."""
    import jwt

    from src.dapier.auth import dtc_auth

    monkeypatch.delenv("SHARED_ISSUER_URL", raising=False)
    monkeypatch.delenv("DAPIER_RESOURCE", raising=False)

    class _Key:
        key = rsa_key.public_key()

    class _Jwks:
        def get_signing_key_from_jwt(self, token):
            assert jwt.get_unverified_header(token)["kid"] == "issuer-kid"
            return _Key()

    monkeypatch.setattr(dtc_auth, "_jwks_client", lambda url: _Jwks())

    def mint(**overrides):
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": RESOURCE, "sub": "Google_1",
                  "email": "op@datatalks.club", "email_verified": True,
                  "scope": "openid email profile offline_access mcp admin",
                  "client_id": "dtc-cli", "token_use": "access",
                  "iat": now, "nbf": now, "exp": now + 3600, "jti": "j1"}
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": "issuer-kid"})

    return mint


def _bearer_event(token):
    return {"headers": {"authorization": f"Bearer {token}"}}


def test_issuer_access_token_authenticates_as_the_dtc_subject(monkeypatch, issuer):
    monkeypatch.setenv("OPERATOR_EMAILS", "op@datatalks.club")
    # Works without the Cognito CLI client configured at all.
    monkeypatch.delenv("AUTH_CLI_CLIENT_ID", raising=False)
    event = _bearer_event(issuer())
    subject, error = agent_api.authenticate(event)
    assert error is None
    assert subject == "Google_1"
    assert agent_api._is_operator(event, subject) is True


@pytest.mark.parametrize("overrides", [
    {"aud": "https://ops.dtcdev.click"},          # another app's token
    {"exp": int(time.time()) - 10},                # expired
    {"token_use": "id"},                           # an ID token, not access
    {"token_use": None},
    {"sub": ""},
])
def test_issuer_tokens_for_other_audiences_or_uses_are_refused(issuer, overrides):
    subject, error = agent_api.authenticate(_bearer_event(issuer(**overrides)))
    assert subject is None
    assert error["statusCode"] == 401


def test_a_token_signed_by_another_key_is_refused(issuer):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    forged = jwt.encode({"iss": ISSUER, "aud": RESOURCE, "sub": "Google_1", "token_use": "access",
                         "iat": now, "exp": now + 60}, other, algorithm="RS256",
                        headers={"kid": "issuer-kid"})
    subject, error = agent_api.authenticate(_bearer_event(forged))
    assert subject is None and error["statusCode"] == 401


def test_the_resource_follows_the_deployment(monkeypatch, issuer):
    monkeypatch.setenv("DAPIER_RESOURCE", "https://dapier.example.test/")
    subject, error = agent_api.authenticate(
        _bearer_event(issuer(aud="https://dapier.example.test")))
    assert error is None and subject == "Google_1"


def test_api_tokens_still_authenticate(monkeypatch):
    from src.dapier.auth import api_tokens

    item = {"token_hash": "h", "subject": "agent:hub", "agent": "hub"}
    monkeypatch.setattr(api_tokens, "verify", lambda token: item if token == "dap_x" else None)
    monkeypatch.setattr(api_tokens, "mark_used", lambda token_hash: None)
    subject, error = agent_api.authenticate(_bearer_event("dap_x"))
    assert error is None and subject == "agent:hub"


# --- Retired pairing routes and page ---------------------------------------

@pytest.mark.parametrize("method,path", [
    ("POST", "/api/agent/device/start"),
    ("POST", "/api/agent/device/token"),
    ("GET", "/api/agent/device/pending"),
    ("POST", "/api/agent/device/approve"),
])
def test_pairing_routes_are_gone_with_directions(method, path):
    response = agent_api.route(_device_event(path, {}, method=method), method, path)
    assert response["statusCode"] == 410
    body = json.loads(response["body"])
    assert body["error"] == "sign_in_moved"
    assert "oauth.dtcdev.click" in body["error_description"]
    assert "no-store" in response["headers"]["cache-control"]


def test_public_config_points_the_cli_at_the_shared_issuer(monkeypatch):
    monkeypatch.delenv("SHARED_ISSUER_URL", raising=False)
    monkeypatch.delenv("DAPIER_RESOURCE", raising=False)
    response = agent_api.route(
        {"requestContext": {"http": {"method": "GET", "path": "/api/agent/config"}}},
        "GET", "/api/agent/config")
    body = json.loads(response["body"])
    assert body["sign_in"] == "shared-issuer"
    assert body["issuer_url"] == ISSUER
    assert body["resource"] == RESOURCE
    assert body["cli_client_id"] == "dtc-cli"


def test_device_page_redirects_to_the_issuer(monkeypatch):
    from src.dapier.api import router

    monkeypatch.delenv("SHARED_ISSUER_URL", raising=False)
    response = router.handler({
        "requestContext": {"http": {"method": "GET", "path": "/device"}},
        "queryStringParameters": {"code": "BCDF-GHJK"},
    }, None)
    assert response["statusCode"] == 302
    assert response["headers"]["location"] == f"{ISSUER}/device?code=BCDF-GHJK"

    bare = router.handler({"requestContext": {"http": {"method": "GET", "path": "/device"}}}, None)
    assert bare["headers"]["location"] == f"{ISSUER}/device"
    # No Dapier pairing page or script is served any more.
    assert router._static("/assets/js/device.js") is None


# --- Legacy device sessions (issued before the switch) ----------------------

def test_resolve_rejects_unknown_and_expired_sessions(store):
    token, _ = device_sessions.create_session("Google_1", "op@x", table_ref=store)
    assert device_sessions.resolve(token, table_ref=store)["subject"] == "Google_1"
    assert device_sessions.resolve("dapd_unknown", table_ref=store) is None
    assert device_sessions.resolve("dap_", table_ref=store) is None

    session_pk = f"session#{device_sessions._hash(token)}"
    store.expire(session_pk)
    assert device_sessions.resolve(token, table_ref=store) is None



def test_refresh_rotates_and_blocks_replay(store):
    token, _ = device_sessions.create_session("Google_1", "op@x", table_ref=store)

    rotated = device_sessions.refresh(token, table_ref=store)
    assert rotated and rotated[0].startswith(device_sessions.PREFIX)
    assert device_sessions.resolve(rotated[0], table_ref=store)["subject"] == "Google_1"
    # The old token survives only its short grace window...
    assert device_sessions.resolve(token, table_ref=store) is not None
    # ...and can never rotate again (replay forks no second chain).
    assert device_sessions.refresh(token, table_ref=store) is None

    old_pk = f"session#{device_sessions._hash(token)}"
    store.expire(old_pk)
    assert device_sessions.resolve(token, table_ref=store) is None



def test_revoke_kills_the_session(store):
    token, _ = device_sessions.create_session("Google_1", "op@x", table_ref=store)

    assert device_sessions.revoke(token, table_ref=store) is True
    assert device_sessions.resolve(token, table_ref=store) is None
    assert device_sessions.revoke(token, table_ref=store) is False



def test_device_bearer_qualifies_as_operator(monkeypatch, store):
    monkeypatch.setenv("OPERATOR_EMAILS", "op@datatalks.club")
    token, _ = device_sessions.create_session("Google_1", "op@datatalks.club", table_ref=store)

    event = {"headers": {"authorization": f"Bearer {token}"}}
    subject, error = agent_api.authenticate(event)
    assert error is None
    assert agent_api._is_operator(event, subject) is True



def test_refresh_and_revoke_endpoints(monkeypatch, store):
    token, _ = device_sessions.create_session("Google_1", "op@x", table_ref=store)

    response = agent_api.route(
        _device_event("/api/agent/device/refresh"),
        "POST", "/api/agent/device/refresh",
    )
    assert response["statusCode"] == 401  # no bearer supplied

    event = _device_event("/api/agent/device/refresh")
    event["headers"] = {"authorization": f"Bearer {token}"}
    response = agent_api.route(event, "POST", "/api/agent/device/refresh")
    body = json.loads(response["body"])
    assert body["token"].startswith(device_sessions.PREFIX)
    assert device_sessions.resolve(body["token"], table_ref=store)

    event = _device_event("/api/agent/device/revoke")
    event["headers"] = {"authorization": f"Bearer {body['token']}"}
    response = agent_api.route(event, "POST", "/api/agent/device/revoke")
    assert json.loads(response["body"]) == {"revoked": True}
    assert device_sessions.resolve(body["token"], table_ref=store) is None



