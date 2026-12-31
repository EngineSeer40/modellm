"""An experiment as a file in experiments/: one question, its setups and cases, the runs in order and their cost.

Reading a plan calls no model and sends nothing, and nothing is kept. A setup that names `code` is tried as `run`
tries it, with that version in a temporary folder that is removed again.

Before its first paid run an experiment is sealed in series/<name>/: the file as it was, the runs, what identifies
their sources, and each setup as a file with its code fixed. Every run is then made from that folder.
"""

import hashlib
import itertools
import json
import math
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

import yaml

from src.core.contracts import CONTRACT_VERSION
from src.context_cost import COST_EXPERIMENT_STAGES
from src.points import INTAKE, PAGE, POINTS, RESULTS
from src.setup import STAGE_AGENTS, Setup
from src.usage import AGENTS as USAGE_NAMES
from src.workspace import atomic_json, validate_submission

from . import code_version
from .case import CASES, load_case
from .code_version import exported
from .judging import load_judge
from .part_run import AGENT_AT, ALLOWED, GATE_AGENTS, STARTS, _file_hashes, _made_with, _read_source, _sha256
from .running import MAX_COST_USD, NAMES, RUNS, code_state, run_settings
from .scoring import EVALUATION, is_simulated, load_evaluators, load_record
from .setup_file import (LONGEST_NAME, SETUPS, _Loader, changed_things, load_check, load_code, load_setup,
                         load_setup_and_data, read_yaml, setup_from_data, setup_record)
from .show import find_run
from .tracing import MAX_VALUE

EXPERIMENTS = Path(__file__).parent / "experiments"
SERIES = Path(__file__).parent / "series"
SEALED = "series.json"  # In a sealed folder, beside experiment.yaml and setups/.
KEYS = ("question", "expect", "might_worsen", "cap_usd", "from", "to", "baseline", "setups", "vary", "cases",
        "repeats", "evaluators", "read_as", "allow")
STATABLE = tuple(name for name in ALLOWED if name != "other-setup")  # What `allow` may name.
KINDS = ("target", "guard")
AS_DEFAULT = "default"  # In `vary`: this switch is left out, so it stays as in the app.
LONGEST_VALUE = 60  # A longer value of a switch is named by its place in the list.


class _PlanLoader(_Loader):
    """YAML reads 261228_1521, the start of a run's ID, as a number. Here it stays text."""


_PlanLoader.add_constructor("tag:yaml.org,2002:int", lambda loader, node: (
    node.value if "_" in node.value else loader.construct_yaml_int(node)))


@dataclass(frozen=True)
class PlannedSetup:
    name: str
    setup: Setup
    used: dict  # What evaluation.json would hold of it.
    code: dict | None  # The version of the code it names.
    data: dict  # What its file holds, or would hold for one built by `vary`, with prompt texts in full.
    version: tuple | None  # For a setup that names code: the full commit, and the patch's bytes or None.
    older_dbt: bool = False  # Its code is from before dbt_model_id, so runs the dbt engineer on model_id.


@dataclass(frozen=True)
class PlannedRun:
    case: str
    kind: str  # target or guard
    source: Path | None  # The run it starts from; None runs the whole chain.
    setup: str
    repeat: int


@dataclass(frozen=True)
class Estimate:
    usd: float | None  # For one run; None when no earlier run can tell.
    runs: int  # How many earlier runs it rests on.
    unknown: int  # Earlier runs left out because their cost isn't fully known.


@dataclass(frozen=True)
class Plan:
    name: str
    question: str
    expect: str
    might_worsen: str
    read_as: str
    cap_usd: float
    start: str | None
    stop: str
    baseline: str
    setups: dict[str, PlannedSetup]
    evaluators: tuple[str, ...]
    runs: tuple[PlannedRun, ...]  # In the order they are made.
    estimates: dict  # By (case, setup).
    notes: tuple[str, ...]  # What a source run would have to be allowed.
    made_by: tuple[str, ...]  # The code that made each source run.
    allow: dict  # By (case, setup): what that run passes to `run_part` as `allow`.
    folder: Path | None  # The sealed folder; None for a plan that isn't sealed.
    sealed_at: str | None
    differs: dict = field(default_factory=dict)  # Of a sealed plan: by setup, what differs from the app's default.
    methods: tuple | None = None  # Of a sealed plan: what `methods_of` said at sealing, which may be nothing.


