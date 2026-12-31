"""A run as plain text, from its record and its scores. Nothing is written and the database isn't opened."""

import json
import re
import shlex
from functools import partial
from pathlib import Path
from textwrap import TextWrapper

from src.core.contracts import upgrade_record
from src.points import CHARTS, INTAKE, MODELS, PAGE, PLAN, POINTS, RESULTS
from src.ui.progress import duration_label
from src.ui.story import agent_groups, model_label

from .scoring import (CODE, ERROR, EVALUATION, PERSON, SCORES, check_name, inherited, is_simulated, load_evaluators, load_record,
                      reached, read_case, read_checks, read_scores, scores_path)
from .setup_file import changed_things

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
    attached: dict[str, list] = {}
    broken: list = []
    for point, name, module in load_evaluators(broken=broken):
        attached.setdefault(point, []).append((name, point, module.VERSION))
    how_to_score = f"uv run --frozen python -m evaluation score {shlex.quote(str(folder))}"

    halted = record.get("stopped_by_check")
    lines = [f"Run {run_id}", f"Status: {record.get('status', 'not recorded')}"
             + (f", STOPPED by the check {halted['check']} at {halted['point']}" if halted else "")]
    lines += _safely(lambda: _simulated(record))
    lines += _safely(lambda: _case(folder, run_id, scores))
    lines += _safely(lambda: _setup(folder, record))
    lines += _safely(lambda: _part(record))
    lines += _safely(lambda: _wrap(f"Final message: {_final_message(record)}", after="  "))
    lines += ["", "Request"]
    lines += _safely(lambda: [line for paragraph in str(record.get("request") or "not recorded").splitlines()
                              for line in (_wrap(paragraph, "  ") or [""])])

    stopped = next((point for point in POINTS if not reached(record, point) and not inherited(record, point)), PAGE)
    part = record.get("part_run")
    for number, point in enumerate(POINTS, 1):
        lines += ["", f"{number}. {point}  (made by {MADE_BY[point]})"]
        if inherited(record, point):
            lines += _wrap(f"Inherited from run {part['source']['run_id']}: not made or scored by this run.", "  ")
        not_run = bool(part) and not inherited(record, point) and POINTS.index(point) > POINTS.index(part["stop"])
        cut = bool(halted) and POINTS.index(point) > POINTS.index(halted["point"])
        if inherited(record, point) or reached(record, point):
            lines += _safely(lambda: VIEWS[point](record))
        elif cut:
            lines.append(f"  Not run: the check {halted['check']} stopped the run at {halted['point']}.")
        elif not_run:
            lines.append(f"  Not run: this run was to stop after {part['stop']}.")
        else:
            lines.append("  Never reached by this run.")
        lines += _safely(lambda: _checks(point, record))
        for said in SAID.get(point, ()):  # Also for a point never reached: its attempts may all have been rejected.
            lines += _safely(lambda: said(record))
        if record.get("status") == "failed" and point == stopped:
            lines += _safely(lambda: _wrap(f"The run stopped here with this error: {record.get('error')}", "  "))
        for at, name, why in broken:
            if at == point:
                lines += _wrap(f"Not loaded: {name}: {' '.join(why.split())}", "  ", "    ")
        own = [score for score in found if (score.get("metadata") or {}).get("point") == point]
        if own:
            lines += _safely(lambda: _scores(own))
        if point in attached and reached(record, point):
            lines += _safely(lambda: _unscored(attached[point], own, read_checks(run_id, scores), how_to_score))

    elsewhere = [score for score in found if (score.get("metadata") or {}).get("point") not in POINTS]
    if elsewhere:
        lines += ["", "Scores on no point"]
        lines += _safely(lambda: _scores(elsewhere))

    lines += ["", "Cost and time"]
    lines += _safely(lambda: _cost(record))
    lines += ["", "Files"]
    lines += _safely(lambda: _files(record, folder))
    if found:
        lines.append(f"  Scores: {scores_path(run_id, scores).resolve()}")
    elif any(reached(record, point) for point in [*attached, *(point for point, _, _ in broken)]):
        lines += ["  Scores: not scored yet. To score this run:", f"    {how_to_score}"]
    else:
        lines.append("  Scores: none. No check applies to any point this run reached.")
    return "\n".join(lines) + "\n"


