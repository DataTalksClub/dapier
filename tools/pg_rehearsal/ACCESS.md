# Dapier off Lambda: credential key, app wiring and worker identity

A design with a staging rehearsal. Nothing here is applied: no key, certificate,
IAM role or Anthropic rule has been created. Background is in [DESIGN.md](DESIGN.md)
sections 5 and 6, the order of work in [CUTOVER.md](CUTOVER.md).

## 1. The credential key

`CredentialsTable.value` is encrypted before it reaches PostgreSQL
(`credentials_copy.py`). The key must never be in PostgreSQL, its WAL or its backups.

**Choice: a key file on the application host.** AWS KMS was the alternative. It
would make every credential read depend on the account we are leaving, and the
exit would need a second re-encryption.

| Property | Rule |
|---|---|
| Creation | `python -m tools.pg_rehearsal.credential_store create <path> --name <id>` on the host. It prints a fingerprint, never the key, and never replaces a file |
| Location | Private to the service user (mode 0400 or 0600), outside the repository, images, environment variables and the PostgreSQL host's backup set |
| Loading | `load_codec` refuses links, other owners and files that group or others can read |
| Escrow | One copy encrypted to the operators, stored away from the database backups. Compare fingerprints and open one restored backup with the escrow copy before cutover |
| Start-up | `check` opens every stored credential. A service that fails it must not start |
| Rotation | Add a key, make it active, re-encrypt with `rotate_value`, then remove the old key only when no retained backup needs it |

A backup without the escrow copy cannot give back the credentials. Losing both the
host and the escrow means reconnecting every provider by hand.

**Why the start-up check matters.** `oauth_clients.stored_client` and the daily
connection digest treat any storage error as "not configured". With a wrong key the
application would look unconfigured and expiry warnings would stop, without an error.

Processes that need the key today: API, worker, Dropbox resolver, connection digest
and Telegram health check. The bridge, scheduler, renderer and backup job do not.

## 2. Wiring the application

About 35 modules called `boto3.resource("dynamodb")` themselves. The staging worker
replaced that function, which is acceptable in a test and not in production.

1. **One seam, no behaviour change.** Add one function in `src/dapier` that returns
   the table resource, and make every module use it. It keeps returning boto3, so
   this can ship on AWS long before the cutover. The function is `store.table()` in
   `src/dapier/store.py`. Every module in `src/dapier` and `plugins` uses it, and a
   test fails if one opens a table itself. Two things stay on AWS clients: the backup
   job's table scan, and DataOps' own secrets table.
2. **A PostgreSQL backend behind the seam.** Done, in `src/dapier/postgres`. A service
   calls `open_key_file()` and `install()`. An unreadable key file stops the process.
   Without a key the credentials table refuses every call. Lambda code never imports
   the package, and a test checks that.
3. **Queue and schedules.** Done. `store.queue()` returns SQS, or the PostgreSQL queue
   behind the same `send_message`. A test fails if a module makes an SQS client itself.
   On PostgreSQL there are no EventBridge rules: the scheduler reads the trigger tables,
   so saving, pausing or deleting a trigger is enough.
4. **Entry points on the host.** All in `src/dapier/postgres`: `worker`, `worker_calls`,
   `render_worker`, `bridge`, `api_server`, `scheduler`, `jobs` and `alarms`. They contain no
   test code. `staging.py` runs them with fake AWS clients and a closed network.
5. **Metrics.** `store.metrics()` returns CloudWatch, or a small table behind the same call.

### API server

`src/dapier/api/server.py` gives the router the event that API Gateway sends, from the
same list of routes; a test compares the list with `template.yaml`. As on Lambda, each
process takes one request at a time and has 30 s. It listens on the local machine only
and needs a TLS proxy in front, which must append the caller to `X-Forwarded-For`.

### Clock jobs

`src/dapier/jobs.py` lists the scheduled functions, again compared with the template:
YouTube renewal, refusal heartbeat, both digests and the Telegram check. The runner adds
the clean-up of expired rows and handled messages. Each run has a time limit and three
attempts, and two runners never repeat one. The DynamoDB backup is not among them:
PostgreSQL has its own.

### Alarms

`alarms` replaces the CloudWatch alarms, with the same limits. It checks once a minute and
mails a change once, through SES, to the same operator addresses.

| Alarm | On AWS today |
|---|---|
| Oldest message 30 minutes, 100 waiting | EventQueue only. On the host all three queues, because a stopped worker is possible there. The 30 minutes count from when a worker could take the message, so one that waits for its next try is no alarm. SQS counts from its arrival |
| Dead letters, worker errors | Same. A further dead letter is mailed again, where AWS stays silent |
| Clock jobs | On the first error. Here after the third attempt |
| No mail for 12 hours, refused senders, Telegram | Same |
| Job runner stopped, a schedule that did not fire | New. EventBridge does not need them |
| Backup | Not here: it belongs to the PostgreSQL backups |

