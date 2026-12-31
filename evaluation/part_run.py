"""Run part of the chain from an earlier run: any one agent, or a stretch of them, with what came before held fixed.

The earlier run is only read. A new run folder gets a copy of its database, without what the agents that run now
(or their successors) had made, and the record fields up to the start point, with a person's edit if one is given
(edits.py). Without --paid or --simulated nothing is written.
"""

import hashlib
import json
import shlex
import shutil
import time
from contextlib import nullcontext
from pathlib import Path

import pandas as pd

from src.config import ReleaseSettings, check_limit, use_settings
from src.context_cost import COST_EXPERIMENT_STAGES
from src.core.contracts import (CONTRACT_VERSION, AcceptedAnalysisResult, AnalyticalPlan, ConceptualPlan,
                                upgrade_record)
from src.data import identifier
from src.database import connect
from src.points import INTAKE, MODELS, PAGE, PLAN, POINTS, RESULTS
from src.setup import STAGE_AGENTS
from src.telemetry import flush_telemetry
from src.workflow import PartOfChain, run
from src.workspace import RunWorkspace, atomic_json

from .code_version import exported
from .edits import apply_edit, load_edit
from .running import (MAX_COST_USD, NAMES, SIMULATED_COST, StartOnce, check_options, choose_provider, experiment_run,
                      limits_text, private_tracing, progress, report, run_settings, trace_text, write_evaluation)
from .scoring import EVALUATION, edit_mark, is_simulated, load_record, read_database
from .setup_file import DEFAULT, SETUPS, acting_checks, changed_things, load_code, load_setup, setup_record
from .show import find_run
from .spending import check_writable, counted, total_text
from .tracing import DATASET, MAX_VALUE, experiment_metadata

STARTS = (INTAKE, PLAN, MODELS, RESULTS)
# What a source may be used with only by name. The run is then labelled with it.
ALLOWED = ("older-contract", "other-setup", "unrecorded-setup")
# The record fields that hold what crossed at each point. A start takes those of every point up to it.
CROSSED = {
    INTAKE: ("request", "raw_names", "profiles", "relationships"),
    PLAN: ("plan",),
    MODELS: ("model_names", "model_schemas"),
    RESULTS: ("analysis", "analysis_results"),
}
# Also taken when there, for the page: what the earlier agents said and how the tests went.
FOR_THE_PAGE = {INTAKE: ("experiment",), MODELS: ("dbt_explanation", "dbt_results", "repair_attempts"),
                RESULTS: ("metrics",)}
AGENT_AT = {PLAN: "modeller", MODELS: "dbt_engineer", RESULTS: "analyst"}
GATE_AGENTS = {"plan_check": "modeller", "dbt_model_list": "dbt_engineer", "dbt_compile": "dbt_engineer",
               "dbt_build": "dbt_engineer", "dbt_test": "dbt_engineer", "built_table_check": "dbt_engineer",
               "analysis_acceptance": "analyst", "requested_chart_check": "analyst", "chart_check": "plotter"}


def run_part(source: str, *, start: str, stop: str = PAGE, paid: bool, max_cost: float = MAX_COST_USD, runs: Path,
             scores: Path, spending: Path, allow=(), experiment: str | None = None, dataset: str = DATASET,
             setup_name: str | None = None, setups: Path = SETUPS, edit: Path | None = None,
             series: dict | None = None, entered=None, simulated: bool = False, also=()) -> int:
    """`series` and `entered` are an experiment's, as `run_case` takes them."""
    check_options(max_cost, experiment)
    if start not in STARTS or stop not in POINTS or POINTS.index(stop) <= POINTS.index(start):
        raise ValueError(f"A run can start at {', '.join(STARTS)} and stop at a later point, "
                         f"not from {start} to {stop}")
    runs = Path(runs).resolve()
    settings = run_settings(runs, max_cost)
    chosen = DEFAULT if setup_name is None else setup_name
    setup = load_setup(chosen, setups)
    setup.check_prices(settings.region)
    setup.check_regions(settings.region)
    setup = choose_provider(setup, settings, paid=paid, simulated=simulated)
    with exported(load_code(chosen, setups), setups) as version:
        if version:
            settings = version.settings(settings)
        used = setup_record(chosen, setup, settings)
        if version:
            used = version.mark(used)
        return _run_part(source, settings, setup, used, version, start=start, stop=stop, paid=paid,
                         max_cost=max_cost, runs=runs, scores=scores, allow=allow, experiment=experiment,
                         dataset=dataset, setup_name=setup_name, edit=edit, spending=spending,
                         series=series, entered=entered, simulated=simulated, also=also)


