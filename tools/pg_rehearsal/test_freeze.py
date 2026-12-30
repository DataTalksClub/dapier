from datetime import datetime, timezone
import json

import pytest

from tools.pg_rehearsal.freeze import FreezeError, SANDBOX_ACCOUNT, WriterFreeze, main


ARN = f"arn:aws:lambda:eu-west-1:{SANDBOX_ACCOUNT}:function:"
STACK = f"arn:aws:cloudformation:eu-west-1:{SANDBOX_ACCOUNT}:stack/rehearsal/fixture"
APPROVAL = {"execute": True, "confirm_stack": "rehearsal"}


class AWS:
    def __init__(self):
        self.account = SANDBOX_ACCOUNT
        self.rules = {"fixed": "ENABLED", "dapier-schedule-kept": "DISABLED",
                      "dapier-poll-unrelated": "ENABLED"}
        self.targets = {"dapier-poll-unrelated": ARN + "outsider"}
        self.mappings = {"mapping": "Enabled", "cold-mapping": "Disabled"}
        self.reserved = {"ingress": None, "worker": 8, "idle": 0}
        self.mutations = []
        self.crash = None
        self.now = 1800000000
        self.write_minute = None
        self.metric_status = "Complete"
        self.metric_calls = []
        self.transition = False
        self.metric_pagination = False
        self.state = None

    def snapshot(self):
        return json.dumps([self.rules, self.mappings, self.reserved], sort_keys=True).encode()

    def changed(self, label):
        assert self.state.is_file(), "must persist original state before mutation"
        self.mutations.append(label)
        if len(self.mutations) == self.crash:
            raise OSError("simulated process loss after mutation")

    def get_caller_identity(self):
        return {"Account": self.account}

    def describe_stacks(self, **kwargs):
        return {"Stacks": [{"StackId": STACK, "StackStatus": "UPDATE_COMPLETE"}]}

    def list_stack_resources(self, NextToken=None, **kwargs):
        if NextToken:
            return {"StackResourceSummaries": [
                {"ResourceType": "AWS::DynamoDB::Table", "PhysicalResourceId": "items"},
                {"ResourceType": "AWS::Events::Rule", "PhysicalResourceId": "fixed"},
            ]}
        return {"NextToken": "rest", "StackResourceSummaries": [
            {"ResourceType": "AWS::Lambda::Function", "PhysicalResourceId": name}
            for name in self.reserved
        ]}

    def list_rules(self, NextToken=None):
        names = sorted(self.rules)
        if NextToken is None:
            return {"NextToken": "rest", "Rules": [{"Name": names[0], "State": self.rules[names[0]]}]}
        return {"Rules": [{"Name": name, "State": self.rules[name]} for name in names[1:]]}

    def list_targets_by_rule(self, Rule):
        return {"Targets": [{"Arn": self.targets.get(Rule, ARN + "worker:live")}]}

    def get_function_configuration(self, FunctionName):
        return {"Timeout": 300 if FunctionName == "worker" else 30, "FunctionArn": ARN + FunctionName}

    def get_function_concurrency(self, FunctionName):
        value = self.reserved[FunctionName]
        return {} if value is None else {"ReservedConcurrentExecutions": value}

    def list_event_source_mappings(self, FunctionName, Marker=None):
        if FunctionName != "worker":
            return {"EventSourceMappings": []}
        key = "cold-mapping" if Marker else "mapping"
        result = {"EventSourceMappings": [{"UUID": key, "State": self.mappings[key]}]}
        if Marker is None:
            result["NextMarker"] = "rest"
        return result

    def disable_rule(self, Name):
        self.rules[Name] = "DISABLED"
        self.changed(Name)

    def enable_rule(self, Name):
        self.rules[Name] = "ENABLED"
        self.changed(Name)

    def update_event_source_mapping(self, UUID, Enabled):
        if self.transition:
            self.mappings[UUID] = "Enabling" if Enabled else "Disabling"
        else:
            self.mappings[UUID] = "Enabled" if Enabled else "Disabled"
        self.changed(UUID)

    def put_function_concurrency(self, FunctionName, ReservedConcurrentExecutions):
        self.reserved[FunctionName] = ReservedConcurrentExecutions
        self.changed(FunctionName)

    def delete_function_concurrency(self, FunctionName):
        self.reserved[FunctionName] = None
        self.changed(FunctionName)

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, NextToken=None):
        self.metric_calls.append((StartTime, EndTime))
        results = []
        for query in MetricDataQueries:
            metric = query["MetricStat"]["Metric"]["MetricName"]
            write = (metric == "ConsumedWriteCapacityUnits" and self.write_minute is not None
                     and StartTime.timestamp() <= self.write_minute < EndTime.timestamp())
            results.append({"Id": query["Id"], "StatusCode": self.metric_status,
                            "Values": [1] if write else []})
        if self.metric_pagination and not NextToken:
            return {"NextToken": "rest", "MetricDataResults": [
                {**result, "StatusCode": "PartialData"} for result in results]}
        return {"MetricDataResults": results}


@pytest.fixture
def fixture(tmp_path):
    aws = AWS()
    aws.state = tmp_path / "state.json"

    def client(name):
        return aws
    return aws, WriterFreeze(client, "rehearsal", aws.state, region="eu-west-1", clock=lambda: aws.now)


def finish_unfreeze(control):
    for _ in range(3):
        if control.run("unfreeze", **APPROVAL)["restored"]:
            return
    pytest.fail("unfreeze did not finish")


