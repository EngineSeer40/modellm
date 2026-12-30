"""The evaluation's calls to Langfuse: the case as a dataset item, the run as an experiment, and its scores.

Scores are kept locally first (scoring.py). What is here sends them, deletes the ones scoring dropped, brings back
what a person scored, and keeps a copy of the trace. None of it can fail a run.

Langfuse's experiment runner works on a thread of its own, and its task only hands the trace context back and waits.
The run itself stays on the caller's thread: Ctrl-C reaches it as it would without Langfuse, the agents can start
their own event loop, and nothing on the other thread can start a run.
"""

import json
import queue
import re
import threading
import time
from concurrent.futures import Future
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from opentelemetry import context as otel_context

from src import telemetry
from src.core.contracts import CONTRACT_VERSION

from .scoring import (CODE, EVALUATION, PERSON, check_name, edit_mark, load_record, make_id, make_score, read_scores,
                      scores_path, write_json)
from .setup_file import changed_things

DATASET = "factflow-cases"
# Langfuse's limit for a value it passes down a trace. The runner doesn't check experiment values, so we keep to it.
MAX_VALUE = 200
PREPARE_SECONDS = 10  # For the case to be copied and the runner to be ready; after that the run goes without it.
FINISH_SECONDS = 15  # For the runner to end after the run.
LEAVE_SECONDS = 2  # For the runner to end when we are leaving anyway.

WAIT_SECONDS = 30  # For Langfuse to have the whole trace of a run that has just ended.
POLL_SECONDS = 3
BATCH = 15  # Scores in one request, as the SDK sends them.
# The app's client waits 2 seconds, which is too short to read a whole trace.
OPTIONS = {"timeout_in_seconds": 20}
# The agents as the page names them, and the step each one's attempts have in a trace.
STEPS = {"Modeller": "conceptual modelling", "dbt engineer": "generating dbt models",
         "Analyst": "analytical interpretation", "Plotter": "visualisation generation"}
ITEM_STEP, WORKFLOW_STEP = "experiment-item-task", "modellm.workflow"


def run_as_experiment(start, *, case: dict, name: str, metadata: dict, without,
                      dataset: str = DATASET) -> tuple[dict, str | None]:
    """Call `start` once, inside an experiment if one can be made. Returns its state and any problem afterwards.

    `start` runs on this thread. `without(reason)` is called first when there is to be no experiment. An exception
    from `start` is passed on as it is.
    """
    client = telemetry._langfuse_client
    if client is None:
        without("Langfuse is off")
        return start(), None

    events: queue.Queue = queue.Queue()
    outcome: Future = Future()  # What the run came to, which the runner's task waits for.
    abandoned = threading.Event()

    def task(*, item, **kwargs):
        if abandoned.is_set():
            raise RuntimeError("The run went ahead without this experiment")
        events.put(("ready", otel_context.get_current()))
        return outcome.result()

    def runner():
        problem = "its runner stopped"
        try:
            item = _dataset_item(client, dataset, case)
            if not abandoned.is_set():
                result = client.run_experiment(name=case["name"], run_name=name, data=[item], task=task,
                                               max_concurrency=1, metadata=metadata)
                # The runner only logs what goes wrong with an item, and leaves it out of the result.
                problem = None if len(result.item_results) == 1 else "its runner returned no result"
        except Exception as error:
            problem = _reason(error)
        finally:
            events.put(("ended", problem))

    thread = threading.Thread(target=runner, name="evaluation-experiment", daemon=True)
    thread.start()
    try:
        try:
            kind, value = events.get(timeout=PREPARE_SECONDS)
        except queue.Empty:
            kind, value = "ended", f"no answer within {PREPARE_SECONDS} seconds"
        if kind != "ready":
            abandoned.set()
            without(value or "its runner never started the run")
            return start(), None

        _say(f"  Langfuse experiment: {name}")
        token = otel_context.attach(value)
        try:
            state = start()
        finally:
            otel_context.detach(token)
        outcome.set_result({key: state[key] for key in ("run_id", "status", "error", "stopped_by_check")
                            if key in state})
        thread.join(FINISH_SECONDS)
        if thread.is_alive():
            return state, f"its runner had not finished after {FINISH_SECONDS} seconds"
        # A second "ready" would mean the runner called the task again; only how it ended matters.
        while (event := events.get_nowait())[0] != "ended":
            pass
        return state, event[1]
    finally:
        abandoned.set()
        if not outcome.done():
            outcome.set_exception(RuntimeError("The run did not finish"))
        thread.join(LEAVE_SECONDS)


