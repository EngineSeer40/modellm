"""Running a case, with every agent and dbt replaced by stand-ins. No model is ever called."""

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

import boto3
import langfuse
import pytest
import yaml

from evaluation import running
from evaluation.__main__ import main
from evaluation.case import load_case
from evaluation.scoring import read_scores
from src import agents, telemetry, workflow
from src.config import ReleaseSettings, current_settings
from src.context_cost import COST_EXPERIMENT_STAGES, configured_cost_experiments
from src.core.contracts import (
    AnalysisDimension, AnalysisMeasure, AnalysisSpec, AnalyticalPlan, BusinessProcessPlan, ConceptualPlan, DbtFile,
    DimensionalPlan, DimensionPlan, FactDimensionLink, FactPlan, FieldDefinition, FieldRef, MatchPair, MatchStep,
    ModelOutput, OutputKeyPair, PlottingPlan, QueryDefinition, SourceMatchPath)
from src.database import connect
from src.execution import current_budget
from src.storage import cleanup_run_workspaces
from src.workspace import RunWorkspace

NAME = "call_centre_two_tables"


def forbidden(*args, **kwargs):
    raise AssertionError("This must not be called")


@pytest.fixture(autouse=True)
def nothing_billed(monkeypatch):
    """No AWS client can be made and no trace leaves, whatever environment the tests run in."""
    monkeypatch.setattr(boto3.session.Session, "client", forbidden)
    monkeypatch.setattr(telemetry, "_langfuse_client", None)
    monkeypatch.setattr(telemetry, "_langfuse_public", False)
    # The command changes these two, so they are always set here and put back afterwards.
    monkeypatch.setenv("MODELLM_LANGFUSE_PUBLIC", "true")
    monkeypatch.setenv("MODELLM_COST_EXPERIMENTS", "")
    monkeypatch.setenv("MODELLM_LANGFUSE_ENABLED", "false")


def build_tables(project, command):
    """Stands in for dbt: each model file becomes its table."""
    if command == "build":
        profile = yaml.safe_load((project / "profiles.yml").read_text())
        with connect(Path(profile["modellm"]["outputs"]["dev"]["path"])) as database:
            for file in (project / "models").glob("*.sql"):
                sql = re.sub(r"\{\{ source\('raw', '(\w+)'\) \}\}", r"raw.\1", file.read_text())
                database.execute(f"CREATE TABLE main.{file.stem} AS {sql}")
    return {"command": command, "ok": True, "output": ""}


def copied(name, dataset, column, **more):
    return ModelOutput(name=name, description=name, definition=FieldDefinition(
        kind="copy", inputs=[FieldRef(dataset=dataset, column=column)]), **more)


