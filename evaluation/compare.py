"""Compare a sealed experiment's setups with its baseline, from the local files only. No model is called.

A run's value in a measure is a number or nothing. A case's score is the mean of its runs' values, and setups are
compared on the differences case by case (METHOD). What can't be told is left out and said, never counted as good
or bad.
"""

import math
import random
import statistics
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from src.points import CHARTS, PAGE, POINTS, RESULTS
from src.setup import STAGE_AGENTS
from src.usage import AGENTS as USAGE_NAMES

from .experiment import Plan, code_run, differences, methods_of
from .part_run import AGENT_AT
from .running import MAX_COST_USD, NAMES
from .scoring import check_name, load_method, load_record, read_case
from .series import FAILED, FINISHED, LOST, read_journal
from .series_scores import (ERRORED, EVALUATOR, HIDDEN, INHERITED, JUDGE, MISSING, NOT_LOADED, NOT_REACHED, NOT_SCORED,
                            Scored, methods_used, one_version)
from .spending import run_cost

VERSION = 2
METHOD = {
    "sources": {
        "miller_error_bars": {"use": "adapted", "takes": "A case's score is the mean over its repeats, and the margin "
                                                         "comes from the differences case by case (equation 7)."},
        "dror_significance": {"use": "adapted", "takes": "When the set is small, a test that assumes no distribution: "
                                                         "the permutation test on paired differences."},
    },
    "own": "Student's t in place of 1.96, as there are few cases. Luck is ruled out only when the margin excludes "
           "zero and the permutation test gives 5% or less. No margin with one case, or when every case moved by the "
           "same amount; when that amount isn't zero, the permutation test decides alone. Above 16 cases the test "
           "draws 100,000 labellings with a fixed seed. Each scorer has its own good results, never merged with "
           "another's. A run is good for a scorer when it finished with a good answer from it, no bad one, no error "
           "and no `can't tell`; with a bad answer it is not good, and otherwise it is unknown. A run FactFlow failed "
           "counts as zero in a share and is good for no scorer, and so does a run a check stopped, for the scorers "
           "after the stop. One past `results` with no chart is not good for a scorer at `charts` or `page`. Target "
           "and guard cases are compared apart.",
}
LEVEL = 0.95
EXACT_UP_TO = 16  # Cases for which every labelling is tried.
SAMPLES, SEED = 100_000, 20261230
FEWEST = 6  # With 5 cases the smallest value the test can give is 6.25%.
CANT_TELL, DOESNT_APPLY = "can't tell", "doesn't apply"
SAME = 1e-9  # Differences smaller than this are rounding.
GOOD_RESULT = "good results"
ATTEMPTS = {"modeller": "conceptual_attempts", "dbt_engineer": "dbt_attempts", "analyst": "analysis_attempts",
            "plotter": "plot_attempts"}


# The statistics.

