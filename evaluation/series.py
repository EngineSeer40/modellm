"""Running a sealed experiment: its runs in the sealed order, under its cap, and going on after any stop.

The journal, journal.json in the sealed folder, is what stops a run from starting twice. A run is entered there,
by its run ID, before its first model call can happen, and its ending is noted afterwards. An entry without an
ending is judged from the run's record when the series goes on, and is never taken as not started. A lock lets
one process at a time run a series.

A run ends as `finished`, `failed` (what FactFlow did, which is never repeated) or `lost` (to the provider or the
machine, which may be made once more). A run lost because you stopped it with Ctrl-C is marked `stopped_by_you`
and doesn't use up that once.
"""

import fcntl
import json
import re
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from src.workspace import atomic_json

from . import code_version
from .experiment import Plan, kept_evaluators, open_series, seal
from .part_run import run_part
from .running import MAX_COST_USD, run_case
from .spending import recount, run_cost, total_text

JOURNAL = "journal.json"
FINISHED, FAILED, LOST = "finished", "failed", "lost"
TRIES = 2  # A lost run is made once more.
LOST_IN_A_ROW = 2  # So many pause the series, so that an outage doesn't use up each run's one repeat.
# What the provider or the machine says when a run can't go on. An exception's type counts only where it leads
# the message, and an AWS code only in botocore's own words, so that text from the data isn't taken for either.
# A disk or credentials message counts only there too: a failed dbt build quotes values from the data.
USAGE_UNKNOWN = "provider usage or pricing unavailable"
OUTSIDE = (
    ("a credentials or connection problem", re.compile(
        r"^(EventLoopException: )?(NoCredentialsError|PartialCredentialsError|CredentialRetrievalError|"
        r"TokenRetrievalError|UnauthorizedSSOTokenError|SSOTokenLoadError|EndpointConnectionError|"
        r"ConnectionClosedError|ConnectTimeoutError|ReadTimeoutError|ModelThrottledException|EventStreamError|"
        r"ProtocolError|ConnectionError|ConnectionResetError|BrokenPipeError)\b|^(EventLoopException: )?Unable to locate "
        r"credentials")),
    ("the provider refused or couldn't answer", re.compile(
        r"An error occurred \((ExpiredToken(Exception)?|UnrecognizedClientException|AccessDeniedException|"
        r"InvalidSignatureException|ThrottlingException|TooManyRequestsException|ServiceQuotaExceededException|"
        r"ServiceUnavailableException|InternalServerException|ModelNotReadyException)\)", re.IGNORECASE)),
    ("the disk is full", re.compile(
        r"^(EventLoopException: )?((OSError|IOException): .*(\[Errno (28|122)\]|No space left on device)|"
        r"\[Errno (28|122)\])", re.DOTALL)),
    ("the provider's usage became unknown", re.compile(USAGE_UNKNOWN)),
)


class JournalError(Exception):
    """The journal can't be written, so no run may start."""