def proposals():
    plan = ConceptualPlan(
        assumptions=[], unresolved_questions=[],
        business_processes=[BusinessProcessPlan(name="call_handling", description="Record each call")],
        dimensions=[DimensionPlan(
            name="dim_team", business_entity="Team", grain="one row per team", source_datasets=["teams"],
            natural_key_fields=["team_key"], surrogate_key="team_key", grain_key_fields=["team_key"],
            output_fields=[copied("team_key", "teams", "team_id"), copied("team_name", "teams", "team_name")])],
        facts=[FactPlan(
            name="fact_calls", business_process="call_handling", fact_type="transaction", grain="one row per call",
            grain_key_fields=["call_id"], modelling_rationale="One row for each recorded call",
            dimension_links=[FactDimensionLink(
                dimension_model="dim_team", unmatched_policy="exclude",
                key_pairs=[OutputKeyPair(fact_field="team_key", dimension_field="team_key")],
                source_paths=[SourceMatchPath(source_dataset="calls", steps=[MatchStep(pairs=[MatchPair(
                    left=FieldRef(dataset="calls", column="team_id"),
                    right=FieldRef(model="dim_team", column="team_key"))])])])],
            output_fields=[copied("call_id", "calls", "call_id"), copied("team_key", "calls", "team_id"),
                           copied("call_date", "calls", "call_date")])])
    dbt = DimensionalPlan(explanation="Calls with their team", files=[
        DbtFile(path="dim_team.sql",
                content="SELECT team_id AS team_key, team_name FROM {{ source('raw', 'teams') }}"),
        DbtFile(path="fact_calls.sql",
                content="SELECT call_id, team_id AS team_key, call_date FROM {{ source('raw', 'calls') }}"),
        DbtFile(path="schema.yml", content="""version: 2
models:
  - name: dim_team
    columns:
      - name: team_key
        data_tests: [unique, not_null]
  - name: fact_calls
    columns:
      - name: call_id
        data_tests: [unique, not_null]
      - name: team_key
        data_tests:
          - not_null
          - relationships:
              arguments:
                to: ref('dim_team')
                field: team_key
""")])
    analysis = AnalyticalPlan(qualifications=[], warnings=[], analyses=[AnalysisSpec(
        title="Monthly calls by team", concept_id="monthly_calls", population_definition="All recorded calls",
        question="How many calls did each team handle each month?", rationale="Count calls by team and month",
        grain="one row per team and month", row_key=["team_name", "month"], observation_rule=None,
        visualisation_goal="Compare teams over time",
        dimensions=[AnalysisDimension(field="team_name", semantic_type="categorical", description="Team"),
                    AnalysisDimension(field="month", semantic_type="temporal", description="Month")],
        measures=[AnalysisMeasure(field="calls", semantic_type="numeric", description="Calls",
                                  additivity="additive")],
        query=QueryDefinition(sql="SELECT t.team_name, date_trunc('month', f.call_date) AS month, "
                                  "count(*) AS calls FROM main.fact_calls f JOIN main.dim_team t USING (team_key) "
                                  "GROUP BY 1, 2 ORDER BY 1, 2"))])
    chart = PlottingPlan(function="line", columns={"x": "month", "y": "calls", "color": "team_name"}, options={})
    return plan, dbt, analysis, chart


@pytest.fixture
def stand_ins(monkeypatch):
    """Each agent returns a fixed proposal and reports one priced model call. Returns what reached them."""
    seen = {}

    def agent(stage, position, proposal):
        def call(*args, **kwargs):
            seen.update(settings=current_settings(), experiments=configured_cost_experiments())
            settings, emit = current_settings(), args[position]
            model = settings.plotting_model_id if stage == "visualisation generation" else settings.model_id
            message = {"metadata": {"usage": {"inputTokens": 1000, "outputTokens": 1000}}}
            current_budget().before_model()
            current_budget().record_response(message, model, settings.region)
            emit(stage, "model_call", f"Calling {model}",
                 {"call_id": stage, "model_id": model, "region": settings.region, "status": "started"})
            emit(stage, "model_call", "Done", {"call_id": stage, "status": "completed", "message": message})
            return proposal.model_copy(deep=True)
        return call

    plan, dbt, analysis, chart = proposals()
    monkeypatch.setattr(agents, "conceptual", agent("conceptual modelling", 3, plan))
    monkeypatch.setattr(agents, "implement", agent("generating dbt models", 3, dbt))
    monkeypatch.setattr(agents, "analyse", agent("analytical interpretation", 4, analysis))
    monkeypatch.setattr(agents, "plot", agent("visualisation generation", 2, chart))
    monkeypatch.setattr(agents, "interpret", forbidden)
    monkeypatch.setattr(workflow, "run_dbt", build_tables)
    return seen


def only_run(runs: Path) -> dict:
    [path] = runs.glob("2*/result.json")
    return json.loads(path.read_text())


