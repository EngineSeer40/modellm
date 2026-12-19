"""Export one completed run as a static page: `python -m src.ui.static_demo <run folder> <output folder>`.

The page is built from `story.py` like the app. Fields are selected one by one: the record itself is never copied,
so local paths, the session owner and settings cannot reach the output."""

import argparse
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
from src.storage import DUCKDB_FILENAME
from src.ui.model_diagram import model_diagram
from src.ui.presentation import concise_numbers, format_chart
from src.ui.progress import duration_label
from src.ui.saved_run import load_saved_run
from src.ui.story import (agent_groups, agent_log, analysis_sections, data_test_line, fact_notes, log_text,
                          metrics, model_rows, source_files, story_cards, target_model)

ASSETS = Path(__file__).parent / "demo_assets"
FILES = ("style.css", "app.js", "source-sans-OFL.txt")
BINARY_FILES = ("source-sans.woff2", "preview.png")
TABS = ("1 · Data", "2 · What the agent noticed", "3 · The model", "4 · Why it's built this way",
        "5 · Analysis", "Inspect")
TITLE = "FactFlow: a saved run"
PITCH = ("Give it a few related files and a business question. Four AI agents design and test a data model, "
         "answer with charts, and show every decision they made.")
GITHUB = "https://github.com/EngineSeer40/modellm/"
BADGES = {"complete": ("green", " ✓"), "running": ("blue", ""), "pending": ("gray", ""), "failed": ("red", " ✗")}
PREVIEW_ROWS = 20
_PATHS = re.compile(r"(?<!\w)(?:/home|/Users|/tmp|/var|/mnt|/data)/[^\s'\"`]*")


def scrub(value):
    """Replace local paths in every text of the selected context (strings inside lists, tuples and dicts)."""
    if isinstance(value, str):
        return _PATHS.sub("[path]", value)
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


def _tokens(value) -> str:
    return f"{value:,}" if value is not None else "Unavailable"


def _usage(state: dict) -> dict:
    usage = state.get("usage") or {}
    total = usage.get("total") or {}
    cost = total.get("estimated_cost_usd")
    cache = None
    if total.get("cache_read_tokens") is not None:
        cache = (f"Input includes cache tokens · Uncached: {total['uncached_input_tokens']:,} · "
                 f"Cache read: {total['cache_read_tokens']:,} · Cache write: {total['cache_write_tokens']:,}")
    return {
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


def _chart_json(run_dir: Path, name) -> str | None:
    """The chart as drawn by the app (`format_chart`), read only from inside the run folder."""
    try:
        path = (run_dir / name).resolve()
        if not path.is_relative_to(run_dir.resolve()) or not path.is_file():
            return None
        return json.dumps(scrub(json.loads(format_chart(pio.read_json(path)).to_json())))
    except (OSError, ValueError, TypeError):
        return None


def build_context(state: dict) -> dict:
    """Only the fields the page shows, taken one by one from the record. Text from the record is scrubbed once,
    here; table previews and chart data come from the demo's own data and are added afterwards."""
    cards = story_cards(state)
    events = state.get("events", [])
    agents = []
    for group in agent_groups(state):
        colour, mark = BADGES[group["status"]]
        agents.append({
            "number": group["number"], "name": group["name"], "description": group["description"],
            "colour": colour, "mark": mark, "status": group["status"],
            "detail": " · ".join(p for p in (group["model"], f"{group['seconds']:.0f} s"
                                             if group["status"] != "pending" else "") if p),
            "log": log_text(agent_log(events, group["stages"])) or "Nothing logged yet.",
        })
    trace = str(state.get("langfuse_trace_url") or "")
    context = scrub({
        "title": TITLE, "pitch": PITCH, "github": GITHUB, "date": _run_date(state), "tabs": TABS,
        "question": cards["question"] or "A saved run", "request": state.get("request", ""),
        "metrics": [(label, value or "Unavailable") for label, value in metrics(state).items()],
        "agents": agents,
        "files": [{"name": f["name"], "rows": f"{f['rows']:,}" if f["rows"] is not None else None,
                   "total": f["rows"], "columns": f["column_count"],
                   "profile": [(c["Column"], c["Type"], f"{c['Nulls']:,}", f"{c['Distinct values']:,}",
                                "Yes" if c["Unique"] else "No") for c in f["profile"]]} for f in source_files(state)],
        "noticed": [("Noticed", cards["noticed"], None), ("Assumed", cards["assumed"], None),
                    ("Couldn't settle", cards["unsettled"], "open")],
        "has_model": bool(target_model(state).get("facts") or target_model(state).get("dimensions")),
        "model_rows": model_rows(state),
        "facts": fact_notes(state), "test_line": data_test_line(state),
        "dbt_explanation": state.get("dbt_explanation") or "",
        "sections": [{"title": s["title"], "question": s["question"],
                      "results": [{"skipped": [a["title"] for a in r["skipped"]],
                                   "charts": [{"title": c["title"], "show_title": c["show_title"], "file": c["file"]}
                                              for c in r["charts"]],
                                   "calculation": [(k.replace("_", " ").capitalize(), concise_numbers(v))
                                                   for k, v in r["calculation"].items()]} for r in s["results"]]}
                     for s in analysis_sections(state)],
        "trace_url": trace if trace.startswith("https://") else None,
        "usage": _usage(state),
    })
    run_dir = Path(state["run_dir"])
    for f in context["files"]:
        f["preview"] = _table_preview(run_dir / DUCKDB_FILENAME, f["name"], f["total"])
    context["chart_files"] = {}
    for number, section in enumerate(context["sections"]):
        charts = [chart for result in section["results"] for chart in result["charts"]]
        for position, chart in enumerate(charts):
            data = _chart_json(run_dir, chart.pop("file"))
            chart["src"] = None
            if data is not None:
                chart["src"] = f"chart-{number}-{position}.json"
                context["chart_files"][chart["src"]] = data
    target, schemas = target_model(state), state.get("model_schemas", {})
    context["diagrams"] = {mode: scrub(model_diagram(target, schemas, dark=mode == "dark")) for mode in ("dark", "light")} \
        if context["has_model"] else {}
    return context


def _export(run: str | Path, output: str | Path) -> tuple[Path, list[str], list[str]]:
    """The page, plus the warnings and the source files whose rows the page shows."""
    state = load_saved_run(run)
    if state.get("status") != "complete":
        raise ValueError(f"Only a complete run can be exported as a demo; this run is {state.get('status')!r}")
    env = Environment(loader=FileSystemLoader(ASSETS), autoescape=select_autoescape(default=True, default_for_string=True))
    env.filters["md"] = markdown
    context = build_context(state)
    html = env.get_template("index.html.j2").render(**context)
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
