"""Export one completed run as a static page: `python -m src.ui.static_demo <run folder> <output folder>`.

The page is built from `story.py` like the app. Fields are selected one by one: the record itself is never copied,
so local paths, the session owner and settings cannot reach the output."""

import argparse
import base64
import hashlib
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import plotly.io as pio
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from plotly.offline import get_plotlyjs

from src.data import preview
from src.providers import DEFAULT_PROVIDER
from src.storage import DUCKDB_FILENAME
from src.ui.model_diagram import model_diagram
from src.ui.thumbnails import chart_thumbnail, model_thumbnail
from src.ui.presentation import concise_numbers, format_chart
from src.ui.progress import duration_label, failure_message
from src.ui.saved_run import load_saved_run
from src.ui.story import (accepted_work, agent_groups, agent_log, analysis_sections, data_test_line, fact_notes,
                          log_text, metrics, model_rows, source_files, story_cards, target_model)

ASSETS = Path(__file__).parent / "demo_assets"
FILES = ("style.css", "app.js", "start.js", "source-sans-OFL.txt")
BINARY_FILES = ("source-sans.woff2", "preview.png")
TITLE = "FactFlow: a saved run"
PITCH = "Multi-agent data modelling and visualisation. Using raw data, observing each step."
GITHUB = "https://github.com/EngineSeer40/modellm/"
BADGES = {"complete": ("green", " ✓"), "running": ("blue", ""), "pending": ("gray", ""), "failed": ("red", " ✗")}
PREVIEW_ROWS = 20
RESULT_ROWS = 5
SHORT_LINES = 3
_KEYLIKE = re.compile(r"(^|_)(id|ids|code|key|uuid|guid)($|_)", re.I)
_COORDINATE = re.compile(r"(^|_)(lat|latitude|lon|lng|long|longitude)($|_)", re.I)
_RETRY = re.compile(r"\b(attempt|repair|retr)", re.I)
# The workflow's closing error counts its repairs; the page shows no count. Inspect's app part keeps the full text.
_REPAIR_COUNT = re.compile(r"(?<=dbt validation failed) after \d+ repairs?(?=:)")
_PATHS = re.compile(r"(?<!\w)(?:/home|/Users|/tmp|/var|/mnt|/data)/[^\s'\"`]*")
# A refusal by AWS names the role and the account it was refused to.
_ARNS = re.compile(r"\barn:aws[\w-]*:[^\s'\"`,)\]}]+")


def scrub(value):
    """Replace local paths and AWS resource names in every text of the selected context (strings inside lists, tuples and dicts)."""
    if isinstance(value, str):
        return _ARNS.sub("[AWS resource]", _PATHS.sub("[path]", value))
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(scrub(item) for item in value)
    return value


def inline(text: str) -> str:
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    return re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", text)


def markdown(text) -> Markup:
    """A small safe subset: paragraphs, bullet lists, **bold** and `code`. Text is escaped before any tag is added."""
    blocks, items = [], []

    def close_list():
        if items:
            blocks.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
            items.clear()

    for paragraph in re.split(r"\n\s*\n", str(escape(str(text or "")).strip())):
        lines = paragraph.splitlines()
        bullets = [re.match(r"\s*[-*•]\s+(.*)", l) for l in lines]
        if lines and all(bullets):
            close_list()
            items.extend(inline(b[1]) for b in bullets)
            close_list()
        else:
            heading = re.match(r"#{1,6}\s+(.*)", paragraph)
            text_html = inline(" ".join(l.strip() for l in lines))
            blocks.append(f"<p><strong>{inline(heading[1])}</strong></p>" if heading and len(lines) == 1
                          else f"<p>{text_html}</p>")
    return Markup("".join(blocks))


def render(template: str, context: dict) -> str:
    """One template of the page: "index.html.j2" for the export, or a part ("header", "question", "cards",
    "sections", each ".html.j2") for the app."""
    env = Environment(loader=FileSystemLoader(ASSETS), autoescape=select_autoescape(default=True, default_for_string=True))
    env.filters["md"] = markdown
    return env.get_template(template).render(**context)


def _version(*texts: str) -> str:
    """Changes when the content does: the page redraws a chart or diagram only then."""
    return hashlib.sha1("".join(texts).encode("utf-8")).hexdigest()[:12]


