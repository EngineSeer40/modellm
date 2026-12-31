"""Can the reader see every field the analysis marked essential?"""

from ..planned_charts import planned_charts

VERSION = 1
QUESTION = "Is every field marked essential visible on the chart?"
READS = {"pass": "good", "fail": "bad"}
METHOD = {"sources": {}, "own": (
    "No published method. Our own test of a promise FactFlow's contracts declare: each field marked "
    "essential is visible.")}
# Plotly shows these only on hover, or uses them without showing them.
HIDDEN = {"hover_name", "hover_data", "custom_data", "line_group", "animation_group"}


def evaluate(run):
    analyses = (run.record.get("analysis") or {}).get("analyses") or []
    for item, status, position, attempt in planned_charts(run.record):
        if status == "skipped":
            yield item, "doesn't apply", "The chart was skipped"
        elif status == "empty_result":
            yield item, "doesn't apply", "The chart had no rows"
        elif position is None or attempt is None:
            yield item, "can't tell", "The chart can't be matched to one analysis and its plan"
        else:
            yield item, *_judge(analyses[position], attempt)


def _judge(spec: dict, attempt: dict) -> tuple[str, str]:
    fields = [*(spec.get("dimensions") or []), *(spec.get("measures") or [])]
    if not any("role" in field for field in fields):
        return "can't tell", "The record has no role field"
    essential = [field["field"] for field in fields if field.get("role") == "essential"]
    if not essential:
        return "doesn't apply", "No field is marked essential"
    plot = attempt.get("plot") or {}
    if plot.get("function") == "imshow":
        return "can't tell", "imshow draws the whole result without naming its fields"
    if not isinstance(plot.get("columns"), dict):
        return "can't tell", "The record has no plan for the chart"

    where = {}  # Field -> the arguments that hold it.
    for argument, value in plot["columns"].items():
        # A list names several fields; hover_data can also be a dict keyed by field.
        for name in [value] if isinstance(value, str) else value or []:
            where.setdefault(name, []).append(argument)
    # A chart split by a field shows its value.
    split = {selection["field"] for selection in attempt.get("presentation_selection") or []}
    hidden = [f"{name} ({'only in ' + ', '.join(where[name]) if name in where else 'not on the chart'})"
              for name in essential if name not in split and not set(where.get(name, [])) - HIDDEN]
    marked = f"{len(essential)} field(s) marked essential"
    if hidden:
        return "fail", f"{marked}; not visible: {', '.join(hidden)}"
    return "pass", f"{marked}; all are visible"
