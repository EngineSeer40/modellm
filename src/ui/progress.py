"""User-facing projections of existing workflow events; no execution decisions."""

from datetime import datetime

from src.run import RunState


# Every workflow stage; a test holds `story.AGENTS` to this list.
STAGE_PHASE = {
    "loading data": 0,
    "profiling data": 1, "inferring relationships": 1,
    "conceptual modelling": 2,
    "generating dbt models": 3, "dbt compile/build/test": 3, "validation and repair": 3,
    "analytical interpretation": 4, "analysis acceptance": 4,
    "analytical finding": 5,
    "visualisation generation": 6,
}


def repair_counts(state: RunState) -> dict[str, int]:
    counts = {}
    for label, key in (("Model design", "conceptual_attempts"), ("dbt", "dbt_attempts"),
                       ("Analysis", "analysis_attempts"), ("Findings", "finding_attempts")):
        counts[label] = sum(item.get("attempt", 1) > 1 for item in state.get(key, []))
    if not state.get("dbt_attempts"):
        counts["dbt"] = state.get("repair_attempts", 0)
    return counts


def failure_message(state: RunState) -> str:
    """Where the run stopped, not why: the cause may be the data, the model service or a run limit."""
    from src.ui.story import agent_groups  # story imports this module

    messages = {
        "Modeller": "The run stopped while the Modeller was reading the files and designing the data model.",
        "dbt engineer": "The run stopped while the dbt engineer was building and testing the data model.",
        "Analyst": "The run stopped while the Analyst was answering the question.",
        "Plotter": "The run stopped while the Plotter was drawing the charts.",
    }
    groups = agent_groups({**state, "status": "failed"})
    failed = next((group["name"] for group in groups if group["status"] == "failed"), None)
    return messages.get(failed, "The run stopped before it could finish.")


def duration_label(state: RunState) -> str:
    events = state.get("events", [])
    start = state.get("started_at_utc") or next((e.get("time") for e in events if e.get("time")), None)
    end = next((e.get("time") for e in reversed(events) if e.get("time")), None)
    if not start or not end:
        return "Unavailable"
    try:
        seconds = max(0, int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()))
    except (ValueError, TypeError):
        return "Unavailable"
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