def t_critical(df: int, level: float = LEVEL) -> float:
    """Student's t: the value that |T| with `df` degrees of freedom stays within with probability `level`.

    The probability is the finite series for whole degrees of freedom (Abramowitz and Stegun 26.7.3 and 26.7.4).
    """

    def within(t: float) -> float:
        angle = math.atan(t / math.sqrt(df))
        square, odd = math.cos(angle) ** 2, df % 2
        term, total = math.cos(angle) if odd else 1.0, 0.0
        for k in range((df - 1) // 2 if odd else df // 2):
            total += term
            term *= square * ((2 * k + 2) / (2 * k + 3) if odd else (2 * k + 1) / (2 * k + 2))
        inner = math.sin(angle) * total
        return 2 / math.pi * (angle + inner) if odd else inner

    low, high = 0.0, 1000.0
    for _ in range(80):
        middle = (low + high) / 2
        low, high = (middle, high) if within(middle) < level else (low, middle)
    return high


def margin(deviation: float, cases: int) -> float:
    """Half the 95% interval of a mean difference, from the standard deviation of the differences (with n - 1)."""
    return t_critical(cases - 1) * deviation / math.sqrt(cases)


def _signed_sums(values: list[float]) -> list[float]:
    sums = [0.0]
    for value in values:
        sums = [s + value for s in sums] + [s - value for s in sums]
    return sums


def permutation_p(differences: list[float]) -> float:
    """Two-sided: the share of the ways of swapping the two setups within cases that give a difference at least as
    large as the one seen. All of them up to EXACT_UP_TO cases, a fixed sample beyond."""
    observed = abs(sum(differences)) - SAME
    if len(differences) <= EXACT_UP_TO:
        sums = _signed_sums(differences)
        return sum(abs(s) >= observed for s in sums) / len(sums)
    chunks = [(len(part), _signed_sums(part))
              for part in (differences[at:at + 8] for at in range(0, len(differences), 8))]
    draw = random.Random(SEED).getrandbits
    hits = sum(abs(sum(sums[draw(size)] for size, sums in chunks)) >= observed for _ in range(SAMPLES))
    return (hits + 1) / (SAMPLES + 1)


@dataclass(frozen=True)
class Difference:
    mean: float
    margin: float | None
    no_margin: str  # Why there is none.
    p: float
    alone: bool = False  # Every case moved by the same amount, not zero, so the permutation test decides alone.

    @property
    def ruled_out(self) -> bool:
        if self.alone:
            return self.p <= 0.05
        return self.margin is not None and abs(self.mean) > self.margin and self.p <= 0.05


def paired(differences: list[float]) -> Difference:
    """The mean of the differences case by case, its margin and the permutation test. Needs at least one case."""
    half, why, alone = None, "", False
    mean = statistics.fmean(differences)
    if len(differences) == 1:
        why = "there is only one case"
    elif max(differences) - min(differences) < SAME:
        why = "every case moved by the same amount, so the formula gives a margin of zero"
        alone = abs(mean) >= SAME
        why += ", and the permutation test alone decides" if alone else ""
    else:
        half = margin(statistics.stdev(differences), len(differences))
    return Difference(mean, half, why, permutation_p(differences), alone)


# Reading the runs.

@dataclass(frozen=True)
class Method:
    name: str
    kind: str
    point: str
    reads: dict  # For an evaluator, {None: how}; for a judge, {kind: how}.
    runs: dict  # (case, setup, repeat) -> Scored.
    hidden: bool
    lost: str = ""  # Why the method isn't loaded now.
    added: bool = False  # Asked for after the start.

    @property
    def mark(self) -> str:
        return " (added after the start)" if self.added else ""

    def label_of(self, kind: str | None = None) -> str:
        return f"{self.name}{f'.{kind}' if kind else ''} at {self.point}{self.mark}"

    @property
    def label(self) -> str:
        return self.label_of()

    def answers(self, one: Scored, kind: str | None) -> list:
        return [s["value"] for s in one.scores
                if kind is None or check_name(s).removeprefix(f"{self.name}.") == kind]


@dataclass(frozen=True)
class Measure:
    label: str
    how: str  # share, higher or lower
    values: dict  # (case, setup, repeat) -> number or None.
    scorer: str = ""  # The label of the scorer it is from.
    good: bool = False  # Whether it is that scorer's good results.


def _key(run) -> tuple:
    return run.case, run.setup, run.repeat


def _added(plan: Plan, also) -> tuple[Plan, list[tuple]]:
    """The plan with the scorers asked for after its own, and those, each as (name, kind, point)."""
    kept = methods_of(plan.evaluators) if plan.methods is None else plan.methods
    sealed = [tuple(one) for one in kept]
    added = []
    for name in dict.fromkeys(also):
        try:
            found = [tuple(one) for one in methods_of((name,))]
        except ValueError as error:
            raise ValueError(f"--also {name}: neither attached in evaluators.yaml nor a judge ({error})") from error
        new = [one for one in found if one not in sealed]
        if not new:
            raise ValueError(f"--also {name}: the experiment was sealed with it, so it is shown already")
        added += new
    return replace(plan, methods=(*sealed, *added)), added


def _methods(plan: Plan, runs: Path, scores: Path, also=()) -> list[Method]:
    added = []
    if also:
        plan, added = _added(plan, also)
    of: dict = {}
    for one in one_version(plan, runs, scores):
        of.setdefault((one.method, one.kind, one.point), {})[_key(one.run)] = one
    found = []
    for name, kind, point, module, lost in methods_used(plan):
        by_run = of[name, kind, point]
        if kind == EVALUATOR:
            how = getattr(module, "READS", None)
            reads = {None: how} if how else {}
        else:
            reads = getattr(module, "READS", {})
        hidden = kind == JUDGE and any(one.why == HIDDEN or one.why == NOT_SCORED and not one.detail
                                       for one in by_run.values())
        found.append(Method(name, kind, point, reads, by_run, hidden, lost, (name, kind, point) in added))
    return found


def _compared(plan: Plan, method: Method) -> bool:
    """Whether the runs make what crosses at the method's point, rather than inherit it or stop before."""
    first = POINTS.index(plan.start) if plan.start else -1
    return first < POINTS.index(method.point) <= POINTS.index(plan.stop)


def _ended(one: Scored) -> bool:
    return one.outcome in (FINISHED, FAILED)


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _value(how, answers: list, one: Scored) -> float | None:
    """A run's value in one measure, or None when it can't be told."""
    if not _ended(one) or one.edited or one.why == INHERITED:
        return None
    share = isinstance(how, dict) or how == "share"
    if one.outcome == FAILED or one.after_stop:
        return 0.0 if share else None
    if one.why:
        return None
    if isinstance(how, dict):
        said = [how.get(answer) for answer in answers]
        good, bad = said.count("good"), said.count("bad")
        return good / (good + bad) if good + bad else None
    numbers = [answer for answer in answers if _number(answer)]
    return statistics.fmean(numbers) if numbers else None


def _says(method: Method) -> bool:
    """Whether the method says of some answers that they are good or bad."""
    return any(isinstance(how, dict) for how in method.reads.values())


def _good(method: Method, key: tuple) -> float | None:
    """1 for a finished run with a good answer from this scorer, no bad answer and no error, 0 for one with a bad
    answer, that failed, that a check stopped before its point, or that drew no chart where it looks at them."""
    one = method.runs[key]
    if not _ended(one) or one.edited:
        return None
    if one.outcome == FAILED or one.after_stop or one.chartless and method.point in (CHARTS, PAGE):
        return 0.0
    unsure, good = bool(one.why), False
    for kind, how in method.reads.items():
        for answer in method.answers(one, kind):
            if isinstance(how, dict) and how.get(answer) == "bad":
                return 0.0
            good |= isinstance(how, dict) and how.get(answer) == "good"
            unsure |= answer == CANT_TELL
    return 1.0 if good and not unsure else None


def _measures(plan: Plan, methods: list[Method]) -> list[Measure]:
    """Scorer by scorer: its good results, where it says good or bad, then its values."""
    found = []
    for method in methods:
        # A judge whose verdicts aren't all in would leave every finished run unknown and every failed one known.
        if method.hidden or not _compared(plan, method):
            continue
        if _says(method):
            found.append(Measure(f"{method.label}, {GOOD_RESULT}", "share",
                                 {_key(run): _good(method, _key(run)) for run in plan.runs}, method.label, True))
        for kind, how in method.reads.items():
            found.append(Measure(method.label_of(kind), "share" if isinstance(how, dict) else how,
                                 {key: _value(how, method.answers(one, kind), one)
                                  for key, one in method.runs.items()}, method.label))
    return found


def _case_score(measure: Measure, case: str, setup: str) -> float | None:
    values = [value for (c, s, _), value in measure.values.items() if (c, s) == (case, setup) and value is not None]
    return statistics.fmean(values) if values else None


# Saying it.

def _of(how: str, value: float) -> str:
    return f"{100 * value:.0f}%" if how == "share" else f"{value:.4g}"


def _amount(how: str, value: float, sign: str = "") -> str:
    return f"{100 * value:{sign}.0f} points" if how == "share" else f"{value:{sign}.4g}"


def _cases(plan: Plan) -> dict[str, list[str]]:
    """The cases by kind, targets first."""
    found: dict = {}
    for run in plan.runs:
        if run.case not in found.setdefault(run.kind, []):
            found[run.kind].append(run.case)
    return found


def _overall(measure: Measure, cases: list[str], setup: str, baseline: str) -> tuple[list[str], bool]:
    """The lines about one measure over these cases, and whether a comparison was made."""
    pairs, out = [], []
    for case in cases:
        ours, theirs = _case_score(measure, case, setup), _case_score(measure, case, baseline)
        if ours is None or theirs is None:
            out.append(case)
        else:
            pairs.append((theirs, ours))
    left = [f"      Left out, with no usable score on one side: {', '.join(out)}"] if out else []
    if not pairs:
        return [f"    {measure.label}: no case has a usable score on both sides", *left], False
    how = measure.how
    result = paired([ours - theirs for theirs, ours in pairs])
    number = f"{len(pairs)} case{'' if len(pairs) == 1 else 's'}"
    lines = [f"    {measure.label}{' (lower is better)' if how == 'lower' else ''}: "
             f"{_of(how, statistics.fmean(t for t, _ in pairs))} -> {_of(how, statistics.fmean(o for _, o in pairs))}, "
             f"difference {_amount(how, result.mean, '+')} on {number}"]
    if result.margin is None:
        said = f"no margin, as {result.no_margin}"
    elif how == "share" and result.margin > 1:
        said = "margin over 100 points, wider than the whole scale (95%)"
    else:
        said = f"margin ±{_amount(how, result.margin)} (95%)"
    chance = f"{100 * result.p:.0f}" if result.p >= 0.1 else f"{100 * result.p:.2g}"
    test = f"permutation test {chance}%" + ("" if len(pairs) <= EXACT_UP_TO
                                            else f" (from a fixed sample of {SAMPLES:,} labellings)")
    if result.ruled_out:
        better = (result.mean < 0) == (how == "lower")
        verdict = f"LUCK RULED OUT. {setup} is {'better' if better else 'WORSE'} than {baseline} here."
    else:
        verdict = "Can't be told from luck."
        if len(pairs) < FEWEST:
            verdict += f" With fewer than {FEWEST} cases no result could rule it out."
    lines.append(f"      {said}; {test}. {verdict}")
    # A case's score rests on the runs that have a value, so the others are said for each side.
    counted = [case for case in cases if case not in out]
    none = {name: sum(value is None for (case, one, _), value in measure.values.items()
                      if one == name and case in counted) for name in (baseline, setup)}
    if any(none.values()):
        lines.append("      Runs with no value here, so not in their case's score: "
                     + ", ".join(f"{name} {number}" for name, number in none.items()))
    return lines + left, True


def _directions(plan: Plan, measures: list[Measure], cases: list[str], setup: str) -> list[str]:
    """Scorer by scorer, each case's measures by better, worse, unchanged or can't tell; the cases that got worse
    first."""
    lines = []
    for scorer in dict.fromkeys(measure.scorer for measure in measures):
        found = []
        for case in cases:
            said: dict = {"worse": [], "better": [], "unchanged": [], CANT_TELL: []}
            for measure in (one for one in measures if one.scorer == scorer):
                ours, theirs = _case_score(measure, case, setup), _case_score(measure, case, plan.baseline)
                if ours is None or theirs is None:
                    sides = [name for name, value in ((plan.baseline, theirs), (setup, ours)) if value is None]
                    said[CANT_TELL].append(f"{measure.label} (no usable score for {' or '.join(sides)})")
                elif abs(ours - theirs) < SAME:
                    said["unchanged"].append(f"{measure.label} {_of(measure.how, ours)}")
                else:
                    better = (ours < theirs) == (measure.how == "lower")
                    said["better" if better else "worse"].append(
                        f"{measure.label} {_of(measure.how, theirs)} -> {_of(measure.how, ours)}")
            rank = 0 if said["worse"] else 1 if said["better"] else 2 if said[CANT_TELL] else 3
            found.append((rank, case, said))
        lines.append(f"    {scorer}:")
        for _, case, said in sorted(found, key=lambda one: one[0]):
            lines.append(f"      {case}")
            lines += [f"        {word}: {'; '.join(of)}" for word, of in said.items() if of]
    return lines


def _promises(method: Method, key: tuple) -> tuple[int, int] | None:
    """(made, kept) in one run, or None when the run can't be counted."""
    one = method.runs[key]
    if not _ended(one) or one.edited or not (one.why is None
                                             or one.why == NOT_REACHED and (one.outcome == FAILED or one.after_stop)):
        return None
    said = [method.reads[None].get(answer) for answer in method.answers(one, None)]
    return said.count("good") + said.count("bad"), said.count("good")


def _promising(plan: Plan, methods: list[Method]) -> list[Method]:
    return [m for m in methods if m.kind == EVALUATOR and _compared(plan, m) and isinstance(m.reads.get(None), dict)]


def _warnings(plan: Plan, methods: list[Method], setup: str) -> list[str]:
    """Where the share of promises kept goes up while the number made goes down, by the mean run of each case."""
    lines = []
    for method in _promising(plan, methods):
        totals = {plan.baseline: [0.0, 0.0], setup: [0.0, 0.0]}
        for case in dict.fromkeys(run.case for run in plan.runs):
            means = {}
            for name in totals:
                counted = [found for run in plan.runs if (run.case, run.setup) == (case, name)
                           if (found := _promises(method, _key(run)))]
                if counted:
                    means[name] = [statistics.fmean(column) for column in zip(*counted)]
            if len(means) == 2:
                for name, (made, kept) in means.items():
                    totals[name][0] += made
                    totals[name][1] += kept
        (made_before, kept_before), (made, kept) = totals[plan.baseline], totals[setup]
        if made and made < made_before - SAME and kept / made > kept_before / made_before + SAME:
            lines.append(f"  WARNING: {method.label}: the share of promises kept went up "
                         f"({_of('share', kept_before / made_before)} -> {_of('share', kept / made)}) while fewer "
                         f"were made ({made_before:.3g} -> {made:.3g} over a run of each case).")
    return lines


def _named(run, entry: dict | None) -> str:
    return f"{run.case}, {run.setup}, repeat {run.repeat}" + (f" ({entry['run_id']})" if entry else "")


def _trust(plan: Plan, methods: list[Method], entries: list[dict], changed: list[str]) -> list[str]:
    """What is missing or not to be trusted."""
    lines = [f"  Changed since the start: {one}" for one in changed]
    for place, run in enumerate(plan.runs):
        there = [entry for entry in entries if entry["place"] == place]
        last = there[-1] if there else None
        if not last:
            lines.append(f"  Missing, not made: {_named(run, None)}")
        elif last["outcome"] == LOST:
            said = "Stopped by you" if last.get("stopped_by_you") else "Lost"
            lines.append(f"  {said}, so it counts as nothing: {_named(run, last)}: {last['why']}")
        elif last["outcome"] == FAILED:
            lines.append(f"  Failed by FactFlow, so zero in every share: {_named(run, last)}: {last['why']}")
        elif last["outcome"] != FINISHED:
            lines.append(f"  Started, its ending not noted: {_named(run, last)}")
        elif stopped := methods[0].runs[_key(run)].stopped:
            lines.append("  Stopped by a check, so for each scorer after the stop not a good result, zero in every "
                         f"share and left out of other numbers there: {_named(run, last)}: {stopped['check']} at "
                         f"{stopped['point']}: {' '.join(str(stopped.get('reason', '')).split())[:200]}")
        elif methods[0].runs[_key(run)].chartless:
            lines.append(f"  No chart drawn, so not a good result for a scorer at charts or page: {_named(run, last)}")
        lines += [f"  {'Stopped by you' if entry.get('stopped_by_you') else 'Lost once'} and made again: "
                  f"{_named(run, entry)}" for entry in there[:-1]]

    last = {entry["place"]: entry for entry in entries}
    edited = set()
    for method in methods:
        if method.lost:
            lines.append(f"  Not loaded, so not compared: {method.label}: {NOT_LOADED}: "
                         f"{' '.join(method.lost.split())[:200]}"
                         + (". It has no results here, and the other scorers keep theirs"
                            if _compared(plan, method) else ""))
        elif not _compared(plan, method):
            why = "inherited from the source run" if plan.start and POINTS.index(method.point) <= POINTS.index(
                plan.start) else f"never reached, as the runs stop after {plan.stop}"
            lines.append(f"  Not compared: {method.label}: {why}")
        elif method.hidden:
            lines.append(f"  Judge {method.name}{method.mark}: none of its scores are shown until all verdicts are in")
        for place, run in enumerate(plan.runs):
            one = method.runs[_key(run)]
            named = _named(run, last.get(place))
            if one.edited:
                edited.add((place, f"  [edited], so never counted as good or bad: {named}"))
            # A failed run never having reached a point is expected, and counted already.
            if not _compared(plan, method) or method.hidden or not _ended(one) or (
                    one.why == NOT_REACHED and (one.outcome == FAILED or one.after_stop)):
                continue
            if one.why == ERRORED:
                lines.append(f"  Error: {method.label}: {named}: {' '.join(one.detail.split())[:200]}")
            elif one.why in (NOT_SCORED, NOT_REACHED, MISSING):
                detail = f": {' '.join(one.detail.split())[:200]}" if one.detail else ""
                lines.append(f"  Unscored, {one.why}: {method.label}: {named}{detail}")
        if _compared(plan, method) and not method.hidden:
            unsure = sum(s["value"] == CANT_TELL for one in method.runs.values() for s in one.scores)
            if unsure:
                lines.append(f"  Can't tell: {method.label}: {unsure} answer(s), counted as neither good nor bad")
    lines += [line for _, line in sorted(edited)]

    days: dict = {}
    for entry in last.values():
        if entry["outcome"] in (FINISHED, FAILED) and entry.get("started_at_utc"):
            day = datetime.fromisoformat(entry["started_at_utc"]).astimezone().date()
            days.setdefault(plan.runs[entry["place"]].case, set()).add(day)
    lines += [f"  Different days: the runs of {case} were made on {', '.join(map(str, sorted(found)))}. The Analyst "
              "can use today's date, so compare them with care."
              for case, found in days.items() if len(found) > 1]
    return lines or ["  Nothing."]


def _agents_run(record: dict) -> list[str]:
    """The agents this run itself ran, going by where a part-run started and stopped."""
    part = record.get("part_run") or {}
    first = POINTS.index(part["start"]) if part else 0
    last = POINTS.index(part["stop"] if part else PAGE)
    ran = [agent for point, agent in AGENT_AT.items() if first < POINTS.index(point) <= last]
    return ran + (["plotter"] if last > POINTS.index(RESULTS) else [])


def _attempts(records: list[dict]) -> list[str]:
    lines = []
    for agent, field in ATTEMPTS.items():
        runs = [record.get(field) or [] for record in records if agent in _agents_run(record)]
        runs = [attempts for attempts in runs if attempts]
        fired: dict = {}
        for record in records:
            for firing in record.get("gate_firings") or []:
                if firing.get("agent") == agent and firing.get("state") != "on":
                    fired[firing["gate"]] = fired.get(firing["gate"], 0) + 1
        if not runs:
            continue
        if agent == "plotter":  # One entry for each chart. Its retries within a chart aren't in the record.
            charts = [chart for attempts in runs for chart in attempts if chart.get("status") != "empty_result"]
            text = (f"{sum(c.get('status') == 'accepted' for c in charts)} of {len(charts)} charts drawn and none "
                    "skipped for them; retries within a chart aren't recorded")
        else:
            first = sum(attempts[0].get("status") == "accepted" for attempts in runs)
            text = (f"first attempt accepted in {first} of {len(runs)} runs; "
                    f"{sum(len(attempts) - 1 for attempts in runs)} retries in all")
        if fired:
            text += "; failed gates that didn't act: " + ", ".join(f"{gate} {n}" for gate, n in fired.items())
        lines.append(f"    {NAMES[agent]}: {text}")
    return ["  Attempts:", *lines] if lines else ["  Attempts: none recorded"]


def _cost(record: dict, path: Path) -> tuple[float, bool]:
    """(what is known of a run's cost, whether that is all of it)."""
    why = run_cost(path, MAX_COST_USD)[1]
    priced = sum(row.get("estimated_cost_usd") or 0 for row in (record.get("usage") or {}).get("agents", []))
    return priced, why in ("its reported cost", "nothing, as no model was called")


def _money(usd: float, unknown) -> str:
    """A cost; where it isn't all known, what is known of it, and never zero for that."""
    if unknown:
        return f"at least USD {usd:.4f}" if usd else "not known"
    return f"USD {usd:.4f}"


def _tokens(records: list[dict]) -> str:
    totals = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}
    unknown = 0
    for record in records:
        usage = record.get("usage") or {}
        ran = {USAGE_NAMES[stage] for stage, agent in STAGE_AGENTS.items() if agent in _agents_run(record)}
        ran |= {"Finding"} if "Analysis" in ran else set()
        rows = [row for row in usage.get("agents", []) if row.get("agent") in ran]
        unknown += not usage or any(row.get("input_tokens") is None or row.get("partial") for row in rows)
        for row in rows:
            for key in totals:
                totals[key] += row.get(key) or 0
    said = (f"  Tokens: input {totals['input_tokens']:,} (of them read from cache {totals['cache_read_tokens']:,}), "
            f"output {totals['output_tokens']:,}")
    if unknown and not any(totals.values()):
        return "  Tokens: not reported"
    return said + (f"; {unknown} run(s) not fully reported, so at least this" if unknown else "")


