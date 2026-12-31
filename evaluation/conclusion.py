"""The owner's conclusion about a setup of a sealed experiment, and the list of experiments. No model is called.

Nothing here decides or suggests. Each conclusion is added to conclusions.json in the sealed folder, and the earlier
ones stay there.
"""

import fcntl
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.workspace import atomic_json

from . import compare
from .experiment import Plan, load_plan, open_series
from .scoring import load_method, read_case
from .series import FAILED, FINISHED, LOST, _spent, due, read_journal
from .series_scores import ERRORED, MISSING, NOT_LOADED, NOT_SCORED
from .setup_file import load_code

CONCLUSIONS = "conclusions.json"
VERDICTS = ("adopt", "reject", "not-proven")


def read_conclusions(folder: Path) -> list[dict]:
    """Every conclusion recorded, oldest first. None only when there is no file yet."""
    try:
        return json.loads((folder / CONCLUSIONS).read_text(encoding="utf-8"))["conclusions"]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError(f"The conclusions in {folder / CONCLUSIONS} can't be read. Don't delete the file, or what it "
                         f"records is lost. {type(error).__name__}: {error}") from error


def conclude(plan: Plan, setup: str, verdict: str, reason: str, runs: Path, scores: Path,
             changed: list[str] = ()) -> str:
    """Record the conclusion, with what it rests on and what a published claim would still lack. Returns it as
    text."""
    others = [name for name in plan.setups if name != plan.baseline]
    if setup not in others:
        raise ValueError(f"Nothing recorded: '{setup}' "
                         + ("is the baseline" if setup == plan.baseline else "isn't a setup of this experiment")
                         + f". A conclusion is about one of: {', '.join(others) or 'none'}")
    if verdict not in VERDICTS or not reason.strip():
        raise ValueError(f"Nothing recorded: give one of {', '.join(VERDICTS)}, and a reason")
    runs = Path(runs).resolve()

    last = {entry["place"]: entry for entry in read_journal(plan.folder)}
    ended, unfinished = {}, []
    for place, run in enumerate(plan.runs):
        if run.setup not in (plan.baseline, setup):
            continue
        entry = last.get(place)
        if entry and entry["outcome"] in (FINISHED, FAILED):
            ended[place] = entry["run_id"]
        else:
            why = "not made" if not entry else "lost" if entry["outcome"] == LOST else "not ended"
            unfinished.append(f"{run.case}, {run.setup}, repeat {run.repeat}: {why}")

    methods = compare._methods(plan, runs, scores)
    used = []
    for method in methods:
        if not compare._compared(plan, method):
            continue
        if method.lost:
            unfinished.append(f"{method.label}: {NOT_LOADED}")
            continue
        if method.hidden:
            unfinished.append(f"judge {method.name}: not all verdicts are in")
            continue
        found = [method.runs[compare._key(plan.runs[place])] for place in ended]
        if unscored := sum(one.why in (NOT_SCORED, MISSING, ERRORED) for one in found):
            unfinished.append(f"{method.label}: {unscored} run(s) not scored, or in error")
        used.append({"method": method.name, "point": method.point,
                     "version": next(iter(method.runs.values())).version})

    record = {"setup": setup, "verdict": verdict, "reason": reason.strip(),
              "recorded_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "runs": list(ended.values()), "methods": used,
              "compare_version": load_method("compare", sys.modules[compare.__name__])["version"],
              "unfinished": unfinished, "changed": list(changed),
              "lacks": _lacks(plan, setup, ended, runs), "luck": _luck(plan, setup, methods)}
    with (plan.folder / "conclusions.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        atomic_json(plan.folder / CONCLUSIONS, {"conclusions": [*read_conclusions(plan.folder), record]})
    return "\n".join([f"Recorded for experiment {plan.name}:", *_said(setup, read_conclusions(plan.folder))])


def _lacks(plan: Plan, setup: str, ended: dict, runs: Path) -> list[str]:
    """What a published claim of improvement would still lack."""
    lacks = []
    if plan.start:
        lacks.append(f"the whole chain: these runs started at {plan.start} and stopped after {plan.stop}, so this is "
                     "a lead")
    if patched := [name for name in (plan.baseline, setup)
                   if (load_code(name, plan.folder / "setups") or {}).get("patch")]:
        lacks.append(f"committed code: the version run by {' and '.join(patched)} has a patch")
    kept = {}  # What a setup uses from evaluation/, by name.
    for name in (plan.baseline, setup):
        for key, value in plan.differs.get(name, {}).items():
            # A replaced tool's value ends in its reference; one in src/ is fixed with the code.
            if key.startswith("checks.") or ".replace_tools." in key and not value.split(", ")[-1].startswith("src."):
                what = f"acting check {value}" if key.startswith("checks.") else f"replaced tool {value.split(', ')[-1]}"
                kept.setdefault(name, []).append(what)
    if kept:
        lacks.append("committed code: what is kept in evaluation/ isn't checked for being committed, and "
                     + "; ".join(f"{name} uses {', '.join(of)}" for name, of in kept.items()))
    sets: dict = {}
    for place, run_id in ended.items():
        try:
            found = (read_case(runs / run_id) or {}).get("set")
        except (OSError, ValueError, KeyError):
            found = None  # A case that can't be read isn't shown to be sealed.
        sets.setdefault(plan.runs[place].case, set()).add(found)
    targets = compare._cases(plan).get("target", [])
    unseen = sum(sets.get(case) == {"sealed"} for case in targets)
    if not targets or unseen < len(targets):
        lacks.append(f"unseen cases: {unseen} of {len(targets)} target cases are known to be sealed")
    return lacks


def _luck(plan: Plan, setup: str, methods: list) -> str:
    """A line for each scorer unless its good results on every target case went up beyond luck; then none for it."""
    measures = [one for one in compare._measures(plan, methods) if one.good]
    found = {one.scorer: one for one in measures}
    for method in methods:  # Those with nothing to compare.
        if compare._compared(plan, method) and (method.lost or method.hidden and compare._says(method)):
            found[method.label] = None
    if not found:
        return "Luck wasn't ruled out: good results can't be compared on the target cases."
    said = (_luck_of(plan, setup, scorer, good) for scorer, good in found.items())
    return "\n".join(line for line in said if line)


def _luck_of(plan: Plan, setup: str, scorer: str, good) -> str:
    """What to say of one scorer's good results; nothing when they went up beyond luck on every target case."""
    found = []
    targets = compare._cases(plan).get("target", [])
    for case in targets if good else []:
        ours, theirs = (compare._case_score(good, case, name) for name in (setup, plan.baseline))
        if ours is not None and theirs is not None:
            found.append(ours - theirs)
    if not found:
        return f"{scorer}: luck wasn't ruled out, as good results can't be compared on the target cases."
    result = compare.paired(found)
    number = str(len(found)) if len(found) == len(targets) else f"{len(found)} of {len(targets)} target cases"
    if not result.ruled_out:
        return f"{scorer}: luck wasn't ruled out for good results on the target cases ({number} compared)."
    if result.mean < 0:
        return (f"{scorer}: good results on the target cases went DOWN, beyond luck ({number} compared): they show no "
                "improvement.")
    if len(found) < len(targets):
        return f"{scorer}: luck was ruled out for good results on {number} only: the others couldn't be compared."
    return ""


def _day(moment: str) -> str:
    return str(datetime.fromisoformat(moment).astimezone().date())


def _verdict(one: dict) -> str:
    return f"{one['verdict'].replace('-', ' ')} ({_day(one['recorded_at_utc'])})"


def _said(setup: str, conclusions: list[dict]) -> list[str]:
    """The latest conclusion about a setup in full, then the earlier ones."""
    *earlier, now = [one for one in conclusions if one["setup"] == setup]
    methods = "; ".join(f"{m['method']} v{m['version']} at {m['point']}" for m in now["methods"]) or "no method"
    lines = [f"  {setup}: {_verdict(now)}", f"    Reason: {now['reason']}",
             f"    Rests on {len(now['runs'])} run(s), and on: {methods}; comparing v{now['compare_version']}."]
    for label, found in (("Unfinished when recorded", now["unfinished"]),
                         ("Changed since the start", now["changed"])):
        lines += [f"    {label}:", *(f"      {one}" for one in found)] if found else []
    lines += (["    A published claim would still lack:", *(f"      {one}" for one in now["lacks"])] if now["lacks"]
              else ["    For a published claim: none of whole chain, committed code and unseen cases is lacking."])
    lines += [f"    {one}" for one in now["luck"].splitlines()]
    lines += [f"    Earlier: {_verdict(one)}: {one['reason']}" for one in reversed(earlier)]
    return lines


def conclusions_text(plan: Plan) -> str:
    conclusions = read_conclusions(plan.folder)
    lines = [line for setup in plan.setups if any(one["setup"] == setup for one in conclusions)
             for line in _said(setup, conclusions)]
    return "\n".join(["Conclusions recorded:", *lines]) if lines else "Conclusions recorded: none."


def list_experiments(experiments: Path, *, series: Path, setups: Path, cases: Path, runs: Path) -> str:
    """Every experiment that has a file or a sealed folder, newest first: by when it was sealed, or before that by
    when its file was last written."""
    names = {path.stem for path in Path(experiments).glob("*.yaml")}
    names |= {path.name for path in Path(series).glob("*") if path.is_dir() and not path.name.startswith(".")}
    runs = Path(runs).resolve()
    found = []
    for name in sorted(names):
        folder, file = Path(series).resolve() / name, Path(experiments) / f"{name}.yaml"
        try:
            there = folder if folder.is_dir() else file
            when = datetime.fromtimestamp(there.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
            if folder.is_dir():
                plan = open_series(name, experiments, series=series, cases=cases, runs=runs, changed=[])
                when = plan.sealed_at
                entries, conclusions = read_journal(folder), read_conclusions(folder)
            else:
                plan = load_plan(name, experiments, setups=setups, cases=cases, runs=runs)
                entries, conclusions = [], []
            lines = [f"{name}: {_far(plan, entries)}", f"  Question: {plan.question}"]
            for setup in plan.setups:
                if setup == plan.baseline:
                    continue
                of_setup = [one for one in conclusions if one["setup"] == setup]
                said = f"{_verdict(of_setup[-1])}: {of_setup[-1]['reason']}" if of_setup else "no conclusion"
                lines.append(f"  {setup}: {said}")
            lines.append(f"  Cost: USD {_spent(entries, runs):.2f} of a cap of USD {plan.cap_usd:.2f}")
        except Exception as error:  # One that can't be read doesn't stop the list.
            lines = [f"{name}: can't be read", f"  {type(error).__name__}: {error}"]
        found.append((when, lines))
    if not found:
        return f"No experiments: none in {experiments} or {series}."
    return "\n\n".join(f"{_day(when)}  " + "\n".join(lines) for when, lines in
                       sorted(found, key=lambda one: one[0], reverse=True))


def _far(plan: Plan, entries: list[dict]) -> str:
    """Not started, unfinished or finished, with the runs that failed or are missing."""
    if not entries:
        return f"not started ({len(plan.runs)} runs planned)"
    left = missing = 0
    for place in range(len(plan.runs)):
        outcomes = [entry["outcome"] for entry in entries if entry["place"] == place]
        if due(entries, place) or outcomes[-1] is None:
            left += 1
        elif outcomes[-1] == LOST:
            missing += 1
    text = f"unfinished, {left} of {len(plan.runs)} runs left" if left else f"finished, {len(plan.runs)} runs planned"
    if failed := sum(entry["outcome"] == FAILED for entry in entries):
        text += f"; {failed} failed by FactFlow"
    return text + (f"; {missing} lost twice, so missing" if missing else "")
