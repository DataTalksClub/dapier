"""The AISL recording workflows, executed with every network and table faked.

``aisl-recording-agent`` (the Zoom webhook) and ``aisl-ready-mail`` (Zoom's
ready mail) both call ``aisl-workshop-occurrence``. These tests run the
shipped YAML through the real engine — real logic steps, real storage
runners over a fake table, real HTTP templating over a fake transport — so
the idempotency, override and DataOps-targeting rules are checked where
they live: in the workflows. Nothing here reaches Zoom, the website, DataOps
or Dropbox, and no mail is ever sent.
"""
import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

import src.dapier.connectors  # noqa: F401  (import = registration)
import src.dapier.connectors.ai as ai
from src.dapier.api.designer_store import parse_workflow
from src.dapier.connectors import registry
from src.dapier.engine import matching
from src.dapier.engine.actions import storage, subworkflow
from src.dapier.engine.actions.templating import render
from src.dapier.engine.actions.webhook import HttpError
from src.dapier.connectors.webhook import run_http_request
from src.dapier.engine import logic_pkg as logic
from plugins.dropbox.runners.dropbox import run_dropbox_create_folder, run_dropbox_upload
from test_storage_actions import FakeStorageTable

ROOT = Path(__file__).resolve().parents[1]
SCOPE = "aisl-workshop-occurrence"

# Synthetic occurrence modeled on the Dec 10 delivery.
UUID = "fixtureOccurrence66=="
MEETING = 12345678901
START = "2026-12-10T09:01:35Z"
VIDEO_TASK = "a1000000-0000-4000-8000-000000000001"
CARD = "c1000000-0000-4000-8000-000000000001"
OWNER_NOTE = ("OWNER EDIT INSTRUCTIONS · 2026-12-10 · AISL event 71. Use the actual "
              "recording picture and sound. Remove the waiting for attendees and the "
              "closing exchange.")
INSTRUCTIONS = (
    "/work/aishl-workshops/2026-12-10-freestyle-workshop/edit-instructions-"
    + hashlib.sha256(UUID.encode()).hexdigest()[:20] + ".md"
)


def workflow(name):
    return parse_workflow((ROOT / f"workflows/{name}.yaml").read_text())


def zoom_event(kind="recording.completed", **override):
    data = {"account_id": "acct", "available_at": "2026-12-10T10:39:18.758Z",
            "connection_id": "zoom", "host_email": "host@example.test", "host_id": "host",
            "meeting_id": MEETING, "meeting_uuid": UUID, "start_time": START,
            "topic": "Freestyle Workshop", "share_url": "https://example.zoom.us/rec/share/x",
            "video_files": [
                {"download_url": "https://example.zoom.us/rec/download/mp4", "file_size": 165499718,
                 "file_type": "MP4", "id": "920ead45-mp4", "play_url": None,
                 "recording_type": "shared_screen_with_speaker_view"},
                {"download_url": "https://example.zoom.us/rec/download/vtt", "file_size": 52204,
                 "file_type": "TRANSCRIPT", "id": "734956ae-vtt", "play_url": None,
                 "recording_type": "audio_transcript"}]}
    data.update(override)
    return {"id": f"zoom:{kind}", "connector": "zoom", "event": kind,
            "occurred_at": "2026-12-10T10:39:36Z", "data": data}


def ready_mail(**override):
    """The event the Gmail poll publishes for the Dec 10 ready mail: HTML
    only, so no text; the recording id rides in the links as mid=."""
    data = {"id": "fixture-ready-mail", "thread_id": "fixture-ready-mail",
            "from": "Zoom <no-reply@zoom.us>", "to": "host@example.test", "cc": None,
            "subject": "Meeting assets for Freestyle Workshop are ready!",
            "date": "Thu, 10 Dec 2026 10:53:19 +0000", "internal_date": "1796899999000",
            "snippet": "Meeting assets for Freestyle Workshop are ready! Review action items",
            "text": None,
            "links": ["https://zoom.com",
                      "https://us06web.zoom.us/launch/hub?type=recording&mid=fixtureOccurrence66%3D%3D",
                      "https://tasks.zoom.us?meetingId=fixtureOccurrence66%3D%3D&stepId=1"],
            "labels": ["UNREAD", "TRASH", "CATEGORY_UPDATES"],
            "poll": "aisl-zoom-ready-mail", "item_id": "fixture-ready-mail"}
    data.update(override)
    return {"id": "aisl-zoom-ready-mail-1", "connector": "gmail", "event": "message.received",
            "occurred_at": "2026-12-10T10:54:00Z", "data": data}


def card(card_id, event_id, title="Freestyle Workshop (Dec 10)"):
    return {"id": card_id, "title": title, "status": "active", "cardLinks": [
        {"name": "Youtube", "url": ""},
        {"name": "Event page", "url": f"https://aishippinglabs.com/events/{event_id}/freestyle-workshop"}]}


