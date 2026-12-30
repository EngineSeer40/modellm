"""Single-process admission and supervised workers, shared by local dev and ECS."""

import atexit
import json
import logging
import os
import signal
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from .config import ReleaseSettings, check_limit
from .run import RunJob, RunRecord, RunState
from .storage import artifact_bytes, cleanup_run_workspaces
from .usage import estimate_usage_cost, summarize_usage
from .workspace import RunWorkspace, atomic_json, validate_submission

logger = logging.getLogger(__name__)

COUNT_UNAVAILABLE = "Live runs are unavailable: today's run count could not be checked. Please try again later."


class RunBudgetExceededError(RuntimeError):
    """Further model calls are prohibited by the shared run budget."""


class RunBudget:
    """One budget across stages, repairs and SDK model cycles; no prompt editing."""
    def __init__(self, settings):
        self.settings = settings
        self.started = time.monotonic()
        self.calls = 0
        self.cost = 0.0
        self.usage_unknown = False
        self.stopped = None

    def stop(self, reason: str):
        """No later call may start; each fails with this reason."""
        self.stopped = reason

    def remaining_seconds(self):
        limit = self.settings.run_seconds
        remaining = limit - (time.monotonic() - self.started) if limit else None
        if remaining is not None and remaining <= 0:
            raise RunBudgetExceededError("Workflow deadline exceeded")
        return remaining

    def before_model(self, *, allow_unknown_usage=False):
        if self.stopped:
            raise RunBudgetExceededError(self.stopped)
        self.remaining_seconds()
        try:
            check_limit(self.calls + 1, self.settings.max_model_calls, "Internal model calls")
        except ValueError as exc:
            raise RunBudgetExceededError(str(exc)) from exc
        if self.settings.max_cost_usd is not None:
            # Plotting can continue with partial accounting; known spend still applies.
            if self.usage_unknown and not allow_unknown_usage:
                raise RunBudgetExceededError("Cannot continue: provider usage or pricing unavailable")
            if self.cost >= self.settings.max_cost_usd:
                raise RunBudgetExceededError("Reported model cost budget exhausted")
        self.calls += 1

    def record_response(self, message, model, region):
        usage = message.get("metadata", {}).get("usage", {})
        cost = estimate_usage_cost(model, region, usage)
        if cost is None:
            self.usage_unknown = True
            return
        self.cost += cost

    def hooks(self, model, region, *, allow_unknown_usage=False):
        from botocore.exceptions import ClientError, EventStreamError
        from strands.hooks.events import BeforeModelCallEvent, AfterModelCallEvent
        from strands.types.exceptions import ModelThrottledException
        budget = self

        class BudgetHooks:
            def register_hooks(self, registry, **kwargs):
                registry.add_callback(BeforeModelCallEvent, self.before)
                registry.add_callback(AfterModelCallEvent, self.after)

            pending = False

            def before(self, event):
                budget.before_model(allow_unknown_usage=allow_unknown_usage)
                self.pending = True

            def after(self, event):
                if event.stop_response:
                    budget.record_response(event.stop_response.message, model, region)
                elif event.exception and self.pending:
                    refused = False
                    if isinstance(event.exception, ModelThrottledException):
                        cause = event.exception.__cause__
                        # A stream cut off part-way (EventStreamError) may already have been billed.
                        refused = isinstance(cause, ClientError) and not isinstance(cause, EventStreamError)
                        logger.warning("Model call throttled; refused before it started: %s",
                                       "yes" if refused else "not confirmed")
                    if not refused:
                        # A transport failure may already have incurred unreported usage.
                        budget.usage_unknown = True
                self.pending = False
        return BudgetHooks()


_budget = ContextVar("run_budget", default=None)


def current_budget():
    return _budget.get()


@contextmanager
def use_budget(settings):
    budget = RunBudget(settings)
    token = _budget.set(budget)
    try:
        yield budget
    finally:
        _budget.reset(token)


