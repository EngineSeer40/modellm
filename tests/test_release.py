"""Release boundaries use real files/SQL/processes, and local SDK stubs only."""

import asyncio
import json
import re
import subprocess
import sys
import time
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError, EventStreamError
from strands import Agent
from strands.types.exceptions import ModelThrottledException

from src.config import DEFAULT_MODEL, ReleaseSettings, use_settings
from src.core.contracts import DbtFile, DimensionalPlan, PlottingPlan
from src.database import connect
from src.dbt import run_dbt, write_project
from src.execution import RunBudget, RunManager
from src.sql_policy import validate_dbt_files
from src.storage import cleanup_run_workspaces
from src.workspace import RunWorkspace, atomic_json, validate_submission
from local_model import LocalModel

UPLOADS = [("accounts.csv", b"id\n1\n"), ("events.csv", b"id\n1\n")]


def settings(tmp_path, **kwargs):
    return replace(ReleaseSettings(), runs_root=str(tmp_path / "runs"), **kwargs)


def implementation(sql="SELECT * FROM {{ source('raw', 'accounts') }}", schema=None):
    return DimensionalPlan(explanation="fixture", files=[
        DbtFile(path="dim_account.sql", content=sql),
        DbtFile(path="schema.yml", content=schema or "version: 2\nmodels:\n  - name: dim_account\n    columns:\n      - name: id\n        data_tests: [unique, not_null]\n"),
    ])


def test_prod_settings_are_strict_serializable_and_independent(monkeypatch):
    monkeypatch.setenv("MODELLM_PROD", "true")
    monkeypatch.setenv("MODELLM_LIVE_ACCESS_CODE", "secret-value")
    monkeypatch.setenv("MODELLM_COST_EXPERIMENTS", "conceptual_cache")
    prod = ReleaseSettings.from_env()
    assert prod.prod and not prod.live_enabled and prod.max_model_calls == 60
    assert "secret-value" not in json.dumps(prod.snapshot())
    monkeypatch.setenv("MODELLM_PROD", "false")
    local = ReleaseSettings.from_env()
    assert local.live_enabled and local.max_model_calls is None and local.max_file_bytes is None
    monkeypatch.setenv("MODELLM_MAX_MODEL_CALLS", "2")
    assert ReleaseSettings.from_env().max_model_calls == 2
    monkeypatch.setenv("MODELLM_PROD", "1")
    with pytest.raises(ValueError, match="true or false"):
        ReleaseSettings.from_env()


@pytest.mark.parametrize("uploads", [
    [("../accounts.csv", b"1"), UPLOADS[1]],
    [("a\\accounts.csv", b"1"), UPLOADS[1]],
    [("Account-A.csv", b"1"), ("account_a.json", b"2")],
    [(".csv", b"1"), UPLOADS[1]],
])
def test_upload_names_rejected_before_writes(tmp_path, uploads):
    with pytest.raises(ValueError):
        validate_submission(uploads, "request", settings(tmp_path))
    assert not (tmp_path / "runs").exists()


def test_workspace_ownership_expiry_and_active_size_budget(tmp_path):
    config = settings(tmp_path, workspace_bytes=100000, retention_seconds=1)
    first = RunWorkspace.create(Path(config.runs_root), "a")
    second = RunWorkspace.create(Path(config.runs_root), "b")
    paths = first.persist(UPLOADS, config)
    second.persist(UPLOADS, config)
    assert paths[0] != second.input_dir / paths[0].name
    # Links cannot turn owned cleanup into deletion of an unrelated directory.
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (first.run_dir / "link").symlink_to(outside, target_is_directory=True)
    result = cleanup_run_workspaces(first.root, active={second.run_id}, settings=config, now=time.time()+5)
    assert result["removed_workspaces"] == 1
    assert second.run_dir.exists() and (outside / "keep").exists()