def load_plan(name: str, root: Path = EXPERIMENTS, *, setups: Path = SETUPS, cases: Path = CASES,
              runs: Path = RUNS, sealed: dict | None = None) -> Plan:
    """The experiment in <root>/<name>.yaml, checked in full. Any problem is refused. `sealed` is what a sealed
    folder's series.json holds: its setups, then in `setups`, its sources and its runs are taken as they are."""

    def refuse(problem: str):
        raise ValueError(f"Experiment '{name}': {problem}")

    data = read_yaml(_file(name, root), refuse, _PlanLoader)
    if not isinstance(data, dict):
        refuse("expected named fields")
    if unknown := [str(key) for key in data if key not in KEYS]:
        refuse(f"unknown key: {', '.join(unknown)}. The keys are {', '.join(KEYS)}")
    if empty := [key for key, value in data.items() if value is None]:
        refuse(f"'{empty[0]}' has no value; leave it out if it isn't needed")
    for key in ("question", "cap_usd", "cases"):
        if key not in data:
            refuse(f"missing '{key}'")
    for key in ("question", "expect", "might_worsen", "read_as"):
        if key in data and not (isinstance(data[key], str) and data[key].strip()):
            refuse(f"'{key}' must be text")
    cap = data["cap_usd"]
    if type(cap) not in (int, float) or not (math.isfinite(cap) and cap > 0):
        refuse(f"'cap_usd' must be a number above 0, not {cap!r}")

    start, stop = data.get("from"), data.get("to", PAGE)
    if start is None and "to" in data:
        refuse("'to' needs 'from': without it the whole chain runs")
    if start is not None and (start not in STARTS or stop not in POINTS or POINTS.index(stop) <= POINTS.index(start)):
        refuse(f"a run can start at {', '.join(STARTS)} and stop at a later point, not from {start} to {stop}")

    stated = data.get("allow", [])
    if not (isinstance(stated, list) and all(one in STATABLE for one in stated)):
        refuse(f"'allow' must be a list of names from {', '.join(STATABLE)}")

    settings = run_settings(Path(runs).resolve(), MAX_COST_USD)
    if sealed:
        # The app's models as they were. Sealed without a dbt_model_id, the dbt engineer ran on model_id.
        settings = replace(settings, **{"dbt_model_id": sealed["models"]["model_id"], **sealed["models"]})
        for entry in (entry for kind in data["cases"].values() for entry in kind if start):
            entry["source"] = sealed["sources"][entry["case"]]["folder"]
    chosen = _cases(data["cases"], start, cases, settings, refuse)
    planned = _setups({"setups": sealed["setups"]} if sealed else data, chosen, start, setups, settings, refuse)
    baseline = data.get("baseline", next(iter(planned)))
    if not isinstance(baseline, str) or baseline not in planned:
        refuse(f"the baseline '{baseline}' isn't one of the setups: {', '.join(planned)}")
    if start and stop != PAGE:
        _check_reach(planned, baseline, stop, refuse)
    checked = _check_sources(chosen, planned, start, stated, settings, refuse) if start else None
    notes, made_by, allow = checked or ((), (), {})
    if stated and not start:
        refuse(f"'allow' names {', '.join(stated)}, which no source run needs; take it out")
    repeats = _repeats(data.get("repeats", 1), planned, refuse)
    for setup, count in repeats.items():
        if len(f"{name} {setup} r{count}") > MAX_VALUE:
            refuse(f"'{name} {setup} r{count}' is longer than the {MAX_VALUE} characters an experiment's name may have")
    if sealed:
        order = tuple(PlannedRun(**{**run, "source": run["source"] and Path(run["source"])}) for run in sealed["runs"])
    else:
        order = _order(chosen, repeats)
    allow = {(case.name, setup): allow.get((case.name, setup), ()) for case, _, _ in chosen for setup in planned}
    first, last = start or INTAKE, stop
    agents = [agent for point, agent in AGENT_AT.items()
              if POINTS.index(first) < POINTS.index(point) <= POINTS.index(last)]
    if POINTS.index(last) > POINTS.index(RESULTS):
        agents.append("plotter")
    earlier = _earlier(runs)
    estimates = {(run.case, run.setup): _estimate(earlier.get(run.case, ()), planned[run.setup].used, agents)
                 for run in order}
    return Plan(name, data["question"], data.get("expect", ""), data.get("might_worsen", ""),
                data.get("read_as", ""), float(cap), start, stop, baseline, planned,
                _evaluators(data.get("evaluators", []), refuse, sealed and sealed["methods"]), order, estimates,
                notes, made_by, allow, None, None)


def _file(name: str, root: Path) -> Path:
    """The experiment's file."""

    def refuse(problem: str):
        raise ValueError(f"Experiment '{name}': {problem}")

    if not name or Path(name).name != name or len(name) > LONGEST_NAME:
        refuse(f"give the name of a file in {root}, without .yaml")
    path = Path(root) / f"{name}.yaml"
    if not path.is_file():
        there = ", ".join(sorted(file.stem for file in Path(root).glob("*.yaml"))) or "none"
        refuse(f"no file {path}. The experiments are: {there}")
    return path


