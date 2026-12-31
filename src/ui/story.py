"""Run story: pure projection from a run record to page content. No Streamlit; the evidence builder reuses AGENTS."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from src.ui.progress import duration_label


# Stage strings are shared interfaces. Each stage belongs to one agent.
AGENTS = (
    {"name": "Modeller", "model_key": "model_id",
     "stages": ("loading data", "profiling data", "inferring relationships", "conceptual modelling"),
     "description": "Designs the data model from the question and data"},
    {"name": "dbt engineer", "model_key": "dbt_model_id",
     "stages": ("generating dbt models", "dbt compile/build/test", "validation and repair"),
     "description": "Writes, builds and tests the dbt models"},
    {"name": "Analyst", "model_key": "model_id",
     "stages": ("analytical interpretation", "analysis acceptance"),
     "description": "Writes one checked SQL query per question"},
    {"name": "Plotter", "model_key": "plotting_model_id",
     "stages": ("visualisation generation", "dashboard completion"),
     "description": "Chooses and draws a chart for each result"},
)
PYTHON_STAGES = frozenset({"loading data", "profiling data", "inferring relationships"})
TOOL_WORDS = {
    "query_data": "ran a query against the model",
    "retrieve_offloaded_content": "re-read a long query result",
    "ConceptualPlan": "submitted the conceptual plan",
    "DimensionalPlan": "submitted the dbt models",
    "AcceptedResultPlottingPlan": "submitted a chart plan",
    "category_counts": "counted the values in a field",
    "plot_guide": "checked how its rows suit a plot",
}
LOG_KINDS = {"start", "done", "model_text", "tool_call", "contract_check", "result", "failure", "repair",
             "model_call", "artifact"}
CARD_STATES = {"pending": "waiting", "running": "working", "complete": "done", "failed": "failed"}
MARKS = {"failure": "✗", "repair": "↻", "done": "✓", "contract_check": "✓", "result": "✓"}
NARRATION_CHARS = 140


@dataclass
class LogLine:
    time: str
    mark: str
    text: str
    count: int = 1


def model_label(model_id: str | None) -> str:
    """'au.anthropic.claude-sonnet-4-6' -> 'Sonnet 4.6'; the raw id when the pattern is not recognised."""
    match = re.search(r"claude-(sonnet|haiku|opus)-(\d+)-(\d{1,2})(?!\d)", model_id or "")
    return f"{match[1].capitalize()} {match[2]}.{match[3]}" if match else (model_id or "")


def _time(event: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(event["time"])
    except (KeyError, ValueError, TypeError):
        return None


def accepted_work(state: dict) -> tuple[bool, bool, bool, bool]:
    """Per agent, whether its accepted work is in the record. Keys that also hold rejected or part-filled work
    (`dbt_results`, `analysis_results`, `charts`) do not count."""
    done = {e.get("stage") for e in state.get("events", []) if e.get("kind") == "done"}
    return ("plan" in state, "model_names" in state, "analysis acceptance" in done, "visualisation generation" in done)


def agent_groups(state: dict) -> list[dict]:
    """The four agents with model, duration, status (pending, running, complete, failed) and card state (waiting,
    working, done, failed) from events, record keys and settings."""
    events = state.get("events", [])
    settings = state.get("release_settings") or {}
    # A record from before the dbt engineer had a model of its own: it ran on model_id.
    settings = {"dbt_model_id": settings.get("model_id"), **settings}
    run_status = state.get("status", "running")
    # "dashboard completion" ends every run, whichever agent was at work: it says nothing about the Plotter.
    last = next((i for e in reversed(events) if e.get("stage") != "dashboard completion"
                 and (i := _agent_index(e.get("stage"))) is not None), None)
    accepted = accepted_work(state)
    groups = []
    for index, agent in enumerate(AGENTS):
        own = [e for e in events if _agent_index(e.get("stage")) == index
               and (e.get("stage"), e.get("kind")) != ("dashboard completion", "failure")
               # A part-run, or a run a check stopped, can end before the Plotter: its closing message is not
               # the Plotter's work.
               and (e.get("stage") != "dashboard completion" or not {"part_run", "stopped_by_check"} & state.keys())]
        times = [t for t in map(_time, own) if t]
        if not own:
            status = "pending"
        elif run_status == "complete":
            status = "complete"
        elif run_status == "failed" and index == last:
            status = "failed"
        elif accepted[index] or (last is not None and index < last):
            status = "complete"
        else:
            status = "running"
        groups.append({
            "number": index + 1, "name": agent["name"], "description": agent["description"],
            "stages": agent["stages"], "model": model_label(settings.get(agent["model_key"])),
            "seconds": (times[-1] - times[0]).total_seconds() if len(times) > 1 else 0.0,
            "status": status, "state": CARD_STATES[status],
        })
    return groups


def _agent_index(stage: str | None) -> int | None:
    return next((i for i, agent in enumerate(AGENTS) if stage in agent["stages"]), None)


def agent_log(events: list[dict], stages: tuple[str, ...]) -> list[LogLine]:
    """Readable log lines for one agent's stages: bookkeeping dropped, query calls collapsed, narration to its first line."""
    lines: list[LogLine] = []
    previous = None  # the previous kept event's kind, to collapse repeats and narration runs
    for event in events:
        stage, kind, message = event.get("stage"), event.get("kind"), event.get("message", "")
        if stage not in stages or kind not in LOG_KINDS:
            continue
        if kind == "model_call" and "completed" not in message:
            continue
        run_continues = previous == kind
        previous = kind
        if kind == "model_text":
            if run_continues:
                continue
            first = next((line.strip() for line in message.splitlines() if line.strip()), "")
            if not first:
                previous = None  # a blank fragment does not start a run
                continue
            text = f"💬 {first[:NARRATION_CHARS]}"
        elif kind == "tool_call":
            text = TOOL_WORDS.get(message, message)
            if lines and run_continues and lines[-1].text == text:
                lines[-1].count += 1
                continue
        elif kind == "model_call":
            model, _, rest = message.partition(" ")
            text = f"{model_label(model)} {rest}" if rest else message
        else:
            text = message
        if stage in PYTHON_STAGES:
            text = f"(Python) {text}"
        when = _time(event)
        lines.append(LogLine(f"{when:%H:%M:%S}" if when else "", MARKS.get(kind, ""), text))
    return lines


