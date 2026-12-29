"""A run as a Langfuse experiment. The SDK is real, spans stay in memory, and its server is a stand-in.

No model is called and nothing leaves the machine.
"""

import json
import os
import signal
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import langfuse
import pytest
from langfuse._client.attributes import LangfuseOtelSpanAttributes as Attribute
from langfuse.api import Dataset, DatasetItem, NotFoundError, ObservationV2
from langfuse.api.scores import ScoreSubjectV3_Observation, ScoreV3_Categorical
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from evaluation import running, scoring, tracing
from evaluation.__main__ import main
from evaluation.case import load_case
from evaluation.scoring import read_scores
from src import agents, telemetry

from .test_run import NAME, forbidden, nothing_billed, only_run, stand_ins  # noqa: F401  (fixtures)
from .test_scoring import GOOD, KEY, OWN, make_run

ITEM = f"factflow-cases-{NAME}"


@pytest.fixture
def starts(monkeypatch):
    """Every start of the paid run, with the thread it was started on."""
    seen, real = [], running.run

    def counted(*args, **kwargs):
        seen.append(threading.current_thread())
        return real(*args, **kwargs)

    monkeypatch.setattr(running, "run", counted)
    return seen


def keys(monkeypatch, url="http://127.0.0.1:9"):
    monkeypatch.setenv("MODELLM_LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_BASE_URL", url)
    # The SDK keeps one set of resources for each public key, so each test has its own.
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", f"pk-lf-{uuid4().hex}")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-stand-in")


@pytest.fixture
def sdk(monkeypatch):
    """The real client, made by the app's own set-up. Only its exporter and its server are replaced."""
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    server = SimpleNamespace(exporter=exporter, datasets=set(), items={}, sent=[], clients=[])
    real, now = langfuse.Langfuse, datetime.now(timezone.utc)
    server.scores, server.returned = {}, []
    monkeypatch.setattr(tracing, "WAIT_SECONDS", 0)

    def observations(*, trace_id, **kwargs):
        """The spans the app and the runner made, as Langfuse would give them back."""
        given = []
        for span in exporter.get_finished_spans():
            if f"{span.context.trace_id:032x}" != trace_id:
                continue
            one = observation(
                f"{span.context.span_id:016x}", span.name, span.parent and f"{span.parent.span_id:016x}",
                **{key.removeprefix("modellm."): value for key, value in span.attributes.items()
                   if key.startswith("modellm.")})
            # The server also returns what the SDK set on its own scope, the public key among it.
            one.metadata.update({f"scope.attributes.{key}": value
                                 for key, value in (span.instrumentation_scope.attributes or {}).items()})
            server.returned += [one.metadata.get("scope.attributes.public_key")]
            given.append(one)
        return page(given)

    def get_dataset(dataset_name, **kwargs):
        name = dataset_name
        if name not in server.datasets:
            raise NotFoundError(body="no such dataset")
        return Dataset(id=f"id-{name}", name=name, metadata=None, project_id="project", created_at=now,
                       updated_at=now)

    def create_dataset(*, name, **kwargs):
        server.sent.append(("dataset", name))
        server.datasets.add(name)
        return get_dataset(name)

    def list_items(**kwargs):
        return SimpleNamespace(data=list(server.items.values()), meta=SimpleNamespace(total_pages=1))

    def create_item(*, dataset_name, id, input, expected_output, metadata, **kwargs):
        server.sent.append(("item", id, input, expected_output, metadata))
        server.items[id] = DatasetItem(
            id=id, status="ACTIVE", input=input, expected_output=expected_output, metadata=metadata,
            dataset_id=f"id-{dataset_name}", dataset_name=dataset_name, created_at=now, updated_at=now,
            media_references=[])
        return server.items[id]

    def client(**kwargs):
        made = real(**kwargs, span_exporter=exporter)
        server.clients.append(made)
        monkeypatch.setattr(made.api.projects, "get", lambda **k: SimpleNamespace(data=[SimpleNamespace(id="demo")]))
        monkeypatch.setattr(made.api.datasets, "get", get_dataset)
        monkeypatch.setattr(made.api.datasets, "create", create_dataset)
        monkeypatch.setattr(made.api.dataset_items, "list", list_items)
        monkeypatch.setattr(made.api.dataset_items, "create", create_item)
        monkeypatch.setattr(made.api.observations, "get_many", observations)
        monkeypatch.setattr(made.api.scores, "get_many", lambda **k: page([]))
        monkeypatch.setattr(made.api.scores, "create",
                            lambda *, request, **k: server.scores.update({score.id: score for score in request}))
        return made

    keys(monkeypatch)
    monkeypatch.setattr(langfuse, "Langfuse", client)
    yield server
    for made in server.clients:
        made.shutdown()
    provider.shutdown()


