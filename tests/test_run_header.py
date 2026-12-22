import json
import re
import sys
from pathlib import Path

from streamlit.testing.v1 import AppTest

from tests.test_run_page import page_html

NAMES = ["Modeller", "dbt engineer", "Analyst", "Plotter"]


def _event(stage, kind, message, second):
    return {"stage": stage, "kind": kind, "message": message, "time": f"2026-11-10T10:00:{second:02d}+00:00"}


def _saved_run(tmp_path):
    snapshot = tmp_path / "saved_run"
    snapshot.mkdir()
    events = [
        _event("loading data", "start", "Loading the files", 0),
        _event("loading data", "done", "Loaded 2 source files", 5),
        _event("generating dbt models", "start", "Writing dbt models", 10),
        _event("generating dbt models", "done", "Built 3 model tables", 20),
        _event("analytical interpretation", "start", "Planning the analysis", 25),
        _event("visualisation generation", "done", "Drew 1 chart", 30),
    ]
    state = {
        "status": "complete", "run_id": "saved_run", "events": events,
        "request": "Which stores perform best?\nUse the 2024 data.",
        "raw_names": ["stores", "sales"], "model_names": ["dim_store"], "charts": [],
        "release_settings": {"model_id": "au.anthropic.claude-sonnet-4-6-v1:0"},
    }
    (snapshot / "result.json").write_text(json.dumps(state))
    return snapshot


def _app(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app.py", "--saved-run", str(_saved_run(tmp_path))])
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run(timeout=20)
    assert not app.exception
    return app


def _agent_log(app, number):
    """One agent's log in the page's Inspect section."""
    found = re.search(rf'data-key="log-{number}".*?<pre class="code[^"]*" tabindex="0">(.*?)</pre>', page_html(app), re.S)
    return found[1]


def _cards(app):
    """State class and name of each agent card, in page order."""
    html = page_html(app)
    states = [s or "done" for s in re.findall(r'<article class="node ai(?: (\w+))?"', html)]
    names = re.findall(r'Agent \d[^<]*</span> <strong>([^<]+)</strong>', html)
    return list(zip(states, names))


def test_header_shows_question_numbers_and_four_agent_cards(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    assert "<h2>Which stores perform best?</h2>" in page_html(app)
    assert {m.label for m in app.metric} >= {"Source files", "Model tables", "Run time"}
    assert [name for _, name in _cards(app)] == NAMES
    assert 'data-follow="4"' in page_html(app)  # no log is on screen until the visitor opens Inspect
    assert not app.button or not any(b.label.startswith("Conceptual") for b in app.button)


def test_each_agent_has_its_own_log(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    first, second = _agent_log(app, 1), _agent_log(app, 2)
    assert "Loaded 2 source files" in first and "Built 3" not in first
    assert "Built 3 model tables" in second and "Loaded 2" not in second


def _live_app(tmp_path, monkeypatch, *, settings):
    """A synthetic job mid-run (Analyst not started): no model call, no manager."""
    from types import SimpleNamespace

    import src.ui.app as ui

    current = {"status": "running", "request": "Which stores perform best?", "events": [
        _event("loading data", "start", "Loading the files", 0),
        _event("conceptual modelling", "done", "Plan accepted", 10),
        _event("generating dbt models", "start", "Writing dbt models", 12),
        _event("dbt compile/build/test", "start", "Building", 30),
    ]}
    result = tmp_path / "result.json"
    result.write_text(json.dumps(current))
    monkeypatch.setattr(ui, "run_manager", lambda: SimpleNamespace(settings=settings))
    monkeypatch.setattr(sys, "argv", ["app.py"])
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py")
    app.session_state["_run_job"] = {"workspace": SimpleNamespace(result_path=result),
                                     "future": SimpleNamespace(done=lambda: False), "current": current}
    return app.run(timeout=20)


def test_live_run_marks_waiting_and_working_cards_and_takes_models_from_manager(tmp_path, monkeypatch):
    from src.config import ReleaseSettings

    app = _live_app(tmp_path, monkeypatch, settings=ReleaseSettings())
    assert not app.exception
    assert _cards(app) == list(zip(["done", "working", "waiting", "waiting"], NAMES))
    html = page_html(app)
    assert "Sonnet 4.6 · 10 s" in html  # the live record has no release_settings: names come from the manager
    assert "Haiku 4.5 · Waiting" in html and not re.search(r"Haiku 4.5 · \d+ s", html)
    assert re.search(r'Sonnet 4.6 · <span class="secs" data-since="[^"]+">18</span> s · <b class="state">Working</b>', html)
    assert not app.metric  # headline numbers wait for a finished run
