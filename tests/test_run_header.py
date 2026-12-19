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


def _box_ids(app):
    """Keys of the agent boxes, in page order (each box is a keyed container)."""
    found = []

    def walk(block):
        for child in block.children.values():
            if str(getattr(child, "key", None) or "").startswith("agent_box_"):
                found.append(child.key)
            if hasattr(child, "children"):
                walk(child)
    walk(app.main)
    return found


def test_live_run_marks_waiting_and_running_boxes_and_takes_models_from_manager(tmp_path, monkeypatch):
    from src.config import ReleaseSettings

    app = _live_app(tmp_path, monkeypatch, settings=ReleaseSettings())
    assert not app.exception
    assert _box_ids(app) == ["agent_box_complete_0", "agent_box_running_1",
                             "agent_box_pending_2", "agent_box_pending_3"]
    details = [c.value for c in app.caption]
    assert "Sonnet 4.6 · 10 s" in details  # the live record has no release_settings: names come from the manager
    assert "Haiku 4.5" in details and not any("0 s" in d and "Haiku" in d for d in details)  # waiting: no "0 s"
    assert any("Working" in h.proto.body and "Sonnet 4.6 · 18 s" in h.proto.body for h in app.get("html"))
    assert not app.metric  # headline numbers wait for a finished run
