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
from src.providers import SIMULATED_PROVIDER

CONFIG = Path(__file__).parent / "evaluators.yaml"
SOURCES = Path(__file__).parent / "sources.yaml"
SOURCE_FIELDS = ("key", "title", "authors", "link", "version", "date_read", "how_much")
USES = ("as published", "adapted")  # How a method takes something from a source.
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
# The most that a metadata value naming a method may be. Langfuse cuts observation metadata at 200 characters; for a
# score's metadata no limit is documented, so this is the careful choice and not a known one.
LONGEST_METADATA = 200
# Ends the name of every score of a run made from an edited handoff, so that no list, chart or average by name
# takes it for an ordinary one. Its metadata says which edit.
EDITED = " [edited]"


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
    with read_database(path) as database:
        yield Run(record, database, case)


@contextmanager
def read_database(path: Path):
    """A run's database, read only and with nothing written beside it."""
    with tempfile.TemporaryDirectory() as temporary:
        config = {"enable_external_access": False, "autoload_known_extensions": False,
                  "autoinstall_known_extensions": False, "allow_unsigned_extensions": False,
                  "temp_directory": temporary, "lock_configuration": True}
        with duckdb.connect(str(path), read_only=True, config=config) as database:
            yield database


def inherited(record: dict, point: str) -> bool:
    """Whether a part-run took what crossed here from an earlier run, and so didn't make it."""
    part = record.get("part_run")
    return bool(part) and POINTS.index(point) <= POINTS.index(part["start"])


def reached(record: dict, point: str) -> bool:
    """Whether this run itself produced what crosses at the point."""
    stopped = record.get("stopped_by_check")
    if stopped and POINTS.index(point) > POINTS.index(stopped["point"]):
        return False
    part = record.get("part_run")
    if part and not POINTS.index(part["start"]) < POINTS.index(point) <= POINTS.index(part["stop"]):
        return False
    value = record.get(REACHED[point])
    # A run can reach `charts` with every chart skipped.
    return value is not None and (point == CHARTS or bool(value))


def edit_mark(record: dict) -> dict:
    """What every score of a run that rests on an edited handoff says in its metadata; nothing for other runs."""
    edits = (record.get("part_run") or {}).get("edits")
    return {"edited": ", ".join(edit["sha256"] for edit in edits)} if edits else {}


def is_simulated(recorded_setup: dict | None) -> bool:
    """Whether a run's model calls are answered by Claude Code in place of Bedrock. `recorded_setup` is the setup as
    it is recorded: `setup` in a run's record, or the `content` of a setup's record before the run."""
    return (recorded_setup or {}).get("provider") == SIMULATED_PROVIDER


def run_mark(record: dict) -> dict:
    """What every score of a run says in its metadata about the run itself, whoever or whatever gave the score."""
    simulated = {"simulated": SIMULATED_PROVIDER} if is_simulated(record.get("setup")) else {}
    return {**edit_mark(record), **simulated}


def check_name(score: dict) -> str:
    """The name of the check that gave a score."""
    return (score.get("name") or "").removesuffix(EDITED)


def load_sources(path: Path = SOURCES) -> dict[str, dict]:
    """Each source by its key."""
    sources = {}
    for source in yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []:
        if set(source) != set(SOURCE_FIELDS) or not all(source.values()):
            raise ValueError(f"{path}: a source needs {', '.join(SOURCE_FIELDS)} and nothing else: {source}")
        if source["key"] in sources:
            raise ValueError(f"{path}: source '{source['key']}' is listed twice")
        sources[source["key"]] = source
    return sources


