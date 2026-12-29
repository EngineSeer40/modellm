"""Score a finished run from its record and database, and keep the scores.

Nothing is written inside the run's folder, so saved runs can be scored. src.database.connect
is not used here because it creates a folder beside the database.
"""

import hashlib
import importlib
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import yaml

from src.points import CHARTS, INTAKE, MODELS, PAGE, PLAN, POINTS, RESULTS

CONFIG = Path(__file__).parent / "evaluators.yaml"
SCORES = Path(__file__).parent / "scores"
# In a run's folder: what an evaluation run was. It is written when the run starts.
EVALUATION = "evaluation.json"
# The record field that shows a run reached each point.
REACHED = {INTAKE: "profiles", PLAN: "plan", MODELS: "model_names", RESULTS: "analysis_results",
           CHARTS: "charts", PAGE: "status"}
# A score is a dict with Langfuse's field names.
CODE, PERSON = "API", "ANNOTATION"  # Its source: made here by an evaluator, or by a person.
ERROR = "error"  # Its value when the evaluator itself failed. No evaluator may answer with it.
LONGEST = 500  # Characters Langfuse keeps of text. Anything longer is kept whole in the metadata.


@dataclass
class Run:
    record: dict
    database: duckdb.DuckDBPyConnection | None
    case: dict | None  # The case with its facts; None for a run that has no evaluation.json.


def load_record(folder: Path) -> dict:
    path = Path(folder) / "result.json"
    if not path.is_file():
        raise ValueError(f"Not a run: no result.json in {folder}")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Not a run: {path} is not valid JSON ({error})") from error
    run_id = record.get("run_id") if isinstance(record, dict) else None
    # The ID names the score file, so it must be a plain name.
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id:
        raise ValueError(f"Not a run: {path} has no usable run_id")
    return record


def read_case(folder: Path) -> dict | None:
    path = Path(folder) / EVALUATION
    return json.loads(path.read_text(encoding="utf-8"))["case"] if path.is_file() else None


@contextmanager
def open_run(folder: Path):
    record, case = load_record(folder), read_case(folder)
    path = Path(folder) / "modellm.duckdb"
    if not path.is_file():
        yield Run(record, None, case)
        return
    with tempfile.TemporaryDirectory() as temporary:
        config = {"enable_external_access": False, "autoload_known_extensions": False,
                  "autoinstall_known_extensions": False, "allow_unsigned_extensions": False,
                  "temp_directory": temporary, "lock_configuration": True}
        with duckdb.connect(str(path), read_only=True, config=config) as database:
            yield Run(record, database, case)


def reached(record: dict, point: str) -> bool:
    value = record.get(REACHED[point])
    # A run can reach `charts` with every chart skipped.
    return value is not None and (point == CHARTS or bool(value))


def load_evaluators(config: Path = CONFIG) -> list[tuple]:
    """(point, name, module) for each attached evaluator. Any unknown name or point is refused."""
    attached = yaml.safe_load(Path(config).read_text(encoding="utf-8")) or {}
    loaded = []
    for point, names in attached.items():
        if point not in POINTS:
            raise ValueError(f"{config}: unknown point '{point}'; expected one of {', '.join(POINTS)}")
        if not isinstance(names, list):
            raise ValueError(f"{config}: point '{point}' needs a list of evaluator names")
        for name in names:
            try:
                module = importlib.import_module(f"evaluation.evaluators.{name}")
                module.VERSION, module.QUESTION, module.evaluate
            except (ImportError, AttributeError) as error:
                raise ValueError(f"{config}: unknown evaluator '{name}' ({error})") from error
            loaded.append((point, name, module))
    return loaded


def scores_path(run_id: str, scores: Path = SCORES) -> Path:
    return Path(scores) / f"{run_id}.json"


def read_scores(run_id: str, scores: Path = SCORES) -> list[dict]:
    path = scores_path(run_id, scores)
    stored = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    # Scores kept before Langfuse's field names have no ID. They are left out; scoring again replaces them.
    return [score for score in stored if "id" in score]


