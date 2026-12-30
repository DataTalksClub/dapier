# Dapier on PostgreSQL: design and rehearsal contract

Status: rehearsal design. AWS is authoritative. Nothing here is wired into the
deployed application. Conventions follow the DataOps rehearsal
(`tools/pg_rehearsal` in the dataops repository): one raw `items` table holding
the DynamoDB AttributeValue envelope, typed views, full PITR exports at one
common second, SHA-256 readback per key range, databases named `*_rehearsal`.

## 1. Live inventory checked against the code (29 December 2026)

| Entry point | Live source | Code |
| --- | --- | --- |
| HTTP API, console, hooks | HTTP API `dapier.dtcdev.click` → IngressFunction | `src/dapier/api/router.py` |
| Queue worker | EventQueue, batch 1, partial batch failures, no concurrency cap | `engine/worker.py:handler` (`Records`) |
| Schedules | EventBridge rules `dapier-schedule-*`, direct invoke `{trigger: schedule}` | same handler; rules written by `triggers/schedule_triggers.py:sync_rule` |
| Polls | EventBridge rules `dapier-poll-*`, direct invoke `{trigger: poll}` | same handler; `triggers/poll_triggers.py:sync_rule` |
| Synchronous RPC | API invokes the worker Lambda | `engine/runtime_rpc.py` (`dapier_rpc`) |
| Dropbox resolver | DropboxQueue, batch 5 | `triggers/intake/dropbox_resolver.py` |
| HTML renderer | RenderQueue, batch 1 → result back on EventQueue | image function |
| Fixed jobs | backup 03:00, error digest 07:00, connection digest 07:30 UTC, refusal heartbeat 1 min, Telegram health 5 min, YouTube renewal 4 days | `backup.py`, `error_digest.py`, `connection_digest.py`, `email_refusals.py`, `telegram_health.py`, YouTube subscription |
| Legacy mail intake | S3 `dapier-mail` → EmailIngressFunction, zero December invocations | `triggers/intake/email_ingress.py` |

Dynamic rules at inspection: six enabled polls, two enabled schedules, one
disabled schedule. They are rows in PollTriggersTable and ScheduleTriggersTable,
so the scheduler reads those tables and the rules disappear.

**Inbound mail bridge.** SNS topic `dapier-main-inbound-email-events`
(us-east-1, main account) has exactly one confirmed subscription, the sandbox
EventQueue. The live queue policy matches `template.yaml`: SNS may send only from
that topic, and direct senders other than five Dapier roles are denied. The
topic, subscription, queue and policy stay as they are.

| Queue | Visibility | Receives before DLQ | Retention |
| --- | --- | --- | --- |
| EventQueue | 900 s | 5 | 4 days, DLQ also 4 days |
| DropboxQueue | 600 s | 5 | 4 days |
| RenderQueue | 300 s | 3 | 4 days |

All 19 tables have PITR. None has a stream.

**Sizing.** A fixed worker pool cannot copy Lambda's concurrency, so a bulk
source could delay other work. The pool reserves slots per source, and a refusal
is decided before the raw message is fetched and parsed. Measured load is kept in
the private migration notes.

## 2. State schema (`dapier_v1`)

```
items(source text, pk text, sk text, item jsonb, nul_escaped boolean, ttl_epoch numeric generated)
  PRIMARY KEY (source, pk, sk), LIST partitioned by source, one partition per table
```

`source` is the CloudFormation logical ID (`ExecutionsTable`). Text keys use
`COLLATE "C"` to keep DynamoDB's byte ordering. `sk` is `''` for tables without
a sort key. `item` keeps the type tags (`{"S": ..}`, `{"N": "1.10"}`), so exact
decimals, binary, sets, explicit NULL and absent attributes all survive.