def task(ref, task_id, card_id=CARD, notes=(), version=10):
    return {"id": task_id, "templateTaskRef": ref, "cardId": card_id, "version": version,
            "description": ref, "status": "todo",
            "notesLog": [{"id": f"note-{index}", "text": note} for index, note in enumerate(notes)]}


class World:
    """The fake outside of the workflows: one table, one set of HTTP
    endpoints, one Dropbox folder tree. Every call is recorded."""

    def __init__(self):
        self.table = FakeStorageTable()
        self.intake = []
        self.matches = []
        self.submission_status = 202
        self.calls = []            # every outside call, in order
        self.intake_reply = lambda body: {
            "matched": True, "event_id": 71, "stage": body["event"],
            "no_transcript": body.get("no_transcript")}
        self.intake_status = 202
        self.zoom = {UUID: {"id": str(MEETING), "uuid": UUID, "topic": "Freestyle Workshop",
                            "start_time": START, "files": [{"file_type": "MP4", "status": "completed"}]}}
        self.zoom_lookups = []
        self.cards = [card(CARD, 71)]
        self.tasks = {VIDEO_TASK: task("upload-video", VIDEO_TASK, notes=[OWNER_NOTE]),
                      "run-1": task("run-workshop", "run-1")}
        self.task_puts = []
        self.task_race = False
        self.uploads = {}
        self.folders = {"/work/aishl-workshops"}
        self.archived = []
        self.sessions = []
        self.decisions = []

    # -- what the operator stores once ------------------------------------
    def configure(self, dataops_token="dops_fixture"):
        storage.kv_set(SCOPE, "aisl_authorization", "Token fixture-only")
        if dataops_token:
            storage.kv_set(SCOPE, "dataops_token", dataops_token)

    def override(self, key, value):
        storage.kv_set(SCOPE, key, json.dumps(value))

    def http(self, method, url, *, headers, body, timeout):
        if url == "https://aishippinglabs.com/api/recording-intake":
            assert method == "POST"
            assert headers["authorization"] == "Token fixture-only"
            request = json.loads(body)
            phase = request["event"]
            if phase == "recording.match":
                self.matches.append(request)
                status = self.intake_status
            else:
                self.intake.append(request)
                status = self.submission_status
            self.calls.append(("intake", phase))
            payload = {} if status >= 300 else self.intake_reply(request)
            return status, json.dumps(payload).encode()
        if url.startswith("https://ops.dtcdev.click/api/cards"):
            assert headers["authorization"] == "Bearer dops_fixture"
            assert "limit=200" in url
            self.calls.append(("cards", url))
            offset = 200 if "cursor=p2" in url else 0      # DataOps caps a page at 200
            page = self.cards[offset:offset + 200]
            more = {} if len(self.cards) <= offset + 200 else {"nextCursor": "p3" if offset else "p2"}
            return 200, json.dumps({"cards": {"items": page, **more}}).encode()
        if url.startswith("https://ops.dtcdev.click/api/tasks?cardId="):
            assert headers["authorization"] == "Bearer dops_fixture"
            assert "limit=200" in url
            card_id = url.split("cardId=", 1)[1].split("&", 1)[0]
            self.calls.append(("tasks", card_id))
            return 200, json.dumps({"tasks": [t for t in self.tasks.values() if t["cardId"] == card_id]}).encode()
        if method == "PUT" and url.startswith("https://ops.dtcdev.click/api/tasks/"):
            assert headers["authorization"] == "Bearer dops_fixture"
            task_id = url.rsplit("/", 1)[-1]
            current = self.tasks[task_id]
            patch = json.loads(body)
            self.task_puts.append((task_id, patch))
            self.calls.append(("task-put", task_id))
            if self.task_race:                  # someone else notes the Task first
                current["version"] += 1
                self.task_race = False
            if patch.get("expectedVersion") != current["version"]:
                return 409, json.dumps({"error": "version mismatch"}).encode()
            current["version"] += 1
            current["notesLog"] = list(current["notesLog"]) + [
                {"id": f"n{current['version']}", "text": patch["comment"]}]
            return 200, json.dumps(current).encode()
        raise AssertionError(f"unexpected request: {method} {url}")

    def dropbox(self, method, url, *, headers, body, timeout):
        assert headers["authorization"] == "Bearer dropbox-token"
        if url.endswith("/files/create_folder_v2"):
            request = json.loads(body)
            path = request["path"]
            assert request["autorename"] is False
            if path in self.folders:
                return 409, json.dumps({"error": {".tag": "path", "path": {
                    ".tag": "conflict", "conflict": {".tag": "folder"}}}}).encode()
            self.folders.add(path)
            return 200, json.dumps({"metadata": {".tag": "folder", "id": "id:new", "name": path,
                                                 "path_display": path}}).encode()
        if url.endswith("/files/upload"):
            arg = json.loads(headers["dropbox-api-arg"])
            if arg["mode"] == "add" and arg["path"] in self.uploads:
                return 409, json.dumps({"error": {".tag": "path", "path": {".tag": "conflict"}}}).encode()
            self.uploads[arg["path"]] = body
            self.calls.append(("dropbox-upload", arg["path"]))
            return 200, json.dumps({"path_display": arg["path"]}).encode()
        raise AssertionError(f"unexpected Dropbox call: {method} {url}")

    def notes(self, task_id=VIDEO_TASK):
        return [note["text"] for note in self.tasks[task_id]["notesLog"]]


