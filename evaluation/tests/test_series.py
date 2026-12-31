"""Running an experiment: its order, its cap, going on after any stop, and what is lost or failed.

Most tests put a quick stand-in where `run` is, which keeps the journal's hook and the running total. A few go all
the way through a fixed version of a temporary repository, whose agents are stand-ins. No model is ever called.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

from evaluation import code_version, experiment, running, series
from evaluation.__main__ import main
from evaluation.experiment import seal
from evaluation.spending import counted
from evaluation.tests.test_code_version import git, stand_ins
from evaluation.tests.test_experiment import offline, place, source_run, write  # noqa: F401
from src.workspace import RunWorkspace, atomic_json

HERE = Path(__file__).parents[2]
PLAN = {"question": "Does it?", "cap_usd": 20.0, "setups": ["default", "no_guide"],
        "cases": {"target": [{"case": "shop"}], "guard": [{"case": "depot"}]}}
ORDER = [("shop", "default"), ("shop", "no_guide"), ("depot", "no_guide"), ("depot", "default")]


def build_query_tool(holder):
    """A replacement tool that lives in evaluation/."""
    from strands import tool

    @tool
    def query_data(sql: str) -> str:
        """Query."""
        return sql

    return query_data


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """A repository that stands for this one, with stand-in agents."""
    repo = tmp_path_factory.mktemp("made")
    shutil.copytree(HERE / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("app.py", "pyproject.toml", "uv.lock"):
        shutil.copyfile(HERE / name, repo / name)
    (repo / "src" / "agents.py").write_text((repo / "src" / "agents.py").read_text() + stand_ins())
    (repo / ".gitignore").write_text("__pycache__/\n")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "stand-ins")
    return repo


@pytest.fixture(autouse=True)
def apart(monkeypatch, tmp_path, made):
    """The versions come from the temporary repository, and no run looks at this one's Git."""
    monkeypatch.setattr(code_version, "REPO", made)
    monkeypatch.setattr(running, "code_state", lambda *args, **kwargs: {"commit": None, "patch": None,
                                                                        "untracked": []})
    for name, value in {"AWS_EC2_METADATA_DISABLED": "true", "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
                        "AWS_CONFIG_FILE": str(tmp_path / "none"), "TEST_MARKER": str(tmp_path / "marker"),
                        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "none")}.items():
        monkeypatch.setenv(name, value)


def command(place, *more):
    return main(["experiment", "guide", *more], place / "scores", place / "runs", setups=place / "setups",
                experiments=place / "experiments", cases=place / "cases", series=place / "series",
                spending=place / "spending.json")


def paid(place):
    return command(place, "--paid")


def journal(place) -> list[dict]:
    return series.read_journal(place / "series" / "guide")


def record(how: str) -> dict:
    """A run's record as it ends. `ok` cost USD 0.20; `failed` is FactFlow's; `lost` is the provider's."""
    usage = {"agents": [{"estimated_cost_usd": 0.2}], "total": {"usage_status": "reported",
                                                                "estimated_cost_usd": 0.2, "model_calls": 1}}
    found = {"status": "complete", "usage": usage, "events": [],
             "runtime_budget": {"internal_model_calls": 1, "usage_unknown": False}}
    if how == "failed":
        found |= {"status": "failed", "error": "ValueError: ConceptualPlan validation failed"}
    if how == "lost":
        found |= {"status": "failed", "error": "NoCredentialsError: Unable to locate credentials"}
    return found


def fake_run(script=(), *, stop_at=None, stop=None):
    """Stands where `run_case` does. Each call takes the next of `script`, then `ok`. `stop` is called at the
    point `stop_at` of the first run."""
    script, calls = list(script), []

    def at(point):
        if point == stop_at and len(calls) == 1:
            stop()

    def run(name, *, setup_name, runs, spending, entered, series, max_cost, **more):
        how = script.pop(0) if script else "ok"
        calls.append((name, setup_name, series["repeat"], series["attempt"]))
        workspace = RunWorkspace.create(Path(runs))
        if how == "no start":
            raise ValueError("The case can't be read")
        at("before the journal")
        entered(workspace.run_id)
        at("after the journal")
        with counted(spending, workspace, max_cost):
            if how == "running":
                atomic_json(workspace.result_path, {"status": "running", "events": []})
                raise OSError("broke")
            atomic_json(workspace.result_path, {"status": "running", "events": []})
            at("during the run")
            atomic_json(workspace.result_path, {"run_id": workspace.run_id, **record(how)})
        at("after the run")
        if how == "crash":
            raise RuntimeError("an evaluator crashed")
        at("during scoring")
        return 0

    run.calls = calls
    return run


