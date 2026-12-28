"""Run-scoped declarations. Explanations communicate intent; references are checked."""

import re
from copy import deepcopy
from string import Formatter
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTRACT_VERSION = 8


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ValidationIssue(Contract):
    boundary: str
    code: str
    path: str
    message: str
    expected: Any = None
    observed: Any = None

    def __str__(self):
        return f"{self.path}: {self.message}"


class FieldRef(Contract):
    dataset: str | None = Field(
        default=None,
        description="An uploaded file: exact dataset from this run's profile. Null when model is given",
    )
    model: str | None = Field(
        default=None,
        description="A model declared in this plan. Null when dataset is given",
    )
    column: str = Field(
        min_length=1, description="Exact column name, including spaces and punctuation"
    )

    @model_validator(mode="after")
    def reference_target(self):
        if "" in (self.dataset, self.model) or (self.dataset is None) == (self.model is None):
            raise ValueError(
                "A reference needs a column and exactly one of dataset or model: give exactly one, and leave the other null"
            )
        return self


class OutputKeyPair(Contract):
    fact_field: str
    dimension_field: str


class MatchPair(Contract):
    left: FieldRef
    right: FieldRef


class MatchStep(Contract):
    pairs: list[MatchPair] = Field(
        min_length=1,
        description="Equality comparisons applied jointly; all right endpoints name one destination. Normalize values through declared outputs before matching; no implicit transformation or tie-breaking.",
    )


class SourceMatchPath(Contract):
    source_dataset: str
    steps: list[MatchStep] = Field(min_length=1)


class FactDimensionLink(Contract):
    dimension_model: str
    key_pairs: list[OutputKeyPair] = Field(
        min_length=1,
        description="References to canonical outputs; supports composite keys",
    )
    source_paths: list[SourceMatchPath] = Field(min_length=1)
    unmatched_policy: Literal["null", "unknown_member", "exclude"]
    unmatched_explanation: str | None = Field(default=None, description="Intent and consequence of the selected policy, not a replacement policy. unknown_member requires a dimension member actually emitted by dbt.")


# ----- CONCEPTUAL -----


class FieldDefinition(Contract):
    kind: Literal["copy", "derive", "constant", "generate"]
    inputs: list[FieldRef] = Field(
        description="copy: one reference; derive: actual inputs; constant/generate: empty list"
    )
    explanation: str | None = Field(
        default=None,
        description="Canonical transformation intent, constant purpose or genuine independent generation; dbt writes the SQL. No rules introduced solely by the current analytical request. Name dependencies in inputs, not just prose.",
    )
    value: Any = Field(
        default=None,
        description="For constant: actual JSON scalar (string, number, boolean or null); otherwise omit",
    )

    @model_validator(mode="after")
    def definition_shape(self):
        if self.kind == "copy" and len(self.inputs) != 1:
            raise ValueError("copy needs exactly one input reference")
        if self.kind == "derive" and not self.inputs:
            raise ValueError("derive needs its actual field inputs")
        if self.kind in {"constant", "generate"} and self.inputs:
            raise ValueError(
                f"{self.kind} has no field inputs; use derive for input-dependent values"
            )
        if self.kind != "copy" and not (self.explanation and self.explanation.strip()):
            raise ValueError(f"{self.kind} needs an explanation")
        if self.kind == "constant":
            if "value" not in self.model_fields_set:
                raise ValueError(
                    "constant needs an explicit value, including null when intended"
                )
            if self.value is not None and type(self.value) not in (
                str,
                int,
                float,
                bool,
            ):
                raise ValueError("constant value must be a JSON scalar")
        elif self.value is not None:
            raise ValueError("Only constant has a literal value")
        return self


class ModelOutput(Contract):
    name: str = Field(
        min_length=1,
        description="Exact output column dbt must emit; declare it only once",
    )
    description: str = Field(min_length=1, description="Canonical business meaning and relevant units; does not override the definition or introduce request-specific rules")
    definition: FieldDefinition
    additivity: Literal["additive", "semi_additive", "non_additive"] | None = Field(
        default=None,
        description="Measure metadata on this output: declared additivity for a measure, null for a non-measure. A numeric type alone does not make a field a measure.",
    )


class BusinessProcessPlan(Contract):
    name: str
    description: str