def seal(name: str, root: Path = EXPERIMENTS, *, series: Path = SERIES, setups: Path = SETUPS,
         cases: Path = CASES, runs: Path = RUNS) -> Plan:
    """Fix the experiment in series/<name>/, once, before its first paid run, and return the sealed plan.

    It is put together in a folder beside it and renamed into place when it is whole and has been read back, so a
    sealing that is cut off isn't taken for a finished one, and only one of two processes can seal.
    """

    def refuse(problem: str):
        raise ValueError(f"Experiment '{name}' can't be sealed: {problem}")

    text = _file(name, root).read_bytes()
    folder = Path(series).resolve() / name
    if folder.exists():
        refuse(f"{folder} is already there")
    plan = load_plan(name, root, setups=setups, cases=cases, runs=runs)
    models = run_settings(Path(runs).resolve(), MAX_COST_USD)
    today = None
    if any(one.version is None for one in plan.setups.values()):
        with tempfile.TemporaryDirectory() as temporary:
            state = code_state(Path(temporary), code_version.REPO)
            if "git_error" in state:
                refuse(f"today's code can't be recorded. {state['git_error']}")
            today = (state["commit"], (Path(temporary) / state["patch"]).read_bytes() if state["patch"] else None)

    try:
        folder.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{name}-", dir=folder.parent))
        try:
            (staging / "experiment.yaml").write_bytes(text)
            (staging / "setups").mkdir()
            for one in plan.setups.values():
                _write_setup(staging / "setups", one, one.version or today)
            sources = {run.case: run.source for run in plan.runs if run.source}
            record = {
                "experiment": name, "sealed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "cap_usd": plan.cap_usd,
                "models": {"model_id": models.model_id, "dbt_model_id": models.dbt_model_id,
                           "plotting_model_id": models.plotting_model_id},
                "setups": list(plan.setups),
                "methods": methods_of(plan.evaluators),
                "differs": {one.name: _things(one) for one in plan.setups.values()},  # As the person wrote them.
                "runs": [{**asdict(run), "source": run.source and str(run.source)} for run in plan.runs],
                "sources": {case: {"run_id": load_record(source)["run_id"], "folder": str(source),
                                   "files": _source_files(source)} for case, source in sources.items()},
                "cases": {run.case: _file_hashes(Path(cases) / run.case) for run in plan.runs},
                **_evaluation_code(staging / "setups", plan.setups, models),
            }
            atomic_json(staging / SEALED, record)
            # Read back as every run will take it, before it counts.
            load_plan(name, root, setups=staging / "setups", cases=cases, runs=runs, sealed=record)
            os.rename(staging, folder)  # Fails when another process has put its own there.
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    except OSError as error:
        refuse(f"{folder} can't be written. {type(error).__name__}: {error}")
    return open_series(name, root, series=series, cases=cases, runs=runs)


def open_series(name: str, root: Path = EXPERIMENTS, *, series: Path = SERIES, cases: Path = CASES,
                runs: Path = RUNS, changed: list | None = None) -> Plan | None:
    """The sealed plan, or None when the experiment isn't sealed. Refused when the experiment's file, a source
    run, a case, a replaced tool or an acting check isn't what it was.

    With a list as `changed`, the experiment is only to be read: nothing of that is refused but added to the list,
    and the plan is taken from the sealed folder alone. Such a plan can't make runs.
    """

    def refuse(problem: str):
        raise ValueError(f"Experiment '{name}' is sealed and can't go on: {problem}")

    def differs(problem: str):
        if changed is None:
            refuse(problem)
        changed.append(problem)

    folder = Path(series).resolve() / name
    reading = changed is not None and name and Path(name).name == name and folder.is_dir()
    path = Path(root) / f"{name}.yaml" if reading else _file(name, root)
    if not folder.exists():
        return None
    try:
        record = json.loads((folder / SEALED).read_text(encoding="utf-8"))
        text = (folder / "experiment.yaml").read_bytes()
    except (OSError, ValueError) as error:
        refuse(f"{folder} can't be read ({type(error).__name__}: {error})")
    if not path.is_file() or path.read_bytes() != text:
        differs(f"{path} has changed since it was sealed. Put it back as in {folder / 'experiment.yaml'}, or give "
                "the changed experiment a name of its own")
    for case, source in record["sources"].items():
        if _source_files(Path(source["folder"])) != source["files"]:
            differs(f"the source run of case {case}, {source['folder']}, is gone or has changed")
    for case, files in record["cases"].items():
        if _file_hashes(Path(cases) / case) != files:
            differs(f"case '{case}' is gone or has changed")
    try:
        now = _evaluation_code(folder / "setups", record["setups"], run_settings(Path(runs).resolve(), MAX_COST_USD))
    except Exception as error:
        differs(f"its replaced tools and acting checks can't be checked ({type(error).__name__}: {error})")
        now = None
    for kind, label in (("tools", "replaced tool"), ("checks", "acting check")):
        if now and (moved := [one for one, was in record[kind].items() if now[kind].get(one) != was]):
            differs(f"the file or version of the {label} {', '.join(moved)} isn't what it was at the start")
    if changed is not None:
        return _as_sealed(folder, record)
    plan = load_plan(name, root, setups=folder / "setups", cases=cases, runs=runs, sealed=record)
    return replace(plan, folder=folder, sealed_at=record["sealed_at_utc"], differs=record.get("differs", {}),
                   methods=_kept(record))


