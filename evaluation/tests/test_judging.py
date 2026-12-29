"""A stand-in judge, written by each test, from `brief` to `open`. No model is called."""

import json
import re
import sys

import pytest

from evaluation import judges
from evaluation.__main__ import main
from evaluation.scoring import read_scores

from .test_scoring import GOOD, KEY, make_run
from .test_tracing import server, traced_run, whole_trace, observation  # noqa: F401  (fixture)

PLAIN = """
VERSION = 1
QUESTION = "Is it right?"
POINT = "results"
ANSWERS = ("yes", "no")
METHOD = {"sources": {}, "own": "A stand-in judge for a test."}
INSTRUCTIONS = "Read the results."


def brief(run, folder):
    titles = ", ".join(result["title"] for result in run.record["analysis_results"])
    return {"results.txt": titles}, [{"key": "right", "kind": "right", "item": None, "ask": "Is it right?"}]
"""
# One question of two kinds for each result, so as many questions as the run has, one labelled in words, and a total.
PER_RESULT = PLAIN + """
ANSWERS = ("yes", "no")


def brief(run, folder):
    questions = [{"key": f"{kind}:{number}", "kind": kind, "item": result["title"], "ask": f"Is it {kind}?",
                  "group": kind} for number, result in enumerate(run.record["analysis_results"])
                 for kind in ("true", "clear")]
    questions.append({"key": "worst", "kind": "worst", "item": None, "ask": "What is wrong?",
                      "answers": ("data", "words", "none"), "group": "label"})
    return {"results.txt": "Results"}, questions


def totals(answers):
    share = 1.0
    for group in ("true", "clear"):
        marks = [a["answer"] == "yes" for a in answers if a["group"] == group and a["answer"] != "can't tell"]
        share = share * sum(marks) / len(marks)
    left = sum(a["answer"] == "can't tell" for a in answers)
    yield None, "total", share, f"{left} left out as can't tell"
"""


@pytest.fixture
def judge(tmp_path, monkeypatch):
    """Puts a judge's file where judges are found, as adding one would."""
    place, names = tmp_path / "judges", []
    place.mkdir()
    # A file rewritten within a second at the same size would otherwise be loaded from its old bytecode.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setattr(judges, "__path__", [str(place), *judges.__path__])

    def add(source, name="stand_in"):
        (place / f"{name}.py").write_text(source)
        sys.modules.pop(f"evaluation.judges.{name}", None)
        names.append(name)
        return name

    yield add
    for name in names:
        sys.modules.pop(f"evaluation.judges.{name}", None)
        vars(judges).pop(name, None)


def command(tmp_path, *arguments) -> int:
    return main([str(argument) for argument in arguments], tmp_path / "scores", briefs=tmp_path / "briefs")


def copied(tmp_path, folder, name="stand_in") -> str:
    """What the brief tells the judge to copy."""
    run_id = json.loads((folder / "result.json").read_text())["run_id"]
    path = tmp_path / "briefs" / run_id / name / "instructions.md"
    return re.search(r'"brief": "([0-9a-f]+)"', path.read_text())[1] if path.is_file() else ""


def verdict(tmp_path, folder, answers, name="stand_in") -> int:
    path = tmp_path / "verdict.json"
    whole = {"brief": copied(tmp_path, folder, name), "answers": answers}
    path.write_text(answers if isinstance(answers, str) else json.dumps(whole))
    return command(tmp_path, "verdict", name, folder, path, "--model", "a-model")


def said(key, answer):
    return {"key": key, "answer": answer, "reason": "Because", "evidence": "T0"}


def per_result(true=("yes", "no"), clear=("yes", "yes"), worst="words"):
    return [said(f"true:{n}", v) for n, v in enumerate(true)] + [
        said(f"clear:{n}", v) for n, v in enumerate(clear)] + [said("worst", worst)]


def stored(tmp_path, run_id="run_1") -> dict:
    return {(s["name"], s["metadata"].get("key"), s["metadata"]["version"]): s
            for s in read_scores(run_id, tmp_path / "scores")}


def files(folder) -> dict:
    return {path.name: path.read_bytes() for path in folder.iterdir()}


