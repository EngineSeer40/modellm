import json
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from importlib.metadata import version
from pathlib import Path
from typing import Callable

from .run import RunRecord, RunState
from .telemetry import (
    workflow_span, stage_span, reject_attempt, current_langfuse_trace_url, finish_workflow_trace,
)
from opentelemetry.trace import Status, StatusCode

import plotly.graph_objects as go

from . import agents
from .analysis import (
    AnalysisAcceptanceError, analysis_statement, accept_analyses, load_result_frame, result_metrics, summarize_models,
)
from .visualisation import validate_plot_candidate, representation_selections
from .modelling_validation import plan_issues, validate_built_models
from .points import CHARTS, INTAKE, MODELS, PAGE, PLAN, POINTS, RESULTS, PointFunction
from .providers import get_provider
from .core.contracts import (
    CONTRACT_VERSION, AcceptedAnalysisResult, AnalyticalPlan, AnalysisSpec, ConceptualPlan, DimensionalPlan,
    ValidationIssue,
)
from .context_cost import configured_cost_experiments
from .data import load_raw, profile, relationships, schemas
from .database import connect
from .dbt import dbt_results, run_dbt, write_project
from .experiments import provenance, record_run
from .config import ReleaseSettings, current_settings, use_settings, check_limit
from .execution import RunBudgetExceededError, current_budget, use_budget
from .setup import Setup, current_setup, listening_to_gates, use_setup
from .storage import cleanup_run_workspaces
from .workspace import RunWorkspace, validate_submission
from .tools.result_tools import DuckDBResultTools, EvidenceRegistry, render_finding
from .usage import summarize_usage


AcceptedResults = list[tuple[AnalysisSpec, AcceptedAnalysisResult]]


MAX_FINDING_REPAIRS = 1

# What an experiment's check may answer. Only these points have an agent's retry route to send work back on.
SEND_BACK, STOP = "send_back", "stop"
RETRY_AGENTS = {PLAN: "modeller", MODELS: "dbt_engineer", RESULTS: "analyst"}


@dataclass(frozen=True)
class Check:
    """A check that may act at one point of an experiment's run. ``Setup.checks`` names it.

    ``act(record, database)`` is given a copy of the record as it stands, with the work at the point, and the path
    of the run's database. At plan, models and results the attempt being judged is the last of
    ``conceptual_attempts``, ``dbt_attempts`` or ``analysis_attempts``, not yet marked. It returns None
    to let the work through, or ``(SEND_BACK or STOP, reason)``.
    """

    name: str
    version: int
    act: Callable[[dict, Path], tuple[str, str] | None]


@dataclass(frozen=True)
class PartOfChain:
    """A run of only part of the chain: from what an earlier run handed on at `start`, up to `stop`.

    The workspace given to `run` holds a database with the tables as they were at `start`.
    """

    start: str  # A point from intake to results. What crossed it is not made again.
    stop: str  # A later point. The run ends there, as a success.
    record: dict  # The earlier run's record fields that hold what crossed up to `start`.
    about: dict  # Kept in the record as `part_run`.
    accepted: AcceptedResults | None = None  # The accepted results, when `start` is results.


def run(paths: list[Path], request: str, root: Path, *, on_event: Callable | None = None,
        workspace: RunWorkspace | None = None, settings: ReleaseSettings | None = None,
        on_point: PointFunction | None = None, setup: Setup | None = None,
        part: PartOfChain | None = None, checks: dict[str, Check] | None = None) -> RunState:
    """Run the explicit stages inside one workspace, settings snapshot, setup and budget.

    What ``on_point(name, value)`` returns at each point goes on in place of the value; the record of a stage's
    own output isn't rewritten, except the request and the chart list, which later stages read from the record.

    With `part`, only that stretch runs: there are no `paths`, and `request` is the earlier run's.

    `checks` holds, by point, the function of each check that the setup names: for experiments only.
    """
    settings = settings or current_settings()
    settings = replace(settings, runs_root=str((workspace.root if workspace else root).resolve()))
    settings.validate()
    setup = setup or current_setup()
    get_provider(setup.provider).check(setup, settings)
    checks = checks or {}
    if {point: check.name for point, check in checks.items()} != setup.checks:
        raise ValueError("The checks given to the run are not those the setup names")
    if part is None:
        uploads = [(path.name, path.read_bytes()) for path in paths]
        validate_submission(uploads, request, settings)
    else:
        # No files are uploaded again. The limits on what an agent is sent still apply.
        if paths or workspace is None:
            raise ValueError("A part of the chain takes a prepared workspace and no files")
        if part.start not in POINTS[:POINTS.index(CHARTS)] or POINTS.index(part.stop) <= POINTS.index(part.start):
            raise ValueError(f"A run can't start at {part.start} and stop at {part.stop}")
        check_limit(len(request), settings.max_prompt_chars, "Business question length")
        check_limit(len(json.dumps(part.record["profiles"], default=str)), settings.max_profile_chars,
                    "Serialized source profile")
    workspace = workspace or RunWorkspace.create(root)
    try:
        if part is None and all(path.resolve().parent == workspace.input_dir for path in paths):
            if any(path.is_symlink() for path in paths):
                raise ValueError("Workspace inputs must not be symlinks")
        elif part is None:
            paths = workspace.persist(uploads, settings)
        with use_settings(settings), use_setup(setup), use_budget(settings), workflow_span(workspace.run_id, request) as span:
            result = _run(paths, request, workspace, on_event=on_event, on_point=on_point, part=part,
                          checks=checks)
            if result["status"] == "failed":
                span.set_status(Status(StatusCode.ERROR, result.get("error", "Workflow failed")))
            finish_workflow_trace(span, result)
            return result
    finally:
        workspace.remove_inputs()