def stand_in_client(monkeypatch, **methods):
    """In place of the client altogether, for what the real runner can't be made to do."""
    item = SimpleNamespace(id=ITEM)
    client = SimpleNamespace(**{
        "get_dataset": lambda name: SimpleNamespace(items=[]), "create_dataset_item": lambda **k: item,
        "get_trace_url": lambda **k: None, "set_current_trace_as_public": forbidden,
        "run_experiment": forbidden, **methods})
    monkeypatch.setattr(telemetry, "_langfuse_client", client)
    monkeypatch.setattr(running, "configure_langfuse", lambda: None)


def paid(tmp_path, *more):
    return main(["run", NAME, "--paid", *more], tmp_path / "scores", tmp_path / "runs")


def evaluation_record(tmp_path):
    [path] = (tmp_path / "runs").glob("2*/evaluation.json")
    return json.loads(path.read_text())


def no_thread_left():
    return not [thread for thread in threading.enumerate() if thread.name == "evaluation-experiment"]


def test_a_run_goes_through_the_runner_as_an_experiment(tmp_path, stand_ins, starts, sdk, capsys):
    assert paid(tmp_path) == 0
    text = capsys.readouterr().out
    record, was, case = only_run(tmp_path / "runs"), evaluation_record(tmp_path), load_case(NAME)
    name = f"{NAME} {record['run_id']}"
    assert starts == [threading.main_thread()] and no_thread_left()
    assert was["experiment"] == name and f"Langfuse experiment: {name}" in text
    assert "No Langfuse experiment" not in text and "not run again" not in text

    # The case went as one item: what it is, never what its files hold.
    [dataset, item] = sdk.sent
    assert dataset == ("dataset", "factflow-cases")
    _, item_id, sent_input, expected, labels = item
    assert item_id == ITEM and sent_input == {"request": case.request, "files": was["case"]["files"]}
    assert expected == case.facts and labels["data_level"] == "D1" and labels["set"] == case.set
    assert all(path.read_text().splitlines()[1] not in json.dumps(item) for path in case.files)

    # One trace: the runner's item, then the app's workflow beneath it, both part of the experiment.
    spans = sdk.exporter.get_finished_spans()
    by_id = {span.context.span_id: span for span in spans}
    [workflow] = [span for span in spans if span.name == "modellm.workflow"]
    [task] = [span for span in spans if span.name == "experiment-item-task"]
    assert by_id[workflow.parent.span_id] is task and workflow.context.trace_id == task.context.trace_id
    assert workflow.attributes[Attribute.EXPERIMENT_NAME] == name
    assert workflow.attributes[Attribute.EXPERIMENT_ITEM_ID] == ITEM
    assert not any(span.attributes.get("langfuse.trace.public") for span in spans)
    metadata = json.loads(workflow.attributes[Attribute.EXPERIMENT_METADATA])
    assert metadata["commit"] == was["commit"] and metadata["model_id"] == was["setup"]["models"]["model_id"]
    assert (metadata["setup"], metadata["patch"] == "yes") == ("default", bool(was["patch"]))
    assert {"contract_version", "setup_sha256", "plotting_model_id"} <= set(metadata)
    assert all(isinstance(value, str) and len(value) <= tracing.MAX_VALUE for value in metadata.values())

    # An unchanged case isn't sent again; a changed one is. A given name is the experiment's name.
    for n, (name, sends) in enumerate((("series one", 0), ("series two", 1)), 1):
        if sends:
            sdk.items[ITEM] = sdk.items[ITEM].model_copy(update={"metadata": {"data_level": "D2"}})
        before = len(sdk.sent)
        assert paid(tmp_path / str(n), "--experiment", name) == 0
        assert len(sdk.sent) == before + sends and evaluation_record(tmp_path / str(n))["experiment"] == name
    assert len(starts) == 3

    # Each run's scores went on the item's step, privately, and a copy was kept beside them.
    [score] = [s for s in read_scores(record["run_id"], tmp_path / "scores") if s["name"] == "row_key"]
    sent = sdk.scores[score["id"]]
    assert (sent.observation_id, sent.value) == (f"{task.context.span_id:016x}", score["value"])
    assert record["langfuse_trace_url"].endswith(sent.trace_id)
    saved = (tmp_path / "traces" / f"{record['run_id']}.json").read_text()
    copy = json.loads(saved)
    key = os.environ["LANGFUSE_PUBLIC_KEY"]
    assert key in sdk.returned and key not in saved and "scope.attributes.public_key" not in saved
    assert {"experiment-item-task", "modellm.workflow"} <= {o["name"] for o in copy["observations"]}
    assert "Sent to Langfuse: 4 score(s)." in text and "trace copy is incomplete" in text