def _as_sealed(folder: Path, record: dict) -> Plan:
    """What reading a finished experiment needs, from its sealed folder alone. It names the setups and no more."""

    def refuse(problem: str):
        raise ValueError(f"{folder / 'experiment.yaml'}: {problem}")

    data = read_yaml(folder / "experiment.yaml", refuse, _PlanLoader)
    order = tuple(PlannedRun(**{**run, "source": run["source"] and Path(run["source"])}) for run in record["runs"])
    stated = tuple(data.get("allow", []))
    made_by = tuple(_made_line(case, source["run_id"], Path(source["folder"]))
                    for case, source in record["sources"].items())
    return Plan(record["experiment"], data["question"], data.get("expect", ""), data.get("might_worsen", ""),
                data.get("read_as", ""), float(record["cap_usd"]), data.get("from"), data.get("to", PAGE),
                data.get("baseline", record["setups"][0]), dict.fromkeys(record["setups"]),
                tuple(data.get("evaluators", [])), order, {}, (), made_by,
                {(run.case, run.setup): stated for run in order}, folder, record["sealed_at_utc"],
                record.get("differs", {}), _kept(record))


def _kept(record: dict) -> tuple | None:
    """The methods a sealed folder says were kept, or None when it doesn't say."""
    return tuple(record["methods"]) if "methods" in record else None


def _made_line(case: str, run_id: str, source: Path) -> str:
    """Which code made a source run."""
    try:
        was = json.loads((source / EVALUATION).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        was = {}
    commit = None if "git_error" in was else was.get("commit")
    made = (f"by commit {commit[:12]}, {'patched' if was.get('patch') else 'with no patch'}" if commit
            else "by code that isn't recorded")
    return f"The source of case {case}, run {run_id}, was made {made}."


def _write_setup(folder: Path, one: PlannedSetup, version: tuple) -> None:
    """The setup as a file that `run` and `part` take, with the app's models named and its code fixed."""
    commit, patch = version
    data = {key: value for key, value in one.data.items() if key != "code"}
    agents = data.get("agents") or {}
    data["agents"] = {name: {**(agents.get(name) or {}), "model": own["model"]}
                      for name, own in one.used["content"]["agents"].items()}
    data["code"] = {"commit": commit}
    if patch is not None:
        data["code"]["patch"] = f"{hashlib.sha256(patch).hexdigest()[:16]}.patch"
        (folder / data["code"]["patch"]).write_bytes(patch)
    (folder / f"{one.name}.yaml").write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                                             encoding="utf-8")


def _source_files(folder: Path) -> dict[str, str]:
    """A fingerprint of each file that a start from this run reads."""
    found = [folder / name for name in ("result.json", "evaluation.json", "modellm.duckdb", "dbt/dbt_project.yml")]
    found += sorted((folder / "dbt" / "models").rglob("*"))
    return {path.relative_to(folder).as_posix(): _sha256(path) for path in found if path.is_file()}


def _evaluation_code(folder: Path, setups, settings) -> dict:
    """What of today's evaluation code the sealed setups use: their replaced tools and acting checks."""
    tools, checks = {}, {}
    for name in setups:
        setup = load_setup(name, folder)
        # A tool in src/ is fixed with the code, so today's file doesn't matter.
        tools |= {reference: found for reference, found in setup_record(name, setup, settings)["tool_files"].items()
                  if not reference.startswith("src.")}
        for check in (setup.checks or {}).values():
            module = load_check(check)
            checks[check] = {"version": module.VERSION, "sha256": _sha256(Path(module.__file__))}
    return {"tools": tools, "checks": checks}


def _cases(given, start, root: Path, settings, refuse) -> list[tuple]:
    """(case, target or guard, source run), targets first."""
    if not isinstance(given, dict) or not given or set(given) - set(KINDS):
        refuse(f"'cases' needs lists named {' and '.join(KINDS)}")
    found = []
    for kind in KINDS:
        entries = given.get(kind, [])
        if not isinstance(entries, list):
            refuse(f"cases.{kind} must be a list")
        for entry in entries:
            if not (isinstance(entry, dict) and isinstance(entry.get("case"), str)
                    and not set(entry) - {"case", "source"}):
                refuse(f"each of cases.{kind} is {{case: <name>}}, with a source run when 'from' is given; "
                       f"not {entry!r}")
            name, source = entry["case"], entry.get("source")
            if name in [one.name for one, _, _ in found]:
                refuse(f"case '{name}' is listed twice")
            try:
                case = load_case(name, root)
                validate_submission([(path.name, path.read_bytes()) for path in case.files], case.request, settings)
            except ValueError as error:
                refuse(str(error))
            if start is None and "source" in entry:
                refuse(f"case '{name}' has a source, which is only used with 'from'")
            if start is not None:
                if not isinstance(source, str) or not source.strip():
                    refuse(f"case '{name}' needs a source run, as text, because 'from' is given")
                try:
                    source = find_run(source).resolve()
                except ValueError as error:
                    refuse(f"case '{name}': {error}")
            found.append((case, kind, source))
    if not found:
        refuse("'cases' names no case")
    return found


