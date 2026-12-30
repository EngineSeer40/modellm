"""Was the chart the request named drawn, or did the Analyst say why not?"""

from .essential_visible import planned_charts

VERSION = 1
QUESTION = "Is the requested chart drawn, or its absence explained?"
# A chart not drawn but explained keeps the promise, as the question says.
READS = {"pass": "good", "unmet": "good", "fail": "bad"}
METHOD = {"sources": {}, "own": (
    "No published method. Our own test of a promise FactFlow's contracts declare: the requested "
    "chart is drawn, or why not.")}


def evaluate(run):
    analyses = (run.record.get("analysis") or {}).get("analyses") or []
    drawn, unmatched = {}, False
    for _, status, position, attempt in planned_charts(run.record):
        if status == "accepted":
            function = ((attempt or {}).get("plot") or {}).get("function")
            if position is None or function is None:
                unmatched = True  # It could be any analysis's chart.
            else:
                drawn.setdefault(position, []).append(function)
    for position, spec in enumerate(analyses):
        yield f"{position}: {spec.get('title')}", *_judge(spec, drawn.get(position), unmatched)


def _judge(spec: dict, functions: list | None, unmatched: bool) -> tuple[str, str]:
    if "requested_plot" not in spec:
        return "can't tell", "The record has no requested_plot field"
    requested = spec["requested_plot"]
    if requested is None:
        return "doesn't apply", "No requested chart is recorded"
    if unmatched:
        return "can't tell", "A drawn chart can't be matched to one analysis and its plan"
    if not functions:
        return "doesn't apply", "No chart was drawn: it was skipped or had no rows"
    wanted, used = requested["plot"], ", ".join(dict.fromkeys(functions))
    if set(functions) == {wanted}:
        return "pass", f"Requested {wanted}, and drawn with it"
    if requested.get("unmet"):
        return "unmet", f"Requested {wanted}, drawn with {used}. The Analyst said: {requested['unmet']}"
    return "fail", f"Requested {wanted}, drawn with {used}, and the Analyst gave no reason"
