"""Running part of the chain from an earlier run. The real agent code runs; only the Bedrock model and dbt are
stand-ins. No model is ever called."""

import hashlib
import json
import shutil
import sys
from types import ModuleType, SimpleNamespace

import boto3
import pytest
import strands.models

from evaluation import part_run, running, scoring, show
from evaluation.__main__ import main
from evaluation.scoring import read_scores
from evaluation.tests.test_run import NAME, build_tables, proposals
from tests.local_model import LocalModel
from src import telemetry, workflow
from src.database import connect
from src.setup import Setup

OUTPUTS = ("ConceptualPlan", "DimensionalPlan", "AnalyticalPlan", "AcceptedResultPlottingPlan")
# Each agent alone: from, to, the structured output it is asked for.
ALONE = [("intake", "plan", OUTPUTS[0]), ("plan", "models", OUTPUTS[1]), ("models", "results", OUTPUTS[2]),
         ("results", "page", OUTPUTS[3])]


def forbidden(*args, **kwargs):
    raise AssertionError("This must not be called")


def stand_in_bedrock(patch) -> list[dict]:
    """The Bedrock model answers each agent with a fixed proposal. Returns what each call was sent."""
    answers = dict(zip(OUTPUTS, (proposal.model_dump(mode="json") for proposal in proposals())))
    sent = []

    class Scripted(LocalModel):
        def __init__(self, **config):
            super().__init__()
            self.client = SimpleNamespace(meta=SimpleNamespace(region_name=config["region_name"]))

        async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
            name = next(spec["name"] for spec in tool_specs if spec["name"] in OUTPUTS)
            sent.append({"name": name, "messages": json.loads(json.dumps(messages)), "system": system_prompt,
                         "tools": json.loads(json.dumps(tool_specs))})
            self.submissions = iter([(name, answers[name])])
            async for event in LocalModel.stream(self, messages, tool_specs, system_prompt):
                yield event

    patch.setattr(strands.models, "BedrockModel", Scripted)
    return sent


def offline(patch):
    patch.setattr(boto3.session.Session, "client", forbidden)
    patch.setattr(telemetry, "_langfuse_client", None)
    patch.setattr(telemetry, "_langfuse_public", False)
    patch.setenv("MODELLM_LANGFUSE_ENABLED", "false")
    patch.setenv("MODELLM_LANGFUSE_PUBLIC", "true")
    patch.setenv("MODELLM_COST_EXPERIMENTS", "")
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "MODELLM_BEDROCK_MODEL_ID", "MODELLM_PLOTTING_MODEL_ID"):
        patch.delenv(name, raising=False)
    patch.setattr(workflow, "run_dbt", build_tables)


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    """One whole run of the case, and what each agent was sent in it."""
    root = tmp_path_factory.mktemp("source")
    with pytest.MonkeyPatch.context() as patch:
        offline(patch)
        sent = stand_in_bedrock(patch)
        assert main(["run", NAME, "--paid"], root / "scores", root / "runs") == 0
    [record] = (root / "runs").glob("2*/result.json")
    return SimpleNamespace(folder=record.parent, record=json.loads(record.read_text()), sent=sent)


@pytest.fixture
def sent(monkeypatch):
    offline(monkeypatch)
    return stand_in_bedrock(monkeypatch)


