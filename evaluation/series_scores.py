"""Scoring a sealed experiment's runs all alike, and having them judged blind. No model is called here.

A blind set is one brief for each run, in folders with random names under briefs/. Which run each is of is kept in
the sealed folder, blind-<judge>.json, and nowhere beside the briefs. Verdicts are stored only once all are in.
"""

import json
import os
import random
import secrets
import shutil
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from src.points import POINTS, RESULTS
from src.workspace import atomic_json

from .experiment import Plan, PlannedRun, kept_evaluators, methods_of, open_series
from .judging import cant_judge, load_judge, store_verdict, write_brief
from .scoring import (CODE, ERROR, check_name, edit_mark, inherited, load_evaluators, load_record, reached,
                      read_checks, read_scores, score)
from .series import FAILED, FINISHED, read_journal

# Why a run has no scores from a method in a comparison.
NOT_SCORED, ERRORED, NOT_REACHED, INHERITED = "not scored", "error", "never reached", "inherited"
LOST, MISSING, HIDDEN = "lost", "missing", "not all verdicts are in"
NOT_LOADED = "can't be loaded"
EVALUATOR, JUDGE = "evaluator", "judge"
BRIEF_TIME = 946684800  # Every file and folder of a blind set is given this time, so that times show no order.


@dataclass(frozen=True)
class Scored:
    """What one method, at the version a comparison uses, says about one planned run."""

    method: str
    kind: str  # evaluator or judge
    point: str
    version: int | None  # None for a method that isn't loaded.
    run: PlannedRun
    run_id: str | None
    outcome: str | None  # As in the journal; None for a run not made or not ended.
    why: str | None  # None: `scores` is what this version says, which may be nothing.
    detail: str
    scores: tuple
    edited: bool
    stopped: dict | None = None  # The record's `stopped_by_check`, when it stopped before the experiment's `to`.
    chartless: bool = False  # A finished run that went past `results` and drew no chart.

    @property
    def after_stop(self) -> bool:
        return bool(self.stopped) and POINTS.index(self.point) > POINTS.index(self.stopped["point"])


def sealed(name: str, experiments: Path, *, series: Path, cases: Path, runs: Path,
           changed: list | None = None) -> Plan:
    """The sealed plan, to be read: what has changed since the start refuses nothing. It goes into `changed`, or
    without one is said here."""
    found = [] if changed is None else changed
    plan = open_series(name, experiments, series=series, cases=cases, runs=runs, changed=found)
    if plan is None:
        raise ValueError(f"Experiment '{name}' hasn't been run, so it has no runs to score, judge or compare")
    if changed is None:
        for one in found:
            print(f"Changed since the start: {one}")
    return plan


def _made(plan: Plan) -> list[tuple[PlannedRun, dict | None]]:
    """Each planned run with the journal's last entry for it."""
    last = {entry["place"]: entry for entry in read_journal(plan.folder)}
    return [(run, last.get(place)) for place, run in enumerate(plan.runs)]


def _ended(entry: dict | None) -> bool:
    return bool(entry) and entry["outcome"] in (FINISHED, FAILED)


def _named(run: PlannedRun) -> str:
    return f"{run.case}, {run.setup}, repeat {run.repeat}"


def score_series(plan: Plan, runs: Path, scores: Path, send) -> int:
    """Score every finished or failed run again with the evaluators the experiment was sealed with and those attached
    today. `send` brings Langfuse up to date. Returns the exit code."""
    failed = False
    for run, entry in _made(plan):
        if not _ended(entry):
            print(f"{_named(run)}: not scored, as it {'was lost or has not ended' if entry else 'was not made'}")
            continue
        folder = Path(runs).resolve() / entry["run_id"]
        print(f"{_named(run)}  {entry['run_id']} ({entry['outcome']})")
        try:
            checked, broken = set(), []
            new, unreached, _ = score(folder, scores, checked=checked, broken=broken,
                                      also=kept_evaluators(plan.methods))
            for name, point, version in sorted(checked):
                answers = sum(check_name(s) == name and s["metadata"]["point"] == point for s in new)
                print(f"  {point}  {name} v{version}: {answers} answer(s)")
            for s in new:
                if s["value"] == ERROR:
                    failed = True
                    about = s["metadata"]
                    print(f"  {about['point']}  {check_name(s)} v{about['version']}: ERROR "
                          f"{' '.join(s['comment'].split())}")
            for point, name, why in broken:
                failed = True
                print(f"  {point}  {name}: not loaded, so not scored: {' '.join(why.split())}")
            record = load_record(folder)
            for point in unreached:
                why = INHERITED if inherited(record, point) else NOT_REACHED
                print(f"  {point}: {why}, so nothing is scored there")
            send(folder, scores, checked)
        except Exception as error:
            failed = True
            print(f"  not scored: {type(error).__name__}: {error}")
    return 1 if failed else 0