@pytest.fixture
def world(monkeypatch):
    outside = World()
    flows = {name: workflow(name) for name in
             ("aisl-recording-agent", "aisl-ready-mail", "aisl-workshop-occurrence")}
    monkeypatch.setattr(subworkflow, "find_published_workflow", flows.get)
    monkeypatch.setattr(storage, "_table", lambda: outside.table)
    monkeypatch.setenv("STORAGE_TABLE", "workflow-state")

    def with_transport(runner, transport):
        return lambda action, event, workflow_id, steps=None: runner(
            action, event, steps=steps, transport=transport)

    def zoom_lookup(action, event, workflow_id, steps=None):
        key = render(str(action["meeting_id"]), event, steps).strip()
        outside.zoom_lookups.append(key)
        recording = outside.zoom.get(key)
        return {"found": recording is not None, "recording": recording,
                "recordings": [recording] if recording else [], "count": int(bool(recording))}

    def archive(action, event, workflow_id, steps=None):
        outside.archived.append(render(action["key"], event, steps))
        return {"bucket": action["bucket"], "key": outside.archived[-1]}

    def session(action, event, workflow_id, steps=None):
        outside.sessions.append(action["id"])
        return {"queued": True}

    swapped = {
        "http_request": with_transport(run_http_request, outside.http),
        "dropbox_create_folder": with_transport(run_dropbox_create_folder, outside.dropbox),
        "dropbox_upload": with_transport(run_dropbox_upload, outside.dropbox),
        "zoom_find_recording": zoom_lookup, "s3_upload": archive, "hub_session": session,
    }
    originals = {name: registry.ACTIONS[name] for name in swapped}
    for name, run in swapped.items():
        registry.ACTIONS[name] = replace(originals[name], run=run)
    monkeypatch.setattr("plugins.dropbox.runners.dropbox._dropbox_connection",
                        lambda ref: {"connection_id": "dropbox", "provider": "dropbox", "status": "connected"})
    monkeypatch.setattr("src.dapier.connections.tokens.get_access_token",
                        lambda connection, transport=None: ("dropbox-token", {}))
    monkeypatch.setattr(ai, "openrouter_credential", lambda: {"api_key": "fixture-only"})

    def decide(**kwargs):
        outside.decisions.append(kwargs)
        return {"ok": True, "choice": "otherwise"}

    monkeypatch.setattr(ai, "run_decisions", decide)
    outside.configure()
    yield outside
    registry.ACTIONS.update(originals)


def fire(outside, name, event):
    """Run one workflow the way the worker does: through the registry."""
    outputs = {}

    def after(workflow_id, action_id, _event, output=None, duration_ms=None, status="completed"):
        outputs[action_id] = {"status": status, "output": output or {}}

    stopped = logic.run_chain(workflow(name)["id"], workflow(name)["actions"], event,
                              registry.run_action, after_action=after)
    return stopped, outputs


def outcome_of(outputs):
    return outputs["occurrence"]["output"]["steps"]["outcome"]["result"]


# ---- the webhook path ----------------------------------------------------------


def test_accepted_occurrence_saves_instructions_once_and_never_reaches_the_llm(world):
    stopped, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert stopped is None
    assert world.intake == [{
        "event": "recording.completed", "available_at": "2026-12-10T10:39:18.758Z",
        "meeting_id": str(MEETING), "recording_uuid": UUID, "start_time": START,
        "source": "zoom_webhook", "event_id": 71, "no_transcript": False,
        "task_id": VIDEO_TASK, "edit_instructions_path": INSTRUCTIONS}]
    assert outcome_of(outputs)["outcome"] == "accepted"
    assert world.decisions == [] and world.sessions == []
    # A transcript-allowed occurrence still has its transcript archived.
    assert world.archived == [f"{MEETING}/{START}/734956ae-vtt.vtt"]


