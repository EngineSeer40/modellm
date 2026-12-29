"""With no setup, what every agent is sent stays as stored in default_setup_expected.json.

The real agent and runtime code runs; only the Bedrock model is scripted. After an
intended change, rewrite the stored copy and review its diff:

    uv run --frozen --extra dev python tests/test_default_setup.py --write
"""

import dataclasses
import difflib
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import plotly.io as pio
import pytest
import strands
import strands.models

from local_model import LocalModel
from src import agents
from src.core.contracts import (
    AcceptedAnalysisResult,
    AnalysisSpec,
    AnalyticalPlan,
    ConceptualPlan,
    DimensionalPlan,
    ResultColumnProfile,
    ResultFilter,
    ValidationIssue,
)

EXPECTED = Path(__file__).with_name("default_setup_expected.json")


def field(name, kind, inputs, **extra):
    return {"name": name, "description": f"The {name} of a loan", "definition": {
        "kind": kind, "inputs": inputs, **extra}}


PROFILES = {"loans": {"row_count": 3, "columns": [
    {"name": "branch", "type": "VARCHAR", "nulls": 0, "values": ["East", "West"]},
    {"name": "copies", "type": "BIGINT", "nulls": 1, "min": 1, "max": 4},
]}}
RELATIONSHIPS = [{"left": "loans.branch", "right": "loans.branch", "match_rate": 1.0}]
REQUEST = "Which branches lend the most copies? Show it as a bar chart."

CARD = {"headline": "One loan has no copy count", "detail": "The count is missing."}
PLAN = {
    "business_processes": [{"name": "lending", "description": "Books are lent"}],
    "dimensions": [{
        "name": "dim_branch", "business_entity": "branch", "grain": "one row per branch",
        "source_datasets": ["loans"], "natural_key_fields": ["branch"],
        "output_fields": [field("branch", "copy", [{"dataset": "loans", "column": "branch"}])],
        "grain_key_fields": ["branch"],
    }],
    "facts": [{
        "name": "fact_loans", "business_process": "lending", "fact_type": "transaction",
        "grain": "one row per loan", "modelling_rationale": "Each loan is a source row",
        "dimension_links": [{
            "dimension_model": "dim_branch",
            "key_pairs": [{"fact_field": "branch", "dimension_field": "branch"}],
            "source_paths": [{"source_dataset": "loans", "steps": [{"pairs": [{
                "left": {"dataset": "loans", "column": "branch"},
                "right": {"model": "dim_branch", "column": "branch"}}]}]}],
            "unmatched_policy": "null",
        }],
        "output_fields": [
            field("branch", "copy", [{"dataset": "loans", "column": "branch"}]),
            field("lent", "derive",
                  [{"dataset": "loans", "column": "copies"}, {"model": "dim_branch", "column": "branch"}],
                  explanation="Copies lent at a branch"),
            field("source", "constant", [], explanation="Names the source", value="loans"),
        ],
        "grain_key_fields": [],
    }],
    "assumptions": ["A missing copy count stays missing"],
    "unresolved_questions": [],
    "summary": {"question": "Which branches lend the most?", "observations": [CARD],
                "assumptions": [CARD], "open_questions": [],
                "fact_notes": [{"fact": "fact_loans", "headline": "We kept every loan"}]},
}
IMPLEMENTATION = {
    "files": [{"path": "fact_loans.sql", "content": "select 1 as branch"},
              {"path": "schema.yml", "content": "version: 2"}],
    "explanation": "One model",
}
SPEC = {
    "title": "Copies by branch", "question": "How many copies does each branch lend?",
    "concept_id": "lending", "population_definition": "All loans", "observation_rule": None,
    "rationale": "Total per branch", "row_key": ["branch"], "grain": "one row per branch",
    "dimensions": [{"field": "branch", "semantic_type": "categorical", "description": "Branch",
                    "role": "essential"}],
    "measures": [{"field": "copies", "semantic_type": "count", "description": "Copies lent",
                  "additivity": "additive", "role": "essential"}],
    "visualisation_goal": "Compare branches",
    "query": {"sql": "SELECT branch, sum(lent) AS copies FROM main.fact_loans GROUP BY branch"},
}
ANALYSIS = {"analyses": [SPEC], "qualifications": [], "warnings": ["One count is missing"]}
PLOT = {"function": "bar", "columns": {"x": "branch", "y": "copies"}, "options": {}}