class DimensionPlan(Contract):
    name: str = Field(pattern=r"^dim_[a-z][a-z0-9_]*$")
    business_entity: str
    grain: str
    source_datasets: list[str] = Field(
        description="The uploaded files whose rows or values build this dimension, by their exact names in the supplied profiles, including one used only to set a range such as a calendar's dates; never a planned dim_ or fact_ table."
    )
    natural_key_fields: list[str] = Field(
        description="Declared identity outputs, or an empty list"
    )
    surrogate_key: str | None = None
    output_fields: list[ModelOutput] = Field(min_length=1)
    grain_key_fields: list[str] = Field(
        description="Outputs whose combined uniqueness is justified; otherwise an empty list"
    )


class FactPlan(Contract):
    name: str = Field(pattern=r"^fact_[a-z][a-z0-9_]*$")
    business_process: str
    fact_type: Literal[
        "transaction", "periodic_snapshot", "accumulating_snapshot", "factless"
    ]
    grain: str
    modelling_rationale: str = Field(
        min_length=1,
        description="Source-supported process or state and why its grain exists independently of rules introduced by the current request. Review context, not proof of reusability.",
    )
    dimension_links: list[FactDimensionLink] = Field(
        description="Declared links, or an empty list for a fact without dimensions"
    )
    output_fields: list[ModelOutput] = Field(
        min_length=1,
        description="Every output once, with measure metadata on measure fields",
    )
    grain_key_fields: list[str] = Field(
        description="Outputs whose combined uniqueness is justified; otherwise an empty list"
    )


class SummaryCard(Contract):
    headline: str = Field(
        description="One short point in plain English, 10 words at most, with no jargon or column names. Use a real figure where it helps, but only one that appears in the supplied profiles or candidate relationships; never estimate or calculate one. Leave the reason to the detail. For example, for a library: 310 of 4,000 loans have no member recorded"
    )
    detail: str = Field(description="The plain explanation behind the headline, in one or two short sentences. Say only what the data shows. The same rule applies to figures here. When a value is missing, say that it is missing and what that limits, never why it is missing or what kind of customer or sale it might be")


class FactNote(Contract):
    fact: str = Field(description="The fact model name")
    headline: str = Field(
        description="One short plain-English sentence, 18 words at most, as you would say it to the person who asked, on why you built it this way for their question. Give the main reason, not every use. For example, for a library: We kept every loan separate, so late returns can be counted for each book and each member"
    )


class PlanSummary(Contract):
    question: str = Field(
        description="What the person wants to know, as one plain-English question of 15 words at most that covers every topic in the request and names no charts. For example, for a library: Which branches are busiest, which members stop borrowing, and do reminders help?"
    )
    observations: list[SummaryCard] = Field(
        description="What you noticed in the source data that shaped the model"
    )
    assumptions: list[SummaryCard] = Field(
        description="The plan's assumptions restated as headlines: same items, same order, detail is the plain explanation. Adds no new caveats."
    )
    open_questions: list[SummaryCard] = Field(
        description="The plan's unresolved_questions restated as headlines, each asked as a question: same items, same order, detail is the plain explanation. Adds no new caveats."
    )
    fact_notes: list[FactNote] = Field(description="One entry per fact")


class ConceptualPlan(Contract):
    business_processes: list[BusinessProcessPlan]
    dimensions: list[DimensionPlan]
    facts: list[FactPlan]
    assumptions: list[str] = Field(description="Chosen interpretations materially affecting the proposed model or safe analytical use, with affected model/field and consequence; not observed facts, request overrides or repetitions of field/link semantics. Empty list if none.")
    unresolved_questions: list[str] = Field(description="Unsettled uncertainty materially affecting model grain, keys, relationships, field meaning or safe analytical use; state the affected model/field and consequence. No hypothetical enrichment, repeated field/link caveats or request-only analytical choices. Empty list if none.")
    summary: PlanSummary | None = Field(
        default=None,
        description="Plain-English restatement for a non-specialist reader; not a modelling decision",
    )


def upgrade_record(record: dict) -> dict:
    """Return a recorded object in today's shape, for code that reads older records.

    Takes plain data and leaves it unchanged; a record already in today's shape
    comes back equal. Never apply it to an agent's output: agents' formats are strict.
    """
    record = deepcopy(record)
    for fact in record.get("facts", []):
        fact.pop("source_datasets", None)  # Removed in contract 8.
    _drop_recorded_kinds(record)
    _move_recorded_filters(record)
    return record


