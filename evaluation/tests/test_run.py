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
from strands import tool
import pytest
import yaml

from evaluation import running, tracing
from evaluation.__main__ import main
from evaluation.case import load_case
from evaluation.scoring import read_scores
from evaluation.setup_file import load_setup, setup_record
from src import agents, telemetry, workflow
from src.config import ReleaseSettings, current_settings
from src.context_cost import COST_EXPERIMENT_STAGES, configured_cost_experiments
from src.core.contracts import (
    AnalysisDimension, AnalysisMeasure, AnalysisSpec, AnalyticalPlan, BusinessProcessPlan, ConceptualPlan, DbtFile,
    DimensionalPlan, DimensionPlan, FactDimensionLink, FactPlan, FieldDefinition, FieldRef, MatchPair, MatchStep,
    ModelOutput, OutputKeyPair, PlottingPlan, QueryDefinition, SourceMatchPath)
from src.database import connect
from src.execution import current_budget
from src.setup import Setup, current_setup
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
            setup, settings, emit = current_setup(), current_settings(), args[position]
            seen.update(settings=settings, setup=setup,
                        experiments=configured_cost_experiments(setup.cost_experiments))
            model = setup.model_id(stage, settings)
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
        running.run_case(NAME, paid=True, max_cost=100, runs=runs, scores=scores,
                         spending=tmp_path / "spending.json")
    assert list(tmp_path.iterdir()) == []


def test_the_flags_and_the_setup_must_agree_before_anything_is_spent(tmp_path, stand_ins, no_claude, capsys):
    setups = write_setups(tmp_path, default="{}\n", simulation="provider: claude_code\n")
    runs, spending = tmp_path / "runs", tmp_path / "spending.json"

    def ran(*more) -> tuple[int, str]:
        code = main(["run", NAME, *more], tmp_path / "scores", runs, setups=setups, spending=spending)
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    for refused, said in ((["--paid", "--simulated"], "--paid and --simulated can't both be given"),
                          (["--setup", "simulation", "--paid"], "give --simulated, not --paid")):
        code, text = ran(*refused)
        assert code == 1 and said in text

    # Without a flag, the file that names the provider only shows the plan, and it is --simulated that is suggested.
    code, text = ran("--setup", "simulation")
    assert code == 0 and "uses your Claude plan and no Bedrock money, add --simulated" in text
    assert f"run {NAME} --simulated --setup simulation\n" in text
    assert "--paid" not in text and "Spent so far" not in text and "USD" not in text
    assert not runs.exists() and not spending.exists() and not stand_ins


def test_a_simulated_run_is_not_in_the_running_total_and_open_says_it_is_simulated(
        tmp_path, stand_ins, no_claude, monkeypatch, capsys):
    monkeypatch.setattr(running, "check_writable", forbidden)
    monkeypatch.setattr(running, "counted", forbidden)
    spending = tmp_path / "spending.json"

    assert main(["run", NAME, "--simulated"], tmp_path / "scores", tmp_path / "runs", spending=spending) == 0

    text = capsys.readouterr().out
    record = only_run(tmp_path / "runs")
    assert record["setup"]["provider"] == stand_ins["setup"].provider == "claude_code"
    assert not spending.exists() and "Spent so far" not in text
    assert "Estimated cost: simulated, so no price" in text and "SIMULATED by Claude Code, not Bedrock" in text
    assert "USD" not in text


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
    assert setup["content"] == record["setup"] and setup["changes"] == record["setup_changes"] == {}
    assert setup["content"]["cost_experiments"] == record["cost_experiments"]
    assert "Setup: default (nothing differs from the default)\n" in text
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


PROMPT = "Plan the tables.\nKeep them few.\n"
ANALYST_MODEL = "au.anthropic.claude-sonnet-5"
TERSE = f"""
agents:
  modeller:
    prompt: modeller.txt
    retry_limit: 0
  analyst:
    model: {ANALYST_MODEL}
    remove_tools: [plot_guide]
    replace_tools:
      query_data: evaluation.tests.test_run:other_query_data
cost_experiments: [conceptual_cache]
gates:
  plan_check: record_only
  analysis_acceptance: no_retry
"""


def other_query_data(holder):
    @tool(name="query_data")
    def query_data(sql: str) -> dict:
        """Run one query."""
        return holder.query_data(sql, 1)

    return query_data


def write_setups(folder: Path, **files: str) -> Path:
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / f"{name}.yaml").write_text(text, encoding="utf-8")
    return folder