def _tokens(value) -> str:
    return f"{value:,}" if value is not None else "Unavailable"


def _usage(state: dict, simulated: bool) -> dict:
    usage = state.get("usage") or {}
    total = usage.get("total") or {}
    cost = total.get("estimated_cost_usd")
    cache = None
    if total.get("cache_read_tokens") is not None:
        cache = (f"Input includes cache tokens · Uncached: {total['uncached_input_tokens']:,} · "
                 f"Cache read: {total['cache_read_tokens']:,} · Cache write: {total['cache_write_tokens']:,}")
    page = {
        "numbers": [("Input tokens", _tokens(total.get("input_tokens"))),
                    ("Output tokens", _tokens(total.get("output_tokens"))),
                    ("Total tokens", _tokens(total.get("total_tokens"))),
                    ("Estimated cost · USD", f"${cost:.2f}" if cost is not None else "Unavailable"),
                    ("Duration", duration_label(state))],
        "cache": cache,
        "columns": ("Agent", "Model", "Calls", "Input tokens", "Output tokens", "Total tokens", "Estimated USD"),
        "rows": [(a["agent"], a["models"], a["model_calls"], _tokens(a["input_tokens"]), _tokens(a["output_tokens"]),
                  _tokens(a["total_tokens"]), f"${a['estimated_cost_usd']:.2f}"
                  if a.get("estimated_cost_usd") is not None else "Unavailable") for a in usage.get("agents", [])],
        "note": (f"Usage: {total.get('usage_status', 'unavailable')}. Reported responses include repairs and tool "
                 "cycles; unreported usage is unavailable. Costs are list-price estimates, not invoices. "
                 f"{usage.get('pricing_basis', '')}").strip(),
    }
    if simulated:  # Bedrock was not called, so there is no cost to show.
        page["numbers"] = [(label, value) for label, value in page["numbers"] if label != "Estimated cost · USD"]
        page["columns"], page["rows"] = page["columns"][:-1], [row[:-1] for row in page["rows"]]
        page["note"] = page["note"].split(" Costs are ")[0]
    return page


def _run_date(state: dict) -> str | None:
    try:
        when = datetime.fromisoformat(state["started_at_utc"])
    except (KeyError, ValueError, TypeError):
        return None
    return f"{when.day} {when:%B %Y}"


def _cell(value) -> str:
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return "—"
    return f"{value:.2f}" if isinstance(value, (float, np.floating)) else str(value)


def _table_preview(database: Path, name: str, total) -> dict:
    """First rows of a raw table, read-only; or a plain message when the database or table is unavailable."""
    if not database.exists():
        return {"message": "The stored database is not part of this saved demo, so no rows can be shown."}
    try:
        frame = preview(database, "raw", name, PREVIEW_ROWS)
    except (OSError, ValueError, duckdb.Error):
        return {"message": "This table is unavailable in the saved database."}
    frame = frame.head(PREVIEW_ROWS)
    caption = (f"First {PREVIEW_ROWS} of {total:,} rows" if total and total > len(frame)
               else f"All {len(frame):,} rows" if total else f"First {len(frame)} rows")
    return {"columns": [str(c) for c in frame.columns], "caption": caption,
            "rows": [[_cell(v) for v in row] for row in frame.itertuples(index=False, name=None)]}


def _plain_number(value, column="") -> str:
    """Thousands separators; no separators in ids and codes."""
    if isinstance(value, (bool, np.bool_)) or _KEYLIKE.search(str(column)):
        return str(value)
    if isinstance(value, (int, np.integer)):
        return f"{value:,}"
    return f"{value:,.2f}"


def _result_cell(value, column) -> str:
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return "—"
    return _plain_number(value, column) if isinstance(value, (int, float, np.integer, np.floating)) else str(value)


def _read_result(database: Path, record: dict) -> pd.DataFrame | None:
    """First rows of an accepted analysis result (schema "analysis"), read-only; None if they cannot be read.
    Records made before results were kept in the database, or without the keys, give None."""
    result_id = record.get("result_id")
    if not result_id or not database.exists():
        return None
    try:
        return preview(database, "analysis", str(result_id), RESULT_ROWS).head(RESULT_ROWS)
    except (OSError, ValueError, duckdb.Error):
        return None