@pytest.mark.parametrize("sql", [
    "{{ config(pre_hook='select 1') }} SELECT * FROM {{ source('raw','accounts') }}",
    "{% set x = env_var('AWS_SECRET_ACCESS_KEY') %} SELECT * FROM {{ source('raw','accounts') }}",
    "SELECT '{{ cycler.__init__.__globals__ }}' FROM {{ source('raw','accounts') }}",
    "SELECT * FROM {{ source('other','accounts') }}",
    "SELECT * FROM {{ ref('unknown') }}",
    "SELECT * FROM {{ source('raw','accounts') }}; COPY raw.accounts TO '/tmp/leak.csv'",
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM raw.other",
    "SELECT * INTO stolen FROM {{ source('raw','accounts') }}",
])
def test_generated_sql_rejected_before_dbt(tmp_path, sql):
    project = tmp_path / "dbt"
    with pytest.raises(ValueError):
        write_project(project, tmp_path / "models.duckdb", ["accounts"], implementation(sql))
    assert not project.exists()


@pytest.mark.parametrize("extra", [
    "    config: {pre_hook: 'select 1'}\n", "    tests: [custom_test]\n",
    "    description: \"{{ env_var('HOME') }}\"\n", "    meta: {plugin: anything}\n",
])
def test_generated_yaml_rejects_execution_extensions(extra):
    schema = "version: 2\nmodels:\n  - name: dim_account\n" + extra
    with pytest.raises(ValueError):
        validate_dbt_files(implementation(schema=schema), ["accounts"])


def test_restricted_dbt_build_and_environment(tmp_path, monkeypatch):
    database = tmp_path / "models.duckdb"
    with connect(database, ingest=True) as con:
        con.execute("CREATE SCHEMA raw")
        con.execute("CREATE TABLE raw.accounts AS SELECT 1 AS id")
    project = tmp_path / "dbt"
    write_project(project, database, ["accounts"], implementation())
    real_run = subprocess.run
    def inspect_env(*args, **kwargs):
        env = kwargs["env"]
        assert not any(key.startswith("AWS_") for key in env)
        assert "MODELLM_LIVE_ACCESS_CODE" not in env
        assert not any(key.startswith("LANGFUSE_") for key in env)
        return real_run(*args, **kwargs)
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/sensitive")
    monkeypatch.setenv("MODELLM_LIVE_ACCESS_CODE", "private")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-private")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-private")
    monkeypatch.setattr(subprocess, "run", inspect_env)
    result = run_dbt(project, "build")
    assert result["ok"], result["output"]
    with connect(database, read_only=True) as con:
        assert con.execute("SELECT * FROM main.dim_account").fetchall() == [(1,)]
        with pytest.raises(Exception, match="(disabled|Cannot change)"):
            con.execute("SET enable_external_access=true")
        with pytest.raises(Exception):
            con.execute("SELECT * FROM read_csv('/etc/passwd')")
    with pytest.raises(ValueError):
        run_dbt(project, "run-operation")