def test_a_setup_file_is_used_recorded_named_in_the_experiment_and_shown(tmp_path, stand_ins, monkeypatch, capsys):
    setups = write_setups(tmp_path / "setups", terse=TERSE)
    (setups / "modeller.txt").write_text(PROMPT, encoding="utf-8")
    plan, dbt, analysis, chart = proposals()
    plan.dimensions[0].source_datasets = ["absent"]
    analysis.analyses[0].query.sql = "SELECT missing FROM main.dim_team"
    agent = agents.conceptual

    def bad_plan(*args, **kwargs):
        agent(*args, **kwargs)
        return plan

    monkeypatch.setattr(agents, "conceptual", bad_plan)
    real_analyse = agents.analyse

    def bad_analysis(*args, **kwargs):
        real_analyse(*args, **kwargs)
        return analysis

    monkeypatch.setattr(agents, "analyse", bad_analysis)
    given = []
    monkeypatch.setattr(running, "run_as_experiment",
                        lambda start, *, metadata, **kwargs: (given.append(metadata), (start(), None))[1])
    runs, scores = tmp_path / "runs", tmp_path / "scores"

    assert main(["run", NAME, "--setup", "terse", "--paid"], scores, runs, setups=setups) == 1  # no_retry stops it.
    text = capsys.readouterr().out
    record = only_run(runs)
    was = json.loads((runs / record["run_id"] / "evaluation.json").read_text())["setup"]

    # The run got the setup, and the limits and the privacy are the run's own.
    assert stand_ins["setup"].analyst.model == ANALYST_MODEL
    assert stand_ins["experiments"] == frozenset({"conceptual_cache"})
    assert stand_ins["settings"].max_cost_usd == 0.75 and os.environ["MODELLM_LANGFUSE_PUBLIC"] == "false"
    [used] = [row for row in record["usage"]["agents"] if row["agent"] == "Analysis"]
    assert used["models"] == ANALYST_MODEL

    # evaluation.json: the name, the whole content, what differs, and the code of the replaced tool.
    reference = "evaluation.tests.test_run:other_query_data"
    code = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    assert (was["name"], was["tool_files"]) == ("terse", {reference: code})
    assert was["content"] == record["setup"] and was["changes"] == record["setup_changes"]
    assert was["content"]["agents"]["modeller"]["prompt"] == PROMPT
    assert was["region"] == record["release_settings"]["region"] and was["limits"]["max_cost_usd"] == 0.75

    # The metadata: one short value for each changed thing.
    [metadata] = given
    prompt = f"sha256 {hashlib.sha256(PROMPT.encode()).hexdigest()[:16]}, {len(PROMPT)} characters"
    off = ", ".join(sorted(set(COST_EXPERIMENT_STAGES) - {"conceptual_cache"}))
    changed = {
        "modeller.retry_limit": "0", "modeller.prompt": prompt, "analyst.model": ANALYST_MODEL,
        "analyst.remove_tools": "plot_guide",
        "analyst.replace_tools.query_data": f"file sha256 {code[:16]}, {reference}",
        "cost_experiments": f"off: {off}", "gates.plan_check": "record_only",
        "gates.analysis_acceptance": "no_retry"}
    assert {key: value for key, value in metadata.items() if "." in key or key == "cost_experiments"} == changed
    assert (metadata["setup"], metadata["setup_sha256"]) == ("terse", was["sha256"])
    assert all(len(value) <= tracing.MAX_VALUE for value in metadata.values())

    # The view: the setup, and each switched gate at the point it belongs to.
    assert main(["open", str(runs / record["run_id"])], scores) == 0
    text = capsys.readouterr().out
    words = " ".join(text.split())
    assert "Setup: terse (differs from the default)" in text
    assert all(f"{thing}: {value}" in words for thing, value in changed.items())
    plan_part, rest = text.split("\n2. plan", 1)[1].split("\n3. models", 1)
    results_part = rest.split("\n4. results", 1)[1].split("\n5. charts", 1)[0]
    assert "Gate plan_check (record_only) let through: Modeller's attempt 1." in " ".join(plan_part.split())
    assert ("Gate analysis_acceptance (no_retry) made final: Analyst's attempt 1. When on, it would have sent it "
            "back.") in " ".join(results_part.split())
    assert re.search(rf"Analyst .*{ANALYST_MODEL}\n", text.split("Cost and time")[1])