def terminate_group(process, grace=2):
    """Wait for termination before releasing admission; dbt shares this group."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    # The group can outlive its leader, including after a successful worker exit.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


class RunManager:
    def __init__(self, settings: ReleaseSettings):
        self.settings = settings
        self.root = Path(settings.runs_root).resolve()
        self.lock = threading.Lock()
        self.active = None
        self.process = None
        self.closed = threading.Event()
        self.supervisor = None
        self.last_submission = {}
        # Set by an app that stops itself: says whether there is still time to start a run.
        self.accepting = None
        # Also set by such an app: the whole minutes until it closes, for the page.
        self.minutes_left = None
        self.ssm = None
        self.admission_path = self.root.parent / "runtime" / "admission.json"
        self.admission_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._cleanup()
        self.maintenance = threading.Thread(target=self._maintain, daemon=True)
        self.maintenance.start()
        atexit.register(self.shutdown)

    def _cleanup(self):
        return cleanup_run_workspaces(self.root, active={self.active.run_id} if self.active else set(), settings=self.settings)

    def _maintain(self):
        while not self.closed.wait(3600):
            with self.lock:
                self._cleanup()

    def _read_count(self) -> dict:
        name = self.settings.daily_count_parameter
        if not name:
            try:
                return json.loads(self.admission_path.read_text())
            except FileNotFoundError:
                return {}
        try:
            if self.ssm is None:
                import boto3
                from botocore.config import Config

                # Short timeouts: the admission lock is held while these calls run.
                self.ssm = boto3.client("ssm", region_name=self.settings.region, config=Config(
                    connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2}))
            admission = json.loads(self.ssm.get_parameter(Name=name)["Parameter"]["Value"])
            count = admission.get("count", 0)
            if type(count) is not int or count < 0:
                raise ValueError(f"Invalid run count: {count!r}")
            return admission
        except Exception:
            logger.exception("Could not read the daily run count from %s", name)
            raise ValueError(COUNT_UNAVAILABLE) from None

    def _write_count(self, admission: dict):
        name = self.settings.daily_count_parameter
        if not name:
            atomic_json(self.admission_path, admission)
            return
        try:
            self.ssm.put_parameter(Name=name, Value=json.dumps(admission), Type="String", Overwrite=True)
        except Exception:
            logger.exception("Could not write the daily run count to %s", name)
            raise ValueError(COUNT_UNAVAILABLE) from None

    def close_if_idle(self) -> bool:
        """Refuse all further runs, unless one is going. True when it is safe to stop the process."""
        # A submission that never releases the lock must not keep the process alive.
        locked = self.lock.acquire(timeout=30)
        try:
            if self.active:
                return False
            self.closed.set()
            return True
        finally:
            if locked:
                self.lock.release()

    def submit(self, uploads: list[tuple[str, bytes]], request: str, owner: str) -> RunJob:
        validate_submission(uploads, request, self.settings)
        with self.lock:
            if self.accepting and not self.accepting():
                raise ValueError("The live app has reached its time limit and takes no new runs. "
                                 "Please try again later.")
            if self.closed.is_set() or not self.settings.live_enabled:
                raise ValueError("Live runs are currently disabled")
            if self.active:
                raise ValueError("Another analysis is running. Please try again when it finishes.")
            now = time.time()
            cooldown = self.settings.cooldown_seconds
            if cooldown and now - self.last_submission.get(owner, 0) < cooldown:
                raise ValueError("Please wait before submitting another analysis")
            cleanup = self._cleanup()
            check_limit(cleanup["retained_bytes"] + sum(len(content) for _, content in uploads),
                        self.settings.workspace_bytes, "Workspace storage")
            # Check capacity for the remaining application allowance before accepting work.
            if shutil.disk_usage(self.root).free < self.settings.workspace_bytes - cleanup["retained_bytes"]:
                raise ValueError("Insufficient free disk space for the workspace allowance")
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            admission = self._read_count()
            count = admission.get("count", 0) if admission.get("day") == day else 0
            check_limit(count + 1, self.settings.daily_runs, "Daily live runs")
            workspace = RunWorkspace.create(self.root, owner)
            try:
                paths = workspace.persist(uploads, self.settings)
                atomic_json(workspace.run_dir / "request.json", {
                    "paths": [str(path) for path in paths], "request": request,
                    "settings": self.settings.snapshot(),
                })
                atomic_json(workspace.result_path, {"status": "running", "run_id": workspace.run_id,
                            "run_dir": str(workspace.run_dir), "request": request, "events": []})
                self.active = workspace
                # Persist admission before dispatch: a crash may consume a slot, never grant free runs.
                self._write_count({"day": day, "count": count + 1})
                self.last_submission = {key: value for key, value in self.last_submission.items()
                                        if cooldown and now - value < cooldown}
                self.last_submission[owner] = now
                future: Future[RunState] = Future()
                future.set_running_or_notify_cancel()
                def supervise():
                    try:
                        future.set_result(self._supervise(workspace))
                    except BaseException as exc:
                        future.set_exception(exc)
                self.supervisor = threading.Thread(target=supervise, name="workflow-supervisor", daemon=True)
                self.supervisor.start()
                return {"workspace": workspace, "future": future, "current": {"status": "running", "events": []}}
            except Exception:
                self.active = None
                workspace.remove_inputs()
                raise

    def _supervise(self, workspace: RunWorkspace) -> RunState:
        try:
            return self._execute_worker(workspace)
        finally:
            # Admission must recover even when terminal-record I/O or cleanup fails.
            with self.lock:
                self.active = self.process = None
                self._cleanup()

    def _execute_worker(self, workspace: RunWorkspace) -> RunState:
        reason = None
        process = None
        try:
            env = {key: value for key, value in os.environ.items() if key != "MODELLM_LIVE_ACCESS_CODE"}
            process = subprocess.Popen([sys.executable, "-m", "src.worker", "--run-dir", str(workspace.run_dir)],
                                       env=env, cwd=Path(__file__).resolve().parents[1], start_new_session=True,
                                       stdout=subprocess.DEVNULL, stderr=None)
            with self.lock:
                self.process = process
            deadline = time.monotonic() + self.settings.run_seconds if self.settings.run_seconds else None
            next_storage_check = time.monotonic()
            while process.poll() is None:
                if self.closed.wait(.2):
                    reason = "Service shutting down"
                    break
                if time.monotonic() >= next_storage_check:
                    size = artifact_bytes(self.root)
                    if size > self.settings.workspace_bytes:
                        reason = "Workspace storage limit exceeded"
                        break
                    next_storage_check = time.monotonic() + 5
                if deadline and time.monotonic() >= deadline:
                    reason = "Workflow deadline exceeded"
                    break
            if reason or process.returncode != 0:
                reason = reason or f"Worker exited unexpectedly ({process.returncode})"
        except Exception as exc:
            reason = f"Worker supervision failed: {type(exc).__name__}"
        finally:
            if process:
                terminate_group(process)
            workspace.remove_inputs()
        try:
            state = json.loads(workspace.result_path.read_text())
        except (OSError, ValueError):
            state = {"run_id": workspace.run_id, "run_dir": str(workspace.run_dir), "events": []}
        if reason or state.get("status") not in {"complete", "failed"}:
            record = RunRecord(workspace, state)
            state["failure_category"] = "worker"
            record.fail(reason or "Worker produced no terminal result")
            state["usage"] = summarize_usage(state["events"])
            if state["usage"]["total"]["usage_status"] == "reported":
                state["usage"]["total"]["usage_status"] = "partial"
            record.save()
        return state

    def shutdown(self):
        self.closed.set()
        if self.supervisor and self.supervisor is not threading.current_thread():
            self.supervisor.join()
