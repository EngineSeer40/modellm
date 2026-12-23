"""Start command of the on-demand deployment: Streamlit, plus a timer that ends this process when it is not needed.

The timer starts with the process: the app's own code runs only once a browser connects, so a timer started there
would never run for a visitor who left before then. `streamlit run app.py` never stops itself."""

import logging
import math
import os
import signal
import sys
import threading
import time
from pathlib import Path

from .config import ReleaseSettings
from .ui.app import run_manager

logger = logging.getLogger(__name__)

APP = Path(__file__).resolve().parents[1] / "app.py"
POLL_SECONDS = 1
STOP_WAIT_SECONDS = 20
# Bounds a run of unknown state when runs have no time limit of their own.
DEFAULT_RUN_SECONDS = 1800


def browser_connected() -> bool:
    """Whether any browser is connected. Raises when Streamlit does not say."""
    from streamlit.runtime import Runtime, RuntimeState

    # The runtime is created before the server accepts its first connection.
    if not Runtime.exists():
        return False
    state = Runtime.instance().state
    if not isinstance(state, RuntimeState):
        raise TypeError(f"Unknown Streamlit runtime state: {state!r}")
    return state == RuntimeState.ONE_OR_MORE_SESSIONS_CONNECTED


class StopTimer:
    """Decides when to stop:
    - nobody connected and no run going for the idle time;
    - else at closing time: the lifetime, or the grace period after the last run ended if that is later;
    - never while a run is going.
    What cannot be told counts as in use, but never keeps the app past its lifetime (for an unknown run state,
    the lifetime plus the run time limit)."""

    def __init__(self, settings: ReleaseSettings, connected=browser_connected, manager=run_manager,
                 clock=time.monotonic):
        self.settings, self.connected, self.manager, self.clock = settings, connected, manager, clock
        self.quiet_since = clock()
        self.deadline = self.quiet_since + settings.max_lifetime_seconds
        self.hard_deadline = self.deadline + (settings.run_seconds or DEFAULT_RUN_SECONDS)
        self.run_going = False
        self.run_ended = None
        self.failed = set()

    def _ask(self, what: str, question):
        """The answer, or None when it cannot be had. Each kind of failure is logged once."""
        try:
            return question()
        except Exception:
            if what not in self.failed:
                self.failed.add(what)
                logger.exception("Cannot tell %s; treating the app as in use", what)
            return None

    def closes_at(self) -> float:
        """When a browser left open loses the app. A run not yet seen to have ended counts as ending now."""
        ended = self.clock() if self.run_going else self.run_ended
        if ended is None:
            return self.deadline
        return max(self.deadline, ended + self.settings.late_run_grace_seconds)

    def minutes_left(self) -> int:
        """Whole minutes to closing time, rounded up and never 0."""
        return max(1, math.ceil((self.closes_at() - self.clock()) / 60))

    def _run_state(self) -> tuple:
        manager = self.manager()
        # The manager refuses new runs from the lifetime on, whether or not this timer has looked again.
        manager.accepting = lambda: self.clock() < self.deadline
        manager.minutes_left = self.minutes_left
        return manager, manager.active is not None

    def check(self) -> str | None:
        """The reason to stop now, or None to carry on."""
        now = self.clock()
        manager, running = self._ask("whether a run is going", self._run_state) or (None, None)
        connected = self._ask("whether a browser is connected", self.connected)
        if running:
            self.run_going = True
        elif running is False and self.run_going:
            # The end is recorded first: the page reads both from another thread.
            self.run_ended, self.quiet_since = now, now
            self.run_going = False
        if running is not False or connected is not False:
            self.quiet_since = now
        reason = None
        if now - self.quiet_since >= self.settings.idle_stop_seconds:
            reason = "nobody connected and no run going"
        elif running is None:
            if now >= self.hard_deadline:
                reason = "time limit reached, run state unknown"
        elif not running and now >= self.closes_at():
            reason = "time limit reached"
        # A run may have been accepted since it was asked about.
        if reason and running is False and not manager.close_if_idle():
            return None
        return reason

    def wait(self, sleep=time.sleep) -> str:
        while True:
            try:
                reason = self.check()
            except Exception:
                logger.exception("Stop check failed")
                reason = "time limit reached, stop check failing" if self.clock() >= self.hard_deadline else None
            if reason:
                return reason
            sleep(POLL_SECONDS)


def stop_process():
    """Stop as the platform would, so Streamlit closes and exit handlers run; end firmly if that hangs."""
    os.kill(os.getpid(), signal.SIGTERM)
    # This is a daemon thread: a normal exit ends it here.
    time.sleep(STOP_WAIT_SECONDS)
    logger.error("Still running %s seconds after SIGTERM; forcing the exit", STOP_WAIT_SECONDS)
    try:
        # os._exit skips exit handlers, so end any run first.
        closer = threading.Thread(target=lambda: run_manager().shutdown(), daemon=True)
        closer.start()
        closer.join(10)
    finally:
        sys.stderr.flush()
        os._exit(1)


def main():
    from streamlit.web.cli import main as streamlit

    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logger.setLevel(logging.INFO)
    timer = StopTimer(ReleaseSettings.from_env())

    def watch():
        logger.info("Stopping: %s", timer.wait())
        stop_process()

    threading.Thread(target=watch, name="stop-timer", daemon=True).start()
    # The command line, so that STREAMLIT_* variables and .streamlit/config.toml apply.
    streamlit(["run", str(APP)], prog_name="streamlit")


if __name__ == "__main__":
    main()