def test_without_paid_nothing_is_written_and_nothing_is_called(tmp_path, monkeypatch, capsys):
    for agent in ("conceptual", "implement", "analyse", "plot", "interpret"):
        monkeypatch.setattr(agents, agent, forbidden)
    monkeypatch.setattr(running, "run", forbidden)
    monkeypatch.setattr(running, "configure_langfuse", forbidden)
    monkeypatch.setattr(langfuse, "Langfuse", forbidden)
    before = dict(os.environ)
    runs, scores = tmp_path / "runs", tmp_path / "scores"

    assert main(["run", NAME], scores, runs) == 0
    text = capsys.readouterr().out
    for expected in (load_case(NAME).request, "cost USD 0.75", "about USD 0.22 for the call centre case (measured once, 28 December 2026)",
                     f"{runs}/<new run ID>", "Trace: off", "add --paid",
                     f"  uv run --frozen --env-file .env python -m evaluation run {NAME} --paid\n"):
        assert expected in text
    assert list(tmp_path.iterdir()) == [] and dict(os.environ) == before

    # Neither a higher or meaningless limit nor a shortened --paid gets through.
    for refused in (["--max-cost", "0.76"], ["--max-cost", "0"], ["--max-cost", "-1"], ["--max-cost", "nan"],
                    ["--max-cost", "inf"], ["--pai"]):
        with pytest.raises(SystemExit) as stopped:
            main(["run", NAME, *refused], scores, runs)
        assert stopped.value.code == 2
    # Nor does calling the function behind the command.
    with pytest.raises(ValueError, match="at most 0.75"):
        running.run_case(NAME, paid=True, max_cost=100, runs=runs, scores=scores)
    assert list(tmp_path.iterdir()) == []