def _boxes(plan: Plan, methods: list[Method], keys: list[tuple]) -> list[str]:
    """The page against the handoffs, in runs, for each pair of a scorer at `page` and one before it that both say
    good or bad."""
    made = [method for method in methods if _compared(plan, method) and _says(method)]
    lines = []
    for page in (method for method in made if method.point == PAGE):
        for handoff in (method for method in made if method.point != PAGE):
            lines.append(f"    {page.label}, against {handoff.label}:")
            if page.hidden or handoff.hidden:
                lines.append("      can't be told until all verdicts are in")
                continue
            found = [(_good(page, key), _good(handoff, key)) for key in keys]
            said = [f"{page_said}, {handoff_said}: {found.count((ours, theirs))}"
                    for ours, page_said in ((1.0, "good page"), (0.0, "bad page"))
                    for theirs, handoff_said in ((1.0, "handoff sound"), (0.0, "handoff broken"))]
            lines.append(f"      {'; '.join(said)}; can't be told apart: {sum(None in one for one in found)}")
    return ["  The page against the handoffs (runs, one pair of scorers at a time):", *lines] if lines else []


def _good_lines(good: Measure, planned: list, ran: list, costs: list, edited: set) -> list[str]:
    """One scorer's good results in a setup, their steadiness and what each cost."""
    values = [good.values[_key(run)] for run, _ in ran]
    goods, unsure = values.count(1.0), values.count(None)
    lines = [f"    Good results: {goods} of {len(values) - unsure} runs"
             + (f"; {unsure} can't be told, or are [edited], and are not counted" if unsure else "")]
    cases = list(dict.fromkeys(run.case for run in planned))
    steady, open_ = 0, 0
    for case in cases:
        of_case = [good.values[_key(run)] for run in planned if run.case == case]
        if all(value == 1.0 for value in of_case):
            steady += 1
        elif 0.0 not in of_case:
            open_ += 1
    repeats = max(run.repeat for run in planned)
    lines.append(f"    Steadiness: {steady} of {len(cases)} cases good on every repeat (up to {repeats})"
                 + (f"; {open_} can't be told" if open_ else ""))
    if not costs:
        return lines
    if not goods:
        return [*lines, "    Cost for each good result: there is no good result to divide by"]
    # An [edited] run is neither good nor bad, so its cost isn't spread over the good ones.
    paid = [(usd, whole) for run, usd, whole in costs if _key(run) not in edited]
    each = _money(sum(usd for usd, _ in paid) / goods, any(not whole for _, whole in paid))
    return [*lines, f"    Cost for each good result, failed runs paid for: {each}"
            + ("; runs that can't be told are paid for and not counted as good"
               if any(good.values[_key(run)] is None for run, _ in ran) else "")]