def _drop_recorded_kinds(value) -> None:
    """Remove contract 7's kind from references and queries, wherever they sit.

    A kind that contradicts its names stays, so that validation rejects the record.
    Field definitions also have a kind, with other values and keys; it is kept.
    """
    if isinstance(value, dict):
        kind, keys = value.get("kind"), set(value)
        if kind in ("source", "model") and "column" in keys and keys <= {"kind", "dataset", "model", "column"}:
            named, other = ("dataset", "model") if kind == "source" else ("model", "dataset")
            if value.get(named) and value.get(other) is None:
                del value["kind"]
        elif kind in ("direct", "qualified") and "sql" in keys and keys <= {"kind", "sql", "qualification_id"}:
            qualification = value.get("qualification_id")
            if (qualification is None) if kind == "direct" else bool(qualification):
                del value["kind"]
    if isinstance(value, (dict, list)):
        for item in value.values() if isinstance(value, dict) else value:
            _drop_recorded_kinds(item)


def _move_recorded_filters(value) -> None:
    """Remove contract 7's filters from recorded plotting plans, wherever they sit.

    A recorded attempt keeps the filter as its presentation_selection. Events
    reporting a rendered chart have a plan's shape and are left as they are.
    """
    if isinstance(value, dict):
        plot = value.get("plot")
        if _is_recorded_plot(plot):
            value.setdefault("presentation_selection", plot.pop("filters"))
        elif _is_recorded_plot(value):
            del value["filters"]
        for key, item in value.items():
            if not (key == "detail" and value.get("kind") == "contract_check"):
                _move_recorded_filters(item)
    elif isinstance(value, list):
        for item in value:
            _move_recorded_filters(item)


def _is_recorded_plot(value) -> bool:
    return (isinstance(value, dict) and {"function", "columns", "filters"} <= set(value)
            <= {"function", "columns", "filters", "options"} and isinstance(value["filters"], list))


# ----------------------


class DbtFile(Contract):
    path: str = Field(
        description="Flat planned dim_*.sql/fact_*.sql filename or schema.yml",
        pattern=r"^(?:dim_[a-z][a-z0-9_]*\.sql|fact_[a-z][a-z0-9_]*\.sql|schema\.yml)$",
    )
    content: str


class DimensionalPlan(Contract):
    files: list[DbtFile] = Field(description="Distinct flat paths: exactly the planned SQL models and one schema.yml; no sources declarations")
    explanation: str = Field(description="Implementation, limitations and actual repairs of the accepted plan; introduces no new business, relationship or cardinality assumptions")

    @model_validator(mode="after")
    def complete_files(self):
        paths = [file.path for file in self.files]
        if len(paths) != len(set(paths)):
            raise ValueError("dbt file paths must be distinct")
        if paths.count("schema.yml") != 1:
            raise ValueError("dbt implementation requires exactly one schema.yml")
        return self


FIELD_ROLE_DESCRIPTION = "essential: the reader must be able to see this field to answer the question. supporting: it explains or qualifies what is essential, such as an identifier, a denominator or a sample count. Mark only what the question needs as essential."


class AnalysisDimension(Contract):
    field: str
    semantic_type: Literal[
        "temporal", "categorical", "ordinal", "geographic", "identifier", "other"
    ] = Field(description="temporal: a date or time. categorical: names or groups with no order. ordinal: groups with a natural order. geographic: a place or a position on the ground, in any coordinate system; the description must say which system and unit. identifier: names one record. other: anything else, including a continuous numeric position or distance.")
    description: str = Field(description="Meaning of this returned column, including known units, coordinate reference system, bin boundaries or time grain where relevant. Define the data; leave visual channel decisions to Plotting.")
    role: Literal["essential", "supporting"] | None = Field(default=None, description=FIELD_ROLE_DESCRIPTION)


class RatioComponents(Contract):
    numerator_field: str = Field(min_length=1, description="Exact numeric column projected by this analysis's final SELECT; not an internal expression or conceptual quantity")
    denominator_field: str = Field(min_length=1, description="Exact numeric denominator column projected by this analysis's final SELECT; select it explicitly if used inside a ratio")
    scale: float = 1.0