def methods_used(plan: Plan) -> list[tuple]:
    """(name, kind, point, module, why) for each method kept at sealing, attached now or not. For one that can't be
    loaded, or that now judges at another point, `module` is None and `why` says why."""
    methods = methods_of(plan.evaluators) if plan.methods is None else plan.methods
    broken: list = []
    loaded = load_evaluators(broken=broken, also=kept_evaluators(methods))
    attached = {(name, point): module for point, name, module in loaded}
    failed = {(name, point): why for point, name, why in broken}
    found = []
    for name, kind, point in methods:
        if kind == EVALUATOR:
            module, why = attached.get((name, point)), failed.get((name, point), "")
        else:
            try:
                module, why = load_judge(name), "it now judges at another point"
                module = module if module.POINT == point else None
            except Exception as error:
                module, why = None, f"{type(error).__name__}: {error}"
        found.append((name, kind, point, module, "" if module else why))
    return found


def one_version(plan: Plan, runs: Path, scores: Path) -> list[Scored]:
    """For each method kept at sealing, at today's version, what it says about each planned run, in the order of
    the plan's runs."""
    made = _made(plan)
    found = []
    for name, kind, point, module, lost in methods_used(plan):
        of_method = [_scored(name, kind, point, module and module.VERSION, run, entry, Path(runs).resolve(), scores,
                             plan.stop, lost) for run, entry in made]
        # One judged run shown beside an unjudged one would tell who is ahead before the judging is over.
        if kind == JUDGE and any(one.why == NOT_SCORED and not one.detail for one in of_method):
            of_method = [Scored(**{**vars(one), "why": HIDDEN, "scores": ()}) if one.why is None else one
                         for one in of_method]
        found += of_method
    return found


def _scored(name: str, kind: str, point: str, version: int | None, run: PlannedRun, entry: dict | None, runs: Path,
            scores: Path, stop: str, lost: str) -> Scored:
    run_id = entry and entry["run_id"]
    outcome = entry and entry["outcome"]

    def give(why: str | None, detail: str = "", found: tuple = (), edited: bool = False, **more) -> Scored:
        return Scored(name, kind, point, version, run, run_id, outcome, why, detail, found, edited, **more)

    if not entry:
        return give(MISSING, "not made")
    if not _ended(entry):
        return give(LOST if outcome else MISSING, entry.get("why") or "started, its ending not noted")
    folder = runs / run_id
    try:
        record = load_record(folder)
        edited = bool(edit_mark(record))
        stopped = record.get("stopped_by_check") if outcome == FINISHED else None
        if stopped and POINTS.index(stopped["point"]) >= POINTS.index(stop):
            stopped = None
        chartless = (outcome == FINISHED and not stopped and not edited and not record.get("charts")
                     and POINTS.index(stop) > POINTS.index(RESULTS))
        give = partial(give, edited=edited, stopped=stopped, chartless=chartless)
        if inherited(record, point):
            return give(INHERITED)
        if not reached(record, point):
            return give(NOT_REACHED)
        if kind == JUDGE and outcome == FAILED:
            return give(NOT_REACHED, "only finished runs are judged")
        if lost:
            return give(NOT_LOADED, lost)
        here = []
        for s in read_scores(run_id, scores):
            about = s.get("metadata") or {}
            mine = check_name(s).startswith(f"{name}.") if kind == JUDGE else check_name(s) == name
            # A person's score brought back from Langfuse can have the same name.
            if (mine and s["source"] == CODE and (about.get("scorer") == "judge") == (kind == JUDGE)
                    and about.get("point") == point and about.get("version") == version):
                here.append(s)
        if errors := [s for s in here if s["value"] == ERROR]:
            return give(ERRORED, errors[0]["comment"])
        if here or kind == EVALUATOR and (name, point, version) in read_checks(run_id, scores):
            return give(None, found=tuple(here))
        # A detail on a judge's `not scored` says it can't be given the run, so no verdict is waited for.
        return give(NOT_SCORED, (kind == JUDGE and cant_judge(name, folder)) or "")
    except Exception as error:
        return give(MISSING, f"the run can't be read: {type(error).__name__}: {error}")


