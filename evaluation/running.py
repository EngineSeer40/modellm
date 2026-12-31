"""Send one case through the app, score it and open it. This is the only command that can spend money.

Without --paid or --simulated nothing is written, no client is made and no agent is called. A simulated run has
Claude Code answer in place of Bedrock: it costs no money and isn't entered in the running total.
"""

import hashlib
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from contextlib import nullcontext, suppress
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from src.config import DEFAULT_DBT_MODEL, DEFAULT_MODEL, DEFAULT_PLOTTING_MODEL, ReleaseSettings, boolean
from src.providers import SIMULATED_PROVIDER, get_provider
from src.setup import STAGE_AGENTS, Setup
from src.telemetry import configure_langfuse, flush_telemetry
from src.ui.saved_run import load_saved_run
from src.ui.static_demo import single_file
from src.workflow import run
from src.workspace import RunWorkspace, atomic_json, validate_submission

from .case import CASES, load_case
from .code_version import exported
from .scoring import EVALUATION, is_simulated, score
from .setup_file import DEFAULT, SETUPS, acting_checks, changed_things, load_code, load_setup, setup_record
from .show import show
from .spending import check_writable, counted, total_text
from .tracing import DATASET, MAX_VALUE, experiment_metadata, keep_in_step, run_as_experiment

RUNS = Path(__file__).parent / "runs"
REPO = Path(__file__).parents[1]
NAMES = {"modeller": "Modeller", "dbt_engineer": "dbt engineer", "analyst": "Analyst", "plotter": "Plotter"}
ESTIMATE = "about USD 0.22 for the call centre case (measured once, 28 December 2026)"
SIMULATED_COST = ("simulated, so no price: it uses your Claude plan's allowance and no Bedrock money, and nothing is "
                  "added to the running total")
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


def run_settings(runs: Path, max_cost: float) -> ReleaseSettings:
    """The settings of an evaluation run. Only the region and the models come from the environment."""
    # Built here, not with from_env, for that reason.
    settings = ReleaseSettings(
        region=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION", "ap-southeast-2"),
        model_id=os.environ.get("MODELLM_BEDROCK_MODEL_ID") or DEFAULT_MODEL,
        dbt_model_id=os.environ.get("MODELLM_DBT_MODEL_ID") or DEFAULT_DBT_MODEL,
        plotting_model_id=os.environ.get("MODELLM_PLOTTING_MODEL_ID") or DEFAULT_PLOTTING_MODEL,
        runs_root=str(runs), max_cost_usd=max_cost, **LIMITS)
    settings.validate()
    return settings


def check_options(max_cost: float, experiment: str | None) -> None:
    """Also here, for a caller that isn't the command line."""
    if not 0 < max_cost <= MAX_COST_USD:
        raise ValueError(f"The cost limit must be above 0 and at most {MAX_COST_USD}, not {max_cost}")
    if experiment is not None and not (experiment.strip() and len(experiment) <= MAX_VALUE):
        raise ValueError(f"The experiment name must have 1 to {MAX_VALUE} characters")


def choose_provider(setup: Setup, settings: ReleaseSettings, *, paid: bool, simulated: bool) -> Setup:
    """The setup that is used and recorded: --simulated names the simulated provider in it. Refuses flags that
    disagree, and what the provider named can't answer, before anything is made."""
    if paid and simulated:
        raise ValueError("--paid and --simulated can't both be given")
    if paid and setup.provider:
        raise ValueError(f"The setup names the provider {setup.provider}, which is simulated: give --simulated, "
                         "not --paid")
    if simulated:
        setup = replace(setup, provider=SIMULATED_PROVIDER)
    if setup.provider:  # Bedrock's checks are made by the command itself and by the run.
        get_provider(setup.provider).check(setup, settings)
    return setup


def private_tracing() -> None:
    """The app's default set-up and a private trace, for this process only."""
    os.environ.pop("MODELLM_COST_EXPERIMENTS", None)
    os.environ["MODELLM_LANGFUSE_PUBLIC"] = "false"
    configure_langfuse()