| Source | pk | sk | TTL attribute |
| --- | --- | --- | --- |
| ExecutionsTable | execution_id | | expires_at |
| TriggerInboxTable | inbox_id | | expires_at |
| CursorsTable | cursor_id | | expires_at |
| AuditTable | audit_id | | expires_at |
| HostTasksTable | task_id | | expires_at |
| GrantsTable | connection_id | grantee | expires_at |
| StorageTable | scope | key | expires |
| DeviceSessionsTable | pk | | ttl |
| DigestsTable | scope | key | |
| TaskUsageTable | month | workflow_id | |
| PaidApiUsageTable | month | request_key | |
| ConnectionsTable | connection_id | | |
| CredentialsTable | credential_id | | |
| EmailFromTable | id | | |
| HookTriggersTable | hook_id | | |
| ScheduleTriggersTable | schedule_id | | |
| PollTriggersTable | poll_id | | |
| PublishedWorkflowsTable | workflow_id | | |
| ApiTokensTable | token_hash | | |

Secondary indexes are expression indexes on the partitions:
executions `run_id` and `(workflow_id, started_at)`, inbox
`(connector, received_at)`, host tasks `status`, plus partial `ttl_epoch`
indexes. Like a DynamoDB GSI, a row without the attribute is not in the index.

- **NUL characters.** `jsonb` rejects U+0000 and mail bodies can contain it.
  An affected item is stored with `nul_escaped = true` after replacing U+E000
  with U+E000 `E` and U+0000 with U+E000 `0` in every string. Decoding reverses
  this exactly. Items without U+0000 are stored unchanged. The key columns always
  escape U+E000, because a literal U+E000 followed by `0` would otherwise collide
  with an encoded U+0000.
- **TTL.** DynamoDB expiry is a delayed delete and the application already
  checks expiry where it matters, so reads do not filter. `src/dapier/postgres/expire.py`
  deletes expired rows in small batches. AWS keeps expiring the frozen tables too, so
  the rollback replay writes back a row that expired there but was extended here.
- **Published workflows.** The worker scans this small table for every
  event, which is a cheap local read in PostgreSQL. Caching is a later optimization, not part of the parity port.

## 3. Behaviour that must survive

The code reaches DynamoDB through the boto3 `Table` object in about 66 places.
The port replaces that object with a PostgreSQL implementation of the same
methods, which leaves workflow code unchanged and keeps the diff reviewable.
Each call is one transaction holding a lock on the item key, which covers
inserts as well as updates.

| Rule | Where |
| --- | --- |
| Step lease: claim unless completed/filtered or the lease is live | `worker._is_pending` |
| Inbox dedupe by event ID, insert only if absent | `inbox.record` |
| Seen set: claim one map key without dropping its siblings | `seen.claim` |
| Failure streak counts an event once, then auto-pauses | `failure_counts.record_failure` |
| Digest append and atomic claim-and-clear | `actions/digests.py` |
| Storage claim with compare-and-swap on a stale lease | `actions/storage.py:kv_claim` |
| Workflow publish guarded by revision | `published_workflows` |
| OAuth refresh guarded by credential version | `credentials.put_credential_if_version` |
| Cancel a delayed run only while it is delayed | `runs`, `worker._close_paused_step` |

Four gaps exist today and the port reproduces them on both backends. They are
separate fixes to the live code.

- `_close_paused_step` updates without a condition, so it can overwrite a cancel
  that lands after the resume check.
- `_mark_completed` has no lease token, so a stale worker can overwrite the
  result of the worker that took over.
- The failure streak remembers only the last event, so two events failing
  alternately are counted more than once and can pause a workflow early.
- Two callers that both read an expired seen entry can both claim it.

Failed conditions raise the same `ConditionalCheckFailedException`.

## 4. Queue contract

The queue lives in the same database, so an enqueue commits with the state
change that caused it. That makes the queue table the transactional outbox.