def _blind_file(plan: Plan, judge: str) -> Path:
    return plan.folder / f"blind-{judge}.json"


def brief_series(judge: str, plan: Plan, runs: Path, briefs: Path) -> int:
    """Write a brief for every finished run the judge can be given, replacing any earlier set."""
    load_judge(judge)
    kept = _blind_file(plan, judge)
    if kept.is_file():
        shutil.rmtree(json.loads(kept.read_text(encoding="utf-8"))["folder"], ignore_errors=True)
    made = _made(plan)
    due, out = [], []
    for run, entry in made:
        if entry and entry["outcome"] == FINISHED:
            due.append((run, entry["run_id"]))
        else:
            why = "it failed" if _ended(entry) else "it was lost or has not ended" if entry else "it was not made"
            out.append(f"{_named(run)}: {why}")
    random.SystemRandom().shuffle(due)  # What can't be set, such as a file's creation, must give no order away.
    folder = Path(briefs).resolve() / secrets.token_hex(8)
    blind = {"folder": str(folder), "runs": sorted(entry["run_id"] for _, entry in made if _ended(entry)),
             "briefs": {secrets.token_hex(8): run_id for _, run_id in due}}
    atomic_json(kept, blind)  # Before the briefs, so that a set that is cut off is still cleared next time.
    for (run, run_id), name in zip(due, list(blind["briefs"])):
        try:
            write_brief(judge, Path(runs).resolve() / run_id, target=folder / name)
        except Exception as error:
            del blind["briefs"][name]
            out.append(f"{_named(run)}  {run_id}: {type(error).__name__}: {error}")
            continue
        for path in [*(folder / name).iterdir(), folder / name]:
            os.utime(path, (BRIEF_TIME, BRIEF_TIME))
    atomic_json(kept, blind)
    if folder.exists():
        os.utime(folder, (BRIEF_TIME, BRIEF_TIME))
    if blind["briefs"]:
        print(f"{len(blind['briefs'])} brief(s), one folder each, in {folder}\nGive each to a fresh judge on its own. "
              "Keep each verdict as <its folder's name>.json, all in one folder, then give that folder to "
              "verdict-experiment.")
    else:
        print("No briefs: no run can be judged.")
    if out:
        print("Not judged:\n  " + "\n  ".join(out))
    return 0


def verdict_series(judge: str, plan: Plan, given: Path, model: str, runs: Path, scores: Path, send) -> int:
    """Check every verdict of the blind set, and only when all are usable store each. Giving it again repairs a
    storing that was cut off."""
    load_judge(judge)
    kept = _blind_file(plan, judge)
    if not kept.is_file():
        raise ValueError(f"Nothing stored: no briefs have been written for '{judge}'. Run brief-experiment first.")
    blind = json.loads(kept.read_text(encoding="utf-8"))
    made = _made(plan)
    if sorted(entry["run_id"] for _, entry in made if _ended(entry)) != blind["runs"]:
        raise ValueError("Nothing stored: the runs of this experiment have changed since the briefs were written. "
                         "Write them again with brief-experiment, and have them judged.")
    if not blind["briefs"]:
        raise ValueError("Nothing stored: there is no brief in this set")

    def store(name: str, keep: bool):
        return store_verdict(judge, Path(runs).resolve() / blind["briefs"][name], Path(given) / f"{name}.json",
                             model, scores, target=Path(blind["folder"]) / name, keep=keep)

    problems = []
    for name in sorted(blind["briefs"]):
        run_id = blind["briefs"][name]
        try:
            if not (Path(given) / f"{name}.json").is_file():
                raise ValueError(f"no file {name}.json in {given}")
            store(name, keep=False)
        except Exception as error:
            # By the brief's name only: which run it is stays unsaid until all are in.
            said = str(error).replace(str(Path(runs).resolve() / run_id), "the run").replace(run_id, "the run")
            problems.append(f"  {name}: {said}")
    if problems:
        raise ValueError(f"Nothing stored: {len(problems)} of {len(blind['briefs'])} verdicts are missing or "
                         "unusable.\n" + "\n".join(problems))

    of_run = {entry["run_id"]: run for run, entry in made if entry}
    for name, run_id in blind["briefs"].items():
        new, checked, _ = store(name, keep=True)
        print(f"{_named(of_run[run_id])}  {run_id}: {len(new)} score(s)")
        send(Path(runs).resolve() / run_id, scores, checked)
    return 0
