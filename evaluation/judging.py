"""A judge's brief for a run, and its verdict as scores. No model is called here: the judge reads the brief."""

import hashlib
import importlib
import importlib.util
import json
import math
import shutil
from pathlib import Path

from src.points import POINTS

from .scoring import (ERROR, answer_key, check_name, check_reads, data_type_of, keep_first_times, load_method, load_record, make_id,
                      make_score, method_metadata, open_run, reached, read_scores, run_mark, scores_path,
                      without_check, write_json)

BRIEFS = Path(__file__).parent / "briefs"
INSTRUCTIONS = "instructions.md"  # In a brief, beside the judge's own files.
CANT_TELL = "can't tell"


def load_judge(name: str):
    if not name.isidentifier():
        raise ValueError(f"Not a judge's name: '{name}'")
    # A check is known by its name, so scoring again would take a verdict for the evaluator's own answer.
    if importlib.util.find_spec(f"evaluation.evaluators.{name}"):
        raise ValueError(f"A judge can't be named '{name}': an evaluator has that name")
    try:
        judge = importlib.import_module(f"evaluation.judges.{name}")
        judge.VERSION, judge.QUESTION, judge.POINT, judge.ANSWERS, judge.INSTRUCTIONS, judge.brief
    except (ImportError, AttributeError) as error:
        raise ValueError(f"Unknown judge '{name}' ({error})") from error
    if judge.POINT not in POINTS:
        raise ValueError(f"Judge '{name}': unknown point '{judge.POINT}'; expected one of {', '.join(POINTS)}")
    load_method(name, judge)
    reads = getattr(judge, "READS", {})
    if not (isinstance(reads, dict) and all(isinstance(kind, str) for kind in reads)):
        raise ValueError(f"'{name}': a judge's READS is by kind, such as {{'score': 'share'}}, not {reads!r}")
    for kind, how in reads.items():
        check_reads(f"{name}.{kind}", how)
    return judge


def cant_judge(name: str, folder: Path) -> str | None:
    """Why the judge can't be given this run, or None."""
    try:
        _brief(load_judge(name), folder)
    except Exception as error:
        return f"{type(error).__name__}: {error}"


def write_brief(name: str, folder: Path, briefs: Path = BRIEFS, *, target: Path | None = None) -> Path:
    """Write what the judge reads, replacing any earlier brief. Returns its folder, `target` when one is given."""
    judge = load_judge(name)
    run_id = load_record(folder)["run_id"]
    files, _, _ = _brief(judge, folder)
    target = target or _brief_folder(briefs, run_id, name)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for file, content in files.items():
        (target / file).write_bytes(content)
    return target