def _run_part(source, settings, setup, used, version, *, start, stop, paid, max_cost, runs, scores, allow,
              experiment, dataset, setup_name, edit, spending, series, entered, simulated, also) -> int:
    folder = find_run(source).resolve()
    edited = None if edit is None else load_edit(edit)
    given = _read_source(folder, start, used, settings, allow, edited)
    case = given["case"]
    if experiment is not None and case is None:
        raise ValueError("--experiment can't be used: the source run wasn't of a case, so there is no experiment")
    if version:
        version.check(settings, used, case=case, contract=CONTRACT_VERSION)
    _describe(folder, given, start, stop, settings, runs, used, experiment)
    free = is_simulated(used["content"])
    if paid is not True and simulated is not True:
        words = ["part", source, "--from", start]
        words += [] if stop == PAGE else ["--to", stop]
        words += [] if setup_name is None else ["--setup", setup_name]
        words += [] if edit is None else ["--edit", str(edit)]
        words += [word for name in allow for word in ("--allow", name)]
        how, flag = (("simulated, which uses your Claude plan and no Bedrock money", "--simulated") if free
                     else ("for real, which costs money", "--paid"))
        words += [flag] + ([] if max_cost == MAX_COST_USD else ["--max-cost", str(max_cost)])
        words += [] if experiment is None else ["--experiment", experiment]
        if not free:
            print(total_text(spending, max_cost))
        print(f"\nNothing has been run. To run it {how}, add {flag}:\n"
              f"  uv run --frozen --env-file .env python -m evaluation {shlex.join(words)}")
        return 0

    if not free:
        if not entered:
            print(total_text(spending, max_cost))
        check_writable(spending)
    private_tracing()
    try:
        files = _file_hashes(folder)
        workspace = RunWorkspace.create(runs)
        try:
            about, record, accepted = _prepare(folder, workspace, given, start, stop, settings)
        except BaseException:
            shutil.rmtree(workspace.run_dir)  # A start that can't be made leaves no half-made run.
            raise
        if case is not None:
            experiment = experiment or f"{case['name']} {start} to {stop} {workspace.run_id}"
        if edited:  # What was given, as it was given.
            (workspace.run_dir / "edit.yaml").write_text(edited["text"], encoding="utf-8")
        was = write_evaluation(workspace.run_dir, case, settings, experiment, used, version, part_run={
            "source": about["source"], "start": start, "stop": stop, "allowed": about["allowed"],
            **({"edits": about["edits"]} if "edits" in about else {})},
            **({"series": series} if series else {}))
        print(f"\nRunning {workspace.run_id}", flush=True)
        part = PartOfChain(start, stop, record, about, accepted)

        def begin():
            if entered:
                entered(workspace.run_id)
            with nullcontext() if free else counted(spending, workspace, max_cost):
                if version:
                    state = version.run(settings, used, workspace, record["request"], case=case, part=part)
                    state.setdefault("part_run", about)  # It may have ended before its record said so.
                else:
                    state = run([], record["request"], runs, workspace=workspace, settings=settings, setup=setup,
                                part=part, on_event=progress(time.monotonic()), checks=acting_checks(setup, case))
            _prove_unchanged(workspace, state, folder, files)
            return state

        if case is None:
            state, problem = StartOnce(begin)(), None
        else:
            metadata = {**experiment_metadata(was), "source_run": about["source"]["run_id"], "start": start,
                        "stop": stop}
            if about["allowed"]:
                metadata["allowed"] = ", ".join(about["allowed"])
            if edits := about.get("edits"):
                metadata |= {**edit_mark({"part_run": about}),
                             "edit_reason": "; ".join(one["reason"] for one in edits),
                             "edit_changed": ", ".join(change["path"] for one in edits for change in one["changes"])}
            state, problem = experiment_run(
                workspace.run_dir, was, {key: value[:MAX_VALUE] for key, value in metadata.items()}, dataset, begin)
    finally:
        flush_telemetry()
    code = report(workspace.run_dir, scores, state, problem, also)
    return 1 if state["part_run"]["marked"] else code


