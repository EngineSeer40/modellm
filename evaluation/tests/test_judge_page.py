"""The charts and statements judges' briefs and scores, on a small invented run. No model is called."""

import hashlib
import json
from pathlib import Path

import duckdb
import numpy as np
import plotly.graph_objects as go
import pytest

from evaluation import page_brief
from evaluation.judges import charts, statements
from evaluation.judging import store_verdict, write_brief

POINTS_DRAWN = 400  # More than a brief shows of a list or of a result.
LEFT_OUT = ("SECRET-LOG", "SECRET-WARNING", "SECRET-UNMET", "SECRET-MODEL", "SECRET-TRACE", "SECRET-RATIONALE",
            "essential", "12.34", "987654")


def invented_run(folder: Path) -> Path:
    folder.mkdir()
    with duckdb.connect(str(folder / "modellm.duckdb")) as con:
        for schema in ("raw", "analysis"):
            con.execute(f"CREATE SCHEMA {schema}")
        con.execute("CREATE TABLE raw.readings AS SELECT i AS reading_id, IF(i < 3, 'kiln', 'oven') AS place, "
                    f"i * 2 AS heat FROM range({POINTS_DRAWN}) AS t(i)")
        con.execute("CREATE TABLE main.fact_readings AS SELECT * FROM raw.readings")
        con.execute("CREATE TABLE main.dim_place AS SELECT 'oven' AS place")
        con.execute("CREATE TABLE analysis.result_00 AS SELECT reading_id, heat FROM raw.readings ORDER BY 1")
    figure = go.Figure(go.Scatter(x=np.arange(POINTS_DRAWN), y=np.arange(POINTS_DRAWN) * 2.0, mode="markers"))
    figure.write_json(folder / "chart_0_0.json")
    assert "bdata" in (folder / "chart_0_0.json").read_text()
    plan = {
        "summary": {"question": "How hot was it?",
                    "observations": [{"headline": "Kilns are rare", "detail": "Only 3 readings are from a kiln."}],
                    "assumptions": [], "open_questions": [],
                    "fact_notes": [{"fact": "fact_readings", "headline": "One row per reading"}]},
        "facts": [{"name": "fact_readings", "grain": "One reading", "modelling_rationale": "Readings are the event",
                   "dimension_links": [{"dimension_model": "dim_place",
                                        "key_pairs": [{"fact_field": "place", "dimension_field": "place"}]}]}],
        "dimensions": [{"name": "dim_place", "grain": "One place", "natural_key_fields": ["place"],
                        "output_fields": [{"name": "place"}]}],
    }
    record = {
        "run_id": "261301_0000_abcdef", "status": "complete", "request": "Show the heat of each reading.",
        "dbt_explanation": "It was built with care.",
        "plan": plan, "raw_names": ["readings"], "model_names": ["fact_readings", "dim_place"],
        "model_schemas": {"fact_readings": {"reading_id": "BIGINT", "place": "VARCHAR", "heat": "BIGINT"},
                          "dim_place": {"place": "VARCHAR"}},
        "profiles": {"readings": {"rows": POINTS_DRAWN, "columns": [
            {"name": "place", "type": "VARCHAR", "nulls": 0, "distinct": 2, "unique": False}]}},
        "analysis": {"analyses": [{"title": "Heat", "question": "How hot, then?", "rationale": "Each reading once", "unmet":
                                   "SECRET-UNMET", "measures": [{"field": "heat", "essential": True}]}]},
        "analysis_results": [{"title": "Heat", "result_id": "result_00", "rows": POINTS_DRAWN,
                              "executed_sql": "SELECT reading_id, heat FROM fact_readings"}],
        "charts": [{"result_index": 0, "title": "Heat", "file": "chart_0_0.json"}], "plot_attempts": [],
        "events": [{"stage": "conceptual modelling", "kind": "status", "message": "SECRET-LOG", "time": 1.0}],
        "quality_warnings": ["SECRET-WARNING"], "langfuse_trace_url": "https://example.test/SECRET-TRACE",
        "usage": {"total": {"estimated_cost_usd": 12.34, "total_tokens": 987654},
                  "agents": [{"agent": "a", "models": "SECRET-MODEL", "model_calls": 1, "input_tokens": 1,
                              "output_tokens": 1, "total_tokens": 2}]},
    }
    (folder / "result.json").write_text(json.dumps(record))
    return folder


