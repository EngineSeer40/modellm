import hashlib
import json
import subprocess
import sys
import types
from pathlib import Path

import duckdb
import pytest

from evaluation import scoring
from evaluation.__main__ import main
from evaluation.scoring import load_evaluators, open_run, read_scores, score

pytestmark = pytest.mark.usefixtures("without_accuracy")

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
# What a stand-in method declares.
OWN = {"sources": {}, "own": "A stand-in for a test."}


def test_a_good_key_passes_and_a_copy_with_a_duplicated_row_fails(tmp_path, capsys):
    good = make_run(tmp_path / "good", [(KEY, GOOD)])
    bad = make_run(tmp_path / "bad", [(KEY, GOOD)], "run_2")
    with duckdb.connect(str(bad / "modellm.duckdb")) as con:
        con.execute('INSERT INTO analysis."result_00" VALUES (NULL, 1)')

    [passed], _, _ = score(good, tmp_path / "scores")
    assert (passed["value"], passed["metadata"]["item"], passed["metadata"]["point"]) == (
        "pass", "result_00: T0", "results")

    assert main(["score", str(bad)], tmp_path / "scores") == 0  # a fail is a finding, not a fault
    [failed] = read_scores("run_2", tmp_path / "scores")
    assert failed["value"] == "fail"
    assert failed["comment"].startswith("1 repeated key(s)") and "null" in failed["comment"]
    assert "2 times" in failed["comment"]
    printed = capsys.readouterr().out.splitlines()
    assert "fail" in printed[0] and printed[-1] == f"Scores: {tmp_path / 'scores' / 'run_2.json'}"


def test_cant_tell_doesnt_apply_and_a_point_never_reached(tmp_path, capsys):
    run = make_run(tmp_path / "run", [
        (NO_FIELD, GOOD), (None, GOOD), ([], GOOD), (["month"], None), (["year"], GOOD),
        (["month"], "SELECT 1 AS month WHERE false"),
    ])
    scores, _, _ = score(run, tmp_path / "scores")
    assert [s["value"] for s in scores] == [
        "can't tell", "doesn't apply", "doesn't apply", "can't tell", "can't tell", "can't tell"]
    assert len({s["comment"] for s in scores}) == 6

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
                        types.SimpleNamespace(VERSION=1, METHOD=OWN, QUESTION="?", evaluate=crash))
    config = tmp_path / "evaluators.yaml"
    config.write_text("results: [crash, row_key]\n")
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])

    score(run, tmp_path / "scores", config)
    crashed, passed = read_scores("run_1", tmp_path / "scores")
    assert (crashed["name"], crashed["value"], crashed["dataType"]) == ("crash", "error", "CATEGORICAL")
    assert crashed["comment"] == "RuntimeError: broken evaluator"
    assert (passed["name"], passed["value"]) == ("row_key", "pass")

    config.write_text("results: [absent, row_key]\n")
    with pytest.raises(ValueError, match="absent"):
        load_evaluators(config)
    broken: list = []
    [passed], _, _ = score(run, tmp_path / "without", config, broken=broken)
    assert passed["name"] == "row_key" and [one[:2] for one in broken] == [("results", "absent")]
    config.write_text("nowhere: [row_key]\n")
    with pytest.raises(ValueError, match="nowhere"):
        score(run, tmp_path / "untouched", config)
    assert not (tmp_path / "untouched").exists()


def test_an_evaluator_that_cant_be_loaded_is_named_and_its_scores_stay(tmp_path, monkeypatch, capsys):
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])
    scores = tmp_path / "scores"
    assert main(["score", str(run)], scores) == 0
    before = [s for s in read_scores("run_1", scores) if s["name"] == "row_key"]
    real = scoring.importlib.import_module

    def faulty(name):
        if name.endswith(".row_key"):
            raise SyntaxError("a stray bracket")
        return real(name)

    monkeypatch.setattr(scoring.importlib, "import_module", faulty)
    capsys.readouterr()

    assert main(["score", str(run)], scores) == 1
    out = capsys.readouterr().out
    assert "results  row_key: not loaded, so not scored: SyntaxError: a stray bracket" in out
    assert [s for s in read_scores("run_1", scores) if s["name"] == "row_key"] == before
    assert main(["open", str(run)], scores) == 0
    out = capsys.readouterr().out
    assert "Not loaded: row_key: SyntaxError: a stray bracket" in out and "Score from row_key" in out


def test_scores_are_read_back_by_a_new_process_and_replaced_by_version(tmp_path, monkeypatch):
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])
    scores = tmp_path / "scores"
    [before], _, _ = score(run, scores)
    score(run, scores)

    def read_in_a_new_process():
        code = ("import json, sys; from evaluation.scoring import read_scores; "
                "print(json.dumps(read_scores('run_1', sys.argv[1])))")
        done = subprocess.run([sys.executable, "-c", code, str(scores)], cwd=ROOT,
                              check=True, capture_output=True, text=True)
        return json.loads(done.stdout)

    [first] = read_in_a_new_process()
    assert set(first) == {"id", "name", "value", "dataType", "comment", "source", "timestamp", "metadata",
                          "declaration"}
    assert (first["id"], first["dataType"], first["source"]) == (before["id"], "CATEGORICAL", "API")
    assert set(first["metadata"]) == {"run", "point", "item", "question", "version", "scorer", "method", "sources",
                                      "own_choices"}
    assert first["metadata"]["scorer"] == "code"

    monkeypatch.setattr("evaluation.evaluators.row_key.VERSION", 2)
    score(run, scores)
    old, newer = read_in_a_new_process()
    assert [old["metadata"]["version"], newer["metadata"]["version"]] == [1, 2]
    assert old["id"] == first["id"] != newer["id"]