def test_the_occurrence_instructions_land_in_dropbox_and_on_the_exact_task(world):
    fire(world, "aisl-recording-agent", zoom_event())

    document = world.uploads[INSTRUCTIONS].decode()
    assert "# Edit instructions — Freestyle Workshop — 2026-12-10" in document
    assert "AISL event 71 (https://aishippinglabs.com/events/71/freestyle-workshop)" in document
    assert f"recording {UUID}" in document
    assert "Transcript: default." in document
    assert "## Owner edit instructions — DataOps Task a1000000-0000-4000-8000-000000000001" in document
    assert f"1. {OWNER_NOTE}" in document
    assert "Keep original media and incomplete edits protected and private; never deliver early." in document
    assert "Never auto-publish unedited footage." in document
    assert "After all workshop repository QA and documentation checks pass for the complete workshop, release the workshop and write-up publicly and send the announcement." in document
    assert "Token fixture-only" not in document and "dops_fixture" not in document

    assert INSTRUCTIONS.rsplit("/", 1)[0] in world.folders
    [(task_id, patch)] = world.task_puts
    assert task_id == VIDEO_TASK            # the card's upload-video Task, not run-workshop
    assert patch["expectedVersion"] == 10   # a compare-and-swap, never a blind append
    note = world.notes()[-1]
    assert f"AISL occurrence {UUID} · AISL event 71 · edit instructions saved before processing" in note
    assert "Transcript: default." in note
    assert f"Compiled instructions: Dropbox {INSTRUCTIONS}" in note
    assert "Owner edit instructions on this Task: 1 note(s)" in note
    assert OWNER_NOTE not in note           # the owner's own notes are not duplicated
    assert "dops_fixture" not in note and "Token fixture" not in note


def test_a_second_webhook_event_forwards_the_transcript_and_saves_nothing_again(world):
    fire(world, "aisl-recording-agent", zoom_event())

    fire(world, "aisl-recording-agent", zoom_event("recording.transcript_completed"))

    assert [body["event"] for body in world.intake] == [
        "recording.completed", "recording.transcript_completed"]
    assert world.intake[1]["recording_uuid"] == UUID
    assert len(world.task_puts) == 1 and list(world.uploads) == [INSTRUCTIONS]
    assert world.decisions == []


def test_a_transcript_event_that_arrives_first_accepts_before_it_forwards(world):
    # The recording.completed event was lost (as on Dec 10). The transcript
    # event alone must still put the instructions in place before the website
    # is told the transcript exists — that post is what starts processing.
    _, outputs = fire(world, "aisl-recording-agent",
                      zoom_event("recording.transcript_completed", available_at="2026-12-10T10:50:00.000Z"))

    assert outcome_of(outputs)["outcome"] == "forwarded"
    assert world.calls == [
        ("intake", "recording.match"), ("cards", world.calls[1][1]), ("tasks", CARD),
        ("dropbox-upload", INSTRUCTIONS), ("task-put", VIDEO_TASK),
        ("intake", "recording.transcript_completed")]
    # Transcript readiness must not be reported as MP4 readiness.
    assert [body["available_at"] for body in world.intake] == ["2026-12-10T10:50:00.000Z"]
    assert json.loads(storage.kv_get(SCOPE, f"occurrence/{UUID}")["value"])["state"] == "done"


def test_a_transcript_event_for_a_no_transcript_occurrence_is_withheld_after_acceptance(world):
    world.tasks[VIDEO_TASK]["notesLog"].append({
        "id": "owner-2", "text": "Do not fetch, generate or use a transcript for this occurrence."})

    _, outputs = fire(world, "aisl-recording-agent", zoom_event("recording.transcript_completed"))

    assert outcome_of(outputs)["outcome"] == "transcript_withheld"
    assert outcome_of(outputs)["no_transcript"] is True
    assert world.intake == []
    assert list(world.uploads) == [INSTRUCTIONS] and len(world.task_puts) == 1
    assert "Transcript: NONE" in world.notes()[-1]
    assert world.archived == [] and world.decisions == []


def test_a_transcript_event_for_an_unmatched_recording_is_not_forwarded(world):
    world.intake_reply = lambda body: {"matched": False, "stage": body["event"]}
    world.intake_status = 200

    _, outputs = fire(world, "aisl-recording-agent", zoom_event("recording.transcript_completed"))

    assert outcome_of(outputs)["outcome"] == "unmatched"
    assert world.calls == [("intake", "recording.match")]      # no DataOps or Dropbox call
    assert world.uploads == {} and world.task_puts == []
    assert world.archived == [f"{MEETING}/{START}/734956ae-vtt.vtt"]
    assert len(world.decisions) == 1 and world.sessions == []


