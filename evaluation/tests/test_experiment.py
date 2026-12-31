"""An experiment's plan: the file checked, the order of the runs and their cost. Nothing is run or sent."""

import hashlib
import json
import shutil
import sys
from pathlib import Path
from types import ModuleType

import boto3
import pytest
import yaml

from evaluation import code_version, experiment, running, tracing
from evaluation.__main__ import main
from evaluation.case import load_case
from evaluation.experiment import load_plan, open_series, seal
from evaluation.part_run import run_part
from evaluation.tests.test_code_version import git
from evaluation.tests.test_run import proposals
from src import telemetry
from src.config import DEFAULT_DBT_MODEL, DEFAULT_MODEL, DEFAULT_PLOTTING_MODEL
from src.core.contracts import CONTRACT_VERSION
from src.database import connect

CHEAPER = "au.anthropic.claude-haiku-4-5-20251001-v1:0"
PLAN = {"question": "Does the Analyst do as well without the chart guide?", "cap_usd": 2.0,
        "setups": ["default", "no_guide"], "cases": {"target": [{"case": "shop"}], "guard": [{"case": "depot"}]}}


def forbidden(*args, **kwargs):
    raise AssertionError("This must not be called")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(boto3.session.Session, "client", forbidden)
    monkeypatch.setattr(running, "configure_langfuse", forbidden)
    monkeypatch.setattr(telemetry, "configure_langfuse", forbidden)
    monkeypatch.setattr(tracing, "run_as_experiment", forbidden)
    monkeypatch.setenv("MODELLM_COST_EXPERIMENTS", "")
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "MODELLM_BEDROCK_MODEL_ID", "MODELLM_DBT_MODEL_ID",
                 "MODELLM_PLOTTING_MODEL_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def place(tmp_path):
    """Invented cases, two setups and empty folders for experiments and runs."""
    for name in ("shop", "depot"):
        folder = tmp_path / "cases" / name
        folder.mkdir(parents=True)
        (folder / "a.csv").write_text("id,n\n1,2\n")
        (folder / "b.csv").write_text("id,m\n1,3\n")
        (folder / "case.yaml").write_text(yaml.safe_dump({
            "name": name, "files": ["a.csv", "b.csv"], "request": "Count them", "data_level": "D1",
            "request_level": "R1", "strains": [], "set": "open", "why": "A test"}))
    (tmp_path / "setups").mkdir()
    (tmp_path / "setups" / "default.yaml").write_text("{}\n")
    (tmp_path / "setups" / "no_guide.yaml").write_text("agents:\n  analyst:\n    remove_tools: [plot_guide]\n")
    (tmp_path / "experiments").mkdir()
    (tmp_path / "runs").mkdir()
    return tmp_path


def write(place, data=None, name="guide", **changes):
    data = {**(data or PLAN), **changes}
    text = yaml.safe_dump({key: value for key, value in data.items() if value != "-"}, sort_keys=False)
    (place / "experiments" / f"{name}.yaml").write_text(text)


def load(place, name="guide"):
    return load_plan(name, place / "experiments", setups=place / "setups", cases=place / "cases",
                     runs=place / "runs")


def command(place, name="guide"):
    return main(["experiment", name], place / "scores", place / "runs", setups=place / "setups",
                experiments=place / "experiments", cases=place / "cases", series=place / "series")