A failed mail is tried again a minute later. The job runner checks that the alarm service
still runs, and the alarm service checks the job runner. If the whole host or the database
is gone, neither can mail: the outside probes of `/health` and of PostgreSQL cover that.

Rehearsed on synthetic rows, with the application's own functions unchanged: provider
credentials, OAuth clients, versioned token refresh, API tokens and device sessions
all work on encrypted storage, and none of the secrets appears in the stored rows
(`test_credential_store.py`). These tests go through the seam and fail on any call to
DynamoDB. `DAPIER_STORE=postgres` selects PostgreSQL. An unknown value, or PostgreSQL
without an installed backend, is an error and never falls back to DynamoDB.

### Database permissions replace IAM

Today IAM stops the worker from reading API tokens and from changing operator
credentials. One shared database login would remove that. `access.sql` copies the
worker's IAM policy into row policies:

- It reads credentials, but writes only `oauth#*`, for token refresh.
- It cannot see API tokens, device sessions, grants or the audit log.
- It has no direct access to the partitions, where row policies would not apply.

The API, Dropbox resolver and clock jobs get theirs the same way. A test tries every table
under each role and compares the result with the IAM policies in `template.yaml`. One
difference is needed: the worker can read the paid usage table, because PostgreSQL must
see a row to replace it. The clock jobs share one role, which holds the union of their
five policies.

Queues follow the same rule. The database stamps the sender of each message from the role,
and mail is trusted only from the worker and the API. The bridge and the scheduler can add
messages of their own kind only, and the scheduler reads no rows except enabled triggers.

The worker pauses a workflow after repeated failures, but may only read definitions, as in
`template.yaml`. On AWS that write is refused and the workflow stays on. Here the function
`pause_workflow` sets the pause for it and can change nothing else in a definition.

A forbidden `DELETE` affects no row instead of raising an error. No service may log in as
the table owner.

The reverse journal's trigger writes with its owner's rights, because a service has no
access to the journal. Only the table owner can switch the journal off, which the copy
tools do: rows that come from DynamoDB must not be replayed to it.

## 3. Worker identity in AWS

The worker still needs AWS after the move: S3, SES, one role in another account, the
team secrets table with KMS, and the token that logs it in to Anthropic.

**Choice: IAM Roles Anywhere.** The host holds a certificate from our own small CA
and exchanges it for short sessions of one dedicated role.

| Option | Verdict |
|---|---|
| IAM Roles Anywhere | Short sessions, own CA allowed, revocable, no stored AWS key |
| IAM user with an access key | Rejected: a permanent key on a host |
| Our own OIDC issuer | Rejected: needs a public issuer and signing keys to look after |
| Anthropic API key instead of a token | The plugin already supports it. Keep it as a fallback only, because it does not expire |

### Setup, once approved

1. **CA.** Create it offline. The host certificate has `CA: false`, digital signature
   usage and SHA-256, lasts 90 days and is renewed monthly. Alarm at 14 days left.
2. **Trust anchor and profile** in the sandbox account, sessions of 2 hours.
3. **New role** for this worker only. Principal `rolesanywhere.amazonaws.com` with
   `sts:AssumeRole`, `sts:TagSession` and `sts:SetSourceIdentity`, limited to the
   trust anchor's ARN **and** the certificate's common name. AWS recommends these
   conditions but does not require them. Without them any certificate from the CA
   would match.
4. **Host.** AWS's credential helper through `credential_process`, with the private
   key readable by the service user only. Do not use its `serve` mode: any local
   process could ask it for credentials.
5. **Revocation.** Import a revocation list. There is no OCSP. Removing the role's
   permissions is the fast stop.

### Permissions

Taken from `WorkerFunction` in `template.yaml`, without the DynamoDB tables and SQS
queues that move to PostgreSQL.

| Permission | Scope | Change from today |
|---|---|---|
| S3 read and write | Mail staging, render artifacts, DataOps email documents | none |
| S3 read | Inbound mail bucket | none |
| S3 write | Zoom transcripts | none |
| `sts:AssumeRole` | The configured provider role in the main account | none |
| `dynamodb:GetItem`, `kms:Decrypt` | Team secrets table, the four existing secret names | none |
| `ses:SendEmail`, `ses:SendRawEmail` | Verified identities, `ses:FromAddress` limited to known senders | tighter, today `*` |
| `sts:GetWebIdentityToken` | Audience Anthropic, RS256, at most 900 s | none |
| `cloudwatch:PutMetricData` | Namespace `Dapier/Triggers` | not needed on the host: metrics go to PostgreSQL |

The bridge gets its own certificate and a role that can only receive, delete and read
the attributes of the three queues. The API and daily jobs get their own as well.

### What depends on the role name

- **Anthropic.** The token's subject is the role ARN, so `plugins/llm` needs no code
  change. Create a **second** rule for the new role and keep the Lambda rule until
  the rollback window closes. The connection stores the rule ID, so it changes at
  cutover and changes back on rollback.
