"""Roles, schema, secrets folders and synthetic rows for run.sh, the way a host gets them."""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys

import boto3
import psycopg

OUT, SQL = Path("/out"), Path("/app/tools/pg_rehearsal")
PG = "dapier-smoke-pg"
# folder: (user ID, database role, credential key, AWS)
FOLDERS = {"api": (10001, "api", True, True), "worker": (10002, "worker", True, True),
           "dropbox": (10003, "dropbox", True, True), "worker-calls": (10004, "worker", True, True),
           "render": (10005, "render", False, True), "scheduler": (10007, "scheduler", False, False),
           "jobs": (10008, "jobs", True, True), "alarms": (10009, "jobs", False, True),
           "bridge": (10010, "bridge", False, True)}
ROLES = sorted({role for _, role, _, _ in FOLDERS.values()})
AWS = """[default]
region = eu-west-1
endpoint_url = http://dapier-smoke-aws:5000
credential_process = /bin/echo '{"Version": 1, "AccessKeyId": "testing", "SecretAccessKey": "testing", "SessionToken": "testing", "Expiration": "2099-01-01T00:00:00Z"}'
"""
EXAMPLES = {"INBOUND_EMAIL_QUEUE_ARN": "arn:aws:sqs:eu-west-1:123456789012:events", "RENDER_ARTIFACTS_BUCKET": "smoke-render",
            "DAPIER_EMAIL_REGION": "eu-west-1", "TEAM_SECRETS_REGION": "eu-west-1", "DAPIER_ERROR_DIGEST_DAYS": "1",
            "DAPIER_CONNECTION_DIGEST_HOURS": "24", "DAPIER_EMAIL_SENDER": "sender@example.com",
            "DAPIER_ALERT_SENDER": "alerts@example.com", "DAPIER_NOTIFY_EMAIL": "operator@example.com",
            "TRIGGER_EMAIL_DOMAIN": "example.com"}

# The database: each service logs in with its own role, the tables belong to another one.
passwords = {role: secrets.token_hex(16) for role in ROLES}
with psycopg.connect(host=PG, user="postgres", password="smoke", autocommit=True) as admin:
    admin.execute("CREATE ROLE dapier_owner LOGIN PASSWORD 'smoke'")
    admin.execute("CREATE DATABASE dapier OWNER dapier_owner")
    for role, password in passwords.items():
        admin.execute(f"CREATE ROLE dapier_{role} LOGIN PASSWORD '{password}'")
os.environ.update(PGHOST=PG, PGDATABASE="dapier", PGUSER="dapier_owner", PGPASSWORD="smoke")
with psycopg.connect(autocommit=True) as owner:
    for role in ROLES:
        owner.execute(f"SET dapier.{role}_role = 'dapier_{role}'")
    for name in ("schema", "journal", "queue", "service", "expiry", "alarms", "render", "access"):
        owner.execute((SQL / f"{name}.sql").read_text())

# The secrets folders.
from src.dapier.postgres.credentials import create_key_file, load_codec

create_key_file(OUT / "key.json", "smoke")
for folder, (uid, role, key, aws) in FOLDERS.items():
    path = OUT / "secrets" / folder
    path.mkdir(parents=True)
    (path / "pgpass").write_text(f"{PG}:5432:dapier:dapier_{role}:{passwords[role]}\n")
    if aws:
        (path / "aws.config").write_text(AWS)
    if key:
        shutil.copy(OUT / "key.json", path / "credentials.json")
    for file in path.iterdir():
        file.chmod(0o400)
        os.chown(file, uid, uid)
    path.chmod(0o500)
    os.chown(path, uid, uid)

# The settings.
names = re.findall(r"^([A-Z0-9_]+)=", Path("/deploy/host/dapier.env.example").read_text(), re.M)
(OUT / "dapier.env").write_text("".join(
    f"{name}={EXAMPLES.get(name, 'https://dapier.example' if name.endswith(('URL', 'ISSUER', 'RESOURCE')) else '')}\n" for name in names))
endpoint = "http://dapier-smoke-aws:5000/123456789012"
(OUT / "host.env").write_text(f"""DAPIER_VERSION={sys.argv[1]}
DAPIER_NETWORK=dapier-smoke
DAPIER_DB_HOST={PG}
DAPIER_DB_NAME=dapier
DAPIER_SECRETS={sys.argv[2]}/secrets
DAPIER_SETTINGS={sys.argv[2]}/dapier.env
DAPIER_BRIDGE_EVENT_URL={endpoint}/events
DAPIER_BRIDGE_RENDER_URL={endpoint}/render
DAPIER_BRIDGE_DROPBOX_URL={endpoint}/dropbox
""")
(OUT / "host.env").chmod(0o644)

# AWS, a workflow and a caller.
(OUT / "aws.config").write_text(AWS)
os.environ.update(AWS_CONFIG_FILE=str(OUT / "aws.config"), RENDER_ARTIFACTS_BUCKET="smoke-render", HOOKS_BASE_URL="https://dapier.example")
boto3.client("s3").create_bucket(Bucket="smoke-render", CreateBucketConfiguration={"LocationConstraint": "eu-west-1"})
for sender in ("sender@example.com", "alerts@example.com"):
    boto3.client("ses").verify_email_identity(EmailAddress=sender)
for queue in ("events", "render", "dropbox"):
    boto3.client("sqs").create_queue(QueueName=queue)

from src.dapier import postgres, store

postgres.install(load_codec(OUT / "key.json"))
from src.dapier.auth import device_sessions
from src.dapier.triggers import hook_triggers
from src.dapier.triggers.published_workflows import publish

for connector, event in (("webhook", "request.received"), ("schedule", "schedule.triggered")):
    publish({"id": f"on-{connector}", "enabled": True, "notify": [], "auto_pause_after": False,
             "trigger": {"connector": connector, "event": event},
             "actions": [
                 {"id": "sum", "type": "js", "code": "return {html: '<h1>Receipt ' + (6 * 7) + '</h1>'};"},
                 {"id": "pdf", "type": "render_html_to_pdf", "input_field": "html", "input_value": "{steps.sum.output.result.html}",
                  "output_bucket_env": "RENDER_ARTIFACTS_BUCKET", "output_key": f"{connector}/{{event_id}}.pdf"}]})
status, _ = hook_triggers.api_save({"name": "shop", "kind": "webhook"}, "operator")
assert status == 200
hook = store.table("HOOK_TRIGGERS_TABLE").get_item(Key={"hook_id": "shop"})["Item"]["token"]
token = next(value for value in device_sessions.create_session("subject", "fixture@example.com")
             if str(value).startswith(device_sessions.PREFIX))
(OUT / "tokens.json").write_text(json.dumps({"hook": hook, "session": token}))
print("seeded")