def hashes(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


def part(tmp_path, folder, start, *more, paid=True, setups=None):
    runs = tmp_path / "runs"
    args = ["part", str(folder), "--from", start, *more, *(["--paid"] if paid else [])]
    code = main(args, tmp_path / "scores", runs, **({"setups": setups} if setups else {}))
    records = sorted(runs.glob("2*/result.json"), key=lambda path: path.stat().st_mtime_ns)
    return code, records[-1].parent if records else None


def read(folder):
    return json.loads((folder / "result.json").read_text())


def edited(tmp_path, source, **changes):
    """A copy of the source run with fields of its record changed; None removes one."""
    folder = tmp_path / "edited" / source.folder.name
    shutil.copytree(source.folder, folder)
    record = {**source.record, **changes}
    (folder / "result.json").write_text(json.dumps({k: v for k, v in record.items() if v is not None}))
    return folder


def tables(folder):
    with connect(folder / "modellm.duckdb", read_only=True) as con:
        return {f"{s}.{t}" for s, t in con.execute(
            "SELECT table_schema, table_name FROM information_schema.tables").fetchall()}


def fingerprints(record):
    return [event["detail"]["fingerprints"] for event in record["events"] if event["kind"] == "contract_schema"]


@pytest.mark.parametrize("start, stop, asked", ALONE)
def test_each_agent_alone_is_sent_what_it_was_sent_and_the_source_is_unchanged(
        tmp_path, source, sent, capsys, start, stop, asked):
    before = hashes(source.folder)
    code, folder = part(tmp_path, source.folder, start, "--to", stop)
    record, text = read(folder), capsys.readouterr().out
    assert code == 0 and record["status"] == "complete", record.get("error")
    assert hashes(source.folder) == before

    [mine], [theirs] = sent, [call for call in source.sent if call["name"] == asked]
    assert mine == theirs
    position = OUTPUTS.index(asked)
    assert fingerprints(record) == [fingerprints(source.record)[position]]

    about = record["part_run"]
    assert (about["start"], about["stop"], about["source"]["run_id"]) == (start, stop, source.record["run_id"])
    assert about["marked"] == [] and about["allowed"] == {} and about["source"]["files"]["changed"] == []
    assert about["tables"]["before"] == about["tables"]["after"]
    raw = {"raw.calls", "raw.teams"}
    built = raw | {"main.dim_team", "main.fact_calls"}
    assert set(about["tables"]["before"]) == {"intake": raw, "plan": raw, "models": built,
                                              "results": built | {"analysis.result_00"}}[start]
    assert json.loads((folder / "evaluation.json").read_text())["part_run"]["start"] == start

    # Only this run's own work is in its events and cost.
    stage = ("conceptual modelling", "generating dbt models", "analytical interpretation",
             "visualisation generation")[position]
    assert {e["stage"] for e in record["events"] if e["kind"] == "model_call"} == {stage}
    assert len(record["usage"]["agents"]) == 1 and record["runtime_budget"]["internal_model_calls"] == 1
    assert "conceptual_attempts" in record if start == "intake" else "conceptual_attempts" not in record

    message = record["events"][-1]["message"]
    assert message == ("Validated dashboard is ready" if stop == "page" else f"Stopped after {stop}, as asked")
    assert ("quality_warnings" in record) == (stop == "page")
    assert f"from {start} of run {source.record['run_id']}" in text
    assert text.count("not made or scored by this run") == position + 1
    assert "can't be shown" not in text and "wasn't saved" not in text and (folder / "page.html").is_file()
    if stop != "page":
        assert f"Not run: this run was to stop after {stop}." in text

    # The only checks that answer are those at points this run produced.
    points = {s["metadata"]["point"] for s in read_scores(record["run_id"], tmp_path / "scores")}
    assert points == {"intake": set(), "plan": {"models"}, "models": {"results"}, "results": {"charts"}}[start]

    if start == "models":
        assert main(["score", str(folder)], tmp_path / "scores", tmp_path / "runs") == 0
        said = capsys.readouterr().out
        assert "models: inherited from an earlier run" in said
        assert "charts: never reached by this run" in said


def test_leftovers_of_later_agents_are_not_copied(tmp_path, source, sent):
    folder = edited(tmp_path, source)
    with connect(folder / "modellm.duckdb") as con:
        con.execute("CREATE TABLE analysis.result_07 AS SELECT 1 AS old")
        con.execute("CREATE TABLE main.leftover AS SELECT 1 AS old")
        con.execute("CREATE SCHEMA other")
        con.execute("CREATE VIEW other.seen AS SELECT * FROM main.leftover")
    (folder / "context").mkdir()
    (folder / "context" / "old.txt").write_text("old")
    before = hashes(folder)

    code, new = part(tmp_path, folder, "results", "--to", "charts")
    assert code == 0 and hashes(folder) == before
    assert tables(new) == {"raw.calls", "raw.teams", "main.dim_team", "main.fact_calls", "analysis.result_00"}
    assert not (new / "context").exists() and not (new / "attempts").exists()
    assert sorted(p.name for p in (new / "dbt").iterdir()) == ["dbt_project.yml", "models"]
    assert str(folder) not in "".join(p.read_text() for p in (new / "dbt").rglob("*") if p.is_file())

    code, new = part(tmp_path, folder, "intake", "--to", "plan")
    assert code == 0 and tables(new) == {"raw.calls", "raw.teams"} and not (new / "dbt").exists()


def test_a_stretch_runs_from_intake_and_a_part_run_can_itself_be_a_source(tmp_path, source, sent):
    code, first = part(tmp_path, source.folder, "intake", "--to", "models")
    assert code == 0 and [call["name"] for call in sent] == list(OUTPUTS[:2])
    assert sent == source.sent[:2]
    code, second = part(tmp_path, first, "models")
    record = read(second)
    assert code == 0 and record["status"] == "complete", record.get("error")
    assert sent[2:] == source.sent[2:]
    # What the first part-run made is held to its own setup.
    made_with = record["part_run"]["made_with"]
    assert set(made_with) == {"modeller", "dbt_engineer"} and all(made_with.values())
    assert record["part_run"]["source"]["run_id"] == read(first)["run_id"]


def test_without_paid_nothing_is_written_and_nothing_is_called(tmp_path, source, sent, monkeypatch, capsys):
    monkeypatch.setattr(part_run, "run", forbidden)
    monkeypatch.setattr(part_run, "private_tracing", forbidden)
    before = hashes(source.folder)
    code, folder = part(tmp_path, source.folder, "models", paid=False)
    text = capsys.readouterr().out
    assert code == 0 and folder is None and list(tmp_path.iterdir()) == [] and hashes(source.folder) == before
    for expected in ("cost USD 0.75", "Analyst: au.anthropic", "Plotter: au.anthropic", "Experiment: " + NAME,
                     "main.fact_calls", "analysis.result_00", "add --paid",
                     f"python -m evaluation part {source.folder} --from models --paid\n"):
        assert expected in text
    assert not sent


def test_a_failed_source_is_used_only_from_a_point_it_reached(tmp_path, source, sent, capsys):
    folder = edited(tmp_path, source, status="failed", analysis=None, analysis_results=None, charts=None)
    assert part(tmp_path, folder, "results") == (1, None)
    assert "it didn't reach results: its record has no analysis" in capsys.readouterr().err
    code, new = part(tmp_path, folder, "models", "--to", "results")
    assert code == 0 and read(new)["part_run"]["source"]["status"] == "failed"


@pytest.mark.parametrize("changes, start, problem, name", [
    ({"contract_version": 7}, "plan", "it was made with contract 7", "older-contract"),
    ({"setup": None}, "plan", "no setup is recorded for what the Modeller made", "unrecorded-setup"),
    ({"contract_version": 9}, "plan", "newer than this code's", None),
    ({"status": "running"}, "plan", "it hasn't finished", None),
    ({"model_names": ["dim_team", "gone"]}, "models", "its database has no table main.gone", None),
])
def test_a_source_that_is_refused_and_how_it_is_allowed(
        tmp_path, source, sent, capsys, changes, start, problem, name):
    folder = edited(tmp_path, source, **changes)
    assert part(tmp_path, folder, start) == (1, None)
    error = capsys.readouterr().err
    assert problem in error and not sent
    if name is None:
        return
    assert f"--allow {name}" in error
    code, new = part(tmp_path, folder, start, "--to", "models", "--allow", name)
    assert code == 0 and list(read(new)["part_run"]["allowed"]) == [name]
    assert f"ALLOWED {name}: " in capsys.readouterr().out
    assert json.loads((new / "evaluation.json").read_text())["part_run"]["allowed"][name]
    # The label stays with what is inherited from it. What is still unrecorded has to be allowed again.
    again_allowed = ["--allow", name] if name == "unrecorded-setup" else []
    code, again = part(tmp_path, new, "models", "--to", "results", *again_allowed)
    assert code == 0 and list(read(again)["part_run"]["allowed"]) == [name]


def test_an_older_plan_is_read_through_the_records_upgrade(tmp_path, source, sent):
    plan = json.loads(json.dumps(source.record["plan"]))
    for fact in plan["facts"]:
        fact["source_datasets"] = ["calls"]  # Removed in contract 8.
    folder = edited(tmp_path, source, contract_version=7, plan=plan)
    code, new = part(tmp_path, folder, "plan", "--to", "models", "--allow", "older-contract")
    assert code == 0 and read(new)["plan"] == source.record["plan"]
    assert sent == source.sent[1:2]


def test_nothing_comes_before_intake_but_the_contract(tmp_path, source, sent):
    folder = edited(tmp_path, source, setup=None)
    code, new = part(tmp_path, folder, "intake", "--to", "plan")
    assert code == 0 and read(new)["part_run"]["allowed"] == {}


def test_another_setup_before_the_start_is_refused_and_after_it_is_the_point(
        tmp_path, source, sent, monkeypatch, capsys):
    setups = tmp_path / "setups"
    setups.mkdir()
    (setups / "terse.yaml").write_text("agents: {modeller: {prompt: 'Be terse, and model it.'}}")
    seen = {}

    def experiment(folder, was, metadata, dataset, start):
        seen.update(metadata)
        return start(), None

    monkeypatch.setattr(part_run, "experiment_run", experiment)

    assert part(tmp_path, source.folder, "plan", "--setup", "terse", setups=setups) == (1, None)
    assert "made with another setup than the one now given: Modeller (prompt)" in capsys.readouterr().err

    # For the agent that runs, a change is what a part-run is for, and only what differs is sent differently.
    code, new = part(tmp_path, source.folder, "intake", "--to", "plan", "--setup", "terse", setups=setups)
    [mine] = fingerprints(read(new))
    theirs = fingerprints(source.record)[0]
    assert code == 0 and {key for key in mine if mine[key] != theirs[key]} == {"system_prompt"}
    assert seen["source_run"] == source.record["run_id"] and (seen["start"], seen["stop"]) == ("intake", "plan")
    assert seen["modeller.prompt"].startswith("sha256 ") and "allowed" not in seen

    # A later start from that run is held to the setup that made the plan, not to the run's own of the others.
    assert part(tmp_path, new, "plan") == (1, new)
    code, allowed = part(tmp_path, new, "plan", "--to", "models", "--allow", "other-setup")
    assert code == 0 and seen["allowed"] == "other-setup"


def test_a_source_that_was_not_of_a_case_has_no_experiment(tmp_path, source, sent, monkeypatch, capsys):
    monkeypatch.setattr(part_run, "experiment_run", forbidden)
    folder = edited(tmp_path, source)
    (folder / "evaluation.json").unlink()
    code, new = part(tmp_path, folder, "results")
    assert code == 0 and "wasn't of a case" in capsys.readouterr().out
    was = json.loads((new / "evaluation.json").read_text())
    assert was["case"] is None and was["experiment"] is None
    assert part(tmp_path, folder, "results", "--experiment", "x") == (1, new)


def test_a_handed_over_table_that_changes_is_reported_and_marks_the_run(tmp_path, source, sent, monkeypatch, capsys):
    render = workflow._render_visualisations

    def spoil(record, *args, **kwargs):
        with connect(record.workspace.database) as con:
            con.execute("DELETE FROM main.fact_calls WHERE call_id = (SELECT min(call_id) FROM main.fact_calls)")
        return render(record, *args, **kwargs)

    monkeypatch.setattr(workflow, "_render_visualisations", spoil)
    code, new = part(tmp_path, source.folder, "results")
    record, text = read(new), capsys.readouterr().out
    assert code == 1 and record["part_run"]["marked"] == [
        "handed-over tables changed during the run: main.fact_calls"]
    assert "MARKED: handed-over tables changed" in text


def test_a_whole_run_records_no_part_and_its_fingerprints_show_what_changed(source):
    assert "part_run" not in source.record
    found = fingerprints(source.record)
    assert len(found) == 4 and all(len(value) == 16 for call in found for value in call.values())
    assert set(found[0]) == {"first_message", "system_prompt", "tools", "output_format"}


@pytest.mark.parametrize("start, stop", [("plan", "plan"), ("models", "plan")])
def test_a_stretch_that_goes_nowhere_is_refused(tmp_path, source, sent, start, stop):
    assert part(tmp_path, source.folder, start, "--to", stop) == (1, None)

def test_a_mark_on_the_source_goes_with_what_is_inherited(tmp_path, source, sent, capsys):
    why = "handed-over tables changed during the run: main.fact_calls"
    folder = edited(tmp_path, source, part_run={"start": "intake", "marked": [why]})
    label = f"inherited: run {source.record['run_id']}: {why}"
    assert part(tmp_path, folder, "results", paid=False) == (0, None)
    assert f"MARKED {label}" in capsys.readouterr().out
    code, new = part(tmp_path, folder, "results", "--to", "charts")
    assert code == 1 and read(new)["part_run"]["marked"] == [label]
    code, again = part(tmp_path, new, "results", "--to", "charts")
    assert code == 1 and read(again)["part_run"]["marked"] == [label]


def test_a_setup_file_that_would_not_do_what_it_says_is_refused(tmp_path, source, sent, capsys):
    (tmp_path / "twice.yaml").write_text("agents:\n  modeller: &a {turn_limit: 3}\n  analyst: &b {turn_limit: 4}\n"
                                         "  dbt_engineer:\n    <<: *a\n    <<: *b\n")
    assert part(tmp_path, source.folder, "plan", "--setup", "twice", setups=tmp_path) == (1, None)
    assert "'<<' is given twice" in capsys.readouterr().err and not sent
    # A file name is a file's name however its ending is written, and is never sent as the prompt.
    (tmp_path / "upper.yaml").write_text("agents: {modeller: {prompt: 'My prompt.TXT'}}")
    assert part(tmp_path, source.folder, "plan", "--setup", "upper", setups=tmp_path) == (1, None)
    assert "names no file beside the setup" in capsys.readouterr().err



def edit_file(tmp_path, text, name="edit.yaml"):
    path = tmp_path / name
    path.write_text("reason: See what it changes\n" + text)
    return str(path)


def watch_experiment(monkeypatch, module=part_run):
    seen = {}

    def experiment(folder, was, metadata, dataset, start):
        seen.clear()
        seen.update(metadata)
        return start(), None

    monkeypatch.setattr(module, "experiment_run", experiment)
    return seen


def test_an_edited_plan_is_what_runs_and_its_scores_are_marked_from_then_on(
        tmp_path, source, sent, monkeypatch, capsys):
    seen = watch_experiment(monkeypatch)
    before = hashes(source.folder)
    edit = edit_file(tmp_path, "set:\n  plan.facts.fact_calls.grain: one row per telephone call\n"
                               "remove: [plan.facts.0.output_fields.call_date.description]\n")
    assert part(tmp_path, source.folder, "plan", "--edit", edit, paid=False) == (1, None)
    assert "doesn't pass today's contract" in capsys.readouterr().err  # A field the contract requires.
    edit = edit_file(tmp_path, "set: {plan.facts.fact_calls.grain: one row per telephone call}\n")
    assert part(tmp_path, source.folder, "plan", "--edit", edit, paid=False) == (0, None)
    text = capsys.readouterr().out
    assert "EDIT at plan, because: See what it changes" in text and f"--edit {edit} --paid" in text
    assert '"one row per call" -> "one row per telephone call"' in text and not sent

    code, new = part(tmp_path, source.folder, "plan", "--to", "results", "--edit", edit)
    record, text = read(new), capsys.readouterr().out
    assert code == 0 and record["status"] == "complete", record.get("error")
    assert hashes(source.folder) == before
    assert "one row per telephone call" in json.dumps(sent[0]["messages"])
    [made] = record["part_run"]["edits"]
    assert made["changes"] == [{"path": "plan.facts.fact_calls.grain", "before": "one row per call",
                                "after": "one row per telephone call"}]
    assert (made["at"], made["reason"], made["run_id"]) == ("plan", "See what it changes", record["run_id"])
    assert record["plan"]["facts"][0]["grain"] == "one row per telephone call"
    assert (new / "edit.yaml").read_text() == (tmp_path / "edit.yaml").read_text()
    assert json.loads((new / "evaluation.json").read_text())["part_run"]["edits"] == [made]
    mark = made["sha256"]
    assert (seen["edited"], seen["edit_reason"], seen["edit_changed"]) == (
        mark, "See what it changes", "plan.facts.fact_calls.grain")
    assert "EDITED HANDOFF at plan" in text and "one row per telephone call" in text
    scores = read_scores(record["run_id"], tmp_path / "scores")
    assert scores and all(s["name"].endswith(" [edited]") and s["metadata"]["edited"] == mark for s in scores)
    # Scoring again replaces the marked scores rather than adding to them.
    assert main(["score", str(new)], tmp_path / "scores", tmp_path / "runs") == 0
    assert len(read_scores(record["run_id"], tmp_path / "scores")) == len(scores)
    ordinary = read_scores(source.record["run_id"], source.folder.parents[1] / "scores")
    assert ordinary and not any("edited" in s["name"] or "edited" in s["metadata"] for s in ordinary)

    # A later part-run that inherits the edited plan is marked too, and can't shed the mark.
    code, again = part(tmp_path, new, "models", "--to", "results")
    assert code == 0 and read(again)["part_run"]["edits"] == [made] and seen["edited"] == mark
    scores = read_scores(read(again)["run_id"], tmp_path / "scores")
    assert scores and all(s["name"].endswith(" [edited]") for s in scores)
    # One that starts before the edited point inherits nothing of it.
    code, early = part(tmp_path, new, "intake", "--to", "plan")
    assert code == 0 and "edits" not in read(early)["part_run"] and "edited" not in seen


def test_the_request_and_profiles_at_intake_and_the_analysis_at_results(tmp_path, source, sent):
    edit = edit_file(tmp_path, "set:\n  request: How many calls in all?\n"
                               "  profiles.calls.columns.call_id.examples: []\n"
                               "remove: [relationships.0]\n")
    code, new = part(tmp_path, source.folder, "intake", "--to", "plan", "--edit", edit)
    record = read(new)
    assert code == 0 and record["request"] == "How many calls in all?" and record["relationships"] == []
    assert "How many calls in all?" in json.dumps(sent[0]["messages"])
    assert [c["path"] for c in record["part_run"]["edits"][0]["changes"]] == [
        "request", "profiles.calls.columns.call_id.examples", "relationships.0"]

    edit = edit_file(tmp_path, "set: {analysis.analyses.0.title: Calls a month, "
                               "analysis.warnings: [Read with care]}\n")
    code, new = part(tmp_path, source.folder, "results", "--to", "page", "--edit", edit)
    record = read(new)
    assert code == 0 and record["status"] == "complete", record.get("error")
    assert record["analysis_results"][0]["title"] == "Calls a month" and record["charts"][0]["title"] == "Calls a month"
    assert "Read with care" in record["quality_warnings"]
    assert "Calls a month" in json.dumps(sent[-1]["messages"])


@pytest.mark.parametrize("start, text, problem", [
    ("plan", "set: {plan.facts.fact_calls.grain: one row per call}", "already holds that value"),
    ("plan", "set: {plan.facts.fact_calls.grian: x}", "there is no grian"),
    ("plan", "set: {plan.facts.fact_calls.grain: 3}", "doesn't pass today's contract"),
    ("plan", "set: {request: Another}", "only plan can be edited"),
    ("models", "set: {model_schemas.fact_calls.call_id: VARCHAR}", "nothing can be edited at models"),
    ("results", "set: {analysis.analyses.0.query.sql: SELECT 1}", "would make them or what is said of them untrue"),
    ("results", "set: {analysis.analyses.0.row_key: [month]}", "untrue"),
    ("results", "remove: [analysis.analyses.0]", "untrue"),
    ("intake", "set: {profiles.calls.rows: many}", "is of the wrong kind"),
    ("intake", "remove: [profiles.teams]", "each source table"),
    ("plan", "sett: {}", "and nothing else"),
])
def test_an_edit_that_is_refused_before_anything_is_spent(tmp_path, source, sent, capsys, start, text, problem):
    assert part(tmp_path, source.folder, start, "--edit", edit_file(tmp_path, text)) == (1, None)
    assert problem in capsys.readouterr().err and not sent and not (tmp_path / "runs").exists()


def acting(monkeypatch, *answers):
    """A check that gives these answers in turn, then the last for ever. An exception among them is raised."""
    module = ModuleType("evaluation.evaluators.stand_in_check")
    module.VERSION, module.QUESTION = 2, "Is it good enough?"
    module.METHOD = {"sources": {}, "own": "A stand-in for tests."}
    module.seen = []
    module.evaluate = lambda run: ()

    def act(run):
        module.seen.append((dict(run.record), run.database.execute("SELECT count(*) FROM raw.calls").fetchone()[0]))
        answer = answers[min(len(module.seen), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        run.record.pop("plan", None)  # Its own copy: the run is not changed.
        return answer

    module.act = act
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def checked(tmp_path, point, start=None, stop=None, source=None, extra=""):
    """A whole run, or with `start` a part of one, with the stand-in check at `point`."""
    (tmp_path / "checked.yaml").write_text(f"checks: {{{point}: stand_in_check}}\n{extra}")
    if start:
        return part(tmp_path, source.folder, start, "--to", stop, "--setup", "checked", setups=tmp_path)
    runs = tmp_path / "runs"
    code = main(["run", NAME, "--setup", "checked", "--paid"], tmp_path / "scores", runs, setups=tmp_path)
    [record] = runs.glob("2*/result.json")
    return code, record.parent


def rebuild_tables(project, command):
    """As the stand-in for dbt, but a second build replaces the tables, as dbt does."""
    if command == "build":
        with connect(project.parent / "modellm.duckdb") as con:
            for file in (project / "models").glob("*.sql"):
                con.execute(f"DROP TABLE IF EXISTS main.{file.stem}")
    return build_tables(project, command)


@pytest.mark.parametrize("point, attempts, agent", [
    ("plan", "conceptual_attempts", 0), ("models", "dbt_attempts", 1), ("results", "analysis_attempts", 2)])
def test_work_is_sent_back_once_and_then_accepted(tmp_path, sent, monkeypatch, capsys, point, attempts, agent):
    monkeypatch.setattr(workflow, "run_dbt", rebuild_tables)
    check = acting(monkeypatch, ("send_back", "Count each call once"), None)
    seen = watch_experiment(monkeypatch, running)
    code, new = checked(tmp_path, point)
    record, text = read(new), capsys.readouterr().out
    assert code == 0 and record["status"] == "complete", record.get("error")
    assert [a.get("status") for a in record[attempts]][0] in ("rejected", None)
    assert len(record[attempts]) == 2 and len(check.seen) == 2
    assert [call["name"] for call in sent].count(OUTPUTS[agent]) == 2
    assert "Count each call once" in json.dumps(sent[agent + 1]["messages"])
    [fired] = record["gate_firings"]
    assert (fired["gate"], fired["check"], fired["version"], fired["point"], fired["action"], fired["attempt"],
            fired["retry_left"], fired["reason"]) == (
        "check", "stand_in_check", 2, point, "send_back", 1, True, "Count each call once")
    assert f"Check stand_in_check v2 (attempt 1) sent the work back: Count each call once" in text
    assert f"checks.{point}: stand_in_check" in text
    assert seen[f"checks.{point}"] == "stand_in_check" and seen[f"checks.{point}.version"] == "2"
    was = json.loads((new / "evaluation.json").read_text())["setup"]
    assert was["content"]["checks"] == {point: "stand_in_check"} and was["check_versions"] == {point: 2}
    # The check saw the work at its point, with nothing from later.
    work = {"plan": "plan", "models": "model_schemas", "results": "analysis_results"}[point]
    later = {"plan": "model_names", "models": "analysis", "results": "charts"}[point]
    assert work in check.seen[0][0] and later not in check.seen[0][0] and check.seen[0][1] > 0
    # Alike at every point: the attempt being judged is the last of the agent's attempts, not yet accepted.
    for number, (view, _) in enumerate(check.seen, start=1):
        assert view[attempts][-1]["attempt"] == number == len(view[attempts])
        assert view[attempts][-1].get("status") not in ("accepted", "rejected")


@pytest.mark.parametrize("point, limit, rounds", [
    ("plan", "", 2), ("models", "", 3), ("results", "agents: {analyst: {retry_limit: 0}}", 1)])
def test_the_last_retry_used_up_fails_the_run_with_the_reason(
        tmp_path, sent, monkeypatch, capsys, point, limit, rounds):
    monkeypatch.setattr(workflow, "run_dbt", rebuild_tables)
    check = acting(monkeypatch, ("send_back", "Still not right"))
    code, new = checked(tmp_path, point, extra=limit)
    record = read(new)
    assert code == 1 and record["status"] == "failed" and len(check.seen) == rounds
    assert "stand_in_check sent the work back and no retry is left: Still not right" in record["error"]
    assert [f["retry_left"] for f in record["gate_firings"]] == [True] * (rounds - 1) + [False]
    assert "stopped_by_check" not in record
    assert "with no retry left, so the run failed" in capsys.readouterr().out


@pytest.mark.parametrize("point, calls", [
    ("intake", 0), ("plan", 1), ("models", 2), ("results", 3), ("charts", 4), ("page", 4)])
def test_a_stop_ends_the_run_on_purpose(tmp_path, sent, monkeypatch, capsys, point, calls):
    acting(monkeypatch, ("stop", "Nothing more to learn"))
    code, new = checked(tmp_path, point)
    record, text = read(new), capsys.readouterr().out
    assert code == 0 and record["status"] == "complete" and len(sent) == calls, record.get("error")
    message = f"Stopped after {point} by the check stand_in_check: Nothing more to learn"
    assert record["events"][-1]["message"] == message
    assert record["stopped_by_check"] == {"check": "stand_in_check", "version": 2, "point": point,
                                          "reason": "Nothing more to learn"}
    assert record["gate_firings"][-1]["action"] == "stop"
    assert f"Status: complete, STOPPED by the check stand_in_check at {point}" in text
    assert "stopped the run: Nothing more to learn" in text
    assert "can't be shown" not in text and "wasn't saved" not in text
    after = {"intake": 5, "plan": 4, "models": 3, "results": 2, "charts": 1, "page": 0}[point]
    assert text.count("stopped the run at") == after
    assert ("quality_warnings" in record) == (point == "page")


@pytest.mark.parametrize("point, answer, error", [
    ("results", RuntimeError("the check broke"), "the check broke"),
    ("results", True, "cannot unpack"),
    ("charts", ("send_back", "Redraw"), "at charts it may answer None or (stop, reason)"),
])
def test_a_check_that_fails_passes_for_no_decision(tmp_path, sent, monkeypatch, capsys, point, answer, error):
    acting(monkeypatch, answer)
    code, new = checked(tmp_path, point)
    record = read(new)
    assert code == 1 and record["status"] == "failed" and "stopped_by_check" not in record
    assert f"The check stand_in_check v2 at {point} failed, so the work was neither passed nor rejected" in (
        record["error"])
    assert error in record["error"] and record["gate_firings"][-1]["action"] == "failed"
    assert "FAILED, so the work was neither passed nor rejected" in capsys.readouterr().out


def test_a_check_in_a_part_run_and_what_is_refused(tmp_path, source, sent, monkeypatch, capsys):
    check = acting(monkeypatch, ("stop", "Enough"))
    code, new = checked(tmp_path, "results", "models", "page", source)
    assert code == 0 and read(new)["stopped_by_check"]["point"] == "results" and len(sent) == 1
    # A check at a point this run doesn't make is said not to run.
    check.seen.clear()
    assert checked(tmp_path, "results", "results", "charts", source)[0] == 1  # Another setup for the Analyst.
    assert "made with another setup" in capsys.readouterr().err
    assert checked(tmp_path, "intake", "plan", "models", source)[0] == 0 and not check.seen
    assert "The check stand_in_check at intake will not run" in capsys.readouterr().out

    (tmp_path / "unknown.yaml").write_text("checks: {results: row_key}\n")  # An evaluator that can't act.
    assert part(tmp_path, source.folder, "models", "--setup", "unknown", setups=tmp_path, paid=False)[0] == 1
    assert "can't act" in capsys.readouterr().err
    # The app gives no functions, so a setup that names a check can't run there unnoticed.
    with pytest.raises(ValueError, match="not those the setup names"):
        workflow.run([], "x", tmp_path, setup=Setup(checks={"results": "stand_in_check"}))


def test_a_point_whose_check_gave_no_answer_is_not_said_to_be_unscored(tmp_path, source, monkeypatch):
    silent = SimpleNamespace(VERSION=1, QUESTION="Anything?", METHOD={"sources": {}, "own": "A stand-in."},
                             evaluate=lambda run: ())
    for module in (scoring, show):
        monkeypatch.setattr(module, "load_evaluators", lambda *args: [("plan", "e5_silent", silent)])
    scores = tmp_path / "scores"
    assert "Not scored yet" in show.show(source.folder, scores)
    scoring.score(source.folder, scores)
    text = " ".join(show.show(source.folder, scores).split())
    assert "Scored: no answer from e5_silent" in text and "Not scored yet" not in text
