import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path

import pandas as pd
from opentelemetry.util.types import AttributeValue
from pydantic import ValidationError, field_validator

from src.core.prompt import ANALYSIS, CONCEPTUAL_MODEL, DIMENSIONAL_MODEL, PLOTTING
from src.core.prompt.analysis import ANALYSIS_PREVIEW_GUIDANCE
from src.core.prompt.conceptual import CONCEPTUAL_REFERENCE_GUIDANCE
from src.tools.analysis_tools import DuckDBAnalysisTools
from src.tools.result_tools import DuckDBResultTools

from .agent_runtime import invoke
from .analysis import checked_plan_schema
from .config import current_settings
from .context_cost import (
    configured_cost_experiments,
    split_stable_and_repair_context,
)
from .core import contracts
from .core.contracts import (
    AcceptedAnalysisResult,
    AnalysisFinding,
    AnalysisSpec,
    AnalyticalPlan,
    ConceptualPlan,
    DimensionalPlan,
    EarlyValidatedAnalysisFinding,
    PlottingPlan,
    ResultFilter,
    ValidationIssue,
    registered_plot_templates,
)
from .modelling_validation import fact_sources
from .setup import AGENT_BLOCKS, current_setup, replacement_tool
from .visualisation import (
    accepted_result_plot_schema,
    plot_capabilities,
    plot_descriptions,
)


def _cards_before_stray_brackets(value) -> tuple[dict, str] | None:
    """Split text that is one JSON object followed only by closing brackets and white space."""
    if not isinstance(value, str):
        return None
    text = value.lstrip()
    try:
        cards, end = json.JSONDecoder().raw_decode(text)
    except (ValueError, RecursionError):  # Very deep nesting goes back like any other unread text.
        return None
    removed = text[end:]
    if not isinstance(cards, dict) or not re.fullmatch(r"\s*[\]}][\]}\s]*", removed):
        return None
    return cards, removed


def checked_summary_schema(emit: Callable) -> type[ConceptualPlan]:
    """Read page cards sent as text when the only fault is stray closing brackets after them."""

    # The model sees this class's name and docstring as its tool, so it keeps both as they were.
    class ConceptualPlan(contracts.ConceptualPlan):
        @field_validator("summary", mode="wrap")
        @classmethod
        def stray_brackets_are_removed(cls, value, check):
            found = _cards_before_stray_brackets(value)
            if found:
                cards, removed = found
                try:
                    summary = check(cards)
                except ValidationError:
                    pass  # Checked again as sent, so the Modeller gets the same error as for any text.
                else:
                    emit("conceptual modelling", "format_fix",
                         "Removed stray characters after the page cards", {"removed": removed})
                    return summary
            return check(value)

    return ConceptualPlan


def _sent(agent: str, stable: dict, repair: dict | None = None, held: dict | None = None) -> list[dict]:
    """The two parts of a message, without the blocks the setup leaves out and with those it adds."""
    own = getattr(current_setup(), agent)
    for block in own.add or ():
        if block not in (held or {}):
            raise ValueError(f"The run holds no {block} to add for the {agent}")
        stable = {**stable, block: held[block]}
    left_out = {key for block in own.leave_out or () for key in AGENT_BLOCKS[agent][block]}
    return [{key: value for key, value in part.items() if key not in left_out}
            for part in (stable, repair or {})]


def _content(stable: dict, repair: dict) -> list[dict]:
    """A part with nothing left in it isn't sent."""
    blocks = split_stable_and_repair_context(stable, repair)
    return [block for block, part in zip(blocks, (stable, repair)) if part]


def _tools(agent: str, holder, today: list) -> list:
    """Today's tools, without those the setup removes and with its replacements in their places."""
    own = getattr(current_setup(), agent)
    replaced = own.replace_tools or {}
    return [replacement_tool(replaced[item.tool_name], item.tool_name, holder)
            if item.tool_name in replaced else item
            for item in today if item.tool_name not in (own.remove_tools or ())]


