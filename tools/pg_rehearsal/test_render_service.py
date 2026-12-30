"""Render jobs from Dapier's own action to its own completion event, on synthetic files."""

from contextlib import contextmanager, nullcontext
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from types import SimpleNamespace
import uuid

import boto3
from botocore.exceptions import ClientError
import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("cryptography")
pytest.importorskip("banner_generator", reason="needs the renderer's source on PYTHONPATH")

from src.dapier import store
from src.dapier.connectors import ingress
from src.dapier.engine import rpc_socket
from src.dapier.engine.actions.render import run_render_job
from src.dapier.postgres.queue import PgQueue
from tools.pg_rehearsal import render_box, render_service, worker_service
from tools.pg_rehearsal.scratch import allow_owner_to_send

ADAPTER = "tools.pg_rehearsal.test_render_service"
DATABASE = "dapier_service_rehearsal_3"
RENDER = "dapier_render_rehearsal"
HERE = Path(__file__).parent
BUCKET = "synthetic-artifacts"
IMAGE = os.getenv("DAPIER_TEST_RENDER_IMAGE")


class Files:
    """The four S3 calls the renderer uses, on a folder shared between processes."""
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self, folder):
        self.folder = Path(folder)

    def _path(self, Bucket, Key):
        return self.folder / f"{Bucket}~{Key.replace('/', '~')}"

    def put_object(self, *, Bucket, Key, Body, Metadata=None, IfNoneMatch=None, **_):
        path = self._path(Bucket, Key)
        if IfNoneMatch and path.exists():
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        path.write_bytes(Body)
        path.with_name(path.name + ".meta").write_text(json.dumps(Metadata or {}))

    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self._path(Bucket, Key).read_bytes())}

    def head_object(self, *, Bucket, Key):
        path = self._path(Bucket, Key)
        if not path.exists():
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"Metadata": json.loads(path.with_name(path.name + ".meta").read_text()),
                "ContentLength": path.stat().st_size, "ContentType": "application/pdf"}


def install(_connection):
    return {"s3": Files(os.environ["SYNTHETIC_FILES"])}


def query(statement, *params):
    with worker_service.connect() as connection:
        cursor = connection.execute(statement, params or None)
        return cursor.fetchall() if cursor.description else None


@pytest.fixture
def files(tmp_path, monkeypatch):
    if (os.getenv("PGDATABASE") != DATABASE or os.getenv("PGHOST") != "127.0.0.1"
            or os.getenv("PGPORT") != "55605"):
        pytest.skip("load the dedicated service rehearsal database environment")
    if not query("SELECT 1 FROM pg_roles WHERE rolname=%s", RENDER):
        pytest.skip("requires the render rehearsal role")
    with worker_service.connect() as connection:
        connection.execute(f"SET dapier.render_role = '{RENDER}'")
        for name in ("service", "render"):
            connection.execute((HERE / f"{name}.sql").read_text())
        connection.execute("TRUNCATE dapier_v1.queue_messages, dapier_v1.queue_receipts")
    folder = tmp_path / "files"
    folder.mkdir()
    monkeypatch.setenv("SYNTHETIC_FILES", str(folder))
    monkeypatch.setenv("RENDER_ARTIFACTS_BUCKET", BUCKET)
    monkeypatch.setenv("RENDER_QUEUE_URL", "RenderQueue")
    return Files(folder)


@contextmanager
def fake_box(path, render, timeout=5):
    listener = rpc_socket.listen(path)
    pid = os.fork()
    if pid == 0:
        try:
            render_box.serve(listener, allowed_uid=os.getuid(), timeout=timeout, render=render)
        finally:
            os._exit(1)
    listener.close()
    try:
        yield path
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        path.unlink()


def pdf(options, html):
    assert options["format"] == "pdf" and options["pdf"]["page_format"] == "A4"
    return b"%PDF-synthetic " + html[-40:]


def submit(monkeypatch, files, event_id="evt:1", html="<p>Receipt 42</p>"):
    """Dapier's real action, with the queue in PostgreSQL."""
    with worker_service.connect() as connection:
        allow_owner_to_send(connection)
        with monkeypatch.context() as patch:
            patch.setattr(boto3, "client", lambda name: {"s3": files}[name])
            patch.setenv("DAPIER_STORE", "postgres")
            patch.setenv("RENDER_QUEUE_URL", "RenderQueue")
            patch.setattr(store, "_queue", PgQueue(lambda: nullcontext(connection)))
            return run_render_job({"id": "pdf", "input_field": "html"},
                                  {"id": event_id, "correlation_id": "c1", "data": {"html": {"value": html}}}, "invoices")


def supervisor(tmp_path, box, monkeypatch, **options):
    # Every connection of the supervisor and its jobs uses the restricted role.
    real = worker_service.connect

    def restricted():
        connection = real()
        connection.execute(f"SET ROLE {RENDER}")
        return connection

    monkeypatch.setattr(worker_service, "connect", restricted)
    monkeypatch.setattr(render_service, "connect", restricted)
    result = render_service.RenderSupervisor(box=box, adapter=ADAPTER, health_file=tmp_path / "health.json", **options)
    monkeypatch.setattr(worker_service, "connect", real)
    result.restricted = restricted
    return result