def experiment_metadata(was: dict) -> dict[str, str]:
    """Short separate values from what evaluation.json holds; the whole set-up stays there."""
    setup = was["setup"]
    values = {
        "setup": setup["name"],
        "setup_sha256": setup["sha256"],
        **setup["models"],
        **changed_things(setup["changes"], setup["tool_files"]),
        **{f"checks.{point}.version": str(version) for point, version in setup.get("check_versions", {}).items()},
        "commit": was["commit"] or "unknown",
        "patch": "yes" if was["patch"] else "no",
        "contract_version": str(CONTRACT_VERSION),
    }
    # What the run is within an experiment. The attempt tells a lost run from the one made in its place.
    values |= {f"series.{key}": str(value) for key, value in was.get("series", {}).items()}
    return {key: value[:MAX_VALUE] for key, value in values.items()}


def keep_in_step(folder: Path, scores: Path, *, checked: set = frozenset(), wait: bool = False) -> list[str]:
    """Bring Langfuse and the local files up to date for a run that has been scored. Returns what to tell the user.

    The trace copy goes to `traces/` beside the folder of scores. Nothing is written in the run's folder, and
    nothing here raises.

    `checked` holds the checks, as (name, point, version), that have just succeeded (see `score`). Only an answer
    of one of these, no longer given, is ever deleted.
    """
    client = telemetry._langfuse_client
    if client is None:
        return ["Langfuse is off, so nothing was sent: the scores are only local."]
    say: list[str] = []
    try:
        _keep_in_step(client, Path(folder), Path(scores), checked, wait, say)
    except Exception as error:
        say.append(f"Langfuse isn't up to date for this run. The local scores are kept; score it again. "
                   f"{_reason(error)}")
    return say


def score_experiment(experiment_id: str, name: str, value, comment: str = "", *, data_type: str | None = None,
                     version: int = 1, kind: str = "code") -> str:
    """Put a score on a whole experiment. Giving it again replaces it. Returns its ID; raises if it isn't sent."""
    client = telemetry._langfuse_client
    if client is None:
        raise ValueError("Langfuse is off, so the experiment can't be scored")
    identity = make_id(["experiment", experiment_id, name, version])
    data_type = data_type or ("BOOLEAN" if isinstance(value, bool) else
                              "CATEGORICAL" if isinstance(value, str) else "NUMERIC")
    if isinstance(value, str) and data_type in ("NUMERIC", "BOOLEAN"):
        data_type = "CATEGORICAL"
    score = make_score(identity, name, value, data_type, comment, version=version, scorer=kind)
    # Langfuse updates a score only when it is sent with the same time again.
    for stored in _pages(client.api.scores.get_many, id=identity):
        score["timestamp"] = stored.timestamp.isoformat()
    _send(client, [_payload(score, dataset_run_id=experiment_id)])
    return identity