def conceptual(
    request: str,
    profiles: dict,
    relationships: list[dict],
    emit: Callable,
    feedback: list[ValidationIssue] | None = None,
    previous: ConceptualPlan | None = None,
    *,
    cost_experiments: frozenset[str] | None = None,
    trace_attributes: Mapping[str, AttributeValue] | None = None,
) -> ConceptualPlan:
    experiments = configured_cost_experiments(cost_experiments)
    stable = {
        "request": request,
        "profiles": profiles,
        "candidate_relationships": relationships,
    }
    repair = {
        "previous_plan_issues": [issue.model_dump() for issue in (feedback or [])],
        "previous_plan": previous.model_dump() if previous else None,
    }
    stable, repair = _sent("modeller", stable, repair)
    prompt = (
        _content(stable, repair)
        if "conceptual_cache" in experiments
        else json.dumps({**stable, **repair}, default=str)
    )
    system_prompt = (current_setup().modeller.prompt or CONCEPTUAL_MODEL) + (
        CONCEPTUAL_REFERENCE_GUIDANCE if "conceptual_guidance" in experiments else ""
    )
    return invoke(
        prompt,
        checked_summary_schema(emit),
        "conceptual modelling",
        emit,
        system_prompt,
        cost_experiments=experiments,
        trace_attributes=trace_attributes,
        limits=current_setup().limits("modeller"),
    )


def implement(
    plan: ConceptualPlan,
    profiles: dict,
    relationships: list[dict],
    emit: Callable,
    failure: str = "",
    previous: DimensionalPlan | None = None,
    *,
    cost_experiments: frozenset[str] | None = None,
    trace_attributes: Mapping[str, AttributeValue] | None = None,
) -> DimensionalPlan:
    accepted = plan.model_dump(exclude={"summary"})
    for fact, entry in zip(plan.facts, accepted["facts"]):
        entry["source_datasets"] = fact_sources(plan, fact)
    prompt = _content(*_sent(
        "dbt_engineer",
        {
            "plan": accepted,
            "profiles": profiles,
            "relationships": relationships,
        },
        {
            "previous_failure": failure,
            "previous_implementation": previous.model_dump() if previous else None,
        },
    ))
    return invoke(
        prompt,
        DimensionalPlan,
        "generating dbt models",
        emit,
        current_setup().dbt_engineer.prompt or DIMENSIONAL_MODEL,
        cost_experiments=cost_experiments,
        trace_attributes=trace_attributes,
        limits=current_setup().limits("dbt_engineer"),
    )


def analyse(
    request: str,
    plan: ConceptualPlan,
    model_schemas: dict,
    summaries: dict,
    emit: Callable,
    database: Path,
    feedback: str = "",
    previous: AnalyticalPlan | None = None,
    *,
    held: dict | None = None,
    cost_experiments: frozenset[str] | None = None,
    trace_attributes: Mapping[str, AttributeValue] | None = None,
) -> AnalyticalPlan:
    experiments = configured_cost_experiments(cost_experiments)
    db = DuckDBAnalysisTools(database, list(model_schemas))
    small_previews = "small_analysis_previews" in experiments
    settings = current_settings()

    # Select existing fields; do not classify prose or reinterpret model meaning.
    # Built-model dependencies can explain a derived field even after dbt build.
    semantic_plan = plan.model_dump(exclude={
        "summary": True,
        "dimensions": {"__all__": {"source_datasets"}},
        "facts": {"__all__": {"dimension_links": {"__all__": {"source_paths"}}}},
    })
    for model in semantic_plan["dimensions"] + semantic_plan["facts"]:
        for field in model["output_fields"]:
            field["definition"]["inputs"] = [
                ref for ref in field["definition"]["inputs"] if ref["model"] is not None
            ]

    prompt = _content(*_sent(
        "analyst",
        {
            "request": request,
            "conceptual_plan": semantic_plan,
            "validated_schemas": model_schemas,
            "model_summaries": summaries,
            "available_plots": plot_descriptions(),
            "limits": {
                "max_analyses": settings.max_analyses,
                "max_charts": settings.max_charts,
            },
        },
        {
            "previous_analysis": previous.model_dump() if previous else None,
            "previous_acceptance_error": feedback,
        },
        held,
    ))
    result = invoke(
        prompt,
        checked_plan_schema(database, list(model_schemas), settings.max_charts),
        "analytical interpretation",
        emit,
        (current_setup().analyst.prompt or ANALYSIS)
        + (ANALYSIS_PREVIEW_GUIDANCE if small_previews else ""),
        tools=_tools("analyst", db, [
            db.query_data_small_preview if small_previews else db.query_data,
            db.plot_guide,
        ]),
        cost_experiments=experiments,
        context_directory=database.parent / "context",
        trace_attributes=trace_attributes,
        limits=current_setup().limits("analyst"),
    )

    return result


