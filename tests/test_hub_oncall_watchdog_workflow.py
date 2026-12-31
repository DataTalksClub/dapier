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


def _decide(health, last_alert="", green_since=""):
    wf = _wf("hub-oncall-watchdog")
    action = next(a for a in wf["actions"] if a["id"] == "decide")
    steps = {"check-health": health,
             "get-alerted": {"status": "completed", "output": {"value": last_alert}},
             "get-green-since": {"status": "completed", "output": {"value": green_since}}}
    return run_code(action, {"connector": "schedule", "data": {}}, steps=steps)["result"]


def _ok(body):
    return {"status": "completed", "output": {"status": 200, "body": body}}


HEALTHY = {"healthy": True, "problems": [], "pending": 0, "oldest_pending_ms": 0, "poll_age_ms": 15000}
STALLED = {"healthy": False, "problems": ["poller_stale", "backlog_stale"], "pending": 3,
           "oldest_pending_ms": 900000, "poll_age_ms": 1200000}


def test_watchdog_definition_runs_on_its_schedule_and_mails_dev_only():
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
        assert [a.strip() for a in send["to"].split(",")] == ["dev@dtcdev.click"]
        assert "alexey" not in send["to"].lower()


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


def _ago(**kw):
    # Same precision the workflow stores for green_since (decide.now).
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def test_watchdog_one_incident_one_alert_without_reminders():
    # Inside an open episode the problem set may change without re-alerting.
    open_ep = _ago(minutes=10) + "|backlog_stale,poller_stale"
    assert _decide(_ok(STALLED), open_ep)["alert"] is False
    changed = {**STALLED, "problems": ["poller_stale"]}
    assert _decide(_ok(changed), open_ep)["alert"] is False
    # However long the incident lasts, it never mails again.
    for hours in (1, 4, 5, 30):
        opened_at = _ago(hours=hours)
        late = _decide(_ok(STALLED), opened_at + "|backlog_stale,poller_stale")
        assert late["alert"] is False and late["alert_drill"] is False
        assert "reminder" not in late
        # The stored open time is kept, so the episode never restarts.
        assert late["marker"].split("|")[0] == opened_at


def test_watchdog_triggers_on_oldest_unprocessed_over_30_minutes():
    at = _decide(_ok({**HEALTHY, "oldest_unprocessed_age_sec": 1900}))
    assert at["alert"] is True
    assert "oldest_unprocessed_over_30m" in at["subject"]
    assert "Oldest unprocessed oncall item: 31.7 min" in at["text"]
    # Sub-threshold: exactly 1800s and below stay quiet.
    for age in (0, 600, 1800):
        quiet = _decide(_ok({**HEALTHY, "oldest_unprocessed_age_sec": age}))
        assert quiet["alert"] is False and quiet["set_green"] is False


def test_watchdog_triggers_on_three_consecutive_watchdog_failures():
    assert _decide(_ok({**HEALTHY, "watchdog_consecutive_failures": 798}))["alert"] is True
    three = _decide(_ok({**HEALTHY, "watchdog_consecutive_failures": 3}))
    assert three["alert"] is True and "watchdog_failing" in three["subject"]
    assert _decide(_ok({**HEALTHY, "watchdog_consecutive_failures": 2}))["alert"] is False
    # Missing / non-numeric new fields are not an alert on their own.
    assert _decide(_ok({**HEALTHY, "watchdog_consecutive_failures": None,
                        "oldest_unprocessed_age_sec": "n/a"}))["alert"] is False


def test_watchdog_flags_a_missing_heartbeat_as_a_monitoring_gap():
    body = {k: v for k, v in HEALTHY.items() if k != "poll_age_ms"}
    result = _decide(_ok(body))
    assert result["alert"] is True
    assert "monitoring_gap_heartbeat_missing" in result["subject"]


def test_watchdog_recovers_only_after_five_minutes_of_green():
    episode = _ago(minutes=40) + "|poller_stale"
    # First green tick starts the green clock, no mail yet.
    first = _decide(_ok(HEALTHY), episode)
    assert first["set_green"] is True and first["recover"] is False
    # Green for less than 5m: still no recovery.
    assert _decide(_ok(HEALTHY), episode, _ago(minutes=2))["recover"] is False
    # Under 300s of green never recovers (no tick-jitter discount).
    for seconds in (270, 275, 299):
        assert _decide(_ok(HEALTHY), episode, _ago(seconds=seconds))["recover"] is False
    # Green for >= 5m: one recovery.
    assert _decide(_ok(HEALTHY), episode, _ago(seconds=300))["recover"] is True
    done = _decide(_ok(HEALTHY), episode, _ago(minutes=5, seconds=5))
    assert done["recover"] is True and done["alert"] is False
    # Flap: a problem during the green window resets the clock and does not re-alert.
    flap = _decide(_ok(STALLED), episode, _ago(minutes=3))
    assert flap["clear_green"] is True and flap["alert"] is False and flap["recover"] is False
    # Healthy with no episode stays quiet.
    quiet = _decide(_ok(HEALTHY))
    assert (quiet["alert"], quiet["recover"], quiet["set_green"]) == (False, False, False)