def test_unmatched_recording_keeps_only_the_generic_branch(world):
    world.intake_reply = lambda body: {"matched": False, "stage": body["event"]}
    world.intake_status = 200

    stopped, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert stopped is None and outcome_of(outputs)["outcome"] == "unmatched"
    assert len(world.decisions) == 1 and world.sessions == []   # the model answered "otherwise"
    assert world.archived == [f"{MEETING}/{START}/734956ae-vtt.vtt"]
    assert world.uploads == {} and world.task_puts == []


@pytest.mark.parametrize("choice,expected", [("one-on-one", ["process-call"]), ("otherwise", [])])
def test_unmatched_recording_runs_the_chosen_generic_branch(world, monkeypatch, choice, expected):
    world.intake_reply = lambda body: {"matched": False, "stage": body["event"]}
    world.intake_status = 200
    monkeypatch.setattr(ai, "run_decisions", lambda **kwargs: {"ok": True, "choice": choice})

    fire(world, "aisl-recording-agent", zoom_event())

    assert world.sessions == expected


@pytest.mark.parametrize("status,body", [
    (409, {}),                                        # ambiguous occurrence
    (422, {"error": "invalid_recording_event"}),      # rejected timestamp
    (200, {}),                                        # no definitive matched boolean
    (200, {"matched": True}),                         # matched but no event id
])
def test_failed_or_malformed_intake_fails_closed_before_generic_processing(world, status, body):
    world.intake_status = status
    world.intake_reply = lambda _body: body

    with pytest.raises((HttpError, RuntimeError)):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.decisions == [] and world.archived == []


@pytest.mark.parametrize("change", [
    {"available_at": ""}, {"meeting_uuid": ""}, {"start_time": "2026-12-10T09:01:35"}])
def test_an_occurrence_without_exact_identity_never_reaches_the_website(world, change):
    with pytest.raises(RuntimeError, match="code step failed"):
        fire(world, "aisl-recording-agent", zoom_event(**change))
    assert world.intake == []


# ---- shared idempotency: the ready mail and the webhook feed one chain ---------


def test_ready_mail_alone_wakes_the_occurrence_end_to_end(world):
    stopped, outputs = fire(world, "aisl-ready-mail", ready_mail())

    assert stopped is None and world.zoom_lookups == [UUID]
    assert outcome_of(outputs)["outcome"] == "accepted"
    assert world.intake == [{
        "event": "recording.completed", "available_at": "2026-12-10T10:53:19Z",
        "meeting_id": str(MEETING), "recording_uuid": UUID, "start_time": START,
        "source": "zoom_ready_email", "event_id": 71, "no_transcript": False,
        "task_id": VIDEO_TASK, "edit_instructions_path": INSTRUCTIONS}]
    assert list(world.uploads) == [INSTRUCTIONS] and len(world.task_puts) == 1
    # The mail path never runs the generic classifier or the transcript archive.
    assert world.decisions == [] and world.archived == []


def test_ready_mail_after_the_webhook_is_one_logical_run(world):
    fire(world, "aisl-recording-agent", zoom_event())

    stopped, outputs = fire(world, "aisl-ready-mail", ready_mail())

    assert stopped is None
    # An occurrence already accepted is not announced to the website again…
    assert [body["source"] for body in world.intake] == ["zoom_webhook"]
    # …and nothing already saved is saved a second time.
    assert outcome_of(outputs)["outcome"] == "already_accepted"
    assert outcome_of(outputs)["task_id"] == VIDEO_TASK
    assert len(world.task_puts) == 1 and list(world.uploads) == [INSTRUCTIONS]


def test_webhook_after_the_ready_mail_stands_down_too(world):
    fire(world, "aisl-ready-mail", ready_mail())

    _, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert outcome_of(outputs)["outcome"] == "already_accepted"
    assert [body["source"] for body in world.intake] == ["zoom_ready_email"]
    assert len(world.task_puts) == 1 and list(world.uploads) == [INSTRUCTIONS]
    assert world.decisions == []


@pytest.mark.parametrize("lease,wait", [(300, 301), (45, 46)])
def test_an_occurrence_held_by_an_earlier_run_is_retried_after_its_lease(world, monkeypatch, lease, wait):
    # A run that died inside its lease still holds the lock.
    storage.kv_claim(SCOPE, f"lock/{UUID}", '{"state":"working"}', lease_seconds=lease)
    with pytest.raises(RuntimeError, match="held by an earlier run"):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.uploads == {} and world.task_puts == []

    later = time.time() + wait
    monkeypatch.setattr(storage.time, "time", lambda: later)
    _, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert outcome_of(outputs)["outcome"] == "accepted"
    assert list(world.uploads) == [INSTRUCTIONS] and len(world.task_puts) == 1
    assert storage.kv_get(SCOPE, f"lock/{UUID}") is None
    assert json.loads(storage.kv_get(SCOPE, f"occurrence/{UUID}")["value"]) == {
        "state": "done", "no_transcript": False, "event_id": 71, "task_id": VIDEO_TASK,
        "dropbox_path": INSTRUCTIONS, "recording_uuid": UUID, "meeting_id": str(MEETING)}