# Runs a dbt script with time.time() going back an hour, in that process only, once macros are parsed.
STEPPED_CLOCK = """
import runpy, sys, time
from dbt.parser.manifest import ManifestLoader
real_time, parse, behind = time.time, ManifestLoader.load_and_parse_macros, [0]
def parse_then_step_back(*args):
    result, behind[0] = parse(*args), 3600
    return result
ManifestLoader.load_and_parse_macros = parse_then_step_back
time.time = lambda: real_time() - behind[0]
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_dbt_build_survives_a_clock_that_steps_back(tmp_path, monkeypatch):
    database = tmp_path / "models.duckdb"
    with connect(database, ingest=True) as con:
        con.execute("CREATE SCHEMA raw")
        con.execute("CREATE TABLE raw.accounts AS SELECT 1 AS id")
    project = tmp_path / "dbt"
    write_project(project, database, ["accounts"], implementation())
    clock = tmp_path / "stepped_clock.py"
    clock.write_text(STEPPED_CLOCK)
    real_run = subprocess.run
    script = None

    def with_stepped_clock(args, **kwargs):
        python, isolated, launcher, *rest = args
        assert Path(launcher).name == "dbt_launcher.py"
        return real_run([python, isolated, str(clock), script or launcher, *rest], **kwargs)

    monkeypatch.setattr(subprocess, "run", with_stepped_clock)
    result = run_dbt(project, "build")
    assert result["ok"], result["output"]
    # Without the launcher the same step must still break dbt, or the check above proves nothing.
    script = str(Path(sys.executable).parent / "dbt")
    result = run_dbt(project, "build")
    assert not result["ok"] and "unable to infer all dependencies" in result["output"], result["output"]


def test_sdk_internal_cycles_share_one_budget():
    # An invalid structured tool response normally causes another SDK model call.
    model = LocalModel([("PlottingPlan", {"function":"bar", "columns":{}, "options":{"template":"missing"}}),
                        ("PlottingPlan", {"function":"bar", "columns":{}, "options":{}})])
    budget = RunBudget(ReleaseSettings(max_model_calls=1))
    agent = Agent(model=model, callback_handler=None, hooks=[budget.hooks(DEFAULT_MODEL, "ap-southeast-2")])
    async def consume():
        async for _ in agent.stream_async("plot", structured_output_model=PlottingPlan):
            pass
    with pytest.raises(Exception, match="Internal model calls"):
        asyncio.run(consume())
    assert len(model.requests) == 1 and budget.calls == 1
    assert budget.cost > 0 and not budget.usage_unknown


class FailingModel(LocalModel):
    """Fails the first call as the provider would, then answers."""

    def __init__(self, error, *, started=False):
        super().__init__([("PlottingPlan", {"function":"bar", "columns":{}, "options":{}})])
        self.error, self.started = error, started
        self.attempts = 0

    async def stream(self, *args, **kwargs):
        self.attempts += 1
        if self.attempts == 1:
            if self.started:
                yield {"messageStart": {"role": "assistant"}}
            raise self.error
        async for event in super().stream(*args, **kwargs):
            yield event


def throttled(cause_type):
    error = ModelThrottledException("Too many requests")
    error.__cause__ = cause_type({"Error": {"Code": "ThrottlingException", "Message": "Too many requests"}},
                                 "ConverseStream")
    return error


def run_with_budget(model, monkeypatch):
    async def no_wait(delay):
        pass
    monkeypatch.setattr("strands.event_loop._retry.asyncio", SimpleNamespace(sleep=no_wait))
    budget = RunBudget(ReleaseSettings(max_cost_usd=3))
    agent = Agent(model=model, callback_handler=None, hooks=[budget.hooks(DEFAULT_MODEL, "ap-southeast-2")])
    async def consume():
        async for _ in agent.stream_async("plot", structured_output_model=PlottingPlan):
            pass
    return budget, lambda: asyncio.run(consume())


def test_refused_call_is_retried_with_usage_still_known(monkeypatch, caplog):
    model = FailingModel(throttled(ClientError))
    budget, run = run_with_budget(model, monkeypatch)
    run()
    assert model.attempts == 2 and budget.calls == 2
    assert budget.cost > 0 and not budget.usage_unknown
    assert "refused before it started: yes" in caplog.text


def test_call_cut_off_part_way_stops_the_run(monkeypatch, caplog):
    model = FailingModel(throttled(EventStreamError), started=True)
    budget, run = run_with_budget(model, monkeypatch)
    with pytest.raises(Exception, match="usage or pricing"):
        run()
    assert model.attempts == 1 and budget.calls == 1 and budget.usage_unknown
    assert "refused before it started: not confirmed" in caplog.text


def test_connection_error_still_marks_usage_unknown(monkeypatch):
    model = FailingModel(ConnectionError("connection reset"))
    budget, run = run_with_budget(model, monkeypatch)
    with pytest.raises(Exception, match="connection reset"):
        run()
    assert model.attempts == 1 and budget.calls == 1 and budget.usage_unknown


def test_missing_usage_and_cache_pricing_cannot_count_as_free():
    budget = RunBudget(ReleaseSettings(max_cost_usd=3))
    budget.before_model()
    budget.record_response({}, DEFAULT_MODEL, "ap-southeast-2")
    with pytest.raises(RuntimeError, match="usage or pricing"):
        budget.before_model()
    priced = RunBudget(ReleaseSettings(max_cost_usd=.000001))
    priced.record_response({"metadata":{"usage":{"inputTokens":10,"outputTokens":10,"cacheReadInputTokens":100,"cacheWriteInputTokens":50}}}, DEFAULT_MODEL, "ap-southeast-2")
    assert priced.cost == pytest.approx(((10+10+62.5)*3.3+10*16.5)/1e6)
    with pytest.raises(RuntimeError, match="cost budget"):
        priced.before_model()


def test_plotting_unknown_usage_exception_preserves_known_cost_call_and_time_limits():
    budget = RunBudget(ReleaseSettings(max_cost_usd=2, max_model_calls=1, run_seconds=10))
    budget.usage_unknown = True
    budget.before_model(allow_unknown_usage=True)
    with pytest.raises(RuntimeError, match='Internal model calls'):
        budget.before_model(allow_unknown_usage=True)
    budget.calls = 0
    budget.cost = 2
    with pytest.raises(RuntimeError, match='cost budget'):
        budget.before_model(allow_unknown_usage=True)
    budget.cost = 0
    budget.started -= 20
    with pytest.raises(RuntimeError, match='deadline'):
        budget.before_model(allow_unknown_usage=True)


def test_worker_deadline_kills_descendants_releases_slot_and_preserves_usage(tmp_path, monkeypatch):
    import src.execution as execution
    real_popen = subprocess.Popen
    pid_file = tmp_path / "descendant.pid"
    script = ("import subprocess,sys,time; "
              "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
              f"open({str(pid_file)!r},'w').write(str(p.pid)); time.sleep(60)")
    def hanging_worker(args, **kwargs):
        assert "MODELLM_LIVE_ACCESS_CODE" not in kwargs["env"]
        assert kwargs["stderr"] is None
        return real_popen([sys.executable, "-c", script], **kwargs)
    monkeypatch.setattr(execution.subprocess, "Popen", hanging_worker)
    monkeypatch.setenv("MODELLM_LIVE_ACCESS_CODE", "private")
    manager = RunManager(settings(tmp_path, run_seconds=1, daily_runs=1))
    try:
        job = manager.submit(UPLOADS, "request", "owner")
        atomic_json(job["workspace"].result_path, {
            "status": "running", "events": [
                {"stage":"analytical finding", "kind":"model_call", "detail": {
                    "status":"started", "call_id":"accepted", "model_id":DEFAULT_MODEL, "region":"ap-southeast-2"}},
                {"stage":"analytical finding", "kind":"model_message", "detail": {
                    "call_id":"accepted", "message":{"metadata":{"usage":{"inputTokens":10,"outputTokens":10}}}}},
                {"stage":"analytical finding", "kind":"model_call", "detail": {
                    "status":"completed", "call_id":"accepted"}},
            ]})
        with pytest.raises(ValueError, match="Another analysis"):
            manager.submit(UPLOADS, "request", "other")
        state = job["future"].result(timeout=10)
        assert state["status"] == "failed" and "deadline" in state["error"]
        assert manager.active is None and not job["workspace"].input_dir.exists()
        assert state["usage"]["total"]["total_tokens"] == 20
        assert state["usage"]["total"]["estimated_cost_usd"] > 0
        assert state["usage"]["total"]["usage_status"] == "partial"
        pid = int(pid_file.read_text())
        stat = Path(f"/proc/{pid}/stat")
        assert not stat.exists() or stat.read_text().split()[2] == "Z"
        with pytest.raises(ValueError, match="Daily live runs"):
            manager.submit(UPLOADS, "request", "other")
    finally:
        manager.shutdown()
    restarted = RunManager(manager.settings)
    try:
        with pytest.raises(ValueError, match="Daily live runs"):
            restarted.submit(UPLOADS, "request", "other")
    finally:
        restarted.shutdown()


def test_ingest_rejects_source_shape_before_profiling(tmp_path):
    from src.data import load_raw
    files = [tmp_path / "accounts.csv", tmp_path / "events.csv"]
    for path in files:
        path.write_text("id,value\n1,10\n2,20\n3,30\n")
    with use_settings(settings(tmp_path, max_source_rows=1)):
        with pytest.raises(ValueError, match=r"Rows in accounts.csv exceeds the configured limit \(1\)"):
            load_raw(tmp_path / "limited.duckdb", files)
    with connect(tmp_path / "limited.duckdb", read_only=True) as con:
        assert con.execute("SELECT count(*) FROM raw.accounts").fetchone()[0] == 2


@pytest.mark.parametrize("prod", ["true", "false"])
@pytest.mark.parametrize("live_enabled", ["true", "false"])
def test_live_access_is_public_when_enabled(tmp_path, monkeypatch, prod, live_enabled):
    from streamlit.testing.v1 import AppTest
    from src.ui.app import run_manager
    monkeypatch.setenv("MODELLM_PROD", prod)
    monkeypatch.setenv("MODELLM_RUNS_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("MODELLM_LIVE_ENABLED", live_enabled)
    monkeypatch.delenv("MODELLM_LIVE_ACCESS_CODE", raising=False)
    run_manager.clear()
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run(timeout=15)
    try:
        assert not app.exception
        assert not app.tabs
        assert [e.proto.component_name for e in app.get("bidi_component")] == ["factflow_top", "factflow_run"]
        assert bool(app.get("file_uploader")) == (live_enabled == "true")
        assert "result" not in app.session_state
        assert not any("example" in button.label.lower() for button in app.button)
        assert not app.text_input
        if live_enabled == "false":
            assert any("Live runs are currently disabled" in info.value for info in app.info)
    finally:
        run_manager().shutdown()
        run_manager.clear()


@pytest.fixture
def form(tmp_path, monkeypatch):
    """The app with a stand-in for what only a browser can do: choosing files in the uploader, and the × in the
    "Your data" card. Both run the app's real callbacks. Submissions are captured; no model runs."""
    import streamlit as st
    from streamlit.testing.v1 import AppTest
    import src.ui.app as ui

    monkeypatch.setenv("MODELLM_PROD", "false")
    monkeypatch.setenv("MODELLM_LIVE_ENABLED", "true")
    monkeypatch.setenv("MODELLM_RUNS_ROOT", str(tmp_path / "runs"))
    picked, removed, submissions = [], [], []

    def uploader(label, *, key, on_change, args, **kwargs):
        assert kwargs["accept_multiple_files"]
        if picked:
            st.session_state[key] = picked.pop(0)
            on_change(*args)

    real_mount = ui.mount

    def mount(name, data, on_remove):
        real_mount(name, data, on_remove)
        if name == "run" and removed:
            with monkeypatch.context() as patch:
                patch.setattr(ui.st, "session_state", _State(st.session_state, ff_run=removed.pop(0)))
                on_remove()

    def submit(self, uploads, request, owner):
        submissions.append((uploads, request))
        raise ValueError("Submission captured without running a model")

    monkeypatch.setattr(ui.st, "file_uploader", uploader)
    monkeypatch.setattr(ui, "mount", mount)
    monkeypatch.setattr(RunManager, "submit", submit)
    ui.run_manager.clear()
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run(timeout=15)

    def choose(*files):
        batch = []
        for name, data in files:
            file = BytesIO(data)
            file.name = name
            batch.append(file)
        picked.append(batch)
        app.run(timeout=15)
        notices = _notices(app)  # a refusal is said once, on this run
        app.run(timeout=15)  # a real callback runs before the script; this draws what it left
        return notices

    def press(label):
        next(b for b in app.button if b.label == label).click().run(timeout=15)
        assert not app.exception

    def remove(name):
        removed.append(SimpleNamespace(remove=name))
        app.run(timeout=15)
        app.run(timeout=15)  # the fragment asks for the whole page again
        assert not app.exception

    def start(question="My question"):
        app.text_area[0].set_value(question).run(timeout=15)
        press("Start Modelling")

    def listed():
        sent = json.loads(app.get("bidi_component")[1].proto.json)["html"]
        return re.findall(r'data-remove="([^"]+)"', sent)

    try:
        yield SimpleNamespace(app=app, choose=choose, press=press, remove=remove, start=start, listed=listed,
                              submissions=submissions)
    finally:
        ui.run_manager().shutdown()
        ui.run_manager.clear()