def _keep_in_step(client, folder: Path, scores: Path, checked: set, wait: bool, say: list[str]) -> None:
    record = load_record(folder)
    run_id = record["run_id"]
    found = re.search(r"/traces/([0-9a-f]{32})", record.get("langfuse_trace_url") or "")
    if not found:
        say.append("This run has no trace in Langfuse, so nothing was sent: its scores are only local.")
        return
    trace_id = found[1]
    path = folder / EVALUATION
    experiment = path.is_file() and json.loads(path.read_text(encoding="utf-8")).get("experiment")
    observations, complete = _trace(client, trace_id, record, bool(experiment), wait)

    try:
        # None when there is no file: then we don't know what was scored, so nothing is deleted.
        local = read_scores(run_id, scores) if scores_path(run_id, scores).is_file() else None
        readable = True
    except (OSError, ValueError, TypeError) as error:
        local, readable = None, False
        say.append(f"The local scores couldn't be read, so none were sent or deleted. {_reason(error)}")

    # Read first: Langfuse updates a score only when it is sent with the time it already has.
    server = None
    try:
        server = {score.id: score.dict()
                  for score in _pages(client.api.scores.get_many, trace_id=trace_id, fields="details,subject")}
    except Exception as error:
        say.append(f"The scores in Langfuse couldn't be read, so none were sent, brought back or deleted. "
                   f"Score the run again. {_reason(error)}")

    sent, delivered = {}, False
    if local is not None and server is not None:
        ours = [score for score in local if score["source"] == CODE]
        # A file that was lost and made again has new times. The ones Langfuse has are taken back.
        retimed = [(score, server[score["id"]]["timestamp"].isoformat()) for score in ours if score["id"] in server]
        if any(score["timestamp"] != time_ for score, time_ in retimed):
            for score, time_ in retimed:
                score["timestamp"] = time_
            write_json(scores_path(run_id, scores), local)
        refusal = _why_not_sent(observations)
        item = _item_step(observations, bool(experiment))
        if refusal is None and item is None:
            refusal = ("The trace in Langfuse doesn't have the step the scores go on yet, so nothing was sent. "
                       "Score the run again.")
        if refusal:
            say.append(refusal)
        else:
            payloads = _placed(ours, trace_id, observations, item, server, say)
            try:
                _send(client, payloads)
            except Exception as error:
                say.append(f"The scores weren't sent to Langfuse. They are kept locally; score the run again to "
                           f"send them. {_reason(error)}")
            else:
                delivered = True
                sent = {payload.id: payload.dict() for payload in payloads}
                say.append(f"Sent to Langfuse: {len(ours)} score(s).")

    # A score on an agent's step is expected even if that step wasn't found this time.
    expected = {score["id"] for score in local or []} | {_step_id(score) for score in local or []} | set(sent)
    checks = {(name, point, str(version)) for name, point, version in checked}

    def dropped(score: dict) -> bool:
        """An answer of ours that its check, run just now, no longer gives. Nothing else is ever removed."""
        metadata = score.get("metadata") or {}
        check = (check_name(score), metadata.get("point"), str(metadata.get("version")))
        return local is not None and check in checks and score["id"] not in expected and _made_here(score, run_id)

    if delivered:
        for identity in [identity for identity, score in server.items() if dropped(score)]:
            try:
                client.api.scores.delete(identity, request_options=OPTIONS)
            except Exception as error:
                say.append(f"A score that is no longer kept locally is still in Langfuse. {_reason(error)}")
            else:
                del server[identity]

    if readable:
        local = _merge_people(run_id, scores, local, (server or {}).values(), observations, edit_mark(record))
    held = {**(server or {})}
    # What was just sent may not be readable yet; the local file has the newest words. Where a score sits is kept.
    for score in [*sent.values(), *(local or [])]:
        held[score["id"]] = {**held.get(score["id"], {}), **score}
    _save_copy(scores.parent / "traces" / f"{run_id}.json", run_id, trace_id, observations, complete, held,
               dropped, say)


def _trace(client, trace_id: str, record: dict, experiment: bool, wait: bool) -> tuple[list[dict], bool]:
    """The trace's observations, and whether everything the run's record says it must hold is there."""
    steps = {WORKFLOW_STEP} | ({"experiment-item-run", ITEM_STEP} if experiment else set())
    calls = {event["detail"]["call_id"] for event in record.get("events") or []
             if event.get("kind") == "model_call" and (event.get("detail") or {}).get("call_id")}
    deadline = time.monotonic() + (WAIT_SECONDS if wait else 0)
    waiting = False
    while True:
        observations = [observation.dict() for observation in _pages(
            client.api.observations.get_many, trace_id=trace_id, fields="core,basic,time,io,metadata,model,usage")]
        agents = {_attribute(o, "call_id") for o in observations if (o.get("name") or "").startswith("invoke_agent")}
        complete = steps <= {o.get("name") for o in observations} and calls <= agents
        left = deadline - time.monotonic()
        if complete or left <= 0:
            return observations, complete
        if not waiting:
            _say("Waiting for Langfuse to have the whole trace...")
            waiting = True
        time.sleep(min(POLL_SECONDS, left))


