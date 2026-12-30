"""The clock jobs of a host are the scheduled functions of template.yaml."""

import inspect

from src.dapier import jobs
from tests.test_api_server import functions


def test_the_jobs_are_the_scheduled_functions():
    scheduled = {}
    for name, properties in functions():
        for event in (properties.get("Events") or {}).values():
            if event["Type"] == "Schedule":
                assert event["Properties"].get("Enabled", True) is True
                scheduled[name] = (event["Properties"]["Schedule"], properties["Handler"], properties.get("Timeout", 30))
    # PostgreSQL has its own backups; this one copies DynamoDB tables.
    assert scheduled.pop("BackupFunction")
    assert {name: (job.schedule, f"src.dapier.{job.handler}", job.timeout) for name, job in jobs.JOBS.items()} == scheduled


def test_a_job_runs_its_handler_as_lambda_does(monkeypatch):
    for job in jobs.JOBS.values():
        module, name = job.handler.rsplit(".", 1)
        handler = getattr(__import__(f"src.dapier.{module}", fromlist=[name]), name)
        inspect.signature(handler).bind({}, None)
    monkeypatch.setattr("src.dapier.error_digest.handler", lambda event, context: (event, context))
    assert jobs.JOBS["ErrorDigestFunction"].run() == ({}, None)
