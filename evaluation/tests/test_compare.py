"""Comparing the setups of an experiment. Records and journal are written by hand over invented cases, and scored by
the attached evaluators. No model is called."""

import json
import random
import re
import shutil
import sys
from dataclasses import replace

import pytest

from evaluation import compare, conclusion
from evaluation.__main__ import main
from evaluation.compare import paired, permutation_p, t_critical
from evaluation.experiment import Plan, PlannedRun
from evaluation.judging import load_judge
from evaluation.scoring import load_evaluators, score
from evaluation.series import FAILED, FINISHED, LOST

from .test_experiment import PLAN, offline, place, repo, seal_it, write  # noqa: F401  (fixtures)
from .test_judging import PLAIN, judge  # noqa: F401  (fixture)
from .test_series_scores import made  # noqa: F401  (fixture)

NAMED = ("requested_chart",)


def record(run_id: str, outcome: str, charts: str, cost: float | None = 0.1) -> dict:
    """`charts` has a letter for each analysis: p drawn as asked, f drawn as something else, n none asked for."""
    analyses, attempts, drawn = [], [], []
    for at, letter in enumerate(charts):
        analyses.append({"title": f"T{at}", "requested_plot": None if letter == "n" else {"plot": "line"},
                         "dimensions": [{"field": "a", "role": "context"}], "measures": []})
        attempts.append({"title": f"T{at}", "status": "accepted", "plot": {"function": "bar" if letter == "f" else
                                                                           "line", "columns": {"x": "a"}}})
        drawn.append({"result_index": at, "title": f"T{at}", "file": f"chart_{at}.json"})
    tokens = {"input_tokens": 1000, "cache_read_tokens": 400, "output_tokens": 50}
    return {"run_id": run_id, "status": "failed" if outcome == FAILED else "complete",
            "analysis": {"analyses": analyses}, "plot_attempts": attempts, "charts": drawn or None,
            "analysis_attempts": [{"attempt": 1, "status": "rejected"}, {"attempt": 2, "status": "accepted"}],
            "usage": {"agents": [{"agent": "Analysis", "estimated_cost_usd": cost, "partial": False, **tokens}],
                      "total": {"usage_status": "reported", "estimated_cost_usd": cost, "model_calls": 2}}}


class Experiment:
    """A sealed experiment as compare reads it. `made` gives each case, per setup, its runs: the letters of
    `record`, FAILED or LOST, or None for a run not made."""

    def __init__(self, root, made: dict, *, guard=(), baseline="old", evaluators=NAMED, meta=None, days=None):
        self.runs, self.scores = root / "runs", root / "scores"
        folder = root / "series" / "invented"
        folder.mkdir(parents=True)
        self.runs.mkdir()
        setups = list(dict.fromkeys(setup for by in made.values() for setup in by))
        planned, entries = [], []
        for case, by in made.items():
            for setup, given in by.items():
                for repeat, what in enumerate(given, 1):
                    planned.append(PlannedRun(case, "guard" if case in guard else "target", None, setup, repeat))
                    if what is None:
                        continue
                    run_id = f"run_{len(entries)}"
                    outcome = what if what in (FAILED, LOST) else FINISHED
                    (self.runs / run_id).mkdir()
                    data = record(run_id, outcome, "" if what in (FAILED, LOST) else what)
                    (self.runs / run_id / "result.json").write_text(json.dumps(data))
                    if meta:
                        (self.runs / run_id / "evaluation.json").write_text(json.dumps({"case": meta[case]}))
                    day = (days or {}).get(setup, "2026-03-01")
                    entries.append({"place": len(planned) - 1, "run_id": run_id, "limit_usd": 0.75,
                                    "outcome": outcome, "why": "for a reason" if outcome != FINISHED else "",
                                    "started_at_utc": f"{day}T12:00:00+00:00"})
                    if outcome != LOST:
                        score(self.runs / run_id, self.scores)
        (folder / "journal.json").write_text(json.dumps({"runs": entries}))
        self.plan = Plan("invented", "Is the new one better?", "More charts as asked", "", "", 5.0, None, "page",
                         baseline, dict.fromkeys(setups), evaluators, tuple(planned), {}, (), (), {}, folder, "then")

    def text(self, changed=()) -> str:
        return compare.compare(self.plan, self.runs, self.scores, changed)


