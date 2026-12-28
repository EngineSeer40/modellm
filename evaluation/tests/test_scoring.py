import hashlib
import json
import subprocess
import sys
import types
from pathlib import Path

import duckdb
import pytest

from evaluation.__main__ import main
from evaluation.scoring import load_evaluators, open_run, read_scores, score

ROOT = Path(__file__).parents[2]
NO_FIELD = object()


def make_run(folder: Path, results: list[tuple], run_id: str = "run_1") -> Path:
    """results: (row_key or NO_FIELD, SELECT that makes the result's table, or None for no table)."""
    folder.mkdir()
    analyses, accepted = [], []
    with duckdb.connect(str(folder / "modellm.duckdb")) as con:
        con.execute("CREATE SCHEMA analysis")
        for position, (key, select) in enumerate(results):
            result_id = f"result_{position:02}"
            if select:
                con.execute(f'CREATE TABLE analysis."{result_id}" AS {select}')
            analyses.append({"title": f"T{position}", **({} if key is NO_FIELD else {"row_key": key})})
            accepted.append({"title": f"T{position}", "result_id": result_id,
                             "relation": f'analysis."{result_id}"'})
    record = {"run_id": run_id, "status": "complete", "analysis": {"analyses": analyses},
              "analysis_results": accepted}
    (folder / "result.json").write_text(json.dumps(record))
    return folder


# A column name that needs quoting, a key given in another case, and a blank in the key.
GOOD = "SELECT * FROM (VALUES ('a', 1), ('b', 1), (NULL, 1)) AS t(\"The \"\"team\"\"\", month)"
KEY = ['the "TEAM"', "Month"]


def test_a_good_key_passes_and_a_copy_with_a_duplicated_row_fails(tmp_path, capsys):
    good = make_run(tmp_path / "good", [(KEY, GOOD)])
    bad = make_run(tmp_path / "bad", [(KEY, GOOD)], "run_2")
    with duckdb.connect(str(bad / "modellm.duckdb")) as con:
        con.execute('INSERT INTO analysis."result_00" VALUES (NULL, 1)')

    [passed], _, _ = score(good, tmp_path / "scores")
    assert (passed["answer"], passed["item"], passed["point"]) == ("pass", "result_00: T0", "results")

    assert main(["score", str(bad)], tmp_path / "scores") == 0  # a fail is a finding, not a fault
    [failed] = read_scores("run_2", tmp_path / "scores")
    assert failed["answer"] == "fail"
    assert failed["reason"].startswith("1 repeated key(s)") and "null" in failed["reason"]
    assert "2 times" in failed["reason"]
    printed = capsys.readouterr().out.splitlines()
    assert "fail" in printed[0] and printed[-1] == f"Scores: {tmp_path / 'scores' / 'run_2.json'}"


def test_cant_tell_doesnt_apply_and_a_point_never_reached(tmp_path, capsys):
    run = make_run(tmp_path / "run", [
        (NO_FIELD, GOOD), (None, GOOD), ([], GOOD), (["month"], None), (["year"], GOOD),
        (["month"], "SELECT 1 AS month WHERE false"),
    ])
    scores, _, _ = score(run, tmp_path / "scores")
    assert [s["answer"] for s in scores] == [
        "can't tell", "doesn't apply", "doesn't apply", "can't tell", "can't tell", "can't tell"]
    assert len({s["reason"] for s in scores}) == 6

    failed = tmp_path / "failed"
    failed.mkdir()
    (failed / "result.json").write_text(json.dumps({"run_id": "run_2", "status": "failed"}))
    assert main(["score", str(failed)], tmp_path / "scores") == 0
    assert "results: never reached" in capsys.readouterr().out
    assert not (tmp_path / "scores" / "run_2.json").exists()
    assert main(["score", str(tmp_path / "absent")], tmp_path / "scores") == 1


def test_a_crash_is_an_error_and_other_scores_survive(tmp_path, monkeypatch):
    def crash(run):
        raise RuntimeError("broken evaluator")
        yield

    monkeypatch.setitem(sys.modules, "evaluation.evaluators.crash",
                        types.SimpleNamespace(VERSION=1, QUESTION="?", evaluate=crash))
    config = tmp_path / "evaluators.yaml"
    config.write_text("results: [crash, row_key]\n")
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])

    score(run, tmp_path / "scores", config)
    crashed, passed = read_scores("run_1", tmp_path / "scores")
    assert crashed["status"] == "error" and "answer" not in crashed
    assert crashed["reason"] == "RuntimeError: broken evaluator"
    assert (passed["status"], passed["answer"]) == ("scored", "pass")

    for text, named in (("results: [row_key, absent]\n", "absent"), ("nowhere: [row_key]\n", "nowhere")):
        config.write_text(text)
        with pytest.raises(ValueError, match=named):
            load_evaluators(config)
        with pytest.raises(ValueError, match=named):
            score(run, tmp_path / "untouched", config)
    assert not (tmp_path / "untouched").exists()


def test_scores_are_read_back_by_a_new_process_and_replaced_by_version(tmp_path, monkeypatch):
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])
    scores = tmp_path / "scores"
    score(run, scores)
    score(run, scores)

    def read_in_a_new_process():
        code = ("import json, sys; from evaluation.scoring import read_scores; "
                "print(json.dumps(read_scores('run_1', sys.argv[1])))")
        done = subprocess.run([sys.executable, "-c", code, str(scores)], cwd=ROOT,
                              check=True, capture_output=True, text=True)
        return json.loads(done.stdout)

    [first] = read_in_a_new_process()
    assert set(first) == {"run", "point", "item", "question", "status", "answer", "reason",
                          "evaluator", "version", "time"}

    monkeypatch.setattr("evaluation.evaluators.row_key.VERSION", 2)
    score(run, scores)
    assert [s["version"] for s in read_in_a_new_process()] == [1, 2]


def test_scoring_leaves_the_run_folder_as_it_was(tmp_path):
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])

    def state():
        return {str(p.relative_to(run)): (p.stat().st_size, p.stat().st_mtime_ns,
                                           hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
                for p in [run, *run.rglob("*")]}

    before = state()
    [passed], _, _ = score(run, tmp_path / "scores")
    assert passed["answer"] == "pass" and state() == before

    # An evaluator can't write to the database.
    with open_run(run) as opened, pytest.raises(duckdb.Error):
        opened.database.execute("CREATE TABLE extra (x INTEGER)")
    assert state() == before