def _setups(data: dict, chosen, start, root: Path, settings, refuse) -> dict[str, PlannedSetup]:
    """The setups by name, from files or built by `vary`, each checked as `run` and `part` check one."""
    if ("setups" in data) == ("vary" in data):
        refuse("give 'setups' or 'vary', one and not both")
    if "setups" in data:
        names = data["setups"]
        if not (isinstance(names, list) and names and all(isinstance(one, str) for one in names)):
            refuse("'setups' must be a list of setups' names")
        if twice := [one for one in names if names.count(one) > 1]:
            refuse(f"setup '{twice[0]}' is listed twice")
        given = dict.fromkeys(names)
    else:
        given = _combinations(data["vary"], refuse)

    planned = {}
    for name, written in given.items():
        try:
            fixed, older_dbt = None, False
            if written is None:
                (setup, written), code = load_setup_and_data(name, root), load_code(name, root)
            else:
                body = json.loads(json.dumps(written))  # A copy: a prompt file's text goes into it.
                code = body.pop("code", None)
                setup = setup_from_data(body, root, refuse)
                written = {**body, **({"code": code} if code else {})}
            if setup.provider:
                raise ValueError(f"it names the provider {setup.provider}. An experiment is made of Bedrock runs only")
            setup.check_prices(settings.region)
            setup.check_regions(settings.region)
            used = setup_record(name, setup, settings)
            if outside := [one for one in used["tool_files"] if not one.startswith(("evaluation.", "src."))]:
                raise ValueError(f"the replacement tool {outside[0]} must be in evaluation/ or src/, as every run "
                                 "of an experiment is made by a fixed version of the code")
            with exported(code, root) as version:
                if version:
                    theirs, older_dbt = version.settings(settings), not version.own_dbt_model
                    used, fixed = version.mark(setup_record(name, setup, theirs)), (version.commit, version.patch)
                    for case, _, _ in chosen:
                        version.check(theirs, used, case={"name": case.name, "facts": case.facts},
                                      contract=CONTRACT_VERSION if start else None)
        except ValueError as error:
            refuse(f"setup '{name}': {error}")
        planned[name] = PlannedSetup(name, setup, used, code, written, fixed, older_dbt)
    return planned


def _combinations(vary, refuse) -> dict[str, dict]:
    """Every combination of the values listed for each switch, as the data a setup's file would hold, by a name
    made of them."""
    if not (isinstance(vary, dict) and vary and all(isinstance(path, str) and all(path.split("."))
                                                     for path in vary)):
        refuse("'vary' needs switches, each a path as a setup's file has it, with a list of values")
    for path, values in vary.items():
        if not isinstance(values, list) or not values:
            refuse(f"vary.{path} needs a list of values")
        if any(value is None for value in values):
            refuse(f"vary.{path} has an empty value; write {AS_DEFAULT} to leave the switch as it is")
        if any(value in values[:at] for at, value in enumerate(values)):
            refuse(f"vary.{path} lists a value twice")
        if within := [other for other in vary if other.startswith(f"{path}.")]:
            refuse(f"vary.{within[0]} is inside vary.{path}; give one of them")

    def label(value, at: int) -> str:
        if value is True:  # A bare `on` is read by YAML as true.
            return "on"
        if isinstance(value, list):
            value = "+".join(map(str, value)) or "none"
        text = str(value)
        usable = not isinstance(value, dict) and len(text) <= LONGEST_VALUE and not set("\n/\\") & set(text)
        return text if usable else f"value{at + 1}"

    found = {}
    for chosen in itertools.product(*(list(enumerate(values)) for values in vary.values())):
        name = " ".join(f"{path.removeprefix('agents.')}={label(value, at)}"
                        for path, (at, value) in zip(vary, chosen))
        data: dict = {}
        for path, (_, value) in zip(vary, chosen):
            if value == AS_DEFAULT:
                continue
            *above, last = path.split(".")
            place = data
            for part in above:
                place = place.setdefault(part, {})
            place[last] = value
        if name in found:
            refuse(f"two combinations are both named '{name}'")
        found[name] = data
    return found