def both(*cases) -> dict:
    """Cases c1, c2, ... from (old runs, new runs)."""
    return {f"c{at}": {"old": old, "new": new} for at, (old, new) in enumerate(cases, 1)}


def part(text: str, first: str, then: str | None = None) -> str:
    found = text[text.index(first):]
    return found[:found.index(then, 1)] if then else found


def cases_by_case(text: str) -> str:
    return part(text, "  Case by case", "\nSetup: ")


def overall(text: str) -> str:
    return part(text, "  Overall:", "  Case by case")


# The statistics, against published tables and values worked out by hand.

@pytest.mark.parametrize("df, table", [(1, 12.706), (2, 4.303), (5, 2.571), (12, 2.179)])
def test_students_t_is_the_published_table(df, table):
    assert t_critical(df) == pytest.approx(table, abs=0.0006)


def test_paired_margin_comes_from_the_differences_case_by_case():
    # Differences 0.1, 0.2, 0.3: mean 0.2, deviation 0.1, so 4.303 * 0.1 / sqrt(3).
    result = paired([0.1, 0.2, 0.3])
    assert result.mean == pytest.approx(0.2) and result.margin == pytest.approx(0.2484, abs=0.0001)


@pytest.mark.parametrize("differences, p", [
    ([1] * 6, 2 / 64),
    ([3, 1], 2 / 4),  # Sums 4, 2, -2, -4; two reach 4.
    ([0, 0, 0], 1.0)])
def test_the_exact_permutation_test(differences, p):
    assert permutation_p(differences) == p


@pytest.mark.when("there are more than 16 cases")
def test_beyond_sixteen_cases_a_fixed_sample_is_taken():
    assert permutation_p([1] * 16) == 2 / 2 ** 16
    assert permutation_p([1] * 30) == pytest.approx(1 / 100_001)
    # 18 cases, 12 up and 6 down: |sum| >= 6 is 2 * (C(18,0..6)) of 2^18 = 2 * 31180 / 262144.
    mixed = [1] * 12 + [-1] * 6
    assert permutation_p(mixed) == pytest.approx(62360 / 262144, abs=0.005) == permutation_p(mixed)


def test_when_luck_counts_as_ruled_out():
    assert paired([1, 1, 1, 1, 1, 0.9]).ruled_out
    five = paired([1, 1, 1, 1, 0.9])
    assert five.margin < five.mean and five.p == 0.0625 and not five.ruled_out
    one = paired([1])
    assert one.margin is None and "only one case" in one.no_margin and not one.ruled_out
    # Every case moved alike: no margin, and the permutation test decides alone.
    alike = paired([0.5] * 8)
    assert alike.margin is None and "test alone decides" in alike.no_margin and alike.ruled_out
    assert paired([-0.5] * 6).ruled_out and not paired([0.5] * 5).ruled_out  # 6.25% with five.
    still = paired([0.0] * 8)
    assert "same amount" in still.no_margin and "alone" not in still.no_margin and not still.ruled_out
    # The permutation test alone isn't enough: the margin includes zero.
    wide = paired([1, 1, 1, 1, 1, 1, -6])
    assert wide.margin > abs(wide.mean) and not wide.ruled_out


@pytest.mark.when("the statistics change")
def test_two_identical_setups_are_seldom_told_apart():
    draw = random.Random(7)
    ruled, draws = 0, 0
    for cases in (6, 8, 12):
        for _ in range(700):
            chances = [draw.random() for _ in range(cases)]
            differences = [((draw.random() < c) + (draw.random() < c) - (draw.random() < c) - (draw.random() < c)) / 2
                           for c in chances]
            ruled += paired(differences).ruled_out
            draws += 1
    assert 0 < ruled / draws <= 0.05


# The comparison.

