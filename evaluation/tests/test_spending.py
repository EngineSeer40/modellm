"""The running total of paid runs, with every agent a stand-in. No model is ever called."""

import json

import pytest

from evaluation import running, spending
from evaluation.__main__ import main
from evaluation.tests.test_run import NAME, forbidden, nothing_billed, only_run, stand_ins  # noqa: F401
from src import agents
from src.workspace import RunWorkspace

@pytest.fixture
def place(tmp_path):
    """Where a command keeps its runs, scores and total."""

    class Place:
        runs, scores, total = tmp_path / "runs", tmp_path / "scores", tmp_path / "spending.json"

        def command(self, *args, **more):
            return main(list(args), self.scores, self.runs, spending=self.total, **more)

        def entries(self):
            return json.loads(self.total.read_text())["runs"]

        def spent(self, usd):
            self.total.write_text(json.dumps({"runs": {"earlier": {"usd": usd}}}))

    return Place()


def test_each_paid_run_is_entered_at_its_limit_before_a_model_call_and_corrected_once(place, stand_ins, monkeypatch,
                                                                                       capsys):
    during = []
    conceptual = agents.conceptual

    def looking(*args, **kwargs):
        during.append(place.entries())
        return conceptual(*args, **kwargs)

    monkeypatch.setattr(agents, "conceptual", looking)
    assert place.command("run", NAME, "--paid", "--max-cost", "0.4") == 0
    text = capsys.readouterr().out
    record = only_run(place.runs)
    cost = record["runtime_budget"]["reported_estimated_cost_usd"]
    assert "USD 1.13 of the USD 10.00 guide, USD 8.87 left" in text and "WARNING" not in text
    assert [entry["usd"] for entry in during[0].values()] == [0.4]
    assert place.entries() == {record["run_id"]: {"usd": pytest.approx(cost), "counted_as": "its reported cost"}}

    # A part-run is added to it.
    source = place.runs / record["run_id"]
    assert place.command("part", str(source), "--from", "results", "--paid") == 0
    [first, second] = place.entries().values()
    assert 0 < second["usd"] < first["usd"]
    capsys.readouterr()
    assert place.command("run", NAME) == 0
    assert f"USD {1.13 + first['usd'] + second['usd']:.2f} of the USD 10.00 guide" in capsys.readouterr().out

    # Entered again, a run is still there once.
    with spending.counted(place.total, RunWorkspace(source.parent, record["run_id"]), 0.75):
        assert len(place.entries()) == 2
    assert len(place.entries()) == 2 and place.entries()[record["run_id"]]["usd"] == pytest.approx(cost)


@pytest.mark.when("the guide or its warning changes")
@pytest.mark.parametrize("command", ["run", "part"])
def test_a_step_that_could_pass_the_guide_says_so_and_still_runs(place, stand_ins, capsys, command):
    args = ["run", NAME]
    if command == "part":
        assert place.command("run", NAME, "--paid") == 0
        args = ["part", str(place.runs / only_run(place.runs)["run_id"]), "--from", "results"]
    place.spent(8.5)
    capsys.readouterr()

    for paid in ([], ["--paid"]):
        assert place.command(*args, *paid) == 0
        text = capsys.readouterr().out
        assert ("WARNING: this could take the total past the USD 10.00 guide: USD 9.63 spent and up to USD 0.75 "
                "more is USD 10.38.") in text
    assert "Running " in text and text.index("WARNING") < text.index("Running ")
    assert len(place.entries()) == 2

    # Over it already, and a limit that just reaches it is no warning.
    place.spent(9.5)
    assert place.command(*args, "--paid") == 0
    assert "USD 0.63 over it" in capsys.readouterr().out
    place.spent(8.12)
    assert "WARNING" not in spending.total_text(place.total, 0.75)


def record(**more):
    agent = {"estimated_cost_usd": 0.2}
    return {"status": "complete", "runtime_budget": {"internal_model_calls": 2, "usage_unknown": False,
                                                     "reported_estimated_cost_usd": 0.2},
            "usage": {"agents": [agent], "total": {"usage_status": "reported", "estimated_cost_usd": 0.2,
                                                   "model_calls": 2}}, **more}


def usage(status, cost, agent=0.2, calls=2):
    return {"agents": [{"estimated_cost_usd": agent}],
            "total": {"usage_status": status, "estimated_cost_usd": cost, "model_calls": calls}}


NO_CALL = {"agents": [], "total": {"usage_status": "unavailable", "estimated_cost_usd": None, "model_calls": 0}}
ZERO = {"internal_model_calls": 0, "usage_unknown": False, "reported_estimated_cost_usd": 0.0}


@pytest.mark.parametrize(("found", "usd"), [
    (record(), 0.2),
    (record(usage=usage("reported", None, agent=None)), 0.75),  # A model without a price.
    (record(usage=usage("partial", 0.2)), 0.75),
    (record(usage=usage("partial", 0.9, agent=0.9)), 0.9),  # What is known is above the limit.
    (record(usage=NO_CALL, runtime_budget=ZERO), 0.0),
    (None, 0.75),
])
def test_what_a_run_counts_as(tmp_path, found, usd):
    path = tmp_path / "result.json"
    if found is not None:
        path.write_text(json.dumps(found))
    assert spending.run_cost(path, 0.75)[0] == usd


@pytest.mark.when("the file's form changes")
def test_a_damaged_file_stops_a_paid_step_before_anything(place, monkeypatch, capsys):
    text = "{"
    monkeypatch.setattr(running, "run", forbidden)
    monkeypatch.setattr(running, "configure_langfuse", forbidden)
    place.total.write_text(text)
    for paid in ([], ["--paid"]):
        assert place.command("run", NAME, *paid) == 1
        assert f"The running total in {place.total} can't be read" in capsys.readouterr().err
    assert place.total.read_text() == text and not place.runs.exists()