def run_until(worker, monkeypatch, done, timeout=15):
    real = worker_service.connect
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        monkeypatch.setattr(worker_service, "connect", worker.restricted)
        worker.step()
        monkeypatch.setattr(worker_service, "connect", real)
        if done():
            return
        time.sleep(0.02)
    raise AssertionError(f"not reached: {messages()}")


def messages(queue="RenderQueue"):
    return query("SELECT state, receive_count FROM dapier_v1.queue_messages WHERE queue=%s ORDER BY enqueued_at", queue)


def settled(worker):
    return lambda: not worker.active and messages()[-1][0] != "leased"


def completions():
    return [(json.loads(body), system) for body, system in query(
        "SELECT body, system_attributes FROM dapier_v1.queue_messages WHERE queue='EventQueue' ORDER BY enqueued_at")]


def expire():
    query("""UPDATE dapier_v1.queue_messages SET visible_at = statement_timestamp() - interval '1 second',
             lease_until = CASE WHEN state='leased' THEN statement_timestamp() - interval '1 second' END
             WHERE state IN ('ready','leased')""")


def test_a_job_from_dapier_returns_as_its_completion_event(files, tmp_path, monkeypatch):
    job = submit(monkeypatch, files)
    assert job["job_id"] == "evt:1:invoices:pdf"
    with fake_box(tmp_path / "box", pdf) as box:
        worker = supervisor(tmp_path, box, monkeypatch)
        run_until(worker, monkeypatch, lambda: completions())
        run_until(worker, monkeypatch, settled(worker))
    assert messages() == [("done", 1)]
    (body, system), = completions()
    assert system == {"SenderId": "renderer"}
    event = ingress._normalize_renderer(body)
    assert event["id"] == job["job_id"] and event["correlation_id"] == "c1"
    assert event["data"]["output"] == job["output"] and event["data"]["content_type"] == "application/pdf"
    assert files.get_object(**{"Bucket": BUCKET, "Key": job["output"]["key"]})["Body"].read().startswith(b"%PDF")
    assert files.head_object(Bucket=BUCKET, Key=job["output"]["key"])["Metadata"]["render-job-id"] == job["job_id"]


def test_the_current_renderer_refuses_dapiers_job_ids():
    """Why the worker renames jobs. Remove both when the renderer accepts them."""
    from banner_generator.html_renderer import RenderJob

    place = {"bucket": "b", "key": "k"}
    with pytest.raises(ValueError, match="job_id"):
        RenderJob.from_dict({"schema": "html-renderer.job.v1", "job_id": "evt:1:invoices:pdf", "input": place,
                             "output": place, "format": "pdf"})


def test_a_document_from_the_live_renderer_is_reused_and_anothers_is_kept(files, tmp_path, monkeypatch):
    job = submit(monkeypatch, files)
    key = job["output"]["key"]
    files.put_object(Bucket=BUCKET, Key=key, Body=b"%PDF-live",
                     Metadata={"render-job-id": job["job_id"], "sha256": "live"})
    with fake_box(tmp_path / "box", pdf) as box:
        worker = supervisor(tmp_path, box, monkeypatch)
        run_until(worker, monkeypatch, lambda: completions())
        assert completions()[0][0]["reused"] is True and completions()[0][0]["checksum"] == "live"
        files.put_object(Bucket=BUCKET, Key=key, Body=b"%PDF-other", Metadata={"render-job-id": "other"})
        submit(monkeypatch, files)
        run_until(worker, monkeypatch, lambda: not worker.active and messages()[-1] == ("ready", 1))
    assert len(completions()) == 1
    assert files.get_object(Bucket=BUCKET, Key=key)["Body"].read() == b"%PDF-other"


@pytest.mark.parametrize("problem", ["error", "crash", "hang", "no box"])
def test_a_failing_document_is_tried_three_times_and_the_box_survives(files, tmp_path, monkeypatch, problem):
    def render(options, html):
        if b"bad" in html:
            {"error": lambda: 1 / 0, "crash": lambda: os.kill(os.getpid(), signal.SIGKILL),
             "hang": lambda: time.sleep(30)}[problem]()
        return pdf(options, html)

    submit(monkeypatch, files, html="<p>bad</p>")
    path = tmp_path / "box"
    with nullcontext() if problem == "no box" else fake_box(path, render, timeout=0.5):
        worker = supervisor(tmp_path, path, monkeypatch)
        for attempt in (1, 2, 3):
            run_until(worker, monkeypatch, lambda: not worker.active and messages() == [("ready", attempt)])
            expire()
        run_until(worker, monkeypatch, lambda: messages() == [("dead", 3)])
        assert completions() == []
        if problem != "no box":
            submit(monkeypatch, files, event_id="evt:2")
            run_until(worker, monkeypatch, lambda: len(completions()) == 1)


