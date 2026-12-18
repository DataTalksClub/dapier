# CLI usage log

Every `dapier` invocation appends one JSON line to a file on the machine it
ran on. The log exists to tune the CLI from real usage — which commands and
query shapes agents run, how long they take, how often they fail. It never
leaves the machine: the logging code opens no socket, and the only reader is
`dapier usage stats`.

## Location

`~/.local/state/dapier/usage.jsonl` (`$XDG_STATE_HOME/dapier/usage.jsonl`
when set). Override the path with `DAPIER_USAGE_LOG_FILE`; turn logging off
with `DAPIER_USAGE_LOG=0`. The file is owner-only (0600) and rolls to
`usage.jsonl.1` once it passes 20 MB. Test runs (pytest) do not log
unless they name their own file.

## Record

```json
{"v":1,"ts":"2026-12-18T06:42:47.914+00:00","command":"gmail","subcommand":"search",
 "args":{"account":"me@example.com","json":true,"max":100,"query":"from:boss@example.com is:unread"},
 "account":"me@example.com","duration_ms":1364,"ok":true,"exit_code":0,"error_class":null,
 "result_count":20,"api_calls":1,"api_ms":1319,"tty":false}
```

| Field | Meaning |
| --- | --- |
| `ts` | Start time, UTC, ISO 8601 |
| `command`, `subcommand` | The noun and the rest of the command path (`draft send`) |
| `args` | Arguments the caller set (defaults omitted), redacted |
| `account` | The `--account` / `--connection` alias: an email or connection id |
| `duration_ms` | Wall time of the whole invocation |
| `ok`, `exit_code` | Outcome |
| `error_class` | `api_<status>`, `api_timeout`, `api_interrupted`, `login_error`, `usage_error` (argparse rejected it), `exit_<code>`, `exception:<Type>`, `interrupted` |
| `error`, `http_status` | Present on failures: the scrubbed message and the API status |
| `result_count` | The response's `count`, else the length of its only list; `null` when not a listing |
| `api_calls`, `api_ms` | Agent API calls made and the time spent in them |
| `argv` | Only when argparse rejected the command: what was typed, redacted |
| `child` | Only with a `--` child command: its program name and argument count |
| `tty` | Whether stdout was a terminal (a person) or a pipe (an agent) |

## Redaction

- Arguments named like a secret (`token`, `secret`, `password`, `api-key`,
  `credential`, ...) are stored as `[REDACTED]`. Paths to secret files
  (`--token-file`) are kept: the path is not the secret.
- Anything shaped like a token — JWTs, Google/Slack/GitHub tokens, bearer
  headers, URL userinfo and `?token=` parameters, any opaque run of 40+
  characters — is replaced wherever it appears, including in error messages.
- Free text and payloads (`--text`, `--subject`, `--data`, `--event`, ...)
  are stored as a length: `<52 chars>`. Search queries are kept; they are
  what the log is for.
- The session bearer and API responses are never written.

A logging failure (read-only home, full disk) is swallowed; the command's
output and exit code are unaffected.

## Reading it back

```
dapier usage stats [--days 30] [--top 10] [--slow-ms 5000] [--json]
```

Prints top commands with error rate and p50/p95/max latency, common command
shapes (command plus the flags used), common query shapes (queries with
their data replaced by placeholders, so `from:a@b.c is:unread` and
`from:x@y.z is:unread` count together), accounts, errors by class, and the
slowest calls. `--days 0` reads the whole log.

The log is local CLI telemetry, not Dapier state, so it has no console or
API counterpart.