def calls(database: Path):
    """Each agent as the workflow calls it: (name, call, scripted answer)."""
    emit = lambda *args: None
    plan = ConceptualPlan.model_validate(PLAN)
    previous_models = DimensionalPlan.model_validate(IMPLEMENTATION)
    previous_analysis = AnalyticalPlan.model_validate(ANALYSIS)
    schemas = {"fact_loans": {"branch": "VARCHAR", "lent": "BIGINT"}}
    summaries = {"fact_loans": {"row_count": 3}}
    issue = ValidationIssue(boundary="plan", code="unknown_column", path="facts.0",
                            message="No such column", expected=["branch"], observed="shelf")
    spec = AnalysisSpec.model_validate({**SPEC, "requested_plot": {
        "plot": "bar", "columns": {"x": "branch", "y": "copies"}}})
    result = AcceptedAnalysisResult(
        result_id="result_00", acceptance_id="accepted", relation='analysis."result_00"',
        row_count=2, columns={"branch": "VARCHAR", "copies": "BIGINT"},
        profile=[ResultColumnProfile(column_name="copies", column_type="BIGINT", min="2",
                                     max="5", count=2)])
    modeller = (REQUEST, PROFILES, RELATIONSHIPS, emit)
    engineer = (plan, PROFILES, RELATIONSHIPS, emit)
    analyst = (REQUEST, plan, schemas, summaries, emit, database)
    return [
        ("modeller", lambda: agents.conceptual(*modeller), PLAN),
        ("modeller_retry", lambda: agents.conceptual(*modeller, feedback=[issue], previous=plan), PLAN),
        ("dbt_engineer", lambda: agents.implement(*engineer), IMPLEMENTATION),
        ("dbt_engineer_retry", lambda: agents.implement(
            *engineer, failure="Compilation Error in model fact_loans", previous=previous_models),
         IMPLEMENTATION),
        ("analyst", lambda: agents.analyse(*analyst), ANALYSIS),
        ("analyst_retry", lambda: agents.analyse(
            *analyst, feedback="The query returned no rows", previous=previous_analysis), ANALYSIS),
        ("plotter", lambda: agents.plot(
            spec, result, emit, database,
            [ResultFilter(field="branch", operator="in", values=["East", "West"])],
            original_request=REQUEST, frame=pd.DataFrame({"branch": ["East", "West"], "copies": [5, 2]}),
            title="Copies by branch: East and West"), PLOT),
    ]


def plain(value):
    """Model constructor arguments as JSON, without library defaults that were not set."""
    if dataclasses.is_dataclass(value):
        value = {key: item for key, item in dataclasses.asdict(value).items() if item is not None}
    elif type(value).__module__.startswith("botocore"):
        value = value._user_provided_options
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    return value