def test_round_trip_and_live_discovery(fixture):
    aws, control = fixture
    plan = control.run()
    assert not aws.state.exists()
    assert aws.mutations == []
    aws.rules["dapier-poll-late"] = "ENABLED"
    before = aws.snapshot()
    assert "dapier-poll-late" not in plan["current"]["rules"]
    assert "dapier-poll-unrelated" not in plan["current"]["rules"]
    control.run("freeze", **APPROVAL)
    assert aws.mutations == ["dapier-poll-late", "fixed", "mapping", "ingress", "worker"]
    assert aws.rules["dapier-poll-late"] == "DISABLED"
    saved = json.loads(aws.state.read_text())
    assert saved["original"]["functions"]["worker"]["reserved"] == 8
    assert saved["original"]["functions"]["ingress"]["reserved"] is None
    finish_unfreeze(control)
    assert aws.mutations[5:] == ["worker", "ingress", "mapping", "fixed", "dapier-poll-late"]
    assert aws.snapshot() == before
    assert control.run("unfreeze", **APPROVAL) == {"restored": True}
    assert len(aws.mutations) == 10


@pytest.mark.parametrize("crash", range(1, 5))
def test_freeze_resumes_after_each_mutation(fixture, crash):
    aws, control = fixture
    before = aws.snapshot()
    aws.crash = crash
    with pytest.raises(OSError):
        control.run("freeze", **APPROVAL)
    assert json.loads(aws.state.read_text())["phase"] == "freezing"
    aws.crash = None
    control.run("freeze", **APPROVAL)
    assert aws.mutations == ["fixed", "mapping", "ingress", "worker"]
    finish_unfreeze(control)
    assert aws.snapshot() == before


@pytest.mark.parametrize("crash", range(1, 5))
def test_unfreeze_resumes_after_each_mutation(fixture, crash):
    aws, control = fixture
    before = aws.snapshot()
    control.run("freeze", **APPROVAL)
    aws.crash = len(aws.mutations) + crash
    with pytest.raises(OSError):
        finish_unfreeze(control)
    aws.crash = None
    finish_unfreeze(control)
    assert aws.snapshot() == before


def test_guards_and_cli(fixture, capsys):
    aws, control = fixture
    args = ["--stack", "rehearsal", "--state", str(aws.state)]
    main(args, client=control.client)
    assert json.loads(capsys.readouterr().out)["target"]["reserved_concurrency"] == 0
    for command in ("freeze", "unfreeze"):
        with pytest.raises(FreezeError, match="requires"):
            control.run(command, confirm_stack="rehearsal")
        with pytest.raises(FreezeError, match="requires"):
            control.run(command, execute=True, confirm_stack="wrong")
    aws.account = "000000000000"
    for command in ("plan", "freeze", "verify", "unfreeze"):
        with pytest.raises(FreezeError, match="sandbox"):
            control.run(command, **APPROVAL)
    assert aws.mutations == []
    assert not aws.state.exists()


def test_metric_gate_and_late_write(fixture):
    aws, control = fixture
    aws.transition = True
    aws.metric_pagination = True
    control.run("freeze", **APPROVAL)
    with pytest.raises(FreezeError, match="not yet fenced"):
        control.run("verify")
    aws.mappings["mapping"] = "Disabled"
    with pytest.raises(FreezeError, match="windows"):
        control.run("verify")
    aws.now += 960
    verified = control.run("verify")
    assert verified == {"freeze_second": 1800000660, "metrics_checked_through": 1800000660}
    assert aws.metric_calls[0][0] == datetime.fromtimestamp(1800000360, timezone.utc)
    aws.write_minute = verified["freeze_second"] + 60
    with pytest.raises(FreezeError, match="observed after drain"):
        control.run("verify")
    aws.write_minute = None
    aws.metric_status = "PartialData"
    with pytest.raises(FreezeError, match="did not complete"):
        control.run("verify")


def test_verify_requires_refreeze_when_rules_change(fixture):
    aws, control = fixture
    control.run("freeze", **APPROVAL)
    aws.rules["dapier-poll-late"] = "ENABLED"
    with pytest.raises(FreezeError, match="rules inventory changed"):
        control.run("verify")
    old_timestamp = aws.now
    aws.now += 120
    assert control.run("freeze", **APPROVAL)["fenced_at"] > old_timestamp
    finish_unfreeze(control)
    assert aws.rules["dapier-poll-late"] == "ENABLED"


def test_release_returns_only_the_mail_intake_and_alarms(fixture):
    stack, control = fixture
    mail, alarms = "rehearsal-EmailIngressFunction-A1", "rehearsal-AlarmNotifyFunction-B2"
    stack.reserved.update({mail: None, alarms: 5})
    settings = stack.snapshot()
    with pytest.raises(FreezeError, match="Missing freeze state"):
        control.run("release", **APPROVAL)
    control.run("freeze", **APPROVAL)
    with pytest.raises(FreezeError, match="--execute"):
        control.run("release")
    for _ in range(2):
        assert control.run("release", **APPROVAL) == {"released": [alarms, mail]}
    assert (stack.reserved[mail], stack.reserved[alarms]) == (None, 5)
    assert {name: value for name, value in stack.reserved.items() if name not in (mail, alarms)} == dict.fromkeys(
        ("ingress", "worker", "idle"), 0)
    assert set(stack.rules.values()) == {"DISABLED", "ENABLED"} and set(stack.mappings.values()) == {"Disabled"}
    # The window for proving a freeze second is over, but the way back stays open.
    for command in ("verify", "freeze"):
        with pytest.raises(FreezeError):
            control.run(command, **APPROVAL)
    finish_unfreeze(control)
    assert stack.snapshot() == settings


def test_release_refuses_a_stack_without_the_intake(fixture):
    stack, control = fixture
    control.run("freeze", **APPROVAL)
    with pytest.raises(FreezeError, match="missing"):
        control.run("release", **APPROVAL)
    assert stack.reserved["ingress"] == 0
