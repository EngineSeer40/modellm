import json
import sys
from pathlib import Path

from streamlit.testing.v1 import AppTest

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


def _log(app):
    """Agent log panels only: lines start with HH:MM:SS, unlike the chronological stream."""
    return [code.value for code in app.code if code.value.startswith("10:00:")]


def test_header_shows_question_numbers_and_four_agent_boxes(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    assert any(m.value == "#### Which stores perform best?" for m in app.markdown)
    assert {m.label for m in app.metric} >= {"Source files", "Model tables", "Run time"}
    boxes = [m.value for m in app.markdown if "-badge[Agent " in m.value]
    assert [name in box for name, box in zip(NAMES, boxes)] == [True] * 4
    assert not any(b.label.startswith("Conceptual") for b in app.button)  # stage buttons are gone
    assert not _log(app)


def test_agent_button_opens_its_log_and_switching_replaces_it(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    app.button(key="agent_log_0").click().run(timeout=20)
    assert not app.exception
    logs = _log(app)
    assert len(logs) == 1 and "Loaded 2 source files" in logs[0] and "Built 3" not in logs[0]
    app.button(key="agent_log_1").click().run(timeout=20)
    logs = _log(app)
    assert len(logs) == 1 and "Built 3 model tables" in logs[0] and "Loaded 2" not in logs[0]
    app.button(key="agent_log_1").click().run(timeout=20)
    assert not _log(app)