def test_what_a_setup_changes_reaches_the_experiment_with_the_sdk(tmp_path, stand_ins, starts, sdk, capsys):
    (tmp_path / "other.yaml").write_text("agents: {analyst: {turn_limit: 9}}\ngates: {plan_check: no_retry}\n")

    assert main(["run", NAME, "--setup", "other", "--paid"], tmp_path / "scores", tmp_path / "runs",
                setups=tmp_path) == 0
    assert "No Langfuse experiment" not in capsys.readouterr().out and len(starts) == 1
    [workflow] = [span for span in sdk.exporter.get_finished_spans() if span.name == "modellm.workflow"]
    metadata = json.loads(workflow.attributes[Attribute.EXPERIMENT_METADATA])
    assert (metadata["setup"], metadata["analyst.turn_limit"]) == ("other", "9")
    assert metadata["gates.plan_check"] == "no_retry"
    assert metadata["setup_sha256"] == evaluation_record(tmp_path)["setup"]["sha256"]
    assert not any(span.attributes.get("langfuse.trace.public") for span in sdk.exporter.get_finished_spans())


def test_langfuse_unreachable_before_the_start_runs_once_without_it(tmp_path, stand_ins, starts, monkeypatch,
                                                                    capsys):
    keys(monkeypatch)  # The real client and server calls, to a port where nothing listens.
    real = langfuse.Langfuse
    monkeypatch.setattr(langfuse, "Langfuse", lambda **k: real(**k, span_exporter=InMemorySpanExporter()))
    began = time.monotonic()

    assert paid(tmp_path) == 0
    text = capsys.readouterr().out
    assert len(starts) == 1 and no_thread_left() and time.monotonic() - began < 30
    assert text.index("No Langfuse experiment for this run:") < text.index("loading data")
    assert evaluation_record(tmp_path)["experiment"] is None and "Status: complete" in text
    telemetry._langfuse_client.shutdown()


def test_a_wait_that_runs_out_leaves_the_late_thread_unable_to_start(tmp_path, stand_ins, starts, monkeypatch,
                                                                     capsys):
    release = threading.Event()

    def slow(name):
        release.wait(30)
        return SimpleNamespace(items=[])

    stand_in_client(monkeypatch, get_dataset=slow)  # run_experiment is forbidden.
    monkeypatch.setattr(tracing, "PREPARE_SECONDS", 0.1)
    monkeypatch.setattr(tracing, "LEAVE_SECONDS", 0.1)

    assert paid(tmp_path) == 0
    assert "no answer within 0.1 seconds" in capsys.readouterr().out
    release.set()
    for thread in threading.enumerate():
        if thread.name == "evaluation-experiment":
            thread.join(5)
    assert len(starts) == 1 and no_thread_left()