def snapshot(folder: Path) -> dict:
    return {str(path.relative_to(folder)): path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*")}


def read(brief: Path) -> dict:
    return {path.name: path.read_text() for path in brief.iterdir()}


# Each a piece of text written by an agent, which only the statements judge is shown.
STATEMENTS = ("How hot was it?", "Kilns are rare", "Only 3 readings are from a kiln.", "One row per reading",
              "One place", "It was built with care.", "How hot, then?", "Each reading once")
FILES = ["chart-1.json", "data.md", "index.md", "instructions.md", "model.md", "page.md", "request.md", "result-1.md"]


@pytest.mark.parametrize("judge", ["charts", "statements"])
def test_each_brief_holds_what_checks_the_page_and_leaves_the_run_alone(tmp_path, judge):
    run = invented_run(tmp_path / "run")
    before = snapshot(run)
    files = read(write_brief(judge, run, tmp_path / "briefs"))

    assert sorted(files) == FILES
    assert files["index.md"].split("\n\n")[1].split() == ["instructions.md", *(
        name for name in ("request.md", "page.md", "chart-1.json", "data.md", "model.md", "result-1.md")), ]
    assert f"First 5 of {POINTS_DRAWN} rows" in files["page.md"] and "## Heat" in files["page.md"]
    assert "today's page code" in files["instructions.md"]
    assert f"First 20 of {POINTS_DRAWN} rows" in files["data.md"]
    assert 'rows with each value: "kiln" x3, "oven" x397' in files["data.md"]
    assert "Of 400 rows, 0 have a blank key and 3 have a key that matches nothing in dim_place." in files["model.md"]
    assert "SELECT reading_id, heat FROM fact_readings" in files["result-1.md"]
    whole = "".join(files.values())
    assert not [word for word in (*LEFT_OUT, "261301_0000_abcdef", "bdata", str(tmp_path)) if word in whole]
    assert snapshot(run) == before
    assert read(write_brief(judge, run, tmp_path / "again")) == files


def test_only_the_statements_judge_is_shown_what_the_agents_wrote(tmp_path):
    run = invented_run(tmp_path / "run")
    shown = "".join(read(write_brief("charts", run, tmp_path / "briefs")).values())
    page = read(write_brief("statements", run, tmp_path / "briefs"))["page.md"]

    assert not [text for text in STATEMENTS if text in shown]
    assert [text for text in STATEMENTS if text not in page] == []
    assert "[noticed-1] Kilns are rare\nIn the agent's words: Only 3 readings" in page
    assert "Table fact_readings joins to dim_place on place" in page and "chart-1.json" in page


def test_a_long_chart_and_result_are_cut_with_counts_and_ranges(tmp_path):
    files = read(write_brief("charts", invented_run(tmp_path / "run"), tmp_path / "briefs"))

    x = json.loads(files["chart-1.json"])["data"][0]["x"]
    assert x["first"] == list(range(page_brief.FIRST_ITEMS))
    assert {key: x[key] for key in ("length", "distinct", "min", "max")} == {
        "length": POINTS_DRAWN, "distinct": POINTS_DRAWN, "min": 0, "max": POINTS_DRAWN - 1}
    assert "template" not in files["chart-1.json"].replace("hovertemplate", "")
    assert f"Cut: only the first {page_brief.FIRST_ROWS} of {POINTS_DRAWN} rows" in files["result-1.md"]
    assert "- heat: blank 0, distinct 400, min 0, max 798" in files["result-1.md"]
    assert "[39, 78]" in files["result-1.md"] and "[40, 80]" not in files["result-1.md"]


def score(judge, answers: list[dict]):
    [(item, name, value, reason)] = judge.totals(answers)
    assert (item, name) == (None, "score")
    return value, reason


def marked(*given: tuple) -> list[dict]:
    """For each chart, its answers on figures, form and legibility."""
    return [{"kind": kind, "item": f"chart-{number}", "answer": answer}
            for number, chart in enumerate(given, 1) for kind, answer in zip(("figures", "form", "legible"), chart)]


def test_the_chart_score_and_what_wrong_figures_cost():
    good, wrong = ("yes", "yes", "yes"), ("no", "yes", "yes")
    assert score(charts, marked(good, good))[0] == 1
    # Wrong figures: zero, however good the form. One of two readable: a half.
    value, reason = score(charts, marked(good, wrong, ("yes", "no", "yes"), ("yes", "can't tell", "no")))
    assert value == round((1 + 0 + 0.5 + 0) / 4, 4)
    assert "Charts averaged: 4, of them at zero because of wrong figures: 1. Charts left out: 0" in reason
    value, reason = score(charts, marked(good, ("can't tell", "no", "no"), ("yes", "can't tell", "can't tell"),
                                         ("no", "can't tell", "can't tell")))
    assert value == 0.5 and "averaged: 2" in reason and "figures can't tell: 1; form and legibility both" in reason
    assert score(charts, marked(("can't tell", "yes", "yes")))[0] == "can't tell"
    assert score(charts, [])[0] == "can't tell"
    # The page's own questions enter no score.
    assert score(charts, [*marked(good), {"kind": "answered", "item": None, "answer": "no"}])[0] == 1


def test_the_statement_score():
    def said(*given):
        return [{"kind": "statement", "answer": answer} for answer in given]

    value, reason = score(statements, [*said("yes", "yes", "no", "can't tell", "no claim"),
                                       {"kind": "limits", "answer": "no"}])
    assert value == round(2 / 3, 4) and reason == "Statements: yes 2, no 1, can't tell 1, no claim 1."
    assert score(statements, said("can't tell", "no claim"))[0] == "can't tell"


@pytest.mark.parametrize("judge, last", [("charts", ["page.answered", "page.worst"]),
                                         ("statements", ["page.limits", "page.worst"])])
def test_each_judge_runs_without_the_other(tmp_path, judge, last):
    run = invented_run(tmp_path / "run")
    instructions = (write_brief(judge, run, tmp_path / "briefs") / "instructions.md").read_text()
    shape = json.loads(next(line for line in instructions.splitlines() if line.startswith('{"brief"')))
    keys = [line.split('"')[1] for line in instructions.splitlines() if line.startswith('- key "')]
    assert keys[-2:] == last
    shape["answers"] = [{"key": key, "answer": "named" if key == "page.worst" else "yes", "reason": "Because",
                         "evidence": "Quoted"} for key in keys]
    (tmp_path / "verdict.json").write_text(json.dumps(shape))

    new, _, _ = store_verdict(judge, run, tmp_path / "verdict.json", "a-model", tmp_path / "scores",
                              tmp_path / "briefs")

    assert (new[-1]["name"], new[-1]["value"]) == (f"{judge}.score", 1)
    assert new[-1]["metadata"]["source_jade"] == "arXiv:2602.06486v4, adapted"
    assert all(score["name"].startswith(f"{judge}.") for score in new)


def test_a_run_that_failed_has_no_page_to_judge(tmp_path):
    run = invented_run(tmp_path / "run")
    record = json.loads((run / "result.json").read_text())
    (run / "result.json").write_text(json.dumps({**record, "status": "failed"}))
    with pytest.raises(ValueError, match="Only a complete run"):
        write_brief("charts", run, tmp_path / "briefs")
