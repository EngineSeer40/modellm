"""Every check and judge says what it rests on, and every score keeps it. No model is called."""

import sys
import types

import pytest
import yaml

from evaluation.__main__ import main
from evaluation.scoring import (LONGEST_METADATA, SOURCE_FIELDS, load_evaluators, load_method, load_sources,
                                read_scores, score)
from evaluation.tracing import _payload

from .test_judging import PLAIN, command, judge, said, verdict  # noqa: F401  (fixture)
from .test_scoring import GOOD, KEY, OWN, make_run

JADE = {"sources": {"jade": {"takes": "Yes/no questions", "use": "adapted"}}, "own": "Which facts are asked."}
OWN_LINE = 'METHOD = {"sources": {}, "own": "A stand-in judge for a test."}'


def stand_in(monkeypatch, tmp_path, method, version=1, evaluate=lambda run: [("a", "pass", "why")]):
    module = types.SimpleNamespace(VERSION=version, QUESTION="?", evaluate=evaluate)
    if method is not None:
        module.METHOD = method
    monkeypatch.setitem(sys.modules, "evaluation.evaluators.stand_in", module)
    config = tmp_path / "evaluators.yaml"
    config.write_text("results: [stand_in]\n")
    return config


def jade(**change):
    return {**JADE, "sources": {"jade": {**JADE["sources"]["jade"], **change}}}


@pytest.mark.parametrize("method, why", [
    (None, "doesn't declare its method"),
    ({"sources": {}}, "doesn't declare its method"),
    ({"sources": {}, "own": " "}, "says so in words"),
    ({"sources": {"nobody": {"takes": "x", "use": "adapted"}}, "own": ""}, "unknown source 'nobody'"),
    (jade(use="inspired by"), "one of as published, adapted"),
    (jade(takes=""), "needs what it 'takes'"),
])
def test_a_method_without_a_usable_declaration_is_refused(tmp_path, monkeypatch, method, why):
    config = stand_in(monkeypatch, tmp_path, method)
    with pytest.raises(ValueError, match=why):
        load_evaluators(config)


def test_a_judge_without_a_declaration_is_refused(tmp_path, judge, capsys):  # noqa: F811
    judge(PLAIN.replace(OWN_LINE, ""))
    assert command(tmp_path, "brief", "stand_in", make_run(tmp_path / "run", [(KEY, GOOD)])) == 1
    assert "doesn't declare its method" in capsys.readouterr().err and not (tmp_path / "briefs").exists()


def test_metadata_that_langfuse_would_cut_is_refused(tmp_path, monkeypatch):
    config = stand_in(monkeypatch, tmp_path, JADE)
    long = {"jade": {**load_sources()["jade"], "version": "v" * LONGEST_METADATA}}
    monkeypatch.setattr("evaluation.scoring.load_sources", lambda: long)
    with pytest.raises(ValueError, match="source_jade"):
        load_evaluators(config)


def test_a_score_names_the_exact_version_and_keeps_the_declaration(tmp_path, monkeypatch, capsys):
    answers = [("a", "pass", "why"), ("b", "fail", "why")]
    config = stand_in(monkeypatch, tmp_path, JADE, evaluate=lambda run: answers)
    run = make_run(tmp_path / "run", [(KEY, GOOD)])
    scores = tmp_path / "scores"
    first, second = score(run, scores, config)[0]

    named = {"method": "stand_in", "source_jade": "arXiv:2602.06486v4, adapted", "own_choices": "yes"}
    for one in (first, second):
        assert {key: one["metadata"][key] for key in named} == named and one["metadata"]["version"] == 1
        assert all(len(value) <= LONGEST_METADATA for value in one["metadata"].values() if isinstance(value, str))
    # The whole declaration is in the file once, and isn't sent.
    assert read_scores("run_1", scores) == [first, second] and "declaration" not in second
    assert first["declaration"] == {
        "method": "stand_in", "version": 1, "own": "Which facts are asked.",
        "sources": {"jade": {"version": "arXiv:2602.06486v4", "takes": "Yes/no questions", "use": "adapted"}}}
    assert "declaration" not in _payload(first, trace_id="t").dict()

    assert main(["open", str(run)], scores) == 0
    said_once = "Sources of stand_in: jade arXiv:2602.06486v4, adapted; and our own choices"
    assert capsys.readouterr().out.count(said_once) == 1


def test_an_error_names_its_method_and_older_scores_get_their_sources(tmp_path, monkeypatch, capsys):
    run = make_run(tmp_path / "run", [(KEY, GOOD)])
    scores = tmp_path / "scores"
    [new], _, _ = score(run, scores, stand_in(monkeypatch, tmp_path, OWN))
    assert new["metadata"]["sources"] == "none, no published method" and new["metadata"]["own_choices"] == "yes"

    # As it was stored before sources: still read and shown, and scoring again adds them under the same ID and time.
    old = {key: value for key, value in new.items() if key != "declaration"}
    old["metadata"] = {key: value for key, value in new["metadata"].items()
                       if key not in ("method", "sources", "own_choices")}
    old["timestamp"] = "2026-01-01T00:00:00+00:00"
    (scores / "run_1.json").write_text(__import__("json").dumps([old]))
    assert main(["open", str(run)], scores) == 0
    assert "Sources: not recorded with this score" in capsys.readouterr().out
    [again], _, _ = score(run, scores, stand_in(monkeypatch, tmp_path, OWN))
    assert (again["id"], again["timestamp"]) == (old["id"], old["timestamp"])
    assert again["metadata"]["method"] == "stand_in" and again["declaration"]["own"] == OWN["own"]

    def crash(run):
        raise RuntimeError("broken")

    [error], _, _ = score(run, scores, stand_in(monkeypatch, tmp_path, JADE, evaluate=crash))
    assert error["value"] == "error" and error["metadata"]["source_jade"] == "arXiv:2602.06486v4, adapted"
    assert error["declaration"]["sources"]["jade"]["takes"] == "Yes/no questions"


def test_every_part_of_a_judges_answer_names_its_method(tmp_path, judge):  # noqa: F811
    totals = '\n\ndef totals(answers):\n    yield None, "total", 1.0, "all"\n'
    judge(PLAIN.replace(OWN_LINE, f"METHOD = {JADE!r}") + totals)
    run = make_run(tmp_path / "run", [(KEY, GOOD)])
    assert command(tmp_path, "brief", "stand_in", run) == 0
    assert verdict(tmp_path, run, [said("right", "yes")]) == 0
    part, total = read_scores("run_1", tmp_path / "scores")
    assert [s["metadata"]["source_jade"] for s in (part, total)] == ["arXiv:2602.06486v4, adapted"] * 2
    assert part["declaration"]["method"] == "stand_in" and "declaration" not in total


@pytest.mark.parametrize("change", [{"version": ""}, {"extra": "x"}, {"key": "jade"}])
def test_a_source_that_is_incomplete_or_listed_twice_is_refused(tmp_path, change):
    whole = {field: "x" for field in SOURCE_FIELDS}
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump([{**whole, "key": "jade"}, {**whole, "key": "other", **change}]))
    with pytest.raises(ValueError, match="sources.yaml"):
        load_sources(path)


def test_the_attached_checks_declare_their_method_as_our_own():
    methods = [load_method(name, module) for _, name, module in load_evaluators()]
    assert methods and all(not method["sources"] and "No published method" in method["own"]
                                     for method in methods)
    for source in load_sources().values():
        assert source["version"].startswith(("arXiv:", "read "))
