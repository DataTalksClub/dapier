"""The CLI's local usage log and `dapier usage stats`.

Every invocation appends one JSON line to a local file; secrets never reach
it, a logging failure never changes a command's outcome, and nothing is sent
anywhere — `usage stats` reads the same file back.
"""

import importlib
import json
import socket
import stat
from datetime import datetime, timedelta, timezone

import pytest

from dapier_cli import api, commands, main, usagelog

# The commands package re-exports the function under the module's name.
usage_stats = importlib.import_module("dapier_cli.commands.usage_stats")

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N"


@pytest.fixture
def usage_log(monkeypatch, tmp_path):
    path = tmp_path / "state" / "dapier" / "usage.jsonl"
    monkeypatch.setenv("DAPIER_USAGE_LOG", "1")
    monkeypatch.setenv("DAPIER_USAGE_LOG_FILE", str(path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("DAPIER_API_URL", raising=False)
    return path


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def _signed_in(monkeypatch):
    monkeypatch.setattr(api.config, "load_session", lambda: {"access_token": "session-token"})
    monkeypatch.setattr(api.auth, "needs_refresh", lambda session: False)


def test_invocation_appends_one_structured_record(usage_log, monkeypatch, capsys):
    _signed_in(monkeypatch)
    monkeypatch.setattr(api, "_request", lambda *args, **kwargs: (
        200, {"messages": [{"id": "m1"}, {"id": "m2"}], "count": 2}))

    rc = main.main(["gmail", "search", "from:boss@example.com is:unread",
                    "--account", "me@example.com", "--max", "100", "--json"])

    assert rc == 0
    [record] = _records(usage_log)
    assert record["v"] == 1
    assert datetime.fromisoformat(record["ts"]).tzinfo is not None
    assert record["command"] == "gmail" and record["subcommand"] == "search"
    # Only what the caller chose: defaults and the command path stay out.
    assert record["args"] == {"account": "me@example.com", "json": True, "max": 100,
                              "query": "from:boss@example.com is:unread"}
    assert record["account"] == "me@example.com"
    assert record["ok"] is True and record["exit_code"] == 0
    assert record["error_class"] is None
    assert record["result_count"] == 2
    assert record["api_calls"] == 1
    assert isinstance(record["duration_ms"], int) and record["duration_ms"] >= 0
    # Owner-only, like the session store.
    assert stat.S_IMODE(usage_log.stat().st_mode) == 0o600
    # The session bearer is nowhere in the file.
    assert "session-token" not in usage_log.read_text()


def test_nested_subcommands_and_appending(usage_log, monkeypatch, capsys):
    monkeypatch.setattr(commands.api, "call", lambda *args, **kwargs: {"usage": []})
    monkeypatch.setattr(commands, "gmail_draft_send", lambda *args, **kwargs: 0)
    assert main.main(["usage"]) == 0
    assert main.main(["usage", "--months", "3"]) == 0
    main.main(["gmail", "draft", "send", "d1", "--account", "me@example.com"])
    first, second, third = _records(usage_log)
    assert (first["command"], first["subcommand"], first["args"]) == ("usage", None, {})
    assert second["args"] == {"months": 3}
    assert (third["command"], third["subcommand"]) == ("gmail", "draft send")


def test_api_errors_are_classified(usage_log, monkeypatch, capsys):
    _signed_in(monkeypatch)
    monkeypatch.setattr(api, "_request", lambda *args, **kwargs: (429, {"error": "slow down"}))
    assert main.main(["gmail", "accounts"]) == 5

    def timed_out(*args, **kwargs):
        raise api.ApiError("Request timed out while reading the API response after 3 attempts.")

    monkeypatch.setattr(api, "_request", timed_out)
    assert main.main(["gmail", "accounts"]) == 5

    throttled, timeout = _records(usage_log)
    assert throttled["ok"] is False and throttled["exit_code"] == 5
    assert throttled["error_class"] == "api_429" and throttled["http_status"] == 429
    assert throttled["error"] == "slow down"
    assert timeout["error_class"] == "api_timeout"
    assert timeout["api_calls"] == 1


def test_rejected_command_is_logged_with_scrubbed_argv(usage_log, capsys):
    with pytest.raises(SystemExit) as rejected:
        main.main(["gmail", "serch", "invoices", "--token", JWT, "--text", "hello there"])
    assert rejected.value.code == 2
    [record] = _records(usage_log)
    assert record["ok"] is False and record["error_class"] == "usage_error"
    assert record["command"] == "gmail" and record["subcommand"] is None
    assert record["argv"] == ["gmail", "serch", "invoices", "--token", "[REDACTED]",
                              "--text", "<11 chars>"]


def test_crash_and_nonzero_exit_are_logged(usage_log, monkeypatch, capsys):
    def boom(*args, **kwargs):
        raise RuntimeError(f"bad thing with {JWT}")

    monkeypatch.setattr(commands, "usage", boom)
    with pytest.raises(RuntimeError):
        main.main(["usage"])
    monkeypatch.setattr(commands, "usage", lambda *args, **kwargs: 2)
    assert main.main(["usage"]) == 2

    crash, failed = _records(usage_log)
    assert crash["error_class"] == "exception:RuntimeError" and crash["ok"] is False
    assert JWT not in crash["error"] and "[REDACTED]" in crash["error"]
    assert failed["error_class"] == "exit_2" and failed["exit_code"] == 2


def test_secrets_and_content_never_reach_the_log(usage_log, monkeypatch, capsys):
    seen = {}

    def fake_send(api_url, **kwargs):
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(commands, "gmail_send", fake_send)
    body = "the quarterly numbers are attached, password hunter2"
    main.main(["gmail", "send", "--to", "a@example.com", "--subject", "Q3 numbers",
               "--text", body, "--account", "me@example.com"])
    main.main(["--api-url", f"https://user:pw@api.example.test/?token={JWT}", "usage"])
    main.main(["connections", "list", "--", "curl", "-H", f"Authorization: Bearer {JWT}"])

    text = usage_log.read_text()
    for secret in (body, "hunter2", "Q3 numbers", JWT, "user:pw", "Authorization"):
        assert secret not in text
    send = _records(usage_log)[0]
    assert send["args"]["text"] == f"<{len(body)} chars>"
    assert send["args"]["subject"] == "<10 chars>"
    assert send["args"]["to"] == "a@example.com"
    # A child command after `--` is a program name and a count, nothing more.
    assert _records(usage_log)[2]["child"] == {"program": "curl", "argc": 2}


def test_redaction_rules():
    assert usagelog.scrub(f"Bearer {JWT}") == "[REDACTED]"
    assert usagelog.scrub("xoxb-123456789012-abcdefghij") == "[REDACTED]"
    assert usagelog.scrub("ya29.a0AfH6SMBx-abcdefghijk") == "[REDACTED]"
    assert usagelog.scrub("from:boss@example.com is:unread") == "from:boss@example.com is:unread"
    assert usagelog.scrub("word " * 100) == ("word " * 100)[:200] + "…(+300)"
    # Secret-named arguments are redacted whatever the value looks like, but
    # a path to a secret file is not the secret.
    assert usagelog._redact_value("client_secret", "short") == "[REDACTED]"
    assert usagelog._redact_value("--api-key", "short") == "[REDACTED]"
    assert usagelog._redact_value("token_file", "/home/me/tok.txt") == "/home/me/tok.txt"
    assert usagelog._redact_value("attach", ["a.pdf", JWT]) == ["a.pdf", "[REDACTED]"]
    assert usagelog.redact_argv(["x", f"--token={JWT}", "--max", "5", "-1"]) == [
        "x", "--token=[REDACTED]", "--max", "5", "-1"]


def test_logging_failure_never_breaks_the_command(usage_log, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(commands.api, "call", lambda *args, **kwargs: {"usage": []})
    # The log location is unusable: its parent is a regular file.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setenv("DAPIER_USAGE_LOG_FILE", str(blocker / "dapier" / "usage.jsonl"))
    assert main.main(["usage"]) == 0

    # Every logging entry point failing outright changes nothing either.
    def explode(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setenv("DAPIER_USAGE_LOG_FILE", str(usage_log))
    for name in ("_append", "command_path", "redact_args", "result_count"):
        monkeypatch.setattr(usagelog, name, explode)
    assert main.main(["usage"]) == 0
    with pytest.raises(SystemExit):
        main.main(["no-such-command"])
    assert "No task usage recorded" in capsys.readouterr().out
    assert not usage_log.exists()


def test_logging_can_be_switched_off(usage_log, monkeypatch, capsys):
    monkeypatch.setenv("DAPIER_USAGE_LOG", "0")
    monkeypatch.setattr(commands.api, "call", lambda *args, **kwargs: {"usage": []})
    assert main.main(["usage"]) == 0
    assert not usage_log.exists()


def test_default_location_is_the_xdg_state_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("DAPIER_USAGE_LOG_FILE", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert usagelog.log_file() == tmp_path / "dapier" / "usage.jsonl"
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert usagelog.log_file() == tmp_path / ".local" / "state" / "dapier" / "usage.jsonl"


def test_log_rolls_over_when_large(usage_log, monkeypatch, capsys):
    monkeypatch.setattr(usagelog, "MAX_BYTES", 200)
    monkeypatch.setattr(commands.api, "call", lambda *args, **kwargs: {"usage": []})
    for _ in range(4):
        main.main(["usage"])
    rolled = usage_log.with_name("usage.jsonl.1")
    assert rolled.exists()
    assert len(_records(usage_log)) + len(_records(rolled)) <= 4
    # Reading back covers the rolled file too, oldest first.
    stamps = [record["ts"] for record in usagelog.read_records()]
    assert stamps == sorted(stamps) and len(stamps) >= 2


def test_logging_and_stats_never_open_a_socket(usage_log, monkeypatch, capsys):
    def no_network(*args, **kwargs):
        raise AssertionError("usage logging must not touch the network")

    monkeypatch.setattr(commands.api, "call", lambda *args, **kwargs: {"usage": []})
    main.main(["usage"])
    monkeypatch.setattr(commands.api, "call", no_network)
    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    assert main.main(["usage", "stats"]) == 0
    assert main.main(["usage", "stats", "--json"]) == 0
    assert len(_records(usage_log)) == 3


def test_query_shapes():
    shape = usage_stats.query_shape
    assert shape('from:boss@x.com is:unread newer_than:7d invoice q3 "big deal"') == \
        'from:<v> is:unread newer_than:<n>d <term> "<phrase>"'
    assert shape("from:a@b.c is:unread newer_than:30d other words") == \
        "from:<v> is:unread newer_than:<n>d <term>"
    assert shape("after:2026/12/01 -label:spam has:attachment OR subject:(a b)") == \
        "after:<date> -label:spam has:attachment OR subject:<v>"
    assert shape("") == "<empty>"


def _record(command, sub=None, ok=True, ms=100, days_ago=0, **extra):
    ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="milliseconds")
    record = {"v": 1, "ts": ts, "command": command, "subcommand": sub, "args": {},
              "account": None, "duration_ms": ms, "ok": ok, "exit_code": 0 if ok else 5,
              "error_class": None if ok else "api_timeout", "result_count": None}
    record.update(extra)
    return record


def _write(path, records, garbage=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record) for record in records]
    if garbage:
        lines.insert(1, "{not json")
        lines.append("[1, 2]")
    path.write_text("\n".join(lines) + "\n")


def test_stats_aggregates(usage_log, capsys):
    search = {"account": "me@example.com", "max": 100}
    _write(usage_log, [
        _record("gmail", "search", ms=900, result_count=20, account="me@example.com",
                args={**search, "query": "from:a@b.c is:unread"}),
        _record("gmail", "search", ms=1100, result_count=40, account="me@example.com",
                args={**search, "query": "from:z@y.x is:unread"}),
        _record("gmail", "search", ok=False, ms=61000, account="orin@example.com",
                args={**search, "query": "invoice"}, api_ms=60900),
        _record("gmail", "accounts", ms=300, result_count=3),
        _record("usage", ms=50, days_ago=90),
    ], garbage=True)

    assert main.main(["usage", "stats", "--json", "--days", "30"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["log_file"] == str(usage_log)
    assert stats["total"] == 4 and stats["errors"] == 1 and stats["error_rate"] == 0.25
    top = stats["top_commands"][0]
    assert top == {"command": "gmail search", "calls": 3, "errors": 1, "error_rate": 0.3333,
                   "p50_ms": 1100, "p95_ms": 61000, "max_ms": 61000, "avg_results": 30.0}
    assert stats["query_shapes"][0] == {"command": "gmail search",
                                        "shape": "from:<v> is:unread", "calls": 2}
    assert stats["command_shapes"][0] == {"shape": "gmail search --account --max --query",
                                          "calls": 3}
    assert stats["error_classes"] == [{"error_class": "api_timeout", "calls": 1,
                                       "commands": {"gmail search": 1}}]
    assert [row["command"] for row in stats["error_rates"]] == ["gmail search"]
    assert stats["accounts"][0] == {"account": "me@example.com", "calls": 2}
    assert stats["slow_count"] == 1
    assert stats["slow_calls"][0]["duration_ms"] == 61000
    assert stats["slow_calls"][0]["error_class"] == "api_timeout"

    # --days 0 reads everything, including the 90-day-old record.
    assert main.main(["usage", "stats", "--json", "--days", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] >= 5


def test_stats_text_output(usage_log, capsys):
    _write(usage_log, [
        _record("gmail", "search", ms=900, result_count=20,
                args={"query": "from:a@b.c is:unread", "account": "me@example.com"},
                account="me@example.com"),
        _record("gmail", "search", ok=False, ms=61000, args={"query": "invoice"}),
    ])
    assert main.main(["usage", "stats", "--slow-ms", "2000"]) == 0
    out = capsys.readouterr().out
    assert f"Usage log: {usage_log}" in out
    assert "2 invocations (last 30 days" in out and "1 failed (50%)" in out
    for heading in ("Top commands", "Common command shapes", "Common query shapes",
                    "Accounts", "Errors", "Error rates", "Slow calls (>= 2.0s): 1"):
        assert heading in out
    assert "gmail search: from:<v> is:unread" in out
    assert "api_timeout" in out and "61.0s" in out


def test_stats_with_no_log(usage_log, capsys):
    assert main.main(["usage", "stats"]) == 0
    out = capsys.readouterr().out
    assert "No CLI invocations recorded" in out
    # The stats call itself is an invocation and is logged.
    assert _records(usage_log)[0]["subcommand"] == "stats"


def test_test_runs_never_write_the_real_log(monkeypatch, tmp_path, capsys):
    # Plugin test lanes have no fixture switching the log off: under pytest
    # it stays off unless a test names its own file.
    monkeypatch.delenv("DAPIER_USAGE_LOG", raising=False)
    monkeypatch.delenv("DAPIER_USAGE_LOG_FILE", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(commands.api, "call", lambda *args, **kwargs: {"usage": []})
    assert usagelog.enabled() is False
    assert main.main(["usage"]) == 0
    assert not (tmp_path / "dapier").exists()