@pytest.mark.parametrize("fault", ["raises", "returns nothing", "calls the task twice"])
def test_a_fault_after_the_start_never_starts_a_second_run(tmp_path, stand_ins, starts, monkeypatch, capsys, fault):
    def run_experiment(*, data, task, **kwargs):
        for _ in range(2 if fault == "calls the task twice" else 1):
            task(item=data[0])
        if fault == "raises":
            raise RuntimeError("planted")
        return SimpleNamespace(item_results=[] if fault == "returns nothing" else [1])

    stand_in_client(monkeypatch, run_experiment=run_experiment)

    assert paid(tmp_path) == 0
    text = capsys.readouterr().out
    assert len(starts) == 1 and no_thread_left()
    assert ("It was not run again" in text) == (fault != "calls the task twice")
    assert "Status: complete" in text and list((tmp_path / "scores").glob("*.json"))


def test_the_real_runner_failing_after_the_run_is_reported(tmp_path, stand_ins, starts, sdk, monkeypatch, capsys):
    def broken():
        raise RuntimeError("planted flush failure")

    real = langfuse.Langfuse

    def client(**kwargs):
        made = real(**kwargs)
        monkeypatch.setattr(made, "flush", broken)
        return made

    monkeypatch.setattr(langfuse, "Langfuse", client)

    assert paid(tmp_path) == 0
    text = capsys.readouterr().out
    assert len(starts) == 1 and "It was not run again. RuntimeError: planted flush failure" in text
    assert "Status: complete" in text


def test_the_guard_refuses_a_second_start():
    calls = []
    start = running.StartOnce(lambda: calls.append(1))
    start()
    with pytest.raises(RuntimeError, match="already been started"):
        start()
    assert calls == [1]


def test_a_failed_run_is_still_scored_and_opened(tmp_path, stand_ins, starts, sdk, monkeypatch, capsys):
    scored, real = [], running.score
    monkeypatch.setattr(running, "score", lambda *a, **k: scored.append(a) or real(*a, **k))
    monkeypatch.setattr(agents, "analyse", forbidden)

    assert paid(tmp_path) == 1
    text = capsys.readouterr().out
    assert len(starts) == 1 and len(scored) == 1 and no_thread_left()
    assert "Status: failed" in text and "not run again" not in text

    # An exception from the run itself reaches the user as it is.
    error = OSError("planted: the disk is full")

    def broken(*args, **kwargs):
        starts.append("broken")
        raise error

    monkeypatch.setattr(running, "run", broken)
    with pytest.raises(OSError) as raised:
        paid(tmp_path / "second")
    assert raised.value is error and starts[1:] == ["broken"] and no_thread_left()


def test_ctrl_c_stops_the_run_before_the_next_model_call(tmp_path, stand_ins, starts, sdk, monkeypatch, capsys):
    calls = []

    def interrupted(*args, **kwargs):
        calls.append("conceptual")
        main_thread = threading.main_thread()
        assert threading.current_thread() is main_thread
        threading.Timer(0.1, signal.pthread_kill, (main_thread.ident, signal.SIGINT)).start()
        time.sleep(30)  # A model call in progress.

    monkeypatch.setattr(agents, "conceptual", interrupted)
    monkeypatch.setattr(agents, "implement", lambda *a, **k: calls.append("implement"))
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    began = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            paid(tmp_path)
    finally:
        signal.signal(signal.SIGINT, previous)
    assert time.monotonic() - began < 15
    assert "Langfuse experiment: " in capsys.readouterr().out  # It was inside the runner when interrupted.
    assert calls == ["conceptual"] and len(starts) == 1 and no_thread_left()


