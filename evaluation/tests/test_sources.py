"""Every check and judge says what it rests on, and every score keeps it. No model is called."""

import sys
import types

import pytest

from evaluation.__main__ import main
from evaluation.scoring import LONGEST_METADATA, load_evaluators, read_scores, score
from evaluation.tracing import _payload

from .test_scoring import GOOD, KEY, make_run

JADE = {"sources": {"jade": {"takes": "Yes/no questions", "use": "adapted"}}, "own": "Which facts are asked."}


def stand_in(monkeypatch, tmp_path, method, version=1, evaluate=lambda run: [("a", "pass", "why")]):
    module = types.SimpleNamespace(VERSION=version, QUESTION="?", evaluate=evaluate)
    if method is not None:
        module.METHOD = method
    monkeypatch.setitem(sys.modules, "evaluation.evaluators.stand_in", module)
    config = tmp_path / "evaluators.yaml"
    config.write_text("results: [stand_in]\n")
    return config


@pytest.mark.parametrize("method, why", [
    (None, "doesn't declare its method"),
    ({"sources": {"nobody": {"takes": "x", "use": "adapted"}}, "own": ""}, "unknown source 'nobody'")])
def test_a_method_without_a_usable_declaration_is_refused(tmp_path, monkeypatch, method, why):
    config = stand_in(monkeypatch, tmp_path, method)
    with pytest.raises(ValueError, match=why):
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
