"""Scoring a sealed experiment's runs all alike, and judging them blind. The runs and the sealed plan are written
by hand, so no chain is run, and the judge is a stand-in. No model is called."""

import json
import re
from pathlib import Path

import pytest

from evaluation import series_scores
from evaluation.__main__ import main
from evaluation.evaluators import row_key
from evaluation.experiment import Plan, PlannedRun
from evaluation.scoring import read_scores, score
from evaluation.series import FAILED, FINISHED, LOST

from .test_judging import PLAIN, judge, said  # noqa: F401  (fixture)
from .test_scoring import GOOD, KEY, make_run

SETUPS = ("default", "no_guide")
NAMED = ("row_key", "stand_in")


class Experiment:
    """An experiment as sealed, with its journal: what the commands read of it, and nothing more."""

    def __init__(self, root: Path, monkeypatch, outcomes=(FINISHED,) * 4, evaluators=NAMED):
        self.root, self.runs, self.scores, self.briefs = root, root / "runs", root / "scores", root / "briefs"
        self.folder = root / "series" / "secret_experiment"
        self.folder.mkdir(parents=True)
        self.runs.mkdir()
        planned = tuple(PlannedRun("shop", "target", None, setup, repeat) for repeat in (1, 2) for setup in SETUPS)
        self.plan = Plan("secret_experiment", "?", "", "", "", 2.0, None, "page", "default", {}, evaluators, planned,
                         {}, (), (), {}, self.folder, "then")
        self.entries = []
        for place, outcome in enumerate(outcomes):
            self.add(place, outcome)
        monkeypatch.setattr(series_scores, "open_series", lambda *args, **kwargs: self.plan)

    def add(self, place: int, outcome: str) -> str:
        run_id = f"run_{len(self.entries)}"
        if outcome != LOST:
            folder = make_run(self.runs / run_id, [(KEY, GOOD)], run_id)
            if outcome == FAILED:
                record = json.loads((folder / "result.json").read_text())
                (folder / "result.json").write_text(json.dumps({**record, "status": "failed"}))
        self.entries.append({"place": place, "run_id": run_id, "limit_usd": 0.75, "outcome": outcome, "why": ""})
        (self.folder / "journal.json").write_text(json.dumps({"runs": self.entries}))
        return run_id

    def command(self, *arguments) -> int:
        return main([str(a) for a in arguments], self.scores, runs=self.runs, briefs=self.briefs,
                    series=self.root / "series", spending=self.root / "spending.json")

    def brief(self) -> dict[str, str]:
        """Writes the set, and returns which run each brief is of."""
        assert self.command("brief-experiment", "stand_in", "secret_experiment") == 0
        return self.blind()["briefs"]

    def blind(self) -> dict:
        return json.loads((self.folder / "blind-stand_in.json").read_text())

    def verdicts(self, answers="yes") -> Path:
        """A usable verdict for every brief of the set."""
        given = self.root / "verdicts"
        given.mkdir(exist_ok=True)
        for name in self.blind()["briefs"]:
            text = (Path(self.blind()["folder"]) / name / "instructions.md").read_text()
            token = re.search(r'"brief": "([0-9a-f]+)"', text)[1]
            (given / f"{name}.json").write_text(json.dumps({"brief": token, "answers": [said("right", answers)]}))
        return given

    def verdict(self, given: Path) -> int:
        return self.command("verdict-experiment", "stand_in", "secret_experiment", given, "--model", "a-model")

    def compared(self, method: str) -> list:
        found = series_scores.one_version(self.plan, self.runs, self.scores)
        return [one for one in found if one.method == method]


@pytest.fixture
def made(tmp_path, monkeypatch, judge):  # noqa: F811
    judge(PLAIN)
    return lambda *args, **kwargs: Experiment(tmp_path / "secret_place", monkeypatch, *args, **kwargs)


@pytest.mark.when("scoring is reworked (E4)")
def test_score_experiment_scores_each_ended_run_and_goes_on_past_a_failure(made, capsys):
    experiment = made((FINISHED, FAILED, LOST, FINISHED))
    (experiment.runs / "run_0" / "result.json").write_text("not JSON")

    assert experiment.command("score-experiment", "secret_experiment") == 1

    out = capsys.readouterr().out
    assert "not scored: ValueError" in out and "results  row_key v1: 1 answer(s)" in out
    assert "shop, default, repeat 2: not scored, as it was lost or has not ended" in out
    assert [bool(read_scores(f"run_{n}", experiment.scores)) for n in range(4)] == [False, True, False, True]
    make_run(experiment.root / "again", [(KEY, GOOD)], "run_0")
    (experiment.root / "again" / "result.json").replace(experiment.runs / "run_0" / "result.json")
    assert experiment.command("score-experiment", "secret_experiment") == 0


def test_one_version_and_why_a_run_has_no_score(made, monkeypatch):
    experiment = made((FINISHED, FINISHED, FINISHED))  # The fourth is not made.
    score(experiment.runs / "run_0", experiment.scores)
    with monkeypatch.context() as other:  # Another version of the evaluator, then today's again.
        other.setattr(row_key, "VERSION", 2)
        score(experiment.runs / "run_0", experiment.scores)
        score(experiment.runs / "run_1", experiment.scores)
    record = json.loads((experiment.runs / "run_2" / "result.json").read_text())
    (experiment.runs / "run_2" / "result.json").write_text(json.dumps({**record, "analysis_results": []}))

    found = experiment.compared("row_key")

    assert [(one.why, one.version, len(one.scores)) for one in found] == [
        (None, 1, 1), ("not scored", 1, 0), ("never reached", 1, 0), ("missing", 1, 0)]
    assert {s["metadata"]["version"] for s in read_scores("run_0", experiment.scores)
            if s["name"] == "row_key"} == {1, 2}
    assert found[0].scores[0]["metadata"]["version"] == 1 and not found[0].edited


