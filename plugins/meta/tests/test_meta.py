"""Exercise Meta through the registered HTTP routes and CLI parser."""

import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from dapier_cli import main as cli
from src.dapier.api import agent, discovery
from src.dapier.api.admin.dispatch import _route_google
from src.dapier.connections import credentials
from src.dapier.plugins import load_all

from plugins.meta import plugin

TOKEN = "fixture-token-never-printed"
HASH = "A" * 64
ACCOUNT = "act_123"
CAMPAIGN = {"name": "Buildcamp", "objective": "OUTCOME_TRAFFIC", "special_ad_categories": []}
ADSET = {"name": "Graduate seed", "campaign_id": "234", "billing_event": "IMPRESSIONS",
         "optimization_goal": "LINK_CLICKS", "targeting": {"custom_audiences": [{"id": "456"}]}}
AD = {"name": "Buildcamp link", "adset_id": "345", "creative": {"creative_id": "567"}}


@pytest.fixture
def graph(monkeypatch):
    monkeypatch.setattr(credentials, "get_credential", Mock(return_value={
        "token": TOKEN, "app_secret": "ab" * 16,
    }))
    monkeypatch.setattr(agent, "require_operator", Mock(return_value=("operator", None)))
    monkeypatch.setattr(agent.audit, "emit", Mock())
    conn = Mock()
    monkeypatch.setattr(plugin.http.client, "HTTPSConnection", Mock(return_value=conn))
    return conn


def _reply(data, status=200):
    response = Mock(status=status)
    response.read.return_value = json.dumps(data).encode()
    return response


def _call(action, method="GET", /, admin=False, **params):
    event = {"body": json.dumps(params)} if method == "POST" else {"queryStringParameters": params}
    if admin:
        response = _route_google(event, method, f"/api/admin/meta/{action}", {"role": "operator"}, "op")
    else:
        response = agent.route(event, method, f"/api/agent/meta/{action}")
    return response["statusCode"], json.loads(response["body"])


def test_plugin_connection_and_live_identity_path(graph, monkeypatch):
    assert "meta" in load_all()
    monkeypatch.delenv("CONNECTIONS_TABLE", raising=False)
    who = {"id": "666", "name": "Dapier"}
    account = {"id": ACCOUNT, "name": "Buildcamp", "business": {"name": "ASL", "id": "777"}}
    graph.getresponse.side_effect = [
        _reply(who), _reply({"data": [account]}), _reply(who), _reply({"data": [account]}),
    ]
    assert _call("whoami") == (200, {**who, "accounts": [account], "after": None})
    status, verdict = discovery.test_connection("meta")
    assert status == 200 and verdict["ok"]
    assert verdict["identity"]["accounts"] == [account]
    assert "Buildcamp (ASL)" in verdict["detail"]
    assert credentials.get_credential.call_count == 2  # one snapshot per verification
    assert graph.request.call_args_list[0].args[1].startswith("/v26.0/me?")
    assert graph.request.call_args_list[1].args[1].startswith("/v26.0/me/adaccounts?")
    assert graph.request.call_args.kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert len(parse_qs(urlsplit(graph.request.call_args.args[1]).query)["appsecret_proof"][0]) == 64


@pytest.mark.parametrize(("action", "edge"), [
    ("accounts", "me/adaccounts"), ("datasets", "act_123/adspixels"),
    ("campaigns", "act_123/campaigns"), ("adsets", "act_123/adsets"),
    ("ads", "act_123/ads"), ("audiences", "act_123/customaudiences"),
])
def test_listing_uses_cursor_without_returning_paging_urls(graph, action, edge):
    graph.getresponse.return_value = _reply({
        "data": [{"id": "123", "name": "Buildcamp"}],
        "paging": {"next": f"https://graph.facebook.com/?access_token={TOKEN}",
                   "cursors": {"after": "cursor"}},
    })
    params = {} if action == "accounts" else {"ad_account_id": "123"}
    assert _call(action, **params, after="prior", limit="10") == (
        200, {"data": [{"id": "123", "name": "Buildcamp"}], "after": "cursor"}
    )
    verb, url = graph.request.call_args.args
    assert (verb, urlsplit(url).path) == ("GET", f"/v26.0/{edge}")
    query = parse_qs(urlsplit(url).query)
    assert query["after"] == ["prior"]
    assert query["limit"] == ["10"]


@pytest.mark.parametrize(("action", "payload"), [("campaigns", CAMPAIGN), ("adsets", ADSET), ("ads", AD)])
def test_creates_are_paused_and_operator_gate_runs_for_both_surfaces(graph, action, payload):
    graph.getresponse.return_value = _reply({"id": "999"})
    for admin in (False, True):
        assert _call(action, "POST", admin=admin, ad_account_id=ACCOUNT, **payload) == (200, {"id": "999"})
        verb, url = graph.request.call_args.args
        assert (verb, url) == ("POST", f"/v26.0/{ACCOUNT}/{action}")
        assert parse_qs(graph.request.call_args.kwargs["body"].decode())["status"] == ["PAUSED"]
        assert agent.require_operator.call_args.args[1] == f"meta.{action}"
    assert agent.require_operator.call_args.args[0]["_console_google_subject"] == "op"
    graph.reset_mock()
    for bad in ({"status": "ACTIVE"}, {"method": "DELETE"}, {"access_token": "untrusted"}):
        assert _call(action, "POST", ad_account_id=ACCOUNT, **payload, **bad)[0] == 400
    graph.request.assert_not_called()