def test_a_lost_lease_sends_no_completion(files, tmp_path, monkeypatch):
    submit(monkeypatch, files)

    def slow(options, html):
        time.sleep(0.6)
        return pdf(options, html)

    with fake_box(tmp_path / "box", slow) as box:
        worker = supervisor(tmp_path, box, monkeypatch)
        run_until(worker, monkeypatch, lambda: worker.active)
        query("UPDATE dapier_v1.queue_messages SET lease_token = gen_random_uuid()")
        run_until(worker, monkeypatch, lambda: not worker.active)
    assert completions() == []


def test_the_render_role_sees_no_table_and_no_other_queue(files, monkeypatch):
    query("SELECT dapier_v1.queue_send('EventQueue','{}','{}',0,NULL,'{}')")
    event_id, token = query("SELECT id, lease_token FROM dapier_v1.queue_claim('EventQueue', 1)")[0]
    done = json.dumps({"schema": "html-renderer.completed.v1"})
    with worker_service.connect() as connection:
        connection.execute(f"SET ROLE {RENDER}")
        for statement in ("SELECT * FROM dapier_v1.items", "SELECT * FROM dapier_v1.queue_messages",
                          "SELECT * FROM dapier_v1.queue_claim('EventQueue', 1)",
                          "SELECT dapier_v1.queue_send('EventQueue','{}','{}',0,NULL,'{}')"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute(statement)
        assert connection.execute("SELECT * FROM dapier_v1.render_claim(10)").fetchall() == []
        assert not connection.execute("SELECT dapier_v1.render_finish(%s,%s,%s)", (event_id, token, done)).fetchone()[0]
        assert not connection.execute("SELECT dapier_v1.render_fail(%s,%s,0,'x')", (event_id, token)).fetchone()[0]
        with pytest.raises(psycopg.errors.RaiseException, match="not a render completion"):
            connection.execute("SELECT dapier_v1.render_finish(%s,%s,%s)",
                               (event_id, token, json.dumps({"trigger": "schedule"})))
    assert messages("EventQueue") == [("leased", 1)]


@pytest.fixture
def real_box(tmp_path):
    if not IMAGE:
        pytest.skip("set DAPIER_TEST_RENDER_IMAGE to a built render box")
    folder = tmp_path / "run"
    folder.mkdir()
    name = f"dapier-render-box-{uuid.uuid4().hex[:8]}"
    user = f"{os.getuid()}:{os.getgid()}"
    subprocess.run(["docker", "run", "-d", "--name", name, "--init", "--network", "none", "--read-only", "--tmpfs",
                    "/tmp:size=512m,mode=1777", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--memory", "2g", "--pids-limit", "256", "--user", user, "-v", f"{folder}:/run/render", IMAGE,
                    "--socket", "/run/render/box", "--allow-uid", str(os.getuid()), "--timeout", "30"],
                   check=True, stdout=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 20
        while not (folder / "box").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        yield SimpleNamespace(path=folder / "box", name=name)
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=True, stdout=subprocess.DEVNULL)


def test_the_real_box_renders_without_network_or_credentials(files, tmp_path, monkeypatch, real_box):
    html = ('<p>Receipt 42 – Grüße</p><img src="http://169.254.169.254/latest/meta-data/">'
            '<img src="file:///etc/passwd"><script>document.body.innerHTML="script ran"</script>')
    render = render_service.boxed(real_box.path, 60)
    job = SimpleNamespace(format="pdf", viewport={"width": 1200, "height": 630}, image={},
                          pdf={"page_format": "A4", "print_background": True})
    render(html, job, tmp_path / "direct.pdf")
    from pypdf import PdfReader

    text = "".join(page.extract_text() for page in PdfReader(tmp_path / "direct.pdf").pages)
    assert "Receipt 42" in text and "Grüße" in text and "script ran" not in text and "root:" not in text

    submitted = submit(monkeypatch, files, html=html)
    worker = supervisor(tmp_path, real_box.path, monkeypatch)
    run_until(worker, monkeypatch, lambda: completions(), timeout=60)
    assert completions()[0][0]["output"] == submitted["output"]
    with pytest.raises(RuntimeError, match="refused"):
        render(html, SimpleNamespace(format="gif", viewport={"width": 1, "height": 1}, image={}, pdf={}), tmp_path / "x")

    inspect = json.loads(subprocess.run(["docker", "inspect", real_box.name], check=True, capture_output=True).stdout)[0]
    assert not [name for name in inspect["Config"]["Env"] if name.startswith(("AWS", "PG", "DAPIER"))]
    probe = ("import os, socket\nassert sorted(os.listdir('/sys/class/net')) == ['lo']\n"
             "try: socket.create_connection(('1.1.1.1', 443), 2)\nexcept OSError: print('offline')")
    result = subprocess.run(["docker", "exec", real_box.name, "python", "-c", probe], capture_output=True, text=True)
    assert result.stdout.strip() == "offline", result.stderr
    processes = subprocess.run(["docker", "top", real_box.name], capture_output=True, text=True).stdout
    assert "chrom" not in processes.lower()