def test_lost_inherited_edited_and_no_answer(made, monkeypatch):
    experiment = made((LOST, FINISHED, FINISHED, FINISHED))

    def part(run_id, **more):
        path = experiment.runs / run_id / "result.json"
        record = json.loads(path.read_text())
        path.write_text(json.dumps({**record, "part_run": {"start": "intake", "stop": "page", **more}}))

    part("run_1", start="results")
    part("run_2", edits=[{"sha256": "abc"}])
    score(experiment.runs / "run_2", experiment.scores)
    monkeypatch.setattr(row_key, "evaluate", lambda run: iter(()))
    score(experiment.runs / "run_3", experiment.scores)

    found = experiment.compared("row_key")

    assert [(one.why, one.edited, len(one.scores)) for one in found] == [
        ("lost", False, 0), ("inherited", False, 0), (None, True, 1), (None, False, 0)]
    assert found[2].scores[0]["name"] == "row_key [edited]"


def test_the_briefs_give_nothing_away(made, capsys):
    experiment = made((FINISHED, FINISHED, FINISHED, FINISHED))
    first = experiment.brief()
    old = Path(experiment.blind()["folder"])
    briefs = experiment.brief()

    assert not old.exists() and set(briefs.values()) == set(first.values()) and len(briefs) == 4
    paths = list(experiment.briefs.rglob("*"))
    told = ("secret", "run_", "default", "no_guide", "shop", "repeat")
    for path in paths:
        relative = path.relative_to(experiment.briefs).as_posix()
        assert not any(word in relative.lower() for word in told)
        assert path.stat().st_mtime == series_scores.BRIEF_TIME
        if path.is_file():
            assert not any(word in path.read_text().lower() for word in told)
    assert all(re.fullmatch("[0-9a-f]{16}", part) for name in briefs for part in (name,))
    assert sorted(path.name for path in Path(experiment.blind()["folder"]).iterdir()) == sorted(briefs)
    assert "run_" not in capsys.readouterr().out  # Nothing was left out, so no run is named.


@pytest.mark.when("judges are used on part-runs (E4)")
def test_runs_that_cant_be_judged_are_listed_and_not_waited_for(made, capsys):
    experiment = made((FINISHED, FAILED, LOST, FINISHED))
    record = experiment.runs / "run_3" / "result.json"
    record.write_text(record.read_text().replace('"T0"', '"run_3"'))  # Its brief would name the run.

    assert list(experiment.brief().values()) == ["run_0"]

    out = capsys.readouterr().out
    assert "shop, no_guide, repeat 1: it failed" in out and "it was lost" in out and "run_3:" in out
    assert experiment.verdict(experiment.verdicts()) == 0
    assert [one.why for one in experiment.compared("stand_in")] == [None, "never reached", "lost", "not scored"]


@pytest.mark.parametrize("fault", ["missing", "wrong", "swapped"])
def test_a_set_of_verdicts_that_isnt_all_usable_stores_nothing(made, capsys, fault):
    experiment = made()
    briefs = experiment.brief()
    given = experiment.verdicts()
    one, other = [given / f"{name}.json" for name in sorted(briefs)][:2]
    if fault == "missing":
        one.unlink()
    elif fault == "wrong":
        one.write_text(one.read_text().replace('"yes"', '"maybe"'))
    else:
        texts = one.read_text(), other.read_text()
        one.write_text(texts[1])
        other.write_text(texts[0])

    assert experiment.verdict(given) == 1

    error = capsys.readouterr().err
    assert "Nothing stored" in error and one.stem in error and "run_" not in error
    assert not experiment.scores.exists()


@pytest.mark.when("storing verdicts changes")
def test_no_judges_score_shows_until_all_are_in_and_a_cut_off_store_is_repaired(made, monkeypatch, capsys):
    experiment = made()
    experiment.brief()
    given = experiment.verdicts()
    real, stored = series_scores.store_verdict, []

    def cut_off(*args, keep, **kwargs):
        if keep and len(stored) == 2:
            raise KeyboardInterrupt
        found = real(*args, keep=keep, **kwargs)
        stored.extend([1] if keep else [])
        return found

    monkeypatch.setattr(series_scores, "store_verdict", cut_off)
    with pytest.raises(KeyboardInterrupt):
        experiment.verdict(given)
    half = experiment.compared("stand_in")
    assert sorted(one.why for one in half) == ["not all verdicts are in"] * 2 + ["not scored"] * 2
    assert not any(one.scores for one in half)

    monkeypatch.setattr(series_scores, "store_verdict", real)
    assert experiment.verdict(given) == 0

    whole = experiment.compared("stand_in")
    assert [(one.why, [s["value"] for s in one.scores]) for one in whole] == [(None, ["yes"])] * 4
    assert [len(read_scores(f"run_{n}", experiment.scores)) for n in range(4)] == [1] * 4
    assert "run_0: 1 score(s)" in capsys.readouterr().out


@pytest.mark.when("you judge before an experiment is finished")
def test_a_series_that_went_on_after_the_briefs_stores_nothing(made, capsys):
    experiment = made((FINISHED, FINISHED, FINISHED))
    experiment.brief()
    given = experiment.verdicts()
    experiment.add(3, FINISHED)

    assert experiment.verdict(given) == 1

    assert "have changed since the briefs were written" in capsys.readouterr().err
    assert not experiment.scores.exists()
