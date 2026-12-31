# Dapier on a host

`compose.yml` runs every service of `src/dapier/postgres` from one image, and the render box
from a second one. The order of a cutover is in `tools/pg_rehearsal/CUTOVER.md`, the reasons
for the split are in `tools/pg_rehearsal/ACCESS.md`.

## Images

    docker build -f deploy/host/Dockerfile -t dapier-host:COMMIT .
    docker build -f deploy/host/render-box.Dockerfile --build-arg RENDERER=IMAGE@DIGEST -t dapier-render-box:COMMIT .

Both get the same tag, which is `DAPIER_VERSION`. The renderer image must come from the
banner-generator commit named in `Dockerfile`, or have been compared with it.

## What the host provides

An environment file for `docker compose --env-file`:

| Variable | Value |
|---|---|
| `DAPIER_VERSION` | Tag of both images |
| `DAPIER_NETWORK` | Existing Docker network with the TLS proxy and PostgreSQL on it |
| `DAPIER_DB_HOST`, `DAPIER_DB_PORT` (5432), `DAPIER_DB_NAME` | PostgreSQL itself, not PgBouncer: the services set their time limits with start-up options, which PgBouncer refuses |
| `DAPIER_SECRETS` | Absolute path of the folders below |
| `DAPIER_SETTINGS` | Absolute path of a filled `dapier.env.example` |
| `DAPIER_ROUTE_FILE` | The filled `traefik-dapier.yml`, in the folder that Traefik watches. A deploy changes the API's name in it |
| `DAPIER_PROXY` (127.0.0.1:443) | Where the host reaches Traefik's HTTPS entry point |
| `DAPIER_BRIDGE_EVENT_URL`, `_RENDER_URL`, `_DROPBOX_URL` | The live SQS queues. A bridge without one does not start |

One folder per service in `DAPIER_SECRETS`, mounted read-only at `/etc/dapier`. Folder (0500)
and files (0400) belong to the service's user:

| Folder | User ID | Database role in `pgpass` | `credentials.json` | `aws.config` |
|---|---|---|---|---|
| `api` | 10001 | `dapier_api` | yes | API |
| `worker` | 10002 | `dapier_worker` | yes | worker |
| `dropbox` | 10003 | `dapier_dropbox` | yes | worker |
| `worker-calls` | 10004 | `dapier_worker` | yes | worker |
| `render` | 10005 | `dapier_render` | no | render |
| `scheduler` | 10007 | `dapier_scheduler` | no | no |
| `jobs` | 10008 | `dapier_jobs` | yes | jobs |
| `alarms` | 10009 | `dapier_jobs` | no | jobs, for SES |
| `bridge` | 10010 | `dapier_bridge` | no | bridge |

The render box (10006) gets nothing.

- `pgpass`: one line, `HOST:PORT:DATABASE:ROLE:PASSWORD`, with the values of the environment file.
- `credentials.json`: the key file of `credential_store create`, the same key in each copy.
- `aws.config`: one identity per name in the table. With IAM Roles Anywhere, next to
  `aws.crt` and `aws.key`:

      [default]
      region = eu-west-1
      credential_process = aws_signing_helper credential-process --certificate /etc/dapier/aws.crt --private-key /etc/dapier/aws.key --trust-anchor-arn ARN --profile-arn ARN --role-arn ARN --session-duration 7200

A bridge also needs `sqs:GetQueueAttributes`: it reads the queue's ARN when it starts.

## Start and stop

`up -d` leaves out alarms and bridges, which have the profiles `alarms` and `bridges`. To
start in the runbook's order, name the services. No port is published: the proxy reaches
`dapier-api:8080` on `DAPIER_NETWORK`, and so does every other container there. A caller that
skips the proxy can invent its address in `X-Forwarded-For`, which rate limits and the audit log use.

API, workers, worker calls and render box have health checks. Scheduler, jobs, alarms and bridges
have none: Docker restarts them if they stop, and the database alarms notice silence.

## Deploy

`deploy.sh SSH_HOST COMMIT` builds the image and runs `switch.sh` on the host. That starts
`dapier-api-next` with the new version, points the proxy's route at it and waits until a request
arrives there. It replaces `dapier-api`, points the route back in the same way, replaces every
other service and removes `dapier-api-next`. The render box keeps the image it runs
from, also if a clean-up on the host removed that image's name. A stopping API answers whoever has connected. A stopping worker-calls
service does too, and new callers wait up to 10 seconds for the next one. If the new API does
not start, nothing changes.

## Certificates

- **Public address.** Traefik renews it 30 days before it ends. Nothing to do.
- **AWS.** `renew-certificates.sh SSH_HOST CA_FOLDER` runs every day on the machine that holds the
  CA, never on the host. Below 45 days it signs new certificates for the same keys, installs them
  and opens an AWS session with each. If AWS refuses one, the old one goes back and the script
  fails. `--force` renews now. Nothing restarts: a service reads the file at its next AWS session.
  The CA itself ends after 5 years, and a new one needs a new trust anchor.

## Smoke test

    deploy/host/smoke/run.sh COMMIT /absolute/new/folder
    deploy/host/smoke/deploy.sh COMMIT /absolute/new/folder    a deploy under load, through Traefik
    deploy/host/smoke/down.sh /absolute/new/folder

It runs `compose.yml` unchanged against a throwaway PostgreSQL and a fake AWS, on a network
without internet: webhook, schedule, code step, rendering, the three bridges, a killed service
and a database restart. It proves nothing about real AWS permissions or providers.