def _scorer_lines(plan: Plan, method: Method, measures: list[Measure], planned: list, ran: list,
                  costs: list) -> list[str]:
    """Everything one scorer says of a setup, together."""
    lines = []
    of_method = [measure for measure in measures if measure.scorer == method.label]
    if method.hidden and _says(method) and _compared(plan, method):
        lines.append("    Good results: can't be told until all verdicts are in")
    edited = {_key(run) for run, _ in ran if method.runs[_key(run)].edited}
    for good in (measure for measure in of_method if measure.good):
        lines += _good_lines(good, planned, ran, costs, edited)
    if _promising(plan, [method]):
        counted = [found for run in planned if (found := _promises(method, _key(run)))]
        if counted:
            made, kept = map(sum, zip(*counted))
            answers = [a for run in planned if _promises(method, _key(run))
                       for a in method.answers(method.runs[_key(run)], None)]
            share = f" ({_of('share', kept / made)})" if made else ""
            lines.append(f"    Promises, {method.label}: made {made}, kept {kept}{share}; can't tell "
                         f"{answers.count(CANT_TELL)}, doesn't apply {answers.count(DOESNT_APPLY)}; "
                         f"{len(counted)} run(s)")
    for measure in of_method:
        values = [value for key, value in measure.values.items() if key[1] == planned[0].setup and value is not None]
        if not measure.good and values:
            lines.append(f"    Score, {measure.label}: {_of(measure.how, statistics.fmean(values))} on average over "
                         f"{len(values)} run(s)")
    return [f"  {method.label}:", *lines] if lines else []


