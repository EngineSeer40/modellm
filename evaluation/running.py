"""Send one case through the app, score it and open it. This is the only command that can spend money.

Without --paid nothing is written, no client is made and no agent is called.
"""

import hashlib
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from src.config import DEFAULT_MODEL, DEFAULT_PLOTTING_MODEL, ReleaseSettings, boolean
from src.context_cost import configured_cost_experiments
from src.telemetry import configure_langfuse, flush_telemetry
from src.ui.saved_run import load_saved_run
from src.ui.static_demo import single_file
from src.workflow import run
from src.workspace import RunWorkspace, atomic_json, validate_submission

from .case import load_case
from .scoring import EVALUATION, score
from .show import show
from .tracing import DATASET, MAX_VALUE, experiment_metadata, keep_in_step, run_as_experiment

RUNS = Path(__file__).parent / "runs"
REPO = Path(__file__).parents[1]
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


class StartOnce:
    """The paid run, which this refuses to start a second time."""

    def __init__(self, start):
        self.start, self.started = start, False

    def __call__(self):
        if self.started:
            raise RuntimeError("This run has already been started, and is not started again")
        self.started = True
        return self.start()


def run_case(name: str, *, paid: bool, max_cost: float, runs: Path, scores: Path, experiment: str | None = None,
             dataset: str = DATASET) -> int:
    if not 0 < max_cost <= MAX_COST_USD:  # Also here, for a caller that isn't the command line.
        raise ValueError(f"The cost limit must be above 0 and at most {MAX_COST_USD}, not {max_cost}")
    if experiment is not None and not (experiment.strip() and len(experiment) <= MAX_VALUE):
        raise ValueError(f"The experiment name must have 1 to {MAX_VALUE} characters")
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
    _describe(case, settings, runs, experiment)
    if paid is not True:
        lower = "" if max_cost == MAX_COST_USD else f" --max-cost {max_cost}"
        named = "" if experiment is None else f" --experiment {shlex.quote(experiment)}"
        print("\nNothing has been run. To run it for real, which costs money, add --paid:\n"
              f"  uv run --frozen --env-file .env python -m evaluation run {name} --paid{lower}{named}")
        return 0

    # The app's default set-up and a private trace, for this process only.
    os.environ.pop("MODELLM_COST_EXPERIMENTS", None)
    os.environ["MODELLM_LANGFUSE_PUBLIC"] = "false"
    configure_langfuse()
    try:
        workspace = RunWorkspace.create(runs)
        experiment = experiment or f"{case.name} {workspace.run_id}"
        # The run's record names no case, and this is written first so an interrupted run can be traced.
        was = _record_run(workspace.run_dir, case, settings, experiment)
        print(f"\nRunning {workspace.run_id}", flush=True)

        def without(reason: str) -> None:
            atomic_json(workspace.run_dir / EVALUATION, {**was, "experiment": None})
            with suppress(OSError):
                print(f"  No Langfuse experiment for this run: {reason}", flush=True)

        start = StartOnce(lambda: run(list(case.files), case.request, runs, workspace=workspace, settings=settings,
                                      on_event=_progress(time.monotonic())))
        state, runner_problem = run_as_experiment(start, case=was["case"], name=experiment, dataset=dataset,
                                                  metadata=experiment_metadata(was), without=without)
    finally:
        flush_telemetry()

    problems = []
    if runner_problem:
        problems.append("Langfuse may not show this run as an experiment. It was not run again. "
                        f"{runner_problem}")
    if page_problem := _save_page(workspace.run_dir):
        problems.append(page_problem)
    checked = set()
    try:
        score(workspace.run_dir, scores, checked=checked)
    except Exception as error:
        problems.append(f"Scoring failed, so this run may have no scores: {type(error).__name__}: {error}")
    print()
    print(show(workspace.run_dir, scores), end="")
    for problem in problems:
        print(f"\n{problem}")
    # After the results are shown, because this can wait for Langfuse to have the whole trace.
    print()
    for line in keep_in_step(workspace.run_dir, scores, checked=checked, wait=True):
        print(line)
    return 0 if state["status"] == "complete" else 1


def _save_page(folder: Path) -> str | None:
    """The run as page.html, which opens from disk. Returns why it couldn't be made, and never fails the run."""
    page = folder / "page.html"
    try:
        page.write_text(single_file(load_saved_run(folder)), encoding="utf-8")
    except Exception as error:
        with suppress(OSError):
            page.unlink(missing_ok=True)  # Never half a page.
        return f"The page of this run wasn't saved. {type(error).__name__}: {' '.join(str(error).split())}"[:300]
    return None


def _record_run(folder: Path, case, settings: ReleaseSettings, experiment: str) -> dict:
    """What the run was: the case in full, the set-up and the code. No agent is given this file."""
    was = {
        "experiment": experiment,
        "case": {
            "name": case.name,
            "files": [{"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                      for path in case.files],
            "request": case.request, "data_level": case.data_level, "request_level": case.request_level,
            "strains": case.strains, "set": case.set, "why": case.why, "facts": case.facts,
        },
        "setup": {
            "name": "default",
            "models": {"model_id": settings.model_id, "plotting_model_id": settings.plotting_model_id},
            "region": settings.region,
            "limits": {name: getattr(settings, name) for name in ("max_cost_usd", *LIMITS)},
            "cost_experiments": sorted(configured_cost_experiments()),
        },
        **code_state(folder),
        "started_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    atomic_json(folder / EVALUATION, was)
    return was


def code_state(folder: Path, repo: Path = REPO) -> dict:
    """The commit, and code.patch in `folder` when the code differs from it.

    Git works on a copy of the index, so the user's own is never written.
    """
    state = {"commit": None, "patch": None, "untracked": []}
    try:
        with tempfile.TemporaryDirectory() as temporary:
            index = Path(temporary) / "index"

            def git(*args, env=None) -> bytes:
                return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True).stdout

            state["commit"] = git("rev-parse", "HEAD").decode().strip()
            # copy2 keeps the time, which Git uses to notice a file changed just after it was indexed.
            shutil.copy2(repo / os.fsdecode(git("rev-parse", "--git-path", "index").rstrip(b"\n")), index)
            own = {**os.environ, "GIT_INDEX_FILE": str(index)}
            listed = git("ls-files", "--others", "--exclude-standard", "-z", "--", "src", "evaluation", env=own)
            state["untracked"] = [os.fsdecode(name) for name in listed.split(b"\0") if name]
            if state["untracked"]:
                git("--literal-pathspecs", "add", "--intent-to-add", "--", *state["untracked"], env=own)
            # The options undo any user setting that would stop the patch from applying.
            patch = git("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "diff", "--binary",
                        "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "HEAD", env=own)
            if patch:
                (folder / "code.patch").write_bytes(patch)
                state["patch"] = "code.patch"
    except (OSError, subprocess.SubprocessError) as error:
        detail = (getattr(error, "stderr", None) or b"").decode(errors="replace").strip()
        state["git_error"] = f"{type(error).__name__}: {error} {detail}".strip()
        with suppress(OSError):
            print(f"\nThe code of this run isn't fully recorded. {state['git_error']}", flush=True)
    return state


def _describe(case, settings: ReleaseSettings, runs: Path, experiment: str | None) -> None:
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
Experiment: {experiment or f'{case.name} <new run ID>'}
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
