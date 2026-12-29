import json
from pathlib import Path

from evaluation.__main__ import main
from evaluation.scoring import open_run


def write(folder: Path, record: dict) -> str:
    folder.mkdir()
    (folder / "result.json").write_text(json.dumps(record))
    return str(folder)


def complete_record(run_id: str) -> dict:
    return {
        "run_id": run_id, "status": "complete", "contract_version": 8, "request": "Count calls by team.",
        "profiles": {"calls": {"rows": 3, "columns": [{"name": "team_id"}]}}, "relationships": [],
        "plan": {"dimensions": [], "facts": [{"name": "fact_calls", "grain": "One row per call",
                                              "grain_key_fields": ["call_id"]}],
                 "summary": {"question": "How many calls?"}},
        "model_names": ["fact_calls"], "model_schemas": {"fact_calls": {"call_id": "VARCHAR"}},
        "analysis": {"analyses": [{"row_key": ["team_id"]}]},
        "analysis_results": [{"title": "Calls by team", "result_id": "result_00", "rows": 2}],
        "plot_attempts": [{"title": "Calls by team", "status": "accepted",
                           "plot": {"function": "bar", "columns": {"x": "team_id", "y": "calls"}},
                           "presentation_selection": [{"field": "site", "operator": "eq", "values": ["North"]}]}],
        "charts": [{"result_index": 0, "title": "Calls by team", "file": "chart_0_0.json"}],
        "events": [{"stage": "dashboard completion", "message": "Validated dashboard is ready"}],
        "usage": {"agents": [{"agent": "Analysis", "models": "m", "model_calls": 1, "estimated_cost_usd": 0.25}],
                  "total": {"estimated_cost_usd": 0.25, "usage_status": "reported"}},
    }


def test_a_complete_run_shows_the_six_points_its_score_and_its_cost(tmp_path, capsys):
    run = write(tmp_path / "run", complete_record("run_1"))
    scores = tmp_path / "scores"
    scores.mkdir()
    (scores / "run_1.json").write_text(json.dumps([
        {"id": str(version), "name": "row_key", "value": value, "dataType": "CATEGORICAL", "comment": comment,
         "source": "API", "metadata": {"point": "results", "item": "result_00: Calls by team",
                                       "question": "Is the key unique?", "version": version}}
        for version, value, comment in ((1, "pass", "An older answer"), (2, "fail", "One key repeats"))]))

    assert main(["open", run], scores) == 0
    text = capsys.readouterr().out

    headings = [f"{number}. {point}" for number, point in
                enumerate(("intake", "plan", "models", "results", "charts", "page"), 1)]
    positions = [text.index(heading) for heading in headings]
    assert positions == sorted(positions)
    results = text[positions[3]:positions[4]]
    assert "FAIL  result_00: Calls by team" in results and "One key repeats" in results
    assert "row_key v2" in results and "1 older version of row_key stored" in results
    assert "An older answer" not in text and "failed attempt" not in text
    assert "only rows where site is North" in text
    assert "Analyst" in text and "USD 0.25" in text
    assert "can't be shown" not in text


def test_a_failed_run_and_an_old_record_open(tmp_path, capsys):
    failed = write(tmp_path / "failed", {
        "run_id": "run_2", "status": "failed", "request": "Count calls.", "error": "ValueError: no plan",
        "profiles": {"calls": {"rows": 3, "columns": []}}, "events": []})
    assert main(["open", failed], tmp_path / "scores") == 0
    text = capsys.readouterr().out
    plan = text[text.index("2. plan"):text.index("3. models")]
    assert "Never reached" in plan and "ValueError: no plan" in plan
    assert "can't be shown" not in text

    # Contract 4: no row_key or summary, and the filter is inside the chart's plan.
    old = complete_record("run_3")
    old |= {"contract_version": 4, "analysis": {"analyses": [{}]}}
    del old["plan"]["summary"], old["model_schemas"]
    old["plot_attempts"][0]["plot"]["filters"] = old["plot_attempts"][0].pop("presentation_selection")
    # One odd part doesn't stop the rest.
    old["relationships"] = [{}]
    assert main(["open", write(tmp_path / "old", old)], tmp_path / "scores") == 0
    text = capsys.readouterr().out
    assert "row_key: not recorded" in text and "only rows where site is North" in text
    assert "python -m evaluation score" in text
    assert "can't be shown" in text[:text.index("2. plan")] and "fact_calls" in text


