"""The five content tabs, over synthetic saved runs (no model calls)."""

import json
import sys
from pathlib import Path

import duckdb
import plotly.graph_objects as go
from streamlit.testing.v1 import AppTest

TABS = ["Run", "1 · Data", "2 · What the agent noticed", "3 · The model",
        "4 · Why it's built this way", "5 · Analysis", "Inspect"]


def _saved_run(tmp_path, monkeypatch, plan):
    snapshot = tmp_path / "saved_run"
    snapshot.mkdir()
    go.Figure(go.Bar(x=["a"], y=[2])).write_json(snapshot / "chart_0.json")
    with duckdb.connect(str(snapshot / "modellm.duckdb")) as con:
        con.execute("CREATE SCHEMA raw; CREATE TABLE raw.customers AS SELECT 1 AS id")
        con.execute("CREATE TABLE fct_sales AS SELECT 1 AS customer_id")
    column = {"name": "id", "type": "BIGINT", "nulls": 0, "distinct": 1, "unique": True}
    state = {
        "status": "complete", "run_id": "saved_run", "request": "Count customers", "run_dir": str(snapshot),
        "events": [], "raw_names": ["customers"], "model_names": ["fct_sales"],
        "profiles": {"customers": {"rows": 1, "columns": [column], "duplicate_rows": 0}},
        "plan": plan, "dbt_explanation": "Built it.",
        "dbt_results": [{"name": "test.a", "status": "pass"}, {"name": "test.b", "status": "pass"}],
        "dbt_attempts": [{"status": "accepted"}],
        "analysis": {"analyses": [{"title": "Sales", "question": "How much?", "concept_id": "s", "grain": "one per line"}]},
        "charts": [{"title": "Sales", "file": "chart_0.json", "result_index": 0}],
    }
    (snapshot / "result.json").write_text(json.dumps(state))
    monkeypatch.setattr(sys, "argv", ["app.py", "--saved-run", str(snapshot)])
    return AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run(timeout=20)


def _plan(**extra):
    return {
        "facts": [{"name": "fct_sales", "grain": "One row per line. More.", "modelling_rationale": "Lines are the event.",
                   "dimension_links": [{"dimension_model": "dim_customer",
                                        "key_pairs": [{"fact_field": "customer_id", "dimension_field": "id"}]}]}],
        "dimensions": [{"name": "dim_customer", "grain": "One row per customer."}],
        "assumptions": ["Ids are unique. They come from one system."],
        "unresolved_questions": ["Are all ids present?"], **extra,
    }


def test_tabs_and_opening_tab(tmp_path, monkeypatch):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    assert not app.exception
    assert [tab.label for tab in app.tabs] == TABS
    assert app.session_state["ui_surface"] == "1 · Data"


def test_contract_4_run_renders_every_tab(tmp_path, monkeypatch):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    assert not app.exception
    assert any("Ids are unique." in m.value for m in app.markdown)
    assert any("Are all ids present?" in m.value for m in app.markdown)
    assert any("2 of 2 data tests passed" in s.value and "first attempt" in s.value for s in app.success)
    assert len(app.get("plotly_chart")) == 1


def test_contract_5_summary_reaches_question_line_and_cards(tmp_path, monkeypatch):
    summary = {"question": "Who is leaving?",
               "observations": [{"headline": "Two sales files overlap", "detail": "Same stores, two years."}],
               "assumptions": [{"headline": "Ids are unique", "detail": "One system issues them."}],
               "open_questions": [{"headline": "Are ids complete?", "detail": "Some may be missing."}],
               "fact_notes": [{"fact": "fct_sales", "headline": "One row per sale line"}]}
    app = _saved_run(tmp_path, monkeypatch, _plan(summary=summary))
    assert not app.exception
    values = [m.value for m in app.markdown]
    assert "#### Who is leaving?" in values  # not the request's first line, "Count customers"
    assert "Two sales files overlap" in values
    assert "Ids are unique" in values
    assert ":gray-badge[open] Are ids complete?" in values
    assert "One row per sale line" in values
    assert any(e.label == "In the agent's words" for e in app.expander)