def test_the_claim_lease_fits_inside_the_triggers_own_retry_window():
    chain = workflow("aisl-workshop-occurrence")
    route = next(step for step in chain["actions"] if step["id"] == "route")
    claim = next(step for step in route["paths"][0]["actions"] if step["id"] == "claim")
    retry = chain["retry"]

    # Attempts come backoff_seconds apart. A lease shorter than the whole
    # window lets a retried run take back the lock its own failed attempt
    # left, instead of failing every remaining attempt against it.
    assert claim["lease_seconds"] < retry["backoff_seconds"] * (retry["attempts"] - 1)


def test_a_run_that_died_after_the_task_note_does_not_duplicate_it(world, monkeypatch):
    world.submission_status = 503
    with pytest.raises(HttpError):
        fire(world, "aisl-recording-agent", zoom_event())
    storage.kv_delete(SCOPE, f"occurrence/{UUID}")     # simulate loss before the record landed
    world.submission_status = 202
    later = time.time() + 301
    monkeypatch.setattr(storage.time, "time", lambda: later)

    _, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert outcome_of(outputs)["outcome"] == "accepted"
    assert len(world.task_puts) == 1                   # the note is already on the Task
    assert len(world.notes()) == 2
    assert json.loads(storage.kv_get(SCOPE, f"occurrence/{UUID}")["value"])["state"] == "done"


def test_missing_dataops_token_fails_closed_before_touching_dropbox(world):
    storage.kv_delete(SCOPE, "dataops_token")

    with pytest.raises(RuntimeError, match="dataops_token"):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.uploads == {} and world.task_puts == []
    assert storage.kv_get(SCOPE, f"occurrence/{UUID}") is None   # not closed out


# ---- overrides, applied before processing --------------------------------------


def test_no_transcript_override_forbids_the_transcript_everywhere(world):
    world.override(f"override/meeting/{MEETING}/2026-12-10",
                   {"no_transcript": True, "edit_instructions": "Cut the waiting at the start."})

    _, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert outcome_of(outputs)["no_transcript"] is True
    assert world.intake[0]["no_transcript"] is True      # told before any processing
    assert world.archived == []                          # no transcript archived
    document = world.uploads[INSTRUCTIONS].decode()
    assert "Transcript: NONE. Do not fetch, generate or use a transcript for this occurrence." in document
    assert "Owner override (Dapier storage): Cut the waiting at the start." in document
    assert "Transcript: NONE" in world.notes()[-1]
    assert "Owner override: Cut the waiting at the start." in world.notes()[-1]

    # The transcript event Zoom sends later is neither forwarded nor
    # archived, and never falls through to the generic classifier.
    stopped, outputs = fire(world, "aisl-recording-agent", zoom_event("recording.transcript_completed"))

    assert stopped is None and outcome_of(outputs)["outcome"] == "transcript_withheld"
    assert len(world.intake) == 1 and world.archived == [] and world.decisions == []


def test_the_most_specific_override_wins(world):
    world.override(f"override/meeting/{MEETING}/2026-12-10", {"no_transcript": True})
    world.override(f"override/recording/{UUID}",
                   {"no_transcript": False, "edit_instructions": "Keep everything."})

    _, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert outcome_of(outputs)["no_transcript"] is False
    assert world.intake[0]["no_transcript"] is False
    assert "Owner override (Dapier storage): Keep everything." in world.uploads[INSTRUCTIONS].decode()


def test_an_owner_note_forbidding_the_transcript_sticks_to_later_events(world):
    world.tasks[VIDEO_TASK]["notesLog"].append({
        "id": "owner-2", "text": "Do not fetch, generate or use a transcript for this occurrence."})

    _, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert outcome_of(outputs)["no_transcript"] is True
    assert "Transcript: NONE" in world.notes()[-1]
    fire(world, "aisl-recording-agent", zoom_event("recording.transcript_completed"))
    assert [body["event"] for body in world.intake] == ["recording.completed"]


def test_an_override_that_is_not_an_object_is_a_visible_error(world):
    storage.kv_set(SCOPE, f"override/recording/{UUID}", "no-transcript please")

    with pytest.raises(RuntimeError, match="must be a JSON object"):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.intake == []


# ---- the exact DataOps Task -----------------------------------------------------


def test_the_card_is_found_by_its_event_link_and_the_task_by_its_template_ref(world):
    world.cards = [card("other-1", 72, "Prompt Injection (Dec 9)"), card(CARD, 71)]
    world.tasks = {"announce-1": task("announce-newsletter", "announce-1"),
                   VIDEO_TASK: task("upload-video", VIDEO_TASK, notes=[OWNER_NOTE]),
                   "page-1": task("publish-workshop-page", "page-1")}

    fire(world, "aisl-recording-agent", zoom_event())

    assert [task_id for task_id, _ in world.task_puts] == [VIDEO_TASK]
    assert world.notes("announce-1") == [] and world.notes("page-1") == []