def _why_not_sent(observations: list[dict]) -> str | None:
    """Sending needs a trace that is known to be private, because a public trace shows its scores to anyone."""
    if any(o.get("public") is True or o.get("name") == "modellm.trace_publication" for o in observations):
        return "This run's trace is public, so its scores stay local: sending them would publish them."
    if not observations:
        return "The run's trace wasn't found in Langfuse, so nothing was sent: the scores are only local."
    # The app marks a trace public on its workflow step, so without that step it can't be told.
    if (WORKFLOW_STEP not in {o.get("name") for o in observations}
            or any(o.get("public") is not False for o in observations)):
        return "It can't be told whether this run's trace is public, so nothing was sent."
    return None


def _item_step(observations: list[dict], experiment: bool) -> dict | None:
    """Where every score goes: the experiment's item, or the workflow when there is no experiment."""
    for name in (ITEM_STEP,) if experiment else (ITEM_STEP, WORKFLOW_STEP):
        for observation in observations:
            if observation.get("name") == name:
                return observation
    return None


def _placed(scores: list[dict], trace_id: str, observations: list[dict], item: dict, server: dict,
            say: list[str]) -> list:
    """Each score on the item, and again on the agent's step when the evaluator named an agent."""
    payloads = []
    for score in scores:
        payloads.append(_payload(score, trace_id=trace_id, observation_id=item["id"]))
        metadata = score.get("metadata") or {}
        if (agent := metadata.get("agent")) is None:
            continue
        step = _agent_step(observations, agent, metadata.get("attempt"))
        if step:
            identity = _step_id(score)
            stored = {"timestamp": server[identity]["timestamp"]} if identity in server else {}
            payloads.append(_payload(score, id=identity, trace_id=trace_id, observation_id=step["id"], **stored))
        else:
            attempt = f" attempt {metadata['attempt']}" if "attempt" in metadata else ""
            say.append(f"No step for {agent}{attempt} was found in the trace, so '{score['name']}' is only on the "
                       "run as a whole.")
    return payloads


def _agent_step(observations: list[dict], agent: str, attempt) -> dict | None:
    """The agent's step for that attempt, or for its latest when no attempt is named."""
    stage = STEPS.get(agent)
    # The agent's own spans carry the stage too; the step is the one named after it.
    steps = [o for o in observations if stage and o.get("name") == stage and _attribute(o, "stage") == stage
             and (attempt is None or _attribute(o, "attempt") == str(attempt))]
    return max(steps, key=lambda o: (int(_attribute(o, "attempt") or 0), str(o.get("startTime"))), default=None)


def _attribute(observation: dict, name: str) -> str | None:
    value = (observation.get("metadata") or {}).get(f"attributes.modellm.{name}")
    return None if value is None else str(value)


def _step_id(score: dict) -> str:
    return make_id(["step", score["id"]])


def _payload(score: dict, **where):
    from langfuse.api.scores import CreateScoreRequest

    value = int(score["value"]) if isinstance(score["value"], bool) else score["value"]
    fields = {"id": score["id"], "name": score["name"], "value": value, "data_type": score["dataType"],
              "comment": score.get("comment") or "", "metadata": score.get("metadata") or {}}
    if "timestamp" in score:
        fields["timestamp"] = datetime.fromisoformat(score["timestamp"])
    return CreateScoreRequest(**{**fields, **where})


def _send(client, payloads: list) -> None:
    """Unlike the SDK's create_score, which queues and only logs, this raises when Langfuse doesn't take them."""
    for start in range(0, len(payloads), BATCH):
        result = client.api.scores.create(request=payloads[start:start + BATCH], request_options=OPTIONS)
        if getattr(result, "rejected", 0):
            raise RuntimeError(f"Langfuse refused {result.rejected}: "
                               + "; ".join(error.message for error in result.errors)[:200])


def _made_here(score: dict, run_id: str) -> bool:
    """Whether this evaluation made the score for this run. Only such a score may ever be deleted."""
    metadata = score.get("metadata") or {}
    return score.get("source") == CODE and metadata.get("run") == run_id and "scorer" in metadata