def _read_source(folder: Path, start: str, used: dict, settings: ReleaseSettings, allow,
                 edit: dict | None = None) -> dict:
    """Everything a start takes from the earlier run, checked. Refuses here, before anything is written."""

    def refuse(problem: str):
        raise ValueError(f"Can't start from run {folder.name}: {problem}")

    record = load_record(folder)
    if record.get("status") not in ("complete", "failed"):
        refuse("it hasn't finished")
    if is_simulated(record.get("setup")) and not is_simulated(used["content"]):  # Whatever `allow` says.
        refuse("it is a simulated run, so only a simulated part-run may start from it")
    path = folder / EVALUATION
    was = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    before = record.get("part_run") or {}
    allowed = dict(before.get("allowed", {}))  # A label stays with what is inherited.
    needed = {}  # Those this start needs itself, apart from the inherited ones.

    def need(name: str, why: str) -> None:
        if name not in allow:
            refuse(f"{why}. To use it anyway, and have the run say so, add --allow {name}")
        allowed[name] = needed[name] = why

    points = POINTS[:POINTS.index(start) + 1]
    fields = [key for point in points for key in CROSSED[point]]
    if missing := [key for key in fields if record.get(key) is None]:
        refuse(f"it didn't reach {start}: its record has no {', '.join(missing)}")

    version = record.get("contract_version")
    if isinstance(version, int) and version > CONTRACT_VERSION:
        refuse(f"its contract {version} is newer than this code's {CONTRACT_VERSION}")
    if version != CONTRACT_VERSION:
        need("older-contract", f"it was made with contract {version or 'not recorded'}, and this code has "
                               f"contract {CONTRACT_VERSION}")

    made_with, unrecorded, differs = {}, [], []
    for agent in (AGENT_AT[point] for point in points if point in AGENT_AT):
        if agent in before.get("made_with", {}):  # The source inherited this agent's work itself.
            theirs = before["made_with"][agent]
        elif "setup" in record:
            stored = was.get("setup") or {}
            theirs = _made_with(record["setup"], stored.get("tool_files") or {}, agent,
                                stored.get("check_versions") or {}, stored.get("code"))
        else:
            theirs = None
        made_with[agent] = theirs
        if theirs is None:
            unrecorded.append(NAMES[agent])
            continue
        ours = _made_with(used["content"], used["tool_files"], agent, used.get("check_versions", {}),
                          used.get("code"))
        if changed := [key for key in sorted(theirs.keys() | ours.keys()) if theirs.get(key) != ours.get(key)]:
            differs.append(f"{NAMES[agent]} ({', '.join(changed)})")
    if unrecorded:
        need("unrecorded-setup", f"no setup is recorded for what the {', '.join(unrecorded)} made, so it "
                                 "can't be shown to be the one now given")
    if differs:
        need("other-setup", f"what came before {start} was made with another setup than the one now given: "
                            + "; ".join(differs))

    # The plan is upgraded on its own too: what contract 8 removed from it sits at the plan's own top.
    record = upgrade_record(record)
    record |= {key: upgrade_record(record[key]) for key in ("plan", "analysis") if key in fields}
    try:
        if start != INTAKE:
            ConceptualPlan.model_validate(record["plan"])
        analysis = AnalyticalPlan.model_validate(record["analysis"]) if start == RESULTS else None
    except ValueError as error:
        refuse(f"its record can't be read in today's contracts ({str(error).splitlines()[0]})")
    # The edits under what is inherited stay with it; one made at a later point than this start is left behind.
    edits = [one for one in before.get("edits", []) if POINTS.index(one["at"]) <= POINTS.index(start)]
    this = None
    if edit:
        parts, changes = apply_edit(edit, start, record)
        record |= parts
        if "analysis" in parts:
            analysis = AnalyticalPlan.model_validate(parts["analysis"])
            # A result's title crossed with it too.
            record["analysis_results"] = [{**result, "title": spec.title}
                                          for result, spec in zip(record["analysis_results"], analysis.analyses)]
        if "profiles" in parts:
            check_limit(len(json.dumps(parts["profiles"], default=str)), settings.max_profile_chars,
                        "Serialized source profile")
        this = {"at": start, "sha256": edit["sha256"], "reason": edit["reason"], "changes": changes}
    taken = fields + [key for point in points for key in FOR_THE_PAGE.get(point, ())]
    inherited = {key: record[key] for key in taken if key in record}
    check_limit(len(inherited["request"]), settings.max_prompt_chars, "Business question length")

    # The tables handed over: raw always, then the built tables, then the accepted results.
    handed = [("raw", identifier(name)) for name in record["raw_names"]]
    if start in (MODELS, RESULTS):
        handed += [("main", identifier(name)) for name in record["model_names"]]
    if start == RESULTS:
        results = record["analysis_results"]
        if len(results) != len(analysis.analyses):
            refuse("its record doesn't hold a result for every analysis")
        for index, result in enumerate(results):
            if result.get("relation") != f'analysis."result_{index:02d}"':
                refuse(f"its record names an unexpected result table: {result.get('relation')}")
            handed.append(("analysis", f"result_{index:02d}"))
    database = folder / "modellm.duckdb"
    wal = folder / "modellm.duckdb.wal"
    if not database.is_file() or (wal.exists() and wal.stat().st_size):
        refuse("its database is missing or wasn't closed cleanly")
    there = _table_fingerprints(database)
    if missing := [f"{schema}.{name}" for schema, name in handed if f"{schema}.{name}" not in there]:
        refuse(f"its database has no table {', '.join(missing)}")
    return {
        "record": record, "inherited": inherited, "analysis": analysis, "case": was.get("case"),
        "made_with": made_with, "allowed": allowed, "needed": needed, "handed": handed, "edits": edits, "edit": this,
        # What went wrong in the source's making goes with what is inherited from it.
        "marked": [why if why.startswith("inherited: ") else f"inherited: run {record['run_id']}: {why}"
                   for why in before.get("marked", [])],
        "removed": sorted(set(there) - {f"{schema}.{name}" for schema, name in handed}),
        "fingerprints": {f"{schema}.{name}": there[f"{schema}.{name}"] for schema, name in handed},
    }