def log_text(lines: list[LogLine]) -> str:
    return "\n".join(f"{l.time}  {l.mark or ' '} {l.text}" + (f" ×{l.count}" if l.count > 1 else "") for l in lines)


def metrics(state: dict) -> dict[str, str | None]:
    """The header numbers, in display order. Cost is None when the record has no usage."""
    tests = [r for r in state.get("dbt_results", []) if str(r.get("name", "")).startswith("test.")]
    passed = sum(r.get("status") == "pass" for r in tests)
    cost = ((state.get("usage") or {}).get("total") or {}).get("estimated_cost_usd")
    return {
        "Source files": str(len(state.get("raw_names", []))),
        "Model tables": str(len(state.get("model_names", []))),
        "Data tests": f"{passed} / {len(tests)}",
        "Charts": str(len(state.get("charts", []))),
        "Run time": duration_label(state),
        "Model cost": f"${cost:.2f}" if isinstance(cost, (int, float)) else None,
    }


def _card(text: str) -> dict[str, str]:
    """Fallback card: first sentence as the headline, the full text as the detail."""
    text = " ".join(str(text).split())
    return {"headline": re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0], "detail": text}


def _narration(events: list[dict]) -> str:
    """The Modeller's streamed narration: fragments of one message joined directly, messages by a blank line."""
    messages, open_run = [], False
    for event in events:
        if event.get("stage") != "conceptual modelling":
            continue
        if event.get("kind") == "model_text":
            if open_run:
                messages[-1] += event.get("message", "")
            else:
                messages.append(event.get("message", ""))
            open_run = True
        elif event.get("kind") in LOG_KINDS:
            open_run = False
    return "\n\n".join(m.strip() for m in messages if m.strip())


def _summary_cards(items: Any) -> list[dict[str, str]]:
    return [{"headline": str(i.get("headline", "")), "detail": str(i.get("detail", ""))}
            for i in items or [] if isinstance(i, dict)]


def story_cards(state: dict) -> dict[str, Any]:
    """Question line and cards, from plan['summary'] when present (contract 5), else the contract-4 fallback."""
    plan = state.get("plan") or {}
    summary = plan.get("summary")
    if isinstance(summary, dict) and summary:
        rationale = {f.get("name"): f.get("modelling_rationale", "") for f in plan.get("facts", [])}
        return {
            "question": str(summary.get("question", "")),
            "noticed": _summary_cards(summary.get("observations"))[:5],
            "assumed": _summary_cards(summary.get("assumptions"))[:5],
            "unsettled": _summary_cards(summary.get("open_questions"))[:5],
            "fact_notes": [{"fact": str(n.get("fact", "")), "headline": str(n.get("headline", "")),
                            "detail": rationale.get(n.get("fact"), "")}
                           for n in summary.get("fact_notes") or [] if isinstance(n, dict)],
        }
    narration = _narration(state.get("events", []))
    request_line = next((l.strip() for l in state.get("request", "").splitlines() if l.strip()), "")
    return {
        "question": request_line,
        "noticed": [_card(narration)] if narration else [],
        "assumed": [_card(t) for t in plan.get("assumptions", [])][:5],
        "unsettled": [_card(t) for t in plan.get("unresolved_questions", [])][:5],
        "fact_notes": [{"fact": f.get("name", ""), **_card(f.get("modelling_rationale", ""))}
                       for f in plan.get("facts", [])],
    }