def _result_table(frame: pd.DataFrame, total) -> dict:
    total = total if isinstance(total, int) else len(frame)
    return {"columns": [str(c) for c in frame.columns], "total": f"{total:,}", "shown": len(frame),
            "rows": [[_result_cell(v, c) for v, c in zip(row, frame.columns)]
                     for row in frame.itertuples(index=False, name=None)]}


def _card_number(value, column) -> str:
    """On the small card, 1,000 or more shows no decimals so that names get the room; tables keep two."""
    if isinstance(value, (float, np.floating)) and not pd.isna(value) and abs(value) >= 1000 \
            and not _KEYLIKE.search(str(column)):
        return f"{value:,.0f}"
    return _result_cell(value, column)


def _analyst_preview(frame: pd.DataFrame, total, declared: dict | None = None) -> dict | None:
    """Three rows as two columns, then how many more rows there are. The number is the analysis's first declared
    measure that is in the result and numeric; the text is its first declared dimension that is text and not an
    id, code or key. Where nothing declared fits, the first such column by name: not ids, codes, keys or
    coordinates."""
    def kind(column):
        values = frame[column]
        if pd.api.types.is_bool_dtype(values):
            return None
        if pd.api.types.is_numeric_dtype(values):
            return "number" if not _KEYLIKE.search(str(column)) and not _COORDINATE.search(str(column)) else None
        if pd.api.types.is_string_dtype(values):
            return "text" if not _KEYLIKE.search(str(column)) else None
        return None
    def declared_fields(key):
        items = (declared or {}).get(key) if isinstance(declared, dict) else None
        return [i["field"] for i in items if isinstance(i, dict) and isinstance(i.get("field"), str)] \
            if isinstance(items, list) else []
    columns = set(map(str, frame.columns))
    number = next((c for c in declared_fields("measures") if c in columns and not pd.api.types.is_bool_dtype(frame[c])
                   and pd.api.types.is_numeric_dtype(frame[c])), None)
    text = next((c for c in declared_fields("dimensions") if c in columns and kind(c) == "text"), None)
    text = text or next((c for c in frame.columns if kind(c) == "text"), None)
    number = number or next((c for c in frame.columns if kind(c) == "number"), None)
    if text is None or number is None or frame.empty:
        return None
    total = total if isinstance(total, int) else len(frame)
    return {"headers": (str(text).replace("_", " "), str(number).replace("_", " ")),
            "rows": [("—" if pd.isna(a) else str(a), _card_number(b, number)) for a, b in
                     frame[[text, number]].head(3).itertuples(index=False, name=None)],
            "more": max(total - 3, 0)}


def _varied(card: dict | None) -> bool:
    return bool(card) and len(set(card["rows"])) >= 2


def _first_time(event: dict) -> bool:
    """Whether a log line may stand on the page's surface, which never shows a retry or an attempt number."""
    return event.get("kind") == "model_text" or (event.get("kind") not in ("repair", "failure")
                                                 and not _RETRY.search(str(event.get("message", ""))))


def _count(number: int, one: str, many: str) -> str:
    return one if number == 1 else many


def _lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if line.strip())


def _chart_json(run_dir: Path, name) -> str | None:
    """The chart as drawn by the app (`format_chart`), read only from inside the run folder."""
    try:
        path = (run_dir / name).resolve()
        if not path.is_relative_to(run_dir.resolve()) or not path.is_file():
            return None
        return json.dumps(scrub(json.loads(format_chart(pio.read_json(path)).to_json())))
    except (OSError, ValueError, TypeError):
        return None