TRACE = "a" * 32
NOW = datetime(2026, 12, 29, tzinfo=timezone.utc)


def page(data):
    return SimpleNamespace(data=data, meta=SimpleNamespace(cursor=None))


def observation(identity, name, parent=None, public=False, **modellm):
    return ObservationV2(
        id=identity, trace_id=TRACE, name=name, parent_observation_id=parent, public=public, start_time=NOW,
        end_time=NOW, project_id="project", type="SPAN", input="what it was given", output="what it gave",
        metadata={f"attributes.modellm.{key}": str(value) for key, value in modellm.items()})


def stored_score(identity, source="API", metadata=None, value="pass", observation_id="item", name=None,
                 timestamp=NOW):
    return ScoreV3_Categorical(
        id=identity, project_id="project", name=name or identity, value=value, source=source, timestamp=timestamp,
        environment="default", created_at=NOW, updated_at=NOW, comment="said", metadata=metadata,
        subject=ScoreSubjectV3_Observation(id=observation_id, trace_id=TRACE))


def answered(identity, name="row_key", point="results", version=1, **more):
    """A score this evaluation made earlier, as Langfuse holds it."""
    metadata = {"run": "run_1", "scorer": "code", "point": point, "version": version}
    return stored_score(identity, name=name, metadata=metadata, **more)


def whole_trace():
    """A dbt run with a rejected attempt, as the item of an experiment."""
    dbt = "generating dbt models"
    return [
        observation("root", "experiment-item-run"), observation("item", "experiment-item-task", "root"),
        observation("flow", "modellm.workflow", "item"),
        observation("first", dbt, "flow", stage=dbt, attempt=1),
        observation("second", dbt, "flow", stage=dbt, attempt=2),
        observation("call", f"invoke_agent {dbt}", "second", stage=dbt, attempt=2, call_id="c1"),
    ]


@pytest.fixture
def server(monkeypatch):
    """In place of Langfuse, for a run that has already happened."""
    held = SimpleNamespace(observations=whole_trace(), scores={}, sent=[], deleted=[], refuse=False)

    def create(*, request, **kwargs):
        if held.refuse:
            raise RuntimeError("planted: no connection")
        held.sent += request
        for score in request:
            held.scores[score.id] = stored_score(score.id, metadata=score.metadata, value=str(score.value),
                                                 observation_id=score.observation_id or "none",
                                                 name=score.name, timestamp=score.timestamp)

    def delete(identity, **kwargs):
        held.deleted.append(identity)
        del held.scores[identity]

    monkeypatch.setattr(telemetry, "_langfuse_client", SimpleNamespace(api=SimpleNamespace(
        observations=SimpleNamespace(get_many=lambda **k: page(held.observations)),
        scores=SimpleNamespace(get_many=lambda **k: page(list(held.scores.values())), create=create,
                               delete=delete))))
    return held


def traced_run(tmp_path, experiment="series", run_id="run_1"):
    folder = make_run(tmp_path / run_id, [(KEY, GOOD)], run_id)
    record = json.loads((folder / "result.json").read_text())
    record["langfuse_trace_url"] = f"https://example.invalid/project/p/traces/{TRACE}"
    record["events"] = [{"kind": "model_call", "detail": {"call_id": "c1", "status": "started"}}]
    (folder / "result.json").write_text(json.dumps(record))
    if experiment:
        case = {"facts": {}}
        (folder / "evaluation.json").write_text(json.dumps({"experiment": experiment, "case": case}))
    return folder


def about_dbt(monkeypatch, attempt=1, data_type=None, value=True):
    """An evaluator that names the dbt engineer and an attempt."""
    module = SimpleNamespace(VERSION=1, METHOD=OWN, QUESTION="Was it right?", DATA_TYPE=data_type,
                             evaluate=lambda run: [("item", value, "why", {"agent": "dbt engineer",
                                                                          "attempt": attempt})])
    monkeypatch.setattr(scoring, "load_evaluators", lambda config: [("results", "named", module)])