def test_a_planted_improvement_on_enough_cases(tmp_path):
    made = both(*[(["ff"], ["pp"])] * 6, *[(["pf"], ["pp"])] * 2)
    text = Experiment(tmp_path, made).text()

    said = overall(text)
    assert "requested_chart at charts: 12% -> 100%, difference +88 points on 8 cases" in said
    assert "good results: 0% -> 100%, difference +100 points on 8 cases" in said
    assert "permutation test 0.78%. LUCK RULED OUT." in said
    # Every case moved alike in good results: no margin, and the permutation test decided.
    assert ("no margin, as every case moved by the same amount, so the formula gives a margin of zero, and the "
            "permutation test alone decides; permutation test 0.78%. LUCK RULED OUT.") in said
    assert "2 comparison(s) were made at once" in text
    assert ("    requested_chart at charts:\n      c1\n        better: requested_chart at charts, good results 0% -> "
            "100%; requested_chart at charts 0% -> 100%") in cases_by_case(text)
    assert "Our own choices: Student's t" in text and "arXiv:2411.00640v1, adapted" in text
    assert text.index("Question:") < text.index("missing or not to be trusted") < text.index("Overall:") \
        < text.index("Case by case") < text.index("\nSetup: old (baseline)") < text.index("\nSetup: new")


def test_two_identical_setups(tmp_path):
    text = Experiment(tmp_path, both(*[(["pf", "pp"], ["pf", "pp"])] * 6)).text()

    assert "LUCK RULED OUT" not in text and "difference +0 points" in text and "±" not in text
    assert "unchanged: requested_chart at charts, good results 50%; requested_chart at charts 75%" in text
    assert "better:" not in text and "worse:" not in text and "  Nothing." in text


@pytest.mark.when("part-run comparisons are reworded")
def test_a_part_chain_comparison_says_which_code_made_each_source(tmp_path):
    experiment = Experiment(tmp_path, both((["pp"], ["pp"])))
    made_by = "The source of case c1, run run_x, was made by commit aaaaaaaaaaaa, patched."
    experiment.plan = replace(experiment.plan, start="models", stop="page", made_by=(made_by,),
                              allow={("c1", "new"): ("unrecorded-setup",)})

    text = experiment.text()

    assert made_by in text and "A setup's own code had no effect before models" in text
    assert "allows a source run that is: unrecorded-setup." in text


def test_a_guard_case_that_got_worse_comes_first_and_apart(tmp_path):
    made = both((["ff"], ["pp"]), (["pp"], ["pp"]), (["pp"], ["ff"]))
    text = Experiment(tmp_path, made, guard=("c2", "c3")).text()

    said = cases_by_case(text)
    guard = part(said, "Guard cases:")
    assert "Target cases:\n    requested_chart at charts:\n      c1\n        better:" in said
    assert guard.index("c3\n        worse: requested_chart at charts, good results 100% -> 0%") < guard.index(
        "c2\n        unchanged:")
    assert "Target cases:" in overall(text) and "Guard cases:" in overall(text)
    assert "With fewer than 6 cases no result could rule it out." in overall(text)


def test_a_setup_that_fails_on_the_hard_cases_does_not_look_better(tmp_path):
    made = both(*[(["pp"], ["pp"])] * 3, *[(["pf"], [FAILED])] * 3)
    text = Experiment(tmp_path, made).text()

    said = overall(text)
    assert "requested_chart at charts: 75% -> 50%, difference -25 points on 6 cases" in said
    assert "good results: 50% -> 50%" in said
    assert "c4\n        worse: requested_chart at charts 50% -> 0%" in text
    assert "Failed by FactFlow, so zero in every share: c4, new, repeat 1" in text
    table = part(text, "\nSetup: new", "How this was compared")
    assert "Good results: 3 of 6 runs" in table and "Cost for each good result, failed runs paid for: USD 0.2000" \
        in table