def unprobed(put):
    """Sealing tries each setup in the version's own process. The stand-in run needs no version, so that is left
    out, to keep these tests quick."""
    put(code_version.Version, "check", lambda *args, **kwargs: None)


@pytest.fixture
def fake(monkeypatch):
    unprobed(monkeypatch.setattr)

    def put(*args, **kwargs):
        run = fake_run(*args, **kwargs)
        monkeypatch.setattr(series, "run_case", run)
        return run

    return put


def outcomes(place) -> list[tuple]:
    return [(entry["place"], entry["outcome"]) for entry in journal(place)]


def test_an_experiment_hands_each_run_its_sealed_evaluators(place, fake, monkeypatch):
    write(place, {**PLAN, "evaluators": ["requested_chart"]})
    run, given = fake(), []
    monkeypatch.setattr(series, "run_case",
                        lambda name, **more: given.append(more["also"]) or run(name, **more))

    assert paid(place) == 0
    assert given == [[("charts", "requested_chart")]] * 4


def test_paid_runs_the_sealed_order_once(place, fake, capsys):
    write(place, PLAN)
    run = fake()
    for abbreviated in ("--pai", "--pa"):
        with pytest.raises(SystemExit):
            command(place, abbreviated)
    assert command(place) == 0 and not run.calls and not (place / "series").exists()
    capsys.readouterr()

    assert paid(place) == 0

    out = capsys.readouterr().out
    assert [call[:2] for call in run.calls] == ORDER
    assert outcomes(place) == [(at, "finished") for at in range(4)]
    assert out.count("Spent so far:") == 1
    assert "4 runs planned, 4 still to make. Cap USD 20.00, spent by this experiment USD 0.00." in out
    assert "4 finished, 0 failed, 0 lost; of 4 planned, 0 not started" in out
    assert "Spent by this experiment: USD 0.80 of its cap of USD 20.00, USD 19.20 left." in out
    assert all(entry["run_id"] in out for entry in journal(place))

    assert paid(place) == 0 and len(run.calls) == 4
    capsys.readouterr()
    assert command(place) == 0
    text = capsys.readouterr().out
    assert "So far:" in text and "4 finished" in text and "Nothing has been run" not in text


def test_the_cap_lets_a_run_start_only_while_its_limit_is_left(place, fake, capsys):
    write(place, PLAN, cap_usd=1.0)
    run = fake()

    assert paid(place) == 0

    out = capsys.readouterr().out
    assert len(run.calls) == 2  # 1.00, then 0.80 left; 0.60 is less than a run's limit.
    assert "Stopped at the cap: USD 0.60 is left" in out and "2 run(s) left to do" in out
    assert "not started: depot, no_guide, repeat 1" in out
    assert paid(place) == 0 and len(run.calls) == 2


def test_a_lost_run_counts_against_the_cap_at_what_it_may_have_cost(place, fake):
    write(place, PLAN, cap_usd=1.6)
    run = fake(["running", "running"])

    assert paid(place) == 1  # Two in a row: paused, with USD 1.50 counted.
    assert paid(place) == 0 and len(run.calls) == 2


def check_no_run_twice(place, calls_made: int):
    """Every place ends finished, and none ran again after a run that wasn't lost."""
    for at in range(4):
        there = [entry["outcome"] for entry in journal(place) if entry["place"] == at]
        assert there[-1] == "finished" and set(there[:-1]) <= {"lost"} and len(there) <= 2
    assert len(journal(place)) == calls_made


# Where the first run is stopped, and what its place then holds.
STOPS = {"before the journal": [], "after the journal": ["lost"], "during the run": ["lost"],
         "after the run": ["finished"], "during scoring": ["finished"]}


@pytest.mark.parametrize("point", ["during the run", "after the run"])
def test_ctrl_c_at_each_step_and_going_on(place, fake, capsys, point):
    def interrupt():
        raise KeyboardInterrupt

    write(place, PLAN)
    run = fake(stop_at=point, stop=interrupt)

    assert paid(place) == 130

    assert [entry["outcome"] for entry in journal(place)] == STOPS[point]
    assert "Stopped with Ctrl-C." in capsys.readouterr().out and len(run.calls) == 1
    assert paid(place) == 0
    check_no_run_twice(place, 4 + STOPS[point].count("lost"))
    assert len(run.calls) == 4 + (STOPS[point] != ["finished"])


