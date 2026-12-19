"""Inspect tab and the saved-run Run tab, over synthetic saved runs (no model calls)."""

import json
import sys
from pathlib import Path

from streamlit.testing.v1 import AppTest

from tests.test_content_tabs import _plan, _saved_run

URL = "https://langfuse.example/trace/abc"


def _with_link(tmp_path, monkeypatch, url):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    if url is None:
        return app
    snapshot = tmp_path / "saved_run"
    state = json.loads((snapshot / "result.json").read_text())
    state["langfuse_trace_url"] = url
    (snapshot / "result.json").write_text(json.dumps(state))
    monkeypatch.setattr(sys, "argv", ["app.py", "--saved-run", str(snapshot)])
    return AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run(timeout=20)


def _trace_buttons(app):
    return [b for b in app.get("link_button") if "trace" in b.proto.label]


def test_trace_panel_only_with_link(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    app = _with_link(tmp_path / "a", monkeypatch, URL)
    assert not app.exception
    [button] = _trace_buttons(app)
    assert button.proto.url == URL
    assert any("The full agent trace, in Langfuse" in m.value for m in app.markdown)
    assert not any("public" in m.value.lower() for m in app.markdown if "Langfuse" in m.value)

    (tmp_path / "b").mkdir()
    app = _with_link(tmp_path / "b", monkeypatch, None)
    assert not app.exception
    assert not _trace_buttons(app)
    assert not any("The full agent trace" in m.value for m in app.markdown)


def test_inspect_sections(tmp_path, monkeypatch):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    labels = {e.label for e in app.expander}
    assert {"Unresolved issues by stage", "Validation and repairs", "All recorded events",
            "Conceptual model tables"} <= labels
    assert not any("Recorded agent messages" in label for label in labels)
    assert "Technical Details" not in [tab.label for tab in app.tabs]


def test_saved_run_tab_has_no_stream_or_stage_expanders(tmp_path, monkeypatch):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    assert not app.exception
    assert not app.toggle or all("stream" not in t.label.lower() for t in app.toggle)
    labels = [e.label for e in app.expander]
    assert not any(label.endswith("Stage") or "Chronological" in label for label in labels)
    assert not any(s.value == "Workflow stages" for s in app.subheader)
    assert any("saved run" in c.value.lower() and "disabled" in c.value.lower() for c in app.caption)


def test_usage_and_download_live_in_inspect_not_analysis(tmp_path, monkeypatch):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    analysis, inspect = app.tabs[5], app.tabs[6]
    assert not any("usage and cost" in s.value for s in analysis.subheader)
    assert any("usage and cost" in s.value for s in inspect.subheader)
    assert [b.proto.label for b in inspect.get("download_button")] == ["Download run diagnostics · JSON"]