class AnalysisMeasure(Contract):
    field: str
    semantic_type: Literal[
        "count",
        "currency",
        "percentage",
        "ratio",
        "quantity",
        "duration",
        "numeric",
        "other",
    ]
    description: str = Field(description="Quantity represented by this returned column, its known unit and calculation basis, such as a total, average, count or rate. Define the quantity rather than a visual channel; role marks whether it is essential or supporting.")
    additivity: Literal["additive", "semi_additive", "non_additive"]
    components: RatioComponents | None = None
    role: Literal["essential", "supporting"] | None = Field(default=None, description=FIELD_ROLE_DESCRIPTION)


class SharedQualification(Contract):
    qualification_id: str = Field(
        min_length=1,
        description="Run-local ID that a query names as its qualification_id to read this population",
    )
    sql: str = Field(min_length=1, description="SELECT over validated main models; may join them and must project every field required by the queries that read it, including segmentation dimensions")
    row_key: list[str] | None = Field(default=None, description="Returned columns whose values together identify one row, read from the SQL as written. Empty list if no combination does.")
    grain: str = Field(description="What one row of the base qualifying population represents. Must agree with row_key.")
    population_definition: str = Field(description="Base population interpretation; a view may select a subset and declares its own output population")


class QueryDefinition(Contract):
    sql: str = Field(
        min_length=1,
        description="Without a qualification_id: a SELECT over validated main models. With a qualification_id: a SELECT over __modellm_population only, with no joins to main models. Enrich required fields inside SharedQualification.sql.",
    )
    qualification_id: str | None = Field(
        default=None,
        min_length=1,
        description="ID of a SharedQualification in this proposal, when the query reads that shared population; null when it reads the built main models",
    )

    @model_validator(mode="after")
    def population_is_named(self):
        if self.qualification_id is None and "__modellm_population" in self.sql.lower():
            raise ValueError(
                "A query that reads __modellm_population needs the qualification_id of the SharedQualification that defines it"
            )
        return self


class RequestedPlot(Contract):
    plot: str = Field(description="Name from available_plots for the visual form the request asks for")
    columns: dict[str, str] = Field(description="The plot's position and value arguments mapped to exact returned columns, such as x, y and z, or lat and lon. Leave colour, size, facets and hover to Plotting")
    unmet: str | None = Field(default=None, description="Why these rows cannot be prepared for this plot, based on the facts returned about them. Null when they are prepared. Gaps in a grid are not a reason.")


class AnalysisSpec(Contract):
    title: str = Field(description="Display name for this analytical result; do not promise a chart type or transformation the result cannot support")
    question: str = Field(description="Specific analytical question answered by this result, distinct from the broader original request")
    query: QueryDefinition
    concept_id: str = Field(
        min_length=1, description="Groups related analyses of one concept in the dashboard; does not itself create figures"
    )
    population_definition: str = Field(min_length=1, description="Who or what is included after qualification and query filters, including denominator scope where relevant")
    observation_rule: str | None = Field(description="Quality, calculation or grouping rules actually applied to observations beyond the stated population and row grain; null when none. Describe data treatment, not chart choices or renderer-capability claims.")
    variant_field: str | None = Field(
        default=None,
        description="Exact result column whose values identify alternate views. Each distinct value, including a null-valued group, creates a separate figure from matching rows. Selects rows, not measure columns or individual readings. Leave variant_field null to render the result once.",
    )
    rationale: str = Field(description="Why the SQL method, preparation and chosen observation grain answer the question, with evidence for methodological choices and limitations. Explain the analysis rather than prescribing visual channels, asserting outcomes or inventing renderer restrictions.")
    row_key: list[str] | None = Field(default=None, description="Returned columns whose values together identify one row, read from the SQL as written. Empty list if no combination does.")
    grain: str = Field(description="What one result row represents. Must agree with row_key.")
    dimensions: list[AnalysisDimension]
    measures: list[AnalysisMeasure]
    requested_plot: RequestedPlot | None = Field(default=None, description="The visual form the original request names for this result, and the returned columns that give its positions and values. It records the request rather than choosing an encoding. Null when the request names no form.")
    visualisation_goal: str = Field(
        description="Essential comparisons, relationships or patterns from the original request that a reader should assess using the returned rows, distinguished from supporting context. State evidence-based data limitations and any unmet requirement. Leave visual channels to Plotting; do not replace the requested purpose with a fallback, promise uncomputed transformations or assert outcomes."
    )