def _run(paths: list[Path], request: str, workspace: RunWorkspace, *, on_event: Callable | None = None,
         on_point: PointFunction | None = None, part: PartOfChain | None = None,
         checks: dict[str, Check] | None = None) -> RunState:
    checks = checks or {}
    on_point = on_point or (lambda name, value: value)
    # Snapshot once so every stage and repair in an A/B run uses the same controls.
    setup = current_setup()
    cost_experiments = configured_cost_experiments(setup.cost_experiments)
    settings = current_settings()
    root = workspace.root
    cleanup = cleanup_run_workspaces(root, active={workspace.run_id}, settings=settings)
    run_id, run_dir = workspace.run_id, workspace.run_dir
    state: RunState = {
        "status": "running",
        "release_settings": settings.snapshot(),
        "contract_version": CONTRACT_VERSION,
        "run_id": run_id,
        "request": request,
        "run_dir": str(run_dir),
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "storage_cleanup": cleanup,
        "events": [],
        "cost_experiments": sorted(cost_experiments),
        "strands_version": version("strands-agents"),
    }
    state["setup"], state["setup_changes"] = setup.record(settings, cost_experiments)
    if part:
        inherited = part.record
        # This run's code, and the inputs the earlier run was given.
        state["experiment"] = {**provenance([]), "input_fingerprint": inherited.get("experiment", {}).get(
            "input_fingerprint", "")}
        state.update({key: value for key, value in inherited.items() if key != "experiment"})
        state["part_run"] = part.about
    first = POINTS.index(part.start) if part else -1
    stop = part.stop if part else PAGE

    def runs(point: str) -> bool:
        # A check that stops the run leaves every later stage out.
        return "stopped_by_check" not in state and first < POINTS.index(point) <= POINTS.index(stop)

    record = RunRecord(workspace, state, on_event)
    if trace_url := current_langfuse_trace_url():
        state["langfuse_trace_url"] = trace_url
    events = state["events"]

    try:
        if runs(INTAKE):
            names, profiles, links = _prepare_sources(record, paths)
            request, names, profiles, links = on_point(INTAKE, (request, names, profiles, links))
            state["request"] = request  # The Plotter reads the request from the record.
            _consult(record, checks, INTAKE)
        else:
            names, profiles, links = state["raw_names"], state["profiles"], state["relationships"]
        if runs(PLAN):
            plan = on_point(PLAN, _build_conceptual_model(record, request, names, profiles, links, cost_experiments,
                                                          checks=checks))
        elif "plan" in state:
            plan = ConceptualPlan.model_validate(state["plan"])
        if runs(MODELS):
            model_names = on_point(MODELS, _build_models(record, names, plan, profiles, links, cost_experiments,
                                                     checks=checks))
        elif "model_names" in state:
            model_names = state["model_names"]
        if runs(RESULTS):
            analysis, accepted_results = on_point(
                RESULTS, _accept_analysis(record, request, plan, model_names, cost_experiments,
                                          sources={"source_profiles": profiles, "join_counts": links},
                                          checks=checks))
        elif "analysis" in state:
            analysis = AnalyticalPlan.model_validate(state["analysis"])
            accepted_results = part.accepted
        if runs(CHARTS):
            # Finding is disabled pending removal; keep its implementation and saved-run fields.
            state["findings"] = []
            state["finding_attempts"] = []
            state["evidence"] = []
            # _generate_findings(record, accepted_results, cost_experiments)
            _render_visualisations(record, accepted_results, cost_experiments,
                                   held={"analyst_warnings": analysis.warnings})
            _consult(record, checks, CHARTS)
            state["charts"] = on_point(CHARTS, state["charts"])
        if runs(PAGE):
            state["quality_warnings"] = (
                [
                    f"{r['orphan_rows']} orphan rows: {r['from']} → {r['to']}"
                    for r in links
                    if r["orphan_rows"]
                ]
                + [
                    f"{n}: {p['duplicate_rows']} duplicate rows"
                    for n, p in profiles.items()
                    if p["duplicate_rows"]
                ]
                + analysis.warnings
                + [warning for finding in state["findings"] for warning in finding["caveats"]]
            )
            _consult(record, checks, PAGE)
        if stopped := state.get("stopped_by_check"):
            # Ended on purpose, as a part-run that stops early is: the message and the record say by what.
            record.complete(f"Stopped after {stopped['point']} by the check {stopped['check']}: {stopped['reason']}")
        elif stop == PAGE:
            record.complete(completion_message(state))
        else:
            # A success: "failed" would tell the page, the scores and the trace that something went wrong.
            record.complete(f"Stopped after {stop}, as asked")
    except Exception as exc:
        record.fail(f"{type(exc).__name__}: {exc}")
    budget = current_budget()
    state["runtime_budget"] = {"internal_model_calls": budget.calls, "reported_estimated_cost_usd": budget.cost,
                               "usage_unknown": budget.usage_unknown}
    state["usage"] = summarize_usage(events)
    record.save()
    _track(record)
    return on_point(PAGE, state) if runs(PAGE) else state


