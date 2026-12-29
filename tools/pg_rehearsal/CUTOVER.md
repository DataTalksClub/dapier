# Dapier cutover runbook (draft)

Nothing here runs without an agreed production window. The reasons behind each step
are in [DESIGN.md](DESIGN.md), section 5.

## Not ready yet

These block a real cutover. The rehearsal covers the data path and the tools.

- The application still talks to DynamoDB, SQS and EventBridge. The PostgreSQL
  adapters are rehearsal code.
- Workers off Lambda need an AWS identity, an Anthropic rule for it, the synchronous
  RPC path and the render worker. The design is in [ACCESS.md](ACCESS.md).
- The credential key and its escrow copy do not exist yet (ACCESS.md, section 1).
  `credentials_copy.py` refuses a live client until this is settled.
- Database permissions are rehearsed for the worker only (`access.sql`).
- `freeze.py` has only planned against live AWS. It has never frozen production.

## Before the window

1. Load and verify a baseline with `import_snapshot.py`. Move it forward with
   `delta_apply.py` so the last delta covers less than 24 hours and at least 15 minutes.
2. Take a database backup and restore it somewhere else as a check.
3. Install `journal.sql`, `queue.sql` and `service.sql`. Grant the tick permission
   to the scheduler role only.
4. Pick a time away from the 03:00 UTC backup. Stop deploys and rule edits.
   Tell API and CLI users.
5. Run `freeze.py plan` and read it.
6. Prepare the export download on the machine that loads the data.

## Window (about 35 minutes)

1. `freeze.py freeze --execute --confirm-stack <stack>`. Keep the state file on a
   durable disk. After an interruption, run the same command again.
2. `freeze.py verify` until it returns the freeze second T.
3. Request the incremental export (baseline to T) and the full export at T.
4. Run `delta_apply.py`. It commits only if every row equals the full export.
5. Copy the three credential tables with `credentials_copy.py`.
6. Run `freeze.py verify` again. T must be unchanged.
7. Open the PostgreSQL workers, then the scheduler, then the queue bridge, then
   the API.

**Stop rule:** if any step before 7 fails, run `freeze.py unfreeze --execute
--confirm-stack <stack>` and stay on AWS. Repeat it while it reports pending
mappings.

## After opening

1. Check queue age, dead letters and one run of each trigger type.
2. Reconcile what the senders may not have retried: Zoom recordings, Slack history,
   the Dropbox cursor, Telegram pending updates, failed GitHub deliveries.
3. Leave AWS frozen, not deleted, until the rollback window closes.

## Rollback after opening

1. Stop the bridge, scheduler and API. New mail then waits in SQS again.
2. Let the workers empty the PostgreSQL queue, including delayed retries, then stop
   them. Bridged messages were deleted from SQS, so an unprocessed one exists only
   here. If the workers themselves are broken, or messages are dead-lettered, keep
   the table and handle those by hand: **no tool returns them to SQS yet.**
3. Run `reverse_apply.replay` with `rollback_image` for the credentials. Continue
   it with the same lane count if it stops. A `ReplayConflict` means something
   else wrote to DynamoDB: find out what before going on.
4. Compare every row on both sides. In rehearsal the replay ran at 80 to
   100 changes a second against a local DynamoDB held to one core, so a day of
   changes took about 11 minutes. Real DynamoDB has not been timed.
5. `freeze.py unfreeze --execute --confirm-stack <stack>`.