def judge(record_path: Path) -> tuple[str, str]:
    """How a run ended, and why, from its record. What can't be told to be lost is failed."""
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        status = record.get("status")
        if status not in ("complete", "failed"):
            return LOST, "its record never ended, so its process was stopped or died"
        if record.get("process_ended_early"):
            return LOST, f"its process died: {record.get('error')}"
        events = record.get("events") or []
        transport = {event["message"] for event in events if event.get("kind") == "model_failure"
                     and event["detail"].get("category") == "transport"}

        def outside(error: str) -> str | None:
            if error in transport:
                return "a model call failed in transport"
            return next((what for what, pattern in OUTSIDE if pattern.search(error)), None)

        if status == "complete":
            for chart in record.get("plot_attempts") or []:
                error = chart.get("error") or ""
                if chart.get("status") == "skipped" and (what := outside(error)):
                    return LOST, f"a chart is missing because {what}: {error}"[:300]
            return FINISHED, ""
        error = record.get("error") or ""
        # A chart's failure never ends a run. Any other call that failed last is what ended it.
        calls = [event for event in events if event.get("kind") in ("model_call", "model_failure")
                 and event.get("stage") != "visualisation generation"]
        ended_by = calls[-1] if calls and calls[-1]["kind"] == "model_failure" else None
        if ended_by and ended_by["detail"].get("category") == "transport":
            return LOST, f"the model call that ended it failed in transport: {ended_by['message']}"[:300]
        if USAGE_UNKNOWN in error:
            # A call that failed for any reason leaves the usage unknown, and the next one is then refused. What
            # failed first says whose failure it was.
            first = next((event for event in calls if event.get("kind") == "model_failure"
                          and USAGE_UNKNOWN not in event["message"]), None)
            if first and first["detail"].get("category") != "transport" and not outside(first["message"]):
                return FAILED, f"a model call FactFlow made failed, and no more could be made: {first['message']}"[:300]
        if what := outside(error):
            return LOST, f"{what}: {error}"[:300]
        return FAILED, f"FactFlow failed it, or it can't be told what did: {error}"[:300]
    except FileNotFoundError:
        return LOST, "it left no record"
    except Exception as problem:
        return FAILED, f"its record can't be read, so it can't be told: {type(problem).__name__}: {problem}"[:300]


def read_journal(folder: Path) -> list[dict]:
    """The entries. None only when there is no journal yet: one that can't be read is never started again."""
    try:
        entries = json.loads((folder / JOURNAL).read_text(encoding="utf-8"))["runs"]
        for entry in entries:
            entry["place"], entry["run_id"], entry["limit_usd"], entry["outcome"]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError(f"The journal {folder / JOURNAL} can't be read, and no run of this experiment starts "
                         f"until it is put right. Don't delete it. {type(error).__name__}: {error}") from error
    return entries


def _write_journal(folder: Path, entries: list[dict]) -> None:
    try:
        atomic_json(folder / JOURNAL, {"runs": entries})
    except OSError as error:
        raise JournalError(f"The journal {folder / JOURNAL} can't be written. {type(error).__name__}: "
                           f"{error}") from error


@contextmanager
def _only_one(folder: Path):
    """Held while a series runs. The system lets it go when the process ends, however it ends, and so does the
    process of its run, which can live for some seconds longer: until then its record may still change."""
    with (folder / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Another process is running this experiment ({folder}). Nothing was started. A run "
                             "that was just stopped can take a few seconds to end.") from None
        code_version.HELD.add(lock.fileno())
        try:
            yield
        finally:
            code_version.HELD.discard(lock.fileno())


def _spent(entries: list[dict], runs: Path) -> float:
    return sum(run_cost(runs / entry["run_id"] / "result.json", entry["limit_usd"])[0] for entry in entries)


def due(entries: list[dict], place: int) -> bool:
    """Whether a run is still to be made. One lost because you stopped it isn't counted as a try."""
    tries = [entry["outcome"] for entry in entries if entry["place"] == place and not entry.get("stopped_by_you")]
    return len(tries) < TRIES and all(outcome == LOST for outcome in tries)


def _end(entry: dict, runs: Path, note: str = "", *, interrupted: bool = False) -> None:
    outcome, why = judge(runs / entry["run_id"] / "result.json")
    entry["outcome"] = outcome
    entry["why"] = f"{why} ({note})" if why and note else why
    if interrupted and outcome == LOST:
        entry["stopped_by_you"] = True


def _count(entry: dict, runs: Path, spending: Path) -> None:
    """Put a run that has ended in the running total as the series counts it, also when its process was stopped
    before it could."""
    recount(spending, entry["run_id"], runs / entry["run_id"] / "result.json", entry["limit_usd"])


def _say(text: str) -> None:
    # A closed terminal or pipe must not stop a series that is being paid for.
    with suppress(OSError):
        print(text, flush=True)


