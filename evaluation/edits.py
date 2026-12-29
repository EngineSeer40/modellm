"""An edited handoff: what a person changes, before a part of the chain runs, in what crossed at its start point.

    reason: Try the plan with a coarser grain        # why; required
    set:                                             # path: new value
      plan.facts.fact_calls.grain: one row per team and day
    remove:                                          # paths
      - plan.assumptions.0

A path names one thing that is there, with dots. A step into a list is a number, counted from 0, or the item's
name, title, concept_id or field. The changed whole must pass today's contract, and every change must change
something.

What can be edited depends on the start point. At `models` what crosses is tables in a database, and the record
only describes them, so nothing can be edited there: a changed description would be untrue of the tables. At
`results` the accepted result tables stay, so of the analysis only what says nothing about how they were made or
what they hold can change.
"""

import copy
import hashlib
import json
from pathlib import Path

import yaml

from src.core.contracts import AnalyticalPlan, ConceptualPlan
from src.points import INTAKE, PLAN, RESULTS

from .setup_file import _Loader

EDITABLE = {INTAKE: ("request", "profiles", "relationships"), PLAN: ("plan",), RESULTS: ("analysis",)}
# Of one analysis: what the Plotter is told and no accepted result was made from, or is claimed to be.
ANALYSIS_FIELDS = ("title", "question", "rationale", "visualisation_goal", "requested_plot")
CONTRACTS = {"plan": ConceptualPlan, "analysis": AnalyticalPlan}
NAMED_BY = ("name", "title", "concept_id", "field")
# Intake has no contract in src/core/contracts.py, so what src/data.py makes is what is asked of an edit.
PROFILE = {"rows": int, "columns": list, "duplicate_rows": int}
COLUMN = {"name": str, "type": str, "nulls": int, "distinct": int, "unique": bool, "unique_non_null": bool,
          "examples": list, "examples_complete": bool, "top_values": list, "bounds": (dict, type(None))}
JOIN = {"from": str, "to": str, "cardinality": str, "orphan_rows": int, "evidence": str}


def load_edit(path: Path) -> dict:
    """The file, checked for its form. `text` is kept so that the run can hold a copy of what was given."""

    def refuse(problem: str):
        raise ValueError(f"Edit {path}: {problem}")

    try:
        text = Path(path).read_text(encoding="utf-8-sig")
        data = yaml.load(text, Loader=_Loader)
    except (OSError, UnicodeError) as error:
        refuse(f"can't be read: {type(error).__name__}")
    except yaml.YAMLError as error:
        refuse(f"not valid YAML ({error})")
    if not isinstance(data, dict) or set(data) - {"reason", "set", "remove"}:
        refuse("it holds `reason`, and `set`, `remove` or both, and nothing else")
    reason, values, removed = data.get("reason"), data.get("set") or {}, data.get("remove") or []
    if not isinstance(reason, str) or not reason.strip():
        refuse("it needs a `reason`, in words")
    if not isinstance(values, dict) or not isinstance(removed, list) or not all(
            isinstance(item, str) for item in [*values, *removed]):
        refuse("`set` is paths with their new values, and `remove` is a list of paths")
    if not values and not removed:
        refuse("it changes nothing")
    try:
        json.dumps(values)
    except (TypeError, ValueError):
        refuse("a value is not one a record can hold; put a date or time in quotes")
    return {"reason": reason.strip(), "set": values, "remove": removed, "text": text,
            "sha256": hashlib.sha256(text.encode()).hexdigest()[:16]}