def test_what_is_missing_or_untrusted_is_said_and_never_counted(tmp_path, monkeypatch):
    made = both((["pp"], [LOST]), (["pp"], [None]), (["pp"], ["ff"]), (["nn"], ["pp"]), (["pp"], ["ff"]),
                (["pp"], ["ff"]))
    experiment = Experiment(tmp_path, made)
    ids = {(run.case, run.setup): f"run_{n}" for n, run in enumerate(r for r in experiment.plan.runs
                                                                     if r.case != "c2" or r.setup != "new")}
    (experiment.scores / f"{ids['c3', 'new']}.json").unlink()  # Not scored.
    (experiment.scores / f"{ids['c3', 'new']}.checks.json").unlink()
    for path in [experiment.scores / f"{ids['c5', 'new']}.json"]:  # An error.
        stored = json.loads(path.read_text())
        for one in stored:
            if one["name"] == "requested_chart":
                one.update(value="error", comment="KeyError: gone")
        path.write_text(json.dumps(stored))
    edited = experiment.runs / ids["c6", "new"] / "result.json"
    edited.write_text(json.dumps({**json.loads(edited.read_text()), "part_run": {
        "start": "intake", "stop": "page", "edits": [{"sha256": "abc"}]}}))

    text = experiment.text(["case 'c1' is gone or has changed"])

    said = part(text, "missing or not to be trusted", "== new")
    for line in ("Changed since the start: case 'c1' is gone", "Lost, so it counts as nothing: c1, new, repeat 1",
                 "Missing, not made: c2, new, repeat 1", "Unscored, not scored: requested_chart at charts: c3, new",
                 "Error: requested_chart at charts: c5, new, repeat 1", "[edited], so never counted as good or bad: c6"):
        assert line in said, line
    cases = cases_by_case(text)
    for case in ("c1", "c2", "c3", "c5", "c6"):
        assert f"{case}\n        can't tell: requested_chart at charts, good results" in cases, case
    assert "c4\n        can't tell: requested_chart at charts, good results (no usable score for old); requested_chart" in cases  # None asked.
    assert "good results: no case has a usable score on both sides" in overall(text)
    assert "requested_chart at charts: no case has a usable score on both sides" in overall(text)
    assert "Left out, with no usable score on one side: c1, c2, c3, c4, c5, c6" in overall(text)
    assert "Lost runs, apart from the above: 1" in text


def test_cant_tell_and_doesnt_apply_are_left_out_and_counted(tmp_path, monkeypatch):
    experiment = Experiment(tmp_path, both((["pp"], ["pn"]), (["pp"], ["nn"])),
                            evaluators=("requested_chart", "essential_visible"))

    text = experiment.text()

    table = part(text, "\nSetup: new", "How this was compared")
    assert "requested_chart at charts: made 1, kept 1 (100%); can't tell 0, doesn't apply 3" in table
    second = part(cases_by_case(text), "    c2\n", "comparison(s)")
    assert "requested_chart at charts, good results (no usable score for new)" in second  # No chart was asked for.
    assert "requested_chart at charts (no usable score for new)" in second


def test_unequal_repeats_give_each_case_its_mean(tmp_path):
    made = both((["pp"], ["pp", "ff", "pp"]), (["ff"], ["pp", "pp", "pp"]))
    text = Experiment(tmp_path, made).text()

    assert "Planned repeats: old 1, new 3" in text
    # Case means 1 and 0 against 2/3 and 1: not the pooled 1 of 2 against 5 of 6.
    assert "requested_chart at charts: 50% -> 83%, difference +33 points on 2 cases" in overall(text)
    assert "Steadiness: 1 of 2 cases good on every repeat (up to 3)" in text


@pytest.mark.when("that warning changes")
def test_the_warning_when_more_of_fewer_promises_are_kept(tmp_path):
    text = Experiment(tmp_path / "a", both((["ppff"], ["pnnn"]), (["ppff"], ["ppnn"]))).text()

    assert ("WARNING: requested_chart at charts: the share of promises kept went up (50% -> 100%) while fewer were "
            "made (8 -> 3 over a run of each case).") in text
    assert "WARNING" not in Experiment(tmp_path / "b", both((["ppff"], ["pppp"]))).text()
    assert "WARNING" not in Experiment(tmp_path / "c", both((["pp"], ["pn"]))).text()  # Fewer, but no larger share.