def everything(folder):
    return {p.relative_to(folder).as_posix(): p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*")}


def earlier_run(place, run_id, case, costs, *, models=None, partial=False, status="complete", **record):
    """A run's record with a cost for each agent named."""
    models = models or {}
    folder = place / "runs" / run_id
    folder.mkdir()
    usage = [{"agent": agent, "estimated_cost_usd": cost, "partial": partial,
              "models": models.get(agent, {"dbt": DEFAULT_DBT_MODEL, "Plotting": DEFAULT_PLOTTING_MODEL}.get(agent, DEFAULT_MODEL))}
             for agent, cost in costs.items()]
    (folder / "evaluation.json").write_text(json.dumps({"case": {"name": case}}))
    (folder / "result.json").write_text(json.dumps(
        {"run_id": run_id, "status": status, "usage": {"agents": usage}, **record}))
    return folder


def source_run(place, run_id="261201_0900_aaaaaaaaaaaa", case="shop", **record):
    """A finished run that stopped with its models built, which records no setup."""
    folder = earlier_run(place, run_id, case, {}, contract_version=CONTRACT_VERSION, request="Count them",
                         raw_names=["a"], profiles={}, relationships=[],
                         plan=proposals()[0].model_dump(mode="json"),
                         model_names=["m"], model_schemas={}, **record)
    with connect(folder / "modellm.duckdb") as con:
        con.execute("CREATE SCHEMA raw; CREATE TABLE raw.a AS SELECT 1 n; CREATE TABLE main.m AS SELECT 1 n")
    return folder


FOUR = {"Conceptual": 0.05, "dbt": 0.03, "Analysis": 0.08, "Plotting": 0.02}


def test_free_command_lists_the_plan_and_writes_nothing(place, capsys):
    write(place, repeats={"default": 2, "no_guide": 3}, evaluators=["row_key", "charts"], expect="Fewer calls")
    earlier_run(place, "261201_0900_aaaaaaaaaaaa", "shop", FOUR)
    before = everything(place)

    assert command(place) == 0

    out = capsys.readouterr().out
    assert everything(place) == before
    assert PLAN["question"] in out and "Expected: Fewer calls" in out
    assert "analyst.remove_tools: plot_guide (baseline: default)" in out
    assert "Runs in order (10):" in out
    assert "shop, default: USD 0.1800, from 1 earlier run" in out
    assert "depot, default: no estimate" in out
    assert "USD 0.90 for 5 of 10 runs only" in out
    assert "Highest possible: USD 7.50" in out and "Cap: USD 2.00" in out
    assert "only 2 of 10 runs are sure to start" in out


@pytest.mark.when("the order is reworked")
def test_setups_take_turns_and_who_goes_first_changes(place):
    write(place, repeats={"default": 2, "no_guide": 3})

    runs = load(place).runs

    a, b = "default", "no_guide"
    assert [(run.case, run.setup, run.repeat) for run in runs] == [
        ("shop", a, 1), ("shop", b, 1), ("depot", b, 1), ("depot", a, 1),
        ("shop", b, 2), ("shop", a, 2), ("depot", a, 2), ("depot", b, 2),
        ("shop", b, 3), ("depot", b, 3)]
    assert {(run.case, run.kind, run.source) for run in runs} == {("shop", "target", None), ("depot", "guard", None)}
    assert load(place).runs == runs


def test_vary_builds_every_combination(place):
    write(place, setups="-", vary={"agents.analyst.remove_tools": ["default", ["plot_guide"]],
                                   "gates.plan_check": ["on", "record_only"]})

    plan = load(place)

    assert list(plan.setups) == [
        "analyst.remove_tools=default gates.plan_check=on",
        "analyst.remove_tools=default gates.plan_check=record_only",
        "analyst.remove_tools=plot_guide gates.plan_check=on",
        "analyst.remove_tools=plot_guide gates.plan_check=record_only"]
    assert plan.baseline == next(iter(plan.setups))
    assert plan.setups[plan.baseline].used["changes"] == {}
    last = plan.setups["analyst.remove_tools=plot_guide gates.plan_check=record_only"]
    assert last.setup.analyst.remove_tools == ("plot_guide",) and last.setup.gate("plan_check") == "record_only"
    assert last.data == {"agents": {"analyst": {"remove_tools": ["plot_guide"]}},
                         "gates": {"plan_check": "record_only"}}
    assert len(plan.runs) == 8


@pytest.mark.when("you vary prompts")
def test_vary_reads_a_prompt_file_and_names_a_long_value_by_its_place(place):
    (place / "setups" / "short.txt").write_text("Be brief.")
    write(place, setups="-", vary={"agents.analyst.prompt": ["default", "short.txt", "Be careful.\nThen more."]})

    plan = load(place)

    assert list(plan.setups) == ["analyst.prompt=default", "analyst.prompt=short.txt", "analyst.prompt=value3"]
    assert plan.setups["analyst.prompt=short.txt"].setup.analyst.prompt == "Be brief."


@pytest.mark.when("the file's keys change")
@pytest.mark.parametrize("changes, message", [
    ({"cap_usd": "-"}, "missing 'cap_usd'"),
    ({"cases": {"target": [{"case": "nowhere"}]}}, "Case 'nowhere'"),
    ({"cases": {"target": [{"case": "shop", "source": "261201"}]}}, "only used with 'from'"),
    ({"from": "models"}, "needs a source run"),
    ({"setups": ["default", "nothing"]}, "Setup 'nothing'"),
    ({"repeats": {"default": 0}}, "whole numbers of at least 1"),
])
def test_each_problem_is_refused(place, capsys, changes, message):
    write(place, **changes)
    before = everything(place)

    assert command(place) == 1

    captured = capsys.readouterr()
    assert message in captured.err and not captured.out
    assert everything(place) == before


def part_plan(source, **changes):
    """From a source that records no setup, which the file has to allow."""
    return {**PLAN, "from": "models", "to": "results", "allow": ["unrecorded-setup"],
            "cases": {"target": [{"case": "shop", "source": source}]}, **changes}


def test_part_of_the_chain_uses_one_source_for_every_setup(place, capsys):
    folder = source_run(place)
    write(place, part_plan(str(folder)))
    earlier_run(place, "261202_0900_bbbbbbbbbbbb", "shop", {"Analysis": 0.08})
    before = everything(place)

    plan = load(place)

    assert {run.source for run in plan.runs} == {folder.resolve()}
    assert plan.estimates["shop", "no_guide"] == experiment.Estimate(0.08, 1, 0)
    assert any("--allow unrecorded-setup" in note for note in plan.notes)
    assert command(place) == 0
    assert f"from {folder.name}" in capsys.readouterr().out
    assert everything(place) == before


@pytest.mark.parametrize("switches, named", [
    ("agents:\n  modeller:\n    retry_limit: 0\n", "the Modeller's retry_limit"),
    ("gates:\n  dbt_test: no_retry\n", "the dbt engineer's gates"),
])
def test_a_change_before_the_start_is_refused(place, switches, named):
    (place / "setups" / "early.yaml").write_text(switches)
    write(place, part_plan(str(source_run(place)), setups=["default", "early"]))

    with pytest.raises(ValueError, match=f"setup 'early' changes what comes before models.*{named}"):
        load(place)


@pytest.mark.when("sources made with other setups are used")
def test_a_setup_is_compared_with_what_made_the_source(place):
    """A source whose Modeller had no retry: the setup that matches it passes, and the default doesn't."""
    (place / "setups" / "early.yaml").write_text("agents:\n  modeller:\n    retry_limit: 0\n")
    write(place, part_plan("unused", setups=["early"]))
    settings = running.run_settings(place / "runs", running.MAX_COST_USD)
    early = experiment.setup_record("early", experiment.load_setup("early", place / "setups"), settings)
    folder = source_run(place, setup=early["content"])
    write(place, part_plan(str(folder), setups=["early"], allow="-"))
    assert load(place).notes == ()

    write(place, part_plan(str(folder), setups=["default"], allow="-"))
    with pytest.raises(ValueError, match="setup 'default' changes .*Modeller's retry_limit"):
        load(place)


def test_a_source_must_be_of_its_case(place):
    write(place, part_plan(str(source_run(place, case="depot"))))
    with pytest.raises(ValueError, match="was of case 'depot'"):
        load(place)


def test_an_estimate_leaves_simulated_runs_out(place):
    write(place)
    earlier_run(place, "261201_0900_aaaaaaaaaaaa", "shop", FOUR)
    earlier_run(place, "261202_0900_bbbbbbbbbbbb", "shop", dict.fromkeys(FOUR, 0.0),
                setup={"provider": "claude_code"})

    estimate = load(place).estimates["shop", "default"]

    assert (round(estimate.usd, 4), estimate.runs, estimate.unknown) == (0.18, 1, 0)


def test_a_setup_that_names_the_provider_is_refused_with_nothing_written(place, capsys):
    (place / "setups" / "simulation.yaml").write_text("provider: claude_code\n")
    write(place, setups=["default", "simulation"])
    before = everything(place)

    for paid in ([], ["--paid"]):
        assert main(["experiment", "guide", *paid], place / "scores", place / "runs", setups=place / "setups",
                    experiments=place / "experiments", cases=place / "cases", series=place / "series",
                    spending=place / "spending.json") == 1
        assert "setup 'simulation': it names the provider claude_code" in capsys.readouterr().err
    assert everything(place) == before


@pytest.mark.when("estimates look wrong")
def test_estimate_counts_only_runs_that_can_tell(place):
    write(place, setups="-", vary={"agents.analyst.model": ["default", CHEAPER]})
    earlier_run(place, "261201_0900_aaaaaaaaaaaa", "shop", FOUR)
    earlier_run(place, "261202_0900_bbbbbbbbbbbb", "shop", {**FOUR, "Analysis": 0.18})
    earlier_run(place, "261203_0900_cccccccccccc", "shop", {**FOUR, "Analysis": None})
    earlier_run(place, "261204_0900_dddddddddddd", "shop", FOUR, partial=True)
    earlier_run(place, "261205_0900_eeeeeeeeeeee", "shop", {"Analysis": 9.0})  # Not the same agents.
    earlier_run(place, "261206_0900_ffffffffffff", "other", FOUR)

    plan = load(place)

    usual = plan.estimates["shop", "analyst.model=default"]
    assert (round(usual.usd, 4), usual.runs, usual.unknown) == (0.23, 2, 2)
    assert plan.estimates["shop", f"analyst.model={CHEAPER}"] == experiment.Estimate(None, 0, 0)
    assert plan.estimates["depot", "analyst.model=default"].usd is None


# G0.4 to G0.6: what `from` and `to` allow.


@pytest.mark.when("older runs are used as sources")
def test_a_source_needs_its_allowance_stated_and_no_other(place):
    folder = source_run(place)
    write(place, part_plan(str(folder), allow="-"))
    with pytest.raises(ValueError, match=r"no setup is recorded.*allow: \[unrecorded-setup\]"):
        load(place)

    write(place, part_plan(str(folder), allow=["unrecorded-setup", "older-contract"]))
    with pytest.raises(ValueError, match="older-contract, which no source run needs"):
        load(place)

    write(place, allow=["unrecorded-setup"])  # The whole chain has no source.
    with pytest.raises(ValueError, match="which no source run needs"):
        load(place)

    for wrong in (["other-setup"], "unrecorded-setup", ["anything"]):
        write(place, part_plan(str(folder), allow=wrong))
        with pytest.raises(ValueError, match="'allow' must be a list of names from"):
            load(place)

    write(place, part_plan(str(folder)))
    plan = load(place)
    assert plan.allow["shop", "no_guide"] == ("unrecorded-setup",)
    assert "no setup is recorded" in experiment.describe(plan)


@pytest.mark.when("you test a patch on one agent")
def test_a_setup_that_names_code_may_start_part_way(place):
    (place / "setups" / "older.yaml").write_text("code: {commit: HEAD}\n")
    folder = source_run(place)
    recorded = {"commit": "a" * 40, "patch": "code.patch", "case": {"name": "shop"}}
    (folder / "evaluation.json").write_text(json.dumps(recorded))
    write(place, part_plan(str(folder), setups=["default", "older"]))

    plan = load(place)

    assert plan.made_by == (f"The source of case shop, run {folder.name}, was made by commit aaaaaaaaaaaa, patched.",)
    assert "setup's own code has no effect before models" in experiment.describe(plan)
    # The source records no setup, so there is nothing for the code to differ from.
    assert plan.allow["shop", "older"] == ("unrecorded-setup",)

    (place / "setups" / "older.yaml").write_text("code: {commit: HEAD}\nagents:\n  modeller: {retry_limit: 0}\n")
    with pytest.raises(ValueError, match="setup 'older' changes what comes before models.*retry_limit"):
        load(place)


@pytest.mark.when("you test a patch on one agent")
def test_other_setup_is_allowed_only_where_the_code_is_all_that_differs(place):
    (place / "setups" / "older.yaml").write_text("code: {commit: HEAD}\n")
    settings = running.run_settings(place / "runs", running.MAX_COST_USD)
    plain = experiment.setup_record("default", experiment.load_setup("default", place / "setups"), settings)
    folder = source_run(place, setup=plain["content"])
    write(place, part_plan(str(folder), setups=["default", "older"], allow="-"))

    plan = load(place)

    assert plan.allow == {("shop", "default"): (), ("shop", "older"): ("other-setup",)}
    assert plan.notes == ()
    assert "was made by code that isn't recorded" in plan.made_by[0]
    assert "is labelled other-setup" in experiment.describe(plan)


@pytest.mark.when("the rule is reworked")
@pytest.mark.parametrize("switches, named", [
    ("agents:\n  plotter: {turn_limit: 2}\n", "the Plotter's turn_limit"),
    ("gates:\n  chart_check: no_retry\n", "the Plotter's gates"),
    ("checks:\n  charts: a_check\n", "the check at charts"),
])
def test_a_setup_that_changes_only_what_never_runs_is_refused(place, monkeypatch, switches, named):
    fake_check(place, monkeypatch)
    (place / "setups" / "late.yaml").write_text(switches)
    write(place, part_plan(str(source_run(place)), setups=["default", "late"]))
    with pytest.raises(ValueError, match=f"setup 'late' differs from the baseline only in what never runs.*{named}"):
        load(place)

    write(place, part_plan(str(source_run(place, "261201_0901_bbbbbbbbbbbb")), setups=["default", "late"],
                           to="page"))
    load(place)


def fake_check(place, monkeypatch, version=1):
    """An acting check whose file is in the test's folder."""
    file = place / "a_check.py"
    if not file.exists():
        file.write_text("# 1\n")
    module = ModuleType("evaluation.evaluators.a_check")
    module.__file__ = str(file)
    module.VERSION, module.QUESTION, module.METHOD = version, "Stop?", {"sources": {}, "own": "A test."}
    module.evaluate = lambda run: iter(())
    module.act = lambda run: None
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return file


# Sealing.

PROMPT = "You are the Analyst.\nBe brief.\n"


@pytest.fixture
def repo(tmp_path_factory, monkeypatch):
    """A repository of its own that stands for this one: the product's src/ with a file changed and one new."""
    repo = tmp_path_factory.mktemp("repo")
    shutil.copytree(code_version.REPO / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copyfile(code_version.REPO / name, repo / name)
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "as it is")
    (repo / "src" / "points.py").write_text((repo / "src" / "points.py").read_text() + "# at the start\n")
    (repo / "src" / "new_at_start.py").write_text("NEW = 1\n")
    monkeypatch.setattr(code_version, "REPO", repo)
    return repo


def source_files(repo):
    return {p.relative_to(repo).as_posix(): p.read_bytes() for p in (repo / "src").rglob("*.py")}


def seal_it(place, name="guide"):
    return seal(name, place / "experiments", series=place / "series", setups=place / "setups",
                cases=place / "cases", runs=place / "runs")


def reopen(place, name="guide"):
    return open_series(name, place / "experiments", series=place / "series", cases=place / "cases",
                       runs=place / "runs")


def version_of(plan, setup):
    """The src/ that a setup from the sealed folder runs."""
    folder = plan.folder / "setups"
    with code_version.exported(experiment.load_code(setup, folder), folder) as version:
        return source_files(version.folder)


def test_sealing_fixes_the_setups_and_the_code(place, repo):
    (place / "setups" / "short.txt").write_text(PROMPT)
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    (place / "setups" / "named.yaml").write_text(f"code: {{commit: {head[:10]}}}\n")
    (place / "setups" / "asked.yaml").write_text("agents:\n  analyst: {prompt: short.txt}\n")
    write(place, setups=["default", "named", "asked"], repeats=2)
    at_start = source_files(repo)

    plan = seal_it(place)

    assert plan.folder == (place / "series" / "guide").resolve() and plan.sealed_at
    assert [p.name for p in (place / "series").iterdir()] == ["guide"]
    assert (plan.folder / "experiment.yaml").read_bytes() == (place / "experiments" / "guide.yaml").read_bytes()
    record = json.loads((plan.folder / "series.json").read_text())
    assert record["cap_usd"] == 2.0 and len(record["runs"]) == len(plan.runs) == 12
    files = {name: yaml.safe_load((plan.folder / "setups" / f"{name}.yaml").read_text()) for name in plan.setups}
    patch = files["default"]["code"]["patch"]
    assert files["default"]["code"] == {"commit": head, "patch": patch}
    assert files["named"]["code"] == {"commit": head}
    assert files["asked"]["agents"]["analyst"] == {"prompt": PROMPT, "model": DEFAULT_MODEL}
    assert (plan.folder / "setups" / patch).is_file()
    assert version_of(plan, "default") == at_start  # The changed file and the new one too.
    assert "src/new_at_start.py" not in version_of(plan, "named")

    # Nothing that changes afterwards reaches it.
    (repo / "src" / "points.py").write_text("raise RuntimeError('edited')\n")
    (repo / "src" / "new_later.py").write_text("LATER = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "later")
    (place / "setups" / "short.txt").write_text("Something else now.")
    (place / "setups" / "default.yaml").write_text("agents:\n  analyst: {turn_limit: 1}\n")
    (place / "setups" / "asked.yaml").unlink()

    again = reopen(place)

    assert again.runs == plan.runs and again.folder == plan.folder
    assert {n: s.used["sha256"] for n, s in again.setups.items()} == {n: s.used["sha256"]
                                                                     for n, s in plan.setups.items()}
    assert again.setups["asked"].setup.analyst.prompt == PROMPT
    assert again.setups["default"].setup.analyst.turn_limit is None
    assert version_of(again, "default") == at_start
    # Sealed before the dbt engineer had a model of its own: it ran on model_id.
    older = {name: model for name, model in record["models"].items() if name != "dbt_model_id"}
    one = {"models": older, "setups": ["default"], "runs": [r for r in record["runs"] if r["setup"] == "default"]}
    planned = load_plan("guide", place / "experiments", setups=place / "setups", cases=place / "cases",
                        runs=place / "runs", sealed={**record, **one}).setups
    assert planned["default"].used["content"]["agents"]["dbt_engineer"]["model"] == DEFAULT_MODEL


@pytest.mark.when("you use a patch without naming a commit")
def test_a_patch_without_a_commit_gets_the_one_it_was_applied_to(place, repo):
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    (place / "setups" / "a.patch").write_text(
        "--- /dev/null\n+++ b/src/patched.py\n@@ -0,0 +1 @@\n+PATCHED = 1\n")
    (place / "setups" / "patched.yaml").write_text("code: {patch: a.patch}\n")
    write(place, setups=["patched"])

    plan = seal_it(place)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "later")

    assert experiment.load_code("patched", plan.folder / "setups")["commit"] == head
    assert version_of(reopen(place), "patched")["src/patched.py"] == b"PATCHED = 1\n"


@pytest.mark.when("the app's default models change during an experiment")
def test_run_and_part_take_a_setup_from_the_sealed_folder(place, repo, capsys, monkeypatch):
    write(place, setups="-", vary={"agents.analyst.remove_tools": ["default", ["plot_guide"]]})
    whole = seal_it(place)
    for name in whole.setups:
        assert running.run_case("shop", paid=False, max_cost=0.75, runs=place / "runs", scores=place / "scores",
                                spending=place / "spending.json", setup_name=name, cases=place / "cases",
                                setups=whole.folder / "setups") == 0
    out = capsys.readouterr().out
    assert "plot_guide" in out and "this version's src/, not today's code" in out

    write(place, part_plan(str(source_run(place))), name="part")
    plan = seal_it(place, "part")
    # The app's own model may change later: the sealed setups name the one they started with.
    monkeypatch.setattr(running, "DEFAULT_MODEL", CHEAPER)
    plan = reopen(place, "part")
    for setup in plan.setups:
        assert plan.setups[setup].used["content"]["agents"]["analyst"]["model"] == DEFAULT_MODEL
        assert run_part(str(plan.runs[0].source), start=plan.start, stop=plan.stop, paid=False,
                        runs=place / "runs", scores=place / "scores", spending=place / "spending.json",
                        allow=plan.allow["shop", setup], setup_name=setup, setups=plan.folder / "setups") == 0
    assert "Nothing has been run" in capsys.readouterr().out


@pytest.mark.parametrize("change, message", [
    ("file", "has changed since it was sealed"),
    ("source", "the source run of case shop, .* is gone or has changed"),
    ("case", "case 'shop' is gone or has changed"),
])
def test_a_sealed_series_refuses_what_has_changed(place, repo, change, message):
    folder = source_run(place)
    write(place, part_plan(str(folder), **{"from": "plan"}))
    seal_it(place)
    assert reopen(place)

    if change == "file":
        with (place / "experiments" / "guide.yaml").open("a") as stream:
            stream.write("\n")
    elif change == "source":
        with connect(folder / "modellm.duckdb") as con:
            con.execute("INSERT INTO raw.a VALUES (2)")
    else:
        (place / "cases" / "shop" / "a.csv").write_text("id,n\n1,3\n")

    with pytest.raises(ValueError, match=message):
        reopen(place)


@pytest.mark.parametrize("other", ["the same", "another commit", "a patch"])
def test_a_sealed_plan_and_its_comparison_say_which_code_each_setup_runs(place, repo, capsys, other):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "clean")
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    earlier = git(repo, "rev-parse", "HEAD~1").decode().strip()
    (place / "setups" / "a.patch").write_text(
        "--- /dev/null\n+++ b/src/patched.py\n@@ -0,0 +1 @@\n+PATCHED = 1\n")
    code = {"the same": f"commit: {head}", "another commit": f"commit: {earlier}", "a patch": "patch: a.patch"}
    (place / "setups" / "named.yaml").write_text(f"code: {{{code[other]}}}\n")
    write(place, setups=["default", "named"])
    seal_it(place)
    (place / "setups" / "named.yaml").unlink()
    capsys.readouterr()

    assert command(place) == 0
    plan_said = capsys.readouterr().out
    (place / "experiments" / "guide.yaml").write_text("question: another\n")
    assert main(["compare-experiment", "guide"], place / "scores", place / "runs",
                experiments=place / "experiments", cases=place / "cases", series=place / "series") == 0
    compared = capsys.readouterr().out

    for out in (plan_said, compared):
        differ = out[out.index("Baseline: default"):out.index("Code: ")]
        assert "  nothing differs from the app's default" in differ and "default (baseline" not in differ
        if other == "the same":
            assert f"Code: every setup, the baseline too, runs commit {head[:12]}, with no patch." in out
            assert "versions differ" not in out
            continue
        assert "Code: the versions differ, so a difference in results may come from anything between them." in out
        assert f"  default (baseline): commit {head[:12]}, with no patch" in out
        theirs = (f"commit {earlier[:12]}, with no patch" if other == "another commit"
                  else f"commit {head[:12]}, patched (patch sha256 ")
        assert f"  named: {theirs}" in out


@pytest.mark.when("part-runs' permissions change")
def test_part_takes_a_recorded_source_with_what_the_sealed_plan_allows(place, repo):
    """The source was made before the code was fixed, so `part` alone would refuse it as another setup."""
    settings = running.run_settings(place / "runs", running.MAX_COST_USD)
    plain = experiment.setup_record("default", experiment.load_setup("default", place / "setups"), settings)
    write(place, part_plan(str(source_run(place, setup=plain["content"])), setups=["default"], allow="-"))

    plan = seal_it(place)

    assert plan.allow["shop", "default"] == ("other-setup",)

    def start(allow):
        return run_part(str(plan.runs[0].source), start=plan.start, stop=plan.stop, paid=False, runs=place / "runs",
                        scores=place / "scores", spending=place / "spending.json", allow=allow,
                        setup_name="default", setups=plan.folder / "setups")

    with pytest.raises(ValueError, match="add --allow other-setup"):
        start(())
    assert start(plan.allow["shop", "default"]) == 0