def test_a_judge_goes_from_brief_to_open_and_its_verdict_survives_score(tmp_path, judge, capsys):
    judge(PLAIN)
    run = make_run(tmp_path / "run", [(KEY, GOOD)])
    before = files(run)

    assert command(tmp_path, "brief", "stand_in", run) == 0
    brief = tmp_path / "briefs" / "run_1" / "stand_in"
    assert sorted(path.name for path in brief.iterdir()) == ["instructions.md", "results.txt"]
    instructions = (brief / "instructions.md").read_text()
    assert instructions.startswith("Read the results.") and '"yes", "no", "can\'t tell"' in instructions
    assert 'key "right": Is it right?' in instructions and "run_1" not in instructions

    assert verdict(tmp_path, run, [said("right", "no")]) == 0
    [first] = read_scores("run_1", tmp_path / "scores")
    assert (first["name"], first["value"], first["dataType"], first["comment"]) == (
        "stand_in.right", "no", "CATEGORICAL", "Because")
    assert {key: first["metadata"][key] for key in ("scorer", "model", "evidence", "item", "point", "ask")} == {
        "scorer": "judge", "model": "a-model", "evidence": "T0", "item": None, "point": "results",
        "ask": "Is it right?"}
    assert len(first["metadata"]["brief_sha256"]) == 32 and files(run) == before

    assert command(tmp_path, "score", run) == 0
    assert stored(tmp_path)["stand_in.right", "right", 1] == first

    # Again at the same version replaces the answer, under the same ID and time. A new version is kept beside it.
    assert verdict(tmp_path, run, [said("right", "yes")]) == 0
    again = stored(tmp_path)["stand_in.right", "right", 1]
    assert (again["value"], again["id"], again["timestamp"]) == ("yes", first["id"], first["timestamp"])
    judge(PLAIN.replace("VERSION = 1", "VERSION = 2"))
    assert command(tmp_path, "brief", "stand_in", run) == 0
    assert verdict(tmp_path, run, [said("right", "can't tell")]) == 0
    assert {key: s["value"] for key, s in stored(tmp_path).items() if key[0] == "stand_in.right"} == {
        ("stand_in.right", "right", 1): "yes", ("stand_in.right", "right", 2): "can't tell"}

    capsys.readouterr()
    assert command(tmp_path, "open", run) == 0
    text = capsys.readouterr().out
    assert "Score from stand_in.right v2: Is it right?" in text and "CAN'T TELL" in text


def two_results(tmp_path):
    return make_run(tmp_path / "run", [(KEY, GOOD), (KEY, GOOD)])


def test_questions_come_from_the_run_and_share_a_name_by_kind(tmp_path, judge, capsys):
    judge(PER_RESULT)
    run = two_results(tmp_path)
    assert command(tmp_path, "brief", "stand_in", run) == 0
    instructions = (tmp_path / "briefs" / "run_1" / "stand_in" / "instructions.md").read_text()
    assert 'key "clear:1", about T1: Is it clear?' in instructions and "group" not in instructions

    assert verdict(tmp_path, run, per_result(clear=("yes", "can't tell"))) == 0
    assert [(s["name"], s["metadata"]["item"], s["value"], s["dataType"])
            for s in read_scores("run_1", tmp_path / "scores")] == [
        ("stand_in.true", "T0", "yes", "CATEGORICAL"), ("stand_in.clear", "T0", "yes", "CATEGORICAL"),
        ("stand_in.true", "T1", "no", "CATEGORICAL"), ("stand_in.clear", "T1", "can't tell", "CATEGORICAL"),
        ("stand_in.worst", None, "words", "CATEGORICAL"), ("stand_in.total", None, 0.5, "NUMERIC")]

    capsys.readouterr()
    assert command(tmp_path, "open", run) == 0
    text = capsys.readouterr().out
    assert "Score from stand_in.total v1" in text and "0.5" in text and "1 left out" in text
    assert text.count("Score from stand_in.true v1") == 1

    # The run now asks about one result. Nothing of the earlier answer is left.
    record = json.loads((run / "result.json").read_text())
    record["analysis_results"] = record["analysis_results"][:1]
    (run / "result.json").write_text(json.dumps(record))
    assert command(tmp_path, "brief", "stand_in", run) == 0
    assert verdict(tmp_path, run, per_result(true=("yes",), clear=("yes",))) == 0
    assert sorted(key[1] or "" for key in stored(tmp_path)) == ["", "clear:0", "true:0", "worst"]


def replaced(**change):
    return [{**per_result()[0], **change}, *per_result()[1:]]


@pytest.mark.parametrize("answers", [
    "not JSON", "[]", '{"answers": []}',
    '{"brief": "x", "answers": [], "answers": []}',  # a field given twice
    per_result()[:-1],  # a missing question
    [*per_result(), said("true:2", "yes")],  # an unknown question
    [*per_result(), said("total", 1)],  # the judge never gives a total
    [*per_result(), per_result()[0]],  # answered twice
    replaced(answer="maybe"), replaced(answer="words"), replaced(answer=True), replaced(answer=1),
    replaced(evidence=" "), replaced(extra=1), replaced(key=["true:0"]),
])
def test_an_unusable_verdict_stores_nothing(tmp_path, judge, capsys, answers):
    judge(PER_RESULT)
    run = two_results(tmp_path)
    assert command(tmp_path, "brief", "stand_in", run) == 0
    assert verdict(tmp_path, run, answers) == 1
    assert "Nothing stored" in capsys.readouterr().err and not (tmp_path / "scores").exists()