def _check_reach(planned: dict, baseline: str, stop: str, refuse) -> None:
    """Refuse a setup that differs from the baseline only in what never runs, because the runs end at `stop`."""
    last = POINTS.index(stop)
    ran = {agent for point, agent in AGENT_AT.items() if POINTS.index(point) <= last}
    ran |= {"plotter"} if last > POINTS.index(RESULTS) else set()

    def agent_things(one: PlannedSetup, agent: str) -> dict:
        content = one.used["content"]
        own = _made_with(content, one.used["tool_files"], agent, {}, None)
        own.pop("checks", None)  # Compared by point.
        if agent == "analyst":  # Its findings are a stage of their own.
            own["finding_experiments"] = sorted(n for n in content["cost_experiments"]
                                                if COST_EXPERIMENT_STAGES.get(n) == "analytical finding")
        own["gates"] = {gate: state for gate, state in content.get("gates", {}).items()
                        if GATE_AGENTS[gate] == agent}
        return own

    base = planned[baseline]
    for name, one in planned.items():
        if base.code or one.code:  # What another version of the code changes can't be told.
            continue
        changed = {}
        for agent in NAMES:
            ours, theirs = agent_things(one, agent), agent_things(base, agent)
            if keys := [key for key in sorted(ours.keys() | theirs.keys()) if ours.get(key) != theirs.get(key)]:
                changed[agent] = keys
        points = [point for point in POINTS
                  if (one.setup.checks or {}).get(point) != (base.setup.checks or {}).get(point)]
        if (changed or points) and not set(changed) & ran and all(POINTS.index(point) > last for point in points):
            named = [f"the {NAMES[agent]}'s {', '.join(keys)}" for agent, keys in changed.items()]
            named += [f"the check at {point}" for point in points]
            refuse(f"setup '{name}' differs from the baseline only in what never runs, as the runs stop after "
                   f"{stop}: {'; '.join(named)}")


def _check_sources(chosen, planned: dict, start: str, stated: list, settings, refuse) -> tuple:
    """Each source run must be one `part` can start from, and no setup may differ, before the start, from what made
    it, its code aside. Where the source records no setup, the app's default is what a setup is compared with.

    Returns what `part` would have to be allowed, the code that made each source, and what each case and setup
    passes to `run_part` as `allow`.
    """
    plain = setup_record("default", Setup(), settings)
    default = {agent: _made_with(plain["content"], plain["tool_files"], agent, {}, None) for agent in NAMES}
    before = POINTS[:POINTS.index(start) + 1]
    notes, made_by, allow, unstated, wanted = {}, {}, {}, {}, set()
    for case, _, source in chosen:
        for name, one in planned.items():
            used = one.used
            try:
                record = load_record(source)
                given = _read_source(source, start, used, settings, ALLOWED)
            except (OSError, ValueError) as error:
                refuse(f"case '{case.name}': {error}")
            made_of = (given["case"] or {}).get("name")
            if made_of != case.name:
                refuse(f"case '{case.name}': its source run {record['run_id']} was of "
                       f"{f'case {made_of!r}' if made_of else 'no case'}")
            changes = []
            for agent, theirs in given["made_with"].items():
                theirs = default[agent] if theirs is None else theirs
                ours = _made_with(used["content"], used["tool_files"], agent, used.get("check_versions", {}), None)
                # Where an older version's code alone gives the dbt engineer another model, that is the code too.
                aside = {"code"}
                if agent == "dbt_engineer" and one.older_dbt and ours["model"] == settings.model_id:
                    aside.add("model")
                if keys := [key for key in sorted(theirs.keys() | ours.keys())
                            if key not in aside and theirs.get(key) != ours.get(key)]:
                    changes.append(f"the {NAMES[agent]}'s {', '.join(keys)}")
            # No agent hands over at intake, so a check there is looked for on its own.
            if INTAKE in (one.setup.checks or {}) and INTAKE in before:
                changes.append("the check at intake")
            if changes:
                refuse(f"setup '{name}' changes what comes before {start}, which run {record['run_id']} holds fixed: "
                       + "; ".join(changes))
            # Nothing but the code can differ by now, so another setup means other code.
            code_only = "other-setup" in given["needed"]
            allow[case.name, name] = (*stated, *(["other-setup"] if code_only else []))
            for label, why in given["allowed"].items():
                if not (label == "other-setup" and code_only):
                    notes[f"The source of case {case.name}: {why}. `part` would need --allow {label}."] = None
            wanted |= given["needed"].keys()
            unstated |= {label: f"case {case.name}: {why}" for label, why in given["needed"].items()
                         if label != "other-setup" and label not in stated}
            made_by[_made_line(case.name, record["run_id"], source)] = None
    if unstated:
        refuse("a source run can only be used if the experiment says so. "
               + " ".join(f"In {why}." for why in unstated.values())
               + f" To use it, and have the runs say so, write in the file: allow: [{', '.join([*stated, *unstated])}]")
    if unused := [one for one in stated if one not in wanted]:
        refuse(f"'allow' names {', '.join(unused)}, which no source run needs; take it out")
    return tuple(notes), tuple(made_by), allow


def _repeats(given, planned: dict, refuse) -> dict[str, int]:
    """A number for every setup, or one for each setup named; a setup not named runs once."""
    each = given if isinstance(given, dict) else dict.fromkeys(planned, given)
    if unknown := [str(name) for name in each if name not in planned]:
        refuse(f"'repeats' names no setup of this experiment: {', '.join(unknown)}")
    for count in each.values():
        if type(count) is not int or count < 1:
            refuse(f"repeats must be whole numbers of at least 1, not {count!r}")
    return {name: each.get(name, 1) for name in planned}