def _table(plan: Plan, setup: str, methods: list[Method], measures: list[Measure], entries: list[dict],
           runs: Path) -> list[str]:
    planned = [run for run in plan.runs if run.setup == setup]
    last = {entry["place"]: entry for entry in entries}
    ran = [(run, last[place]) for place, run in enumerate(plan.runs)
           if run.setup == setup and place in last and last[place]["outcome"] in (FINISHED, FAILED)]
    records, costs = [], []
    unread = 0
    for run, entry in ran:
        path = runs / entry["run_id"] / "result.json"
        try:
            record = load_record(path.parent)
            costs.append((run, *_cost(record, path)))
            records.append(record)
        except (OSError, ValueError):
            unread += 1
            costs.append((run, 0.0, False))
    failed = sum(entry["outcome"] == FAILED for _, entry in ran)
    stopped = sum(bool(methods[0].runs[_key(run)].stopped) for run, _ in ran)
    lines = ["", f"Setup: {setup}{' (baseline)' if setup == plan.baseline else ''}",
             f"  Runs: {len(planned)} planned, {len(ran) - failed - stopped} finished, "
             + (f"{stopped} stopped by a check, " if stopped else "") + f"{failed} failed, "
             f"{len(planned) - len(ran)} missing or lost"]
    if unread:
        lines.append(f"  {unread} run(s) can't be read, so they are not in what follows")

    for method in methods:
        lines += _scorer_lines(plan, method, measures, planned, ran, costs)
    if not any(_says(method) and _compared(plan, method) for method in methods):
        lines.append("  Good results: none, as no scorer here says which answers are good or bad")
    lines += _boxes(plan, methods, [_key(run) for run, _ in ran])

    shown = []
    for method in methods:
        if method.hidden or not _compared(plan, method):
            continue
        answers: dict = {}
        for run in planned:
            one = method.runs[_key(run)]
            for s in one.scores:
                name = check_name(s)
                kind = None if method.kind == EVALUATOR else name.removeprefix(f"{method.name}.")
                if kind not in method.reads:
                    label = method.label_of(kind)
                    answers.setdefault(label, []).append("[edited]" if one.edited else s["value"])
        for label, found in answers.items():
            numbers = [a for a in found if _number(a)]
            words = [str(a) for a in found if not _number(a)]
            said = [f"{words.count(word)} {word}" for word in dict.fromkeys(words)]
            if numbers:
                said.insert(0, f"{len(numbers)} number(s), from {min(numbers):g} to {max(numbers):g}, "
                               f"mean {statistics.fmean(numbers):.3g}")
            shown.append(f"    {label}: {', '.join(said)}")
    lines += ["  Shown and not compared, as the method doesn't say what is good:", *shown] if shown else []
    lines += _attempts(records)

    billed = sum(usd for _, usd, _ in costs)
    unknown = sum(not whole for _, _, whole in costs)
    if costs:
        lines.append(f"  Cost as billed: {_money(billed, unknown)} for {len(costs)} run(s), "
                     f"{_money(billed / len(costs), unknown)} a run"
                     + (f"; the cost of {unknown} run(s) isn't fully known" if unknown else ""))
        lines.append(_tokens(records))
    lost = [entry for entry in entries if entry["outcome"] == LOST and plan.runs[entry["place"]].setup == setup]
    if lost:
        spent, partly = 0.0, 0
        for entry in lost:
            path = runs / entry["run_id"] / "result.json"
            try:
                usd, whole = _cost(load_record(path.parent), path)
            except (OSError, ValueError):
                usd, whole = 0.0, False
            spent, partly = spent + usd, partly + (not whole)
        lines.append(f"  Lost runs, apart from the above: {len(lost)}, {_money(spent, partly)}"
                     + (f"; the cost of {partly} isn't fully known" if partly else ""))
    return lines


