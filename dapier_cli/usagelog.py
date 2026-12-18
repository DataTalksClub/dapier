"""Local usage log for the dapier CLI: one JSON line per invocation.

The log answers "how is the CLI actually used" — which commands, flags and
query shapes run, how long they take, how often they fail — so the CLI can
be tuned from real usage. It is a plain file on this machine and nothing in
this module opens a socket: records are only ever read back by
``dapier usage stats``.

Location: ``$DAPIER_USAGE_LOG_FILE``, else ``$XDG_STATE_HOME/dapier/usage.jsonl``
(``~/.local/state/dapier/usage.jsonl``). ``DAPIER_USAGE_LOG=0`` turns it off.
The file is owner-only, appended with a single write per record (concurrent
invocations never interleave lines), and rolled to ``usage.jsonl.1`` once it
passes MAX_BYTES.

Secrets never reach the log: values of secret-named arguments and anything
shaped like a token are replaced with ``[REDACTED]``, free-text content
(message bodies, payloads, subjects) is recorded as a length only, and a
child command after ``--`` is recorded as its program name and argument
count. Logging is best-effort by contract — every entry point swallows its
own failures, so a full disk or a read-only home never breaks a command.
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
MAX_BYTES = 20 * 1024 * 1024
MAX_VALUE_CHARS = 200
REDACTED = "[REDACTED]"

# Argument names whose value is a secret wherever it appears.
_SECRET_NAME = re.compile(
    r"token|secret|password|passwd|authorization|bearer|credential|api[_-]?key|private[_-]?key|cookie",
    re.I)
# Path-valued arguments named after the secret they point at: the path is
# not the secret, and which file an agent passes is useful.
_PATH_SUFFIX = re.compile(r"(_file|_path|_dir)$", re.I)
# Arguments that carry free text or payloads: record the size, not the text.
_CONTENT_NAMES = frozenset((
    "text", "html", "data", "event", "value", "param", "set", "note",
    "description", "summary", "subject", "title", "alt_text", "replace",
    "find", "body", "message", "content",
))
# Values that are tokens whatever the argument is called.
_SECRET_VALUE = re.compile(
    r"eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+){1,2}"  # JWT, signature included
    r"|ya29\.[A-Za-z0-9_-]{10,}"                    # Google access token
    r"|1//[A-Za-z0-9_-]{20,}"                       # Google refresh token
    r"|xox[abeoprs]-[A-Za-z0-9-]{8,}"               # Slack
    r"|gh[opsur]_[A-Za-z0-9]{20,}|github_pat_\w{20,}"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{40,}(?![A-Za-z0-9_-])"   # long opaque blob
)
_URL_USERINFO = re.compile(r"(://)[^/@\s:]+:[^/@\s]+@")
_URL_SECRET_PARAM = re.compile(
    r"([?&](?:access_token|token|key|secret|signature|sig|code|password)=)[^&\s]+", re.I)

_state = None


def enabled():
    if os.environ.get("DAPIER_USAGE_LOG", "").strip().lower() in ("0", "false", "off", "no"):
        return False
    # A test run (any lane, including CLI subprocesses it spawns) must not
    # write into the real log; tests that exercise logging name their own file.
    if "PYTEST_CURRENT_TEST" in os.environ and not os.environ.get("DAPIER_USAGE_LOG_FILE"):
        return False
    return True


def log_file():
    override = os.environ.get("DAPIER_USAGE_LOG_FILE")
    if override:
        return Path(override)
    root = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(root) / "dapier" / "usage.jsonl"


# -- redaction ---------------------------------------------------------------

def scrub(text):
    """``text`` with token-shaped substrings replaced and length capped."""
    text = _URL_USERINFO.sub(r"\1" + REDACTED + "@", str(text))
    text = _URL_SECRET_PARAM.sub(r"\1" + REDACTED, text)
    text = _SECRET_VALUE.sub(REDACTED, text)
    if len(text) > MAX_VALUE_CHARS:
        text = text[:MAX_VALUE_CHARS] + f"…(+{len(text) - MAX_VALUE_CHARS})"
    return text


def _name_kind(name):
    name = str(name).lstrip("-").replace("-", "_").lower()
    if _PATH_SUFFIX.search(name):
        return "plain"
    if _SECRET_NAME.search(name):
        return "secret"
    if name in _CONTENT_NAMES:
        return "content"
    return "plain"


def _redact_value(name, value):
    kind = _name_kind(name)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return REDACTED if kind == "secret" else value
    if isinstance(value, (list, tuple)):
        return [_redact_value(name, item) for item in value]
    if kind == "secret":
        return REDACTED
    if kind == "content":
        return f"<{len(str(value))} chars>"
    return scrub(value)


def redact_args(namespace):
    """The parsed arguments that were actually set, safe to store."""
    found = {}
    for name, value in sorted(vars(namespace).items()):
        if value in (None, False, [], (), ""):
            continue
        found[name] = _redact_value(name, value)
    return found


def redact_argv(argv):
    """Raw argv, safe to store: used when argparse rejected the command."""
    out = []
    pending = None
    for token in argv:
        token = str(token)
        if token.startswith("-") and len(token) > 1 and not _is_number(token):
            flag, eq, value = token.partition("=")
            if eq:
                out.append(f"{flag}={_redact_value(flag, value)}")
                pending = None
            else:
                out.append(scrub(flag))
                pending = flag
            continue
        out.append(str(_redact_value(pending, token)) if pending else scrub(token))
        pending = None
    return out


def _is_number(token):
    try:
        float(token)
    except ValueError:
        return False
    return True


# -- command path ------------------------------------------------------------

def _subparsers(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def command_path(parser, namespace=None, argv=()):
    """["gmail", "draft", "create"] — from the parsed namespace, or from a
    best-effort walk of argv when parsing failed."""
    path = []
    remaining = list(argv)
    while parser is not None:
        action = _subparsers(parser)
        if action is None:
            break
        if namespace is not None:
            choice = getattr(namespace, action.dest, None)
        else:
            choice = None
            while remaining:
                token = remaining.pop(0)
                if token in action.choices:
                    choice = token
                    break
        if not choice or choice not in action.choices:
            break
        path.append(choice)
        parser = action.choices[choice]
    return path


# -- one invocation ----------------------------------------------------------

def begin(argv, child=None):
    """Start the record for this invocation."""
    global _state
    _state = None
    try:
        if not enabled():
            return
        _state = {
            "started": time.monotonic(),
            "record": {
                "v": SCHEMA_VERSION,
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "command": None,
                "subcommand": None,
                "args": {},
                "account": None,
                "duration_ms": None,
                "ok": None,
                "exit_code": None,
                "error_class": None,
                "result_count": None,
            },
            "argv": list(argv),
            "child": list(child) if child else None,
            "parsed": False,
            "api_calls": 0,
            "api_ms": 0.0,
        }
    except Exception:
        _state = None


def note_parsed(parser, namespace):
    """The command parsed: record its path, arguments and account alias."""
    try:
        if _state is None:
            return
        record = _state["record"]
        path = command_path(parser, namespace)
        record["command"] = path[0] if path else None
        record["subcommand"] = " ".join(path[1:]) or None
        args = redact_args(namespace)
        for name in _dests(parser, path):
            args.pop(name, None)
        # Keep what the caller chose: an argument left at its default says
        # nothing about usage and would blur the command shapes.
        for name, default in _defaults(parser, path).items():
            if name in args and getattr(namespace, name, None) == default:
                del args[name]
        record["args"] = args
        # An account alias is an email or a connection id, never a credential.
        for name in ("account", "connection", "connection_id"):
            value = getattr(namespace, name, None)
            if isinstance(value, str) and value:
                record["account"] = scrub(value)
                break
        _state["parsed"] = True
    except Exception:
        pass


def _dests(parser, path):
    """The subparser dest names along ``path`` (they repeat the command)."""
    for choice in path:
        action = _subparsers(parser)
        if action is None:
            return
        yield action.dest
        parser = action.choices[choice]


def _defaults(parser, path):
    """{dest: default} for every argument of the parsers along ``path``."""
    found = {}
    chain = [parser]
    for choice in path:
        action = _subparsers(chain[-1])
        if action is None:
            break
        chain.append(action.choices[choice])
    for item in chain:
        for action in item._actions:
            if action.dest and action.default is not argparse.SUPPRESS:
                found[action.dest] = action.default
    return found


def note_error(error_class, message=None, status=None):
    """Classify a handled failure; the first classification wins."""
    try:
        if _state is None or _state["record"]["error_class"]:
            return
        _state["record"]["error_class"] = error_class
        if status is not None:
            _state["record"]["http_status"] = status
        if message:
            _state["record"]["error"] = scrub(message)
    except Exception:
        pass


def api_error_class(exc):
    """The error class for a dapier_cli.api.ApiError."""
    status = getattr(exc, "status", None)
    if status is not None:
        return f"api_{status}"
    text = str(exc).lower()
    if "timed out" in text:
        return "api_timeout"
    if "interrupted" in text:
        return "api_interrupted"
    return "api_error"


def note_api(method, path, started, data=None, error=None):
    """One agent-API call finished: time it and pick up a result count."""
    try:
        if _state is None:
            return
        _state["api_calls"] += 1
        _state["api_ms"] += (time.monotonic() - started) * 1000
        count = result_count(data)
        if count is not None:
            _state["record"]["result_count"] = count
    except Exception:
        pass


def result_count(data):
    """How many results a response carries: its ``count``, else the length
    of its only top-level list. None when the response is not a listing."""
    if not isinstance(data, dict):
        return None
    count = data.get("count")
    if isinstance(count, int) and not isinstance(count, bool):
        return count
    lists = [value for value in data.values() if isinstance(value, list)]
    return len(lists[0]) if len(lists) == 1 else None


def finish(exit_code=None, parser=None):
    """Append this invocation's record. Never raises."""
    global _state
    state, _state = _state, None
    try:
        if state is None:
            return
        record = state["record"]
        if not state["parsed"]:
            # argparse rejected the command (or --help): keep what was typed,
            # scrubbed — failed attempts show where the CLI is confusing.
            path = command_path(parser, None, state["argv"]) if parser is not None else []
            record["command"] = path[0] if path else None
            record["subcommand"] = " ".join(path[1:]) or None
            record["argv"] = redact_argv(state["argv"])
        if state["child"]:
            record["child"] = {"program": os.path.basename(str(state["child"][0])),
                               "argc": len(state["child"]) - 1}
        code = exit_code if isinstance(exit_code, int) else (0 if exit_code is None else 1)
        record["exit_code"] = code
        record["ok"] = code == 0 and not record["error_class"]
        if not record["ok"] and not record["error_class"]:
            record["error_class"] = "usage_error" if not state["parsed"] else f"exit_{code}"
        record["duration_ms"] = round((time.monotonic() - state["started"]) * 1000)
        record["api_calls"] = state["api_calls"]
        record["api_ms"] = round(state["api_ms"])
        record["tty"] = bool(sys.stdout.isatty())
        _append(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _append(line):
    path = log_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        if path.stat().st_size > MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


# -- reading back ------------------------------------------------------------

def read_records(since=None):
    """Records from the rolled file then the live one, oldest first.
    Unparseable lines are skipped; ``since`` is an aware datetime."""
    path = log_file()
    for source in (path.with_name(path.name + ".1"), path):
        try:
            handle = open(source, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if since is not None:
                    try:
                        if datetime.fromisoformat(str(record.get("ts"))) < since:
                            continue
                    except ValueError:
                        continue
                yield record