def _unscored(attached: list, own: list[dict], checked: set, how_to_score: str) -> list[str]:
    """Why a check has no score at its point, for each by itself: it hasn't run, or ran and gave no answer."""
    answered = {check_name(score) for score in own if score["source"] == CODE}
    lines, waiting = [], False
    for one in attached:
        if one[0] in answered:
            continue
        if one in checked:
            lines += _wrap(f"Scored: no answer from {one[0]}, so there is no score from it here.", "  ", "  ")
        else:
            lines.append(f"  Not scored yet by {one[0]}.")
            waiting = True
    return [*lines, "  To score this run:", f"    {how_to_score}"] if waiting else lines


def _simulated(record: dict) -> list[str]:
    if not is_simulated(record.get("setup")):
        return []
    models = dict.fromkeys(used["model"] for event in record.get("events") or []
                           if (used := (event.get("detail") or {}).get("call_record")))
    return _wrap(f"SIMULATED by Claude Code, not Bedrock. Models that answered: {', '.join(models) or 'none'}. "
                 "No Bedrock money was spent, and no cost here is a price.", after="  ")


def _case(folder: Path, run_id: str, scores: Path) -> list[str]:
    case = read_case(folder)
    old = Path(scores) / f"{run_id}.case.json"  # Where the one run made before evaluation.json names its case.
    if case is None and old.is_file():
        case = json.loads(old.read_text(encoding="utf-8"))
        case["name"] = case["case"]
    return [f"Case: {case['name']} (data {case['data_level']}, request {case['request_level']})"] if case else []


def _setup(folder: Path, record: dict) -> list[str]:
    version = record.get("code_version") or {}
    if "setup_changes" not in record and not version:  # Made before there were setups.
        return []
    path = folder / EVALUATION
    was = json.loads(path.read_text(encoding="utf-8"))["setup"] if path.is_file() else {}
    name = was.get("name", "not named")
    changed = changed_things({**record.get("setup_changes", {}), **version.get("lines", {})},
                             was.get("tool_files") or {})
    if not changed:
        return _wrap(f"Setup: {name} (nothing differs from the default)", after="  ")
    return [*_wrap(f"Setup: {name} (differs from the default)", after="  "),
            *(line for thing, value in changed.items() for line in _wrap(f"{thing}: {value}", "  ", "  "))]


def _part(record: dict) -> list[str]:
    """For a run of part of the chain: its source, its stretch, what was allowed and what went wrong."""
    part = record.get("part_run")
    if not part:
        return []
    source = part["source"]
    lines = _wrap(f"Part of the chain: from {part['start']} of run {source['run_id']}, to stop after "
                  f"{part['stop']}. Cost, time and agents are this run's alone.", after="  ")
    lines += _wrap(f"Source: {source['folder']}", "  ", "  ")
    for name, why in part.get("allowed", {}).items():
        lines += _wrap(f"ALLOWED {name}: {why}", "  ", "  ")
    for edit in part.get("edits", []):
        lines += _wrap(f"EDITED HANDOFF at {edit['at']}, in run {edit['run_id']}, so its scores are marked "
                       f"[edited]. Reason: {edit['reason']}", "  ", "  ")
        for change in edit["changes"]:
            after = "removed" if change.get("removed") else json.dumps(change["after"])
            lines += _wrap(f"{change['path']}: {json.dumps(change['before'])} -> {after}", "    ", "  ", 3)
    for why in part.get("marked", []):
        lines += _wrap(f"MARKED: {why}", "  ", "  ")
    if "after" not in part["tables"]:
        lines.append("  The tables handed over weren't checked after the run.")
    return lines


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


def _names(names, most: int = 6, between: str = ", ") -> str:
    names = [str(name) for name in names]
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return between.join(names[:most]) + more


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


def _said(speaker: str, texts, noun: str) -> list[str]:
    """What an agent said, two lines each. Three fit; the rest are counted."""
    return _fit([_wrap(f"{speaker}: {' '.join(str(text).split())}", "  ", "    ", 2) for text in texts], noun, 7)