def build_context(state: dict, database_allowed: bool | None = None) -> dict:
    """Only the fields the page shows, taken one by one from the record. Text from the record is scrubbed once,
    here; table previews, result rows and chart data come from the demo's own data and are added afterwards.

    The record may be from any moment of a run. `database_allowed` False keeps the run's database closed; by
    default it is opened once the run has ended or the Analyst has finished writing ("analytical interpretation"
    done), because a reader before then can stop the run."""
    status = state.get("status")
    simulated = (state.get("setup") or {}).get("provider") not in (None, DEFAULT_PROVIDER)
    complete, ended = status == "complete", status in ("complete", "failed")
    cards = story_cards(state)
    events = state.get("events", [])
    if database_allowed is None:
        database_allowed = ended or any(e.get("stage") == "analytical interpretation" and e.get("kind") == "done"
                                        for e in events)
    planned, built, accepted, drawn = (complete or done for done in accepted_work(state))
    if not planned:
        cards = {**cards, "noticed": [], "assumed": [], "unsettled": []}
        if status == "running":
            cards["question"] = "Looking at the data..."
    if "profiles" in state or complete:
        data_state = "done"
    elif not ended and any(e.get("stage") in ("loading data", "profiling data") for e in events):
        data_state = "working"
    else:
        data_state = "waiting"
    results = state.get("analysis_results") or []
    agents = []
    for group in agent_groups(state):
        colour, mark = BADGES[group["status"]]
        # A waiting agent's only possible event is the run's closing failure, which is not its own.
        own_log = log_text(agent_log(events, group["stages"])) if group["state"] != "waiting" else ""
        log = own_log or "Nothing logged yet."
        since = next((e.get("time") for e in events if e.get("stage") in group["stages"]), None)
        live = ""
        if group["state"] == "working":
            live = log_text(agent_log([e for e in events if _first_time(e)], group["stages"])) or "Nothing logged yet."
        agents.append({
            "live_log": live,
            "model": group["model"], "seconds": f"{group['seconds']:.0f}", "since": since,
            "number": group["number"], "name": group["name"], "colour": colour, "mark": mark,
            "state": group["state"],
            "detail": " · ".join(p for p in (group["model"], f"{group['seconds']:.0f} s"
                                             if group["status"] != "pending" else "") if p),
            "log": log, "log_long": len(log.splitlines()) > SHORT_LINES,
        })
    trace = str(state.get("langfuse_trace_url") or "")
    request = str(state.get("request", ""))
    short_request = _lines(request)
    run_metrics = metrics(state)
    tests = data_test_line(state) if built else None
    sections = []
    for section in analysis_sections(state) if accepted else []:
        first = section["results"][0]["analysis"]
        sections.append({"key": f"section-{first.get('concept_id', first['title'])}",
                         "title": section["title"], "question": section["question"], "results": [
            {"index": r["index"], "skipped": [a["title"] for a in r["skipped"]],
             "charts": [{"title": c["title"], "show_title": c["show_title"], "file": c["file"]} for c in r["charts"]],
             "calculation": [(k.replace("_", " ").capitalize(), concise_numbers(v)) for k, v in r["calculation"].items()],
             "sql": (results[r["index"]].get("executed_sql") if r["index"] < len(results) else None) or ""}
            for r in section["results"]]})
    noticed = [len(cards["noticed"]), len(cards["assumed"]), len(cards["unsettled"])]
    questions = sum(len(s["results"]) for s in sections)
    failed = next((a["number"] for a in agents if a["state"] == "failed"), None)
    # The section the page shows until the visitor picks a card.
    working = next((a["number"] for a in agents if a["state"] == "working"), None)
    reached = [a["number"] for a in agents if a["state"] != "waiting"]
    follow = 4 if complete else (failed or "x") if status == "failed" else working or (reached[-1] if reached else "")
    context = scrub({
        "page": status or "before", "data_state": data_state,
        "inspect_state": "done" if ended else "waiting",
        "follow": follow, "failed": failed, "run": state.get("run_id") or "",
        "failure_message": failure_message(state) if status == "failed" else "",
        "error": _REPAIR_COUNT.sub("", str(state.get("error") or "")) if status == "failed" else "",
        "title": TITLE, "pitch": PITCH, "github": GITHUB, "date": _run_date(state),
        "question": cards["question"] or "A saved run", "request": request, "short_request": short_request,
        "request_long": len(short_request.splitlines()) > SHORT_LINES,
        "agents": agents,
        "files": [{"name": f["name"], "rows": f"{f['rows']:,}" if f["rows"] is not None else None,
                   "total": f["rows"], "columns": f["column_count"],
                   "profile": [(c["Column"], c["Type"], f"{c['Nulls']:,}", f"{c['Distinct values']:,}",
                                "Yes" if c["Unique"] else "No") for c in f["profile"]]} for f in source_files(state)],
        "noticed": [("Noticed", cards["noticed"], None), ("Assumed", cards["assumed"], None),
                    ("Couldn't settle", cards["unsettled"], "open")],
        "tally": [(noticed[0], _count(noticed[0], "thing noticed", "things noticed")),
                  (noticed[1], _count(noticed[1], "assumption made", "assumptions made")),
                  (noticed[2], _count(noticed[2], "question left open", "questions left open"))] if planned else [],
        "has_model": bool(target_model(state).get("facts") or target_model(state).get("dimensions")),
        "model_rows": model_rows(state),
        "facts": fact_notes(state), "test_line": tests,
        "built": f"Builds it: {len(state.get('model_names', []))} tables"
                 + (f", {tests['passed']} / {tests['total']} tests" if tests else "") if built else "",
        "dbt_explanation": (state.get("dbt_explanation") or "") if built else "",
        "sections": sections,
        "questions": f"Answers {questions} {_count(questions, 'question', 'questions')} in SQL" if accepted else "",
        "run_time": run_metrics["Run time"], "run_cost": None if simulated else run_metrics["Model cost"],
        "trace_url": trace if trace.startswith("https://") else None,
        "usage": _usage(state, simulated), "simulated": simulated,
    })
    run_dir = Path(state["run_dir"]) if state.get("run_dir") else None  # absent just after Start
    database = run_dir / DUCKDB_FILENAME if run_dir and database_allowed else None
    for f in context["files"]:
        f["preview"] = (_table_preview(database, f["name"], f["total"]) if database else
                        {"message": "Rows are not shown while the run is still using its database."})
        f["more"] = len(f["preview"].get("rows", [])) > 2 or bool(f["profile"])
    context["chart_files"], context["plots"], context["analyst_card"] = {}, [], None
    first_readable = None  # the card shows the first result whose rows differ; failing that, the first readable one
    for number, section in enumerate(context["sections"]):
        charts = [chart for result in section["results"] for chart in result["charts"]]
        for position, chart in enumerate(charts):
            name = chart.pop("file")
            data = _chart_json(run_dir, name) if run_dir else None
            chart["src"] = None
            if data is not None:
                chart["src"] = f"chart-{number}-{position}.json"
                chart["v"] = _version(data)
                context["chart_files"][chart["src"]] = data
                context["plots"].append(Markup(chart_thumbnail(json.loads(data))))
        for result in section["results"]:
            record = results[result["index"]] if result["index"] < len(results) else {}
            frame = _read_result(database, record) if database else None
            result["table"] = scrub(_result_table(frame, record.get("rows"))) if frame is not None else None
            if frame is not None and not _varied(context["analyst_card"]):
                analyses = (state.get("analysis") or {}).get("analyses") or []
                spec = analyses[result["index"]] if result["index"] < len(analyses) else None
                card = scrub(_analyst_preview(frame, record.get("rows"), spec))
                first_readable = first_readable or card
                if _varied(card):
                    context["analyst_card"] = card
    if not _varied(context["analyst_card"]):
        context["analyst_card"] = first_readable
    context["plots_more"] = max(len(context["plots"]) - 3, 0)
    context["plots"] = context["plots"][:3]
    context["drawn_sections"] = context["sections"] if complete else [
        s for s in context["sections"] if any(r["charts"] or r["skipped"] for r in s["results"])]
    context["chart_count"] = charts = len(context["chart_files"])
    context["draws"] = f"Draws {charts} {_count(charts, 'chart', 'charts')}" if charts or drawn else ""
    target, schemas = target_model(state), state.get("model_schemas", {})
    context["model_svg"] = Markup(model_thumbnail(scrub(target))) if built else ""
    context["diagrams"] = {mode: scrub(model_diagram(target, schemas, dark=mode == "dark")) for mode in ("dark", "light")} \
        if context["has_model"] else {}
    context["diagram_v"] = _version(*context["diagrams"].values())
    return context


