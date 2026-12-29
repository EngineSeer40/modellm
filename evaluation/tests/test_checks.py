import json

import duckdb

from evaluation.evaluators import essential_visible, requested_chart, unmatched_rows
from evaluation.scoring import Run, score

OMITTED = object()


def analysis(title="Sales", roles=("essential", "essential"), requested=OMITTED, fields=("month", "amount")):
    spec = {"title": title,
            "dimensions": [{"field": name, **({} if role is OMITTED else {"role": role})}
                           for name, role in zip(fields, roles)],
            "measures": []}
    return spec if requested is OMITTED else {**spec, "requested_plot": requested}


def record(analyses, attempts):
    """attempts: (position of the analysis, function, columns, more of the attempt)."""
    charts, recorded = [], []
    for number, (position, function, columns, more) in enumerate(attempts):
        title = more.get("title", analyses[position]["title"])
        status = more.get("status", "accepted")
        if status != "skipped":
            charts.append({"result_index": position, "title": title, "file": f"chart_{number}.json"})
        recorded.append({"status": status, "plot": {"function": function, "columns": columns}, **more,
                         "title": title})
    return {"run_id": "run_1", "status": "complete", "analysis": {"analyses": analyses},
            "charts": charts, "plot_attempts": recorded}


def answers(module, data, database=None):
    return [(value, reason) for _, value, reason in module.evaluate(Run(data, database, None))]


def test_essential_fields_on_and_off_the_chart():
    specs = [analysis()]
    [good] = answers(essential_visible, record(specs, [(0, "bar", {"x": "month", "y": ["amount"]}, {})]))
    assert good == ("pass", "2 field(s) marked essential; all are visible")

    hidden = {"x": "month", "hover_data": {"amount": True}}
    [(value, reason)] = answers(essential_visible, record(specs, [(0, "bar", hidden, {})]))
    assert value == "fail" and "amount (only in hover_data)" in reason

    grouped = {"x": "amount", "line_group": "month"}
    [(value, reason)] = answers(essential_visible, record(specs, [(0, "line", grouped, {})]))
    assert value == "fail" and "month (only in line_group)" in reason

    [(value, reason)] = answers(essential_visible, record(specs, [(0, "bar", {"x": "month"}, {})]))
    assert value == "fail" and "amount (not on the chart)" in reason


def test_a_field_the_chart_is_split_by_is_visible_in_new_and_old_records():
    specs = [analysis()]
    split = [{"field": "month", "operator": "eq", "values": ["May"]}]
    newer = record(specs, [(0, "bar", {"y": "amount"}, {"title": "Sales — May", "presentation_selection": split})])
    older = record(specs, [(0, "bar", {"y": "amount"}, {"title": "Sales — May"})])
    older["plot_attempts"][0]["plot"].update(options={}, filters=split)
    for data in (newer, older):
        assert [value for value, _ in answers(essential_visible, data)] == ["pass"]
    assert "filters" in older["plot_attempts"][0]["plot"]  # The record is left as it was.


def test_charts_that_cannot_be_judged():
    columns = {"x": "month", "y": "amount"}
    specs = [analysis(), analysis(roles=(OMITTED, OMITTED)), analysis(roles=(None, "supporting"))]
    data = record(specs, [(0, "bar", columns, {"status": "skipped"}), (0, "bar", columns, {"status": "empty_result"}),
                          (1, "bar", columns, {}), (2, "bar", columns, {}),
                          (0, "bar", columns, {"title": "Another title"})])
    assert [value for value, _ in answers(essential_visible, data)] == [
        "doesn't apply", "doesn't apply", "can't tell", "doesn't apply", "can't tell"]


def test_requested_chart():
    columns = {"x": "month", "y": "amount"}
    line = {"plot": "line", "columns": columns, "unmet": None}
    specs = [analysis(requested=line), analysis(requested=line),
             analysis(requested={**line, "unmet": "One month only"}), analysis(requested=None),
             analysis(), analysis(requested=line)]
    data = record(specs, [(0, "line", columns, {}), (1, "bar", columns, {}), (2, "bar", columns, {}),
                          (3, "bar", columns, {}), (4, "bar", columns, {}),
                          (5, "line", columns, {"status": "skipped"})])
    found = answers(requested_chart, data)
    assert [value for value, _ in found] == ["pass", "fail", "unmet", "doesn't apply", "can't tell", "doesn't apply"]
    assert "One month only" in found[2][1]

    data["charts"][0]["result_index"] = 99  # A chart that could be any analysis's.
    assert [value for value, _ in answers(requested_chart, data)][:3] == ["can't tell"] * 3


def test_unmatched_rows(tmp_path):
    def link(dimension="dim_team", field="team_id"):
        return {"dimension_model": dimension, "unmatched_policy": "null",
                "key_pairs": [{"fact_field": field, "dimension_field": "Team_ID"}]}

    plan = {"facts": [{"name": "Fact_Calls", "dimension_links": [
        link(), link("dim_absent"), link(field="absent")]}, {"name": "fact_old"}]}
    with duckdb.connect() as con:
        con.execute("CREATE TABLE dim_team AS SELECT * FROM (VALUES (1), (2)) t(team_id)")
        con.execute("CREATE TABLE fact_calls AS SELECT * FROM (VALUES (1), (2), (NULL)) t(team_id)")
        good = answers(unmatched_rows, {"plan": plan}, con)
        assert good[0] == (0, "3 rows, 1 with a blank key; declared policy: null")
        assert [value for value, _ in good[1:]] == ["can't tell"] * 3
        con.execute("INSERT INTO fact_calls VALUES (7), (7)")
        assert answers(unmatched_rows, {"plan": plan}, con)[0] == (
            2, "5 rows, 1 with a blank key; declared policy: null")
    assert answers(unmatched_rows, {"plan": plan})[0][0] == "can't tell"


def test_the_checks_are_attached_to_their_points(tmp_path):
    folder = tmp_path / "run"
    folder.mkdir()
    data = record([analysis(requested=None)], [(0, "bar", {"x": "month", "y": "amount"}, {})])
    (folder / "result.json").write_text(json.dumps({**data, "model_names": ["fact_a"], "plan": {"facts": [
        {"name": "fact_a", "dimension_links": []}]}}))
    scores, _, _ = score(folder, tmp_path / "scores")
    assert [(s["name"], s["metadata"]["point"], s["value"]) for s in scores] == [
        ("essential_visible", "charts", "pass"), ("requested_chart", "charts", "doesn't apply")]