def test_scoring_leaves_the_run_folder_as_it_was(tmp_path):
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])

    def state():
        return {str(p.relative_to(run)): (p.stat().st_size, p.stat().st_mtime_ns,
                                           hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
                for p in [run, *run.rglob("*")]}

    before = state()
    [passed], _, _ = score(run, tmp_path / "scores")
    assert passed["value"] == "pass" and state() == before

    # An evaluator can't write to the database.
    with open_run(run) as opened, pytest.raises(duckdb.Error):
        opened.database.execute("CREATE TABLE extra (x INTEGER)")
    assert state() == before


def test_a_check_reads_the_cases_facts(tmp_path, monkeypatch):
    def teams(run):
        yield None, run.case["facts"]["teams"], run.case["name"]

    monkeypatch.setitem(sys.modules, "evaluation.evaluators.teams",
                        types.SimpleNamespace(VERSION=1, METHOD=OWN, QUESTION="?", evaluate=teams))
    config = tmp_path / "evaluators.yaml"
    config.write_text("results: [teams]\n")
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])
    (run / "evaluation.json").write_text(json.dumps({"case": {"name": "a_case", "facts": {"teams": 4}}}))

    [found], _, _ = score(run, tmp_path / "scores", config)
    assert (found["value"], found["dataType"], found["comment"]) == (4, "NUMERIC", "a_case")


def test_an_error_leaves_the_earlier_answer_and_clears_on_success(tmp_path, monkeypatch, capsys):
    long, broken = "word " * 200, []

    def flaky(run):
        yield "a", True, long
        if broken:
            yield "b", False, "Given before the crash"
            raise RuntimeError("broken evaluator")

    monkeypatch.setitem(sys.modules, "evaluation.evaluators.flaky",
                        types.SimpleNamespace(VERSION=1, METHOD=OWN, QUESTION="?", evaluate=flaky))
    config = tmp_path / "evaluators.yaml"
    config.write_text("results: [flaky]\n")
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])
    scores = tmp_path / "scores"
    [first], _, _ = score(run, scores, config)
    assert (first["value"], first["dataType"]) == (True, "BOOLEAN")
    assert len(first["comment"]) == 500 and first["metadata"]["comment"] == long

    # A person's score, and one in the shape used before, which is left out on reading.
    person = {"id": "p", "name": "looks_right", "value": "no", "source": "ANNOTATION",
              "metadata": {"point": "results", "version": 1}}
    (scores / "run_1.json").write_text(json.dumps([first, person, {"evaluator": "flaky", "answer": "pass"}]))

    broken.append(True)
    score(run, scores, config)
    score(run, scores, config)
    earlier, theirs, error = read_scores("run_1", scores)
    assert (earlier, theirs) == (first, person)
    assert error["value"] == "error" and error["id"] != first["id"]
    assert main(["open", str(run)], scores) == 0
    text = capsys.readouterr().out
    assert text.index("ERROR") < text.index("answered before the failed attempt") < text.index("TRUE  a")
    assert "Score from a person: looks_right" in text and "can't be shown" not in text

    broken.clear()
    score(run, scores, config)
    theirs, answer = read_scores("run_1", scores)
    assert theirs == person and (answer["id"], answer["value"]) == (first["id"], True)


def test_one_evaluator_at_two_points_keeps_both_sets(tmp_path, monkeypatch):
    answers = [("x", "pass", "one"), ("x", "fail", "two"), ("x", "pass", "three", {"agent": "dbt engineer",
                                                                                   "attempt": 1})]
    crash_at = []

    def twice(run):
        if crash_at:
            raise RuntimeError("broken evaluator")
        yield from answers

    monkeypatch.setitem(sys.modules, "evaluation.evaluators.twice",
                        types.SimpleNamespace(VERSION=1, METHOD=OWN, QUESTION="?", KIND="judge", DATA_TYPE="TEXT",
                                              evaluate=twice))
    config = tmp_path / "evaluators.yaml"
    config.write_text("intake: [twice]\nresults: [twice]\n")
    run = make_run(tmp_path / "run", [(["month"], "SELECT 1 AS month")])
    record = json.loads((run / "result.json").read_text())
    (run / "result.json").write_text(json.dumps(record | {"profiles": {"calls": {}}}))
    scores = tmp_path / "scores"
    score(run, scores, config)
    found = read_scores("run_1", scores)
    assert [s["metadata"]["point"] for s in found] == ["intake"] * 3 + ["results"] * 3
    assert len({s["id"] for s in found}) == 6
    assert [s["comment"] for s in found[:3]] == ["one", "two", "three"]
    assert (found[2]["metadata"]["agent"], found[2]["metadata"]["attempt"]) == ("dbt engineer", 1)
    assert (found[0]["dataType"], found[0]["metadata"]["scorer"]) == ("TEXT", "judge")

    # Fewer answers at one point leaves the other point's alone.
    del answers[1:]
    config.write_text("results: [twice]\n")
    score(run, scores, config)
    again = read_scores("run_1", scores)
    assert again[:3] == found[:3] and [s["id"] for s in again[3:]] == [found[3]["id"]]
    crash_at.append(True)
    score(run, scores, config)
    assert read_scores("run_1", scores)[:-1] == again