def test_the_card_search_continues_on_the_next_page(world):
    world.cards = [card(f"other-{index}", 1000 + index, f"Other {index}")
                   for index in range(250)] + [card(CARD, 71)]

    _, outputs = fire(world, "aisl-recording-agent", zoom_event())

    assert outcome_of(outputs)["outcome"] == "accepted" and len(world.task_puts) == 1
    assert [kind for kind, _ in world.calls].count("cards") == 2


def test_the_card_search_stops_visibly_when_two_pages_do_not_hold_the_card(world):
    world.cards = [card(f"other-{index}", 1000 + index, f"Other {index}") for index in range(450)]

    with pytest.raises(RuntimeError, match="first 400 cards and the list continues"):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.uploads == {} and world.task_puts == []


def test_the_card_is_found_through_an_aisl_reference_link(world):
    world.cards = [{"id": CARD, "title": "Freestyle Workshop (Dec 10)", "cardLinks": [],
                    "references": [{"name": "Site", "url": "https://www.aishippinglabs.com/events/71/freestyle-workshop/"}]}]

    fire(world, "aisl-recording-agent", zoom_event())

    assert [task_id for task_id, _ in world.task_puts] == [VIDEO_TASK]
    assert "(https://www.aishippinglabs.com/events/71/freestyle-workshop/)" in world.uploads[INSTRUCTIONS].decode()


@pytest.mark.parametrize("url", [
    "https://datatalks.club/events/71/unrelated",
    "https://aishippinglabs.com/events/710/other",            # id only starts with 71
    "https://aishippinglabs.com/events/71x/freestyle",        # the id runs on into the slug
    "https://aishippinglabs.com/workshops/71/freestyle",      # not an event path
    "https://aishippinglabs.com/events/71/other/71",          # 71 inside a longer path
])
def test_a_link_that_only_looks_like_the_event_page_is_not_the_card(world, url):
    world.cards = [{"id": "other-1", "title": "Other", "cardLinks": [{"name": "Event page", "url": url}]}]

    with pytest.raises(RuntimeError, match="no DataOps card links event 71"):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.uploads == {} and world.task_puts == []


@pytest.mark.parametrize("url", [
    "https://aishippinglabs.com/events/71",
    "https://aishippinglabs.com/events/71/freestyle-workshop?utm_source=card#top",
    "https://aishippinglabs.com/events/71/freestyle-workshop/",
])
def test_an_event_page_is_matched_by_its_path_alone(world, url):
    world.cards = [{"id": CARD, "title": "Freestyle Workshop (Dec 10)",
                    "references": [{"url": url}]}]

    fire(world, "aisl-recording-agent", zoom_event())

    assert [task_id for task_id, _ in world.task_puts] == [VIDEO_TASK]


def test_a_repeated_upload_video_task_is_still_the_workshop_task(world):
    world.tasks = {"v1": task("upload-video#2", "v1", notes=[OWNER_NOTE])}

    fire(world, "aisl-recording-agent", zoom_event())

    assert [task_id for task_id, _ in world.task_puts] == ["v1"]


@pytest.mark.parametrize("cards,reason", [
    ([card("other-1", 72)], "no DataOps card links event 71"),
    ([card("one", 71), card("two", 71)], "more than one DataOps card links event 71"),
])
def test_an_unmatched_or_ambiguous_card_fails_before_saving(world, cards, reason):
    world.cards = cards

    with pytest.raises(RuntimeError, match=reason):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.uploads == {} and world.task_puts == []


@pytest.mark.parametrize("tasks", [
    {"run-1": task("run-workshop", "run-1")},
    {"v1": task("upload-video", "v1"), VIDEO_TASK: task("upload-video", VIDEO_TASK)},
])
def test_the_workshop_task_must_be_exactly_one_upload_video_task(world, tasks):
    world.tasks = tasks

    with pytest.raises(RuntimeError, match="exactly one upload-video Task"):
        fire(world, "aisl-recording-agent", zoom_event())
    assert world.uploads == {} and world.task_puts == []


def test_a_stale_task_version_is_a_visible_failure_not_a_duplicate(world):
    world.task_race = True   # someone notes the Task between our read and our append

    with pytest.raises(HttpError, match="HTTP 409"):
        fire(world, "aisl-recording-agent", zoom_event())
    assert [(task_id, patch["expectedVersion"]) for task_id, patch in world.task_puts] == [(VIDEO_TASK, 10)]
    assert storage.kv_get(SCOPE, f"occurrence/{UUID}") is None   # not closed out