def completion_message(state: RunState) -> str:
    """Every view of every accepted result is a planned chart; each one not drawn is recorded as skipped."""
    missing = sum(item["status"] == "skipped" for item in state["plot_attempts"])
    planned = len(state["charts"]) + missing
    if not missing:
        return "Validated dashboard is ready"
    if missing < planned:
        return f"Dashboard is ready, but {missing} of {planned} charts {'is' if missing == 1 else 'are'} missing"
    if planned == 1:
        return "Dashboard is ready, but its only chart is missing"
    return f"Dashboard is ready, but all {planned} charts are missing"


def _gate_fired(record: RunRecord, gate: str, agent: str, attempt: int, would_have: str, reason: str,
                **chart) -> None:
    """Record a failure of a gate that isn't on: what it would have done when on, and why."""
    record.state.setdefault("gate_firings", []).append(
        {"gate": gate, "state": current_setup().gate(gate), "agent": agent, "attempt": attempt,
         **chart, "would_have": would_have, "reason": reason[-5000:]})
    record.save()


def _consult(record: RunRecord, checks: dict[str, Check], point: str, *, attempt: int | None = None,
             retry_left: bool = False, **work) -> str | None:
    """Ask the point's check, if it has one, about the work there. Returns why it sends the work back, or None.

    A stop is noted in the state, and `_run` ends the run once the stage has written its work. A check that fails
    ends the run as failed: work that wasn't checked must not look as if it passed or was rejected.
    """
    check = checks.get(point)
    if check is None:
        return None
    firing = {"gate": "check", "state": "on", "check": check.name, "version": check.version, "point": point,
              "agent": RETRY_AGENTS.get(point), "attempt": attempt}

    def fired(action: str, reason: str, **more) -> None:
        record.state.setdefault("gate_firings", []).append({**firing, "action": action, "reason": reason, **more})
        record.emit("experiment check", "failure", f"Check {check.name} at {point}: {action}: {reason}")

    try:
        view = json.loads(json.dumps({**record.state, **work}, default=str))  # A copy: it changes nothing.
        answer = check.act(view, record.workspace.database)
        if answer is not None:
            action, reason = answer
            allowed = (SEND_BACK, STOP) if point in RETRY_AGENTS else (STOP,)
            if action not in allowed or not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"at {point} it may answer None or ({' or '.join(allowed)}, reason), "
                                 f"not {answer!r}")
    except Exception as exc:
        fired("failed", f"{type(exc).__name__}: {exc}"[-5000:])
        raise RuntimeError(f"The check {check.name} v{check.version} at {point} failed, so the work was neither "
                           f"passed nor rejected: {type(exc).__name__}: {exc}") from exc
    if answer is None:
        record.emit("experiment check", "contract_check", f"Check {check.name} at {point} let the work through")
        return None
    reason = reason[-5000:]
    if action == STOP:
        fired(STOP, reason)
        record.state["stopped_by_check"] = {"check": check.name, "version": check.version, "point": point,
                                            "reason": reason}
        return None
    fired(SEND_BACK, reason, retry_left=retry_left)
    return reason


def _no_retry_left(check: Check, reason: str) -> str:
    return f"The check {check.name} sent the work back and no retry is left: {reason[-1000:]}"


def _would_have(retries_left: bool) -> str:
    return "sent it back" if retries_left else "stopped the run"


def _repeated_keys(plan: ConceptualPlan, issues: list[str]) -> list[str]:
    """The built-table check's findings that leave usable tables."""
    starts = tuple(f"{model.name} duplicates declared grain keys " for model in plan.dimensions + plan.facts)
    return [issue for issue in issues if issue.startswith(starts)]


def _only_tests_failed(results: list[dict]) -> bool:
    """Whether a failed dbt build failed in its tests alone, not in building a model."""
    failed = [item["name"] for item in results if item["status"] in {"error", "fail"}]
    return bool(failed) and all(name.startswith("test.") for name in failed)


def _save_dbt_attempt(record: RunRecord, number: int, implementation: DimensionalPlan) -> None:
    state, emit, run_dir = record.state, record.emit, record.workspace.run_dir
    attempts_dir = run_dir / "attempts"
    attempts_dir.mkdir(exist_ok=True)
    path = attempts_dir / f"dbt_{number:02d}.json"
    path.write_text(implementation.model_dump_json(indent=2))
    state.setdefault("dbt_attempts", []).append(
        {"attempt": number, "artifact": str(path),
         "files": [item.path for item in implementation.files]}
    )
    emit("generating dbt models", "artifact", f"Saved dbt proposal {number}",
         {"path": str(path)})