```
queue_config(queue pk, visibility_seconds, max_receives, dlq)
queue_messages(id uuid pk, queue, body text, message_attributes jsonb,
  system_attributes jsonb, dedupe_key, state ready|leased|done|dead,
  visible_at, receive_count, lease_token uuid, lease_until,
  enqueued_at, finished_at, last_error)
queue_receipts(queue, dedupe_key, first_seen_at)  PRIMARY KEY (queue, dedupe_key)
schedule_occurrences(rule, due_at, state, lease_token, lease_until, attempts, ...)
  PRIMARY KEY (rule, due_at)

queue_send(queue, body, message_attributes, delay_seconds, dedupe_key, system_attributes) → uuid, NULL when duplicate
queue_claim(queue, max_messages, lease_seconds default queue visibility) → rows
queue_ack(id, lease_token) → bool
queue_nack(id, lease_token, delay_seconds default NULL, error) → bool
queue_extend(id, lease_token, seconds) → bool
queue_redrive(id) → bool
occurrence_claim(rule, due_at, lease_seconds) → token or NULL
occurrence_finish(rule, due_at, token, ok, error) → bool
```

- Delivery is at least once, as on SQS. Lease tokens fence ack, nack and
  extend, so a worker that lost its lease cannot settle the message.
- `nack` with a NULL delay keeps the message invisible until its lease ends.
  That matches a Lambda partial batch failure today.
- A message received `max_receives` times and still unsettled goes to `dead`
  on the next claim sweep. Dead messages stay until an operator redrives them.
  SQS drops them after 4 days, so this is deliberately stronger.
- `body` is stored byte for byte as text. SNS signatures and event identities
  depend on it.
- `dedupe_key` belongs to the publisher: `sqs:<MessageId>` for the bridge,
  NULL for a workflow retry or a resume, which are distinct messages. Event
  dedupe stays where it is now, in the inbox and the step leases.
- `message_attributes` keeps the SQS API shape (`StringValue`). The worker reads
  the Lambda shape (`stringValue`), so the consumer converts it and also sets
  `ApproximateReceiveCount`, `SenderId` and `eventSourceARN`.
- Receipts outlive messages: 15 days, one more than SQS can keep a message. Handled
  messages go after a day, dead ones after 14 days (`expiry.sql`).

**Bridge.** After cutover a small poller long-polls the existing EventQueue,
writes each message with `queue_send(.., 'sqs:' || MessageId, ..)`, commits, and
only then deletes it from SQS. A crash in between causes a redelivery that the
receipt absorbs. It copies `SenderId`, `SentTimestamp` and the source queue ARN
into `system_attributes`, because `email_provenance.has_valid_provenance`
decides on exactly those. The poller accepts nothing over HTTP.

**Scheduler.** One process reads the poll and schedule tables, computes due
times in UTC and claims `(rule, due_at)`. Cron rules, and rates longer than the
catch-up window of 15 minutes, run once for the latest tick missed inside it. Shorter
rates can enqueue their latest tick up to one minute late, which gives the scheduler
time to resume after a restart. A rate counts from the last save of its trigger, not
from when EventBridge last fired, so its first run can come earlier or later.
A failed occurrence can be claimed again at once, so the scheduler must limit
it to three attempts with backoff, as Lambda does for asynchronous invokes.
A tick is queued in the direct-invoke shape (`{"trigger": "poll", ...}`), so the
queue consumer must pass it to the handler as is, not wrapped in `Records`.

## 5. Copy and final delta

DynamoDB Streams are not used. The final delta is a **point-in-time re-export at
the freeze second**. It needs only PITR, which every table already has.

1. Baseline: full PITR exports of every table at the same second, loaded and
   verified before the window. Incremental exports of up to 24 hours each can
   move the baseline forward, so the last window stays small.
2. Freeze with `freeze.py`: disable every rule and queue mapping of the stack,
   set the reserved concurrency of all its functions to 0, and wait out the
   longest function timeout (900 s, the backup function). `verify` then requires
   a quiet period with no table writes and no invocations, and returns the freeze
   second T. The queue keeps incoming mail for its 4 day retention. Hold deploys
   and rule edits, and stay clear of the 03:00 UTC backup.
3. Final delta: once PITR can restore T (it trails by about 5 minutes), request
   an incremental export from the baseline to T and a full export at T.
   Incremental windows are at least 15 minutes, so the baseline must be older
   than that. Both exports run at the same time.
4. Apply and prove: `delta_apply.py` upserts and deletes from the incremental
   export, then compares every row digest with the full export. Data and the new
   baseline time commit together, or nothing does.