def _export(run: str | Path, output: str | Path) -> tuple[Path, list[str], list[str]]:
    """The page, plus the warnings and the source files whose rows the page shows."""
    state = load_saved_run(run)
    if state.get("status") != "complete":
        raise ValueError(f"Only a complete run can be exported as a demo; this run is {state.get('status')!r}")
    context = build_context(state)
    # The button to the live app is for the published folder only: not for the app, nor the page it offers to download.
    html = render("index.html.j2", {**context, "live_start": True})
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    for old in (*output.glob("chart-*.json"), *output.glob("diagram-*.html")):  # an earlier demo's files, nothing else
        old.unlink()
    (output / "index.html").write_text(html, encoding="utf-8")
    (output / "plotly.min.js").write_text(get_plotlyjs(), encoding="utf-8")
    for name, data in context["chart_files"].items():
        (output / name).write_text(data, encoding="utf-8")
    for mode, diagram in context["diagrams"].items():
        (output / f"diagram-{mode}.html").write_text(diagram, encoding="utf-8")
    for name in FILES:
        (output / name).write_text((ASSETS / name).read_text(encoding="utf-8"), encoding="utf-8")
    for name in BINARY_FILES:
        shutil.copyfile(ASSETS / name, output / name)
    summary = (state.get("plan") or {}).get("summary")
    warnings = [] if isinstance(summary, dict) and summary else [
        "This run has no cards of its own, so the page will show raw agent text. Use a run made with the current app."]
    shown = [f["name"] for f in context["files"] if "rows" in f["preview"]]
    return output / "index.html", warnings, shown


