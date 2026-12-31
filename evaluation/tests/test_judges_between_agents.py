"""The SQL and plan judges' briefs and totals, on a small invented run. No model is called."""

import hashlib
import json
from pathlib import Path

import duckdb

from evaluation.judges import plan, sql
from evaluation.judging import write_brief

SQL = "SELECT place, SUM(heat) AS heat_total FROM fact_readings GROUP BY place"


def invented_run(folder: Path) -> Path:
    folder.mkdir()
    with duckdb.connect(str(folder / "modellm.duckdb")) as con:
        con.execute("CREATE TABLE main.fact_readings AS SELECT 'oven' AS place, i AS heat FROM range(7) AS t(i)")
    record = {
        "run_id": "261301_0000_abcdef", "status": "complete", "request": "SEEN-REQUEST heat by place",
        "profiles": {"readings": {"rows": 7, "columns": [{"name": "SEEN-PROFILE", "type": "BIGINT"}]}},
        "relationships": [{"from": "readings.place", "to": "SEEN-JOIN.place"}],
        "plan": {"facts": [{"name": "fact_readings", "grain": "SEEN-PLAN", "dimension_links": [{}]}],
                 "dimensions": [], "summary": {"question": "SECRET-SUMMARY"}},
        "model_names": ["fact_readings"],
        "analysis": {"analyses": [{
            "title": "SECRET-TITLE", "question": "SECRET-QUESTION", "rationale": "SECRET-RATIONALE",
            "population_definition": "SEEN-POPULATION", "grain": "SEEN-ROW", "row_key": ["place"],
            "observation_rule": "SEEN-RULE", "query": {"sql": "SELECT 1", "qualification_id": "shared"},
            "measures": [{"field": "heat_total", "semantic_type": "quantity", "additivity": "additive",
                          "description": "SEEN-MEASURE"}]}], "warnings": ["SECRET-WARNING"],
            "qualifications": [{"qualification_id": "shared", "sql": "SELECT 1", "row_key": [], "grain": "SEEN-SHARED-ROW",
                                "population_definition": "SEEN-SHARED-POPULATION"}]},
        "analysis_results": [{"title": "SECRET-TITLE", "result_id": "result_00", "executed_sql": SQL}],
        "charts": [{"title": "SECRET-CHART"}], "setup": {"name": "SECRET-SETUP"},
        "usage": {"total": {"estimated_cost_usd": "SECRET-COST"}},
    }
    (folder / "result.json").write_text(json.dumps(record))
    return folder


def written(judge: str, tmp_path: Path) -> dict:
    """The brief, after checking that writing it left the run alone and that its index names every file."""
    run = invented_run(tmp_path / "run")

    def snapshot():
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in run.iterdir()}

    before = snapshot()
    files = {path.name: path.read_text() for path in write_brief(judge, run, target=tmp_path / "brief").iterdir()}
    assert snapshot() == before
    assert sorted(files["index.md"].split()[4:]) == sorted(set(files) - {"index.md"})
    return files


def test_the_sql_brief_holds_the_sql_the_tables_and_the_analysts_words(tmp_path):
    files = written("sql", tmp_path)

    assert files["index.md"].split()[4:] == ["instructions.md", "tables.md", "sql-1.md", "stated-1.md"]
    assert SQL in files["sql-1.md"]
    assert "## fact_readings: 7 rows\n- place: VARCHAR\n- heat: BIGINT" in files["tables.md"]
    for text in ("SEEN-POPULATION", "SEEN-ROW", "SEEN-RULE", "SEEN-MEASURE", "SEEN-SHARED-ROW",
                 "SEEN-SHARED-POPULATION", "identify a row: no combination of columns does"):
        assert text in files["stated-1.md"]
    whole = "".join(files.values())
    assert "SECRET" not in whole and "SEEN-REQUEST" not in whole and "SEEN-PLAN" not in whole


def test_the_plan_brief_holds_the_request_profiles_joins_and_plan(tmp_path):
    files = written("plan", tmp_path)

    assert "SEEN-REQUEST" in files["request.md"] and "SEEN-PROFILE" in files["profiles.md"]
    assert "SEEN-JOIN" in files["candidate-joins.md"] and "SEEN-PLAN" in files["plan.json"]
    whole = "".join(files.values())
    assert "SECRET" not in whole and SQL not in whole and "SEEN-POPULATION" not in whole
    assert '"fact_readings.grain"' in files["instructions.md"] and '"fact_readings.joins"' in files["instructions.md"]


def test_each_total_is_the_share_of_yes_among_yes_and_no():
    for judge in (sql, plan):
        def totalled(*given):
            [(item, name, value, _)] = judge.totals([{"answer": answer} for answer in given])
            assert (item, name) == (None, "score")
            return value

        assert totalled("yes", "yes", "no", "can't tell") == round(2 / 3, 4)
        assert totalled("can't tell") == "can't tell"
