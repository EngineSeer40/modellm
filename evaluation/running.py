"""Send one case through the app, score it and open it. This is the only command that can spend money.

Without --paid nothing is written, no client is made and no agent is called.
"""

import os
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from src.config import DEFAULT_MODEL, DEFAULT_PLOTTING_MODEL, ReleaseSettings, boolean
from src.telemetry import configure_langfuse, flush_telemetry
from src.workflow import run
from src.workspace import RunWorkspace, atomic_json, validate_submission

from .case import load_case
from .scoring import case_path, score
from .show import show

RUNS = Path(__file__).parent / "runs"
ESTIMATE = "about USD 0.22 for the call centre case (measured once, 28 December 2026)"
# These replace whatever the environment says. --max-cost can only lower the first.
MAX_COST_USD = 0.75
LIMITS = dict(
    run_seconds=1800, max_model_calls=60, max_output_tokens=16384, max_analyses=4, max_charts=5,
    # The upload and source limits of infra/parameters.json.example.
    max_file_bytes=20 * 1024**2, max_upload_bytes=60 * 1024**2, max_prompt_chars=12000,
    max_source_rows=20000, max_source_columns=30, max_profile_chars=200000,
    # So large that the app's clean-up, which every run starts with, never removes an evaluation run.
    retention_seconds=10 * 365 * 86400, workspace_bytes=1024**4,
)


def run_case(name: str, *, paid: bool, max_cost: float, runs: Path, scores: Path) -> int:
    if not 0 < max_cost <= MAX_COST_USD:  # Also here, for a caller that isn't the command line.
        raise ValueError(f"The cost limit must be above 0 and at most {MAX_COST_USD}, not {max_cost}")
    case = load_case(name)
    runs = Path(runs).resolve()
    # Built here, not with from_env, so that only the region and the models come from the environment.
    settings = ReleaseSettings(
        region=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION", "ap-southeast-2"),
        model_id=os.environ.get("MODELLM_BEDROCK_MODEL_ID") or DEFAULT_MODEL,
        plotting_model_id=os.environ.get("MODELLM_PLOTTING_MODEL_ID") or DEFAULT_PLOTTING_MODEL,
        runs_root=str(runs), max_cost_usd=max_cost, **LIMITS)
    settings.validate()
    validate_submission([(path.name, path.read_bytes()) for path in case.files], case.request, settings)
    _describe(case, settings, runs)
    if paid is not True:
        lower = "" if max_cost == MAX_COST_USD else f" --max-cost {max_cost}"
        print("\nNothing has been run. To run it for real, which costs money, add --paid:\n"
              f"  uv run --frozen --env-file .env python -m evaluation run {name} --paid{lower}")
        return 0

    # The app's default set-up and a private trace, for this process only.
    os.environ.pop("MODELLM_COST_EXPERIMENTS", None)
    os.environ["MODELLM_LANGFUSE_PUBLIC"] = "false"
    configure_langfuse()
    try:
        workspace = RunWorkspace.create(runs)
        # The run's record names no case, and this is written first so an interrupted run can be traced.
        path = case_path(workspace.run_id, scores)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(path, {"case": case.name, "data_level": case.data_level,
                           "request_level": case.request_level,
                           "started_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        print(f"\nRunning {workspace.run_id}", flush=True)
        state = run(list(case.files), case.request, runs, workspace=workspace, settings=settings,
                    on_event=_progress(time.monotonic()))
    finally:
        flush_telemetry()

    problem = None
    try:
        score(workspace.run_dir, scores)
    except Exception as error:
        problem = f"Scoring failed, so this run may have no scores: {type(error).__name__}: {error}"
    print()
    print(show(workspace.run_dir, scores), end="")
    if problem:
        print(f"\n{problem}")
    return 0 if state["status"] == "complete" else 1


def _describe(case, settings: ReleaseSettings, runs: Path) -> None:
    mib = 1024**2
    print(f"""Case: {case.name} (data {case.data_level}, request {case.request_level})
Files: {', '.join(path.name for path in case.files)}
Request: {case.request}
Models (region {settings.region}):
  Modeller, dbt engineer, Analyst: {settings.model_id}
  Plotter: {settings.plotting_model_id}
Limits:
  cost USD {settings.max_cost_usd} (no model call starts once the reported cost reaches this)
  {settings.run_seconds} seconds, {settings.max_model_calls} model calls, \
{settings.max_output_tokens} output tokens a call, {settings.max_analyses} analyses, {settings.max_charts} charts
  uploads: {settings.max_file_bytes // mib} MiB a file, {settings.max_upload_bytes // mib} MiB in all, \
{settings.max_prompt_chars} request characters
  sources: {settings.max_source_rows} rows, {settings.max_source_columns} columns, \
{settings.max_profile_chars} profile characters
Estimated cost: {ESTIMATE}
Run goes to: {runs}/<new run ID>
Trace: {'private, sent to Langfuse' if _traced() else 'off'}""")


def _traced() -> bool:
    """The same conditions as configure_langfuse, without making a client."""
    try:
        enabled = boolean("MODELLM_LANGFUSE_ENABLED", False)
    except ValueError:
        return False
    return enabled and all(os.environ.get(key, "").strip() for key in (
        "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"))


def _progress(started: float):
    def on_event(event: dict) -> None:
        if event["kind"] == "start":
            # A closed terminal or pipe must not fail a run that has been paid for.
            with suppress(OSError):
                print(f"  {time.monotonic() - started:>5.0f}s  {event['stage']}", flush=True)

    return on_event