def export(run: str | Path, output: str | Path) -> Path:
    return _export(run, output)[0]


# Opened from disk, the map library takes its own worker script for another origin's and starts it through a module that
# imports it, which the browser refuses: maps stay empty. There the script goes to the worker as a data address instead.
_MAPS_FROM_DISK = """if (location.protocol === "file:") {
  const RealBlob = window.Blob, RealWorker = window.Worker;
  let library = null;  // the worker's script: by far the largest one the page makes
  window.Blob = class extends RealBlob {
    constructor(parts, options) {
      super(parts, options);
      if (options && options.type === "text/javascript" && String(parts[0]).length > 100000) library = parts[0];
    }
  };
  window.Worker = function (url, options) {
    if (options && options.type === "module" && library) {
      url = "data:text/javascript;charset=utf-8," + encodeURIComponent(library);
    }
    return new RealWorker(url, options);
  };
}"""


def single_file(state: dict) -> str:
    """A finished run as one HTML file that opens from disk: the export's page with its style, font, scripts, chart
    data and diagrams inside it. Only map backgrounds need the internet."""
    if state.get("status") not in ("complete", "failed"):
        raise ValueError(f"Only a finished run can be saved; this run is {state.get('status')!r}")
    if not (state.get("run_dir") and Path(state["run_dir"]).is_dir()):
        raise ValueError("The run's folder is no longer there, so its charts and rows cannot be read")
    context = build_context(state)

    def asset(name):
        return (ASSETS / name).read_text(encoding="utf-8")

    font = base64.b64encode((ASSETS / "source-sans.woff2").read_bytes()).decode("ascii")
    style = asset("style.css").replace('url("source-sans.woff2")', f'url("data:font/woff2;base64,{font}")')
    files = {**context["chart_files"], **{f"diagram-{mode}.html": d for mode, d in context["diagrams"].items()}}
    # No "<" in the data, so that nothing in it can end or open a script element.
    data = json.dumps(files).replace("<", "\\u003c")
    scripts = (f'<script type="application/json" id="ff-files">{data}</script>\n'
               f"<script>{_MAPS_FROM_DISK}</script>\n<script>{get_plotlyjs()}</script>\n<script>{asset('app.js')}</script>\n")
    page = render("index.html.j2", context)
    # The tags for link previews name an address on the web.
    page = re.sub(r'<meta (?:property="og:|name="twitter:)[^>]*>\n', "", page)
    page = page.replace('<script src="app.js" defer></script>\n', "", 1)
    # The font's licence travels with it.
    page = page.replace('<link rel="stylesheet" href="style.css">',
                        f"<style>/*\n{asset('source-sans-OFL.txt')}*/\n{style}</style>", 1)
    before, end, after = page.rpartition("</body>")
    return before + scripts + end + after


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export a completed run as a static page.")
    parser.add_argument("run", help="run folder (or its result.json)")
    parser.add_argument("output", help="folder for the page and its files")
    args = parser.parse_args(argv)
    try:
        page, warnings, shown = _export(args.run, args.output)
    except (ValueError, OSError) as error:
        print(f"Cannot export: {error}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    print(page)
    print("The page shows the first rows of these source files, so check that they may be public: "
          + (", ".join(shown) or "none"))
    print("It also shows the first 5 rows of each analysis result, and the SQL that produced them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