class _State:
    """Session state with a component's trigger value in it, which a test cannot set."""

    def __init__(self, real, **triggers):
        self.__dict__.update(real=real, triggers=triggers)

    def __getitem__(self, key):
        return self.triggers[key] if key in self.triggers else self.real[key]

    def __setitem__(self, key, value):
        self.real[key] = value

    def __getattr__(self, name):
        return getattr(self.real, name)


def _sample(demo, name):
    return (Path(__file__).resolve().parents[1] / "samples" / demo / name).read_bytes()


def _notices(app):
    return " ".join(e.proto.body for e in app.get("html") if 'role="alert"' in e.proto.body)


@pytest.mark.parametrize("demo", ["survey", "churn"])
def test_demo_inputs_fill_editable_draft_and_use_normal_submission(form, demo):
    from src.ui.app import DEMO_DATASETS

    filenames, question = DEMO_DATASETS[demo]
    other = "churn" if demo == "survey" else "survey"
    form.choose(("mine.csv", b"id\n1\n"))
    # Switching demos and clicking the same demo again each replace the whole list and the question.
    for selected in (other, demo, demo):
        form.press(f"Add {selected.title()} Demo")
        assert not form.submissions
        assert form.app.text_area[0].value == DEMO_DATASETS[selected][1].strip()
        assert form.listed() == list(DEMO_DATASETS[selected][0])
    assert form.app.text_area[0].value == question.strip()
    form.remove(filenames[-1])
    assert form.listed() == list(filenames[:-1])
    form.start("My edited question")
    uploads, request = form.submissions[0]
    assert request == "My edited question"
    assert uploads == [(name, _sample(demo, name)) for name in filenames[:-1]]