def run_case(name: str, *, paid: bool, max_cost: float, runs: Path, scores: Path, spending: Path,
             simulated: bool = False, experiment: str | None = None, dataset: str = DATASET, setup_name: str | None = None,
             setups: Path = SETUPS, cases: Path = CASES, series: dict | None = None, entered=None, also=()) -> int:
    """An experiment gives `series`, what the run is within it, `entered`, which is called with the run ID
    before the first model call can happen, and `also`, the evaluators it was sealed with, as (point, name). The
    running total is then the experiment's to say."""
    check_options(max_cost, experiment)
    case = load_case(name, cases)
    runs = Path(runs).resolve()
    settings = run_settings(runs, max_cost)
    validate_submission([(path.name, path.read_bytes()) for path in case.files], case.request, settings)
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
            version.check(settings, used, case={"name": case.name, "facts": case.facts})
        return _run_case(case, settings, runs, scores, experiment, dataset, setup_name, setup, used, version,
                         paid=paid, simulated=simulated, max_cost=max_cost, spending=spending, series=series,
                         entered=entered, also=also)


def _run_case(case, settings, runs, scores, experiment, dataset, setup_name, setup, used, version, *, paid,
              simulated, max_cost, spending, series, entered, also) -> int:
    name = case.name
    _describe(case, settings, runs, experiment, setup, used)
    free = is_simulated(used["content"])
    if paid is not True and simulated is not True:
        lower = "" if max_cost == MAX_COST_USD else f" --max-cost {max_cost}"
        named = "" if experiment is None else f" --experiment {shlex.quote(experiment)}"
        with_setup = "" if setup_name is None else f" --setup {shlex.quote(setup_name)}"
        if not free:
            print(total_text(spending, max_cost))
        how, flag = (("simulated, which uses your Claude plan and no Bedrock money", "--simulated") if free
                     else ("for real, which costs money", "--paid"))
        print(f"\nNothing has been run. To run it {how}, add {flag}:\n"
              f"  uv run --frozen --env-file .env python -m evaluation run {name} {flag}{with_setup}{lower}{named}")
        return 0

    if not free:
        if not entered:
            print(total_text(spending, max_cost))
        check_writable(spending)
    private_tracing()
    try:
        workspace = RunWorkspace.create(runs)
        experiment = experiment or f"{case.name} {workspace.run_id}"
        # The run's record names no case, and this is written first so an interrupted run can be traced.
        was = _record_run(workspace.run_dir, case, settings, experiment, used, version,
                          **({"series": series} if series else {}))
        print(f"\nRunning {workspace.run_id}", flush=True)

        def begin():
            if entered:
                entered(workspace.run_id)
            with nullcontext() if free else counted(spending, workspace, max_cost):
                if version:
                    return version.run(settings, used, workspace, case.request, files=case.files, case=was["case"])
                return run(list(case.files), case.request, runs, workspace=workspace, settings=settings, setup=setup,
                           on_event=progress(time.monotonic()), checks=acting_checks(setup, was["case"]))

        state, runner_problem = experiment_run(
            workspace.run_dir, was, experiment_metadata(was), dataset, begin)
    finally:
        flush_telemetry()
    return report(workspace.run_dir, scores, state, runner_problem, also)


def experiment_run(folder: Path, was: dict, metadata: dict, dataset: str, start) -> tuple[dict, str | None]:
    """Call `start` once, as an experiment over the case's dataset item if one can be made."""

    def without(reason: str) -> None:
        atomic_json(folder / EVALUATION, {**was, "experiment": None})
        with suppress(OSError):
            print(f"  No Langfuse experiment for this run: {reason}", flush=True)

    return run_as_experiment(StartOnce(start), case=was["case"], name=was["experiment"], dataset=dataset,
                             metadata=metadata, without=without)


def report(folder: Path, scores: Path, state: dict, runner_problem: str | None, also=()) -> int:
    """After the run: save its page, score it, show it and bring Langfuse up to date. Returns the exit code."""
    problems = []
    if runner_problem:
        problems.append("Langfuse may not show this run as an experiment. It was not run again. "
                        f"{runner_problem}")
    if page_problem := _save_page(folder):
        problems.append(page_problem)
    checked, broken = set(), []
    try:
        score(folder, scores, checked=checked, broken=broken, also=also)
    except Exception as error:
        problems.append(f"Scoring failed, so this run may have no scores: {type(error).__name__}: {error}")
    problems += [f"Not loaded, so not scored: {name} at {point}: {' '.join(why.split())}"
                 for point, name, why in broken]
    print()
    print(show(folder, scores), end="")
    for problem in problems:
        print(f"\n{problem}")
    # After the results are shown, because this can wait for Langfuse to have the whole trace.
    print()
    for line in keep_in_step(folder, scores, checked=checked, wait=True):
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