def _breakdowns(plan: Plan, measures: list[Measure], entries: list[dict], runs: Path) -> list[str]:
    """Good results by data level, request level and strain, where the cases differ in them."""
    goods = [measure for measure in measures if measure.good]
    about: dict = {}
    for entry in entries:
        case = plan.runs[entry["place"]].case
        try:
            if case not in about and (found := read_case(runs / entry["run_id"])):
                about[case] = found
        except (OSError, ValueError, KeyError):
            continue
    if len(about) < 2:
        return []
    lines = []
    for good in goods:
        of_scorer = []
        for field, label in (("data_level", "data level"), ("request_level", "request level"), ("strains", "strain")):
            of_case = {case: (list(found.get(field) or []) or ["none"]) if field == "strains" else [found.get(field)]
                       for case, found in about.items()}
            if len({tuple(sorted(map(str, values))) for values in of_case.values()}) < 2:
                continue
            for value in sorted({str(v) for values in of_case.values() for v in values}):
                said = []
                for setup in plan.setups:
                    values = [v for (case, name, _), v in good.values.items()
                              if name == setup and v is not None and value in map(str, of_case.get(case, []))]
                    said.append(f"{setup} {values.count(1.0)} of {len(values)}")
                of_scorer.append(f"    {label} {value}: {', '.join(said)}")
        lines += [f"  {good.scorer}:", *of_scorer] if of_scorer else []
    return ["", "Good results by level and strain (runs):", *lines] if lines else []