def rescore(tmp_path, folder):
    return main(["score", str(folder)], tmp_path / "scores")


def copy_of(tmp_path, run_id="run_1"):
    return json.loads((tmp_path / "traces" / f"{run_id}.json").read_text())


def test_a_score_goes_on_the_item_and_on_the_named_attempt(tmp_path, server, monkeypatch, capsys):
    folder = traced_run(tmp_path)
    record = (folder / "result.json").read_bytes()
    about_dbt(monkeypatch)
    assert rescore(tmp_path, folder) == 0
    item, step = server.sent
    assert (item.observation_id, step.observation_id) == ("item", "first") and item.id != step.id
    assert (item.value, step.value, item.data_type) == (1, 1, "BOOLEAN")
    [local] = read_scores("run_1", tmp_path / "scores")
    assert local["id"] == item.id and local["value"] is True
    assert copy_of(tmp_path)["complete"] and copy_of(tmp_path)["observations"][0]["input"] == "what it was given"

    # Again: the same IDs and times, so that Langfuse updates them, and nothing is deleted.
    monkeypatch.setattr(scoring, "datetime", SimpleNamespace(now=lambda zone: datetime(2027, 1, 9, tzinfo=zone)))
    assert rescore(tmp_path, folder) == 0
    assert [(s.id, s.timestamp) for s in server.sent[2:]] == [(s.id, s.timestamp) for s in (item, step)]
    assert server.deleted == []

    # An attempt the trace doesn't have: said, and the score stays on the item. A word is never a number.
    server.sent.clear()
    about_dbt(monkeypatch, attempt=7, data_type="NUMERIC", value="can't tell")
    capsys.readouterr()
    assert rescore(tmp_path, folder) == 0
    assert "No step for dbt engineer attempt 7" in capsys.readouterr().out
    assert [(s.observation_id, s.data_type) for s in server.sent] == [("item", "CATEGORICAL")]


def test_without_an_experiment_the_scores_go_on_the_workflow(tmp_path, server):
    server.observations = [o for o in whole_trace() if not o.name.startswith("experiment")]
    folder = traced_run(tmp_path, experiment=None)
    assert rescore(tmp_path, folder) == 0
    assert [s.observation_id for s in server.sent] == ["flow"] and copy_of(tmp_path)["complete"]

    # An experiment whose item hasn't arrived gets nothing on the workflow instead.
    server.sent.clear()
    assert rescore(tmp_path, traced_run(tmp_path, run_id="run_2")) == 0
    assert server.sent == []


def test_a_persons_score_survives_scoring_again_and_is_shown(tmp_path, server, capsys):
    folder = traced_run(tmp_path)
    server.scores["mine"] = stored_score("mine", source="ANNOTATION", value="wrong total", observation_id="second")
    assert rescore(tmp_path, folder) == 0
    del server.scores["mine"]  # As after the 30 days Langfuse keeps it.
    assert rescore(tmp_path, folder) == 0
    assert [s["id"] for s in read_scores("run_1", tmp_path / "scores") if s["source"] == "ANNOTATION"] == ["mine"]
    assert "mine" not in [s.id for s in server.sent] and server.deleted == []
    capsys.readouterr()
    assert main(["open", str(folder)], tmp_path / "scores") == 0
    text = capsys.readouterr().out
    assert "Score from a person: mine" in text and "WRONG TOTAL" in text and "dbt engineer, attempt 2" in text