KILLED = """
import os, signal, sys
from pathlib import Path
from evaluation import code_version, series
from evaluation.tests import test_series as tests
place = Path(sys.argv[1])
code_version.REPO = Path(sys.argv[2])
tests.unprobed(setattr)
def stop():
    if sys.argv[3] == "wait":
        (place / "waiting").touch()
        signal.pause()
    os.kill(os.getpid(), signal.SIGKILL)
point = sys.argv[4]
series.run_case = tests.fake_run(stop_at=point, stop=stop)
if point == "before the end entry":
    series._end = lambda *args, **kwargs: stop()
tests.paid(place)
"""


def process(place, made, how, point):
    return subprocess.Popen([sys.executable, "-c", KILLED, str(place), str(made), how, point], cwd=HERE,
                            stdout=subprocess.DEVNULL)


@pytest.mark.when("the journal's order of writing changes")
@pytest.mark.parametrize("point", [*STOPS, "before the end entry"])
def test_a_killed_process_at_each_step_and_going_on(place, made, fake, point):
    write(place, PLAN)
    assert process(place, made, "kill", point).wait(120) == -signal.SIGKILL
    there = STOPS.get(point, ["finished"])
    assert [entry["outcome"] for entry in journal(place)] == [None] * len(there)
    run = fake()

    assert paid(place) == 0

    assert [entry["outcome"] for entry in journal(place) if entry["place"] == 0] == (
        [*there, "finished"] if there != ["finished"] else there)
    check_no_run_twice(place, 4 + there.count("lost"))
    assert len(run.calls) == 4 - (there == ["finished"])


@pytest.mark.when("the lock changes, or you run experiments from two terminals")
def test_a_second_process_is_refused_while_one_runs(place, made, fake, capsys):
    write(place, PLAN)
    first = process(place, made, "wait", "during the run")
    try:
        deadline = time.monotonic() + 120
        while not (place / "waiting").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        run = fake()
        assert paid(place) == 1
        assert "Another process is running this experiment" in capsys.readouterr().err
        assert not run.calls and len(journal(place)) == 1
    finally:
        first.kill()
        first.wait()
    assert paid(place) == 0  # The lock went with the process.
    check_no_run_twice(place, 5)


def test_a_place_lost_twice_is_missing_and_failed_runs_are_never_repeated(place, fake, capsys):
    write(place, PLAN)
    run = fake(["lost", "failed", "ok", "ok", "lost"])

    assert paid(place) == 0

    out = capsys.readouterr().out
    assert len(run.calls) == 5 and "1 missing" in out
    assert "MISSING, lost twice: shop, default, repeat 1" in out
    assert paid(place) == 0 and len(run.calls) == 5


def stopping(monkeypatch, script):
    """Runs as `script` says: "ctrl-c" stops one as it starts, anything else is as `fake_run` has it."""
    unprobed(monkeypatch.setattr)
    script = list(script)

    def interrupt():
        raise KeyboardInterrupt

    def run(*args, **kwargs):
        how = script.pop(0) if script else "ok"
        one = (fake_run(stop_at="during the run", stop=interrupt) if how == "ctrl-c" else fake_run([how]))
        return one(*args, **kwargs)

    monkeypatch.setattr(series, "run_case", run)


@pytest.mark.when("the rule for repeats changes")
def test_stopping_a_run_with_ctrl_c_does_not_use_up_its_repeat(place, monkeypatch, capsys):
    write(place, PLAN)
    stopping(monkeypatch, ["ctrl-c"] * 3)

    for _ in range(3):
        assert paid(place) == 130
    out = capsys.readouterr().out
    assert "made again as you stopped it" in out and "0 missing" in out and "MISSING" not in out
    assert ": stopped by you: " in out and "to be made again: shop, default, repeat 1" in out
    assert "Spent by this experiment: USD 0.00" not in out  # Each counts in the money.
    assert paid(place) == 0

    assert [(entry["outcome"], entry.get("stopped_by_you", False)) for entry in journal(place)
            if entry["place"] == 0] == [*[("lost", True)] * 3, ("finished", False)]
    assert outcomes(place)[3:] == [(at, "finished") for at in range(4)]


@pytest.mark.when("the rule for pauses or crashes changes")
def test_two_lost_in_a_row_pause_and_going_on_follows_the_sealed_order(place, fake, capsys):
    write(place, PLAN)
    run = fake(["ok", "lost", "lost"])

    assert paid(place) == 1

    out = capsys.readouterr().out
    assert len(run.calls) == 3 and "Paused: 2 runs in a row were lost" in out
    assert "To go on, give the same command again." in out
    assert paid(place) == 0
    assert [call[:2] for call in run.calls[3:]] == [ORDER[1], ORDER[2], ORDER[3]]


