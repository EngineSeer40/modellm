"""The app that stops itself: stop rules on a fake clock, and the daily count against a stand-in SSM."""

import json
import threading
import time
from concurrent.futures import Future
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest

from src.config import ReleaseSettings
from src.execution import COUNT_UNAVAILABLE, RunManager
from src.on_demand import StopTimer

UPLOADS = [("accounts.csv", b"id\n1\n"), ("events.csv", b"id\n1\n")]
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")


class App:
    """The timer's view of the process, on a clock the test moves."""

    def __init__(self, **settings):
        self.now = 1000.0
        self.connected = False
        self.active = None
        self.accepting = None
        self.closed = False
        self.timer = StopTimer(replace(ReleaseSettings(), **settings), connected=lambda: self.connected,
                               manager=lambda: self, clock=lambda: self.now)

    def close_if_idle(self):
        self.closed = not self.active
        return self.closed

    def stops_after(self, limit=20000):
        """Seconds from now until the timer stops, looking every second."""
        start = self.now
        while self.now - start <= limit:
            if self.timer.check():
                return self.now - start
            self.now += 1
        return None

    def stays(self, seconds):
        for _ in range(seconds):
            assert self.timer.check() is None, self.now - 1000
            self.now += 1


def test_stops_when_nobody_ever_connects():
    app = App()
    assert app.stops_after() == 900
    assert app.closed


@pytest.mark.parametrize("busy", ["connected", "active"])
def test_idle_is_counted_from_the_last_disconnection_or_run_end(busy):
    app = App()
    setattr(app, busy, True)
    app.stays(2000)
    setattr(app, busy, False if busy == "connected" else None)
    assert app.stops_after() == pytest.approx(900, abs=1)


def test_lifetime_stops_even_with_a_browser_connected():
    app = App()
    app.connected = True
    assert app.stops_after() == 3600


@pytest.mark.parametrize("connected", [True, False])
def test_a_run_crossing_the_lifetime_finishes_then_gets_the_grace(connected):
    app = App()
    app.connected = True
    app.stays(3000)
    app.active = object()
    app.stays(1000)  # past the lifetime
    assert not app.accepting() and not app.closed
    app.active, app.connected = None, connected
    assert app.stops_after() == 900


@pytest.mark.parametrize("ended, closes", [(1000, 3600), (2699, 3600), (3599, 4499), (3600, 4500), (3601, 4501)])
def test_every_run_leaves_the_grace_period_after_it_ends(ended, closes):
    app = App()
    app.connected = True
    app.active = object()
    app.stays(ended)
    app.active = None
    app.stays(1)
    assert app.accepting() is (ended + 1 < 3600)
    assert app.minutes_left() == -(-(closes - ended - 1) // 60)
    assert app.stops_after() == closes - ended - 1
    assert app.minutes_left() == 1  # never "0 minutes"


def test_the_time_left_counts_a_run_not_yet_seen_to_end():
    app = App()
    app.active = object()
    app.stays(3590)
    assert app.minutes_left() == 15
    app.active = None  # the page can know this before the timer has looked again
    assert app.minutes_left() == 15


def test_idle_can_end_the_grace_early():
    app = App(late_run_grace_seconds=900, idle_stop_seconds=60)
    app.active = object()
    app.stays(4000)
    app.active = None
    assert app.stops_after() == 60


def broken(*args):
    raise AttributeError("moved")


def test_unknown_connection_state_is_in_use_until_the_lifetime(caplog):
    app = App()
    app.timer.connected = broken
    assert app.stops_after() == 3600
    assert caplog.text.count("Cannot tell whether a browser is connected") == 1


def test_unknown_run_state_allows_one_run_time_limit_more(caplog):
    app = App(run_seconds=1800)
    app.timer.manager = broken
    assert app.stops_after() == 3600 + 1800
    assert "Cannot tell whether a run is going" in caplog.text


def test_a_failing_check_still_stops():
    app = App(run_seconds=100)
    app.timer.check = broken

    def sleep(seconds):
        app.now += seconds

    assert app.timer.wait(sleep=sleep).startswith("time limit")
    assert app.now == 1000 + 3600 + 100


def test_a_run_accepted_just_before_the_stop_is_not_cut_off():
    app = App()
    app.close_if_idle = lambda: False
    app.stays(1000)


class SSM:
    def __init__(self, value="{}"):
        self.value, self.fail = value, None

    def get_parameter(self, Name):
        if self.fail == "get":
            raise RuntimeError("AccessDenied arn:aws:ssm:secret-detail")
        return {"Parameter": {"Value": self.value}}

    def put_parameter(self, Name, Value, Type, Overwrite):
        if self.fail == "put":
            raise RuntimeError("Throttled secret-detail")
        self.value = Value


@pytest.fixture
def counted(tmp_path, monkeypatch):
    """Managers sharing a stand-in SSM parameter; runs finish at once and no worker starts."""
    ssm = SSM()
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: ssm)
    monkeypatch.setattr(RunManager, "_execute_worker", lambda self, workspace: {"status": "complete"})
    managers = []

    def manager(name="a", **kwargs):
        settings = replace(ReleaseSettings(), runs_root=str(tmp_path / name / "runs"),
                           daily_count_parameter="stack-DailyCount", **kwargs)
        managers.append(RunManager(settings))
        return managers[-1]

    yield ssm, manager
    for item in managers:
        item.shutdown()


