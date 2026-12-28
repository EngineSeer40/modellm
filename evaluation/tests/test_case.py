import json
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
import yaml

from evaluation.case import CASES, load_case
from src.config import ReleaseSettings, use_settings
from src.data import load_raw, profile, relationships
from src.workspace import validate_submission

NAME = "call_centre_two_tables"
FOLDER = CASES / NAME
PARAMETERS = Path(__file__).parents[2] / "infra" / "parameters.json.example"


def test_script_reproduces_the_files_and_the_facts_match_them(tmp_path):
    subprocess.run([sys.executable, str(FOLDER / "make_data.py"), str(tmp_path)], check=True)
    for filename in ("teams.csv", "calls.csv", "facts.yaml"):
        assert (tmp_path / filename).read_bytes() == (FOLDER / filename).read_bytes(), filename

    facts = load_case(NAME).facts
    with duckdb.connect() as con:
        for table in ("teams", "calls"):
            con.execute(f"CREATE TABLE {table} AS SELECT * FROM read_csv_auto(?)", [str(FOLDER / f"{table}.csv")])
            assert facts["rows"][f"{table}.csv"] == con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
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


def test_case_passes_the_apps_checks_under_the_deployed_limits(tmp_path):
    deployed = json.loads(PARAMETERS.read_text())
    settings = ReleaseSettings(
        max_file_bytes=int(deployed["MaxFileBytes"]), max_upload_bytes=int(deployed["MaxUploadBytes"]),
        max_prompt_chars=int(deployed["MaxPromptChars"]), max_source_rows=int(deployed["MaxSourceRows"]),
        max_source_columns=int(deployed["MaxSourceColumns"]), max_profile_chars=int(deployed["MaxProfileChars"]))
    case = load_case(NAME)
    validate_submission([(p.name, p.read_bytes()) for p in case.files], case.request, settings)
    database = tmp_path / "data.duckdb"
    with use_settings(settings):
        names = load_raw(database, list(case.files))
        profiles = profile(database, names)
        joins = relationships(database, profiles)

    assert len(json.dumps(profiles)) <= settings.max_profile_chars
    for table in profiles.values():
        assert table["duplicate_rows"] == 0
        assert all(column["nulls"] == 0 for column in table["columns"])
    assert [(j["from"], j["to"], j["orphan_rows"]) for j in joins] == [("calls.team_id", "teams.team_id", 0)]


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