def score(folder: Path, scores: Path = SCORES, config: Path = CONFIG,
          checked: set | None = None) -> tuple[list[dict], list[str], Path | None]:
    """Run the attached evaluators. Returns the new scores, the points never reached, and the score file.

    `checked` is given each check, as (name, point, version), that succeeded here and whose answers are saved.
    """
    record = load_record(folder)
    run_id = record["run_id"]
    kept, new, unreached, ran = read_scores(run_id, scores), [], [], False
    succeeded = set()
    # Langfuse updates a score only when both its ID and its time are the same, so the first time is kept.
    first = {s["id"]: s["timestamp"] for s in kept if "timestamp" in s}
    for point, name, module in load_evaluators(config):
        if not reached(record, point):
            if point not in unreached:
                unreached.append(point)
            continue
        ran = True
        try:
            answers = {}
            # Each evaluator gets its own copy of the record and its own connection.
            with open_run(folder) as run:
                for item, value, reason, *rest in module.evaluate(run):
                    [about] = rest or [None]  # Which agent and attempt the answer is about.
                    about = dict(about or {})
                    if set(about) - {"agent", "attempt"}:
                        raise ValueError(f"Only an agent and an attempt can be named, not {about}")
                    if value == ERROR or not isinstance(value, (str, int, float)):
                        raise ValueError(f"Not an answer: {value!r}")
                    key = ["answer", run_id, name, module.VERSION, point, item, about]
                    identity, position = make_id(key), 1
                    while identity in answers:  # The same thing answered twice: both are kept.
                        position += 1
                        identity = make_id([*key, position])
                    declared = getattr(module, "DATA_TYPE", None)
                    if isinstance(value, str) and declared in ("NUMERIC", "BOOLEAN"):
                        declared = "CATEGORICAL"  # "can't tell" and the like: Langfuse refuses a word as a number.
                    answers[identity] = make_score(
                        identity, name, value, declared or _data_type(value), reason,
                        run=run_id, point=point, item=item, question=module.QUESTION, version=module.VERSION,
                        scorer=getattr(module, "KIND", "code"), **about)
        except Exception as error:
            # Earlier answers stay as they were. Only this check's earlier error is replaced.
            identity = make_id([ERROR, run_id, name, module.VERSION, point])
            failed = make_score(identity, name, ERROR, "CATEGORICAL", f"{type(error).__name__}: {error}",
                            run=run_id, point=point, item=None, question=module.QUESTION, version=module.VERSION,
                            scorer=getattr(module, "KIND", "code"))
            kept = [s for s in kept if s["id"] != identity] + [failed]
            new.append(failed)
        else:
            # This check's answers and error at this point give way to what it says now.
            check = (CODE, name, point, module.VERSION)
            kept = [s for s in kept if (s["source"], s["name"], (s.get("metadata") or {}).get("point"),
                                        (s.get("metadata") or {}).get("version")) != check]
            kept += answers.values()
            new += answers.values()
            succeeded.add((name, point, module.VERSION))

    for s in new:
        s["timestamp"] = first.get(s["id"], s["timestamp"])
    path = scores_path(run_id, scores)
    if ran:
        write_json(path, kept)
    if checked is not None:  # Only now that they are saved.
        checked.update(succeeded)
    return new, unreached, path if path.is_file() else None


def make_id(parts: list) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:32]


def _data_type(value) -> str:
    if isinstance(value, bool):  # Before the numbers: True is also an int.
        return "BOOLEAN"
    return "CATEGORICAL" if isinstance(value, str) else "NUMERIC"


def make_score(identity: str, name: str, value, data_type: str, reason: str, **metadata) -> dict:
    whole = {"value": value, "comment": reason}
    short = {key: text[:LONGEST - 3] + "..." if isinstance(text, str) and len(text) > LONGEST else text
             for key, text in whole.items()}
    metadata |= {key: text for key, text in whole.items() if short[key] != text}
    return {"id": identity, "name": name, "value": short["value"], "dataType": data_type,
            "comment": short["comment"], "source": CODE,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"), "metadata": metadata}


def write_json(path: Path, value) -> None:
    """All or nothing: the file that was there stays until the new one is whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(value, file, indent=2, default=str)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