def run_series(name: str, root: Path, *, series: Path, setups: Path, cases: Path, runs: Path, scores: Path,
               spending: Path, dataset: str) -> int:
    """Start the experiment, or go on with it. Spends money. Returns the exit code."""
    plan = (open_series(name, root, series=series, cases=cases, runs=runs)
            or seal(name, root, series=series, setups=setups, cases=cases, runs=runs))
    runs = Path(runs).resolve()
    with _only_one(plan.folder):
        entries = read_journal(plan.folder)
        try:
            for entry in entries:
                if entry["outcome"] is None:
                    _count(entry, runs, spending)  # First, so that a total that can't be written is tried again.
                    _end(entry, runs, "noted when the series went on")
                    _write_journal(plan.folder, entries)
            stopped, code = _loop(plan, entries, runs, cases, scores, spending, dataset)
        except KeyboardInterrupt:
            stopped, code = "Stopped with Ctrl-C.", 130
        except JournalError as error:
            stopped, code = f"Stopped: {error}", 1
        _say("\n" + summary(plan, entries, runs, stopped))
        if code:
            _say("To go on, give the same command again.")
    return code


def _loop(plan: Plan, entries: list[dict], runs: Path, cases: Path, scores: Path, spending: Path,
          dataset: str) -> tuple[str, int]:
    """The runs still due. Returns why it stopped, and the exit code."""

    queue = [place for place in range(len(plan.runs)) if due(entries, place)]
    spent = _spent(entries, runs)
    _say(f"Experiment {plan.name}: {len(plan.runs)} runs planned, {len(queue)} still to make. Cap USD "
         f"{plan.cap_usd:.2f}, spent by this experiment USD {spent:.2f}.")
    _say(total_text(spending, max(0.0, min(plan.cap_usd - spent, len(queue) * MAX_COST_USD))))

    lost, unstarted = 0, []
    while queue:
        spent = _spent(entries, runs)
        if plan.cap_usd - spent < MAX_COST_USD - 1e-9:
            return (f"Stopped at the cap: USD {plan.cap_usd - spent:.2f} is left, and a run starts only while what "
                    f"is left covers its limit of USD {MAX_COST_USD}. {len(queue)} run(s) left to do."), 0
        place = queue.pop(0)
        run = plan.runs[place]
        before = [entry for entry in entries if entry["place"] == place]
        attempt = 1 + len(before)
        entry = None

        def entered(run_id: str) -> None:
            nonlocal entry
            entry = {"place": place, "case": run.case, "setup": run.setup, "repeat": run.repeat,
                     "attempt": attempt, "run_id": run_id, "limit_usd": MAX_COST_USD,
                     "started_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "outcome": None, "why": ""}
            _write_journal(plan.folder, [*entries, entry])
            entries.append(entry)

        _say(f"\n[{place + 1}/{len(plan.runs)}] {run.case}, {run.setup}, repeat {run.repeat}"
             + ("" if not before else ", made again as you stopped it" if before[-1].get("stopped_by_you")
                else ", made again as the first was lost"))
        problem, interrupted = "", False
        try:
            _start(plan, run, attempt, entered, runs, cases, scores, spending, dataset)
        except KeyboardInterrupt:
            interrupted = True
        except JournalError:
            raise
        except Exception as error:
            problem = f"{type(error).__name__}: {error}"
            _say(f"This run raised {problem}")
        if entry:
            _end(entry, runs, "stopped with Ctrl-C" if interrupted else problem[:200], interrupted=interrupted)
            _write_journal(plan.folder, entries)
            with suppress(ValueError):  # No further run starts while the total can't be written.
                _count(entry, runs, spending)
            _say(f"{entry['run_id']}: {entry['outcome']}. {entry['why']}")
        if interrupted:
            raise KeyboardInterrupt
        if not entry:  # No model was called, so it is still to be made.
            unstarted.append(f"{run.case}, {run.setup}, repeat {run.repeat}: {problem}")
            continue
        lost = lost + 1 if entry["outcome"] == LOST else 0
        if entry["outcome"] == LOST and due(entries, place):
            queue.append(place)
        if lost >= LOST_IN_A_ROW and queue:
            return (f"Paused: {lost} runs in a row were lost, so the provider or this machine may be down. Put that "
                    "right before going on: each run is made again only once."), 1
    if unstarted:
        return "Ended, but some runs couldn't be started:\n  " + "\n  ".join(unstarted), 1
    return "All runs that can be made have been made.", 0


def _start(plan: Plan, run, attempt: int, entered, runs: Path, cases: Path, scores: Path, spending: Path,
           dataset: str) -> None:
    """One run, through the same code as `run` or `part`."""
    given = dict(paid=True, max_cost=MAX_COST_USD, runs=runs, scores=scores, spending=spending, dataset=dataset,
                 experiment=f"{plan.name} {run.setup} r{run.repeat}", setup_name=run.setup,
                 setups=plan.folder / "setups", entered=entered, also=kept_evaluators(plan.methods),
                 series={"experiment": plan.name, "setup": run.setup, "repeat": run.repeat, "attempt": attempt})
    if run.source:
        run_part(str(run.source), start=plan.start, stop=plan.stop, allow=plan.allow[run.case, run.setup], **given)
    else:
        run_case(run.case, cases=cases, **given)


def summary(plan: Plan, entries: list[dict], runs: Path, stopped: str) -> str:
    """How far a series is: every run made, what is still to make, and what it has cost."""
    at = {place: [entry for entry in entries if entry["place"] == place] for place in range(len(plan.runs))}
    last = {place: there[-1]["outcome"] for place, there in at.items() if there}
    missing = [place for place, outcome in last.items() if outcome == LOST and not due(entries, place)]
    again = [place for place, outcome in last.items() if outcome == LOST and place not in missing]
    unstarted = [place for place, there in at.items() if not there]

    def named(place: int) -> str:
        run = plan.runs[place]
        return f"{run.case}, {run.setup}, repeat {run.repeat}"

    counted = {outcome: sum(entry["outcome"] == outcome for entry in entries) for outcome in (FINISHED, FAILED, LOST)}
    lines = [stopped, f"Runs: {counted[FINISHED]} finished, {counted[FAILED]} failed, {counted[LOST]} lost; of "
             f"{len(plan.runs)} planned, {len(unstarted)} not started, {len(again)} to be made again and "
             f"{len(missing)} missing."]
    for entry in entries:
        outcome = entry["outcome"] or "started, not ended"
        why = f": {entry['why']}" if entry["why"] else ""
        if entry.get("stopped_by_you"):
            why = f": stopped by you{why}"
        lines.append(f"  {outcome:<8}  {entry['run_id']}  {named(entry['place'])}{why}")
    lines += [f"  to be made again: {named(place)}" for place in again]
    lines += [f"  not started: {named(place)}" for place in unstarted]
    lines += [f"  MISSING, lost twice: {named(place)}" for place in missing]
    spent = _spent(entries, Path(runs).resolve())
    left = plan.cap_usd - spent
    lines.append(f"Spent by this experiment: USD {spent:.2f} of its cap of USD {plan.cap_usd:.2f}, "
                 + (f"USD {left:.2f} left." if left >= 0 else f"USD {-left:.2f} over it."))
    days: dict = {}
    for entry in entries:
        if entry["outcome"] in (FINISHED, FAILED):
            run = plan.runs[entry["place"]]
            day = datetime.fromisoformat(entry["started_at_utc"]).astimezone().date()
            days.setdefault((run.case, run.repeat), set()).add(day)
    lines += [f"DIFFERENT DAYS: the runs of {case}, repeat {repeat}, were made on "
              f"{', '.join(map(str, sorted(found)))}. The Analyst can use today's date, so compare them with care."
              for (case, repeat), found in days.items() if len(found) > 1]
    return "\n".join(lines)