@pytest.mark.when("the cost or attempts table changes")
def test_the_table_of_a_setup(tmp_path):
    meta = {"c1": {"data_level": "D1", "request_level": "R1", "strains": []},
            "c2": {"data_level": "D2", "request_level": "R1", "strains": ["messy"]}}
    experiment = Experiment(tmp_path, both((["pp"], ["pp"]), (["ff"], ["pp"])), meta=meta,
                            days={"new": "2026-03-04"})
    unknown = experiment.runs / "run_1" / "result.json"
    data = json.loads(unknown.read_text())
    data["usage"]["total"] = {"usage_status": "partial", "estimated_cost_usd": None, "model_calls": 2}
    unknown.write_text(json.dumps(data))

    text = experiment.text()

    table = part(text, "\nSetup: new", "Good results by level")
    assert "Analyst: first attempt accepted in 0 of 2 runs; 2 retries in all" in table
    assert "Cost as billed: at least USD 0.2000 for 2 run(s)" in table and "isn't fully known" in table
    assert "Cost for each good result, failed runs paid for: at least USD 0.1000" in table
    assert "Tokens: input 2,000 (of them read from cache 800), output 100" in table
    levels = part(text, "Good results by level", "How this was compared")
    assert "data level D2: old 0 of 1, new 1 of 1" in levels and "strain messy: old 0 of 1" in levels
    assert "request level" not in levels
    assert "Different days: the runs of c1 were made on 2026-03-01, 2026-03-04" in text


def test_a_reads_that_cannot_be_used_is_not_loaded_and_the_other_scorers_keep_theirs(tmp_path, monkeypatch, judge):
    judge(PLAIN)
    monkeypatch.setattr(load_judge("stand_in"), "READS", "share", raising=False)  # A judge's is by kind.
    with pytest.raises(ValueError, match="a judge's READS is by kind"):
        load_judge("stand_in")
    experiment = Experiment(tmp_path, both((["pp"], ["ff"])))
    experiment.plan = replace(experiment.plan, methods=(("requested_chart", "evaluator", "charts"),
                                                        ("essential_visible", "evaluator", "charts"),
                                                        ("stand_in", "judge", "results")))
    own = r"(?m)^  essential_visible at charts:\n(?:    .*\n)+"  # Its block in each setup's table.
    before = re.findall(own, experiment.text())
    monkeypatch.setattr(sys.modules["evaluation.evaluators.requested_chart"], "READS", {"pass": "fine"})

    text = experiment.text()

    for name in ("requested_chart at charts", "stand_in at results"):
        assert f"Not loaded, so not compared: {name}: can't be loaded: ValueError" in text
    assert "not {'pass': 'fine'}" in text
    assert len(before) == 2 and re.findall(own, text) == before


@pytest.mark.when("a scoring method is added (E4)")
def test_a_method_that_says_nothing_of_good_is_shown_and_not_compared(tmp_path, monkeypatch):
    attached = {name: module for _, name, module in load_evaluators()}
    assert not hasattr(attached["unmatched_rows"], "READS")
    monkeypatch.delattr(attached["requested_chart"], "READS")

    text = Experiment(tmp_path, both((["pp"], ["ff"]))).text()

    assert "Nothing can be compared" in text and "requested_chart at charts: 2 fail" in text


def test_a_number_that_is_better_lower_leaves_failed_runs_out(tmp_path, monkeypatch):
    attached = {name: module for _, name, module in load_evaluators()}
    monkeypatch.setattr(attached["requested_chart"], "READS", "lower")

    def counted(run):
        yield "n", len(run.record["charts"] or []), ""

    monkeypatch.setattr(attached["requested_chart"], "evaluate", counted)

    text = Experiment(tmp_path, both((["pp", "pp"], ["p", FAILED]))).text()

    assert "requested_chart at charts (lower is better): 2 -> 1, difference -1 on 1 case" in text
    assert "better: requested_chart at charts 2 -> 1" in text


def test_a_judges_scores_are_shown_only_when_all_verdicts_are_in(made, monkeypatch):
    experiment = made(evaluators=("row_key", "stand_in"))
    monkeypatch.setattr(load_judge("stand_in"), "READS", {"right": {"yes": "good", "no": "bad"}}, raising=False)
    plan = replace(experiment.plan, setups=dict.fromkeys(("default", "no_guide")))
    for path in experiment.runs.glob("*/result.json"):  # A page with no chart would not be a good result.
        path.write_text(json.dumps({**json.loads(path.read_text()), "charts": [{"file": "chart_0.json"}]}))
    assert experiment.command("score-experiment", "secret_experiment") == 0

    text = compare.compare(plan, experiment.runs, experiment.scores)
    assert "Judge stand_in: none of its scores are shown until all verdicts are in" in text
    assert "stand_in.right" not in text
    assert "  stand_in at results:\n    Good results: can't be told until all verdicts are in" in text
    assert "  row_key at results:\n    Good results:" in text  # The other scorer keeps its own.

    experiment.brief()
    assert experiment.verdict(experiment.verdicts()) == 0
    text = compare.compare(plan, experiment.runs, experiment.scores)
    assert "stand_in.right at results: 100% -> 100%" in text and "Good results: 2 of 2 runs" in text
    assert "Cost as billed: not known" in text and "USD 0.0000" not in text and "Tokens: not reported" in text