def store_verdict(name: str, folder: Path, verdict: Path, model: str, scores: Path,
                  briefs: Path = BRIEFS, *, target: Path | None = None,
                  keep: bool = True) -> tuple[list[dict], set, Path]:
    """Check a verdict file and keep its answers, and any totals, as scores.

    Returns the new scores, the judge's checks as (name, point, version), and the score file. The new scores replace
    all of this judge's at the same version. Nothing is stored unless all of the file is usable. `target` is the
    brief's folder, when it isn't the run's own under `briefs`; without `keep`, all is checked and nothing stored.
    """
    judge = load_judge(name)
    method = load_method(name, judge)
    record = load_record(folder)
    run_id = record["run_id"]
    files, questions, token = _brief(judge, folder)
    again = "Write the briefs again" if target else f"Run `brief {name}` again"
    target = target or _brief_folder(briefs, run_id, name)
    written = {path.name: path.read_bytes() if path.is_file() else None for path in target.glob("*")}
    if written != files:
        raise ValueError(f"Nothing stored: the brief in {target} is missing or no longer matches what would be "
                         f"judged. {again} and have it judged.")
    if not model.strip():
        raise ValueError("Nothing stored: the judge's model has no name")
    try:
        answers = _answers(questions, token, verdict)
    except (OSError, ValueError) as error:
        raise ValueError(f"Nothing stored: {verdict} is not a usable verdict. {error}") from error

    seen = make_id({file: content.decode() for file, content in files.items()})
    new, identities = [], set()

    def add(kind: str, about: str | None, item, value, reason: str, **more) -> None:
        """`about` is what makes this score itself among those of its name: a question's key, or a total's item."""
        score_name = f"{name}.{kind}"
        identity = make_id(answer_key(run_id, score_name, judge.VERSION, judge.POINT, about, {}))
        if identity in identities:
            raise ValueError(f"Nothing stored: judge '{name}' gives two scores named {score_name} for {about}")
        identities.add(identity)
        new.append(make_score(
            identity, score_name, value, data_type_of(value), reason, run=run_id, point=judge.POINT, item=item,
            question=judge.QUESTION, version=judge.VERSION, scorer="judge", model=model, brief_sha256=seen,
            **method_metadata(method), **run_mark(record), **more))

    for answer in answers:
        add(answer["kind"], answer["key"], answer["item"], answer["answer"], answer["reason"], key=answer["key"],
            ask=answer["ask"], evidence=answer["evidence"])
    kinds = {question["kind"] for question in questions}
    for item, total, value, reason in getattr(judge, "totals", lambda answers: ())(answers):
        if (not total.isidentifier() or total in kinds or not _is_answer(value) or value == ERROR
                or not _is_text(reason)):
            raise ValueError(f"Nothing stored: judge '{name}' worked out an unusable score, {total}: {value!r}")
        add(total, item, item, value, reason)

    new[0]["declaration"] = method  # Once for them all, as they are always replaced together.
    before = read_scores(run_id, scores)
    keep_first_times(new, before)
    # Also a part or total it no longer gives: its earlier score at this version goes too.
    names = {check_name(s) for s in [*before, *new] if s["name"].startswith(f"{name}.")}
    checks = {(score_name, judge.POINT, judge.VERSION) for score_name in names}
    kept = before
    for check in checks:
        kept = without_check(kept, *check)
    path = scores_path(run_id, scores)
    if keep:
        write_json(path, kept + new)
    return new, checks, path


def _is_answer(value) -> bool:
    if isinstance(value, bool):  # Before the numbers: True is also an int, and equals 1.
        return False
    return isinstance(value, str) or isinstance(value, (int, float)) and math.isfinite(value)


def _brief_folder(briefs: Path, run_id: str, name: str) -> Path:
    if run_id == "..":  # It would put the brief, which is cleared first, outside the folder of briefs.
        raise ValueError("Not a run: its run_id is '..'")
    return Path(briefs) / run_id / name


def _brief(judge, folder: Path) -> tuple[dict[str, bytes], list[dict], str]:
    """The brief as it would be written now, the questions it asks, and what a verdict on it must copy."""
    with open_run(folder) as run:
        run_id = run.record["run_id"]
        if not reached(run.record, judge.POINT):
            raise ValueError(f"This run never reached {judge.POINT}, so there is nothing to judge")
        files, questions = judge.brief(run, Path(folder))
    if any(file == INSTRUCTIONS or Path(file).name != file for file in files):
        raise ValueError(f"A brief's files need plain names other than {INSTRUCTIONS}: {', '.join(files)}")
    questions = _questions(judge, list(questions))
    # A verdict copies this, so that one given for another run, judge, version or brief is refused. Keys alone can't
    # tell: they are often the same from run to run.
    token = make_id([judge.__name__, judge.VERSION, run_id, judge.INSTRUCTIONS,
                     _how_to_answer(judge, questions, ""), files])
    files = {INSTRUCTIONS: f"{judge.INSTRUCTIONS.rstrip()}\n\n{_how_to_answer(judge, questions, token)}", **files}
    named = [file for file, text in files.items() if run_id in file or run_id in text]
    if named:
        raise ValueError(f"The brief would name the run, which the judge must not see: {', '.join(named)}")
    return {file: text.encode("utf-8") for file, text in files.items()}, questions, token


