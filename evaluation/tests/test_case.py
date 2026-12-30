import shutil
import subprocess
import sys

import duckdb
import pytest
import yaml

from evaluation.case import CASES, load_case

NAME = "call_centre_two_tables"
FOLDER = CASES / NAME


def _two_tables(con, facts):
    unmatched = con.execute("SELECT count(*) FROM calls ANTI JOIN teams USING (team_id)").fetchone()[0]
    counted = con.execute(
        "SELECT team_name, strftime(call_date, '%Y-%m'), count(*) FROM calls JOIN teams USING (team_id) GROUP BY ALL"
    ).fetchall()
    assert facts["unmatched_calls"] == unmatched == 0
    stated = {(team, month): n for team, months in facts["calls_by_team_and_month"].items()
              for month, n in months.items()}
    assert stated == {(team, month): n for team, month, n in counted}
    assert len(stated) == 72 and min(stated.values()) >= 2
    months = [f"2025-{m:02d}" for m in range(1, 13)]
    assert {month for _, month in stated} == set(months)
    # No two neighbouring months match, so a series shifted by a month is wrong at every value.
    for team in {team for team, _ in stated}:
        series = [stated[team, month] for month in months]
        assert all(a != b for a, b in zip(series, series[1:])), team


def _stated(by_team):
    return {(team, month): n for team, months in by_team.items() for month, n in months.items()}


def _three_tables(con, facts):
    for filename in ("teams.csv", "calls.csv"):
        assert (CASES / "call_centre_three_tables" / filename).read_bytes() == (FOLDER / filename).read_bytes()
    none, several = con.execute("""
        SELECT count(*) FILTER (n = 0), count(*) FILTER (n > 1)
        FROM (SELECT call_id, count(transfer_id) AS n FROM calls LEFT JOIN transfers USING (call_id) GROUP BY call_id)
    """).fetchone()
    assert (facts["calls_with_no_transfer"], facts["calls_with_several_transfers"]) == (none, several)
    counted = con.execute("""
        SELECT team_name, strftime(call_date, '%Y-%m'), 100.0 * count(transfer_id) / count(DISTINCT calls.call_id)
        FROM calls JOIN teams USING (team_id) LEFT JOIN transfers USING (call_id) GROUP BY ALL
    """).fetchall()
    stated = _stated(facts["transfers_per_100_calls_by_team_and_month"])
    assert len(stated) == 72
    assert stated == pytest.approx({(team, month): n for team, month, n in counted}, abs=0.00501)


def _four_tables(con, facts):
    earlier = CASES / "call_centre_three_tables" / "transfers.csv"
    assert (CASES / "call_centre_four_tables" / "transfers.csv").read_bytes() == earlier.read_bytes()
    blank, unknown = con.execute("""
        SELECT count(*) FILTER (handled_by IS NULL), count(*) FILTER (handled_by IS NOT NULL AND team_code IS NULL)
        FROM calls LEFT JOIN teams ON handled_by = team_code
    """).fetchone()
    assert (facts["calls_with_blank_team"], facts["calls_with_unknown_team"]) == (blank, unknown)
    assert blank and unknown
    no_score = con.execute("SELECT count(*) FROM surveys WHERE score IS NULL").fetchone()[0]
    assert facts["blank_scores"] == no_score > 0
    counted = con.execute("""
        SELECT coalesce(team_name, 'Unknown team'), strftime(call_date, '%Y-%m'), avg(score)
        FROM surveys JOIN calls ON call_ref = call_id LEFT JOIN teams ON handled_by = team_code
        WHERE score IS NOT NULL GROUP BY ALL
    """).fetchall()
    stated = _stated(facts["average_score_by_team_and_month"])
    assert len(stated) == 84
    assert stated == pytest.approx({(team, month): n for team, month, n in counted}, abs=0.00501)


CHECKS = {NAME: _two_tables, "call_centre_three_tables": _three_tables, "call_centre_four_tables": _four_tables}


@pytest.mark.parametrize("name", CHECKS)
def test_script_reproduces_the_files_and_the_facts_match_them(name, tmp_path):
    case = load_case(name)
    folder = CASES / name
    subprocess.run([sys.executable, str(folder / "make_data.py"), str(tmp_path)], check=True)
    for filename in [*(path.name for path in case.files), "facts.yaml"]:
        assert (tmp_path / filename).read_bytes() == (folder / filename).read_bytes(), filename

    with duckdb.connect() as con:
        for path in case.files:
            con.execute(f"CREATE TABLE {path.stem} AS SELECT * FROM read_csv_auto(?)", [str(path)])
            assert case.facts["rows"][path.name] == con.execute(f"SELECT count(*) FROM {path.stem}").fetchone()[0]
        CHECKS[name](con, case.facts)


def test_a_broken_case_is_refused_naming_the_field_and_the_case(tmp_path):
    folder = tmp_path / NAME
    shutil.copytree(FOLDER, folder)
    good = yaml.safe_load((folder / "case.yaml").read_text())

    def load(fields):
        (folder / "case.yaml").write_text(yaml.safe_dump(fields))
        return load_case(NAME, tmp_path)

    broken = [
        ({**good, "hint": "count by month"}, "hint"),
        ({k: v for k, v in good.items() if k != "request"}, "request"),
        ({**good, "data_level": "D9"}, "data_level"),
        ({**good, "request_level": "R9"}, "request_level"),
        ({**good, "set": "secret"}, "set"),
        ({**good, "files": ["teams.csv", "absent.csv"]}, "files"),
        ({**good, "facts": "absent.yaml"}, "facts"),
    ]
    for fields, named in broken:
        with pytest.raises(ValueError, match=f"{NAME}.*'{named}'"):
            load(fields)

    sealed_without_facts = load({**{k: v for k, v in good.items() if k != "facts"}, "set": "sealed"})
    assert sealed_without_facts.set == "sealed" and sealed_without_facts.facts is None