def _reason(attempt: dict) -> str:
    """Why an attempt was sent back: the Modeller's has `issues`, the others' an `error`."""
    if issues := attempt.get("issues"):
        found = [f"{issue['path']}: {issue['message']}" if isinstance(issue, dict) else issue for issue in issues]
        return (f"{len(found)} problems: " if len(found) > 1 else "") + _names(found, 3, "; ")
    error = str(attempt.get("error") or "not recorded")
    # A failed dbt build keeps the end of its log, so what failed is named at the end of it.
    if nodes := re.search(r"^Failing dbt nodes: (.*)$", error, re.MULTILINE):
        failed = [f"{node['name'].split('.')[2]}: {' '.join(str(node['message']).split())}"
                  for node in json.loads(nodes[1]) if node["status"] != "skipped"]
        return _names(failed, 3, "; ")
    lines = error.splitlines()
    first = next((number for number, line in enumerate(lines) if "Error" in line or "ERROR" in line), 0)
    return " ".join(" ".join(lines[first:]).split())


def _rejected(record: dict, field: str, speaker: str) -> list[str]:
    attempts = []
    for attempt in record.get(field) or []:
        if attempt.get("status") == "rejected":
            title = f" ({attempt['title']})" if attempt.get("title") else ""
            text = f"{speaker}'s attempt {attempt.get('attempt', '?')} was rejected{title}: {_reason(attempt)}"
            attempts.append(_wrap(text, "  ", "    ", 3))
    return _fit(attempts, "rejected attempts", 9)


def _modeller_rejected(record: dict) -> list[str]:
    return _rejected(record, "conceptual_attempts", "Modeller")


def _assumptions(record: dict) -> list[str]:
    return _said("Modeller assumed", (record.get("plan") or {}).get("assumptions") or [], "assumptions")


def _open_questions(record: dict) -> list[str]:
    return _said("Modeller left open", (record.get("plan") or {}).get("unresolved_questions") or [],
                 "open questions")


def _dbt_rejected(record: dict) -> list[str]:
    return _rejected(record, "dbt_attempts", "dbt engineer")


def _explanation(record: dict) -> list[str]:
    # It is Markdown: the headings are left out, to leave room for what it says.
    text = " ".join(line for line in str(record.get("dbt_explanation") or "").splitlines()
                    if not line.startswith("#"))
    return _said("dbt engineer explained", [text], "explanations") if text.strip() else []


def _analyst_rejected(record: dict) -> list[str]:
    return _rejected(record, "analysis_attempts", "Analyst")


def _warnings(record: dict) -> list[str]:
    return _said("Analyst warned", (record.get("analysis") or {}).get("warnings") or [], "warnings")


def _unmet(record: dict) -> list[str]:
    unmet = []
    for spec in (record.get("analysis") or {}).get("analyses") or []:
        requested = spec.get("requested_plot") or {}
        if requested.get("unmet"):
            unmet.append(f"{requested.get('plot')} chart for {spec.get('title')}. {requested['unmet']}")
    return _said("Analyst, requested chart not met", unmet, "unmet charts")


def _gates(agent: str, speaker: str, record: dict) -> list[str]:
    """What a switched gate let through or made final, of one agent's work."""
    fired = []
    for firing in record.get("gate_firings") or []:
        if firing.get("agent") != agent or firing["gate"] == "check":
            continue
        # The requested-chart check holds nothing back once it is switched, in either state.
        final = firing["state"] == "no_retry" and firing["gate"] != "requested_chart_check"
        title = f" ({firing['title']})" if firing.get("title") else ""
        text = (f"Gate {firing['gate']} ({firing['state']}) {'made final' if final else 'let through'}: {speaker}'s "
                f"attempt {firing['attempt']}{title}. When on, it would have {firing['would_have']}. "
                f"{_reason({'error': firing['reason']})}")
        fired.append(_wrap(text, "  ", "    ", 3))
    return _fit(fired, "gate firings", 9)


def _checks(point: str, record: dict) -> list[str]:
    """What the experiment's check at this point did. One that let the work through is only in the events."""
    fired = []
    for firing in record.get("gate_firings") or []:
        if firing["gate"] != "check" or firing["point"] != point:
            continue
        action = firing["action"]
        if action == "stop":
            did = "stopped the run"
        elif action == "failed":
            did = "FAILED, so the work was neither passed nor rejected"
        elif firing["retry_left"]:
            did = "sent the work back"
        else:
            did = "sent the work back with no retry left, so the run failed"
        attempt = f" (attempt {firing['attempt']})" if firing.get("attempt") else ""
        fired.append(_wrap(f"Check {firing['check']} v{firing['version']}{attempt} {did}: {firing['reason']}",
                           "  ", "    ", 3))
    return _fit(fired, "check firings", 9)


