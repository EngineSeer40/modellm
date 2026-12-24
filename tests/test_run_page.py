"""The live app draws the shared page: components, rebuilding, the database, what only the app shows, the form.
Synthetic records and a stand-in job; no model calls."""

import json
import sys
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest
from streamlit.testing.v1 import AppTest

import src.ui.run_page as run_page
import src.ui.static_demo as static_demo
import src.ui.views as views
from src.config import ReleaseSettings
from src.ui.app import FORM_HEADING

APP = Path(__file__).resolve().parents[1] / "app.py"
EXTRAS = "Everything recorded for this run"


def page_html(app) -> str:
    """The HTML sent to the two components, in page order."""
    sent = {e.proto.component_name: json.loads(e.proto.json) for e in app.get("bidi_component")}
    assert list(sent) == ["factflow_top", "factflow_run"]
    return "".join(data["html"] for data in sent.values())


def files_sent(app) -> dict:
    return {name: text for e in app.get("bidi_component") for name, text in json.loads(e.proto.json)["files"].items()}


def _event(stage, kind, message, second):
    return {"stage": stage, "kind": kind, "message": message, "time": f"2026-11-10T10:00:{second:02d}+00:00"}


def _database(folder: Path):
    with duckdb.connect(str(folder / "modellm.duckdb")) as con:
        con.execute("CREATE SCHEMA raw; CREATE TABLE raw.customers AS SELECT 1 AS id")
        con.execute("CREATE TABLE fct_sales AS SELECT 1 AS customer_id")


def _job(tmp_path, monkeypatch, events, **record):
    """The app with a run of this session in progress: the test writes its record."""
    import src.ui.app as ui

    _database(tmp_path)
    current = {"status": "running", "request": "Which stores perform best?", "raw_names": ["customers"],
               "run_dir": str(tmp_path), "events": events, **record}
    path, future = tmp_path / "result.json", Future()
    path.write_text(json.dumps(current))
    monkeypatch.setattr(ui, "run_manager", lambda: SimpleNamespace(settings=ReleaseSettings()))
    monkeypatch.setattr(sys, "argv", ["app.py"])
    app = AppTest.from_file(APP)
    app.session_state["run_request"] = current["request"]
    app.session_state["_run_job"] = {"workspace": SimpleNamespace(result_path=path), "future": future,
                                     "current": {"status": "running", "events": []}}
    return app, path, current, future


def test_page_is_rebuilt_only_when_the_record_changes(tmp_path, monkeypatch):
    built = []
    real = run_page.build_context
    monkeypatch.setattr(run_page, "build_context", lambda state: built.append(1) or real(state))
    app, path, record, _ = _job(tmp_path, monkeypatch, [_event("loading data", "start", "Loading the files", 0)])
    app.run(timeout=20)
    assert not app.exception and len(built) == 1  # once, shared by both components
    app.run(timeout=20)
    app.run(timeout=20)
    assert len(built) == 1
    record["events"].append(_event("loading data", "done", "Loaded 1 source file", 5))
    path.write_text(json.dumps(record))
    app.run(timeout=20)
    assert len(built) == 2 and "Loaded 1 source file" in page_html(app)


def test_running_database_stays_closed_until_the_analyst_has_written(tmp_path, monkeypatch):
    opened = []
    real = static_demo.preview
    for module in (static_demo, views):
        monkeypatch.setattr(module, "preview", lambda *a, **k: opened.append(a) or real(*a, **k))
    events = [_event("loading data", "done", "Loaded", 1), _event("analytical interpretation", "start", "Writing", 2)]
    app, path, record, _ = _job(tmp_path, monkeypatch, events,
                                profiles={"customers": {"rows": 1, "columns": [], "duplicate_rows": 0}})
    app.run(timeout=20)
    assert not app.exception and not opened and "Rows are not shown while the run is still using its database" in page_html(app)
    record["events"].append(_event("analytical interpretation", "done", "Written", 9))
    path.write_text(json.dumps(record))
    app.run(timeout=20)
    assert not app.exception and opened and "All 1 rows" in page_html(app)