def apply_edit(edit: dict, start: str, record: dict) -> tuple[dict, list[dict]]:
    """The edited parts of `record`, and what changed: for each path, its value before and after."""

    def refuse(problem: str):
        raise ValueError(f"The edit can't be made: {problem}")

    parts = EDITABLE.get(start)
    if parts is None:
        refuse(f"nothing can be edited at {start}: what crosses there is built tables in a database, which the "
               "record only describes. Edit the plan and start from plan, or leave blocks out with a setup")

    def normal(name: str, value):
        if name not in CONTRACTS:
            return value
        try:
            return CONTRACTS[name].model_validate(value).model_dump(mode="json")
        except ValueError as error:
            refuse(f"the edited {name} doesn't pass today's contract: {' '.join(str(error).split())[:600]}")

    before = {name: normal(name, record[name]) for name in parts}
    after = copy.deepcopy(before)
    changes = []
    for path, value, removing in [*((path, value, False) for path, value in edit["set"].items()),
                                  *((path, None, True) for path in edit["remove"])]:
        steps = path.split(".")
        if steps[0] not in parts:
            refuse(f"'{path}': from {start} only {', '.join(parts)} can be edited")
        if start == RESULTS and not (steps[1:2] == ["warnings"] or (
                steps[1:2] == ["analyses"] and len(steps) > 3 and steps[3] in ANALYSIS_FIELDS)):
            refuse(f"'{path}': the accepted results stay as they are, and this would make them or what is said of "
                   f"them untrue. Only analysis.warnings and, of one analysis, {', '.join(ANALYSIS_FIELDS)} can be "
                   "edited")
        node = after
        for position, step in enumerate(steps):
            key = _key(node, step, path, refuse)
            if position < len(steps) - 1:
                node = node[key]
        old = node[key]
        if removing:
            if len(steps) == 1:
                refuse(f"'{path}' can't be removed as a whole")
            del node[key]
            changes.append({"path": path, "before": old, "removed": True})
        else:
            if type(old) is type(value) and old == value:
                refuse(f"'{path}' already holds that value, so this changes nothing")
            node[key] = value
            changes.append({"path": path, "before": old, "after": value})

    after = {name: normal(name, value) for name, value in after.items()}
    edited = {name: value for name, value in after.items() if value != before[name]}
    if start == INTAKE:
        _check_intake(edited, record["raw_names"], refuse)
    if not edited:
        refuse("it changes nothing")
    return edited, changes


def _key(node, step: str, path: str, refuse):
    if isinstance(node, dict) and step in node:
        return step
    if isinstance(node, list):
        if step.isdecimal() and int(step) < len(node):
            return int(step)
        found = [number for number, item in enumerate(node)
                 if isinstance(item, dict) and step in [item.get(name) for name in NAMED_BY]]
        if len(found) == 1:
            return found[0]
        if found:
            refuse(f"'{path}': more than one item is named {step}; give its number")
    refuse(f"'{path}': there is no {step}")


def _check_intake(parts: dict, raw_names: list[str], refuse) -> None:
    def like(value, shape: dict, where: str) -> None:
        if not isinstance(value, dict) or set(value) != set(shape):
            refuse(f"{where} needs {', '.join(shape)} and nothing else")
        for key, kind in shape.items():
            if not (isinstance(value[key], kind) if isinstance(kind, tuple) else type(value[key]) is kind):
                refuse(f"{where}.{key} is of the wrong kind: {value[key]!r}")

    if "request" in parts and not (isinstance(parts["request"], str) and parts["request"].strip()):
        refuse("the request must be text that isn't empty")
    if "profiles" in parts:
        profiles = parts["profiles"]
        if not isinstance(profiles, dict) or set(profiles) != set(raw_names):
            refuse(f"profiles must hold each source table, and no other: {', '.join(raw_names)}")
        for name, profile in profiles.items():
            like(profile, PROFILE, f"profiles.{name}")
            for number, column in enumerate(profile["columns"]):
                like(column, COLUMN, f"profiles.{name}.columns.{number}")
    if "relationships" in parts:
        if not isinstance(parts["relationships"], list):
            refuse("relationships must be a list")
        for number, join in enumerate(parts["relationships"]):
            like(join, JOIN, f"relationships.{number}")
