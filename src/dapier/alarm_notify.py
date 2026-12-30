"""CloudWatch alarm email delivery: SNS -> this handler -> SES.

The template's alarms (dead-letter queues, worker/renderer/backup errors)
point ``AlarmActions`` at one SNS topic whose subscription is this
function. Every other failure path in dapier emails the operator through
``engine.notify``; alarms were the last silent failure surface — they
fired into the void because they had no actions at all.

The recipients are the same operator inboxes ``notify.operator_recipients``
resolves, sent From the verified ``EmailSender`` identity, so a fired
alarm lands wherever run failures already land. The SNS message is a JSON
CloudWatch notification; anything unparseable is quoted verbatim so the
email is still actionable.
"""

import json


def handler(event, context=None):
    from .engine.notify import operator_recipients

    body, subject = _summarize(event, operator_recipients()[0])
    return {"notified": send(subject, body)}


def send(subject, body):
    """One mail to the operator inboxes."""
    from .engine.actions.email import ses_body
    from .engine.notify import operator_recipients, operator_sender, ses_client

    sender = operator_sender()
    recipients = operator_recipients()
    ses_client().send_email(
        Source=sender,
        Destination={"ToAddresses": recipients},
        Message={
            "Subject": {"Data": subject, "Charset": "utf-8"},
            "Body": ses_body(body),
        },
    )
    return recipients


def _summarize(event, sender):
    """Subject and body for one SNS record; extra records append."""
    subjects, bodies = [], []
    for record in event.get("Records") or [{}]:
        raw = record.get("Sns", {}).get("Message", "")
        try:
            message = json.loads(raw)
            alarm = message.get("AlarmName", "unknown-alarm")
            reason = message.get("NewStateReason", raw)
            trigger = message.get("Trigger") or {}
            if (trigger.get("Namespace") == "Dapier/Triggers"
                    and trigger.get("MetricName") == "EmailSenderPolicyRefused"
                    and message.get("NewStateValue") == "ALARM"):
                from .triggers.email_refusals import alarm_details

                # Keep the bounded CloudWatch reason separate from the details:
                # its 2000-char cap must not truncate the actionable context.
                details = alarm_details(message.get("StateChangeTime"))
            else:
                details = ""
        except (ValueError, AttributeError):
            alarm, reason, details = "unknown-alarm", raw, ""
        subjects.append(f"[dapier] alarm: {alarm}")
        bodies.append(
            "A dapier CloudWatch alarm changed state.\n"
            f"\nalarm: {alarm}\n\n{str(reason)[:2000]}\n"
            + (f"\nSender-policy refusals (last 24 hours):\n\n{details}\n" if details else "")
        )
    subject = subjects[0] if len(subjects) == 1 else f"[dapier] {len(subjects)} alarms fired"
    return "\n".join(bodies), subject
