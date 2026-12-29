"""The parts of the PostgreSQL store that CI can check without a database."""

import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PACKAGE = ROOT / "src/dapier/postgres"


def application():
    for top in ("src", "plugins"):
        for path in (ROOT / top).rglob("*.py"):
            if PACKAGE not in path.parents and "tests" not in path.parts:
                yield path, path.read_text(encoding="utf-8")


def test_the_lambda_code_never_needs_the_postgresql_driver():
    pattern = re.compile(r"^\s*(?:from|import)\s+(?:psycopg|\S*\bpostgres\b)|import\s+postgres\b", re.MULTILINE)
    assert [str(path) for path, text in application() if pattern.search(text)] == []


def test_every_table_the_application_names_exists_in_postgresql():
    pytest.importorskip("psycopg")
    from src.dapier.postgres import KEYS, setting

    used = {name for _, text in application()
            for name in re.findall(r"""\btable\(\s*["']([A-Z_]+_TABLE)["']""", text)}
    assert len(used) > 5
    assert used <= {setting(source) for source in KEYS}


def test_install_selects_the_store_and_names_every_table(monkeypatch):
    pytest.importorskip("psycopg")
    from src.dapier import postgres, store
    from src.dapier.postgres.credentials import CredentialError

    monkeypatch.setattr(store, "_factory", None)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    postgres.install(None, connect=lambda: pytest.fail("no call may reach the database"))
    assert store.table("TRIGGER_INBOX_TABLE").source == "TriggerInboxTable"
    # Without a key the credentials table refuses. It never stores plain text.
    with pytest.raises(CredentialError):
        store.table("CREDENTIALS_TABLE").put_item(Item={"credential_id": "x", "version": 1, "value": {}})