5. Open the PostgreSQL writer only after a match. Otherwise lift the freeze and
   stay on AWS with `freeze.py unfreeze`, which restores the saved settings,
   including rules that were already disabled.
6. Rollback after opening: fence PostgreSQL, replay its reverse journal to
   DynamoDB with `reverse_apply.py`, compare, resume the AWS consumers. Receipts
   prevent repeated effects. The replay is conditional on the previous image, runs
   in parallel lanes and continues after a kill. A foreign write stops it.
   `queue_return.py` then sends unfinished messages back to SQS.

The cost of having no stream is a longer freeze: drain, PITR lag, export time and
verification, instead of 2 to 5 minutes. A write that slips past the freeze after
T would be missed by both exports, so run `freeze.py verify` again right before
opening. CloudWatch silence supports the fence but does not prove it.

**Arrivals during the freeze.** Mail and other queued messages wait in SQS. HTTP
webhooks, API calls and scheduled ticks do not: ingress refuses them, and only the
sender's own retries bring them back. After opening, reconcile Zoom recordings,
Slack history, the Dropbox cursor, Telegram pending updates and failed GitHub
deliveries for the window. Announce the window to API and CLI users.

The reverse journal in `journal.sql` is a PostgreSQL trigger and does not depend
on Streams. It takes one global lock per writing transaction to keep its order
equal to commit order. That serializes writers, so transactions must stay short
and the journal is dropped when the rollback window closes. The forward half of
`journal_apply.py` is unused on this path.

CredentialsTable, DeviceSessionsTable and ApiTokensTable hold live credentials.
They are excluded from the rehearsal copy and are exercised with synthetic rows.
They move once, inside the approved window, with `credentials_copy.py`: two equal
consistent reads, one transaction, a digest check, and no files or values in logs.

DynamoDB stores the credential `value` in clear. In PostgreSQL that would also put
it into WAL, backups and dumps, so the copy and `EncryptedCredentialTable` encrypt
it with AES-256-GCM, bound to the credential ID and version. Keys live outside
PostgreSQL and its backups, and old keys are kept as long as backups that need
them. Rollback decrypts in memory (`rollback_image`), so the journal holds only
ciphertext. The other two tables hold token digests, not usable tokens.

**Workers off Lambda.** `src/dapier/postgres/worker.py` runs the real EventQueue handler in
one process per job: 300 s limit, 900 s lease, source limits so that one source
cannot take every slot, and a drain on SIGTERM. A tick is accepted only from the
scheduler: a trigger checks a permission that only the scheduler role may hold.
Delivery stays at least once: a crash after an outside effect and before
completion can repeat it, as on Lambda. A lost database does not stop
it: running jobs go on and are settled later. It has only run with fake AWS clients.
Production still needs a real AWS identity (section 6).

## 6. AWS dependencies that a database move does not remove

- **Anthropic federation.** `ai_complete` mints `sts:GetWebIdentityToken` tokens
  and the Anthropic rule pins the worker role ARN. Off Lambda the worker needs
  a new identity before cutover.
- **AWS actions.** The worker assumes one role, `dapier-mailchimp-backup` in the
  main account. It needs a principal that role trusts.
- **Team secrets.** Secrets are read from the DataOps table `dataops-v1-secrets`
  and decrypted with KMS under an encryption context. This ties Dapier to the
  DataOps track.
- **Mail.** Sending stays on SES and needs scoped credentials.
- **Files stay on S3.** No bucket or object moves in this migration. Workers outside
  Lambda need an AWS identity with access to the existing buckets.
- **Buckets.** Raw mail in `dapier-main-387546586013-inbound-mail` (main
  account, written by the SES receipt path, stays), DataOps email documents, staged attachments, render artifacts and Zoom transcripts.
- **Alarms.** Thirteen CloudWatch alarms cover refusals, quiet mail, DLQs,
  queue age and depth, and job errors. `src/dapier/postgres/alarms.py` replaces
  them on a host (ACCESS.md), except the backup alarm.