def _track(record: RunRecord) -> None:
    state, root = record.state, record.workspace.root
    try:
        record_run(root, state)
    except Exception as exc:
        state["experiment_tracker_error"] = f"{type(exc).__name__}: {exc}"
        record.emit("experiment tracking", "failure", state["experiment_tracker_error"], notify=False)


def _prepare_sources(record: RunRecord, paths: list[Path]) -> tuple[list[str], dict, list[dict]]:
    state, emit = record.state, record.emit
    database = record.workspace.database
    settings = current_settings()
    state["experiment"] = provenance(paths)
    emit(
        "loading data",
        "start",
        "Loading original CSV/Parquet/JSON data into DuckDB raw schema",
    )
    _track(record)
    names = load_raw(database, paths)
    state["raw_names"] = names
    emit("loading data", "done", f"Loaded {len(names)} raw datasets")

    emit(
        "profiling data",
        "start",
        "Profiling columns, uniqueness, nulls and duplicate rows",
    )
    profiles = profile(database, names)
    check_limit(len(json.dumps(profiles, default=str)), settings.max_profile_chars, "Serialized source profile")
    state["profiles"] = profiles
    emit("profiling data", "done", "Raw data profile complete")

    emit(
        "inferring relationships",
        "start",
        "Checking shared keys and orphan references",
    )
    links = relationships(database, profiles)
    state["relationships"] = links
    emit(
        "inferring relationships",
        "done",
        f"Found {len(links)} candidate relationships",
    )

    return names, profiles, links


def _build_conceptual_model(record: RunRecord, request: str, names: list[str],
                            profiles: dict, links: list[dict], cost_experiments: frozenset[str], *,
                            checks: dict[str, Check] | None = None) -> ConceptualPlan:
    state, emit = record.state, record.emit
    emit(
        "conceptual modelling",
        "start",
        "Interpreting business request and source evidence",
    )
    plan = None
    issues = []
    state["conceptual_attempts"] = []
    max_revisions = current_setup().modeller.retry_limit
    for revision in range(max_revisions + 1):
        with stage_span(record.workspace.run_id, "conceptual modelling", attempt=revision + 1) as trace_attributes:
            plan = agents.conceptual(request, profiles, links, emit, feedback=issues, previous=plan,
                                     cost_experiments=cost_experiments, trace_attributes=trace_attributes)
            attempt = {"attempt": revision + 1, "status": "proposed", "proposal": plan.model_dump()}
            state["conceptual_attempts"].append(attempt)
            record.save()
            issues = plan_issues(plan, profiles, links)
            found = [issue.model_dump() for issue in issues]
            gate = current_setup().gate("plan_check")
            let_through = bool(issues) and gate == "record_only"
            if issues and gate != "on":
                _gate_fired(record, "plan_check", "modeller", revision + 1,
                            _would_have(revision < max_revisions), "; ".join(map(str, issues)))
            if let_through:
                issues = []
            sent_back = None
            if not issues:  # The check sees only work that the gate lets on.
                sent_back = _consult(record, checks or {}, PLAN, attempt=revision + 1,
                                     retry_left=revision < max_revisions, plan=plan.model_dump())
            if sent_back:
                issues = [ValidationIssue(boundary="conceptual", code="experiment_check",
                                          path=f"check.{checks[PLAN].name}", message=sent_back)]
                found = [issue.model_dump() for issue in issues]
            attempt.update(status="rejected" if issues else "accepted", issues=found)
            if issues:
                reject_attempt("; ".join(map(str, issues)))
            if not issues:
                break
            why = f"was sent back by the check {checks[PLAN].name}" if sent_back else "failed reference validation"
            emit("conceptual modelling", "failure", f"Plan attempt {revision + 1} {why}",
                 {"attempt": revision + 1, "issues": attempt["issues"]})
            # The plan check's state says nothing about a check's send-back.
            if revision >= max_revisions or (gate == "no_retry" and not sent_back):
                break
            emit(
                "conceptual modelling",
                "repair",
                f"Revising plan after the check {checks[PLAN].name} sent it back" if sent_back
                else f"Revising plan after {len(issues)} source/plan contract failures",
                {"issues": attempt["issues"], "revision": revision + 1},
            )
    if sent_back:
        raise ValueError(_no_retry_left(checks[PLAN], sent_back))
    if issues:
        raise ValueError(f"ConceptualPlan validation failed: {'; '.join(map(str, issues))}")
    if not let_through:
        emit(
            "conceptual modelling",
            "contract_check",
            "Source references and planned output links resolve in this run",
            {"models": [m.name for m in plan.dimensions + plan.facts],
             "sources": names},
        )
    state["plan"] = plan.model_dump()
    emit("conceptual modelling", "done", "Model plan accepted")

    return plan