def _order(chosen, repeats: dict[str, int]) -> tuple[PlannedRun, ...]:
    """Setups take turns case by case, and which one goes first moves on each time."""
    order = []
    for repeat in range(1, max(repeats.values()) + 1):
        due = [name for name, count in repeats.items() if count >= repeat]
        for at, (case, kind, source) in enumerate(chosen):
            first = (at + repeat - 1) % len(due)
            order += [PlannedRun(case.name, kind, source, name, repeat) for name in due[first:] + due[:first]]
    return tuple(order)


def _evaluators(given, refuse, kept=None) -> tuple[str, ...]:
    """The evaluators and judges the file names. Refused when a scorer the experiment uses can't be loaded: those
    named, or every attached evaluator when none is. A sealed experiment uses the methods it kept, `kept`, whatever
    evaluators.yaml says now."""
    if not (isinstance(given, list) and all(isinstance(name, str) for name in given)):
        refuse("'evaluators' must be a list of names")
    broken: list = []
    sealed = kept_evaluators(kept or ())
    attached = [name for _, name, _ in load_evaluators(broken=broken, also=sealed)]
    if kept is None:
        unusable = [(name, why) for _, name, why in broken if not given or name in given]
    else:
        unusable = [(name, why) for point, name, why in broken if (point, name) in sealed]
        for name, kind, _ in kept:
            if kind == "judge":
                try:
                    load_judge(name)
                except Exception as error:
                    unusable.append((name, f"{type(error).__name__}: {error}"))
    if unusable:
        refuse("; ".join(f"'{name}' can't be loaded ({why})" for name, why in unusable))
    for name in given if kept is None else ():
        if name not in attached:
            try:
                load_judge(name)
            except ValueError:
                refuse(f"unknown evaluator '{name}': neither attached in evaluators.yaml "
                       f"({', '.join(attached)}) nor a judge in judges/")
    return tuple(given)


def methods_of(named: tuple) -> list[list[str]]:
    """Each method a comparison uses, as [name, evaluator or judge, point]: the named ones, or every attached
    evaluator and no judge when none is named. An evaluator that can't be loaded is one of them all the same."""
    broken: list = []
    attached = [(point, name) for point, name, _ in load_evaluators(broken=broken)]
    attached += [(point, name) for point, name, _ in broken]
    named = named or tuple(name for _, name in attached)
    found = [[name, "evaluator", point] for point, name in attached if name in named]
    return found + [[name, "judge", load_judge(name).POINT] for name in named
                    if name not in [one for _, one in attached]]


def kept_evaluators(methods) -> list[tuple[str, str]]:
    """(point, name) of each evaluator among an experiment's methods."""
    return [(point, name) for name, kind, point in methods or () if kind == "evaluator"]


def _earlier(runs: Path) -> dict[str, list[list[dict]]]:
    """For each case, what each agent used in every finished run of it on Bedrock."""
    found: dict = {}
    for path in sorted(Path(runs).glob(f"*/{EVALUATION}")):
        try:
            case = json.loads(path.read_text(encoding="utf-8"))["case"]["name"]
            record = load_record(path.parent)
            if record.get("status") in ("complete", "failed") and not is_simulated(record.get("setup")):
                found.setdefault(case, []).append(record["usage"]["agents"])
        except (OSError, ValueError, KeyError, TypeError):
            continue  # Not a run of a case, or one that can't be read: nothing to go by.
    return found


def _estimate(earlier, used: dict, agents: list[str]) -> Estimate:
    """The mean, over earlier runs of the case, of what these agents cost with the models this setup gives them."""
    wanted = {USAGE_NAMES[stage]: used["content"]["agents"][agent]["model"]
              for stage, agent in STAGE_AGENTS.items() if agent in agents}
    costs, unknown = [], 0
    for usage in earlier:
        rows = {row["agent"]: row for row in usage}
        if any(name not in rows or rows[name].get("models") != model for name, model in wanted.items()):
            continue
        # The Analyst's findings are billed under their own name.
        counted = [rows[name] for name in (*wanted, *(["Finding"] if "Analysis" in wanted else [])) if name in rows]
        if any(row.get("estimated_cost_usd") is None or row.get("partial") for row in counted):
            unknown += 1
        else:
            costs.append(sum(row["estimated_cost_usd"] for row in counted))
    return Estimate(sum(costs) / len(costs) if costs else None, len(costs), unknown)


def _things(one: PlannedSetup) -> dict[str, str]:
    return changed_things(one.used["changes"], one.used["tool_files"])


def differences(things: dict[str, dict], baseline: str) -> list[str]:
    """The baseline's differences from the app's default, then each other setup's from the baseline. `things`
    holds, by setup, what differs from the default."""
    base = things[baseline]
    lines = [f"Baseline: {baseline}"]
    lines += [f"  {key}: {value}" for key, value in base.items()] or ["  nothing differs from the app's default"]
    lines.append("Other setups, and what differs from the baseline:")
    for name, theirs in things.items():
        if name == baseline:
            continue
        differs = [f"    {key}: {theirs.get(key, 'default')} (baseline: {base.get(key, 'default')})"
                   for key in {**base, **theirs} if theirs.get(key) != base.get(key)]
        lines += [f"  {name}", *(differs or ["    nothing differs"])]
    return lines


