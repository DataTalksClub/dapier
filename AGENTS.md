# AGENTS.md

Instructions for AI agents (and humans) working in this repository.

## Product scope (required)

Dapier's purpose is **orchestration, integrations, and OAuth management**.
It receives events, routes payloads and attachments to other services,
coordinates workflows, and manages provider connections, credentials, tokens,
and grants.

Domain processing belongs in the service that owns that domain. Invoice
parsing, bookkeeping, review queues, ledger entries, and financial reporting
belong in **DataOps**, not in Dapier. For invoice emails, Dapier forwards the
message and attachments to DataOps; DataOps handles their contents and the
bookkeeping lifecycle.

Do not add or expand domain-specific processing or business data stores here.
Implement the integration with the owning service instead. The bookkeeping
code that used to live here has been deleted; do not resurrect it from
history.

## Integrations live in plugins/ (structure)

Each provider integration (slack, telegram, dropbox, aws, zoom,
google, ...) lives in `plugins/<name>/` — its connector registrations,
runners, manifest (`plugin.yaml`), README/CHANGELOG, and its own tests in
`plugins/<name>/tests/` with a CI lane per plugin. The loader
(`src/dapier/plugins/__init__.py`) imports every `plugins/*/plugin.py` at
startup; import == registration into the connector registry, and the
manifest feeds the provider→discovery mappings. Core (`src/dapier`) never
imports plugin code: glue that core itself calls (OAuth provider adapters,
flow-owned scope policy, webhook/resolve intake Lambdas under
`triggers/intake/`) stays in core. A new integration is a new plugin
folder, not an entry in a core hand-list — there are no hand-lists left.

## UI/CLI parity (required)

Dapier has three surfaces, and every state-changing action must be reachable
from all of them:

- **Console (UI)** — static files in `src/web/`, talking to `/api/admin/*`
  (dispatched by `src/dapier/api/admin/`).
- **CLI** — the `dapier` command in `dapier_cli/`, talking to `/api/agent/*`
  (handled in `src/dapier/api/agent/`).
- **HTTP API** — the Lambda handlers; the single source of truth for behavior.

**Rule: any action a user can perform in the console must also be performable
via the CLI, and both must drive it through the same HTTP API.** The console
is a convenience layer over the API — never the only way to do something.
When a feature lives on only one surface today (see "Known gaps"), the next
change that touches that area closes the gap.

Concretely:

1. **No UI-only logic.** Business logic — validation, grants, state changes —
   lives in the API handlers. `src/web/js/main.js` and the view modules under
   `src/web/js/views/` render state and call endpoints; they never implement
   an action the API does not expose.
2. **Ship parity in the same change.** Adding or changing a console action
   means adding or changing the API endpoint and the CLI command in the same
   PR. Do not merge a console-only feature with "CLI support to follow".
3. **The CLI is a thin client.** CLI commands call the API the same way the
   console does (via `dapier_cli/api.py`). The CLI must not reimplement or
   bypass API behavior, e.g. by writing to DynamoDB directly.
4. **Test both paths.** An endpoint backing a console action gets tests in
   `tests/` for the API behavior and for the CLI command that wraps it
   (`make test`).
5. **Exceptions are explicit.** Purely presentational console behavior
   (client-side sorting/filtering, layout, charts) needs no CLI counterpart.
   Anything that mutates state must follow the rule. If parity genuinely
   cannot hold for an action, say why in the PR and get explicit agreement
   before merging.

On Windows, `make test` currently relies on the Unix `env` utility. Run its
equivalent from PowerShell by setting the variables and invoking pytest through
`uv`:

```powershell
$env:PYTHONPATH = "."
$env:AWS_ACCESS_KEY_ID = "testing"
$env:AWS_SECRET_ACCESS_KEY = "testing"
$env:AWS_DEFAULT_REGION = "eu-west-1"
$env:DAPIER_SKIP_CONFIG_DB = "1"
uv run --with boto3 --with pytest --with pyyaml --with 'pyjwt[crypto]' --with mini-racer --with moto --with pypdf --with playwright pytest -q
```

### Auditing parity

List the endpoints the console calls (`rg -n '/api/' src/web/js/`) and the
subcommands registered in `dapier_cli/main.py`. Every mutating console call
needs a CLI counterpart that reaches the same API behavior, and every CLI
command needs the console to be able to reach the same outcome — directly or
through the console's existing views. The console and CLI may use their
respective `/api/admin/*` and `/api/agent/*` routes, but handlers must share
the same domain behavior rather than duplicate business rules.

### Known gaps

None. The gaps this rule started with — console Credentials, Grants, Overview,
and token revoke — were closed with operator-gated `/api/agent/*` endpoints
and matching CLI commands. Connection setup and maintenance use
`dapier connections create|edit|import|connect|revoke` (scope changes go
through `connections edit --scopes`); OAuth client values use
`dapier oauth-clients set`. When a change touches one of the three
surfaces, re-run the parity audit above before merging so the list stays empty.

## Landing work (required)

When a task finishes, land it in the same session: split the changes into
focused commits — one theme per commit, with that theme's code, tests, and
docs together — and push them to `main`. Create a feature branch only when
the operator explicitly asks for one. Do not leave finished work as a pile of
uncommitted local changes, and do not bundle unrelated changes into a feature
commit. Before pushing, run `make test` at the committed tip and confirm the
push landed (`git status -sb`, `git log origin/main`).

## Deployment and live configuration (required)

Dapier runs in containers on its own host since 30 December 2026, not on AWS
Lambda. Pushing `main` runs the tests in `.github/workflows/deploy.yml` and
deploys nothing. After the tests pass, deploy the pushed commit with
`deploy/host/deploy.sh SSH_HOST COMMIT` (see `deploy/host/README.md`) and verify
the affected behavior through the Dapier API or CLI. Live email routes, sender
lists, and other operator configuration are changed through the Console or
`dapier` CLI.

The AWS stack is frozen and kept for a rollback. Do not deploy it, enable its
functions or rules, or change its DynamoDB tables: it would run every trigger a
second time. Mail intake (SES, S3, the intake function and SQS) stays on AWS.

## Testing inbound email (required)

Never inject synthetic inbound email into the live EventQueue, invoke the live
worker with a fabricated receipt, or publish test receipts to inbound SNS topics.
Use the Console designer Test action, `dapier workflows test workflow.yaml
--event @sample.json` (dry-run by default), or the shared HTTP workflow-test API.
Use `--execute` only when the intended action side effects are authorized.
See `docs/testing-inbound-email.md`. Inbox/run replay is for an existing delivery;
it runs live workflows and is not the synthetic test path. Do not change sender
allowlists to admit test identities.
