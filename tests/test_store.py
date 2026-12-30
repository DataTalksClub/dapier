from pathlib import Path
import re

import boto3
import pytest

from src.dapier.triggers import poll_triggers, schedule_triggers
from src.dapier import store
from src.dapier.auth import actors, api_tokens, device_sessions
from src.dapier.connections import credentials
from src.dapier.connections.providers import oauth_clients


class Factory:
    def __init__(self, label):
        self.label = label

    def Table(self, name):
        return f"{self.label}:{name}"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("DAPIER_STORE", raising=False)
    monkeypatch.setattr(store, "_factory", None)
    monkeypatch.setattr(store, "_queue", None)
    monkeypatch.setattr(store, "_metrics", None)
    monkeypatch.setattr(boto3, "resource", lambda name: Factory(name))
    for setting in ("CREDENTIALS_TABLE", "API_TOKENS_TABLE", "DEVICE_SESSIONS_TABLE"):
        monkeypatch.setenv(setting, setting.lower())


def tables():
    return [credentials._table(), api_tokens.table(), device_sessions.table(), actors._bindings_table(None)]


NAMES = ["credentials_table", "api_tokens_table", "device_sessions_table", "device_sessions_table"]


def test_dynamodb_is_the_default():
    assert tables() == [f"dynamodb:{name}" for name in NAMES]


def test_postgres_is_used_only_when_selected_and_installed(monkeypatch):
    with pytest.raises(RuntimeError):
        store.use(Factory("pg"))
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    with pytest.raises(RuntimeError, match="not installed"):
        credentials._table()
    store.use(Factory("pg"))
    assert tables() == [f"pg:{name}" for name in NAMES]


def test_an_unknown_store_never_falls_back(monkeypatch):
    monkeypatch.setenv("DAPIER_STORE", "postgre")
    with pytest.raises(RuntimeError):
        credentials._table()


def test_the_shared_oauth_client_follows_the_store(monkeypatch):
    class Table:
        def get_item(self, *, Key):
            return {"Item": {"value": {"client_id": "pg", "client_secret": Key["credential_id"]}}}

    monkeypatch.delenv("DAPIER_SKIP_CONFIG_DB", raising=False)
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    store.use(type("Pg", (), {"Table": lambda self, name: Table()})())
    oauth_clients.invalidate_cache()
    try:
        assert oauth_clients.get("google") == ("pg", "oauth-client#google")
    finally:
        oauth_clients.invalidate_cache()


def test_no_module_opens_a_dynamodb_table_itself():
    root = Path(__file__).parent.parent
    files = [*(root / "src").rglob("*.py"), *(root / "plugins").rglob("*.py")]
    # The backup docstring shows a restore script that runs outside the application.
    allowed = {root / "src/dapier/store.py", root / "src/dapier/backup.py"}
    assert [str(path.relative_to(root)) for path in files
            if "tests" not in path.parts and path not in allowed and "boto3.resource(" in path.read_text(encoding="utf-8")] == []


def test_the_store_itself_serves_reads_that_span_keys(monkeypatch):
    assert store.database().label == "dynamodb"
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    with pytest.raises(RuntimeError, match="not installed"):
        store.database()


def test_no_module_sends_to_the_queue_itself():
    root = Path(__file__).parent.parent
    files = [*(root / "src").rglob("*.py"), *(root / "plugins").rglob("*.py")]
    assert [str(path.relative_to(root)) for path in files
            if "tests" not in path.parts and path not in (root / "src/dapier/store.py", root / "src/dapier/postgres/bridge.py")
            and re.search(r"""client\(\s*["']sqs""", path.read_text(encoding="utf-8"))] == []


def test_the_queue_is_sqs_unless_postgresql_is_installed(monkeypatch):
    monkeypatch.setattr("boto3.client", lambda name: f"client {name}")
    assert store.queue() == "client sqs"
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    with pytest.raises(RuntimeError, match="not installed"):
        store.queue()
    with pytest.raises(RuntimeError, match="not installed"):
        store.metrics()
    queue, metrics = object(), object()
    store.use(object(), queue, metrics)
    assert store.queue() is queue and store.metrics() is metrics


def test_only_the_store_makes_a_metrics_client(monkeypatch):
    monkeypatch.setattr("boto3.client", lambda name: f"client {name}")
    assert store.metrics() == "client cloudwatch"
    root = Path(__file__).parent.parent
    assert [path.name for path in (root / "src").rglob("*.py") if path.name != "store.py"
            and re.search(r"""client\(["']cloudwatch""", path.read_text(encoding="utf-8"))] == []


@pytest.mark.parametrize("module", [schedule_triggers, poll_triggers])
def test_a_trigger_in_postgresql_needs_no_eventbridge_rule(monkeypatch, module):
    calls = []
    monkeypatch.setattr("boto3.client", lambda name: calls.append(name))
    monkeypatch.setenv("DAPIER_STORE", "postgres")
    item = {"schedule_id": "s", "poll_id": "s", "expression": "cron(0 9 ? * MON *)"}
    module.sync_rule(item)
    module.remove_rule("s")
    assert calls == []
    # EventBridge refuses these on save. The scheduler could never fire them.
    for expression in ("cron(0 99 * * ? *)", "cron(0 9 ? * MON * Europe/Berlin)", "rate(0 minutes)"):
        with pytest.raises(module.TriggerError):
            module.sync_rule({**item, "expression": expression})