class AnalyticalPlan(Contract):
    analyses: list[AnalysisSpec] = Field(min_length=1)
    qualifications: list[SharedQualification] = Field(
        description="Shared populations that queries name by qualification_id; otherwise an empty list"
    )
    warnings: list[str] = Field(
        description="User-facing analytical assumptions and remaining limitations; not instructions to Plotting. Empty list if none"
    )


class ResultFilter(Contract):
    field: str = Field(description="Exact accepted-result field")
    operator: Literal["eq", "in", "is_null"]
    values: list[Any] = Field(
        description="JSON scalar values: eq takes one, in takes one or more, is_null takes an empty list"
    )

    @model_validator(mode="after")
    def cardinality(self):
        if any(type(value) not in (str, int, float, bool) for value in self.values):
            raise ValueError(
                "Filter values must be non-null JSON scalars; use is_null for null"
            )
        if (
            self.operator == "eq"
            and len(self.values) != 1
            or self.operator == "in"
            and not self.values
            or self.operator == "is_null"
            and self.values
        ):
            raise ValueError(
                "Filter values must match the operator: eq=one, in=nonempty, is_null=none"
            )
        return self


class EvidenceAggregate(Contract):
    function: Literal["count_rows", "count_distinct", "sum", "avg", "min", "max"]
    field: str | None = Field(
        default=None,
        description="No field for count_rows; an exact accepted-result field for every other operation",
    )

    @model_validator(mode="after")
    def field_required(self):
        if (self.function == "count_rows") != (self.field is None):
            raise ValueError("Only count_rows takes no field")
        return self


class EvidenceSort(Contract):
    field: str = Field(
        description="Exact projected/group field or aggregate alias; no SQL suffix"
    )
    direction: Literal["asc", "desc"]
    nulls: Literal["first", "last"] = "last"


class EvidenceRequest(Contract):
    kind: Literal["rows", "summary"]
    fields: list[str] = Field(
        default_factory=list,
        description="rows: exact result columns to project; summary: empty",
    )
    group_by: list[str] = Field(default_factory=list)
    aggregates: dict[str, EvidenceAggregate] = Field(
        default_factory=dict,
        description="summary: output alias to aggregate operation; rows: empty",
    )
    filters: list[ResultFilter] = Field(default_factory=list)
    order_by: list[EvidenceSort] = Field(default_factory=list)
    limit: int = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def request_shape(self):
        if self.kind == "rows" and (
            not self.fields or self.group_by or self.aggregates
        ):
            raise ValueError("rows needs fields and no group_by/aggregates")
        if self.kind == "summary" and (self.fields or not self.aggregates):
            raise ValueError("summary needs aggregates and no projected fields")
        return self


class EvidenceRowRef(Contract):
    evidence_id: str = Field(
        description="ID returned by inspect_result for this accepted result"
    )
    row_id: str = Field(
        description="Stable row ID returned with that evidence; never an invented position"
    )


class FindingCell(Contract):
    row: str = Field(description="Alias in this statement's selected_rows")
    column: str = Field(description="Exact column of the stored evidence row")


class FindingStatement(Contract):
    template: str = Field(
        min_length=1,
        description="Outcome text with simple {placeholders}. Bind observed values/dates/labels to evidence; comparisons bind relevant endpoints and labels. Quantitative changes/factors, including verbal multipliers, require returned evidence, not arithmetic invented in prose. Supplied methodology constants may appear in prose. Evidence must match the claimed population: a subgroup row is not an overall total.",
    )
    selected_rows: dict[str, EvidenceRowRef] = Field(
        description="Alias to stored evidence row. Every selected alias must be used by at least one binding in this statement; do not include unused context rows. Bind relevant labels and values for each cited row.",
    )
    bindings: dict[str, FindingCell] = Field(
        description="Exactly one entry per distinct template placeholder, with no extra entries. Each binding names an alias in this statement's selected_rows and an exact evidence column. Use every selected alias.",
    )