def submit(manager):
    job = manager.submit(UPLOADS, "request", "owner")
    job["future"].result(timeout=10)
    manager.supervisor.join()
    return job


def test_the_daily_count_is_shared_through_ssm(counted):
    ssm, manager = counted
    first, second = manager("a", daily_runs=2), manager("b", daily_runs=2)
    job = submit(first)
    submit(second)
    assert json.loads(ssm.value) == {"day": TODAY, "count": 2}
    with pytest.raises(ValueError, match="Daily live runs"):
        submit(first)
    assert not first.admission_path.exists()
    # Run records are readable by visitors and must not name deployment resources.
    assert "DailyCount" not in (job["workspace"].run_dir / "request.json").read_text()
    ssm.value = json.dumps({"day": "2000-01-01", "count": 2})
    submit(first)
    assert json.loads(ssm.value) == {"day": TODAY, "count": 1}


@pytest.mark.parametrize("fault", ["get", "put", "not json", "[]", '{"day": "%s", "count": "2"}' % TODAY])
def test_a_run_is_refused_when_the_count_cannot_be_kept(counted, caplog, fault):
    ssm, manager = counted
    item = manager(daily_runs=5)
    if fault in {"get", "put"}:
        ssm.fail = fault
    else:
        ssm.value = fault
    with pytest.raises(ValueError) as refusal:
        item.submit(UPLOADS, "request", "owner")
    assert str(refusal.value) == COUNT_UNAVAILABLE
    assert item.active is None and item.supervisor is None
    assert not list(Path(item.root).rglob("accounts.csv"))
    assert "Could not" in caplog.text
    ssm.fail, ssm.value = None, "{}"
    submit(item)


def test_no_new_runs_after_the_lifetime_or_once_closed(counted):
    _, manager = counted
    item = manager()
    now = [0.0]
    timer = StopTimer(item.settings, connected=lambda: True, manager=lambda: item, clock=lambda: now[0])
    assert timer.check() is None
    submit(item)
    now[0] = 3600
    with pytest.raises(ValueError, match="time limit"):
        item.submit(UPLOADS, "request", "owner")
    item.accepting = None
    item.active = object()
    assert not item.close_if_idle() and not item.closed.is_set()
    item.active = None
    assert item.close_if_idle()
    with pytest.raises(ValueError, match="disabled"):
        item.submit(UPLOADS, "request", "owner")


def test_the_timer_and_the_page_share_one_run_manager(tmp_path, monkeypatch):
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    from src.on_demand import run_manager

    monkeypatch.setenv("MODELLM_RUNS_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("MODELLM_LIVE_ENABLED", "true")
    built, real = [], RunManager.__init__
    monkeypatch.setattr(RunManager, "__init__", lambda self, settings: (built.append(self), real(self, settings))[1])
    run_manager.clear()
    try:
        thread = threading.Thread(target=run_manager)  # as the timer asks, outside any browser session
        thread.start()
        thread.join()
        app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run(timeout=15)
        assert not app.exception and app.get("file_uploader")
        assert built == [run_manager()]
        # What a browser's clear_cache message does.
        st.cache_resource.clear()
        st.cache_data.clear()
        assert built == [run_manager()]
    finally:
        run_manager().shutdown()
        run_manager.clear()


def test_one_run_manager_is_built_when_asked_at_the_same_moment(monkeypatch):
    from src.on_demand import run_manager

    def slow(self, settings):
        time.sleep(0.05)

    monkeypatch.setattr(RunManager, "__init__", slow)
    run_manager.clear()
    try:
        asked, together = [], threading.Barrier(4)

        def ask():
            together.wait()
            asked.append(run_manager())

        threads = [threading.Thread(target=ask) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(asked) == 4 and len(set(map(id, asked))) == 1
    finally:
        run_manager.clear()