def test_a_run_with_no_good_answer_is_unknown(tmp_path):
    """Where every answer is "doesn't apply"."""
    text = Experiment(tmp_path, both((["pp"], ["nn"]), (["pp"], ["n"]))).text()

    table = part(text, "\nSetup: new", "How this was compared")
    assert "Good results: 0 of 0 runs; 2 can't be told" in table
    assert "good results: no case has a usable score on both sides" in overall(text)


@pytest.mark.when("page judges come into use (E4)")
def test_the_page_against_the_handoffs(tmp_path, monkeypatch):
    attached = {name: module for _, name, module in load_evaluators()}

    def handed(run):  # Broken when there are three analyses or more.
        yield "r", "pass" if len(run.record["analysis"]["analyses"]) < 3 else "fail", ""

    monkeypatch.setattr(attached["essential_visible"], "evaluate", handed)
    experiment = Experiment(tmp_path, both((["pp"], ["pp", "ppp", "ff", "fff", "nn", FAILED])),
                            evaluators=("essential_visible", "requested_chart"))
    # Both are at `charts`, a handoff. Stand one at the page, to have one at each.
    real = compare._methods
    monkeypatch.setattr(compare, "_methods", lambda *args: [
        replace(one, point="page") if one.name == "requested_chart" else one for one in real(*args)])

    table = part(experiment.text(), "\nSetup: new", "How this was compared")

    assert "    requested_chart at page, against essential_visible at charts:\n" in table
    for line in ("good page, handoff sound: 1", "good page, handoff broken: 1", "bad page, handoff sound: 1",
                 "bad page, handoff broken: 2", "can't be told apart: 1"):
        assert line in table, line
    monkeypatch.setattr(compare, "_methods", real)
    assert "page against the handoffs" not in experiment.text()  # No method at the page.


# Each scorer by itself.

def test_two_scorers_that_disagree_keep_their_own_results(tmp_path, monkeypatch):
    attached = {name: module for _, name, module in load_evaluators()}

    def opposite(run):  # Bad where the chart is drawn as asked.
        yield "r", "fail" if run.record["plot_attempts"][0]["plot"]["function"] == "line" else "pass", ""

    monkeypatch.setattr(attached["essential_visible"], "evaluate", opposite)
    experiment = Experiment(tmp_path, both(*[(["f"], ["p"])] * 6), evaluators=("requested_chart", "essential_visible"))

    text = experiment.text()

    said = overall(text)
    assert "requested_chart at charts, good results: 0% -> 100%" in said
    assert "essential_visible at charts, good results: 100% -> 0%" in said
    assert "    good results:" not in text  # Nothing sums them up.
    # Nor case by case: a scorer's lines hold its own answers only.
    assert ("    requested_chart at charts:\n      c1\n        better: requested_chart at charts, good results 0% -> "
            "100%; requested_chart at charts 0% -> 100%\n") in cases_by_case(text)
    assert ("    essential_visible at charts:\n      c1\n        worse: essential_visible at charts, good results "
            "100% -> 0%; essential_visible at charts 100% -> 0%\n") in cases_by_case(text)
    table = part(text, "\nSetup: new", "How this was compared")
    assert "  requested_chart at charts:\n    Good results: 6 of 6 runs" in table and "USD 0.1000" in table
    assert ("  essential_visible at charts:\n    Good results: 0 of 6 runs\n    Steadiness: 0 of 6 cases good on "
            "every repeat (up to 1)\n    Cost for each good result: there is no good result to divide by") in table
    luck = conclusion._luck(experiment.plan, "new", compare._methods(experiment.plan, experiment.runs,
                                                                     experiment.scores))
    assert luck == ("essential_visible at charts: good results on the target cases went DOWN, beyond luck "
                    "(6 compared): they show no improvement.")  # Nothing is said of the one that went up.


