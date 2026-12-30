"""The API's synchronous worker calls over the local socket, on synthetic rows."""

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import boto3
import pytest

pytest.importorskip("psycopg")
pytest.importorskip("cryptography")

from src.dapier import store
from src.dapier.connections import credentials
from src.dapier.connectors import ai
from src.dapier.engine import rpc_socket, runtime_rpc
from src.dapier.postgres import worker, worker_calls
from tools.pg_rehearsal import staging
from tools.pg_rehearsal.scratch import install_access
from src.dapier.postgres.credentials import CredentialDynamo, create_key_file, load_codec

ADAPTER = "tools.pg_rehearsal.test_rpc_service"
DATABASE = "dapier_service_rehearsal"
WORKER = "dapier_worker_rehearsal"
JWT, BEARER = "synthetic-identity-token", "synthetic-anthropic-bearer"
CONFIG = {"auth_type": "anthropic_oidc", "base_url": "https://api.anthropic.com/v1", "model": "synthetic-model",
          "federation_rule_id": "rule", "organization_id": "org", "service_account_id": "account",
          "workspace_id": "workspace"}


def install(connection):
    """Staging adapter in the isolated job: a fake STS and a fake Anthropic."""
    from plugins.llm import plugin

    def exchange(method, url, *, headers, body=None, timeout=25):
        assert url.endswith("/oauth/token") and json.loads(body)["assertion"] == JWT
        return 200, json.dumps({"access_token": BEARER, "expires_in": 600}).encode()

    def complete(url, payload, headers, timeout):
        prompt = json.loads(payload)["messages"][-1]["content"]
        assert BEARER in json.dumps(headers)
        if prompt == "hang":
            time.sleep(20)
        if prompt == "crash":
            os.kill(os.getpid(), signal.SIGKILL)
        if prompt == "network":
            socket.socket()
        if prompt == "who am i":
            prompt, = connection.execute("SELECT current_user::text").fetchone()
        return 200, json.dumps({"model": "synthetic-model", "choices": [{"message": {"content": f"echo {prompt}"}}],
                                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()

    plugin.transport = exchange
    ai._default_transport = complete
    return {"sts": SimpleNamespace(get_web_identity_token=lambda **_: {"WebIdentityToken": JWT})}


@pytest.fixture
def codec(tmp_path, monkeypatch):
    if (os.getenv("PGDATABASE") != DATABASE or os.getenv("PGHOST") != "127.0.0.1"
            or os.getenv("PGPORT") != "55605"):
        pytest.skip("load the dedicated service rehearsal database environment")
    create_key_file(tmp_path / "keys", "k1")
    codec = load_codec(tmp_path / "keys")
    with worker.connect() as connection:
        connection.execute("DELETE FROM dapier_v1.items")
    dynamo = CredentialDynamo(worker.connect, codec)
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    monkeypatch.setattr(store, "_factory", None)
    store.use(dynamo)
    monkeypatch.setattr(boto3, "resource", lambda name: dynamo)
    monkeypatch.setenv("CREDENTIALS_TABLE", "CredentialsTable")
    monkeypatch.setenv("CONNECTIONS_TABLE", "ConnectionsTable")
    credentials.put_credential("oauth#llm", CONFIG, provider="llm")
    dynamo.Table("ConnectionsTable").put_item(Item={
        "connection_id": "llm", "provider": "llm", "status": "connected", "credential_id": "oauth#llm",
        "provider_account_id": "workspace"})
    return codec


@pytest.fixture
def start(codec, tmp_path, monkeypatch):
    path = tmp_path / "rpc"
    # Both switches are set for the service too: it must not call itself.
    monkeypatch.setenv("WORKER_RPC_SOCKET", str(path))
    monkeypatch.setenv("WORKER_FUNCTION_ARN", "must-not-be-used")
    pids = []

    def run(**options):
        listener = worker_calls.listen(path)
        options = {"allowed_uids": [os.getuid()], "adapter": ADAPTER, "codec": codec, **options}
        pid = os.fork()
        if pid == 0:
            try:
                staging.calls(listener, **options).run()
            except BaseException:
                os._exit(1)
            os._exit(0)
        listener.close()
        pids.append(pid)
        return pid

    yield run
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass


def ask(prompt, **options):
    return ai.run_ai_complete({"type": "ai_complete", "connection_id": "llm", "prompt": prompt, **options}, {},
                              workflow_id="connection-test", usage_context="connection-test")


def raw(event):
    return rpc_socket.request(os.environ["WORKER_RPC_SOCKET"], json.dumps(event).encode(), timeout=10)


def test_the_api_reaches_the_worker_for_all_three_operations(start):
    from plugins.llm import plugin

    start()
    connection = {"provider": "llm", "connection_id": "llm", "status": "connected", "credential_id": "oauth#llm",
                  "provider_account_id": "workspace"}
    assert ask("hello")["text"] == "echo hello"
    result = plugin.test_connection(connection)
    assert result["ok"] and result["reply"].startswith("echo")
    token, info = plugin.issue_token(connection, CONFIG)
    assert token == BEARER and info["provider_account_id"] == "workspace"
    with worker.connect() as database:
        stored, = database.execute("SELECT string_agg(item::text, '') FROM dapier_v1.items").fetchone()
    assert JWT not in stored and BEARER not in stored and "federation_rule_id" not in stored


@pytest.mark.parametrize("event", [
    {}, [], "text", {"dapier_rpc": "delete-everything"}, {"dapier_rpc": ["action"]},
    {"trigger": "schedule", "schedule_id": "s"}, {"Records": [{"body": "{}"}]},
    {"dapier_rpc": "action", "Records": []},
])
def test_only_the_three_operations_are_accepted(start, event):
    start()
    assert raw(event) == worker_calls.UNKNOWN


def test_another_user_gets_no_answer(start):
    start(allowed_uids=[os.getuid() + 1])
    with pytest.raises(ConnectionError):
        raw({"dapier_rpc": "connection-token", "connection_id": "llm"})


@pytest.mark.parametrize("prompt", ["crash", "hang", "network"])
def test_one_failed_request_does_not_stop_the_service(start, prompt):
    start(timeout=1.5)
    before = time.monotonic()
    with pytest.raises(Exception):
        ask(prompt)
    assert time.monotonic() - before < 8
    assert ask("after")["text"] == "echo after"


def test_requests_wait_for_a_free_slot_and_a_stop_drains(start):
    from concurrent.futures import ThreadPoolExecutor

    pid = start(jobs=2)
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda n: ask(f"n{n}")["text"], range(8)))
    assert replies == [f"echo n{n}" for n in range(8)]
    with ThreadPoolExecutor(1) as pool:
        last = pool.submit(ask, "last")
        time.sleep(0.15)
        os.kill(pid, signal.SIGTERM)
        assert last.result(10)["text"] == "echo last"
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0


