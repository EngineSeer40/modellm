"""Score a finished run from its record and database, and keep the scores.

Nothing is written inside the run's folder, so saved runs can be scored. src.database.connect
is not used here because it creates a folder beside the database.
"""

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
# The record field that shows a run reached each point.
REACHED = {INTAKE: "profiles", PLAN: "plan", MODELS: "model_names", RESULTS: "analysis_results",
           CHARTS: "charts", PAGE: "status"}


@dataclass
class Run:
    record: dict
    database: duckdb.DuckDBPyConnection | None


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


@contextmanager
def open_run(folder: Path):
    record = load_record(folder)
    path = Path(folder) / "modellm.duckdb"
    if not path.is_file():
        yield Run(record, None)
        return
    with tempfile.TemporaryDirectory() as temporary:
        config = {"enable_external_access": False, "autoload_known_extensions": False,
                  "autoinstall_known_extensions": False, "allow_unsigned_extensions": False,
                  "temp_directory": temporary, "lock_configuration": True}
        with duckdb.connect(str(path), read_only=True, config=config) as database:
            yield Run(record, database)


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


def case_path(run_id: str, scores: Path = SCORES) -> Path:
    """The case a run came from, kept beside its scores because the run's record names none."""
    return Path(scores) / f"{run_id}.case.json"


def read_scores(run_id: str, scores: Path = SCORES) -> list[dict]:
    path = scores_path(run_id, scores)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


def score(folder: Path, scores: Path = SCORES, config: Path = CONFIG) -> tuple[list[dict], list[str], Path | None]:
    """Run the attached evaluators. Returns the new scores, the points never reached, and the score file."""
    record = load_record(folder)
    run_id = record["run_id"]
    new, unreached, ran = [], [], set()
    for point, name, module in load_evaluators(config):
        if not reached(record, point):
            if point not in unreached:
                unreached.append(point)
            continue
        ran.add((name, module.VERSION))

        def add(item, status, reason, **answer):
            new.append({"run": run_id, "point": point, "item": item, "question": module.QUESTION,
                        "status": status, **answer, "reason": reason, "evaluator": name,
                        "version": module.VERSION,
                        "time": datetime.now(timezone.utc).isoformat(timespec="seconds")})

        try:
            # Each evaluator gets its own copy of the record and its own connection.
            with open_run(folder) as run:
                for item, answer, reason in module.evaluate(run):
                    add(item, "scored", reason, answer=answer)
        except Exception as error:
            add(None, "error", f"{type(error).__name__}: {error}")

    path = scores_path(run_id, scores)
    if new or ran:
        kept = [s for s in read_scores(run_id, scores) if (s["evaluator"], s["version"]) not in ran]
        _write(path, kept + new)
    return new, unreached, path if path.is_file() else None


def _write(path: Path, value: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(value, file, indent=2)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