def load_method(name: str, module) -> dict:
    """What a check or judge declares it rests on, checked, with the exact version of each source.

    A missing or unusable declaration is refused, and so is one whose metadata Langfuse might cut.
    """
    declared = getattr(module, "METHOD", None)
    if not isinstance(declared, dict) or set(declared) != {"sources", "own"}:
        raise ValueError(f"'{name}' doesn't declare its method: METHOD needs 'sources' and 'own'")
    taken, own, known = declared["sources"], declared["own"], load_sources()
    if not isinstance(taken, dict) or not isinstance(own, str):
        raise ValueError(f"'{name}': METHOD needs its sources as a dict and its own choices as text")
    if not taken and not own.strip():
        raise ValueError(f"'{name}': a method with no outside source says so in words, under 'own'")
    sources = {}
    for key, use in taken.items():
        if key not in known:
            raise ValueError(f"'{name}': unknown source '{key}'; expected one of {', '.join(known)}")
        if not (isinstance(use, dict) and set(use) == {"takes", "use"} and isinstance(use["takes"], str)
                and use["takes"].strip() and use["use"] in USES):
            raise ValueError(f"'{name}': source '{key}' needs what it 'takes', in words, and a 'use' that is one of "
                             f"{', '.join(USES)}")
        sources[key] = {"version": known[key]["version"], **use}
    method = {"method": name, "version": module.VERSION, "sources": sources, "own": own.strip()}
    if long := [key for key, value in method_metadata(method).items() if len(value) > LONGEST_METADATA]:
        raise ValueError(f"'{name}': longer than the {LONGEST_METADATA} characters allowed: {', '.join(long)}")
    return method


def method_metadata(method: dict) -> dict[str, str]:
    """What every score says about its method, one short value each. The version is in the metadata already."""
    sources = {f"source_{key}": f"{source['version']}, {source['use']}" for key, source in method["sources"].items()}
    return {"method": method["method"], **(sources or {"sources": "none, no published method"}),
            "own_choices": "yes" if method["own"] else "no"}


def check_reads(name: str, reads) -> None:
    """Refuse a READS that a comparison can't use. The forms are those evaluators/__init__.py describes."""
    if not (reads in ("higher", "lower", "share")
            or isinstance(reads, dict) and all(one in ("good", "bad") for one in reads.values())):
        raise ValueError(f"'{name}': READS must give answers as 'good' or 'bad', or be 'higher', 'lower' or "
                         f"'share', not {reads!r}")


def load_evaluators(config: Path | None = None, broken: list | None = None, also=()) -> list[tuple]:
    """(point, name, module) for each attached evaluator, and for each (point, name) in `also` that isn't attached.

    An unknown point is refused. An evaluator that can't be loaded is refused too, or with a list as `broken` is
    added to it as (point, name, why) and the others are loaded.
    """
    config = config or CONFIG
    attached = yaml.safe_load(Path(config).read_text(encoding="utf-8")) or {}
    wanted = []
    for point, names in attached.items():
        if point not in POINTS:
            raise ValueError(f"{config}: unknown point '{point}'; expected one of {', '.join(POINTS)}")
        if not isinstance(names, list):
            raise ValueError(f"{config}: point '{point}' needs a list of evaluator names")
        wanted += [(point, name) for name in names]
    wanted += [one for one in also if one not in wanted]
    loaded = []
    for point, name in wanted:
        try:
            module = importlib.import_module(f"evaluation.evaluators.{name}")
            module.VERSION, module.QUESTION, module.evaluate
            load_method(name, module)
            if hasattr(module, "READS"):
                check_reads(name, module.READS)
        except Exception as error:  # Whatever is wrong with one, the others can still be used.
            if broken is not None:
                broken.append((point, name, f"{type(error).__name__}: {error}"))
                continue
            if isinstance(error, (ImportError, AttributeError)):
                raise ValueError(f"{config}: unknown evaluator '{name}' ({error})") from error
            raise
        loaded.append((point, name, module))
    return loaded


def scores_path(run_id: str, scores: Path = SCORES) -> Path:
    return Path(scores) / f"{run_id}.json"


def read_scores(run_id: str, scores: Path = SCORES) -> list[dict]:
    path = scores_path(run_id, scores)
    stored = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    # Scores kept before Langfuse's field names have no ID. They are left out; scoring again replaces them.
    return [score for score in stored if "id" in score]


def checks_path(run_id: str, scores: Path = SCORES) -> Path:
    return scores_path(run_id, scores).with_suffix(".checks.json")


def read_checks(run_id: str, scores: Path = SCORES) -> set[tuple[str, str, int]]:
    """Each check, as (name, point, version), that has run to its end on this run."""
    path = checks_path(run_id, scores)
    return {tuple(check) for check in json.loads(path.read_text(encoding="utf-8"))} if path.is_file() else set()