def _made_with(content: dict, tool_files: dict, agent: str, check_versions: dict, code: dict | None) -> dict:
    """What of a recorded setup shaped one agent's work."""
    stage = next(stage for stage, name in STAGE_AGENTS.items() if name == agent)
    own = content["agents"][agent]
    # A check that can send this agent's work back shapes it too.
    checks = {point: f"{name} v{check_versions.get(point)}" for point, name in content.get("checks", {}).items()
              if AGENT_AT.get(point) == agent}
    return {
        # Another version of the code may have shaped any agent's work.
        **({"code": code} if code else {}),
        **({"checks": checks} if checks else {}),
        **own,
        "cost_experiments": sorted(n for n in content["cost_experiments"] if COST_EXPERIMENT_STAGES.get(n) == stage),
        "gates": {gate: state for gate, state in content.get("gates", {}).items() if GATE_AGENTS.get(gate) == agent},
        "tool_files": {ref: tool_files.get(ref) for ref in (own.get("replace_tools") or {}).values()},
    }


def _prepare(source: Path, workspace: RunWorkspace, given: dict, start: str, stop: str,
             settings: ReleaseSettings) -> tuple[dict, dict, list | None]:
    """Fill the new run folder. Returns the record's `part_run`, the inherited fields and the accepted results."""
    original, database = source / "modellm.duckdb", workspace.database
    shutil.copyfile(original, database)
    if _sha256(original) != _sha256(database):
        raise ValueError("The source database changed while it was copied")
    # The dbt engineer's files as they were accepted; not its logs, run results or profile, which name the source.
    dbt = source / "dbt"
    if start in (MODELS, RESULTS) and (dbt / "models").is_dir():
        shutil.copytree(dbt / "models", workspace.dbt_dir / "models")
        if (dbt / "dbt_project.yml").is_file():
            shutil.copyfile(dbt / "dbt_project.yml", workspace.dbt_dir / "dbt_project.yml")

    record, accepted = given["inherited"], None
    with use_settings(settings):
        _keep_only(database, given["handed"])
        if start == RESULTS:
            accepted = [(spec, _accepted(database, result))
                        for spec, result in zip(given["analysis"].analyses, record["analysis_results"])]
    before = _table_fingerprints(database)
    if before != given["fingerprints"]:
        raise ValueError("The copied tables differ from the source's, so nothing was run")
    about = {
        "source": {"run_id": given["record"]["run_id"], "folder": str(source),
                   "status": given["record"]["status"],
                   "contract_version": given["record"].get("contract_version")},
        "start": start, "stop": stop, "made_with": given["made_with"], "allowed": given["allowed"],
        "tables": {"before": before}, "marked": list(given["marked"]),
    }
    this = [{**given["edit"], "run_id": workspace.run_id}] if given["edit"] else []
    if edits := given["edits"] + this:
        about["edits"] = edits
    return about, record, accepted