def compare(plan: Plan, runs: Path, scores: Path, changed: list[str] = (), also=()) -> str:
    """The comparison as plain text. `also` names scorers added after the start, to be shown as well."""
    runs = Path(runs).resolve()
    entries = read_journal(plan.folder)
    methods = _methods(plan, runs, scores, also)
    if not methods:
        return "\n".join([f"Comparison of experiment: {plan.name}", f"Question: {plan.question}",
                          *(f"Changed since the start: {one}" for one in changed),
                          "This experiment was sealed with no scorer, so there is nothing to compare. To see one "
                          "added after the start, give --also <scorer>."])
    measures = _measures(plan, methods)
    cases = _cases(plan)

    lines = [f"Comparison of experiment: {plan.name}", f"Question: {plan.question}"]
    for label, text in (("Expected", plan.expect), ("Might get worse", plan.might_worsen),
                        ("Read as", plan.read_as)):
        lines += [f"{label}: {text}"] if text else []
    if plan.differs:
        lines += differences(plan.differs, plan.baseline)
    else:  # A plan that no sealed folder says this of.
        lines.append(f"Baseline: {plan.baseline}. Other setups: "
                     f"{', '.join(name for name in plan.setups if name != plan.baseline) or 'none'}.")
    if (plan.folder / "setups").is_dir():
        lines += code_run(plan)
    lines.append("Planned repeats: " + ", ".join(
        f"{name} {max((r.repeat for r in plan.runs if r.setup == name), default=0)}" for name in plan.setups))
    if plan.start:
        lines.append(f"Runs from {plan.start}, stopping after {plan.stop}.")
        lines += list(plan.made_by)
        lines.append(f"A setup's own code had no effect before {plan.start}: every setup started from the same "
                     "source run.")
        if stated := sorted({one for names in plan.allow.values() for one in names}):
            lines.append(f"The experiment's file allows a source run that is: {', '.join(stated)}.")

    lines += ["", "What is missing or not to be trusted:", *_trust(plan, methods, entries, list(changed))]

    made = 0
    for setup in plan.setups:
        if setup == plan.baseline:
            continue
        lines += ["", f"== {setup} against {plan.baseline} ==", *_warnings(plan, methods, setup)]
        if not measures:
            lines.append("  Nothing can be compared: no method here says what is good, or not all verdicts are in.")
            continue
        lines += ["  Overall:",
                  "   The margin is how far the true difference may well lie from the one seen (95%). The permutation "
                  "test is how often", "   luck alone would give a difference at least this large."]
        for kind, of_kind in cases.items():
            lines.append(f"   {kind.capitalize()} cases:")
            for measure in measures:
                said, compared = _overall(measure, of_kind, setup, plan.baseline)
                lines += said
                made += compared
        lines += ["", "  Case by case. These say which way a case's score went, not whether that could be luck:"]
        for kind, of_kind in cases.items():
            lines += [f"   {kind.capitalize()} cases:", *_directions(plan, measures, of_kind, setup)]
    if made:
        lines += ["", f"{made} comparison(s) were made at once. Where nothing really differs, up to about 1 in 20 "
                  "can still look real by luck."]

    for setup in plan.setups:
        lines += _table(plan, setup, methods, measures, entries, runs)
    lines += _breakdowns(plan, measures, entries, runs)

    method = load_method("compare", sys.modules[__name__])
    lines += ["", f"How this was compared (version {method['version']}):"]
    for key, source in method["sources"].items():
        lines.append(f"  From {key}, {source['version']}, {source['use']}: {source['takes']}")
    lines.append(f"  Our own choices: {method['own']}")
    return "\n".join(lines)