@pytest.mark.when("the loop is reworked")
def test_a_run_that_raises_does_not_stop_the_rest(place, fake, capsys):
    write(place, PLAN)
    run = fake(["crash", "no start", "failed"])

    assert paid(place) == 1

    out = capsys.readouterr().out
    assert len(run.calls) == 4 and outcomes(place) == [(0, "finished"), (2, "failed"), (3, "finished")]
    assert "an evaluator crashed" in out and "couldn't be started" in out and "1 not started" in out
    assert paid(place) == 0 and len(run.calls) == 5  # Never entered, so it is still to be made.


@pytest.mark.when("the journal's form changes")
def test_a_journal_that_cannot_be_written_or_read_starts_no_run(place, fake, capsys, monkeypatch):
    write(place, PLAN)
    run = fake()

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(series, "atomic_json", full)
    assert paid(place) == 1
    assert len(run.calls) == 1 and not journal(place) and "journal" in capsys.readouterr().out
    assert not (place / "spending.json").exists()  # Stopped before the run.

    (place / "series" / "guide" / "journal.json").write_text("{")
    assert paid(place) == 1 and len(run.calls) == 1
    assert "can't be read" in capsys.readouterr().err


def call(kind, category=None, message="", stage="analytical interpretation"):
    return {"kind": kind, "stage": stage, "message": message, "detail": {"category": category} if category else {}}


def failed(error, *events, **more):
    return {"status": "failed", "error": error, "events": list(events), **more}


DROPPED = "EventLoopException: Connection was closed"
CHART = "visualisation generation"
SKIPPED = [{"status": "skipped", "error": DROPPED}]


@pytest.mark.parametrize("found, outcome", [
    (None, "lost"),  # No record.
    (failed(DROPPED, call("model_failure", "transport", DROPPED)), "lost"),
    (failed("ClientError: An error occurred (ExpiredTokenException) when calling the Converse operation"), "lost"),
    ({"status": "complete", "plot_attempts": SKIPPED,
      "events": [call("model_failure", "transport", DROPPED, CHART)]}, "lost"),
    (failed("RunBudgetExceededError: Reported model cost budget exhausted"), "failed"),
    # A dropped call that was made good doesn't end a run.
    (failed("ValueError: rejected", call("model_failure", "transport", DROPPED), call("model_call")), "failed"),
    # What a dbt build quotes from the data isn't the machine's.
    (failed("ValueError: dbt validation failed after 2 repairs: value 'No space left on device' is no number"),
     "failed"),
    # The refusal that follows an unknown usage is laid to the call that failed first.
    (failed("RunBudgetExceededError: Cannot continue: provider usage or pricing unavailable",
            call("model_failure", "invocation", "ContextWindowOverflowException: too long")), "failed"),
])
def test_lost_or_failed_is_told_from_the_record(tmp_path, found, outcome):
    if found is not None:
        (tmp_path / "result.json").write_text(json.dumps(found))
    assert series.judge(tmp_path / "result.json")[0] == outcome


@pytest.mark.when("you replace a tool in an experiment")
def test_a_replaced_tool_is_taken_from_evaluation_and_refused_from_elsewhere(place, monkeypatch, capsys):
    (place / "setups" / "tooled.yaml").write_text("agents:\n  analyst:\n    replace_tools: "
                                                  "{query_data: 'evaluation.tests.test_series:build_query_tool'}\n")
    write(place, PLAN, setups=["tooled"])
    # Sealing tries the setup in the version's own process, which loads today's evaluation/ for it.
    assert seal("guide", place / "experiments", series=place / "series", setups=place / "setups",
                cases=place / "cases", runs=place / "runs")

    (place / "away_tool.py").write_text("from evaluation.tests.test_series import build_query_tool\n")
    monkeypatch.syspath_prepend(str(place))
    (place / "setups" / "tooled.yaml").write_text(
        "agents:\n  analyst:\n    replace_tools: {query_data: 'away_tool:build_query_tool'}\n")
    write(place, PLAN, name="other", setups=["tooled"])
    with pytest.raises(ValueError, match="must be in evaluation/ or src/"):
        experiment.load_plan("other", place / "experiments", setups=place / "setups", cases=place / "cases",
                             runs=place / "runs")


