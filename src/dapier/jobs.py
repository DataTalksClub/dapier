"""The jobs that run on a clock, for hosts without Lambda.

On AWS each is a function with its own schedule in ``template.yaml``; a test keeps the
two lists equal. The daily backup is missing on purpose: it copies DynamoDB tables, and
PostgreSQL has its own backups.
"""

import importlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Job:
    schedule: str
    handler: str
    timeout: int  # seconds, as the function's

    def run(self):
        module, name = self.handler.rsplit(".", 1)
        return getattr(importlib.import_module(f"..{module}", __name__), name)({}, None)


JOBS = {
    "YouTubeSubscriptionFunction": Job("rate(4 days)", "triggers.intake.youtube_subscriptions.handler", 30),
    "EmailRefusalHeartbeatFunction": Job("rate(1 minute)", "triggers.email_refusals.heartbeat", 15),
    "ErrorDigestFunction": Job("cron(0 7 * * ? *)", "error_digest.handler", 120),
    "ConnectionDigestFunction": Job("cron(30 7 * * ? *)", "connection_digest.handler", 30),
    "TelegramHealthFunction": Job("rate(5 minutes)", "triggers.telegram_health.handler", 60),
}