- **The role in the main account** trusts Dapier's roles by name pattern. Add the new roles
  there with `sts:AssumeRole`, `sts:SetSourceIdentity` and `sts:TagSession`, and allow the last
  two in the roles' own policy as well: Roles Anywhere sessions carry a source identity and
  tags, and AWS refuses the call without them.
- **Bucket and KMS key policies** need no change: checked on 30 December 2026, Dapier's four
  own buckets have no policy, the DataOps documents bucket only refuses plain HTTP, and the
  team secrets key trusts the account, so the role's own policy decides. The inbound mail
  bucket in the main account names the Lambda roles: add the worker and the API role.
- **Trusted mail publishers.** `EMAIL_PUBLISHER_ROLE_IDS` holds Lambda role IDs. The
  PostgreSQL service supplies its own sender ID instead.

### Session length

Hub attachment links are promised for one hour, but a signed link dies with the
session that signed it. botocore starts refreshing with 15 minutes left and only
insists at 10, so a long-lived process could hand out links that last 10 minutes. It
could also ask for a 900 second identity token from a session with less time left,
which AWS refuses.

The worker runs each job in a new process, so each job can get its own 2 hour session.
Do not create AWS clients before the fork or share sessions between jobs. The cost is
one extra AWS call per job that uses AWS, and one Anthropic exchange per job that uses
the LLM connection.

Do not restrict the role to the host's IP address: the links are opened from other
machines and would stop working.

### Synchronous calls from the API

The API calls the worker Lambda for connection tests, token issue and LLM test steps.
Off Lambda, these run in a small service next to the worker, with the worker's
identity, on a local socket that only the API user can open. It keeps the same three
operations and refuses the rest.

`worker_calls` does this. The API uses it when `WORKER_RPC_SOCKET` is set,
and does not fall back to Lambda if it fails.

- **Caller:** the socket is open to its owner and group only, and the service also
  checks the caller's user ID, which the kernel supplies.
- **Isolation:** each request runs in its own process with a time limit, 60 s by
  default. A crash or a hang fails that request only.
- **Load:** four requests run at once and the rest wait. A stop finishes running ones.
- **Start:** it refuses to serve if any stored credential cannot be opened.

Before production: run it with the real AWS session. The
API's own request limit must be longer than the slowest call it waits for.

### Rendering

The renderer runs Chromium without its own sandbox on HTML from outside emails. On
Lambda a virtual machine surrounds it. On a host the work is split in two:

- **Render box** (`src/dapier/render_box.py`, `deploy/host/render-box.Dockerfile`): a container with no network,
  no credentials, no database and a read-only disk. It gets HTML and page options over
  a local socket and returns the document. One request at a time, 120 s at most.
- **Render worker** (`render_worker`): claims RenderQueue, reads and writes the
  files, sends the completion. It never opens the HTML in a browser and needs no access
  to Docker. Its database role can call four functions (`render.sql`) and read no table.
  Its AWS role needs only the render artifacts bucket.

The completion and the acknowledgement commit together. After three failures a job goes
to the dead-letter queue, as today.

**Job IDs.** Dapier's contain colons. The renderer has refused those since
banner-generator `b9b53cb` (5 November 2026), so a newly built image fails every Dapier
job. The worker gives the renderer a hash and keeps the real ID in the file metadata and
the completion.

Checked on 30 December 2026: it runs with a real S3 session (`test_live_aws.py`), and seven
synthetic documents came out identical, to the pixel, from the new image and the live one.
Repeat the comparison if the image is built again.

### Risk that stays

The render box is reused, so a document that breaks out of Chromium could see later
documents. Lambda reuses its environments in the same way. JavaScript is off.


Python code steps run inside the worker process behind an allowlist, as on Lambda. A
sandbox escape would reach the credential key and the AWS session. The database role
limits what it can change. Moving code steps to a process without either is a later
improvement.

## 4. Proof before production

1. A certificate with another name, an expired one and a revoked one are refused.
2. The new role passes one allowed and one denied call per row of the table above.
3. An Anthropic exchange works from the new role. The operator role is still refused.
4. A Hub link signed at the end of a job opens 55 minutes later.
5. The start-up check passes on a restored backup with the escrow copy of the key.
6. All worker fixtures pass under the restricted database role.

## 5. Decisions needed

- Who holds the escrow copy of the credential key and the offline CA.
- Approval to create the trust anchor, roles and second Anthropic rule.

## Sources

- [Roles Anywhere trust model](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/trust-model.html),
  [sessions](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/authentication-create-session.html),
  [credential helper](https://docs.aws.amazon.com/rolesanywhere/latest/userguide/credential-helper.html)
- [GetWebIdentityToken](https://docs.aws.amazon.com/STS/latest/APIReference/API_GetWebIdentityToken.html),
  [token claims](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_token_claims.html)
- [SES sending policies](https://docs.aws.amazon.com/ses/latest/dg/control-user-access.html)
- [Anthropic federation with AWS](https://platform.claude.com/docs/en/manage-claude/wif-providers/aws),
  [rules and limits](https://platform.claude.com/docs/en/manage-claude/wif-reference)