def _record_run(folder: Path, case, settings: ReleaseSettings, experiment: str, used: dict,
                version=None, **more) -> dict:
    """What the run was: the case in full, the set-up and the code. No agent is given this file."""
    return write_evaluation(folder, {
        "name": case.name,
        "files": [{"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                  for path in case.files],
        "request": case.request, "data_level": case.data_level, "request_level": case.request_level,
        "strains": case.strains, "set": case.set, "why": case.why, "facts": case.facts,
    }, settings, experiment, used, version, **more)


def write_evaluation(folder: Path, case: dict | None, settings: ReleaseSettings, experiment: str | None,
                     used: dict, version=None, **more) -> dict:
    """Write the run's evaluation.json and return what it holds.

    `commit` and code.patch are always those of the product code that ran. For another version of it, today's
    code, which recorded and scored the run, is under `evaluation_code`, with evaluation.patch.
    """
    if version:
        if version.patch is not None:
            (folder / "code.patch").write_bytes(version.patch)
        code = {"commit": version.commit, "patch": None if version.patch is None else "code.patch", "untracked": [],
                "evaluation_code": code_state(folder, patch_name="evaluation.patch")}
    else:
        code = code_state(folder)
    was = {
        "experiment": experiment,
        "case": case,
        "setup": {
            **used,
            # The app's own models, which the setup is compared with; the ones used are in "content".
            "models": {"model_id": settings.model_id, "dbt_model_id": settings.dbt_model_id,
                       "plotting_model_id": settings.plotting_model_id},
            "region": settings.region,
            "limits": {name: getattr(settings, name) for name in ("max_cost_usd", *LIMITS)},
        },
        **more,
        **code,
        "started_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    atomic_json(folder / EVALUATION, was)
    return was


def code_state(folder: Path, repo: Path = REPO, patch_name: str = "code.patch") -> dict:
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
                (folder / patch_name).write_bytes(patch)
                state["patch"] = patch_name
    except (OSError, subprocess.SubprocessError) as error:
        detail = (getattr(error, "stderr", None) or b"").decode(errors="replace").strip()
        state["git_error"] = f"{type(error).__name__}: {error} {detail}".strip()
        with suppress(OSError):
            print(f"\nThe code of this run isn't fully recorded. {state['git_error']}", flush=True)
    return state


def _describe(case, settings: ReleaseSettings, runs: Path, experiment: str | None, setup: Setup, used: dict) -> None:
    changed = changed_things(used["changes"], used["tool_files"])
    differs = "".join(f"\n  {name}: {value}" for name, value in changed.items())
    models = "".join(f"\n  {NAMES[agent]}: {setup.model_id(stage, settings)}" for stage, agent in STAGE_AGENTS.items())
    print(f"""Case: {case.name} (data {case.data_level}, request {case.request_level})
Files: {', '.join(path.name for path in case.files)}
Request: {case.request}
Setup: {used["name"]} ({"differs" if changed else "nothing differs"} from the default){differs}
Models (region {settings.region}):{models}
{limits_text(settings, is_simulated(used["content"]))}
Estimated cost: {SIMULATED_COST if is_simulated(used["content"]) else ESTIMATE}
Run goes to: {runs}/<new run ID>
Experiment: {experiment or f'{case.name} <new run ID>'}
{trace_text()}""")


def limits_text(settings: ReleaseSettings, simulated: bool = False) -> str:
    mib = 1024**2
    cost = ("none is counted, as the run is simulated" if simulated
            else f"USD {settings.max_cost_usd} (no model call starts once the reported cost reaches this)")
    return f"""Limits:
  cost {cost}
  {settings.run_seconds} seconds, {settings.max_model_calls} model calls, \
{settings.max_output_tokens} output tokens a call, {settings.max_analyses} analyses, {settings.max_charts} charts
  uploads: {settings.max_file_bytes // mib} MiB a file, {settings.max_upload_bytes // mib} MiB in all, \
{settings.max_prompt_chars} request characters
  sources: {settings.max_source_rows} rows, {settings.max_source_columns} columns, \
{settings.max_profile_chars} profile characters"""


def trace_text() -> str:
    return f"Trace: {'private, sent to Langfuse' if _traced() else 'off'}"


def _traced() -> bool:
    """The same conditions as configure_langfuse, without making a client."""
    try:
        enabled = boolean("MODELLM_LANGFUSE_ENABLED", False)
    except ValueError:
        return False
    return enabled and all(os.environ.get(key, "").strip() for key in (
        "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL"))


def progress(started: float):
    def on_event(event: dict) -> None:
        if event["kind"] == "start":
            # A closed terminal or pipe must not fail a run that has been paid for.
            with suppress(OSError):
                print(f"  {time.monotonic() - started:>5.0f}s  {event['stage']}", flush=True)

    return on_event
