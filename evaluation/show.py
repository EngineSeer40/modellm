"""A run as plain text, from its record and its scores. Nothing is written and the database isn't opened."""

import json
import shlex
from pathlib import Path
from textwrap import TextWrapper

from src.core.contracts import upgrade_record
from src.points import CHARTS, INTAKE, MODELS, PAGE, PLAN, POINTS, RESULTS
from src.ui.progress import duration_label
from src.ui.story import agent_groups, model_label

from .scoring import SCORES, case_path, load_evaluators, load_record, reached, read_scores, scores_path

ROOT = Path(__file__).parents[1]
# Where a run ID is looked up. The same run in two places is taken from the first.
PLACES = tuple(ROOT / place for place in ("evaluation/runs", "saved_runs", "runs/prod-local", "runs"))
WIDTH = 110
LINES = 10  # For each point's view, apart from its scores.
MADE_BY = {INTAKE: "Python", PLAN: "Modeller", MODELS: "dbt engineer", RESULTS: "Analyst",
           CHARTS: "Plotter", PAGE: "Python"}
# The record's usage names each agent by its contract, not by its name on the page.
PAGE_NAMES = {"Conceptual": "Modeller", "dbt": "dbt engineer", "Analysis": "Analyst", "Plotting": "Plotter"}
CHANNELS = {"color": "colour", "lat": "latitude", "lon": "longitude", "line_group": "line group",
            "facet_col": "panel column", "facet_row": "panel row", "hover_name": "hover title"}


def find_run(argument: str, places=PLACES) -> Path:
    """A run folder, or a run ID or the start of one."""
    path = Path(argument)
    if (path / "result.json").is_file():
        return path
    matches = {}
    if argument and path.name == argument:
        for place in places:
            for folder in sorted(Path(place).glob("*")):
                if folder.name.startswith(argument) and (folder / "result.json").is_file():
                    matches.setdefault(folder.name, folder)
    if argument in matches:
        return matches[argument]
    if len(matches) == 1:
        return next(iter(matches.values()))
    if matches:
        listed = "\n".join(f"  {name}  ({folder.parent})" for name, folder in sorted(matches.items()))
        raise ValueError(f"'{argument}' matches {len(matches)} runs. Give more of the ID:\n{listed}")
    if path.is_dir():
        raise ValueError(f"Not a run: no result.json in {path}")
    raise ValueError(f"No run matches '{argument}' in {', '.join(str(place) for place in places)}")


def show(folder: Path, scores: Path = SCORES) -> str:
    folder = Path(folder).resolve()
    record = load_record(folder)
    run_id = record["run_id"]
    found = read_scores(run_id, scores)
    attached = {point for point, _, _ in load_evaluators()}
    how_to_score = f"uv run --frozen python -m evaluation score {shlex.quote(str(folder))}"

    lines = [f"Run {run_id}", f"Status: {record.get('status', 'not recorded')}"]
    lines += _safely(lambda: _case(run_id, scores))
    lines += _safely(lambda: _wrap(f"Final message: {_final_message(record)}", after="  "))
    lines += ["", "Request"]
    lines += _safely(lambda: [line for paragraph in str(record.get("request") or "not recorded").splitlines()
                              for line in (_wrap(paragraph, "  ") or [""])])

    stopped = next((point for point in POINTS if not reached(record, point)), PAGE)
    for number, point in enumerate(POINTS, 1):
        lines += ["", f"{number}. {point}  (made by {MADE_BY[point]})"]
        if reached(record, point):
            lines += _safely(lambda: VIEWS[point](record))
        else:
            lines.append("  Never reached by this run.")
        if record.get("status") == "failed" and point == stopped:
            lines += _safely(lambda: _wrap(f"The run stopped here with this error: {record.get('error')}", "  "))
        own = [score for score in found if score["point"] == point]
        if own:
            lines += _safely(lambda: _scores(own))
        elif point in attached and reached(record, point):
            lines += ["  Not scored yet. To score this run:", f"    {how_to_score}"]

    lines += ["", "Cost and time"]
    lines += _safely(lambda: _cost(record))
    lines += ["", "Files"]
    lines += _safely(lambda: _files(record, folder))
    if found:
        lines.append(f"  Scores: {scores_path(run_id, scores).resolve()}")
    elif any(reached(record, point) for point in attached):
        lines += ["  Scores: not scored yet. To score this run:", f"    {how_to_score}"]
    else:
        lines.append("  Scores: none. No check applies to any point this run reached.")
    return "\n".join(lines) + "\n"


