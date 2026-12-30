"""The owner's conclusions and the list of experiments. Experiments are sealed for real over invented cases, their
journal and records written by hand. No model is called."""

import json
from types import SimpleNamespace

import pytest
import yaml

from evaluation import compare, conclusion
from evaluation.__main__ import main
from evaluation.conclusion import read_conclusions
from evaluation.experiment import PlannedRun
from evaluation.series import FAILED, FINISHED, LOST

from .test_compare import NAMED, record
from .test_experiment import offline, place, repo, seal_it, source_run, write  # noqa: F401  (fixtures)


def call(place, capsys, *arguments):
    code = main([*arguments], place / "scores", runs=place / "runs", experiments=place / "experiments",
                cases=place / "cases", series=place / "series", setups=place / "setups",
                briefs=place / "briefs", spending=place / "spending.json")
    output = capsys.readouterr()
    return code, output.out, output.err


def conclude(place, capsys, setup="no_guide", verdict="adopt", reason="It draws what was asked"):
    return call(place, capsys, "conclude-experiment", "guide", setup, verdict, "--reason", reason)


def ran(place, plan, *, outcomes=None, charts=None, case_set="open"):
    """A journal and records for the sealed plan. `outcomes` by place; None there leaves the run not made."""
    entries = []
    for at, run in enumerate(plan.runs):
        outcome = (outcomes or {}).get(at, FINISHED)
        if outcome is None:
            continue
        run_id = f"{plan.name}_{at}"
        folder = place / "runs" / run_id
        folder.mkdir()
        drawn = (charts or {}).get(run.setup, "pp")
        (folder / "result.json").write_text(json.dumps(record(run_id, outcome, "" if outcome != FINISHED else drawn)))
        (folder / "evaluation.json").write_text(json.dumps({"case": {"name": run.case, "set": case_set}}))
        entries.append({"place": at, "run_id": run_id, "limit_usd": 0.75, "outcome": outcome, "why": "",
                        "started_at_utc": "2026-03-01T12:00:00+00:00"})
    (plan.folder / "journal.json").write_text(json.dumps({"runs": entries}))


def sealed_and_run(place, capsys, **given):
    write(place, evaluators=list(NAMED))
    plan = seal_it(place)
    ran(place, plan, **given)
    assert call(place, capsys, "score-experiment", "guide")[0] == 0
    return plan


def test_a_changed_conclusion_keeps_the_earlier_one(place, repo, capsys):
    plan = sealed_and_run(place, capsys)
    conclude(place, capsys, verdict="adopt", reason="First thoughts")

    code, out, _ = conclude(place, capsys, verdict="reject", reason="Read the pages")

    assert code == 0 and [one["verdict"] for one in read_conclusions(plan.folder)] == ["adopt", "reject"]
    assert out.index("no_guide: reject (") < out.index("Earlier: adopt (") and "First thoughts" in out
    out = call(place, capsys, "list-experiments")[1]
    assert "no_guide: reject (" in out and "Read the pages" in out and "First thoughts" not in out


@pytest.mark.when("conclusions are reworked")
def test_an_unfinished_series_says_what_was_unfinished(place, repo, capsys):
    sealed_and_run(place, capsys, outcomes={1: None, 2: LOST})

    code, out, _ = conclude(place, capsys, verdict="not-proven")

    assert code == 0 and "Unfinished when recorded:" in out
    assert "shop, no_guide, repeat 1: not made" in out and "depot, no_guide, repeat 1: lost" in out
    assert "Rests on 2 run(s)" in out


def test_uncommitted_code_and_open_cases_are_lacking(place, repo, capsys):
    sealed_and_run(place, capsys)

    out = conclude(place, capsys)[1]

    assert "committed code: the version run by default and no_guide has a patch" in out
    assert "unseen cases: 0 of 1 target cases are known to be sealed" in out and "the whole chain" not in out


def test_a_part_run_is_a_lead(place, repo, capsys):
    cases = {"target": [{"case": "shop", "source": str(source_run(place))}],
             "guard": [{"case": "depot", "source": str(source_run(place, "261201_0900_bbbbbbbbbbbb", "depot"))}]}
    write(place, evaluators=list(NAMED), cases=cases, **{"from": "models", "allow": ["unrecorded-setup"]})
    plan = seal_it(place)
    ran(place, plan, case_set="sealed")

    out = conclude(place, capsys)[1]

    assert "the whole chain: these runs started at models and stopped after page, so this is a lead" in out
    assert "unseen cases" not in out and "not scored, or in error" in out