def test_callers_wait_while_the_service_is_replaced(start):
    from concurrent.futures import ThreadPoolExecutor

    pid = start(jobs=1)
    with ThreadPoolExecutor(8) as pool:
        early = [pool.submit(ask, f"n{n}") for n in range(4)]  # One runs, three wait in the backlog.
        time.sleep(0.15)
        os.kill(pid, signal.SIGTERM)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        late = [pool.submit(ask, f"n{n}") for n in range(4, 8)]
        time.sleep(0.3)
        assert not any(reply.done() for reply in late)
        start()
        assert [reply.result(15)["text"] for reply in early + late] == [f"echo n{n}" for n in range(8)]


def test_the_socket_is_private_and_never_taken_from_a_live_service(tmp_path):
    path = tmp_path / "rpc"
    first = worker_calls.listen(path)
    assert path.stat().st_mode & 0o777 == 0o660
    with pytest.raises(RuntimeError, match="running"):
        worker_calls.listen(path)
    first.close()
    worker_calls.listen(path).close()
    path.unlink()
    path.write_text("a file")
    with pytest.raises(RuntimeError, match="not a socket"):
        worker_calls.listen(path)
    assert path.read_text() == "a file"


def test_an_oversized_request_is_refused_before_it_is_read(start):
    start()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(os.environ["WORKER_RPC_SOCKET"])
        connection.sendall(rpc_socket.LENGTH.pack(rpc_socket.MAX_BYTES + 1))
        assert json.loads(rpc_socket.receive(connection)) == worker_calls.FAILED


def command(module, *options, **environment):
    return subprocess.Popen([sys.executable, "-m", "tools.pg_rehearsal.staging", module, "--adapter", ADAPTER, *map(str, options)],
                            env={**os.environ, **environment}, stderr=subprocess.PIPE, text=True)


def test_the_real_command_serves_under_the_restricted_database_role(codec, tmp_path, monkeypatch):
    with worker.connect() as database:
        if database.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (WORKER,)).fetchone() is None:
            pytest.skip("requires the worker rehearsal role")
        for name in ("service.sql", "expiry.sql"):
            database.execute((Path(__file__).parent / name).read_text())
        install_access(database, "worker")
    path = tmp_path / "rpc"
    monkeypatch.setenv("WORKER_RPC_SOCKET", str(path))
    process = command("worker_calls", "--socket", path, "--allow-uid", os.getuid(), "--key-file", tmp_path / "keys",
                      PGOPTIONS=f"-c role={WORKER}")
    try:
        deadline = time.monotonic() + 20
        while not path.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ask("hello")["text"] == "echo hello"
        assert ask("who am i")["text"] == f"echo {WORKER}"
        process.terminate()
        assert process.wait(10) == 0
    finally:
        process.kill()
        process.communicate()


@pytest.mark.parametrize("module", ["worker_calls", "worker"])
def test_a_wrong_key_stops_the_service_at_start(codec, tmp_path, module):
    create_key_file(tmp_path / "other", "k1")
    options = {"worker_calls": ["--socket", tmp_path / "rpc", "--allow-uid", os.getuid()],
               "worker": ["--health-file", tmp_path / "health.json"]}[module]
    process = command(module, "--key-file", tmp_path / "other", *options)
    try:
        _, errors = process.communicate(timeout=30)
    finally:
        process.kill()
    assert process.returncode == 1 and "1 of 1 credentials cannot be opened" in errors
    assert not (tmp_path / "rpc").exists()