class AnalysisFinding(Contract):
    statements: list[FindingStatement] = Field(min_length=1)
    caveats: list[str] = Field(
        description="Residual limitations and supplied methodology after selecting valid claims; never an excuse for a false statement. No new unbound observed numerical claims, populations or business calculations. Report observed values through bound statements. Empty list if none."
    )


def finding_statement_structure_errors(statement: FindingStatement) -> list[str]:
    """Shared shape checks for SDK correction and final rendering; never resolve evidence here."""
    errors, placeholders = [], set()
    try:
        parts = list(Formatter().parse(statement.template))
    except ValueError as exc:
        return [f"invalid template: {exc}"]
    for _, field, format_spec, conversion in parts:
        if field is not None:
            if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", field) or format_spec or conversion:
                errors.append(f"placeholder {field!r} must be a simple name without formatting or conversions")
            placeholders.add(field)
    if placeholders != set(statement.bindings):
        errors.append(
            f"placeholders without bindings {sorted(placeholders - set(statement.bindings))}; "
            f"bindings without placeholders {sorted(set(statement.bindings) - placeholders)}"
        )
    referenced_rows = {binding.row for binding in statement.bindings.values()}
    selected_aliases = set(statement.selected_rows)
    if referenced_rows != selected_aliases:
        errors.append(
            f"unused selected aliases {sorted(selected_aliases - referenced_rows)}; "
            f"undeclared bound aliases {sorted(referenced_rows - selected_aliases)}. "
            "Every selected alias must be used by a binding; remove unused selections or bind their relevant evidence values."
        )
    return errors


class EarlyValidatedAnalysisFinding(AnalysisFinding):
    # Opt-in schema: Strands returns these errors to its existing tool loop,
    # avoiding a fresh invocation and another full evidence snapshot for shape errors.
    @model_validator(mode="after")
    def validate_statement_structure(self):
        errors = [f"Statement {index}: {error}"
                  for index, statement in enumerate(self.statements, 1)
                  for error in finding_statement_structure_errors(statement)]
        if errors:
            raise ValueError("Finding evidence validation failed:\n" + "\n".join(errors))
        return self


class ResultColumnProfile(Contract):
    column_name: str
    column_type: str
    min: str | None = None
    max: str | None = None
    approx_unique: int | None = None
    avg: str | None = None
    std: str | None = None
    q25: str | None = None
    q50: str | None = None
    q75: str | None = None
    count: int
    null_percentage: str | float | None = None


class AcceptedAnalysisResult(Contract):
    result_id: str
    acceptance_id: str = Field(default_factory=lambda: uuid4().hex)
    relation: str
    row_count: int
    columns: dict[str, str]
    profile: list[ResultColumnProfile]


def registered_plot_templates() -> list[str]:
    """Use the installed Plotly registry for both agent guidance and validation."""
    from plotly.io import templates

    return sorted(templates)


def validate_plot_template(options: dict) -> None:
    if "template" in options and options["template"] not in registered_plot_templates():
        raise ValueError(
            f"Unknown Plotly template: {options['template']!r}. "
            f"Use a registered template name: {', '.join(registered_plot_templates())}"
        )


class PlottingPlan(Contract):
    function: str = Field(description="One Plotly function listed in available_plots whose operation and required data shape fit the accepted result")
    columns: dict[str, Any] = Field(
        description="Column arguments for the chosen Plotly function, mapped to exact accepted field names or supported lists of names. hover_data takes a list of field names, not an object. Native heatmap/contour use x/y/z fields for already-calculated grid cells. No data arrays or presentation settings."
    )
    options: dict[str, Any] = Field(
        description="Scalar presentation options listed for the chosen function in available_plot_arguments; template must be a registered name from renderer_templates. Never field references or data arrays. Empty object if none."
    )

    @model_validator(mode="after")
    def column_mappings(self):
        for value in self.columns.values():
            if isinstance(value, str):
                continue
            if (
                not isinstance(value, list)
                or not value
                or any(not isinstance(name, str) for name in value)
            ):
                raise ValueError(
                    "A plot column mapping must be one field name or a nonempty list of field names"
                )
        if any(
            not isinstance(value, (str, int, float, bool))
            for value in self.options.values()
        ):
            raise ValueError(
                "Plot presentation options must be scalar strings, numbers or booleans"
            )
        # Strands returns validation errors to the current tool loop for correction.
        validate_plot_template(self.options)
        return self
