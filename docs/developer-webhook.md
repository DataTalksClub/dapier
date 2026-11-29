# Developer webhook and per-bot @dtcdev.click mailboxes

## Webhook URL

```text
POST https://dapier.dtcdev.click/hooks/developer
```

Auth (either):

- `X-Dapier-Signature: sha256=<hex>` where hex is HMAC-SHA256(secret, raw body)
- `Authorization: Bearer <same secret>`

Secret source (env / Secrets Manager, never git):

- `DEVELOPER_WEBHOOK_SECRET_NAME` (Secrets Manager id; raw value or JSON)
- Hub call uses `HUB_INTAKE_TOKEN_SECRET_NAME` (bearer token or JSON `{"token":"..."}`)
- Optional `HUB_INTAKE_URL` (default `https://hub.dtcdev.click/api/intake/tasks`)

### Body

```json
{
  "title": "invoice-intake failed",
  "text": "run … error …",
  "project": "dapier",
  "key": "optional-idempotency-key",
  "wake": true,
  "source": {"type": "forwarded", "reference": "dapier-run:…", "timestamp": "2026-10-19T12:00:00Z"}
}
```

On success: `202` with `hub_task_id`, `intake_key`, optional `assign` (Hub intake assign / wake).

### Direct Hub URL (Alexey)

If dapier secrets are not yet wired, create intake yourself:

```bash
curl -sS -X POST https://hub.dtcdev.click/api/intake/tasks \
  -H "authorization: Bearer $HUB_TOKEN" \
  -H "content-type: application/json" \
  -d '{"key":"manual-1","project":"dapier","title":"…","text":"…","source":{"type":"forwarded","reference":null,"timestamp":null}}'
```

Then `hub intake assign <id> …` to queue a Developer session.

## Events

| Source | How it reaches its bot |
| --- | --- |
| Explicit POST to `/hooks/developer` | Hub intake (+ assign when `wake`) |
| `dev@dtcdev.click` | SES route `dev` → Dapier `dev-mailbox` → direct Hub2 oncall ingest always; Developer bot webhook only for `[principal-ping]` / user-facing outage mail |
| `tofu@dtcdev.click` | SES route `tofu` → dapier email event → `tofu-mailbox` workflow → Tofu Grok bot webhook |
| `orin@dtcdev.click` | SES route `orin` → dapier email event → `orin-mailbox` workflow → Orin Grok bot webhook |
| `freelancer@dtcdev.click` | SES route `freelancer` → dapier email event → `freelancer-mailbox` workflow → Freelancer Grok bot webhook |

Existing shared routes (`newsletter@`, `invoice@`, `todo@`, `agents@`) are unchanged.

## Per-bot addresses

| Address | SES route label | Destination (workflow) | Lands how |
| --- | --- | --- | --- |
| `dev@dtcdev.click` | `dev` | Hub2 oncall inbox always; Developer bot webhook for `[principal-ping]` / user-facing outage mail (`dev-mailbox`) | MX → SES main → S3 → processor → SNS → Dapier EventQueue → `dev-mailbox` → classifier picks the wake legs |
| `tofu@dtcdev.click` | `tofu` | Tofu Grok bot webhook (`tofu-mailbox`) | same chain → `tofu-mailbox` → Tofu Grok bot webhook |
| `orin@dtcdev.click` | `orin` | Orin Grok bot webhook (`orin-mailbox`) | same chain → `orin-mailbox` → Orin Grok bot webhook |
| `freelancer@dtcdev.click` | `freelancer` | Freelancer Grok bot webhook (`freelancer-mailbox`) | same chain → `freelancer-mailbox` → Freelancer Grok bot webhook |

SES recipient map lives in `aws-infra` / `aws-infra-opmcp` `main/email-intake` `locals.routes`. Add the two addresses there and apply (does not change MX). Publish the workflows with `dapier workflows save` / `publish` after deploy.

`dev-mailbox` classifies every mail (the `classify-email` step) and always
posts it to the direct oncall ingest `https://hub.dtcdev.click/webhooks/oncall`;
this is served by Hub2, the Node server on the GCP VM. Hub2 persists the
message in its SQLite queue, then the Hub host invokes `~/bin/oncall-send`
and `~/bin/orch-send` so the inbox copy does not depend on Developer
forwarding it. The Developer bot webhook is woken only for `[principal-ping]`
mail from Hub and alerts that explicitly say prod is down for users; routine
alerts reach oncall alone. If the oncall ingest fails, the webhook is woken
as a fallback and the run still fails so the failure notice reaches dev@.
See [builtin-mailboxes-webhooks.md](builtin-mailboxes-webhooks.md) for the
storage keys and token provisioning.

## How to test

1. Set secrets on the dapier API/worker (see template env vars).
2. `python -c` HMAC of `{"title":"ping","text":"hi","wake":false}` and POST to `/hooks/developer`.
3. Confirm Hub task appears: `hub intake list --project dapier`.
4. After SES routes apply: mail `dev@dtcdev.click` / `tofu@dtcdev.click` / `orin@dtcdev.click` / `freelancer@dtcdev.click` and confirm each bot webhook POST returns 2xx (`dapier runs list --workflow <dev|tofu|orin>-mailbox` shows `http_request` 2xx).


See also [builtin-mailboxes-webhooks.md](builtin-mailboxes-webhooks.md) for the t526/t527 built-in path (preferred over custom /hooks/developer + terraform SES).