def test_only_our_own_dropped_scores_are_deleted(tmp_path, server, monkeypatch):
    folder = traced_run(tmp_path)
    ours = {"run": "run_1", "scorer": "code", "point": "results", "version": 1}
    server.scores = {score.id: score for score in (
        answered("stale"),
        stored_score("person", source="ANNOTATION", metadata=ours, name="row_key"),
        stored_score("judge", source="EVAL", metadata=ours, name="row_key"),
        stored_score("another run", metadata={**ours, "run": "run_0"}, name="row_key"),
        stored_score("no scorer", metadata={key: ours[key] for key in ("run", "point", "version")}, name="row_key"),
        stored_score("no metadata"))}

    # A local file that can't be read, or isn't there, is no reason to delete anything.
    path = tmp_path / "scores" / "run_1.json"
    path.parent.mkdir()
    path.write_text("not JSON")
    assert rescore(tmp_path, folder) == 1
    lines = tracing.keep_in_step(folder, tmp_path / "scores")
    assert "couldn't be read" in " ".join(lines) and server.deleted == [] and server.sent == []
    path.unlink()
    tracing.keep_in_step(folder, tmp_path / "scores")
    assert server.deleted == []

    path.unlink(missing_ok=True)
    assert rescore(tmp_path, folder) == 0
    assert server.deleted == ["stale"]
    assert "stale" not in [s["id"] for s in copy_of(tmp_path)["scores"]]


@pytest.mark.parametrize("public", [True, None])
def test_nothing_is_sent_unless_the_trace_is_known_to_be_private(tmp_path, server, capsys, public):
    server.observations = [observation(o.id, o.name, public=public) for o in whole_trace()]
    server.scores["stale"] = answered("stale")
    assert rescore(tmp_path, traced_run(tmp_path)) == 0
    text = capsys.readouterr().out
    assert server.sent == [] and server.deleted == []
    assert ("trace is public, so its scores stay local" if public else "can't be told") in text
    assert read_scores("run_1", tmp_path / "scores")


def test_a_smaller_refresh_keeps_the_stored_observations(tmp_path, server, capsys):
    folder = traced_run(tmp_path)
    assert rescore(tmp_path, folder) == 0
    stored = copy_of(tmp_path)
    for smaller in (whole_trace()[:2], []):
        server.observations, server.scores = smaller, {}
        capsys.readouterr()
        assert rescore(tmp_path, folder) == 0
        assert "stored trace is kept" in capsys.readouterr().out
        assert copy_of(tmp_path)["observations"] == stored["observations"] and copy_of(tmp_path)["complete"]
        assert copy_of(tmp_path)["scores"]


def test_the_wait_ends_when_the_trace_is_whole_and_marks_one_that_isnt(tmp_path, server, monkeypatch, capsys):
    folder = traced_run(tmp_path)
    monkeypatch.setattr(tracing, "POLL_SECONDS", 0.01)
    answers = [whole_trace()[:2], whole_trace()[:-1], whole_trace()]
    telemetry._langfuse_client.api.observations.get_many = lambda **k: page(answers.pop(0))
    lines = tracing.keep_in_step(folder, tmp_path / "scores", wait=True)
    assert answers == [] and copy_of(tmp_path)["complete"] and "incomplete" not in " ".join(lines)

    (tmp_path / "traces" / "run_1.json").unlink()
    monkeypatch.setattr(tracing, "WAIT_SECONDS", 0.05)
    telemetry._langfuse_client.api.observations.get_many = lambda **k: page(whole_trace()[:-1])  # No agent call.
    lines = tracing.keep_in_step(folder, tmp_path / "scores", wait=True)
    assert not copy_of(tmp_path)["complete"] and "trace copy is incomplete" in " ".join(lines)


def test_a_failed_send_leaves_the_local_file_and_the_exit_code(tmp_path, server, capsys):
    folder = traced_run(tmp_path)
    server.refuse = True
    server.scores["stale"] = answered("stale")
    assert rescore(tmp_path, folder) == 0
    assert "weren't sent" in capsys.readouterr().out and server.deleted == []
    [local] = read_scores("run_1", tmp_path / "scores")
    server.refuse = False
    assert rescore(tmp_path, folder) == 0
    assert [s.id for s in server.sent] == [local["id"]] and server.deleted == ["stale"]