@pytest.mark.when("the list is reworked")
def test_the_list(place, repo, capsys):
    assert "No experiments" in call(place, capsys, "list-experiments")[1]
    write(place, name="done", evaluators=list(NAMED))
    ran(place, seal_it(place, "done"), outcomes={0: FAILED})
    write(place, name="halfway")
    ran(place, seal_it(place, "halfway"), outcomes={3: None})
    write(place, name="waiting", question="Not yet asked?")
    (place / "experiments" / "broken.yaml").write_text(yaml.safe_dump({"colour": "red"}))
    write(place, name="torn")
    (seal_it(place, "torn").folder / "series.json").write_text("{")
    (place / "series" / ".cut-off").mkdir()

    code, out, _ = call(place, capsys, "list-experiments")

    assert code == 0 and ".cut-off" not in out
    assert "done: finished, 4 runs planned; 1 failed by FactFlow" in out
    assert "halfway: unfinished, 1 of 4 runs left" in out and "waiting: not started (4 runs planned)" in out
    assert "Question: Not yet asked?" in out and "no_guide: no conclusion" in out
    assert "Cost: USD 0.40 of a cap of USD 2.00" in out and "Cost: USD 0.00" in out
    assert "broken: can't be read" in out and "unknown key: colour" in out and "torn: can't be read" in out


@pytest.mark.when("that wording changes")
@pytest.mark.parametrize("values, said", [
    ([(0, 1)] * 6, ""),
    ([(1, 0)] * 6, "Good results on the target cases went DOWN, beyond luck (6 compared): they show no improvement."),
    ([(0, 1)] * 6 + [(1, None)] * 2,
     "Luck was ruled out for good results on 6 of 8 target cases only: the others couldn't be compared."),
    ([(0, 1), (1, None)], "Luck wasn't ruled out for good results on the target cases (1 of 2 target cases compared)."),
])
def test_what_is_said_of_luck(monkeypatch, values, said):
    """`values` has (baseline, setup) good results for each target case."""
    planned = [PlannedRun(f"c{at}", "target", None, name, 1) for at in range(len(values)) for name in ("old", "new")]
    found = {(f"c{at}", name, 1): value for at, pair in enumerate(values) for name, value in zip(("old", "new"), pair)}
    monkeypatch.setattr(compare, "_measures", lambda plan, methods: [compare.Measure(compare.GOOD_RESULT, "share",
                                                                                     found)])

    assert conclusion._luck(SimpleNamespace(runs=planned, baseline="old"), "new", []) == said


@pytest.mark.parametrize("sealed_cases, said", [(("shop",), "1 of 2"), (("shop", "depot"), None)])
def test_every_target_case_has_to_be_sealed(place, repo, capsys, sealed_cases, said):
    write(place, evaluators=list(NAMED), cases={"target": [{"case": "shop"}, {"case": "depot"}]})
    plan = seal_it(place)
    ran(place, plan)
    for at, run in enumerate(plan.runs):
        case_set = "sealed" if run.case in sealed_cases else "open"
        (place / "runs" / f"guide_{at}" / "evaluation.json").write_text(
            json.dumps({"case": {"name": run.case, "set": case_set}}))

    out = conclude(place, capsys)[1]

    if said:
        assert f"unseen cases: {said} target cases are known to be sealed" in out
    else:
        assert "unseen cases" not in out


@pytest.mark.when("you replace a tool or use an acting check")
@pytest.mark.parametrize("setup", ["default", "no_guide"])
def test_what_is_kept_in_evaluation_is_not_taken_for_committed(place, repo, capsys, setup):
    plan = sealed_and_run(place, capsys)
    path = plan.folder / "series.json"
    record = json.loads(path.read_text())
    record["differs"][setup] = {"checks.charts": "a_check",
                                "analyst.replace_tools.query_data": "file sha256 abc, evaluation.tool:build",
                                "analyst.replace_tools.plot_guide": "file sha256 abc, src.agents:build"}
    path.write_text(json.dumps(record))

    conclude(place, capsys)

    lacks = read_conclusions(plan.folder)[0]["lacks"]
    assert ("committed code: what is kept in evaluation/ isn't checked for being committed, and "
            f"{setup} uses acting check a_check, replaced tool evaluation.tool:build") in lacks
