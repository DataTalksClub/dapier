"""hub-oncall-watchdog and dev-drill workflows (intake 9c30a5dd)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from src.dapier.api.designer_store.validation import parse_workflow
from src.dapier.engine.actions.code import run_code

ROOT = Path(__file__).parent.parent / "workflows"


def _wf(name):
    raw = (ROOT / f"{name}.yaml").read_text()
    parse_workflow(raw)
    return yaml.safe_load(raw)


def _decide(health, last_alert=""):
    wf = _wf("hub-oncall-watchdog")
    action = next(a for a in wf["actions"] if a["id"] == "decide")
    steps = {"check-health": health,
             "get-alerted": {"status": "completed", "output": {"value": last_alert}}}
    return run_code(action, {"connector": "schedule", "data": {}}, steps=steps)["result"]


def _ok(body):
    return {"status": "completed", "output": {"status": 200, "body": body}}


HEALTHY = {"healthy": True, "problems": [], "pending": 0, "oldest_pending_ms": 0, "poll_age_ms": 15000}
STALLED = {"healthy": False, "problems": ["poller_stale", "backlog_stale"], "pending": 3,
           "oldest_pending_ms": 900000, "poll_age_ms": 1200000}


def test_watchdog_definition_runs_on_its_schedule_and_mails_dev_and_alexey():
    wf = _wf("hub-oncall-watchdog")
    assert wf["triggers"] == [{"connector": "schedule", "event": "schedule.triggered",
                               "filters": {"schedule": {"equals": "hub-oncall-watchdog"}}}]
    check = next(a for a in wf["actions"] if a["id"] == "check-health")
    assert check["on_error"] == "continue"
    assert check["auth_type"] == "bearer"
    token = next(a for a in wf["actions"] if a["id"] == "get-health-token")
    assert token["secret"] is True
    for branch, step in (("maybe-alert", "send-alert"), ("maybe-recover", "send-recovered")):
        send = next(a for a in next(a for a in wf["actions"] if a["id"] == branch)["then"]
                    if a["id"] == step)
        assert send["type"] == "email_send"
        assert send["sender"] == "alerts@dtcdev.click"
        assert [a.strip() for a in send["to"].split(",")] == ["dev@dtcdev.click", "alexey.s.grigoriev@gmail.com"]


def test_watchdog_alerts_on_stalled_drain_and_wakes_developer():
    result = _decide(_ok(STALLED))
    assert result["alert"] is True
    assert result["recover"] is False
    assert result["subject"].startswith("[hub-drain-down]")
    assert "backlog_stale,poller_stale" in result["subject"]
    assert "Pending deliveries: 3" in result["text"]
    assert result["marker"].endswith("|backlog_stale,poller_stale")


def test_watchdog_alerts_when_hub_is_unreachable():
    result = _decide({"status": "failed", "output": {}, "error": "http_request returned HTTP 502"})
    assert result["alert"] is True
    assert "hub_unreachable" in result["subject"]


def test_watchdog_repeats_hourly_or_when_the_problem_changes():
    recent = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds")
    old = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat(timespec="seconds")
    assert _decide(_ok(STALLED), recent + "|backlog_stale,poller_stale")["alert"] is False
    assert _decide(_ok(STALLED), recent + "|poller_stale")["alert"] is True
    assert _decide(_ok(STALLED), old + "|backlog_stale,poller_stale")["alert"] is True


def test_watchdog_recovers_once_after_an_alert_and_stays_quiet_when_healthy():
    recent = datetime.now(timezone.utc).isoformat(timespec="seconds")
    assert _decide(_ok(HEALTHY), recent + "|poller_stale")["recover"] is True
    quiet = _decide(_ok(HEALTHY))
    assert quiet["alert"] is False
    assert quiet["recover"] is False


def test_dev_drill_is_fixed_sender_recipient_and_forces_the_drill_prefix():
    wf = _wf("dev-drill")
    assert wf["trigger"]["filters"] == {"hook": {"equals": "dev-drill"}}
    (send,) = wf["actions"]
    assert send["type"] == "email_send"
    assert send["sender"] == "no-reply@dtcdev.click"
    assert send["to"] == "dev@dtcdev.click"
    assert send["subject"].startswith("[drill] ")
    assert "do not perform any task actions" in send["text"]