def _merge_people(run_id: str, scores: Path, local: list[dict] | None, server, observations: list[dict],
                  mark: dict):
    """A person's scores, added to the local file. One already there stays when Langfuse no longer returns it."""
    steps = {o["id"]: o for o in observations}
    people = {}
    for score in server:
        if score.get("source") != PERSON:
            continue
        subject = score.get("subject") or {}
        step = steps.get(subject.get("id")) if subject.get("kind") == "observation" else None
        about = {"item": "the run"}
        if step and step.get("name") not in (ITEM_STEP, WORKFLOW_STEP):
            about = {"item": step.get("name")}
            agent = next((agent for agent, stage in STEPS.items() if stage == _attribute(step, "stage")), None)
            if agent:
                about["agent"] = agent
                if attempt := _attribute(step, "attempt"):
                    about["attempt"] = int(attempt)
        people[score["id"]] = {
            "id": score["id"], "name": score["name"], "value": score["value"], "dataType": score.get("dataType"),
            "comment": score.get("comment") or "", "source": PERSON, "timestamp": str(score.get("timestamp")),
            "metadata": {**(score.get("metadata") or {}), **about, **mark}}
    if not people:
        return local
    merged = [score for score in local or [] if score["id"] not in people] + list(people.values())
    if merged != local:
        write_json(scores_path(run_id, scores), merged)
    return merged


def _save_copy(path: Path, run_id: str, trace_id: str, observations: list[dict], complete: bool,
               scores: dict, dropped, say: list[str]) -> None:
    """The trace and its scores, together. A copy is never replaced by one with less of the trace, and a score
    stays in it, whether or not Langfuse still returns it, unless it was dropped."""
    stored = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    saved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    kept = bool(stored and not {o["id"] for o in stored["observations"]} <= {o["id"] for o in observations})
    if kept:
        observations, complete = stored["observations"], stored["complete"]
    for observation in observations:
        # The SDK puts the Langfuse public key on its own spans, and the server gives it back with them.
        (observation.get("metadata") or {}).pop("scope.attributes.public_key", None)
    if stored:
        scores = {**{score["id"]: score for score in stored["scores"] if not dropped(score)}, **scores}
    write_json(path, {"run_id": run_id, "trace_id": trace_id, "saved_at_utc": saved_at, "complete": complete,
                      "observations": observations, "scores": list(scores.values())})
    if kept:
        say.append("Langfuse returned less of the trace than the stored copy holds, so the stored trace is kept.")
    elif not complete:
        say.append("The trace copy is incomplete: Langfuse didn't have all of the run. Score it again to refresh it.")
    say.append(f"Trace copy: {path}")


def _pages(call, **kwargs) -> list:
    found, cursor = [], None
    while True:
        page = call(cursor=cursor, limit=100, request_options=OPTIONS, **kwargs)
        found += page.data
        cursor = getattr(page.meta, "cursor", None)
        if not cursor:
            return found


def _dataset_item(client, dataset: str, case: dict):
    """The case as an item of the dataset, sent only when it is new or changed. Data files are never sent."""
    from langfuse.api import NotFoundError

    item_id = f"{dataset}-{case['name']}"  # Item IDs are unique across the whole Langfuse project.
    # Through JSON, so that it compares equal to what Langfuse gives back.
    wanted = json.loads(json.dumps({
        "input": {"request": case["request"], "files": case["files"]},
        "expected_output": case["facts"],
        "metadata": {key: case[key] for key in ("data_level", "request_level", "strains", "set", "why")},
    }, default=str))
    try:
        items = client.get_dataset(dataset).items
    except NotFoundError:
        client.create_dataset(name=dataset)
        items = []
    for item in items:
        if item.id == item_id and all(getattr(item, key) == value for key, value in wanted.items()):
            return item
    return client.create_dataset_item(dataset_name=dataset, id=item_id, **wanted)


def _reason(error: Exception) -> str:
    status = getattr(error, "status_code", None)
    detail = f"status {status}, {getattr(error, 'body', None)}" if status else str(error)
    return f"{type(error).__name__}: {detail}"[:300]


def _say(text: str) -> None:
    # A closed terminal or pipe must not fail a run that is about to be paid for.
    with suppress(OSError):
        print(text, flush=True)