def _keep_only(database: Path, handed: list[tuple[str, str]]) -> None:
    """Drop every table, view and schema that isn't handed over."""

    def quoted(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    with connect(database) as con:
        found = con.execute("SELECT table_schema, table_name, table_type FROM information_schema.tables").fetchall()
        for schema, name, kind in sorted(found, key=lambda row: row[2] != "VIEW"):  # Views first.
            if (schema, name) not in handed:
                kind = "VIEW" if kind == "VIEW" else "TABLE"
                con.execute(f"DROP {kind} IF EXISTS {quoted(schema)}.{quoted(name)} CASCADE")
        kept = {schema for schema, _ in handed} | {"main", "information_schema", "pg_catalog"}
        for (schema,) in con.execute("SELECT schema_name FROM information_schema.schemata "
                                     "WHERE catalog_name = current_database()").fetchall():
            if schema not in kept:
                con.execute(f"DROP SCHEMA IF EXISTS {quoted(schema)} CASCADE")


def _accepted(database: Path, result: dict) -> AcceptedAnalysisResult:
    """An accepted result as the Plotter was given it. The record has no column profile, so it is made again the
    way `accept_analyses` makes it, from the same table."""
    relation = result["relation"]
    with connect(database, read_only=True) as con:
        rows = con.execute(f"SELECT count(*) FROM {relation}").fetchone()[0]
        columns = {row[0]: row[1] for row in con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()}
        if rows != result["rows"] or columns != result["columns"]:
            raise ValueError(f"The table {relation} isn't what the source's record says it accepted")
        frame = con.execute(f"SUMMARIZE SELECT * FROM {relation}").fetchdf()
    kept = {"acceptance_id": result["acceptance_id"]} if result.get("acceptance_id") else {}
    return AcceptedAnalysisResult(
        result_id=result["result_id"], relation=relation, row_count=rows, columns=result["columns"],
        profile=frame.astype(object).where(pd.notna(frame), None).to_dict("records"), **kept)


def _table_fingerprints(database: Path) -> dict[str, str]:
    """For each table of a run: its columns, its row count and a hash of its rows in any order."""
    found = {}
    with read_database(database) as con:
        tables = con.execute("SELECT table_schema, table_name FROM information_schema.tables ORDER BY 1, 2").fetchall()
        for schema, name in tables:
            table = ".".join('"' + part.replace('"', '""') + '"' for part in (schema, name))
            columns = [row[:2] for row in con.execute(f"DESCRIBE SELECT * FROM {table}").fetchall()]
            row = ", ".join('"' + column.replace('"', '""') + '"' for column, _ in columns)
            rows = con.execute(f"SELECT count(*), bit_xor(hash(ROW({row}))), sum(hash(ROW({row}))::HUGEINT) "
                               f"FROM {table}").fetchone()
            found[f"{schema}.{name}"] = hashlib.sha256(repr((columns, rows)).encode()).hexdigest()[:16]
    return found


def _file_hashes(folder: Path) -> dict[str, str]:
    return {path.relative_to(folder).as_posix(): _sha256(path) for path in sorted(folder.rglob("*"))
            if path.is_file()}


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _prove_unchanged(workspace: RunWorkspace, state: dict, source: Path, files: dict) -> None:
    """After the run: record whether the source's files and the handed-over tables are as they were."""
    part = state["part_run"]
    now = _file_hashes(source)
    changed = sorted(name for name in files.keys() | now.keys() if files.get(name) != now.get(name))
    part["source"]["files"] = {"checked": len(files), "changed": changed}
    if changed:
        part["marked"].append(f"files of the source run changed: {', '.join(changed)}")
    before = part["tables"]["before"]
    try:
        tables = _table_fingerprints(workspace.database)
    except Exception as error:
        part["marked"].append(f"the handed-over tables couldn't be checked: {type(error).__name__}: {error}")
    else:
        part["tables"]["after"] = {name: tables.get(name) for name in before}
        if different := [name for name in before if tables.get(name) != before[name]]:
            part["marked"].append(f"handed-over tables changed during the run: {', '.join(different)}")
    atomic_json(workspace.result_path, state)
    for why in part["marked"]:
        print(f"MARKED: {why}", flush=True)


def _describe(folder: Path, given: dict, start: str, stop: str, settings: ReleaseSettings, runs: Path,
              used: dict, experiment: str | None) -> None:
    record, case = given["record"], given["case"]
    running = [agent for point, agent in AGENT_AT.items()
               if POINTS.index(start) < POINTS.index(point) <= POINTS.index(stop)]
    if POINTS.index(stop) > POINTS.index(RESULTS):
        running.append("plotter")
    stages = {agent: stage for stage, agent in STAGE_AGENTS.items()}
    changed = changed_things(used["changes"], used["tool_files"])
    spent = {agent["agent"]: agent.get("estimated_cost_usd") for agent in (record.get("usage") or {}).get("agents", [])}
    costs = [spent.get({"modeller": "Conceptual", "dbt_engineer": "dbt", "analyst": "Analysis",
                        "plotter": "Plotting"}[agent]) for agent in running]
    models = "".join(f"\n  {NAMES[agent]}: {used['content']['agents'][agent]['model']}" for agent in running)
    lines = [
        f"Source run: {record['run_id']} ({record['status']}) in {folder}",
        f"Case: {case['name'] if case else 'none'}",
        f"From {start}, stopping after {stop}. Held fixed: "
        f"{', '.join(POINTS[:POINTS.index(start) + 1])}",
        f"Agents that would run (region {settings.region}):{models or ' none'}",
        f"Copied: the record's fields up to {start}, and the tables "
        f"{', '.join(f'{schema}.{name}' for schema, name in given['handed'])}",
        f"Left out of the copy: {', '.join(given['removed']) or 'no table'}; charts, page, attempts, events, "
        "context, dbt logs and run results",
        f"Setup: {used['name']} ({'differs' if changed else 'nothing differs'} from the default)"
        + "".join(f"\n  {name}: {value}" for name, value in changed.items()),
        *(f"ALLOWED {name}: {why}" for name, why in given["allowed"].items()),
        *(f"MARKED {why}" for why in given["marked"]),
        *(f"EDITED earlier, in run {one['run_id']}: {one['reason']}" for one in given["edits"]),
        *_edit_lines(given["edit"]),
        *(f"The check {name} at {point} will not run: this run doesn't make {point}"
          for point, name in used["content"].get("checks", {}).items()
          if not POINTS.index(start) < POINTS.index(point) <= POINTS.index(stop)),
        limits_text(settings, is_simulated(used["content"])),
        *([f"Cost: {SIMULATED_COST}"] if is_simulated(used["content"]) else []),
    ]
    then = record.get("release_settings") or {}
    if differs := [f"{key} {then[key]} then, {getattr(settings, key)} now" for key in ("max_analyses", "max_charts")
                   if key in then and then[key] != getattr(settings, key) and start in (INTAKE, PLAN, MODELS)]:
        lines.append(f"The Analyst is told these limits, which differ from the source's: {'; '.join(differs)}")
    priced = not (is_simulated(used["content"]) or is_simulated(record.get("setup")))
    if priced and costs and all(cost is not None for cost in costs):
        lines.append(f"In the source run these agents cost USD {sum(costs):.2f}")
    lines += [
        f"Run goes to: {runs}/<new run ID>",
        f"Experiment: {experiment or case['name'] + f' {start} to {stop} <new run ID>'}" if case else
        "Experiment: none. The source run wasn't of a case, so there is no dataset item to run over. The run still "
        "has a private trace, and its scores go on that trace.",
        trace_text(),
    ]
    print("\n".join(lines))


def _edit_lines(edit: dict | None) -> list[str]:
    if not edit:
        return []
    return [f"EDIT at {edit['at']}, because: {edit['reason']}. Every score of this run will be marked edited.",
            *(f"  {change['path']}: {json.dumps(change['before'])[:200]} -> "
              f"{'removed' if change.get('removed') else json.dumps(change['after'])[:200]}"
              for change in edit["changes"])]