@pytest.mark.parametrize("demo", ["survey", "churn"])
def test_an_upload_replaces_a_chosen_demo(form, demo):
    form.press(f"Add {demo.title()} Demo")
    form.app.text_area[0].set_value("My edited demo question").run(timeout=15)
    notices = form.choose(("a.csv", b"1"), ("notes.txt", b"no"))
    assert "Not added: notes.txt" in notices
    assert form.listed() == ["a.csv"]
    assert form.app.text_area[0].value == ""
    assert "_demo" not in form.app.session_state
    assert not any(b.key.endswith("_chosen") for b in form.app.button if b.key)
    # With the demo gone, the next upload adds up and a typed question stays.
    form.app.text_area[0].set_value("My question").run(timeout=15)
    form.choose(("b.csv", b"2"))
    assert form.listed() == ["a.csv", "b.csv"]
    assert form.app.text_area[0].value == "My question"
    form.press("Start Modelling")
    assert form.submissions == [([("a.csv", b"1"), ("b.csv", b"2")], "My question")]


@pytest.mark.parametrize("demo", ["survey", "churn"])
def test_a_demo_can_be_chosen_again_after_an_upload(form, demo):
    from src.ui.app import DEMO_DATASETS

    filenames, question = DEMO_DATASETS[demo]
    form.press(f"Add {demo.title()} Demo")
    form.choose(("a.csv", b"1"))
    form.press(f"Add {demo.title()} Demo")
    assert form.listed() == list(filenames)
    assert form.app.text_area[0].value == question.strip()
    assert form.app.session_state["_demo"] == demo