def test_the_fingerprint_is_of_the_setup_alone(tmp_path, monkeypatch):
    settings = ReleaseSettings()
    setups = write_setups(
        tmp_path / "setups", one="agents:\n  analyst: {turn_limit: 5, remove_tools: [plot_guide, query_data]}\n",
        two="agents:\n  analyst:\n    remove_tools: [query_data, plot_guide]\n    turn_limit: 5\n",
        other="agents:\n  analyst: {turn_limit: 6}\n")

    def fingerprint(name, **more):
        return setup_record(name, load_setup(name, setups), ReleaseSettings(**more))["sha256"]

    assert fingerprint("one") == fingerprint("two", max_cost_usd=0.1, region="us-east-1") != fingerprint("other")
    assert setup_record("default", load_setup("default"), settings)["changes"] == {} == load_setup("default").gates
    assert load_setup("default") == Setup()

    # It changes with the code of a replaced tool.
    module = tmp_path / "their_tools.py"
    code = Path(__file__).read_text().split("def other_query_data", 1)[1].split("\n\ndef write_setups")[0]
    module.write_text(f"from strands import tool\n\ndef other_query_data{code}")
    monkeypatch.syspath_prepend(str(tmp_path))
    write_setups(setups, tooled="agents: {analyst: {replace_tools: {query_data: 'their_tools:other_query_data'}}}\n")
    before = fingerprint("tooled")
    module.write_text(module.read_text() + "\n# Changed.\n")
    assert fingerprint("tooled") != before


@pytest.mark.parametrize(("text", "expected"), [
    ("gates:\n  plan_check: on\n  plan_check: no_retry\n", "'plan_check' is given twice"),
    ("agents: {analyst: {prompt: absent}}\n", "no file beside the setup: absent"),
    ("agents: {analyst: {prompt: ../secret.txt}}\n", "no file beside the setup"),
    ("agents: {analyst: {model: au.anthropic.claude-sonnet-5}}\n", "can't be called from us-east-1")])
def test_a_setup_that_cannot_run_is_refused_before_anything(tmp_path, monkeypatch, capsys, text, expected):
    monkeypatch.setattr(running, "run", forbidden)
    monkeypatch.setattr(running, "configure_langfuse", forbidden)
    monkeypatch.setattr(langfuse, "Langfuse", forbidden)
    if "us-east-1" in expected:
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        monkeypatch.setenv("MODELLM_BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-5")
        monkeypatch.setenv("MODELLM_PLOTTING_MODEL_ID", "us.anthropic.claude-sonnet-5")
    setups = write_setups(tmp_path / "setups", **({} if text is None else {"bad": text}))
    (tmp_path / "secret.txt").write_text("not beside the setup")
    before = sorted(tmp_path.rglob("*"))

    for paid_or_not in ([], ["--paid"]):
        assert main(["run", NAME, "--setup", "bad", *paid_or_not], tmp_path / "scores", tmp_path / "runs",
                    setups=setups) == 1
        out = capsys.readouterr()
        assert expected in out.err and out.out == ""
    assert sorted(tmp_path.rglob("*")) == before


def test_the_dry_run_shows_the_setup_and_each_agents_model(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(running, "run", forbidden)
    monkeypatch.setattr(running, "configure_langfuse", forbidden)
    setups = write_setups(tmp_path / "setups", other=f"agents: {{dbt_engineer: {{model: {ANALYST_MODEL}}}}}\n")

    assert main(["run", NAME, "--setup", "other"], tmp_path / "scores", tmp_path / "runs", setups=setups) == 0
    text = capsys.readouterr().out
    default = ReleaseSettings().model_id
    assert f"Setup: other (differs from the default)\n  dbt_engineer.model: {ANALYST_MODEL}\n" in text
    assert f"Modeller: {default}\n  dbt engineer: {ANALYST_MODEL}\n  Analyst: {default}\n  Plotter: " in text
    assert f"  uv run --frozen --env-file .env python -m evaluation run {NAME} --paid --setup other\n" in text
    assert not (tmp_path / "runs").exists()


def test_a_run_made_before_setups_still_opens_scores_and_sends(tmp_path, stand_ins, capsys):
    runs, scores = tmp_path / "runs", tmp_path / "scores"
    assert main(["run", NAME, "--paid"], scores, runs) == 0
    record = only_run(runs)
    folder = runs / record["run_id"]
    for name in ("setup", "setup_changes"):
        del record[name]
    (folder / "result.json").write_text(json.dumps(record))
    was = json.loads((folder / "evaluation.json").read_text())
    was["setup"] = {"name": "default", "models": was["setup"]["models"], "cost_experiments": []}
    (folder / "evaluation.json").write_text(json.dumps(was))
    capsys.readouterr()

    assert main(["score", str(folder)], scores) == 0
    assert "Langfuse is off" in capsys.readouterr().out
    assert main(["open", str(folder)], scores) == 0
    text = capsys.readouterr().out
    assert "Setup:" not in text and "can't be shown" not in text and f"Case: {NAME}" in text