def _case(run_id: str, scores: Path) -> list[str]:
    path = case_path(run_id, scores)
    if not path.is_file():
        return []
    case = json.loads(path.read_text(encoding="utf-8"))
    return [f"Case: {case['case']} (data {case['data_level']}, request {case['request_level']})"]


def _safely(view) -> list[str]:
    """One odd part of a record doesn't stop the rest from printing."""
    try:
        return view()
    except Exception as error:
        return _wrap(f"This can't be shown: {type(error).__name__}: {error}", "  ")


def _wrap(text, indent: str = "", after: str = "", most: int | None = None) -> list[str]:
    """Lines of at most WIDTH that never split a word or a name. With `most`, the rest is left off."""
    return TextWrapper(width=WIDTH, initial_indent=indent, subsequent_indent=indent + after,
                       max_lines=most, placeholder=" ...", break_long_words=False,
                       break_on_hyphens=False).wrap(str(text))


def _fit(items: list[list[str]], noun: str, limit: int = LINES) -> list[str]:
    """Whole items up to the line limit, then how many are left."""
    if sum(map(len, items)) <= limit:
        return [line for item in items for line in item]
    lines, shown = [], 0
    for item in items:
        if len(lines) + len(item) > limit - 1:
            break
        lines += item
        shown += 1
    return [*lines, f"  ... and {len(items) - shown} more {noun}"]


def _names(names, most: int = 6) -> str:
    names = [str(name) for name in names]
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _final_message(record: dict) -> str:
    messages = [event.get("message") for event in record.get("events") or []
                if event.get("stage") == "dashboard completion"]
    return messages[-1] if messages else record.get("error") or "not recorded"


def _intake(record: dict) -> list[str]:
    files = [_wrap(f"{name}: {profile.get('rows', '?')} rows, {len(profile.get('columns') or [])} columns", "  ")
             for name, profile in record["profiles"].items()]
    joins = []
    for join in record.get("relationships") or []:
        unmatched = join.get("orphan_rows")
        detail = [str(join["cardinality"])] if join.get("cardinality") else []
        if unmatched is not None:
            detail.append(f"{unmatched} unmatched rows")
        joins.append(_wrap(f"{join['from']} -> {join['to']}  ({', '.join(detail)})", "  ", "  "))
    heading = "Candidate joins:" if joins else "Candidate joins: none recorded"
    return [*_fit(files, "files", 6), f"  {heading}", *_fit(joins, "joins", 5)]


def _plan(record: dict) -> list[str]:
    tables = []
    for group, kind in (("dimensions", "dimension"), ("facts", "fact")):
        for table in record["plan"].get(group) or []:
            keys = table.get("grain_key_fields")
            keys = "keys not recorded" if keys is None else f"keys: {_names(keys, 4) or 'none'}"
            tables.append(_wrap(f"{table['name']} ({kind}; {keys}) {table.get('grain', '')}", "  ", "    ", 2)
                          or [f"  {table['name']}"])
    return _fit(tables, "tables", 12)


def _models(record: dict) -> list[str]:
    schemas = record.get("model_schemas") or {}
    tables = []
    for name in record["model_names"]:
        columns = schemas.get(name)
        text = (f"{name}: columns not recorded" if columns is None
                else f"{name} ({_count(len(columns), 'column')}): {_names(columns)}")
        tables.append(_wrap(text, "  ", "    ", 2))
    return _fit(tables, "tables")


def _results(record: dict) -> list[str]:
    # Matched by position, as the row_key check does: older records give them no shared ID.
    analyses = (record.get("analysis") or {}).get("analyses") or []
    results = []
    for position, result in enumerate(record["analysis_results"]):
        spec = analyses[position] if position < len(analyses) else {}
        rows = result.get("rows", result.get("row_count", "?"))
        if "row_key" not in spec:
            key = "not recorded"
        elif spec["row_key"] is None:
            key = "none declared"
        else:
            key = _names(spec["row_key"], 8) or "empty, so no columns identify a row"
        title = f"{result.get('result_id') or position}: {result.get('title')} ({rows} rows)"
        results.append([*_wrap(title, "  ", "    "), *_wrap(f"row_key: {key}", "    ", "  ")])
    return _fit(results, "results")


def _filter(rule: dict) -> str:
    values = [str(value) for value in rule.get("values") or []]
    if rule.get("operator") == "is_null":
        return f"{rule['field']} is blank"
    if rule.get("operator") == "eq":
        return f"{rule['field']} is {values[0]}"
    return f"{rule['field']} is one of {_names(values)}"