def _build_models(record: RunRecord, names: list[str], plan: ConceptualPlan,
                  profiles: dict, links: list[dict], cost_experiments: frozenset[str], *,
                  checks: dict[str, Check] | None = None) -> list[str]:
    state, emit = record.state, record.emit
    database = record.workspace.database
    settings = current_settings()
    project = record.workspace.dbt_dir
    emit(
        "generating dbt models",
        "start",
        "Creating dbt sources, dimensions, facts and tests",
    )
    expected_models = {
        item.name for item in plan.dimensions + plan.facts
    }
    repair_count = 0
    max_repairs = current_setup().dbt_engineer.retry_limit
    built_schemas = None
    validation_failure = ""
    implementation = None
    while True:
        with stage_span(record.workspace.run_id, "generating dbt models", attempt=repair_count + 1) as trace_attributes:
            implementation = agents.implement(
                plan, profiles, links, emit, failure=validation_failure[-5000:], previous=implementation,
                cost_experiments=cost_experiments,
                trace_attributes=trace_attributes,
            )
            _save_dbt_attempt(record, repair_count + 1, implementation)
            produced_models = {
                f.path[:-4] for f in implementation.files if f.path.endswith(".sql")
            }
            validation_failure = ""
            sent_back = None
            failed_gate = None  # The dbt safety rules and the project write have no switch.
            repeated = []
            if expected_models != produced_models:
                failed_gate = "dbt_model_list"
                validation_failure = (
                    "dbt model set differs from plan: "
                    f"missing={sorted(expected_models - produced_models)}, "
                    f"extra={sorted(produced_models - expected_models)}"
                )
            else:
                try:
                    write_project(project, database, names, implementation)
                    state["dbt_explanation"] = implementation.explanation
                    emit("generating dbt models", "done", f"Wrote {len(implementation.files)} model files")
                except Exception as exc:
                    validation_failure = f"dbt project write failed: {type(exc).__name__}: {exc}"
            if not validation_failure:
                emit("dbt compile/build/test", "start", "Compiling dbt project")
                failed_gate = "dbt_compile"
                compile_result = run_dbt(project, "compile")
                compile_result["attempt"] = repair_count + 1
                state.setdefault("dbt_runs", []).append(compile_result)
                emit(
                    "dbt compile/build/test", "result",
                    f"compile: {'passed' if compile_result['ok'] else 'failed'}",
                )
                if compile_result["ok"]:
                    failed_gate = "dbt_build"
                    build_result = run_dbt(project, "build")
                    build_result["attempt"] = repair_count + 1
                    state["dbt_runs"].append(build_result)
                    emit(
                        "dbt compile/build/test", "result",
                        f"build: {'passed' if build_result['ok'] else 'failed'}",
                    )
                    if build_result["ok"]:
                        failed_gate = "dbt_test"
                        test_result = run_dbt(project, "test")
                        test_result["attempt"] = repair_count + 1
                        state["dbt_runs"].append(test_result)
                        emit(
                            "dbt compile/build/test", "result",
                            f"test: {'passed' if test_result['ok'] else 'failed'}",
                        )
                    else:
                        test_result = build_result
                else:
                    test_result = compile_result
                state["dbt_results"] = dbt_results(project)
                if test_result["ok"]:
                    failed_gate = "built_table_check"
                    try:
                        built_schemas = schemas(database, sorted(expected_models))
                        issues = validate_built_models(database, plan, built_schemas)
                        if current_setup().gate("built_table_check") == "record_only":
                            repeated = _repeated_keys(plan, issues)
                            issues = [issue for issue in issues if issue not in repeated]
                        if repeated:
                            _gate_fired(record, "built_table_check", "dbt_engineer", repair_count + 1,
                                        _would_have(repair_count < max_repairs), "; ".join(repeated))
                        validation_failure = "; ".join(issues)
                    except Exception as exc:
                        validation_failure = f"Built-schema inspection failed: {type(exc).__name__}: {exc}"
                    if not validation_failure:
                        if not repeated:
                            emit(
                                "dbt compile/build/test", "contract_check",
                                "Built model outputs match this run's plan",
                                {"model_columns": built_schemas},
                            )
                        sent_back = _consult(record, checks or {}, MODELS, attempt=repair_count + 1,
                                             retry_left=repair_count < max_repairs,
                                             model_names=sorted(expected_models), model_schemas=built_schemas)
                        if not sent_back:
                            state["dbt_attempts"][-1]["status"] = "accepted"
                            break
                        validation_failure, failed_gate = sent_back, None
                else:
                    validation_failure = test_result["output"][-5000:]
                    failures = [item for item in state["dbt_results"] if item["status"] not in {"pass", "success"}]
                    if failures:
                        validation_failure += "\nFailing dbt nodes: " + json.dumps(failures)
                    try:
                        current_schemas = schemas(database, sorted(expected_models))
                        model_issues = validate_built_models(database, plan, current_schemas)
                        if model_issues:
                            validation_failure += "\nObserved model contract failures: " + "; ".join(model_issues)
                    except Exception as exc:
                        validation_failure += f"\nModel inspection unavailable: {type(exc).__name__}: {exc}"
            state["dbt_attempts"][-1].update(status="rejected", error=validation_failure[-5000:])
            reject_attempt(validation_failure[-1500:])
            emit("validation and repair", "failure", validation_failure[-1500:])
            gate = current_setup().gate(failed_gate) if failed_gate else "on"
            # dbt build runs the tests too, so a failing test shows first as a failed build.
            if (failed_gate == "dbt_build" and gate == "on" and current_setup().gate("dbt_test") == "no_retry"
                    and _only_tests_failed(state["dbt_results"])):
                failed_gate, gate = "dbt_test", "no_retry"
            # A record-only gate still acts here: what it can't let through, such as a missing column.
            if gate == "no_retry":
                _gate_fired(record, failed_gate, "dbt_engineer", repair_count + 1,
                            _would_have(repair_count < max_repairs), validation_failure)
                raise RuntimeError(
                    f"dbt validation failed and {failed_gate} allows no retry: {validation_failure[-1000:]}"
                )
            if repair_count >= max_repairs:
                if sent_back:
                    raise RuntimeError(_no_retry_left(checks[MODELS], sent_back))
                raise RuntimeError(
                    f"dbt validation failed after {repair_count} repairs: {validation_failure[-1000:]}"
                )
            repair_count += 1
            emit(
                "validation and repair",
                "repair",
                f"Requesting dbt repair {repair_count}/{max_repairs}",
                {"failure": validation_failure[-5000:]},
            )
    state["repair_attempts"] = repair_count

    model_names = sorted(expected_models)
    state["model_names"] = model_names
    state["model_schemas"] = built_schemas
    emit(
        "validation and repair",
        "done",
        "Validated dbt tables are available in DuckDB",
    )

    return model_names