def test_one_scorers_error_leaves_the_others_result(tmp_path, monkeypatch):
    attached = {name: module for _, name, module in load_evaluators()}

    def fragile(run):
        if len(run.record["analysis"]["analyses"]) > 2:
            raise KeyError("gone")
        yield "r", "pass", ""

    monkeypatch.setattr(attached["essential_visible"], "evaluate", fragile)
    experiment = Experiment(tmp_path, both((["pp"], ["pp", "ppp"])),
                            evaluators=("requested_chart", "essential_visible"))

    text = experiment.text()

    table = part(text, "\nSetup: new", "How this was compared")
    assert "  requested_chart at charts:\n    Good results: 2 of 2 runs\n" in table
    assert ("  essential_visible at charts:\n    Good results: 1 of 1 runs; 1 can't be told, or are [edited], and "
            "are not counted") in table
    assert "Error: essential_visible at charts: c1, new, repeat 2" in text
    assert "Error: requested_chart" not in text


# Reading after a change.

@pytest.mark.when("reading old experiments is reworked")
def test_an_experiment_is_read_after_its_case_and_file_changed(place, repo, capsys):
    write(place, evaluators=list(NAMED))
    plan = seal_it(place)
    runs = []
    for at, run in enumerate(plan.runs):
        folder = place / "runs" / f"run_{at}"
        folder.mkdir()
        (folder / "result.json").write_text(json.dumps(record(f"run_{at}", FINISHED, "pp")))
        runs.append({"place": at, "run_id": f"run_{at}", "limit_usd": 0.75, "outcome": FINISHED, "why": "",
                     "started_at_utc": "2026-03-01T12:00:00+00:00"})
    (plan.folder / "journal.json").write_text(json.dumps({"runs": runs}))

    def command(*arguments):
        code = main([*arguments], place / "scores", runs=place / "runs", experiments=place / "experiments",
                    cases=place / "cases", series=place / "series", setups=place / "setups",
                    briefs=place / "briefs", spending=place / "spending.json")
        output = capsys.readouterr()
        return code, output.out, output.err

    assert command("score-experiment", "guide")[0] == 0
    shutil.rmtree(place / "cases" / "shop")
    (place / "experiments" / "guide.yaml").write_text("question: another\n")

    for arguments in (("score-experiment", "guide"), ("brief-experiment", "charts", "guide")):
        code, out, _ = command(*arguments)
        assert code == 0 and "Changed since the start: case 'shop' is gone or has changed" in out
    code, out, _ = command("compare-experiment", "guide")
    assert code == 0 and PLAN["question"] in out
    assert "has changed since it was sealed" in out and "case 'shop' is gone or has changed" in out
    code, out, err = command("experiment", "guide")
    assert code == 1 and "case 'shop' is gone or has changed" in out and "4 finished" in out
    assert "is sealed and can't go on" in err
    code, _, err = command("experiment", "guide", "--paid")
    assert code == 1 and "is sealed and can't go on" in err


@pytest.mark.when("the wording of gaps changes")
def test_runs_with_no_value_are_said_for_each_side(tmp_path):
    # A repeat that failed adds nothing to a number, and one with no chart asked for nothing to a share.
    made = both((["pp", "pp"], ["pp", "n"]), (["pp", "pp"], ["pp", "pp"]))

    found = overall(Experiment(tmp_path, made).text())

    assert "Runs with no value here, so not in their case's score: old 0, new 1" in found


@pytest.mark.parametrize("old, new, said", [("f", "p", "new is better than old"), ("p", "f", "new is WORSE than old")])
def test_luck_ruled_out_says_which_way(tmp_path, old, new, said):
    found = overall(Experiment(tmp_path, both(*[([old], [new])] * 6)).text())

    assert f"LUCK RULED OUT. {said} here." in found


# No chart, stopped by a check, and a method that is gone.

def change(experiment, run_id, **fields):
    """Set fields in a run's record and score it again."""
    path = experiment.runs / run_id / "result.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **fields}))
    score(path.parent, experiment.scores)


