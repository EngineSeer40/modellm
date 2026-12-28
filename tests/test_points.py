"""The points hand each stage's output on, and change nothing when no function is given."""
import ast
import json
import re
from pathlib import Path

import pytest
import yaml

from src import agents, workflow
from src.core.contracts import AnalyticalPlan, ConceptualPlan
from src.database import connect
from src.points import POINTS
from src.workflow import run
from test_agent_workflow import workflow_case  # noqa: F401  (shared fixture)

ROOT = Path(__file__).parents[1]
VARIES = re.compile(r"time|execution_time|started_at_utc|elapsed_seconds|duration_seconds|output|experiment|retained_bytes")


def build_tables(project, command):
    """Stands in for dbt, which isn't the subject here: each model file becomes its table."""
    if command == "build":
        profile = yaml.safe_load((project / "profiles.yml").read_text())
        with connect(Path(profile["modellm"]["outputs"]["dev"]["path"])) as database:
            for file in (project / "models").glob("*.sql"):  # the fixture's models don't depend on each other
                sql = re.sub(r"\{\{ source\('raw', '(\w+)'\) \}\}", r"raw.\1", file.read_text())
                database.execute(f"CREATE TABLE main.{file.stem} AS {sql}")
    return {"command": command, "ok": True, "output": ""}


@pytest.fixture(autouse=True)
def quick_dbt(workflow_case, monkeypatch):
    monkeypatch.setattr(workflow, "run_dbt", build_tables)


def comparable(state):
    """The saved record with IDs and times masked, so that two runs can be compared."""
    def mask(value):
        if isinstance(value, dict):
            return {key: "-" if VARIES.fullmatch(key) else mask(item) for key, item in value.items()}
        if isinstance(value, list):
            return [mask(item) for item in value]
        if isinstance(value, str):
            value = value.replace(state["run_id"], "RUN")
            return re.sub(r"[0-9a-f]{12,}|\d+\.\d+s\b", "-", value)
        return value
    return mask(json.loads((Path(state["run_dir"]) / "result.json").read_text()))


def test_points_arrive_in_order_and_change_nothing(workflow_case, monkeypatch):
    received = {}

    def spy(owner, stage):
        real = getattr(owner, stage)
        monkeypatch.setattr(owner, stage, lambda *a, **kw: received.update({stage: a}) or real(*a, **kw))

    spy(agents, "conceptual")
    spy(agents, "implement")
    spy(agents, "analyse")
    spy(workflow, "summarize_models")
    swapped = {}

    def swap(name, value):
        if name == "intake":
            value = ("Reworded", list(value[1]), dict(value[2]), list(value[3]))
        elif name == "plan":
            value = value.model_copy()
        elif name == "models":
            value = list(value)
        elif name == "results":
            analysis, accepted = value
            value = (analysis.model_copy(update={"warnings": ["Swapped warning"]}),
                     [(spec.model_copy(update={"title": "Swapped title"}), result) for spec, result in accepted])
        elif name == "charts":
            value = []
        else:
            value = {**value, "swapped": True}
        swapped[name] = value
        return value

    # The first run also uses up the fixture's one-off failures, so the next two are comparable.
    changed = run(workflow_case.paths, "Compare accounts", workflow_case.root, on_point=swap)
    request, _, profiles, links = swapped["intake"]
    assert received["conceptual"][0] == request == changed["request"] == "Reworded"
    assert received["conceptual"][1] is profiles and received["conceptual"][2] is links
    assert received["implement"][0] is swapped["plan"] and received["analyse"][1] is swapped["plan"]
    assert received["summarize_models"][1] is swapped["models"]
    assert workflow_case.plot_requests == ["Reworded"]
    assert [attempt["title"] for attempt in changed["plot_attempts"]] == ["Swapped title"]
    assert "Swapped warning" in changed["quality_warnings"]
    assert changed["charts"] == [] and changed is swapped["page"]

    seen = []
    plain = run(workflow_case.paths, "Compare accounts", workflow_case.root)
    watched = run(workflow_case.paths, "Compare accounts", workflow_case.root,
                  on_point=lambda name, value: seen.append((name, value)) or value)

    assert watched["status"] == "complete", watched.get("error")
    assert comparable(watched) == comparable(plain)
    assert tuple(name for name, _ in seen) == POINTS == ("intake", "plan", "models", "results", "charts", "page")
    values = dict(seen)
    assert values["intake"] == ("Compare accounts", watched["raw_names"], watched["profiles"],
                                watched["relationships"])
    assert isinstance(values["plan"], ConceptualPlan) and values["plan"].model_dump() == watched["plan"]
    assert values["models"] == watched["model_names"]
    analysis, accepted = values["results"]
    assert isinstance(analysis, AnalyticalPlan) and analysis.model_dump() == watched["analysis"]
    assert [result.result_id for _, result in accepted] == [r["result_id"] for r in watched["analysis_results"]]
    assert values["charts"] is watched["charts"] and len(values["charts"]) == 1
    assert values["page"] is watched


def test_failed_run_reaches_the_points_before_the_failure_and_then_the_page(workflow_case, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("Analyst unavailable")

    monkeypatch.setattr(agents, "analyse", fail)
    seen = []
    result = run(workflow_case.paths, "Compare accounts", workflow_case.root,
                 on_point=lambda name, value: seen.append((name, value)) or value)

    assert result["status"] == "failed"
    assert [name for name, _ in seen] == ["intake", "plan", "models", "page"]
    assert seen[-1][1] is result and "usage" in result


def test_src_does_not_depend_on_evaluation_and_the_points_know_no_contract():
    imported = {}
    for path in (ROOT / "src").rglob("*.py"):
        nodes = list(ast.walk(ast.parse(path.read_text())))
        imported[path.name] = [alias.name for node in nodes if isinstance(node, ast.Import) for alias in node.names]
        imported[path.name] += [node.module or "" for node in nodes if isinstance(node, ast.ImportFrom)]
    assert not [name for names in imported.values() for name in names if name.split(".")[0] == "evaluation"]
    assert imported["points.py"] == ["typing"]
