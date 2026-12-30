"""Plan, fence and restore the sandbox stack's writers.

Verification requires an operator change freeze on deploys, rule edits and direct
DynamoDB writers. CloudWatch silence is corroboration, not a write fence.
"""

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import tempfile
import time

from botocore.exceptions import BotoCoreError, ClientError


SANDBOX_ACCOUNT = "817685572750"
DYNAMIC_RULE_PREFIXES = ("dapier-poll-", "dapier-schedule-")
METRIC_LAG_SECONDS = 300


class FreezeError(RuntimeError):
    pass


def _pages(call, field, *, request_token="NextToken", response_token="NextToken", **kwargs):
    while True:
        page = call(**kwargs)
        yield from page[field]
        if not page.get(response_token):
            return
        kwargs[request_token] = page[response_token]


def _snapshot(path, state):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        scratch = Path(handle.name)
        try:
            json.dump(state, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(scratch, path)
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            scratch.unlink(missing_ok=True)


@contextmanager
def _state_lock(path, *, exclusive):
    with path.with_name(path.name + ".lock").open("a" if exclusive else "r") as lock:
        try:
            mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FreezeError("Another process is updating this freeze state") from None
        yield


# These write no table. They must run again once PostgreSQL is open: the first puts mail that
# SES stored in S3 on the queue, and AWS drops an event it could not deliver for six hours.
# The second mails CloudWatch alarms.
RELEASED = ("EmailIngressFunction", "AlarmNotifyFunction")


def _minute_after(second):
    return (int(second) // 60 + 1) * 60


def _utc(second):
    return datetime.fromtimestamp(second, timezone.utc)


class WriterFreeze:
    def __init__(self, client, stack, state_file, *, region, clock=time.time):
        self.client = client
        self.stack = stack
        self.path = Path(state_file)
        self.region = region
        self.clock = clock

    def _inventory(self):
        cloudformation = self.client("cloudformation")
        status, = cloudformation.describe_stacks(StackName=self.stack)["Stacks"]
        stack_id = status["StackId"]
        if ":".join(stack_id.split(":")[3:5]) != f"{self.region}:{SANDBOX_ACCOUNT}":
            raise FreezeError("Stack ARN does not match the sandbox and requested region")
        if status["StackStatus"] not in {"CREATE_COMPLETE", "UPDATE_COMPLETE",
                                         "UPDATE_ROLLBACK_COMPLETE", "IMPORT_COMPLETE"}:
            raise FreezeError("Stack must be in a stable state")
        resources = list(_pages(cloudformation.list_stack_resources, "StackResourceSummaries",
                                StackName=stack_id))
        if any(res["ResourceType"] == "AWS::CloudFormation::Stack" for res in resources):
            raise FreezeError("Nested stacks require a separate writer inventory")

        def ids(kind):
            return sorted(res["PhysicalResourceId"] for res in resources
                          if res["ResourceType"] == kind)

        aws_lambda = self.client("lambda")
        events = self.client("events")
        fixed = set(ids("AWS::Events::Rule"))
        tables = ids("AWS::DynamoDB::Table")
        functions, mappings, rules = {}, {}, {}
        function_arns = set()
        for name in ids("AWS::Lambda::Function"):
            configuration = aws_lambda.get_function_configuration(FunctionName=name)
            function_arns.add(configuration["FunctionArn"])
            concurrency = aws_lambda.get_function_concurrency(FunctionName=name)
            functions[name] = {"timeout": configuration["Timeout"],
                               "reserved": concurrency.get("ReservedConcurrentExecutions")}
            for mapping in _pages(aws_lambda.list_event_source_mappings, "EventSourceMappings",
                                  request_token="Marker", response_token="NextMarker",
                                  FunctionName=name):
                mappings[mapping["UUID"]] = mapping["State"]
        if not functions or not tables:
            raise FreezeError("Expected stack Lambda functions and DynamoDB tables")
        for rule in _pages(events.list_rules, "Rules"):
            name = rule["Name"]
            if name in fixed:
                rules[name] = rule["State"]
            elif name.startswith(DYNAMIC_RULE_PREFIXES):
                targets = list(_pages(events.list_targets_by_rule, "Targets", Rule=name))
                if not targets or any(target["Arn"] in function_arns
                       or target["Arn"].rsplit(":", 1)[0] in function_arns for target in targets):
                    rules[name] = rule["State"]
        if not fixed.issubset(rules):
            raise FreezeError("A stack EventBridge rule is missing from the default bus")
        return {"stack_id": stack_id, "functions": functions, "mappings": mappings,
                "rules": rules, "tables": tables}

    def run(self, command="plan", *, execute=False, confirm_stack=None, quiet_minutes=5):
        mutating = command in {"freeze", "release", "unfreeze"}
        if command not in {"plan", "freeze", "verify", "release", "unfreeze"}:
            raise FreezeError("Unknown command")
        if mutating and (not execute or confirm_stack != self.stack):
            raise FreezeError("Mutation requires --execute and --confirm-stack with the stack name")
        if quiet_minutes < 1:
            raise FreezeError("quiet-minutes must be positive")
        if self.client("sts").get_caller_identity()["Account"] != SANDBOX_ACCOUNT:
            raise FreezeError("Only the sandbox account is allowed")
        if command in {"verify", "release", "unfreeze"} and not self.path.is_file():
            raise FreezeError("Missing freeze state file")
        lock = nullcontext() if command == "plan" else _state_lock(self.path, exclusive=mutating)
        with lock:
            current = self._inventory()
            if command == "plan":
                return {"current": current, "target": {"rules": "DISABLED",
                        "mappings": "Disabled", "reserved_concurrency": 0}}
            if command == "freeze" and not self.path.exists():
                state = {"original": current, "phase": "freezing", "fenced_at": None}
            else:
                state = json.loads(self.path.read_text())
                original = state["original"]
                if original["stack_id"] != current["stack_id"]:
                    raise FreezeError("Freeze state belongs to another stack")
                if original["tables"] != current["tables"]:
                    raise FreezeError("Stack table inventory changed")
            if command == "freeze":
                return self._freeze(state, current)
            if command == "verify":
                return self._verify(state, current, quiet_minutes)
            if command == "release":
                return self._release(state, current)
            return self._unfreeze(state, current)

    def _freeze(self, state, current):
        if state["phase"] not in {"freezing", "frozen"}:
            raise FreezeError("Restoration has started. Use a new state file for a new freeze")
        original = state["original"]
        previous_size = sum(len(original[kind]) for kind in ("rules", "mappings", "functions"))
        for kind, allowed in (("rules", {"ENABLED", "DISABLED"}),
                              ("mappings", {"Enabled", "Disabled"})):
            entries = original[kind]
            for identifier, value in current[kind].items():
                entries.setdefault(identifier, value)
            if set(entries.values()) - allowed:
                raise FreezeError("Cannot preserve an unsupported rule or transitional mapping state")
        for name, config in current["functions"].items():
            original["functions"].setdefault(name, config)
        self._check_inventory(original, current)
        needed = (any(value != "DISABLED" for value in current["rules"].values())
                  or any(value not in {"Disabling", "Disabled"} for value in current["mappings"].values())
                  or any(config["reserved"] != 0 for config in current["functions"].values()))
        same_inventory = previous_size == sum(len(original[kind]) for kind in ("rules", "mappings", "functions"))
        if state["phase"] == "frozen" and not needed and same_inventory:
            return {"fenced_at": state["fenced_at"]}
        state.update(phase="freezing", fenced_at=None)
        _snapshot(self.path, state)
        events = self.client("events")
        aws_lambda = self.client("lambda")
        for rule, value in sorted(current["rules"].items()):
            if value != "DISABLED":
                events.disable_rule(Name=rule)
        for mapping, value in sorted(current["mappings"].items()):
            if value == "Enabled":
                aws_lambda.update_event_source_mapping(UUID=mapping, Enabled=False)
            elif value not in {"Disabling", "Disabled"}:
                raise FreezeError("Wait for the mapping transition, then resume freeze")
        for name, config in sorted(current["functions"].items()):
            if config["reserved"] != 0:
                aws_lambda.put_function_concurrency(FunctionName=name, ReservedConcurrentExecutions=0)
        state.update(phase="frozen", fenced_at=self.clock())
        _snapshot(self.path, state)
        return {"fenced_at": state["fenced_at"]}

    @staticmethod
    def _check_inventory(original, current):
        for kind in ("rules", "mappings", "functions"):
            if set(original[kind]) != set(current[kind]):
                raise FreezeError(f"Stack {kind} inventory changed")
        if any(config["timeout"] != current["functions"][name]["timeout"]
               for name, config in original["functions"].items()):
            raise FreezeError("Lambda timeout changed during the freeze")

    def _verify(self, state, current, quiet_minutes):
        if state["phase"] != "frozen":
            raise FreezeError("Freeze has not completed")
        self._check_inventory(state["original"], current)
        if (any(value != "DISABLED" for value in current["rules"].values())
                or any(value != "Disabled" for value in current["mappings"].values())
                or any(fn["reserved"] != 0 for fn in current["functions"].values())):
            raise FreezeError("A rule, mapping or function is not yet fenced")
        # AWS has no per-stack active-invocation API. Wait out the longest configured timeout.
        drain = _minute_after(state["fenced_at"] + max(fn["timeout"] for fn in current["functions"].values()))
        freeze_second = drain + quiet_minutes * 60
        now = int(self.clock())
        settled = (now - METRIC_LAG_SECONDS) // 60 * 60
        if settled < freeze_second:
            raise FreezeError("Drain and quiet windows have not elapsed with metric publication allowance")
        metric_specs = [
            ("AWS/DynamoDB", "ConsumedWriteCapacityUnits", "TableName", name)
            for name in current["tables"]
        ] + [
            ("AWS/Lambda", "Invocations", "FunctionName", name)
            for name in current["functions"]
        ]
        for offset in range(0, len(metric_specs), 100):
            self._verify_metrics(metric_specs[offset:offset + 100], drain, now)
        # Inspect recent samples too, while only counting settled minutes as evidence.
        return {"freeze_second": freeze_second, "metrics_checked_through": settled}

    def _verify_metrics(self, metrics, start, end):
        queries = [
            {"Id": f"m{index}", "MetricStat": {
                "Metric": {"Namespace": namespace, "MetricName": name,
                           "Dimensions": [{"Name": dimension, "Value": value}]},
                "Period": 60, "Stat": "Sum"}}
            for index, (namespace, name, dimension, value) in enumerate(metrics)
        ]
        seen = set()
        expected = {query["Id"] for query in queries}
        cloudwatch = self.client("cloudwatch")
        kwargs = {"MetricDataQueries": queries, "StartTime": _utc(start), "EndTime": _utc(end)}
        while True:
            page = cloudwatch.get_metric_data(**kwargs)
            if page.get("Messages"):
                raise FreezeError("CloudWatch returned a query warning")
            for result in page["MetricDataResults"]:
                if (result["StatusCode"] not in {"Complete", "PartialData"} or result.get("Messages")
                        or result["Id"] not in expected):
                    raise FreezeError("CloudWatch metric results could not be verified")
                if any(value != 0 for value in result["Values"]):
                    raise FreezeError("Write capacity or Lambda invocations observed after drain")
                if result["StatusCode"] == "Complete":
                    seen.add(result["Id"])
            if not page.get("NextToken"):
                break
            kwargs["NextToken"] = page["NextToken"]
        if seen != expected:
            raise FreezeError("CloudWatch did not complete every metric series")

    def _release(self, state, current):
        """After opening only. A freeze second can no longer be verified from here on."""
        if state["phase"] not in {"frozen", "opened"}:
            raise FreezeError("Only a completed freeze can release its mail intake")
        self._check_inventory(state["original"], current)
        names = [name for name in sorted(current["functions"]) if any(f"-{part}-" in name for part in RELEASED)]
        if len(names) != len(RELEASED):
            raise FreezeError("The mail intake or alarm function is missing from the stack")
        state["phase"] = "opened"
        _snapshot(self.path, state)
        for name in names:
            self._restore_function(name, state["original"], current)
        return {"released": names}

    def _restore_function(self, name, original, current):
        reserved = original["functions"][name]["reserved"]
        if current["functions"][name]["reserved"] == reserved:
            return
        aws_lambda = self.client("lambda")
        if reserved is None:
            aws_lambda.delete_function_concurrency(FunctionName=name)
        else:
            aws_lambda.put_function_concurrency(FunctionName=name, ReservedConcurrentExecutions=reserved)

    def _unfreeze(self, state, current):
        original = state["original"]
        self._check_inventory(original, current)
        if state["phase"] == "restored":
            return {"restored": True}
        state["phase"] = "restoring"
        _snapshot(self.path, state)
        aws_lambda = self.client("lambda")
        events = self.client("events")
        for name in sorted(original["functions"], reverse=True):
            self._restore_function(name, original, current)
        pending = False
        for mapping, desired in sorted(original["mappings"].items(), reverse=True):
            observed = current["mappings"][mapping]
            if observed == desired:
                continue
            if observed in {"Enabled", "Disabled"}:
                aws_lambda.update_event_source_mapping(UUID=mapping, Enabled=desired == "Enabled")
            pending = True
        if pending:
            return {"restored": False, "awaiting_mappings": True}
        for name, desired in sorted(original["rules"].items(), reverse=True):
            if current["rules"][name] != desired:
                (events.enable_rule if desired == "ENABLED" else events.disable_rule)(Name=name)
        state["phase"] = "restored"
        _snapshot(self.path, state)
        return {"restored": True}


def main(argv=None, *, client=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="plan", choices=("plan", "freeze", "verify", "release", "unfreeze"))
    parser.add_argument("--stack", required=True)
    parser.add_argument("--region", default="eu-west-1")
    parser.add_argument("--state", type=Path, default=Path("writer-freeze.json"))
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm-stack")
    parser.add_argument("--quiet-minutes", type=int, default=5)
    args = parser.parse_args(argv)
    if client is None:
        import boto3

        session = boto3.Session(region_name=args.region)
        client = session.client
    try:
        result = WriterFreeze(client, args.stack, args.state, region=args.region).run(
            args.command, execute=args.execute, confirm_stack=args.confirm_stack, quiet_minutes=args.quiet_minutes,
        )
    except (FreezeError, BotoCoreError, ClientError, OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