def test_a_wholly_refused_upload_leaves_the_chosen_demo(form):
    from src.ui.app import DEMO_DATASETS

    filenames, _ = DEMO_DATASETS["churn"]
    form.press("Add Churn Demo")
    form.app.text_area[0].set_value("My edited demo question").run(timeout=15)
    assert "Not added: notes.txt" in form.choose(("notes.txt", b"no"))
    assert form.listed() == list(filenames)
    assert form.app.text_area[0].value == "My edited demo question"
    assert form.app.session_state["_demo"] == "churn"
    assert any(b.key == "insert_churn_demo_chosen" for b in form.app.button)


def test_uploads_add_up_replace_by_name_and_are_removed_one_at_a_time(form):
    form.choose(("a.csv", b"1"), ("b.csv", b"2"))
    form.app.text_area[0].set_value("Typed before uploading").run(timeout=15)
    form.choose(("c.json", b"3"))
    assert form.app.text_area[0].value == "Typed before uploading"
    form.choose(("a.csv", b"new"), ("notes.txt", b"no"))
    assert form.listed() == ["a.csv", "b.csv", "c.json"]
    form.remove("b.csv")
    assert form.listed() == ["a.csv", "c.json"]
    form.start()
    assert form.submissions == [([("a.csv", b"new"), ("c.json", b"3")], "My question")]