def test_a_paid_run_ends_with_six_points_a_score_for_each_result_and_the_cost(tmp_path, stand_ins, monkeypatch,
                                                                             capsys):
    runs, scores = tmp_path / "runs", tmp_path / "scores"

    code = main(["run", NAME, "--paid"], scores, runs)
    text = capsys.readouterr().out
    record = only_run(runs)
    assert code == 0, record.get("error")

    for stage in ("loading data", "conceptual modelling", "visualisation generation"):
        assert re.search(rf"\d+s  {stage}\n", text), stage
    assert all(f"{n}. {point}  (made by" in text for n, point in
               enumerate(("intake", "plan", "models", "results", "charts", "page"), 1))
    assert "Never reached" not in text and "can't be shown" not in text
    [result] = record["analysis_results"]
    [passed] = [s for s in read_scores(record["run_id"], scores) if s["name"] == "row_key"]
    assert result["rows"] == 72 and passed["metadata"]["item"].startswith(result["result_id"])
    assert passed["value"] == "pass"
    assert "1 conversation," in text and "4 model calls" in text and "1 model call," not in text
    assert re.search(r"Total +USD 0\.0[1-9]", text)

    # The case is named in evaluation.json and in the view, and not in the run's record.
    assert f"Case: {NAME} (data D1, request R1)" in text
    was = json.loads((runs / record["run_id"] / "evaluation.json").read_text())
    case, loaded = was["case"], load_case(NAME)
    assert (case["name"], case["data_level"], case["request_level"]) == (NAME, "D1", "R1")
    assert (case["request"], case["strains"], case["set"], case["why"], case["facts"]) == (
        loaded.request, list(loaded.strains), loaded.set, loaded.why, loaded.facts)
    assert case["files"] == [{"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                             for path in loaded.files]
    setup = was["setup"]
    assert (setup["name"], setup["region"]) == ("default", record["release_settings"]["region"])
    assert setup["models"]["model_id"] == record["release_settings"]["model_id"]
    assert setup["limits"]["max_cost_usd"] == 0.75 and setup["limits"]["max_model_calls"] == 60
    assert setup["cost_experiments"] == record["cost_experiments"]
    assert len(was["commit"]) == 40 and "git_error" not in was
    assert was["started_at_utc"] and NAME not in json.dumps(record)

    # A run that fails is still opened, and the exit code says that it failed.
    monkeypatch.setattr(agents, "analyse", forbidden)
    assert main(["run", NAME, "--paid"], scores, tmp_path / "failed") == 1
    assert "Status: failed" in capsys.readouterr().out


def test_limits_and_a_private_trace_hold_against_the_environment(tmp_path, stand_ins, monkeypatch, capsys):
    for name, value in {
        "MAX_COST_USD": "1000", "RUN_SECONDS": "1", "MAX_MODEL_CALLS": "1", "MAX_OUTPUT_TOKENS": "1",
        "MAX_ANALYSES": "99", "MAX_CHARTS": "99", "MAX_FILE_BYTES": "1", "MAX_UPLOAD_BYTES": "1",
        "MAX_PROMPT_CHARS": "1", "MAX_SOURCE_ROWS": "1", "MAX_SOURCE_COLUMNS": "1", "MAX_PROFILE_CHARS": "1",
        "RETENTION_SECONDS": "1", "WORKSPACE_BYTES": "1", "PROD": "true", "RUNS_ROOT": str(tmp_path / "app"),
        "COST_EXPERIMENTS": "", "LANGFUSE_PUBLIC": "true", "LANGFUSE_ENABLED": "true",
    }.items():
        monkeypatch.setenv(f"MODELLM_{name}", value)
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"):
        monkeypatch.setenv(name, "stand-in")

    class Langfuse:
        """Stands in for the client, so the app's own set-up runs and nothing is sent."""
        def __init__(self, **kwargs):
            pass

        set_current_trace_as_public = forbidden

        def get_trace_url(self, **kwargs):
            return None

    monkeypatch.setattr(langfuse, "Langfuse", Langfuse)

    runs = tmp_path / "runs"
    assert main(["run", NAME, "--paid", "--max-cost", "0.4"], tmp_path / "scores", runs) == 0
    assert "Trace: private" in capsys.readouterr().out

    reached = stand_ins["settings"]
    assert (reached.max_cost_usd, reached.run_seconds, reached.max_model_calls, reached.max_output_tokens,
            reached.max_analyses, reached.max_charts) == (0.4, 1800, 60, 16384, 4, 5)
    assert (reached.max_file_bytes, reached.max_upload_bytes, reached.max_prompt_chars, reached.max_source_rows,
            reached.max_source_columns, reached.max_profile_chars) == (20971520, 62914560, 12000, 20000, 30, 200000)
    assert (reached.prod, reached.runs_root) == (False, str(runs.resolve()))
    assert stand_ins["experiments"] == frozenset(COST_EXPERIMENT_STAGES)
    assert isinstance(telemetry._langfuse_client, Langfuse) and telemetry._langfuse_public is False


def test_neither_clean_up_deletes_the_others_runs(tmp_path, stand_ins, monkeypatch, capsys):
    app, runs, scores = tmp_path / "app", tmp_path / "runs", tmp_path / "scores"
    monkeypatch.setenv("MODELLM_RUNS_ROOT", str(app))
    monkeypatch.setenv("MODELLM_RETENTION_SECONDS", "1")
    old = time.time() - 400 * 86400

    def old_run(root):
        workspace = RunWorkspace.create(root)
        marker = workspace.run_dir / "workspace.json"
        marker.write_text(json.dumps({**json.loads(marker.read_text()), "created_at": old}))
        workspace.result_path.write_text("{}")
        os.utime(workspace.result_path, (old, old))
        return workspace.run_dir

    app_run, evaluation_run = old_run(app), old_run(runs)
    scores.mkdir()
    old_score = scores / f"{evaluation_run.name}.json"
    old_score.write_text("[]")
    os.utime(old_score, (old, old))

    assert main(["run", NAME, "--paid"], scores, runs) == 0
    assert app_run.is_dir() and evaluation_run.is_dir() and old_score.is_file()

    # The app's own clean-up removes its old run and leaves the evaluation's.
    [new_run] = [path.parent for path in runs.glob("2*/result.json") if path.parent != evaluation_run]
    cleaned = cleanup_run_workspaces(app, active=set(), settings=ReleaseSettings())
    assert cleaned["removed_workspaces"] == 1 and not app_run.exists()
    assert evaluation_run.is_dir() and new_run.is_dir()


def test_the_patch_applied_to_the_commit_gives_the_code_that_ran(tmp_path, capsys):
    repo, clean, folder = tmp_path / "repo", tmp_path / "clean", tmp_path / "run"

    def git(*args, cwd=repo):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                              check=True, capture_output=True).stdout

    def files(root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
                if p.is_file() and ".git" not in p.parts}

    (repo / "src").mkdir(parents=True)
    folder.mkdir()
    git("init", "-q")
    (repo / ".gitignore").write_text("*.log\nruns/\n")
    (repo / "src" / "changed.py").write_text("before\n")
    (repo / "src" / "deleted.py").write_text("gone\n")
    git("add", ".")
    git("commit", "-qm", "first")
    assert running.code_state(folder, repo)["patch"] is None and not list(folder.iterdir())

    (repo / "src" / "changed.py").write_text("after\n")
    (repo / "src" / "deleted.py").unlink()
    (repo / "src" / "new [1].bin").write_bytes(b"\0\xff")
    (repo / "src" / "ignored.log").write_text("not code")
    (repo / "evaluation" / "runs").mkdir(parents=True)
    (repo / "evaluation" / "new_check.py").write_text("a new evaluator\n")
    (repo / "evaluation" / "runs" / "result.json").write_text("not code")
    index = (repo / ".git" / "index").read_bytes()
    state = running.code_state(folder, repo)
    assert (repo / ".git" / "index").read_bytes() == index
    assert (state["patch"], state["untracked"]) == ("code.patch", ["evaluation/new_check.py", "src/new [1].bin"])

    git("clone", "-q", str(repo), str(clean), cwd=tmp_path)
    git("checkout", "-q", state["commit"], cwd=clean)
    git("apply", str(folder / "code.patch"), cwd=clean)
    ignored = {"src/ignored.log", "evaluation/runs/result.json"}
    assert files(clean) == {name: content for name, content in files(repo).items() if name not in ignored}

    # A Git failure is recorded and printed, and doesn't raise.
    state = running.code_state(folder, tmp_path / "absent")
    assert state["commit"] is None and state["git_error"] in capsys.readouterr().out


def test_the_page_is_saved_for_a_finished_and_a_failed_run_and_its_failure_harms_nothing(tmp_path, stand_ins,
                                                                                          monkeypatch, capsys):
    def run_one(folder: str) -> tuple[int, str, Path, dict]:
        runs = tmp_path / folder
        code = main(["run", NAME, "--paid"], tmp_path / "scores", runs)
        record = only_run(runs)
        return code, capsys.readouterr().out, runs / record["run_id"], record

    code, text, run_dir, record = run_one("finished")
    page = run_dir / "page.html"
    assert code == 0 and f"Page:   {page}" in text and "page of this run" not in text
    assert page.read_text(encoding="utf-8").rstrip().endswith("</html>")

    def broken(state):
        raise RuntimeError("no room\nleft")

    with monkeypatch.context() as patch:
        patch.setattr(running, "single_file", broken)
        code, text, run_dir, record = run_one("unsaved")
    assert code == 0 and record["status"] == "complete" and read_scores(record["run_id"], tmp_path / "scores")
    assert "The page of this run wasn't saved. RuntimeError: no room left\n" in text
    assert not (run_dir / "page.html").exists() and "Page:" not in text

    monkeypatch.setattr(agents, "analyse", forbidden)
    code, text, run_dir, record = run_one("failed")
    assert code == 1 and record["status"] == "failed"
    assert (run_dir / "page.html").is_file() and f"Page:   {run_dir / 'page.html'}" in text


def test_the_dry_run_shows_the_experiment_name_and_refuses_one_langfuse_would_not_keep(tmp_path, monkeypatch,
                                                                                       capsys):
    monkeypatch.setattr(running, "run_as_experiment", forbidden)
    monkeypatch.setattr(running, "configure_langfuse", forbidden)
    monkeypatch.setattr(langfuse, "Langfuse", forbidden)
    runs, scores = tmp_path / "runs", tmp_path / "scores"

    assert main(["run", NAME], scores, runs) == 0
    assert f"Experiment: {NAME} <new run ID>\n" in capsys.readouterr().out
    assert main(["run", NAME, "--experiment", "first series"], scores, runs) == 0
    text = capsys.readouterr().out
    assert "Experiment: first series\n" in text and f"run {NAME} --paid --experiment 'first series'\n" in text
    for refused in ("", " ", "x" * 201):
        assert main(["run", NAME, "--paid", "--experiment", refused], scores, runs) == 1
        assert "1 to 200 characters" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