def _questions(judge, questions: list) -> list[dict]:
    """The judge's questions, each with its allowed answers. A fault here is in the judge's file."""
    if not questions:
        raise ValueError("This judge has nothing to ask about this run")
    keys, whole = set(), []
    for question in questions:
        question = {**question, "answers": question.get("answers") or judge.ANSWERS}
        key, kind, item, ask = (question.get(field) for field in ("key", "kind", "item", "ask"))
        if not (_is_text(key) and key not in keys and isinstance(kind, str) and kind.isidentifier()
                and (item is None or _is_text(item)) and _is_text(ask)
                and all(_is_answer(answer) and answer != ERROR for answer in question["answers"])):
            raise ValueError(f"The judge asks an unusable question: {question}")
        keys.add(key)
        whole.append({**question, "item": item})
    return whole


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _how_to_answer(judge, questions: list[dict], token: str) -> str:
    def words(allowed) -> str:
        return ", ".join(json.dumps(word) for word in dict.fromkeys([*allowed, CANT_TELL]))

    shape = {"brief": token, "answers": [{"key": "...", "answer": "...", "reason": "...", "evidence": "..."}]}
    return "\n".join([
        "## Questions",
        judge.QUESTION,
        "",
        *(f"- key {json.dumps(question['key'])}"
          + (f", about {question['item']}" if question["item"] else "")
          + f": {question['ask']} Answer one of: {words(question['answers'])}" for question in questions),
        "",
        "## How to answer",
        "Reply with JSON only, in this shape, with one entry for each key above:",
        json.dumps(shape),
        "- brief: copied exactly as shown",
        "- answer: one of those the question allows, written as shown",
        "- reason: why, in plain words",
        "- evidence: what in these files shows it, quoted",
    ]) + "\n"


def _once(pairs: list) -> dict:
    """A field given twice would be read as its last value only, and the rest of the file silently dropped."""
    if len(value := dict(pairs)) != len(pairs):
        raise ValueError("A field is given twice.")
    return value


def _answers(questions: list[dict], token: str, verdict: Path) -> list[dict]:
    """Each question with its answer, reason and evidence from the verdict file, or why the file can't be used."""
    value = json.loads(Path(verdict).read_text(encoding="utf-8"), object_pairs_hook=_once)
    answers = value.get("answers") if isinstance(value, dict) and set(value) == {"brief", "answers"} else None
    if not isinstance(answers, list):
        raise ValueError('It must be {"brief": "...", "answers": [...]}.')
    if value["brief"] != token:
        raise ValueError("It was given on another brief: of another run or judge, or an earlier one.")
    asked = {question["key"]: question for question in questions}
    fields = ("key", "answer", "reason", "evidence")
    given = {}
    for number, answer in enumerate(answers, 1):
        if not isinstance(answer, dict) or set(answer) != set(fields):
            raise ValueError(f"Answer {number} must hold {', '.join(fields)} and nothing else.")
        key, value = answer["key"], answer["answer"]
        if not isinstance(key, str) or key not in asked:
            raise ValueError(f"Answer {number}: no question has the key {key!r}.")
        if key in given:
            raise ValueError(f"Answer {number} answers {key} again.")
        allowed = [*asked[key]["answers"], CANT_TELL]
        if not _is_answer(value) or value not in allowed:
            raise ValueError(f"Answer {number}: {key} can't be answered {value!r}; expected one of "
                             f"{', '.join(map(str, allowed))}.")
        for field in ("reason", "evidence"):
            if not _is_text(answer[field]):
                raise ValueError(f"Answer {number} needs its {field} as text.")
        given[key] = {**asked[key], **answer}
    if missing := [key for key in asked if key not in given]:
        raise ValueError(f"No answer for {', '.join(missing)}.")
    return [given[key] for key in asked]