# ---- the ready mail itself ------------------------------------------------------


@pytest.mark.parametrize("change,reason", [
    ({"links": []}, "names 0 recording ids"),
    ({"links": ["https://us06web.zoom.us/launch?mid=AAAA", "https://tasks.zoom.us/launch?mid=BBBB"]},
     "names 2 recording ids"),
    ({"date": ""}, "no parseable Date header"),
])
def test_ready_mail_without_one_exact_recording_fails_closed(world, change, reason):
    with pytest.raises(RuntimeError, match=reason):
        fire(world, "aisl-ready-mail", ready_mail(**change))
    assert world.intake == [] and world.zoom_lookups == []


def test_ready_mail_without_cloud_recording_filters_before_occurrence(world):
    world.zoom = {}
    event = ready_mail(subject="Meeting assets for Host's Personal Meeting Room are ready!",
                       links=["https://zoom.us/launch/hub?type=summary&mid=fixtureOccurrence66%3D%3D"])

    stopped, outputs = fire(world, "aisl-ready-mail", event)

    assert stopped == "filtered"
    assert outputs["verify-recording"]["output"]["result"] == {
        "verified": False, "reason": "no_cloud_recording"}
    assert outputs["require-cloud-recording"]["status"] == "filtered"
    assert "occurrence" not in outputs
    assert world.matches == [] and world.intake == []


def test_ready_mail_rejects_a_different_occurrence(world):
    world.zoom[UUID]["uuid"] = "another-occurrence"

    with pytest.raises(RuntimeError, match="Zoom did not return the recording occurrence"):
        fire(world, "aisl-ready-mail", ready_mail())

    assert world.matches == [] and world.intake == []


def test_only_zooms_assets_ready_mail_wakes_processing(world):
    flow = workflow("aisl-ready-mail")

    assert matching.matches(flow, ready_mail())                                   # Trash and all
    assert not matching.matches(flow, ready_mail(poll="freelancer-gmail"))
    assert not matching.matches(flow, ready_mail(**{"from": "Guest <guest@example.test>"}))
    assert not matching.matches(flow, ready_mail(subject="Scheduled for Friday"))
    assert not matching.matches(
        flow, ready_mail(**{"from": "Host <host@example.test>",
                            "subject": "Fwd: Meeting assets for Freestyle Workshop are ready!"}))


def test_ready_mail_reads_a_plus_encoded_recording_id(world):
    event = ready_mail(links=["https://us06web.zoom.us/launch/hub?mid=abc%2Bdef%3D%3D&type=summary"])
    world.zoom = {"abc+def==": {**world.zoom[UUID], "uuid": "abc+def=="}}

    fire(world, "aisl-ready-mail", event)

    assert world.zoom_lookups == ["abc+def=="]
    assert world.intake[0]["recording_uuid"] == "abc+def=="


def test_the_shared_chain_is_not_a_live_trigger(world):
    chain = workflow("aisl-workshop-occurrence")

    assert chain["trigger"] == {"connector": "custom", "event": "occurrence.received"}
    assert not matching.matches(chain, ready_mail())
    assert not matching.matches(chain, zoom_event())


def test_ready_mail_waits_for_a_completed_mp4(world):
    world.zoom[UUID]["files"] = [{"file_type": "MP4", "status": "processing"}]
    with pytest.raises(RuntimeError, match="has not returned a completed MP4"):
        fire(world, "aisl-ready-mail", ready_mail())
    assert world.matches == []


def test_workflow_starts_only_after_instructions_and_recovers_failed_submission(world):
    world.submission_status = 503
    with pytest.raises(HttpError):
        fire(world, "aisl-ready-mail", ready_mail())
    assert world.calls[-3:] == [
        ("dropbox-upload", INSTRUCTIONS), ("task-put", VIDEO_TASK),
        ("intake", "recording.completed"),
    ]

    world.submission_status = 202
    fire(world, "aisl-ready-mail", ready_mail())
    assert len(world.matches) == len(world.task_puts) == 1
    assert len(world.intake) == 2


def test_legacy_endpoint_cannot_start_work(world):
    world.intake_reply = lambda body: {"matched": True, "stage": "recording.completed", "event_id": 71}
    with pytest.raises(RuntimeError, match="did not confirm non-mutating occurrence matching"):
        fire(world, "aisl-ready-mail", ready_mail())
    assert world.intake == [] and world.task_puts == []


def test_owner_note_no_transcript_is_confirmed_by_website(world):
    world.tasks[VIDEO_TASK]["notesLog"].append({
        "id": "owner-2", "text": "Do not fetch, generate or use a transcript for this occurrence."})
    fire(world, "aisl-ready-mail", ready_mail())
    assert world.intake[0]["no_transcript"] is True