def _channels(columns: dict) -> str:
    parts = []
    for channel, field in columns.items():
        fields = field if isinstance(field, list) else [field]
        if channel == "hover_data":
            parts.append(f"{_count(len(fields), 'field')} on hover")
        else:
            parts.append(f"{CHANNELS.get(channel, channel)} = {_names(fields, 4)}")
    return "; ".join(parts)


def _charts(record: dict) -> list[str]:
    # Older records keep a chart's filter inside its plan.
    attempts = upgrade_record({"plot_attempts": record.get("plot_attempts") or []})["plot_attempts"]
    if not attempts:
        attempts = [{"title": chart.get("title"), "status": "not recorded"} for chart in record["charts"]]
    charts = []
    for attempt in attempts:
        plot, status = attempt.get("plot"), attempt.get("status")
        kind = f"{plot['function']} chart" if plot else "no chart type recorded"
        if status == "skipped":
            kind = f"skipped ({kind})" if plot else "skipped"
        elif status == "empty_result":
            kind = "no rows matched, so an empty figure was drawn"
        lines = _wrap(f"{attempt.get('title')}: {kind}", "  ", "    ")
        if plot:
            shown = _channels(plot.get("columns") or {})
            rules = attempt.get("presentation_selection")
            if rules:
                shown += f"; only rows where {' and '.join(map(_filter, rules))}"
            lines += _wrap(shown, "    ", "  ", 2)
        if status == "skipped":
            lines += _wrap(f"why: {attempt.get('error', 'not recorded')}", "    ", "  ", 3)
        charts.append(lines)
    return _fit(charts, "charts", 12) or ["  No charts."]


def _page(record: dict) -> list[str]:
    question = ((record.get("plan") or {}).get("summary") or {}).get("question")
    charts = record.get("charts")
    skipped = sum(a.get("status") == "skipped" for a in record.get("plot_attempts") or [])
    number = "none recorded" if charts is None else f"{len(charts)}" + (f" ({skipped} skipped)" if skipped else "")
    return [*_wrap(f"Question line: {question or 'not recorded'}", "  ", "  "), f"  Charts: {number}",
            *_wrap(f"Final message: {_final_message(record)}", "  ", "  ", 4)]


VIEWS = {INTAKE: _intake, PLAN: _plan, MODELS: _models, RESULTS: _results, CHARTS: _charts, PAGE: _page}


def _scores(scores: list[dict]) -> list[str]:
    lines, heading = [], None
    for score in scores:
        check = f"{score['evaluator']} v{score['version']}"
        if (check, score["question"]) != heading:
            heading = (check, score["question"])
            lines += _wrap(f"Score from {check}: {score['question']}", "  ", "  ")
        about = score.get("item") or "the whole point"
        answer = (score["answer"].upper() if score["status"] == "scored"
                  else "ERROR (the check itself failed; this is not a fail)")
        lines += _wrap(f"{answer}  {about}", "    ", "  ")
        lines += _wrap(score["reason"], "      ")
    return lines


def _cost(record: dict) -> list[str]:
    def money(cost):
        return "cost not reported" if cost is None else f"USD {cost:.2f}"

    usage = record.get("usage") or {}
    seconds = {group["name"]: group["seconds"] for group in agent_groups(record)}
    lines = []
    for agent in usage.get("agents") or []:
        name = PAGE_NAMES.get(agent["agent"], agent["agent"])
        time = f"{seconds[name]:.0f}s" if name in seconds else ""
        models = ", ".join(map(model_label, str(agent.get("models") or "").split(";")))
        calls = _count(agent.get("model_calls", 0), "conversation")
        lines.append(f"  {name:<14}{money(agent.get('estimated_cost_usd')):<19}{time:>6}   {calls}, {models}")
    total = usage.get("total") or {}
    calls = (record.get("runtime_budget") or {}).get("internal_model_calls")
    lines.append(f"  {'Total':<14}{money(total.get('estimated_cost_usd')):<19}{duration_label(record):>6}"
                 + ("" if calls is None else f"   {_count(calls, 'model call')}"))
    if total.get("usage_status") == "partial":
        lines.append("  Some usage was not reported, so the true cost may be higher.")
    return lines


def _files(record: dict, folder: Path) -> list[str]:
    charts = sorted(path.name for path in folder.glob("chart_*.json"))
    return [f"  Record: {folder / 'result.json'}",
            f"  Charts: {folder}" if charts else "  Charts: none",
            *_wrap(", ".join(charts), "    "),
            f"  Trace:  {record.get('langfuse_trace_url') or 'none recorded'}"]