def test_create_and_add_audience_hashes(graph):
    graph.getresponse.side_effect = [
        _reply({"id": "456"}),
        _reply({"num_received": 1, "num_invalid_entries": 0, "invalid_entry_samples": [HASH]}),
    ]
    assert _call("audiences", "POST", ad_account_id=ACCOUNT,
                 name="Graduates", customer_file_source="USER_PROVIDED_ONLY") == (200, {"id": "456"})
    assert graph.request.call_args.args == ("POST", "/v26.0/act_123/customaudiences")
    assert parse_qs(graph.request.call_args.kwargs["body"].decode())["subtype"] == ["CUSTOM"]
    assert _call("audience-upload", "POST", audience_id="456", hashes=[HASH]) == (
        200, {"audience_id": "456", "num_received": 1, "num_invalid_entries": 0}
    )
    assert graph.request.call_args.args == ("POST", "/v26.0/456/users")
    form = parse_qs(graph.request.call_args.kwargs["body"].decode())
    assert json.loads(form["payload"][0]) == {"schema": "EMAIL_SHA256", "data": [[HASH.lower()]]}
    session = json.loads(form["session"][0])
    assert session["batch_seq"] == session["estimated_num_total"] == 1
    assert session["last_batch_flag"] is True


def test_rejects_bad_input_without_contacting_graph(graph):
    status, data = _call("audience-upload", "POST", audience_id="456", hashes=["person@example.org"])
    assert status == 400 and "person@example.org" not in repr(data)
    assert _call("ads", ad_account_id="act_1/ads")[0] == 400
    assert _call("accounts", limit="1000")[0] == 400
    assert _call("ads", "PATCH")[0] == 404
    graph.request.assert_not_called()


def test_api_uses_operator_gate_before_audience_data(graph):
    agent.require_operator.return_value = None, {"statusCode": 403, "body": '{"error":"Forbidden"}'}
    assert _call("audience-upload", "POST", audience_id="456", hashes=[HASH])[0] == 403
    graph.request.assert_not_called()
    credentials.get_credential.assert_not_called()


def test_meta_error_omits_raw_provider_body(graph):
    graph.getresponse.return_value = _reply({"error": {
        "code": 190, "error_subcode": 463, "message": f"{TOKEN} {HASH}",
    }}, 400)
    status, data = _call("whoami")
    assert status == 502 and "190" in data["error"] and "463" in data["error"]
    assert TOKEN not in repr(data) and HASH not in repr(data)


def test_missing_credential_returns_setup_hint(graph):
    credentials.get_credential.side_effect = KeyError("meta")
    assert _call("whoami") == (400, {"error":
        "Set the Meta credential in Credentials or with dapier credentials set meta"})
    graph.request.assert_not_called()


@pytest.mark.parametrize("with_proof", [False, True])
def test_cli_credential_write_is_write_only(tmp_path, monkeypatch, capsys, with_proof):
    store = Mock()
    monkeypatch.setattr(credentials, "put_credential", store)
    api = Mock(side_effect=lambda _, method, path, body, **kw: credentials.api_save_credential("meta", body)[1])
    monkeypatch.setattr("dapier_cli.api.call", api)
    path = tmp_path / "secret"
    payload = {"token": TOKEN}
    if with_proof:
        payload["app_secret"] = "ab" * 16
    path.write_text(json.dumps(payload) if with_proof else TOKEN)
    assert cli.main(["credentials", "set", "meta", "--file", str(path)]) == 0
    assert api.call_args.args[1:3] == ("PUT", "/api/agent/credentials/meta")
    store.assert_called_once_with("meta", payload, provider="meta")
    assert TOKEN not in capsys.readouterr().out


def test_cli_upload_and_create_use_the_print_free_file_inputs(tmp_path, monkeypatch, capsys):
    api = Mock(return_value={"id": "999"})
    monkeypatch.setattr("dapier_cli.api.call", api)
    file = tmp_path / "hashes"
    file.write_text(f"{HASH}\n\n")
    assert cli.main(["meta", "upload-audience", "--audience-id", "456", "--file", str(file)]) == 0
    assert api.call_args.args[1:] == ("POST", "/api/agent/meta/audience-upload")
    assert api.call_args.kwargs["body"] == {"audience_id": "456", "hashes": [HASH]}
    assert HASH not in capsys.readouterr().out
    file.write_text(json.dumps(AD))
    assert cli.main(["meta", "create-ad", "--ad-account-id", ACCOUNT, "--file", str(file)]) == 0
    assert api.call_args.args[1:] == ("POST", "/api/agent/meta/ads")
    assert api.call_args.kwargs["body"] == {"ad_account_id": ACCOUNT, **AD}


def test_cli_list_passes_account_and_cursor(monkeypatch):
    api = Mock(return_value={"data": []})
    monkeypatch.setattr("dapier_cli.api.call", api)
    assert cli.main(["meta", "datasets", "--ad-account-id", ACCOUNT, "--after", "next+/"]) == 0
    assert api.call_args.args[1:] == ("GET", "/api/agent/meta/datasets?after=next%2B%2F&ad_account_id=act_123")
