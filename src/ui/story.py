"""Run story: pure projection from a run record to page content. No Streamlit; the evidence builder reuses AGENTS."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from src.ui.progress import duration_label


# Stage strings are shared interfaces (application_flow.md, coupling map). Each stage belongs to one agent.
AGENTS = (
    {"name": "Modeller", "model_key": "model_id",
     "stages": ("loading data", "profiling data", "inferring relationships", "conceptual modelling"),
     "description": "Designs the data model from the question and data"},
    {"name": "dbt engineer", "model_key": "model_id",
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
}
LOG_KINDS = {"start", "done", "model_text", "tool_call", "contract_check", "result", "failure", "repair",
             "model_call", "artifact"}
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


def agent_groups(state: dict) -> list[dict]:
    """The four agents with model, duration and status (pending, running, complete, failed) from events and settings."""
    events = state.get("events", [])
    settings = state.get("release_settings") or {}
    run_status = state.get("status", "running")
    last_stage = next((e["stage"] for e in reversed(events) if _agent_index(e.get("stage")) is not None), None)
    groups = []
    for index, agent in enumerate(AGENTS):
        own = [e for e in events if _agent_index(e.get("stage")) == index]
        times = [t for t in map(_time, own) if t]
        if not own:
            status = "pending"
        elif run_status == "complete":
            status = "complete"
        elif _agent_index(last_stage) == index:
            status = "failed" if run_status == "failed" else "running"
        else:
            status = "complete"
        groups.append({
            "number": index + 1, "name": agent["name"], "description": agent["description"],
            "stages": agent["stages"], "model": model_label(settings.get(agent["model_key"])),
            "seconds": (times[-1] - times[0]).total_seconds() if len(times) > 1 else 0.0,
            "status": status,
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
            "noticed": _summary_cards(summary.get("observations")),
            "assumed": _summary_cards(summary.get("assumptions")),
            "unsettled": _summary_cards(summary.get("open_questions")),
            "fact_notes": [{"fact": str(n.get("fact", "")), "headline": str(n.get("headline", "")),
                            "detail": rationale.get(n.get("fact"), "")}
                           for n in summary.get("fact_notes") or [] if isinstance(n, dict)],
        }
    narration = _narration(state.get("events", []))
    request_line = next((l.strip() for l in state.get("request", "").splitlines() if l.strip()), "")
    return {
        "question": request_line,
        "noticed": [_card(narration)] if narration else [],
        "assumed": [_card(t) for t in plan.get("assumptions", [])],
        "unsettled": [_card(t) for t in plan.get("unresolved_questions", [])],
        "fact_notes": [{"fact": f.get("name", ""), **_card(f.get("modelling_rationale", ""))}
                       for f in plan.get("facts", [])],
    }