def _accept_analysis(record: RunRecord, request: str, plan: ConceptualPlan,
                     model_names: list[str], cost_experiments: frozenset[str], *,
                     sources: dict | None = None,
                     checks: dict[str, Check] | None = None) -> tuple[AnalyticalPlan, AcceptedResults]:
    state, emit = record.state, record.emit
    database = record.workspace.database
    settings = current_settings()
    summaries = summarize_models(database, model_names)
    # What a setup may add to what the Analyst is given.
    held = dict(sources or {})
    if "dbt_explanation" in state:
        held["dbt_explanation"] = state["dbt_explanation"]
    emit(
        "analytical interpretation",
        "start",
        "Deriving analytical results from validated models",
    )
    analysis = None
    accepted_results = None
    feedback = ""
    state["analysis_attempts"] = []
    max_repairs = current_setup().analyst.retry_limit
    for attempt in range(max_repairs + 1):
        with stage_span(record.workspace.run_id, "analytical interpretation", attempt=attempt + 1) as trace_attributes:
            def requested_chart_fired(reason):
                _gate_fired(record, "requested_chart_check", "analyst", attempt + 1, "sent it back", reason)

            with listening_to_gates(requested_chart_fired):
                proposed = agents.analyse(
                    request,
                    plan,
                    state["model_schemas"],
                    summaries,
                    emit,
                    database,
                    feedback=feedback,
                    previous=analysis,
                    held=held,
                    cost_experiments=cost_experiments,
                    trace_attributes=trace_attributes,
                )
            analysis = proposed
            emit(
                "analysis acceptance",
                "start",
                f"Validating and registering analysis attempt {attempt + 1}",
                {"titles": [spec.title for spec in proposed.analyses]},
            )
            try:
                sent, limit = len(proposed.analyses), settings.max_analyses
                if limit is not None and sent > limit:
                    raise AnalysisAcceptanceError(
                        -1, "analysis count", ValueError(f"{sent} analyses were returned; the limit is {limit}")
                    )
                accepted_results = accept_analyses(
                    database, model_names, proposed, max_charts=settings.max_charts
                )
            except AnalysisAcceptanceError as exc:
                feedback = str(exc)
                reject_attempt(feedback)
                state["analysis_attempts"].append(
                    {"attempt": attempt + 1, "status": "rejected", "index": exc.index,
                     "title": exc.title, "error": exc.database_error,
                     "proposal": proposed.model_dump()}
                )
                emit(
                    "analysis acceptance",
                    "failure",
                    f"Attempt {attempt + 1}: {feedback}",
                    {"index": exc.index, "title": exc.title, "error": exc.database_error},
                )
                gate = current_setup().gate("analysis_acceptance")
                if gate == "no_retry":
                    _gate_fired(record, "analysis_acceptance", "analyst", attempt + 1,
                                _would_have(attempt < max_repairs), feedback)
                if attempt >= max_repairs or gate == "no_retry":
                    raise
                emit(
                    "analytical interpretation",
                    "repair",
                    f"Requesting analysis correction {attempt + 1}/{max_repairs}",
                    {"error": feedback},
                )
            else:
                sent_back = None
                if checks and RESULTS in checks:
                    # As at plan and models, the attempt being judged is last in the agent's attempts.
                    judged = {"attempt": attempt + 1, "status": "proposed", "proposal": proposed.model_dump()}
                    sent_back = _consult(record, checks, RESULTS, attempt=attempt + 1,
                                         retry_left=attempt < max_repairs, analysis=proposed.model_dump(),
                                         analysis_attempts=[*state["analysis_attempts"], judged],
                                         analysis_results=_result_records(proposed, accepted_results, model_names))
                if not sent_back:
                    state["analysis_attempts"].append(
                        {"attempt": attempt + 1, "status": "accepted",
                         "proposal": proposed.model_dump()}
                    )
                    break
                feedback = sent_back
                reject_attempt(feedback)
                name = checks[RESULTS].name
                state["analysis_attempts"].append(
                    {"attempt": attempt + 1, "status": "rejected", "index": -1, "title": f"check {name}",
                     "error": feedback, "proposal": proposed.model_dump()}
                )
                emit("analysis acceptance", "failure", f"Attempt {attempt + 1} was sent back by the check {name}")
                # A later attempt with fewer analyses would leave some of these tables behind.
                with connect(database) as con:
                    for _, unwanted in accepted_results:
                        con.execute(f"DROP TABLE IF EXISTS {unwanted.relation}")
                if attempt >= max_repairs:
                    raise ValueError(_no_retry_left(checks[RESULTS], feedback))
                emit(
                    "analytical interpretation",
                    "repair",
                    f"Requesting analysis correction {attempt + 1}/{max_repairs}",
                    {"error": feedback},
                )
    assert analysis is not None and accepted_results is not None
    state["analysis"] = analysis.model_dump()
    emit(
        "analytical interpretation",
        "done",
        f"Selected {len(analysis.analyses)} accepted analytical queries",
    )

    state["analysis_results"] = []

    for (spec, accepted_result), kept in zip(accepted_results,
                                             _result_records(analysis, accepted_results, model_names)):
        state["analysis_results"].append(kept)
        emit(
            "analysis acceptance",
            "contract_check",
            f"Accepted {spec.title} as {accepted_result.relation}",
            {"row_count": accepted_result.row_count,
             "columns": accepted_result.columns,
             "concept_id": spec.concept_id,
             "qualification_id": getattr(spec.query, "qualification_id", None)},
        )

    emit(
        "analysis acceptance",
        "done",
        f"Accepted {len(accepted_results)} analytical results",
    )
    state["metrics"] = result_metrics(database, accepted_results)

    return analysis, accepted_results


