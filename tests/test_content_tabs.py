"""The page's content sections, over synthetic saved runs (no model calls)."""

import json
import sys
from pathlib import Path

import duckdb
import plotly.graph_objects as go
from streamlit.testing.v1 import AppTest

from tests.test_run_page import files_sent, page_html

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
        "raw_names": ["customers"],
        # A card has its section once its agent has worked.
        "events": [{"stage": stage, "kind": "done", "message": "Done", "time": "2026-11-10T10:00:00+00:00"}
                   for stage in ("loading data", "conceptual modelling", "validation and repair",
                                 "analysis acceptance", "visualisation generation")], "model_names": ["fct_sales"],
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


def test_page_has_every_section_and_opens_on_the_charts(tmp_path, monkeypatch):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    assert not app.exception and not app.tabs
    html = page_html(app)
    assert [n for n in "012345" if f'id="panel-{n}"' in html] == list("012345")
    assert 'data-follow="4"' in html


def test_contract_4_run_renders_every_section(tmp_path, monkeypatch):
    app = _saved_run(tmp_path, monkeypatch, _plan())
    assert not app.exception
    html = page_html(app)
    assert "Ids are unique." in html and "Are all ids present?" in html
    assert "2 of 2 data tests passed</strong> on the first attempt." in html
    assert "chart-0-0.json" in files_sent(app) and 'data-src="chart-0-0.json"' in html


def test_contract_5_summary_reaches_question_line_and_cards(tmp_path, monkeypatch):
    summary = {"question": "Who is leaving?",
               "observations": [{"headline": "Two sales files overlap", "detail": "Same stores, two years."}],
               "assumptions": [{"headline": "Ids are unique", "detail": "One system issues them."}],
               "open_questions": [{"headline": "Are ids complete?", "detail": "Some may be missing."}],
               "fact_notes": [{"fact": "fct_sales", "headline": "One row per sale line"}]}
    app = _saved_run(tmp_path, monkeypatch, _plan(summary=summary))
    assert not app.exception
    html = page_html(app)
    assert "<h2>Who is leaving?</h2>" in html  # not the request's first line, "Count customers"
    assert "<p>Two sales files overlap</p>" in html and "<p>Ids are unique</p>" in html
    assert '<span class="badge gray">open</span><div class="md"><p>Are ids complete?</p>' in html
    assert "One row per sale line" in html and "In the agent's words" in html