def test_a_run_with_no_chart_is_not_a_good_result(tmp_path, monkeypatch):
    attached = {name: module for _, name, module in load_evaluators()}
    monkeypatch.setattr(attached["essential_visible"], "evaluate", lambda run: iter([("r", "pass", "")]))
    experiment = Experiment(tmp_path, {"c1": {"old": ["pp"], "new": [""]}},
                            evaluators=("essential_visible", "requested_chart"))
    change(experiment, "run_1", charts=[])  # As a run whose charts were all skipped.
    real = compare._methods
    # One stands at the page, the other before the charts are drawn.
    stand = {"requested_chart": "page", "essential_visible": "results"}
    monkeypatch.setattr(compare, "_methods", lambda *args: [replace(one, point=stand[one.name]) for one in real(*args)])

    text = experiment.text()

    assert "No chart drawn, so not a good result for a scorer at charts or page: c1, new, repeat 1" in text
    table = part(text, "\nSetup: new", "How this was compared")[1:].split("\nSetup: ")[0]
    assert "  requested_chart at page:\n    Good results: 0 of 1 runs" in table
    assert "  essential_visible at results:\n    Good results: 1 of 1 runs" in table  # Before: not affected.
    assert "bad page, handoff sound: 1" in table
    assert text.count("No chart drawn") == 1


@pytest.mark.when("a check that stops runs is used, or FactFlow learns to decline")
@pytest.mark.parametrize("side, at", [("old", 0), ("new", 1)])
def test_a_run_stopped_by_a_check_counts_as_failed_after_the_stop(tmp_path, side, at):
    made = both((["pp"], ["pp"]))
    experiment = Experiment(tmp_path, made)
    change(experiment, f"run_{at}", charts=None, plot_attempts=[],
           stopped_by_check={"check": "row_guard", "version": 1, "point": "results", "reason": "Too few rows"})

    text = experiment.text()

    said = part(text, "missing or not to be trusted", "== new")
    assert "Stopped by a check, so for each scorer after the stop not a good result" in said
    assert f"c1, {side}, repeat 1 (run_{at}): row_guard at results: Too few rows" in said
    assert "Failed by FactFlow" not in said and "Unscored" not in said and "No chart drawn" not in said
    found = overall(text)
    before, after = ("0%", "100%") if side == "old" else ("100%", "0%")
    assert f"good results: {before} -> {after}" in found
    assert f"requested_chart at charts: {before} -> {after}" in found
    table = part(text, f"\nSetup: {side}", "How this was compared")[1:].split("\nSetup: ")[0]
    assert "0 finished, 1 stopped by a check, 0 failed" in table and "Good results: 0 of 1 runs" in table
    assert "requested_chart at charts: made 0, kept 0" in table


@pytest.mark.when("scoring methods are removed or renamed (E4)")
@pytest.mark.parametrize("gone", ["deleted", "unloadable", "judge"])
def test_a_method_that_is_gone_is_said_and_never_dropped(tmp_path, monkeypatch, gone):
    experiment = Experiment(tmp_path, both((["pp"], ["pp"])))
    kept = [["requested_chart", "evaluator", "charts"]]
    if gone == "judge":
        kept.append(["no_such_judge", "judge", "page"])
    experiment.plan = replace(experiment.plan, methods=tuple(kept))
    if gone == "deleted":
        monkeypatch.setitem(sys.modules, "evaluation.evaluators.requested_chart", None)
    elif gone == "unloadable":
        monkeypatch.delattr(sys.modules["evaluation.evaluators.requested_chart"], "METHOD")

    text = experiment.text()

    said = part(text, "missing or not to be trusted", "== new")
    name = "no_such_judge at page" if gone == "judge" else "requested_chart at charts"
    assert f"Not loaded, so not compared: {name}: can't be loaded" in said
    assert "It has no results here, and the other scorers keep theirs" in said
    table = part(text, "\nSetup: new", "How this was compared")
    if gone == "judge":  # The loaded scorer keeps its own.
        assert "  requested_chart at charts:\n    Good results: 1 of 1" in table and "  no_such_judge" not in table
    else:
        assert "Good results: 0 of 1" not in text and "Good results: 1 of 1" not in text