def _result_records(analysis: AnalyticalPlan, accepted_results: AcceptedResults,
                    model_names: list[str]) -> list[dict]:
    """What the record holds of each accepted result."""
    return [
        {
            "title": spec.title,
            "result_id": accepted_result.result_id,
            "relation": accepted_result.relation,
            "rows": accepted_result.row_count,
            "columns": accepted_result.columns,
            "acceptance_id": accepted_result.acceptance_id,
            "executed_sql": analysis_statement(spec, analysis, model_names),
            "concept_id": spec.concept_id,
        }
        for spec, accepted_result in accepted_results
    ]


def _generate_findings(record: RunRecord, accepted_results: AcceptedResults,
                       cost_experiments: frozenset[str]) -> None:
    state, emit = record.state, record.emit
    database = record.workspace.database
    state["findings"] = []
    state["finding_attempts"] = []
    state["evidence"] = []
    for result_index, (spec, accepted_result) in enumerate(accepted_results):
        def register_evidence(evidence):
            state["evidence"].append(evidence)
            emit("analytical finding", "evidence", "Stored accepted-result evidence",
                 {"evidence_id": evidence["id"], "acceptance_id": evidence["acceptance_id"],
                  "rows": len(evidence["rows"]), "truncated": evidence["truncated"]})

        registry = EvidenceRegistry(accepted_result.acceptance_id, accepted_result.relation, register_evidence)
        result_tools = DuckDBResultTools(database, accepted_result.relation, accepted_result.columns, spec, registry)
        finding_error = ""
        finding = None
        for attempt in range(MAX_FINDING_REPAIRS + 1):
            with stage_span(record.workspace.run_id, "analytical finding", attempt=attempt + 1, result_index=result_index) as trace_attributes:
                finding = agents.interpret(
                    spec, accepted_result, emit, result_tools, feedback=finding_error, previous=finding,
                    executed_sql=state["analysis_results"][result_index]["executed_sql"],
                    cost_experiments=cost_experiments,
                    trace_attributes=trace_attributes,
                )
                try:
                    finding_text, evidence = render_finding(finding, registry)
                    state["findings"].append(
                        {"title": spec.title, "text": finding_text,
                         "evidence": evidence, "caveats": finding.caveats,
                         "methodology": {"question": spec.question, "population": spec.population_definition,
                                         "observation_rule": spec.observation_rule, "grain": spec.grain,
                                         "rationale": spec.rationale}}
                    )
                    state["finding_attempts"].append(
                        {"title": spec.title, "attempt": attempt + 1,
                         "status": "accepted", "proposal": finding.model_dump()}
                    )
                    emit(
                        "analytical finding",
                        "contract_check",
                        f"Finding for {spec.title} uses accepted result evidence",
                        {"relation": accepted_result.relation,
                         "evidence_ids": [item["id"] for item in evidence]},
                    )
                    break
                except Exception as exc:
                    finding_error = f"{type(exc).__name__}: {exc}"
                    reject_attempt(finding_error)
                    state["finding_attempts"].append(
                        {"title": spec.title, "attempt": attempt + 1,
                         "status": "rejected", "error": finding_error,
                         "proposal": finding.model_dump()}
                    )
                    emit(
                        "analytical finding",
                        "failure",
                        f"Finding attempt {attempt + 1} failed for {spec.title}: {finding_error}",
                    )
                    if attempt >= MAX_FINDING_REPAIRS:
                        raise