def test_watchdog_drill_is_ops_only_and_never_mails_alexey():
    wf = _wf("hub-oncall-watchdog")
    drill = _decide(_ok({**STALLED, "drill": True}))
    assert drill["alert"] is False and drill["alert_drill"] is True
    assert drill["subject"].startswith("[DRILL] [hub-drain-down]")
    branch = next(a for a in wf["actions"] if a["id"] == "maybe-alert-drill")
    send = branch["then"][0]
    assert send["to"] == "dev@dtcdev.click"
    assert "alexey" not in send["to"]


def test_watchdog_state_branches_are_wired():
    wf = _wf("hub-oncall-watchdog")
    ids = [a["id"] for a in wf["actions"]]
    assert ids.count("check-health") == 1
    assert ids.index("get-green-since") < ids.index("decide")
    green = next(a for a in wf["actions"] if a["id"] == "maybe-set-green")
    assert green["then"][0]["key"] == "green_since"
    recover = next(a for a in wf["actions"] if a["id"] == "maybe-recover")
    assert [a["id"] for a in recover["then"]] == ["send-recovered", "clear-alerted", "clear-green-after-recovery"]


def test_dev_drill_is_fixed_sender_recipient_and_forces_the_drill_prefix():
    wf = _wf("dev-drill")
    assert wf["trigger"]["filters"] == {"hook": {"equals": "dev-drill"}}
    (send,) = wf["actions"]
    assert send["type"] == "email_send"
    assert send["sender"] == "no-reply@dtcdev.click"
    assert send["to"] == "dev@dtcdev.click"
    assert send["subject"].startswith("[drill] ")
    assert "do not perform any task actions" in send["text"]


def test_watchdog_drill_episode_alerts_once_and_recovers_ops_only():
    wf = _wf("hub-oncall-watchdog")
    opened = _decide(_ok({**STALLED, "drill": True}))
    assert opened["alert_drill"] is True and opened["marker"].endswith("|drill:backlog_stale,poller_stale")
    branch = next(a for a in wf["actions"] if a["id"] == "maybe-alert-drill")
    assert [a["id"] for a in branch["then"]] == ["send-alert-drill", "set-alerted-drill"]
    # The drill episode is stored, so the next stalled tick does not mail again.
    again = _decide(_ok({**STALLED, "drill": True}), opened["marker"])
    assert again["alert_drill"] is False and again["alert"] is False
    # Recovery of a drill episode is ops-only even when the green body drops the flag.
    rec = _decide(_ok(HEALTHY), opened["marker"], _ago(minutes=6))
    assert rec["recover"] is False and rec["recover_drill"] is True
    branch = next(a for a in wf["actions"] if a["id"] == "maybe-recover-drill")
    send = branch["then"][0]
    assert send["to"] == "dev@dtcdev.click"
    assert send["subject"].startswith("[DRILL] ")
    assert {a["id"] for a in branch["then"]} >= {"clear-alerted-drill", "clear-green-after-recovery-drill"}


def test_watchdog_contract_constants_match_ac2():
    # AC2 (intake 695e560a): [hub-drain-down] when oldest_unprocessed_age_sec
    # > 1800 or watchdog_consecutive_failures >= 3, one incident = one alert,
    # recovery after exactly 5 minutes (300s) of continuous green. These were
    # set in 64d6c55 (reminder dropped, recovery 270s -> 300s); this pins them.
    code = next(a for a in _wf("hub-oncall-watchdog")["actions"] if a["id"] == "decide")["code"]
    assert "GREEN_FOR = 300 " in code
    assert "BACKLOG_SEC = 1800" in code
    assert '"now": now.isoformat(),' in code  # green_since is not floored to seconds
    assert "REMINDER" not in code.upper().replace("NO REMINDERS", "")
    # 3 consecutive failures alert, 2 do not; 1801s alerts, 1800s does not.
    assert _decide(_ok({**HEALTHY, "watchdog_consecutive_failures": 3}))["alert"] is True
    assert _decide(_ok({**HEALTHY, "watchdog_consecutive_failures": 2}))["alert"] is False
    assert _decide(_ok({**HEALTHY, "oldest_unprocessed_age_sec": 1801}))["alert"] is True
    assert _decide(_ok({**HEALTHY, "oldest_unprocessed_age_sec": 1800}))["alert"] is False