# What the agents said and had sent back, and what switched gates did, shown under the point it belongs to.
SAID = {PLAN: (_modeller_rejected, partial(_gates, "modeller", "Modeller"), _assumptions, _open_questions),
        MODELS: (_dbt_rejected, partial(_gates, "dbt_engineer", "dbt engineer"), _explanation),
        RESULTS: (_analyst_rejected, partial(_gates, "analyst", "Analyst"), _warnings, _unmet),
        CHARTS: (partial(_gates, "plotter", "Plotter"),)}


def _scores(scores: list[dict]) -> list[str]:
    """The newest version of each check, then the scores that people and others gave."""
    lines, checks, others, sourced = [], {}, [], set()
    for score in scores:
        version = (score.get("metadata") or {}).get("version")
        if score["source"] == CODE and version is not None:
            checks.setdefault(score["name"], {}).setdefault(version, []).append(score)
        else:
            others.append(score)
    for name, versions in checks.items():
        newest = max(versions)
        answers = sorted(versions[newest], key=lambda score: score["value"] != ERROR)  # An error first.
        heading = None
        for position, score in enumerate(answers):
            question = score["metadata"]["question"]
            if question != heading:
                heading = question
                lines += _wrap(f"Score from {name} v{newest}: {question}", "  ", "  ")
                lines += _sources(score["metadata"], sourced)
            if position and answers[position - 1]["value"] == ERROR:
                lines.append("    What follows was answered before the failed attempt.")
            lines += _answer(score)
        if len(versions) > 1:
            lines.append(f"  {_count(len(versions) - 1, 'older version')} of {name} stored, not shown.")
    for score in others:
        by = "a person" if score["source"] == PERSON else score["source"]
        lines += _wrap(f"Score from {by}: {score['name']}", "  ", "  ")
        lines += _answer(score)
    return lines


def _sources(metadata: dict, shown: set) -> list[str]:
    """What a method rests on, as it was when the score was made. Said once for all of a judge's parts."""
    method = metadata.get("method")
    if method is None:
        return ["    Sources: not recorded with this score"]
    if (method, metadata.get("version")) in shown:
        return []
    shown.add((method, metadata.get("version")))
    named = [f"{key.removeprefix('source_')} {value}" for key, value in metadata.items() if key.startswith("source_")]
    text = "; ".join(named) or metadata.get("sources", "not recorded")
    if metadata.get("own_choices") == "yes":
        text += "; our own choices" if not named else "; and our own choices"
    return _wrap(f"Sources of {method}: {text}", "    ", "  ")


def _answer(score: dict) -> list[str]:
    metadata = score.get("metadata") or {}
    value, comment = (metadata.get(key, score.get(key)) for key in ("value", "comment"))
    about = metadata.get("item") or "the whole point"
    by = [str(metadata["agent"])] if "agent" in metadata else []
    by += [f"attempt {metadata['attempt']}"] if "attempt" in metadata else []
    if by:
        about = f"{about} ({', '.join(by)})"
    if score["source"] == CODE and value == ERROR:
        lines = _wrap(f"ERROR (the check itself failed; this is not a fail)  {about}", "    ", "  ")
    elif score.get("dataType") == "TEXT":
        lines = [*_wrap(about, "    ", "  "), *_wrap(value, "      ")]
    else:
        lines = _wrap(f"{str(value).upper()}  {about}", "    ", "  ")
    return lines + (_wrap(comment, "      ") if comment else [])


def _cost(record: dict) -> list[str]:
    def money(cost):
        if is_simulated(record.get("setup")):
            return "simulated"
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
    page = folder / "page.html"
    return [f"  Record: {folder / 'result.json'}",
            *([f"  Page:   {page}"] if page.is_file() else []),
            f"  Charts: {folder}" if charts else "  Charts: none",
            *_wrap(", ".join(charts), "    "),
            f"  Trace:  {record.get('langfuse_trace_url') or 'none recorded'}"]