def _render_visualisations(record: RunRecord, accepted_results: AcceptedResults,
                           cost_experiments: frozenset[str], *, held: dict | None = None) -> None:
    state, emit = record.state, record.emit
    database = record.workspace.database
    settings = current_settings()
    run_dir = record.workspace.run_dir
    emit(
        "visualisation generation",
        "start",
        "Rendering Plotly figures from accepted analytical results",
    )
    state["plot_specs"] = []
    state["plot_attempts"] = []
    state["charts"] = []
    budget_error = ""
    unstarted = []
    for index, (spec, accepted_result) in enumerate(accepted_results):
        if accepted_result.row_count == 0:
            check_limit(len(state["charts"]) + 1, settings.max_charts, "Chart count")
            figure = go.Figure()
            figure.update_layout(title=spec.title)
            figure.add_annotation(text="No rows matched the analysis criteria", showarrow=False)
            figure.write_json(run_dir / f"chart_{index}.json")
            state["plot_specs"].append(None)
            state["charts"].append({"result_index": index, "concept_id": spec.concept_id,
                                    "title": spec.title, "file": f"chart_{index}.json"})
            state["plot_attempts"].append(
                {"title": spec.title, "status": "empty_result", "relation": accepted_result.relation}
            )
            emit(
                "visualisation generation", "contract_check",
                f"Rendered an empty-result figure for {spec.title}",
                {"relation": accepted_result.relation, "row_count": 0},
            )
            continue
        frame = load_result_frame(database, accepted_result)
        for variant_index, (label, selection) in enumerate(representation_selections(database, spec, accepted_result)):
            title = spec.title if label is None else f"{spec.title} — {label}"
            skipped = {"title": title, "status": "skipped", "result_index": index,
                       "concept_id": spec.concept_id, "relation": accepted_result.relation,
                       "plot": None, "presentation_selection": [f.model_dump() for f in selection]}
            if budget_error:
                state["plot_attempts"].append({**skipped, "error": budget_error})
                unstarted.append(title)
                continue
            with stage_span(record.workspace.run_id, "visualisation generation", result_index=index) as trace_attributes:
                check_limit(len(state["charts"]) + 1, settings.max_charts, "Chart count")
                plot = None
                try:
                    plot = agents.plot(spec, accepted_result, emit, database,
                                       selection=selection, original_request=state["request"],
                                       frame=frame, title=title, held=held,
                                       cost_experiments=cost_experiments, trace_attributes=trace_attributes)
                    fig = validate_plot_candidate(frame, plot, accepted_result, selection, title)
                except Exception as exc:
                    # With a proposal in hand, what failed is the chart check.
                    if plot is not None and current_setup().gate("chart_check") == "no_retry":
                        _gate_fired(record, "chart_check", "plotter", 1, "sent it back",
                                    f"{type(exc).__name__}: {exc}", result_index=index, title=title)
                    state["plot_attempts"].append(
                        {**skipped, "plot": plot.model_dump() if plot is not None else None,
                         "error": f"{type(exc).__name__}: {exc}"}
                    )
                    emit("visualisation generation", "failure", f"Chart skipped for {title}: {type(exc).__name__}: {exc}",
                         {"relation": accepted_result.relation,
                          "presentation_selection": [f.model_dump() for f in selection],
                          "plot": plot.model_dump() if plot is not None else None})
                    if isinstance(exc, RunBudgetExceededError):
                        # No further model calls; later empty results need none and are still drawn.
                        budget_error = f"{type(exc).__name__}: {exc}"
                    continue
                filename = f"chart_{index}_{variant_index}.json"
                fig.write_json(run_dir / filename)
                state["charts"].append({"result_index": index, "concept_id": spec.concept_id,
                                        "title": title, "file": filename})
                state["plot_attempts"].append(
                    {"title": title, "status": "accepted", "plot": plot.model_dump(),
                     "presentation_selection": [f.model_dump() for f in selection]}
                )
                state["plot_specs"].append(plot.model_dump())
                emit("visualisation generation", "contract_check", f"Rendered {title} from {accepted_result.relation}",
                     {"function": plot.function, "columns": plot.columns, "options": plot.options,
                      "filters": [f.model_dump() for f in selection]})
    if unstarted:
        emit("visualisation generation", "failure",
             f"Skipped {len(unstarted)} remaining chart{'' if len(unstarted) == 1 else 's'}: {budget_error}",
             {"titles": unstarted})
    emit("visualisation generation", "done", f"Rendered {len(state['charts'])} figures")
