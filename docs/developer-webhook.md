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
| `dev@dtcdev.click` | SES route `dev` → Dapier `dev-mailbox` → direct Hub2 oncall ingest and conditional Developer wake |
| `tofu@dtcdev.click` | SES route `tofu` → dapier email event → `tofu-mailbox` workflow → Tofu Grok bot webhook |
| `orin@dtcdev.click` | SES route `orin` → dapier email event → `orin-mailbox` workflow → Orin Grok bot webhook |
| `freelancer@dtcdev.click` | SES route `freelancer` → dapier email event → `freelancer-mailbox` workflow → Freelancer Grok bot webhook |

Existing shared routes (`newsletter@`, `invoice@`, `todo@`, `agents@`) are unchanged.

## Per-bot addresses

| Address | SES route label | Destination (workflow) | Lands how |
| --- | --- | --- | --- |
| `dev@dtcdev.click` | `dev` | Hub2 oncall inbox and conditional Developer wake (`dev-mailbox`) | MX → SES main → S3 → processor → SNS → Dapier EventQueue → `dev-mailbox` → classifier picks the wake legs |
| `tofu@dtcdev.click` | `tofu` | Tofu Grok bot webhook (`tofu-mailbox`) | same chain → `tofu-mailbox` → Tofu Grok bot webhook |
| `orin@dtcdev.click` | `orin` | Orin Grok bot webhook (`orin-mailbox`) | same chain → `orin-mailbox` → Orin Grok bot webhook |
| `freelancer@dtcdev.click` | `freelancer` | Freelancer Grok bot webhook (`freelancer-mailbox`) | same chain → `freelancer-mailbox` → Freelancer Grok bot webhook |

SES recipient map lives in `aws-infra` / `aws-infra-opmcp` `main/email-intake` `locals.routes`. Add the two addresses there and apply (does not change MX). Publish the workflows with `dapier workflows save` / `publish` after deploy.

`dev-mailbox` classifies every mail (the `classify-email` step) and always
posts it to the direct oncall ingest `https://hub.dtcdev.click/webhooks/oncall`;
this is served by Hub2, the Node server on the GCP VM. Hub2 persists the
message in its SQLite queue, then the Hub host invokes `~/bin/oncall-send`
and `~/bin/orch-send` so the inbox copy does not depend on Developer
forwarding it. Mail from either principal address, `[principal-ping]` mail,
`[bot-msg]` mail, `[oncall-down]` health pages, `[hub-drain-down]` watchdog
mail, and explicit user-facing outage alerts wake Developer directly through
the `agent:dev` Hub session (`POST /api/messages`; the legacy Grok Bot Cursor
`wake-webhook` target was retired after Grok Bot routines were paused in
December 2026). Routine alerts reach oncall and orchestrator.

Principal mail (`route=dev`, exactly one sender, `alexey@datatalks.club` or
`alexey.s.grigoriev@gmail.com`) additionally carries `dev_work.handler =
"hetzner_session"` on the oncall ingest and the Developer webhook body. The
Hub host poller on Hetzner starts exactly one work session for it (Hub
`sessions start` on `hetzner-aplexer`, aplexer as backup) and queues a Hub
notice for `agent:dev`; Developer supervises that session instead of doing
the work. When the Developer wake is not routed or does not complete, or the
ingest failed, `principal-alert` mails dev@ and Alexey from
`alerts@dtcdev.click` (`[dev-mail-undelivered]`). `verify-delivery` records
`work_handler` and `developer_wake` for every run.

Drills: any drill marker (`[drill]`, `[drill:…]`, `[obs drill`, `drill=true`,
`drill="true"`, `[canary-drill]`) in the subject or body makes the mail
`drill_alert` with `wake=False`, whoever sent it (principal, the allowlisted
`no-reply@dtcdev.click` used by the `dev-drill` webhook, `[bot-msg]`,
`[principal-ping]`, `[hub-drain-down]`) and even when it carries an outage
marker. A drill only rides the direct oncall ingest: no Developer wake, no
Hetzner work session, no mail to Alexey.

`hub-oncall-watchdog` (schedule `rate(5 minutes)`) reads Hub2
`/api/oncall-alerts/health` and mails dev@ and Alexey (`[hub-drain-down]`)
when the backlog is older than 10 minutes, the Hetzner poller heartbeat is
older than 5 minutes, or Hub is unreachable; hourly repeats, recovery mail
when healthy. Storage: `health_url`, `health_token` (the oncall ingest
token). If the oncall ingest fails, the webhook is woken
as a fallback and the run still fails so the failure notice reaches dev@.
See [builtin-mailboxes-webhooks.md](builtin-mailboxes-webhooks.md) for the
storage keys and token provisioning.

## How to test

1. Set secrets on the dapier API/worker (see template env vars).
2. `python -c` HMAC of `{"title":"ping","text":"hi","wake":false}` and POST to `/hooks/developer`.
3. Confirm Hub task appears: `hub intake list --project dapier`.
4. After SES routes apply: mail `dev@dtcdev.click` / `tofu@dtcdev.click` / `orin@dtcdev.click` / `freelancer@dtcdev.click` and confirm each bot webhook POST returns 2xx (`dapier runs list --workflow <dev|tofu|orin>-mailbox` shows `http_request` 2xx).


See also [builtin-mailboxes-webhooks.md](builtin-mailboxes-webhooks.md) for the t526/t527 built-in path (preferred over custom /hooks/developer + terraform SES).