def readable(value):
    """Lay text out for review without losing any of it: order, spacing and escapes included."""
    if isinstance(value, dict):
        return {key: readable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [readable(item) for item in value]
    if isinstance(value, str):
        if value.startswith("{"):
            try:
                parsed = json.loads(value)
            except ValueError:
                pass
            else:
                if json.dumps(parsed) == value:
                    return {"sent_as_json_text": readable(parsed)}
        if "\n" in value:
            return {"sent_as_lines": value.split("\n")}
    return value


def as_without_streamlit(monkeypatch):
    """Importing streamlit, as other tests do, adds a plot template that the agents' own process doesn't have.
    Only that one is taken out, until the test ends; any other change to the list still shows."""
    registry = pio.templates
    monkeypatch.setattr(registry, "_templates", {
        name: template for name, template in registry._templates.items() if name != "streamlit"})
    if registry.default == "streamlit":
        monkeypatch.setattr(registry, "_default", "plotly")


def capture(monkeypatch, directory: Path) -> dict:
    as_without_streamlit(monkeypatch)
    for name in list(os.environ):
        if name.startswith("MODELLM_") or name in {"AWS_REGION", "AWS_DEFAULT_REGION"}:
            monkeypatch.delenv(name)
    captured, current = {}, {}

    class ScriptedBedrock(LocalModel):
        def __init__(self, **config):
            super().__init__()
            self.client = SimpleNamespace(meta=SimpleNamespace(region_name=config["region_name"]))
            current["models"].append(plain(config))

        async def stream(self, messages, tool_specs=None, system_prompt=None, *,
                         tool_choice=None, system_prompt_content=None, **kwargs):
            current["requests"].append(json.loads(json.dumps({
                "system_prompt": system_prompt,
                "system_prompt_blocks": system_prompt_content,
                "messages": messages,
                "tool_choice": tool_choice,
                "tools_and_output_format": tool_specs,
            })))
            self.submissions = iter([(current["output"], current["answer"])])
            async for event in super().stream(messages):
                yield event

    class RecordingAgent(strands.Agent):
        def stream_async(self, prompt, **kwargs):
            schema = kwargs["structured_output_model"]
            current["output"] = schema.__name__
            current["limits"] = {key: value for key, value in kwargs.items()
                                 if key != "structured_output_model"}
            return super().stream_async(prompt, **kwargs)

    monkeypatch.setattr(strands.models, "BedrockModel", ScriptedBedrock)
    monkeypatch.setattr(strands, "Agent", RecordingAgent)
    for name, call, answer in calls(directory / "modellm.duckdb"):
        current.update(answer=answer, models=[], requests=[])
        call()
        assert (len(current["models"]), len(current["requests"])) == (1, 1), name
        request = current["requests"][0]
        if request["system_prompt_blocks"] == [{"text": request["system_prompt"]}]:
            request["system_prompt_blocks"] = "one block holding system_prompt"
        captured[name] = readable({
            "model": current["models"][0],
            **request,
            "output_format_name": current["output"],
            "limits": current["limits"],
        })
    # A retry is stored as what differs from the first call, so its own input is easy to see.
    for name, parts in captured.items():
        first = name.removesuffix("_retry")
        if first != name:
            for part, value in parts.items():
                if value is not None and text(value) == text(captured[first][part]):
                    parts[part] = f"same as {first}"
    return captured


def text(value) -> str:
    return json.dumps(value, indent=1, ensure_ascii=False) + "\n"


def differences(expected: dict, actual: dict) -> list[str]:
    """One diff for each changed part of each call; key order counts, as it is sent."""
    found = []
    for call in dict.fromkeys([*expected, *actual]):
        before, after = expected.get(call, {}), actual.get(call, {})
        for part in dict.fromkeys([*before, *after]):
            old, new = text(before.get(part)), text(after.get(part))
            if old != new:
                lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(),
                                                  "stored", "sent now", lineterm="", n=2))
                found.append("\n".join([f"== {call}: {part}", *(line[:400] for line in lines[:40])]))
    return found


def test_every_agent_is_sent_what_is_stored(monkeypatch, tmp_path):
    actual = capture(monkeypatch, tmp_path)
    found = differences(json.loads(EXPECTED.read_text(encoding="utf-8")), actual)
    if found:
        names = ", ".join(item.split("\n", 1)[0][3:] for item in found)
        pytest.fail(f"What the agents are sent has changed in: {names}\n"
                    "If intended, see this file's docstring to rewrite the stored copy.\n\n"
                    + "\n\n".join(found[:8]), pytrace=False)


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        sys.exit(__doc__)
    with pytest.MonkeyPatch.context() as patch, tempfile.TemporaryDirectory() as folder:
        EXPECTED.write_text(text(capture(patch, Path(folder))), encoding="utf-8")
    print(f"Wrote {EXPECTED}")