# All the way through a fixed version of the code.

def experiments_seen(monkeypatch) -> list[tuple]:
    seen = []
    monkeypatch.setattr(running, "configure_langfuse", lambda: None)  # Langfuse stays off.

    def watch(start, *, name, metadata, case, without, dataset):
        seen.append((name, case["name"], metadata))
        return start(), None

    monkeypatch.setattr(running, "run_as_experiment", watch)
    return seen


def test_part_runs_use_one_version_and_a_dead_process_is_a_lost_run(place, made, tmp_path, monkeypatch, capfd):
    source = source_run(place)
    atomic_json(source / "evaluation.json", {"case": {
        "name": "shop", "files": [], "request": "Count them", "data_level": "D1", "request_level": "R1",
        "strains": [], "set": "open", "why": "A test", "facts": None}})
    write(place, {"question": "Does it?", "cap_usd": 5.0, "from": "intake", "to": "plan",
                  "setups": ["default", "short"],
                  "cases": {"target": [{"case": "shop", "source": str(source)}]}})
    (place / "setups" / "short.yaml").write_text("agents:\n  modeller: {turn_limit: 3}\n")
    seen = experiments_seen(monkeypatch)
    repo = tmp_path / "repo"
    shutil.copytree(made, repo)
    monkeypatch.setattr(code_version, "REPO", repo)
    real, entered_first = code_version.Version.run, []

    def version_run(self, settings, used, workspace, *args, **kwargs):
        entered_first.append(workspace.run_id in [entry["run_id"] for entry in journal(place)])
        state = real(self, settings, used, workspace, *args, **kwargs)
        if len(entered_first) == 1:  # The code moves on between the runs.
            (repo / "src" / "agents.py").write_text("raise RuntimeError('edited')\n")
            (repo / "src" / "added_later.py").write_text("LATER = 1\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "later")
        return state

    monkeypatch.setattr(code_version.Version, "run", version_run)

    def kill_first():
        marker = tmp_path / "marker"
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not (marker.is_file() and marker.read_text().endswith("\n")):
            time.sleep(0.05)
        os.environ.pop("TEST_HANG")
        os.kill(json.loads(marker.read_text().splitlines()[0])["pid"], signal.SIGKILL)

    monkeypatch.setenv("TEST_HANG", "1")
    threading.Thread(target=kill_first, daemon=True).start()

    code = paid(place)
    assert code == 0, capfd.readouterr().out

    entries = journal(place)
    assert [(entry["setup"], entry["attempt"], entry["outcome"]) for entry in entries] == [
        ("default", 1, "lost"), ("short", 1, "failed"), ("default", 2, "failed")]
    # The invented source doesn't fit the stand-in's plan. That it was the stand-in shows the later runs didn't
    # take the edited code, which raises on import.
    assert all("Unknown source teams" in entry["why"] for entry in entries[1:])
    assert entered_first == [True, True, True]
    assert "its process died" in entries[0]["why"]
    was = [json.loads((place / "runs" / entry["run_id"] / "evaluation.json").read_text()) for entry in entries]
    assert len({one["commit"] for one in was}) == 1
    assert was[2]["series"] == {"experiment": "guide", "setup": "default", "repeat": 1, "attempt": 2}
    assert [(name, case) for name, case, _ in seen] == [
        ("guide default r1", "shop"), ("guide short r1", "shop"), ("guide default r1", "shop")]
    assert [(metadata["series.attempt"], metadata["series.repeat"]) for _, _, metadata in seen] == [
        ("1", "1"), ("1", "1"), ("2", "1")]
    assert capfd.readouterr().out.count("Spent so far:") == 1


@pytest.mark.when("the app's own budget errors are reworded, which decides lost or failed")
def test_a_whole_run_that_reaches_its_cost_limit_is_failed_and_not_repeated(place, monkeypatch, capfd):
    monkeypatch.setattr(running, "configure_langfuse", lambda: None)
    shutil.copytree(HERE / "evaluation" / "cases" / "call_centre_two_tables",
                    place / "cases" / "call_centre_two_tables")
    write(place, {"question": "Does it?", "cap_usd": 2.0, "setups": ["default"],
                  "cases": {"target": [{"case": "call_centre_two_tables"}]}})
    monkeypatch.setenv("TEST_TOKENS", "10000000")

    code = paid(place)
    assert code == 0, capfd.readouterr().out
    assert paid(place) == 0

    [entry] = journal(place)
    assert entry["outcome"] == "failed" and "cost budget exhausted" in entry["why"]