def test_the_app_has_no_button_to_start_itself(tmp_path, monkeypatch):
    app, *_ = _job(tmp_path, monkeypatch, [_event("loading data", "start", "Loading", 0)])
    app.run(timeout=20)
    html = page_html(app)
    assert not app.exception and "<header" in html and "Start the live app" not in html and 'id="start"' not in html


def test_no_form_once_a_run_starts(tmp_path, monkeypatch):
    app, path, record, future = _job(tmp_path, monkeypatch, [_event("loading data", "start", "Loading", 0)])
    for finished in (False, True):
        if finished:
            record.update(status="failed", run_id="gone", error="Stopped")
            record["events"].append(_event("dashboard completion", "failure", "Stopped", 9))
            path.write_text(json.dumps(record))
            future.set_result(record)
            app.run(timeout=20)
        app.run(timeout=20)
        assert not app.exception and ("_run_job" not in app.session_state) is finished
        assert not app.text_area and not app.get("file_uploader")
        assert not [b for b in app.button if b.label == "Start Modelling"]
        assert not [e for e in app.expander if e.label == FORM_HEADING]


def test_a_run_that_could_not_start_brings_the_form_back(tmp_path, monkeypatch):
    app, _, _, future = _job(tmp_path, monkeypatch, [])
    app.session_state["_request"] = "Which stores perform best?"
    del app.session_state["run_request"]
    app.run(timeout=20)
    future.set_exception(RuntimeError("no worker"))
    app.run(timeout=20)
    app.run(timeout=20)
    assert not app.exception and "result" not in app.session_state
    assert app.text_area[0].value == "Which stores perform best?"
    assert [b for b in app.button if b.label == "Start Modelling"]
    assert any("could not start" in e.proto.body for e in app.get("html"))
    assert any("RuntimeError: no worker" == c.value for c in app.code)


def _everything(tmp_path, monkeypatch, status):
    _database(tmp_path)
    events = [_event("loading data", "done", "Loaded", 1), _event("conceptual modelling", "done", "Plan accepted", 2),
              _event("validation and repair", "done", "Validated", 3), _event("dashboard completion", "done", "End", 4)]
    plan = {"facts": [{"name": "fct_sales", "grain": "One row per line.", "business_process": "Sales",
                       "dimension_links": []}], "dimensions": [], "assumptions": ["Ids are unique."],
            "unresolved_questions": []}
    state = {
        "status": status, "run_id": "all", "request": "Count", "events": events, "raw_names": ["customers"],
        "profiles": {"customers": {"rows": 1, "columns": [], "duplicate_rows": 2}}, "plan": plan,
        "model_names": ["fct_sales"], "model_schemas": {"fct_sales": {"customer_id": "BIGINT"}},
        "dbt_runs": [{"command": c, "ok": True, "output": f"dbt {c} output"} for c in ("compile", "build", "test")],
        "dbt_explanation": "Built it.", "dbt_results": [{"name": "test.a", "status": "pass"}],
        "quality_warnings": ["A loose warning"], "error": "RuntimeError: detail" if status == "failed" else None,
        "analysis": {"analyses": [{"title": "Sales", "concept_id": "s"}]},
        "findings": [{"text": "Sales rose.", "evidence": [{"id": "e1", "rows": [{"values": {"n": 1}}]}]}],
    }
    (tmp_path / "result.json").write_text(json.dumps(state))
    monkeypatch.setattr(sys, "argv", ["app.py", "--saved-run", str(tmp_path)])
    app = AppTest.from_file(APP).run(timeout=20)
    assert not app.exception
    [extras] = [e for e in app.expander if e.label == EXTRAS]
    assert not extras.proto.expanded
    return extras