def test_a_run_with_no_evaluation_json_still_scores_and_opens(tmp_path, capsys):
    run = write(tmp_path / "run", complete_record("run_1"))
    before = sorted(Path(run).iterdir())
    scores = tmp_path / "scores"
    with open_run(run) as opened:
        assert opened.case is None

    # There is no database, so the check can't tell; it still gives a score.
    assert main(["score", run], scores) == 0
    assert main(["open", run], scores) == 0
    text = capsys.readouterr().out
    assert "can't tell" in text and "Case:" not in text and "can't be shown" not in text
    assert sorted(Path(run).iterdir()) == before

    # The one run made before evaluation.json still names its case.
    (scores / "run_1.case.json").write_text(json.dumps({"case": "old", "data_level": "D1", "request_level": "R2"}))
    assert main(["open", run], scores) == 0
    assert "Case: old (data D1, request R2)" in capsys.readouterr().out


def test_open_shows_what_was_sent_back_and_what_the_agents_said(tmp_path, capsys):
    record = complete_record("run_1")
    log = ("11:00  1 of 2 PASS unique_dim\n" * 40 + 'Done.\nFailing dbt nodes: '
           '[{"name": "model.modellm.fact_calls", "status": "error", "message": "no function initcap"}, '
           '{"name": "test.modellm.unique_calls.1a", "status": "skipped", "message": null}]')
    record |= {
        "conceptual_attempts": [
            {"attempt": 1, "status": "rejected", "issues": [{"path": "fact_calls", "message": "Unknown source x"}]},
            {"attempt": 2, "status": "accepted", "issues": []}],
        "dbt_attempts": [{"attempt": 1, "status": "rejected", "error": log}],
        "analysis_attempts": [{"attempt": 1, "status": "rejected", "title": "Map", "error": "missing variant field"}],
        "dbt_explanation": "## Repair\n\nThe test was removed.",
    }
    record["plan"] |= {"assumptions": [f"Assumption {n}. " + "long words " * 40 for n in range(1, 6)],
                       "unresolved_questions": ["Is team T06 missing?"]}
    record["analysis"] |= {"warnings": ["T06 is in the teams file."]}
    record["analysis"]["analyses"][0] |= {"title": "Calls", "requested_plot": {"plot": "heatmap",
                                                                               "unmet": "Only one column"}}

    assert main(["open", write(tmp_path / "run", record)], tmp_path / "scores") == 0
    text = capsys.readouterr().out
    plan, models = text.index("2. plan"), text.index("3. models")
    results, charts = text.index("4. results"), text.index("5. charts")
    said = " ".join(text[plan:models].split())
    assert "Modeller's attempt 1 was rejected: fact_calls: Unknown source x" in said
    assert "Modeller left open: Is team T06 missing?" in said and "Modeller assumed: Assumption 1." in said
    assert "Assumption 4" not in said and "... and 2 more assumptions" in said and " ... Modeller assumed" in said
    said = " ".join(text[models:results].split())
    assert "dbt engineer's attempt 1 was rejected: fact_calls: no function initcap" in said
    assert "dbt engineer explained: The test was removed." in said and "PASS" not in said and "unique_calls" not in said
    said = " ".join(text[results:charts].split())
    for expected in ("Analyst's attempt 1 was rejected (Map): missing variant field",
                     "Analyst warned: T06 is in the teams file.",
                     "Analyst, requested chart not met: heatmap chart for Calls. Only one column"):
        assert expected in said
    assert "can't be shown" not in text and "Page:" not in text
    assert all(len(line) <= 110 for line in text.splitlines() if "Modeller" in line or "long words" in line)

    # A run whose attempts were all sent back never reaches the point, and still shows why.
    failed = {"run_id": "run_2", "status": "failed", "error": "RuntimeError: dbt failed", "events": [],
              "profiles": {}, "dbt_attempts": record["dbt_attempts"]}
    assert main(["open", write(tmp_path / "failed", failed)], tmp_path / "scores") == 0
    assert "attempt 1 was rejected" in capsys.readouterr().out