def code_run(plan: Plan) -> list[str]:
    """Which code each setup of a sealed experiment runs, as its sealed setups name it."""
    said = {}
    for name in plan.setups:
        code = load_code(name, plan.folder / "setups")
        patch = code.get("patch")
        said[name] = f"commit {code['commit'][:12]}, " + (
            f"patched (patch sha256 {patch.removesuffix('.patch')})" if patch else "with no patch")
    if len(set(said.values())) == 1:
        return [f"Code: every setup, the baseline too, runs {next(iter(said.values()))}."]
    return ["Code: the versions differ, so a difference in results may come from anything between them.",
            *(f"  {name}{' (baseline)' if name == plan.baseline else ''}: {one}" for name, one in said.items())]


def describe(plan: Plan, *, started: bool = False) -> str:
    """The plan as plain text. `started` says that the experiment has runs already."""
    lines = [f"Experiment: {plan.name}"]
    if plan.folder:
        lines.append(f"Sealed {plan.sealed_at} in {plan.folder}: every run uses the setups and code fixed there.")
    lines.append(f"Question: {plan.question}")
    for label, text in (("Expected", plan.expect), ("Might get worse", plan.might_worsen),
                        ("Read as", plan.read_as)):
        lines += [f"{label}: {text}"] if text else []
    lines.append("Runs: " + (f"from {plan.start}, stopping after {plan.stop}" if plan.start else "the whole chain"))
    lines.append(f"Evaluators named: {', '.join(plan.evaluators) or 'none'}")

    # Sealing fixes every setup's code, which isn't something the owner chose, so a sealed plan's differences are
    # those kept from before it.
    things = plan.differs or {name: _things(one) for name, one in plan.setups.items()}
    lines += ["", *differences(things, plan.baseline)]
    lines += code_run(plan) if plan.folder else []
    lines += ["", f"Runs in order ({len(plan.runs)}):"]
    for number, run in enumerate(plan.runs, 1):
        source = f", from {run.source.name}" if run.source else ""
        lines.append(f"  {number:>3}. {run.case} ({run.kind}), {run.setup}, repeat {run.repeat}{source}")
    lines += ["", "Estimated cost of one run, from earlier runs of the same case, agents and models:"]
    for (case, setup), estimate in plan.estimates.items():
        if estimate.usd is None:
            told = "no estimate, as no earlier run can tell"
        else:
            told = f"USD {estimate.usd:.4f}, from {_count(estimate.runs, 'earlier run')}"
        if estimate.unknown:
            told += f"; {_count(estimate.unknown, 'run')} left out because the cost isn't fully known"
        lines.append(f"  {case}, {setup}: {told}")
    lines += ["", *_totals(plan)]
    lines += ["", *plan.notes] if plan.notes else []
    if plan.start:
        lines += ["", *plan.made_by,
                  f"A setup's own code has no effect before {plan.start}: every setup starts from the same source run."]
        if any("other-setup" in names for names in plan.allow.values()):
            lines.append("A run whose setup's code isn't its source's is labelled other-setup.")
    lines += ["", "This command ran, wrote and sent nothing." if started else "Nothing has been run, written or sent."]
    return "\n".join(lines)


def _count(number: int, thing: str) -> str:
    return f"{number} {thing}{'' if number == 1 else 's'}"


def _totals(plan: Plan) -> list[str]:
    """The estimated and the highest possible cost, beside the cap."""
    known = [usd for run in plan.runs if (usd := plan.estimates[run.case, run.setup].usd) is not None]
    number = len(plan.runs)
    if not known:
        lines = ["Estimated in all: no estimate"]
    elif len(known) < number:
        lines = [f"Estimated: USD {sum(known):.2f} for {len(known)} of {number} runs only; "
                 f"the other {number - len(known)} have no estimate"]
    else:
        lines = [f"Estimated in all: USD {sum(known):.2f}"]
    lines.append(f"Highest possible: USD {number * MAX_COST_USD:.2f} ({number} runs at USD {MAX_COST_USD} each; "
                 "a response in progress at a run's limit can add to it)")
    lines.append(f"Cap: USD {plan.cap_usd:.2f}")
    sure = int((plan.cap_usd + 1e-9) // MAX_COST_USD)
    if sure == 0:
        lines.append(f"No run would start: a run starts only while what is left of the cap covers USD "
                     f"{MAX_COST_USD}.")
    elif sure < number:
        lines.append(f"The cap may stop it before the end: only {sure} of {number} runs are sure to start, because a "
                     f"run starts only while what is left covers USD {MAX_COST_USD}.")
        spent = 0.0
        for done, run in enumerate(plan.runs):
            if plan.cap_usd - spent < MAX_COST_USD - 1e-9:
                lines.append(f"At the estimated cost it would stop after {done} of {number} runs.")
                break
            if (usd := plan.estimates[run.case, run.setup].usd) is None:
                break
            spent += usd
    return lines
