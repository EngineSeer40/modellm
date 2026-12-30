"""The running total of what paid runs have cost, against the owner's guide of USD 10.

The file holds one entry for each paid run, by its run ID. A run is entered at its cost limit before it starts,
and corrected from its record when it ends, so one whose process was killed still counts, at its limit. The guide
is not a limit: it never refuses or cuts short a run.
"""

import fcntl
import json
import math
from contextlib import contextmanager, suppress
from pathlib import Path

from src.usage import summarize_usage
from src.workspace import RunWorkspace, atomic_json

SPENDING = Path(__file__).parent / "spending.json"
# Spent before this file was kept (docs/evaluation-framework.md): step 1 cost USD 0.72 and step 2 USD 0.22
# (28 December 2026), and one run to try E2b with real agents cost USD 0.19 (29 December 2026). The owner's to edit.
STARTING_USD = 1.13
GUIDE_USD = 10.0


def total_text(path: Path, step_usd: float) -> str:
    """The total and what is left of the guide, with a warning if a step of this size could pass it. Reads only."""
    runs = _read(path)
    total = STARTING_USD + sum(run["usd"] for run in runs.values())
    left = GUIDE_USD - total
    against = f"USD {left:.2f} left" if left >= 0 else f"USD {-left:.2f} over it"
    text = (f"Spent so far: USD {total:.2f} of the USD {GUIDE_USD:.2f} guide, {against} (USD {STARTING_USD:.2f} "
            f"from before {path.name} was kept, and {len(runs)} paid run{'' if len(runs) == 1 else 's'} in it)")
    if total + step_usd > GUIDE_USD + 1e-9:
        text += (f"\nWARNING: this could take the total past the USD {GUIDE_USD:.2f} guide: USD {total:.2f} spent "
                 f"and up to USD {step_usd:.2f} more is USD {total + step_usd:.2f}. It is a guide and not a limit, "
                 "so nothing is refused.")
    return text


def check_writable(path: Path) -> None:
    """Before a paid step makes anything: the file can be read and written."""
    with _changing(path):
        pass


@contextmanager
def counted(path: Path, workspace: RunWorkspace, limit_usd: float):
    """Around the one start of a paid run: enter it at its limit, and correct that from its record afterwards."""
    with _changing(path) as runs:
        runs.setdefault(workspace.run_id, {"usd": limit_usd, "counted_as": "its limit, as it hasn't ended"})
    try:
        yield
    finally:
        usd, how = run_cost(workspace.result_path, limit_usd)
        try:
            with _changing(path) as runs:
                runs[workspace.run_id] = {"usd": usd, "counted_as": how}
        except ValueError as error:  # The run has been paid for, so it is still scored and shown.
            with suppress(OSError):
                print(f"\n{error}\nRun {workspace.run_id} should count as USD {usd:.4f} ({how}).", flush=True)


def recount(path: Path, run_id: str, record_path: Path, limit_usd: float) -> None:
    """Enter a run, once, as its record now shows it."""
    usd, how = run_cost(record_path, limit_usd)
    with _changing(path) as runs:
        runs[run_id] = {"usd": usd, "counted_as": how}


def run_cost(record_path: Path, limit_usd: float) -> tuple[float, str]:
    """What a run counts as, and why. Its limit, unless its record shows the whole cost or that no model was
    called."""
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        usage = record.get("usage") or summarize_usage(record.get("events") or [])
        budget = record.get("runtime_budget") or {}
        priced = sum(agent["estimated_cost_usd"] or 0 for agent in usage["agents"])
        known = max(priced, budget.get("reported_estimated_cost_usd") or 0)
        total = usage["total"]
        ended = record.get("status") in ("complete", "failed") and "usage" in record
        if ended and not budget.get("usage_unknown"):
            if total["usage_status"] == "reported" and total["estimated_cost_usd"] is not None:
                return known, "its reported cost"
            if budget.get("internal_model_calls") == 0 and total["model_calls"] == 0:
                return 0.0, "nothing, as no model was called"
    except Exception:  # No record, or one that can't be read, proves nothing.
        return limit_usd, "its limit, as it left no record that can be read"
    return max(limit_usd, known), "its limit or what is known if higher, as the whole cost isn't known"


@contextmanager
def _changing(path: Path):
    """The entries, to change in place. They are written back whole, and no other process changes them meanwhile."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_name(f"{path.name}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            runs = _read(path)
            yield runs
            atomic_json(path, {"runs": runs})
    except OSError as error:
        raise ValueError(f"The running total in {path} can't be written, and no paid run starts until it can. "
                         f"{type(error).__name__}: {error}") from error


def _read(path: Path) -> dict:
    """The entries. None only when there is no file yet: a file that can't be read is never started again."""
    try:
        runs = json.loads(path.read_text(encoding="utf-8"))["runs"]
        if not all(math.isfinite(run["usd"]) and run["usd"] >= 0 for run in runs.values()):
            raise ValueError("an amount isn't a number of dollars")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise ValueError(f"The running total in {path} can't be read, and no paid run starts until it is put "
                         f"right. Don't delete it, or what it records is lost. {type(error).__name__}: "
                         f"{error}") from error
    return runs
