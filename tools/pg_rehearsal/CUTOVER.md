# Dapier cutover runbook (draft)

Nothing here runs without an agreed production window. The reasons behind each step
are in [DESIGN.md](DESIGN.md), section 5. The basis is a verified snapshot plus one
export at the freeze second. DynamoDB Streams are not used.

`test_cutover.py` runs this order from the baseline to the end of a rollback, on
synthetic rows: moto for DynamoDB and SQS, a fake stack for the freeze, and a fake
export API that writes the real file layout. It has not run against live AWS.

## Not ready yet

These block a real cutover.

- Bridge, worker and render worker have run with a real AWS session on a staging queue and
  prefix (`test_live_aws.py`): real SQS and S3, nothing else. Not yet with real AWS: the
  Dropbox resolver, the backup job, SES, the team secrets, the role in the other account and
  the Anthropic login.
- The public address has a tested proxy file and a plan ([ADDRESS.md](ADDRESS.md)). The host,
  the certificate and the DNS change are missing.
- **Alarm mail goes through Dapier itself.** The operator address is a Dapier mailbox, so a
  stopped worker also stops the mail about it. The same is true on AWS today. Before the
  window, set `DAPIER_NOTIFY_EXTRA_EMAILS` to one address that does not pass through Dapier.
- No service has a real AWS identity yet ([ACCESS.md](ACCESS.md), section 3).
- The host worker has no Anthropic federation rule yet. The Lambda rule matches
  only the Lambda role ARN, so on the host every `ai_complete` step fails at
  token exchange (HTTP 401). Create the `dapier-host-worker` rule (with its
  own service account) and update the
  `llm` connection before opening (see
  `docs/anthropic-workload-identity.md`, "Host worker"); `dapier connections
  test llm` must pass using the host worker identity first.
- The credential key and its escrow copy do not exist. `credentials_copy.py` refuses a
  live client until this is settled, so step 6 below has no live command.
- `freeze.py` has only planned against live AWS. `final_delta.py` has read real exports
  (`status`, manifests, changes) but not requested any. `queue_return.py` and the
  `reverse_apply.py` command have never met it.
- The SQS queue policy accepts only Dapier's producer roles. Which role
  `queue_return.py` may use for a rollback is not settled.

Commands below are `python -m tools.pg_rehearsal.<name>`. `STATE` is the freeze state
file, `T` the freeze second. Database access comes from the `PG*` variables.

## Before the window

| # | Step | Go on when |
|---|---|---|
| 1 | Run `schema.sql`, then load the baseline: `import_snapshot --paced`, with `PGDATABASE=dapier` for production. Move it forward on the day of the window, so that it is about 5 hours old at the freeze. The tool accepts 15 minutes to 24 hours, but the final delta is applied in one go, without the WAL pacing of the first load. About 20 hours of changes wrote 230 MB of WAL within about a minute, above the 200 MB per minute the paced load allows itself | It reports every range matched |
| 2 | Install `journal.sql`, `queue.sql`, `service.sql`, `expiry.sql`, `alarms.sql`, `render.sql`, then `access.sql` with the name of every service role. As a superuser, run `leakproof.sql` | |
| 3 | Back up the database, restore it elsewhere, open the credentials there with the escrow copy of the key | Restore matches |
| 4 | Pick a time away from the 03:00 UTC backup. Stop deploys and rule edits. Tell API and CLI users | Agreed in writing |
| 5 | `freeze plan --stack <stack>` | Inventory is as expected |
| 6 | `cutover_check ready --role <each service role>` | It prints GO |
| 7 | Create the `dapier-host-worker` Anthropic federation rule and service account (Console, org admin; exact subject `arn:aws:iam::817685572750:role/dapier-host-worker`), record their ids, `dapier connections import llm --provider llm --config-file llm.json` with the new `federation_rule_id`/`service_account_id`, then `dapier connections test llm` on the host worker identity | Test exits 0 (OK/reply) |

## Window, about 35 minutes

`timed_window.py` ran steps 1 to 10 in real time on synthetic rows of production size: 31 minutes
to the open gate. Step 5 took a third of the time of the earlier runs on real rows, so plan with
those. AWS was fake there, and the export time and
the file copy were waits of a given length. Steps 1 and 2 always take about 26 minutes, because
the tool waits out the longest function limit even if nothing runs. Step 11 was not part of it.

