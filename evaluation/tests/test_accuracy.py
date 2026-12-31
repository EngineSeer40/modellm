"""The accuracy check against a case's known answers. Small invented records; no model is called."""

from datetime import date

import duckdb

from evaluation.evaluators import accuracy
from evaluation.scoring import Run

CASE = {"facts": {"rows": {"sales.csv": 3},
                  "sales_by_shop_and_month": {"North": {"2025-01": 10, "2025-02": 33.33},
                                              "South": {"2025-01": 4, "2025-02": 7}}}}
RIGHT = [("north ", date(2025, 1, 1), 10), ("north ", date(2025, 2, 1), 33.34),
         ("SOUTH", date(2025, 1, 1), 4), ("SOUTH", date(2025, 2, 1), 7)]


def answers(*tables, case=CASE, spec=None):
    """One result, and one analysis, for each list of (shop, month, total) rows."""
    spec = spec or {"requested_plot": {"columns": {"x": "month", "y": "total"}}}
    with duckdb.connect() as con:
        con.execute("CREATE SCHEMA analysis")
        for number, rows in enumerate(tables):
            kind = "DATE" if isinstance(rows[0][1], date) else "VARCHAR"
            held = "VARCHAR" if isinstance(rows[0][2], str) else "DOUBLE"
            con.execute(f"CREATE TABLE analysis.result_{number} (shop VARCHAR, month {kind}, total {held}, n INT)")
            con.executemany(f"INSERT INTO analysis.result_{number} VALUES (?, ?, ?, 1)", rows)
        record = {"analysis": {"analyses": [spec] * len(tables)},
                  "analysis_results": [{"relation": f'analysis."result_{n}"'} for n in range(len(tables))]}
        return list(accuracy.evaluate(Run(record, con, case)))


def test_all_right_with_months_as_dates_or_text():
    as_text = [(shop, month.strftime("%Y-%m"), total) for shop, month, total in RIGHT]
    figures_as_text = [(shop, month, str(total)) for shop, month, total in RIGHT]
    for rows in (RIGHT, as_text, figures_as_text):
        [(item, value, reason)] = answers(rows)
        assert (item, value) == ("sales_by_shop_and_month", 1.0)
        assert reason == "4 of 4 figures match in total; 0 missing"


def test_wrong_missing_repeated_and_extra_rows():
    rows = [("North", date(2025, 1, 1), 11), RIGHT[2], RIGHT[2], RIGHT[3], ("East", date(2025, 1, 1), 1)]
    [(_, value, reason)] = answers(rows)
    assert value == 0.25
    assert reason == (
        "1 of 4 figures match in total; 1 missing; 1 with several rows; 1 extra rows; for example "
        "North 2025-01: 10 expected, 11.0 found; South 2025-01: 4 expected, 2 rows found (4.0, 4.0); "
        "North 2025-02: 33.33 expected, none found")


def test_no_case_or_no_table_of_answers_does_not_apply():
    for case in (None, {}, {"facts": {"rows": {"sales.csv": 3}}}):
        assert [value for _, value, _ in answers(RIGHT, case=case)] == ["doesn't apply"]


def test_what_cannot_be_told():
    measures = [{"field": "total", "role": "essential"}, {"field": "n", "role": "essential"}]
    for given, said in (
            (answers([("East", "2025-01", 1)]), "holds the labels"),
            (answers([("North", "January", 1)]), "holds the months"),
            (answers(RIGHT, RIGHT), "2 analyses"),
            (answers(RIGHT, spec={"measures": measures}), "2 essential measures")):
        [(_, value, reason)] = given
        assert value == "can't tell" and said in reason
    # With one essential measure and no requested chart, that measure is the figure.
    assert answers(RIGHT, spec={"measures": measures[:1]})[0][1] == 1.0