def test_a_score_file_made_again_deletes_only_what_a_check_no_longer_answers(tmp_path, server, monkeypatch):
    folder, path = traced_run(tmp_path), tmp_path / "scores" / "run_1.json"
    assert rescore(tmp_path, folder) == 0
    [first] = read_scores("run_1", tmp_path / "scores")
    server.scores |= {score.id: score for score in (
        answered("older version", version=0), answered("check since detached", name="gone"),
        answered("point not scored now", point="plan"), answered("no longer given"),
        stored_score("person", source="ANNOTATION", value="wrong total"))}
    earlier = set(server.scores)
    later = SimpleNamespace(now=lambda zone: datetime(2027, 1, 9, tzinfo=zone))
    monkeypatch.setattr(scoring, "datetime", later)

    # The file is lost and the check fails: its earlier good answers stay, and only the error is added.
    path.unlink()
    with monkeypatch.context() as broken:
        module = SimpleNamespace(VERSION=1, METHOD=OWN, QUESTION="?", evaluate=forbidden)
        broken.setattr(scoring, "load_evaluators", lambda config: [("results", "row_key", module)])
        assert rescore(tmp_path, folder) == 1
    assert server.deleted == [] and earlier < set(server.scores)
    [error] = set(server.scores) - earlier
    assert {"older version", "point not scored now", first["id"]} <= {s["id"] for s in copy_of(tmp_path)["scores"]}

    # Lost again, and the check succeeds: only its error and the answer it no longer gives go.
    path.unlink()
    server.sent.clear()
    assert rescore(tmp_path, folder) == 0
    assert sorted(server.deleted) == sorted([error, "no longer given"])
    assert {s["id"] for s in copy_of(tmp_path)["scores"]} == earlier - {"no longer given"}
    # The answer Langfuse already has is sent with its time, so it is updated and not added again.
    [again] = server.sent
    assert (again.id, again.timestamp) == (first["id"], server.scores[first["id"]].timestamp)
    held = {s["id"]: s for s in read_scores("run_1", tmp_path / "scores")}
    assert held[first["id"]]["timestamp"] == first["timestamp"] and held["person"]["value"] == "wrong total"

    # Once more changes nothing, here or there. Scores that can't be read back are not sent.
    local, there = read_scores("run_1", tmp_path / "scores"), dict(server.scores)
    assert rescore(tmp_path, folder) == 0
    assert server.scores.keys() == there.keys() and len(server.deleted) == 2
    assert sorted(read_scores("run_1", tmp_path / "scores"), key=str) == sorted(local, key=str)
    # One that Langfuse no longer returns stays in the copy.
    del server.scores["older version"]
    assert rescore(tmp_path, folder) == 0
    assert "older version" in [s["id"] for s in copy_of(tmp_path)["scores"]]
    server.sent.clear()
    telemetry._langfuse_client.api.scores.get_many = forbidden
    assert rescore(tmp_path, folder) == 0
    assert server.sent == [] and len(server.deleted) == 2


def test_without_langfuse_scoring_is_local_and_says_so_once(tmp_path, capsys):
    assert rescore(tmp_path, traced_run(tmp_path)) == 0
    assert capsys.readouterr().out.count("nothing was sent") == 1
    assert read_scores("run_1", tmp_path / "scores") and not (tmp_path / "traces").exists()
    with pytest.raises(ValueError, match="Langfuse is off"):
        tracing.score_experiment("experiment-1", "finished", 1.0)


def test_an_experiment_score_has_a_stable_id(server):
    first = tracing.score_experiment("experiment-1", "finished", True)
    server.scores[first] = stored_score(first)  # Stored with another time than the next call would give.
    assert tracing.score_experiment("experiment-1", "finished", False) == first
    assert [(s.id, s.dataset_run_id, s.value, s.trace_id) for s in server.sent] == [
        (first, "experiment-1", 1, None), (first, "experiment-1", 0, None)]
    assert server.sent[1].timestamp == NOW  # The stored score's time, so that it is updated and not added.