def test_a_refused_file_type_is_not_added(form):
    form.choose(("notes.txt", b"no"), ("a.csv", b"1"))
    assert form.listed() == ["a.csv"]


def test_form_refuses_with_a_message_and_keeps_files_and_question(form):
    form.start("")
    assert "Describe the business question" in _notices(form.app)
    form.choose(("a.csv", b"1"))
    form.start()
    assert "between 2 and 6" in _notices(form.app) and not form.submissions
    form.choose(("b.csv", b"2"))
    form.start()
    assert "Submission captured" in _notices(form.app)
    form.app.run(timeout=15)
    form.press("Start Modelling")
    assert form.submissions[0] == form.submissions[1] == ([("a.csv", b"1"), ("b.csv", b"2")], "My question")


def test_there_is_no_form_while_a_run_works_or_after_it(form):
    from concurrent.futures import Future
    form.press("Add Churn Demo")
    form.app.session_state["_run_job"] = {"workspace": SimpleNamespace(result_path=Path("/nonexistent")),
                                          "future": Future(), "current": {"status": "running", "events": []}}
    form.app.run(timeout=15)
    assert not form.app.button and not form.app.text_area
    del form.app.session_state["_run_job"]
    form.app.session_state["result"] = {"status": "failed", "run_id": "x", "request": "old", "events": [],
                                        "run_dir": "/nonexistent"}
    form.app.run(timeout=15)
    assert not form.app.exception and not form.app.button and not form.app.text_area


def test_nested_cte_alias_cannot_authorize_a_real_table():
    from src.sql_policy import validate_analysis_sql
    malicious = """WITH harmless AS (WITH private AS (SELECT * FROM main.fact_events)
                   SELECT * FROM private) SELECT * FROM private JOIN harmless ON true"""
    with pytest.raises(ValueError, match="unvalidated model"):
        validate_analysis_sql(malicious, ["fact_events"])
    valid = "WITH private AS (SELECT * FROM main.fact_events) SELECT * FROM private"
    assert validate_analysis_sql(valid, ["fact_events"]) == valid