| # | Step | Go on when | Time |
|---|---|---|---|
| 1 | `freeze freeze --stack <stack> --state STATE --execute --confirm-stack <stack>`. Keep STATE on a durable disk. After an interruption, repeat it | It returns `fenced_at` | 1 min |
| 2 | `freeze verify --stack <stack> --state STATE`, repeated | It returns `freeze_second`: this is T | 25 min |
| 3 | `final_delta request --freeze-second T --exports FILE --freeze-state STATE --execute`. Repeating it asks for nothing new | 32 exports requested | |
| 4 | `final_delta status --freeze-second T --exports FILE` | Exit code 0 | 3 min |
| 5 | `final_delta apply --freeze-second T --exports FILE`. Without AWS access on that host, copy the files first and set `DAPIER_EXPORT_FOLDER` | "Every row equals the full export" | 6 min |
| 6 | `credentials_copy --execute --freeze-state STATE --key-file KEYS`. It copies the three credential tables, encrypted, and can be repeated until a service has written | Counts match | 1 min |
| 7 | `freeze verify` again | T is unchanged | |
| 8 | `cutover_check open --freeze-second T --key-file KEYS --role <each>` | It prints GO | |
| 9 | Start the services in the order below | Point of no simple return | |
| 10 | `freeze release --stack <stack> --state STATE --execute --confirm-stack <stack>`. Mail that SES stored in S3 reaches the queue again. AWS drops it after six hours | It names two functions | |
| 11 | Move the public address ([ADDRESS.md](ADDRESS.md)) | Every sender reaches the host | 5 min |

Services, all `python -m src.dapier.postgres.<name>`, each with its own database role:

1. `worker --queue EventQueue`, `worker --queue DropboxQueue`, `render_worker` with the
   render box, and `worker_calls`. `INBOUND_EMAIL_QUEUE_ARN` must be the real queue's ARN.
   Without it the first refuses to start.
2. `scheduler`, then `jobs`. After five minutes, `alarms`: it reports a job runner that has
   not finished anything yet. `alarms --once` prints what is wrong and mails nothing.
3. `bridge --queue-url URL --queue NAME --allow-consume` for `EventQueue`, `RenderQueue` and
   `DropboxQueue`.
4. `api_server`.

The host's service manager must restart them and wait 60 seconds for a stop. A worker
finishes or returns its messages in 30 seconds, a bridge ends its poll in 20, or 25 if
the answer is lost.

**Stop rule.** If a step before 9 fails and a repeat does not fix it, run
`freeze unfreeze --stack <stack> --state STATE --execute --confirm-stack <stack>` and
stay on AWS. Repeat it while it reports pending mappings. Nothing is lost: AWS was
only paused.

## After opening

1. Run `alarms --once`. Check one run of each trigger type. Compare the next run
   of every rate schedule with its last run on AWS: rates count from the last save.
2. Reconcile what the senders may not have retried: Zoom recordings, Slack history,
   the Dropbox cursor, Telegram pending updates, failed GitHub deliveries.
3. Leave the rest of AWS frozen, not deleted, until the rollback window closes.

## Rollback after opening

1. Stop the bridges, scheduler, clock jobs, alarms and API. New mail then waits in SQS again.
2. Let the workers finish what they hold, then stop them. The queue need not be empty.
3. `reverse_apply --freeze-state STATE --key-file KEYS --execute`. Repeat it if it
   stops. A `ReplayConflict` means something else wrote to DynamoDB: find out what
   before going on. Rows that AWS expired in the meantime are not a conflict.
4. Run `python -m src.dapier.postgres.expire`, replay once more, then compare every row on both sides. AWS
   may already have dropped a row, or not yet dropped one, whose expiry has passed.
   Any other difference stops the rollback.
5. Set `INBOUND_EMAIL_QUEUE_ARN`, then `queue_return --url QUEUE=URL ...` for the three queues and their dead-letter
   queues. It only counts. Read the counts, then add `--execute`.
   - Mail that was not trusted with its original sender stays behind and is counted.
     SQS would stamp a trusted sender on it.
   - Ticks stay behind. EventBridge makes its own after the unfreeze. A cron run due
     during the outage does not come back: start it by hand.
6. `cutover_check rollback`. It prints GO when every change is replayed and no message
   is left. Untrusted mail keeps it at NO-GO until someone has looked at it.
7. `freeze unfreeze`, as in the stop rule. Then restore the public address.

In rehearsal the replay ran at 80 to 100 changes a second against a local DynamoDB
held to one core, so a day of changes took about 11 minutes. Real DynamoDB has not
been timed.