def test_nothing_the_app_alone_showed_is_lost(tmp_path, monkeypatch):
    extras = _everything(tmp_path, monkeypatch, "complete")
    labels = {e.label for e in extras.expander}
    assert {"Unresolved issues by stage", "Conceptual model tables", "Validation and repairs", "All recorded events",
            "dbt compile · passed", "dbt build · passed", "dbt test · passed", "Data model diagram",
            "Source table · customers", "Built tables", "Analysis observations and evidence",
            "Supporting evidence"} <= labels
    assert [m.label for m in extras.metric][:6] == ["Source files", "Model tables", "Data tests", "Charts",
                                                    "Run time", "Model cost"]
    assert any("Run ID: all" in c.value for c in extras.caption)
    assert [s.label for s in extras.selectbox] == ["Diagram scope", "Model preview"]
    assert [t.label for t in extras.toggle] == ["Show all fields"] and len(extras.get("iframe")) == 1
    frames = [set(d.value.columns) for d in extras.dataframe]
    for columns in ({"Time", "Stage", "Event", "Message"}, {"Column", "Type"}, {"id"}, {"customer_id"},
                    {"Stage", "Repairs attempted"}, {"n"}):
        assert any(columns <= found for found in frames), columns
    assert any("Sales rose." in str(t.value.to_dict()) for t in extras.table)
    assert [b.proto.label for b in extras.get("download_button")] == ["Download run diagnostics · JSON"]


def test_failed_run_keeps_its_error_and_what_was_built(tmp_path, monkeypatch):
    extras = _everything(tmp_path, monkeypatch, "failed")
    assert "Failure diagnostics" in {e.label for e in extras.expander}
    assert any(c.value == "RuntimeError: detail" for c in extras.code)
    assert any("1 of 1 data tests passed" in m.value for m in extras.markdown)
    assert any(m.value == "Built it." for m in extras.markdown)


def test_plotly_is_a_file_beside_the_app_not_part_of_a_message(tmp_path, monkeypatch):
    app, *_ = _job(tmp_path, monkeypatch, [])
    app.run(timeout=20)
    for element in app.get("bidi_component"):
        assert "component/src.ui.run_page.plotly/plotly.min.js" in element.proto.js_content
        assert len(element.proto.js_content) < 100_000
    assert not files_sent(app)


def _finished(tmp_path, monkeypatch, minutes_left):
    """The app with this session's run just finished, in an app that does or does not stop itself."""
    import src.ui.app as ui

    app, path, record, future = _job(tmp_path, monkeypatch, [])
    manager = SimpleNamespace(settings=ReleaseSettings(), minutes_left=minutes_left)
    monkeypatch.setattr(ui, "run_manager", lambda: manager)
    record.update(status="complete", run_id="done")
    path.write_text(json.dumps(record))
    future.set_result(record)
    app.run(timeout=20)
    assert not app.exception and "_run_job" not in app.session_state
    return app


def page_buttons(app):
    """The download buttons beside the page; the run diagnostics have one of their own."""
    return [b for b in app.get("download_button") if "diagnostics" not in b.proto.label]


def closing_lines(app):
    return [e.proto.body for e in app.get("html") if 'class="ff-closing"' in e.proto.body]


@pytest.mark.parametrize("minutes, words", [(15, "15 minutes"), (1, "1 minute.")])
def test_a_finished_run_shows_the_time_left_and_the_button(tmp_path, monkeypatch, minutes, words):
    app = _finished(tmp_path, monkeypatch, lambda: minutes)
    [line] = closing_lines(app)
    assert f"The live app closes in about {words}" in line and "Download this page to keep it." in line
    [button] = page_buttons(app)
    assert button.proto.label == "Download this page" and button.proto.ignore_rerun
    # Nothing is made until the button is pressed.
    assert button.proto.url == ""


def test_an_app_that_does_not_stop_itself_shows_neither(tmp_path, monkeypatch):
    app = _finished(tmp_path, monkeypatch, None)
    assert not closing_lines(app) and not page_buttons(app)


def test_neither_is_shown_before_a_run_has_finished(tmp_path, monkeypatch):
    import src.ui.app as ui

    app, *_ = _job(tmp_path, monkeypatch, [])
    monkeypatch.setattr(ui, "run_manager",
                        lambda: SimpleNamespace(settings=ReleaseSettings(), minutes_left=lambda: 15))
    app.run(timeout=20)
    assert not app.exception and not closing_lines(app) and not app.get("download_button")


def test_a_page_that_cannot_be_saved_says_so(tmp_path, monkeypatch):
    app = _finished(tmp_path, monkeypatch, lambda: 15)
    app.session_state["_unsaved_pages"].add("done")  # what a failed download leaves behind
    app.run(timeout=20)
    [line] = closing_lines(app)
    assert "This page could not be saved as a file." in line and "Download this page" not in line
