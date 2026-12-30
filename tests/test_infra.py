"""The start function written inside the service template."""
import json
import sys
import time
import types
from pathlib import Path

import pytest
import yaml

INFRA = Path(__file__).parents[1] / "infra"


class TemplateLoader(yaml.SafeLoader):
    pass


# CloudFormation tags such as !Ref are not needed to reach the function's code.
TemplateLoader.add_multi_constructor("!", lambda loader, suffix, node: None)
TEMPLATE = yaml.load((INFRA / "service.yaml").read_text(), Loader=TemplateLoader)
CODE = TEMPLATE["Resources"]["StartFunction"]["Properties"]["Code"]["ZipFile"]


class StandInEcs:
    def __init__(self):
        self.tasks, self.runs, self.run_result, self.error = [], [], {"tasks": [{}], "failures": []}, None

    def list_tasks(self, cluster, desiredStatus):
        if self.error:
            raise self.error
        return {"taskArns": self.tasks if desiredStatus == "RUNNING" else []}

    def run_task(self, **request):
        self.runs.append(request)
        return self.run_result


@pytest.fixture
def start(monkeypatch):
    ecs = StandInEcs()
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name: ecs))
    for name in ("CLUSTER", "TASK_DEFINITION", "SUBNETS", "SECURITY_GROUP"):
        monkeypatch.setenv(name, "stand-in")
    namespace = {}
    exec(CODE, namespace)

    def call(method="POST"):
        response = namespace["handler"]({"requestContext": {"http": {"method": method}}}, None)
        return response["statusCode"], json.loads(response["body"])

    return call, ecs


def test_starts_one_task_when_none_is_running(start, monkeypatch):
    call, ecs = start
    monkeypatch.setenv("SUBNETS", "subnet-a,subnet-b")
    assert call() == (200, {"status": "started"})
    [run] = ecs.runs
    # Without a public address the task cannot pull its image or reach the tunnel.
    network = run["networkConfiguration"]["awsvpcConfiguration"]
    assert (network["subnets"], network["assignPublicIp"]) == (["subnet-a", "subnet-b"], "ENABLED")
    assert run["capacityProviderStrategy"][0]["capacityProvider"] == "FARGATE_SPOT"


def test_starts_nothing_when_a_task_is_running_or_starting(start):
    call, ecs = start
    ecs.tasks = ["task"]
    assert call() == (200, {"status": "running"})
    assert ecs.runs == []


def test_quick_repeats_share_a_token_and_later_requests_do_not(start, monkeypatch):
    call, ecs = start
    for now in (600, 601, 899, 900):
        monkeypatch.setattr(time, "time", lambda now=now: now)
        call()
    tokens = [run["clientToken"] for run in ecs.runs]
    assert len(set(tokens[:3])) == 1 and tokens[3] != tokens[0]


@pytest.mark.parametrize("fault", [
    {"run_result": {"tasks": [], "failures": []}},
    {"error": RuntimeError("private detail")},
])
def test_an_ecs_failure_is_an_error_without_detail(start, fault):
    call, ecs = start
    vars(ecs).update(fault)
    assert call() == (503, {"status": "error"})


def test_only_post_is_accepted(start):
    call, ecs = start
    assert call("GET") == (405, {"status": "error"})
    assert ecs.runs == []