def score(folder: Path, scores: Path = SCORES, config: Path | None = None, checked: set | None = None,
          broken: list | None = None, also=()) -> tuple[list[dict], list[str], Path | None]:
    """Run the attached evaluators, and those in `also` as (point, name). Returns the new scores, the points never
    reached, and the score file.

    `checked` is given each check, as (name, point, version), that succeeded here and whose answers are saved.
    `broken` is given each evaluator that couldn't be loaded, as (point, name, why); its stored scores stay.
    """
    record = load_record(folder)
    run_id = record["run_id"]
    mark = run_mark(record)
    kept, new, unreached, ran = read_scores(run_id, scores), [], [], False
    succeeded = set()
    before = kept
    broken = [] if broken is None else broken
    for point, name, module in load_evaluators(config, broken, also):
        if not reached(record, point):
            if point not in unreached:
                unreached.append(point)
            continue
        ran = True
        method = load_method(name, module)
        about_method = method_metadata(method)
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
                    key = answer_key(run_id, name, module.VERSION, point, item, about)
                    identity, position = make_id(key), 1
                    while identity in answers:  # The same thing answered twice: both are kept.
                        position += 1
                        identity = make_id([*key, position])
                    declared = getattr(module, "DATA_TYPE", None)
                    if isinstance(value, str) and declared in ("NUMERIC", "BOOLEAN"):
                        declared = "CATEGORICAL"  # "can't tell" and the like: Langfuse refuses a word as a number.
                    answers[identity] = make_score(
                        identity, name, value, declared or data_type_of(value), reason,
                        run=run_id, point=point, item=item, question=module.QUESTION, version=module.VERSION,
                        scorer=getattr(module, "KIND", "code"), **about_method, **about, **mark)
        except Exception as error:
            # Earlier answers stay as they were. Only this check's earlier error is replaced.
            identity = make_id([ERROR, run_id, name, module.VERSION, point])
            failed = make_score(identity, name, ERROR, "CATEGORICAL", f"{type(error).__name__}: {error}",
                            run=run_id, point=point, item=None, question=module.QUESTION, version=module.VERSION,
                            scorer=getattr(module, "KIND", "code"), **about_method, **mark)
            failed["declaration"] = method
            kept = [s for s in kept if s["id"] != identity] + [failed]
            new.append(failed)
        else:
            # This check's answers and error at this point give way to what it says now.
            kept = without_check(kept, name, point, module.VERSION)
            if answers:  # Once for them all, as they are always replaced together. Langfuse isn't sent it.
                next(iter(answers.values()))["declaration"] = method
            kept += answers.values()
            new += answers.values()
            succeeded.add((name, point, module.VERSION))

    keep_first_times(new, before)
    path = scores_path(run_id, scores)
    if ran:
        write_json(path, kept)
        # A check that gave no answer leaves no score: without this, it couldn't be told from one not yet run.
        write_json(checks_path(run_id, scores), sorted({*read_checks(run_id, scores), *succeeded}))
    if checked is not None:  # Only now that they are saved.
        checked.update(succeeded)
    return new, unreached, path if path.is_file() else None


def answer_key(run_id: str, name: str, version: int, point: str, item, about: dict) -> list:
    """What an answer's ID is made from."""
    return ["answer", run_id, name, version, point, item, about]


def without_check(kept: list[dict], name: str, point: str, version: int) -> list[dict]:
    """The stored scores but this check's at this point and version, which give way to what it says now."""
    check = (CODE, name, point, version)
    return [s for s in kept if (s["source"], check_name(s), (s.get("metadata") or {}).get("point"),
                                (s.get("metadata") or {}).get("version")) != check]


def keep_first_times(new: list[dict], before: list[dict]) -> None:
    """Langfuse updates a score only when both its ID and its time are the same, so the first time is kept."""
    first = {s["id"]: s["timestamp"] for s in before if "timestamp" in s}
    for s in new:
        s["timestamp"] = first.get(s["id"], s["timestamp"])


def make_id(parts: list) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:32]


def data_type_of(value) -> str:
    if isinstance(value, bool):  # Before the numbers: True is also an int.
        return "BOOLEAN"
    return "CATEGORICAL" if isinstance(value, str) else "NUMERIC"


def make_score(identity: str, name: str, value, data_type: str, reason: str, **metadata) -> dict:
    whole = {"value": value, "comment": reason}
    short = {key: text[:LONGEST - 3] + "..." if isinstance(text, str) and len(text) > LONGEST else text
             for key, text in whole.items()}
    metadata |= {key: text for key, text in whole.items() if short[key] != text}
    if metadata.get("edited"):
        name += EDITED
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
