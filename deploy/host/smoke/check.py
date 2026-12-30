"""What run.sh expects of the running services: the paths of a webhook, a schedule and both bridges."""
import io
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

import boto3
import psycopg
from pypdf import PdfReader

os.environ["AWS_CONFIG_FILE"] = "/out/aws.config"
tokens = json.loads(Path(os.environ["SMOKE_TOKENS"]).read_text())
database = psycopg.connect(host="dapier-smoke-pg", dbname="dapier", user="dapier_owner", password="smoke", autocommit=True)
s3, sqs = boto3.client("s3"), boto3.client("sqs")
QUEUES = "http://dapier-smoke-aws:5000/123456789012"


def ask(method, path, body=None, bearer=None):
    request = urllib.request.Request(f"http://dapier-api:8080{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {bearer}"} if bearer else {})})
    try:
        with urllib.request.urlopen(request, timeout=35) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def wait_for(what, found, timeout=150):
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if result := found():
            print(f"ok {what} ({time.monotonic() - started:.1f} s)", flush=True)
            return result
        time.sleep(0.3)
    raise SystemExit(f"not reached: {what}")


def documents(prefix):
    return [item["Key"] for item in s3.list_objects_v2(Bucket="smoke-render", Prefix=prefix).get("Contents", [])]


def runs(workflow):
    return database.execute("SELECT count(*) FROM dapier_v1.items WHERE source = 'ExecutionsTable' AND item::text LIKE %s",
                            (f"%{workflow}%",)).fetchone()[0]


if "again" in sys.argv:  # after run.sh killed the socket services and restarted the database
    before = len(documents("webhook/"))
    wait_for("the API answers again", lambda: ask("POST", "/hooks/webhook/shop", {"order": 2}, tokens["hook"])[0] == 202)
    wait_for("a webhook became a document again", lambda: len(documents("webhook/")) > before)
    raise SystemExit

assert ask("GET", "/health")[0] == 200
assert ask("GET", "/")[0] == 200
assert ask("GET", "/api/agent/schedule-triggers")[0] == 401
status, body = ask("PUT", "/api/agent/schedule-triggers", {"name": "tick", "expression": "cron(* * * * ? *)"}, tokens["session"])
assert status == 200, (status, body)
assert ask("POST", "/hooks/webhook/shop", {"order": 1}, tokens["hook"])[0] == 202
wait_for("the webhook became a run", lambda: runs("on-webhook"))
key = wait_for("its document came out of the render box", lambda: documents("webhook/"))[0]
text = PdfReader(io.BytesIO(s3.get_object(Bucket="smoke-render", Key=key)["Body"].read())).pages[0].extract_text()
assert "Receipt 42" in text, text
sender, = database.execute("SELECT system_attributes ->> 'SenderId' FROM dapier_v1.queue_messages WHERE body::text LIKE '%order%' LIMIT 1").fetchone()
assert sender == "dapier-api:host", sender

# The same event and a render job, now through the bridges.
event = json.loads(database.execute("SELECT body FROM dapier_v1.queue_messages WHERE body::text LIKE '%order%' AND queue = 'EventQueue' LIMIT 1").fetchone()[0])
event["id"] = "bridged-1"
sqs.send_message(QueueUrl=f"{QUEUES}/events", MessageBody=json.dumps(event))
s3.put_object(Bucket="smoke-render", Key="inputs/direct.html", Body=b"<p>Direct</p>")
sqs.send_message(QueueUrl=f"{QUEUES}/render", MessageBody=json.dumps({
    "schema": "html-renderer.job.v1", "job_id": "a:b:c", "format": "pdf", "input": {"bucket": "smoke-render", "key": "inputs/direct.html"},
    "output": {"bucket": "smoke-render", "key": "direct/out.pdf"}, "pdf": {"page_format": "A4", "print_background": True}, "context": {}}))
sqs.send_message(QueueUrl=f"{QUEUES}/dropbox", MessageBody="{}")
wait_for("a bridged event became a run", lambda: any("bridged-1" in key for key in documents("webhook/")))
wait_for("a bridged render job was done", lambda: documents("direct/"))
wait_for("a bridged Dropbox message arrived", lambda: database.execute(
    "SELECT count(*) FROM dapier_v1.queue_messages WHERE queue = 'DropboxQueue' AND dedupe_key LIKE 'sqs:%'").fetchone()[0])
wait_for("the schedule fired", lambda: documents("schedule/"))
wait_for("a clock job finished", lambda: database.execute(
    "SELECT count(*) FROM dapier_v1.schedule_occurrences WHERE rule NOT LIKE 'dapier-schedule-%' AND state = 'done'").fetchone()[0])
wait_for("the alarm service checked", lambda: database.execute("SELECT count(*) FROM dapier_v1.alarm_check").fetchone()[0])
print("queues:", database.execute("SELECT queue, state, count(*) FROM dapier_v1.queue_messages GROUP BY 1, 2 ORDER BY 1, 2").fetchall())
