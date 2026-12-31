"""Which analysis each chart of a run belongs to, for the checks of charts."""

from src.core.contracts import upgrade_record


def planned_charts(record: dict):
    """(item, status, position of its analysis or None, attempt or None) for each chart drawn or skipped."""
    record = upgrade_record(record)  # Older records keep a chart's selection inside its plan.
    analyses = (record.get("analysis") or {}).get("analyses") or []
    # A chart has no ID in common with its attempt: every attempt that wasn't skipped added one chart, in order.
    drawn = iter(record.get("charts") or [])
    for attempt in record.get("plot_attempts") or []:
        if attempt.get("status") == "skipped":
            yield attempt.get("title"), "skipped", _position(attempt, analyses), attempt
            continue
        chart = next(drawn, None)
        if chart is None:
            yield attempt.get("title"), attempt.get("status"), None, attempt
            continue
        position = _position(chart, analyses) if chart.get("title") == attempt.get("title") else None
        yield f"{chart.get('file')}: {chart.get('title')}", attempt.get("status"), position, attempt
    for chart in drawn:  # Charts the record has no attempt for.
        yield f"{chart.get('file')}: {chart.get('title')}", "accepted", _position(chart, analyses), None


def _position(chart: dict, analyses: list) -> int | None:
    # Results are in the order of their analyses. Titles can repeat, so the title only confirms the position.
    index = chart.get("result_index")
    if not isinstance(index, int) or not 0 <= index < len(analyses):
        return None
    title, expected = chart.get("title") or "", analyses[index].get("title")
    # A split chart is titled "<analysis title> — <value>".
    return index if title == expected or title.startswith(f"{expected} — ") else None