@pytest.mark.parametrize("allowed, good, bad", [("(0, 0.5, 1)", 0.5, ["0.5", 0.7, True, float("nan")])])
def test_numbers_are_stored_as_numbers(tmp_path, judge, allowed, good, bad):
    judge(PLAIN.replace('ANSWERS = ("yes", "no")', f"ANSWERS = {allowed}"))
    run = make_run(tmp_path / "run", [(KEY, GOOD)])
    assert command(tmp_path, "brief", "stand_in", run) == 0
    assert [verdict(tmp_path, run, [said("right", value)]) for value in bad] == [1] * len(bad)
    assert verdict(tmp_path, run, [said("right", good)]) == 0
    [kept] = read_scores("run_1", tmp_path / "scores")
    assert (kept["value"], kept["dataType"]) == (good, "NUMERIC")


def test_a_brief_that_is_missing_or_out_of_date_stores_nothing(tmp_path, judge, capsys):
    judge(PLAIN)
    run = make_run(tmp_path / "run", [(KEY, GOOD)])
    yes = [said("right", "yes")]
    assert verdict(tmp_path, run, yes) == 1
    assert command(tmp_path, "brief", "stand_in", run) == 0
    (run / "result.json").write_text((run / "result.json").read_text().replace('"T0"', '"Another"'))
    assert verdict(tmp_path, run, yes) == 1
    assert capsys.readouterr().err.count("missing or no longer matches") == 2 and not (tmp_path / "scores").exists()
    assert command(tmp_path, "brief", "stand_in", run) == 0  # written afresh
    assert verdict(tmp_path, run, yes) == 0


def test_a_verdict_given_on_another_brief_stores_nothing(tmp_path, judge, capsys):
    judge(PLAIN)
    judge(PLAIN, "other")
    # The same questions under the same keys: only what the judge copied tells the verdicts apart.
    first = make_run(tmp_path / "first", [(KEY, GOOD)])
    second = make_run(tmp_path / "second", [(KEY, GOOD)], "run_2")
    for name, run in (("stand_in", first), ("stand_in", second), ("other", first)):
        assert command(tmp_path, "brief", name, run) == 0
    assert verdict(tmp_path, first, [said("right", "yes")]) == 0
    given = tmp_path / "verdict.json"
    for name, run in (("stand_in", second), ("other", first)):
        assert command(tmp_path, "verdict", name, run, given, "--model", "a-model") == 1
    assert capsys.readouterr().err.count("given on another brief") == 2
    assert not (tmp_path / "scores" / "run_2.json").exists() and len(stored(tmp_path)) == 1


def test_an_evaluators_name_and_a_brief_that_names_the_run_are_refused(tmp_path, judge, capsys):
    run = make_run(tmp_path / "run", [(KEY, GOOD)])
    judge(PLAIN, "row_key")
    assert command(tmp_path, "brief", "row_key", run) == 1
    assert "an evaluator has that name" in capsys.readouterr().err
    judge(PLAIN.replace('"Read the results."', '"Run run_1."'))
    assert command(tmp_path, "brief", "stand_in", run) == 1
    assert "would name the run" in capsys.readouterr().err and not (tmp_path / "briefs").exists()


@pytest.mark.parametrize("public", [False, True])
def test_a_verdict_is_sent_only_for_a_private_run(tmp_path, judge, server, capsys, public):  # noqa: F811
    judge(PER_RESULT)
    server.observations = [observation(o.id, o.name, public=public) for o in whole_trace()]
    run = traced_run(tmp_path)
    answers = per_result(true=("yes",), clear=("yes",))
    assert command(tmp_path, "brief", "stand_in", run) == 0
    assert verdict(tmp_path, run, answers) == 0
    names = ["stand_in.clear", "stand_in.total", "stand_in.true", "stand_in.worst"]
    assert sorted(s.name for s in server.sent) == ([] if public else names)
    assert ("stay local" in capsys.readouterr().out) == public
    assert len(stored(tmp_path)) == 4

    # A total the judge's file no longer works out is removed from Langfuse as well.
    judge(PER_RESULT.replace('yield None, "total"', 'yield None, "share"'))
    assert verdict(tmp_path, run, answers) == 0
    assert len(server.deleted) == (0 if public else 1)
    assert sorted(s["name"] for s in stored(tmp_path).values()) == [
        "stand_in.clear", "stand_in.share", "stand_in.true", "stand_in.worst"]