def target_model(state: dict) -> dict:
    plan = state.get("plan", {})
    return plan.get("target_model", plan)


def source_files(state: dict) -> list[dict]:
    """Per source file: name, rows (None if unknown), column count and column profile rows."""
    profiles = state.get("profiles", {})
    files = []
    for name in state.get("raw_names", []):
        profile = profiles.get(name, {})
        columns = profile.get("columns", [])
        files.append({"name": name, "rows": profile.get("rows"), "column_count": len(columns),
                      "profile": [{"Column": c["name"], "Type": c["type"], "Nulls": c["nulls"],
                                   "Distinct values": c["distinct"], "Unique": c["unique"]} for c in columns]})
    return files


def model_rows(state: dict) -> list[dict]:
    """Facts then dimensions: table, role, and what one row is."""
    target = target_model(state)
    return [{"Table": m["name"], "Role": role, "One row is": m["grain"].split(".")[0]}
            for role, models in (("Fact", target.get("facts", [])), ("Dimension", target.get("dimensions", [])))
            for m in models]


def fact_notes(state: dict) -> list[dict]:
    """Per fact: headline, detail, fallback (True when the headline is the bare fact name) and join rows."""
    notes = {n["fact"]: n for n in story_cards(state)["fact_notes"]}
    result = []
    for fact in target_model(state).get("facts", []):
        note = notes.get(fact["name"], {})
        result.append({
            "fact": fact["name"], "headline": note.get("headline") or fact["name"],
            "fallback": not note.get("headline"), "detail": note.get("detail"),
            "joins": [{"Joins to": link["dimension_model"],
                       # Older records name the fact's one field instead of key pairs.
                       "On": ", ".join(pair["fact_field"] for pair in link.get("key_pairs", []))
                             or link.get("fact_output_field", "")}
                      for link in fact.get("dimension_links", [])],
        })
    return result


def data_test_line(state: dict) -> dict | None:
    """Data tests passed and total (as shown in the header), and whether it passed first time; None without dbt results."""
    if not state.get("dbt_results"):
        return None
    passed, _, total = metrics(state)["Data tests"].partition(" / ")
    first_try = not state.get("repair_attempts") and len(state.get("dbt_attempts", [])) <= 1
    return {"passed": passed, "total": total, "first_attempt": first_try}


def analysis_sections(state: dict) -> list[dict]:
    """Analysis sections by concept, in order. In a finished run, results with neither charts nor skipped charts are
    left out; while a run is unfinished or after it failed, every result is kept. A finished record that predates
    plot_attempts gets one entry for each default chart file."""
    analyses = state.get("analysis", {}).get("analyses", [])
    charts_all = state.get("charts", [])
    findings = state.get("findings", [])
    finished = state.get("status") not in ("running", "failed")
    predates_attempts = finished and "plot_attempts" not in state
    skips = [a for a in state.get("plot_attempts", []) if a.get("status") == "skipped"]
    sections = []
    for concept in dict.fromkeys(item.get("concept_id", item["title"]) for item in analyses):
        related = [(i, a) for i, a in enumerate(analyses) if a.get("concept_id", a["title"]) == concept]
        related = [(i, a) for i, a in related
                   if not finished or predates_attempts or any(c["result_index"] == i for c in charts_all)
                   or any(s.get("result_index") == i for s in skips)]
        if not related:
            continue
        title = related[0][1]["title"]
        results = []
        for index, analysis in related:
            charts = [c for c in charts_all if c["result_index"] == index]
            skipped = [a for a in skips if a.get("result_index") == index]
            if not charts and not skipped and predates_attempts:
                charts = [{"title": analysis["title"], "file": f"chart_{index}.json"}]
            finding = findings[index] if index < len(findings) else {}
            methodology = finding.get("methodology") or {
                "question": analysis.get("question"), "population": analysis.get("population_definition"),
                "observation rule": analysis.get("observation_rule"), "grain": analysis.get("grain"),
                "rationale": analysis.get("rationale"),
            }
            results.append({
                "index": index, "analysis": analysis, "skipped": skipped,
                "charts": [{**c, "show_title": len(charts) > 1 and c["title"] != title} for c in charts],
                "calculation": {k: v for k, v in methodology.items() if v},
            })
        sections.append({"title": title, "question": related[0][1].get("question"), "results": results})
    return sections