def interpret(
    spec: AnalysisSpec,
    result: AcceptedAnalysisResult,
    emit: Callable,
    db: DuckDBResultTools,
    feedback: str = "",
    previous: AnalysisFinding | None = None,
    *,
    executed_sql: str,
    cost_experiments: frozenset[str] | None = None,
    trace_attributes: Mapping[str, AttributeValue] | None = None,
) -> AnalysisFinding:
    experiments = configured_cost_experiments(cost_experiments)
    prompt = split_stable_and_repair_context(
        {
            "title": spec.title,
            "question": spec.question,
            "concept_id": spec.concept_id,
            "rationale": spec.rationale,
            "population_definition": spec.population_definition,
            "observation_rule": spec.observation_rule,
            "grain": spec.grain,
            "dimensions": [item.model_dump() for item in spec.dimensions],
            "measures": [item.model_dump() for item in spec.measures],
            "variant_field": spec.variant_field,
            "visualisation_goal": spec.visualisation_goal,
            "executed_sql": executed_sql,
            "result": result.model_dump(),
        },
        {
            "previous_finding_error": feedback,
            "previous_finding": previous.model_dump() if previous else None,
            "registered_evidence": db.registry.snapshot(),
        },
    )
    return invoke(
        prompt,
        EarlyValidatedAnalysisFinding
        if "early_finding_validation" in experiments
        else AnalysisFinding,
        "analytical finding",
        emit,
        ANALYSIS,
        tools=[db.inspect_result],
        cost_experiments=experiments,
        context_directory=db.database.parent / "context",
        trace_attributes=trace_attributes,
    )


def plot(
    spec: AnalysisSpec,
    result: AcceptedAnalysisResult,
    emit: Callable,
    database: Path,
    selection: list[ResultFilter] | None = None,
    *,
    original_request: str,
    frame: pd.DataFrame,
    title: str | None = None,
    held: dict | None = None,
    cost_experiments: frozenset[str] | None = None,
    trace_attributes: Mapping[str, AttributeValue] | None = None,
) -> PlottingPlan:

    db = DuckDBResultTools(
        database=database,
        relation=result.relation,
        columns=set(result.columns),
        frame=frame,
        selection=selection,
    )

    prompt = _content(*_sent(
        "plotter",
        {
            "available_plots": plot_descriptions(),
            "available_plot_arguments": plot_capabilities(),
            "renderer_templates": registered_plot_templates(),
        },
        {
            "title": title or spec.title,
            "question": spec.question,
            "original_request": original_request,
            "presentation_selection": [item.model_dump() for item in (selection or [])],
            "visualisation_goal": spec.visualisation_goal,
            "analytical_result": {
                "population_definition": spec.population_definition,
                "observation_rule": spec.observation_rule,
                "rationale": spec.rationale,
                "row_key": spec.row_key,
                "grain": spec.grain,
                "variant_field": spec.variant_field,
                "requested_plot": spec.requested_plot.model_dump() if spec.requested_plot else None,
                "dimensions": [item.model_dump() for item in spec.dimensions],
                "measures": [item.model_dump() for item in spec.measures],
                "row_count": result.row_count,
                "columns": result.columns,
                "profile": [item.model_dump() for item in result.profile],
                "profile_scope": "Full accepted result; rendering applies presentation_selection",
            },
        },
        held,
    ))

    return invoke(
        prompt,
        accepted_result_plot_schema(
            result, selection, frame=frame, title=title or spec.title
        ),
        "visualisation generation",
        emit,
        current_setup().plotter.prompt or PLOTTING,
        tools=_tools("plotter", db, [
            db.category_counts,
            db.plot_guide,
        ]),
        cost_experiments=cost_experiments,
        trace_attributes=trace_attributes,
        limits=current_setup().limits("plotter"),
    )