def test_deployment_bootstrap_separates_github_trust_and_role_passing():
    import yaml
    root = Path(__file__).resolve().parents[1]
    template = yaml.load((root / "infra/deployment-roles.yaml").read_text(), Loader=yaml.BaseLoader)
    roles = template["Resources"]
    user = roles["CredentialsUser"]["Properties"]
    assert "LoginProfile" not in user and "Policies" not in user and "ManagedPolicyArns" not in user
    credentials_policy = roles["CredentialsPolicy"]["Properties"]
    assert credentials_policy["Users"] == ["CredentialsUser"]
    assert credentials_policy["PolicyDocument"]["Statement"] == [{
        "Effect": "Allow", "Action": "sts:AssumeRole", "Resource": ["BuildRole.Arn", "DeployRole.Arn"],
    }]
    assert not any(resource["Type"] in {"AWS::IAM::AccessKey", "AWS::IAM::OIDCProvider"} for resource in roles.values())
    for name in ("BuildRole", "DeployRole"):
        props = roles[name]["Properties"]
        trust = props["AssumeRolePolicyDocument"]["Statement"]
        assert trust == [{"Effect": "Allow", "Principal": {"AWS": "CredentialsUser.Arn"}, "Action": "sts:AssumeRole"}]
        statements = props["Policies"][0]["PolicyDocument"]["Statement"]
        for statement in statements:
            actions = statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]]
            assert all(action.startswith(("ecr:", "cloudformation:")) or action == "iam:PassRole" for action in actions)
            if "iam:PassRole" in actions:
                assert statement["Resource"] == "CloudFormationRole.Arn"
                assert statement["Condition"]["StringEquals"]["iam:PassedToService"] == "cloudformation.amazonaws.com"
    cfn = roles["CloudFormationRole"]["Properties"]
    assert cfn["AssumeRolePolicyDocument"]["Statement"] == [{
        "Effect": "Allow", "Principal": {"Service": "cloudformation.amazonaws.com"}, "Action": "sts:AssumeRole",
    }]
    assert not any("ManagedPolicyArns" in role["Properties"] for role in roles.values())
    workflow = yaml.load((root / ".github/workflows/deploy.yml").read_text(), Loader=yaml.BaseLoader)
    for job, environment, variable in (("build", "release-build", "AWS_BUILD_ROLE_ARN"),
                                       ("deploy", "production", "AWS_DEPLOY_ROLE_ARN")):
        config = workflow["jobs"][job]
        assert config["environment"] == environment
        assert "id-token" not in config["permissions"]
        auth = next(step["with"] for step in config["steps"]
                    if step.get("uses", "").startswith("aws-actions/configure-aws-credentials@"))
        assert auth["aws-access-key-id"] == "${{ secrets.AWS_ACCESS_KEY_ID }}"
        assert auth["aws-secret-access-key"] == "${{ secrets.AWS_SECRET_ACCESS_KEY }}"
        assert auth["role-to-assume"] == "${{ vars." + variable + " }}"
        assert auth["role-skip-session-tagging"] == "true"


@pytest.mark.parametrize("enabled, public, shown", [
    ("true", "true", True), ("true", "false", False), ("false", "true", False),
])
def test_the_upload_form_says_when_traces_are_public(form, monkeypatch, enabled, public, shown):
    monkeypatch.setenv("MODELLM_LANGFUSE_ENABLED", enabled)
    monkeypatch.setenv("MODELLM_LANGFUSE_PUBLIC", public)
    form.app.run(timeout=15)
    line = next(e.proto.body for e in form.app.get("html") if 'class="ff-limits"' in e.proto.body)
    notice = ('<p class="ff-limits">Samples of your data will be publicly readable in the run\'s trace. '
              "Don't upload anything private.</p>")
    assert (notice in line) == shown
