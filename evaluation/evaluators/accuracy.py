"""How many of the case's known figures does the Analyst's result have right?"""

import datetime
import math
import numbers
import re

from src.tools.result_tools import quoted

VERSION = 1
QUESTION = "What share of the case's known figures does the Analyst's result have right?"
READS = "share"
METHOD = {"sources": {}, "own": (
    "No published method. Our own comparison of the Analyst's result with the answers a case states, figure by "
    "figure, by label and month, allowing a difference of 0.01.")}

MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
# The second term only absorbs how binary numbers store two decimals: 33.34 - 33.33 is a little over 0.01.
TOLERANCE = 0.01 + 1e-9


def evaluate(run):
    facts = (run.case or {}).get("facts") or {}
    tables = {name: figures for name, value in facts.items() if (figures := _figures(value))}
    if not tables:
        yield "facts", "doesn't apply", "The run's case states no table of known answers"
        return
    for name, expected in tables.items():
        yield name, *_judge(expected, run)


def _figures(value) -> dict | None:
    """{(label, month): (label as the case writes it, number)} if the fact maps label to month to number, else None."""
    if not isinstance(value, dict) or not value:
        return None
    figures = {}
    for label, months in value.items():
        if not isinstance(months, dict) or not months:
            return None
        for month, number in months.items():
            if not (isinstance(month, str) and MONTH.fullmatch(month)) or not _is_number(number):
                return None
            figures[_label(label), month] = (str(label), number)
    return figures


def _is_number(value) -> bool:
    # DECIMAL columns give Decimal, which isn't a numbers.Real.
    return isinstance(value, numbers.Number) and not isinstance(value, (bool, complex))


def _figure(value) -> float | None:
    """The number a result holds, also one stored as text, or None."""
    if not (_is_number(value) or isinstance(value, str)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _label(value) -> str:
    return str(value).strip().casefold()


def _month(value) -> str | None:
    if isinstance(value, datetime.date):  # A datetime is one too.
        return value.strftime("%Y-%m")
    if isinstance(value, str) and MONTH.fullmatch(value.strip()):
        return value.strip()
    return None


def _judge(expected: dict, run) -> tuple[float | str, str]:
    if run.database is None:
        return "can't tell", "The run has no database"
    analyses = (run.record.get("analysis") or {}).get("analyses") or []
    labels, months = {label for label, _ in expected}, {month for _, month in expected}
    fits, held_labels, held_months = [], False, False
    # Results are matched to their analyses by position: older records give them no shared ID.
    for position, result in enumerate(run.record.get("analysis_results") or []):
        table = result.get("relation", "").removeprefix("analysis.").strip('"')
        if not run.database.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = 'analysis' AND table_name = ?",
                [table]).fetchone():
            return "can't tell", "A result's table is not in the database"
        cursor = run.database.execute(f"SELECT * FROM analysis.{quoted(table)}")
        names = [column[0] for column in cursor.description]
        rows = cursor.fetchall()
        columns = [[row[index] for row in rows] for index in range(len(names))]
        label_columns = [index for index, values in enumerate(columns)
                         if any(isinstance(value, str) and _label(value) in labels for value in values)]
        month_columns = []
        for index, values in enumerate(columns):
            filled = [_month(value) for value in values if value is not None]
            if all(filled) and months.intersection(filled):
                month_columns.append(index)
        held_labels, held_months = held_labels or bool(label_columns), held_months or bool(month_columns)
        if label_columns and month_columns:
            spec = analyses[position] if position < len(analyses) else {}
            fits.append((spec, names, rows, label_columns, month_columns))

    if not fits:
        lacking = [what for what, held in (("labels", held_labels), ("months", held_months)) if not held]
        return "can't tell", (f"No result column holds the {' or the '.join(lacking)}" if lacking else
                              "No one result holds both the labels and the months")
    if len(fits) > 1:
        return "can't tell", f"{len(fits)} analyses hold the labels and the months"
    [(spec, names, rows, label_columns, month_columns)] = fits
    for what, found in (("labels", label_columns), ("months", month_columns)):
        if len(found) > 1:
            return "can't tell", f"More than one column holds the {what}: {', '.join(names[i] for i in found)}"

    figure = ((spec.get("requested_plot") or {}).get("columns") or {}).get("y")
    if figure is None:
        essential = [m["field"] for m in spec.get("measures") or [] if m.get("role") == "essential"]
        if len(essential) != 1:
            return "can't tell", f"The figure can't be told: no requested y and {len(essential)} essential measures"
        figure = essential[0]
    # DuckDB names don't depend on case.
    at = {name.lower(): index for index, name in enumerate(names)}.get(figure.lower())
    if at is None:
        return "can't tell", f"The result has no column {figure}"
    [label_at], [month_at] = label_columns, month_columns
    if at in (label_at, month_at):
        return "can't tell", f"The figure can't be told: {figure} holds the labels or the months"

    found, extra = {}, 0
    for row in rows:
        key = (_label(row[label_at]), _month(row[month_at]))
        if key in expected:
            found.setdefault(key, []).append(row[at])
        else:
            extra += 1

    right, missing, repeated, wrong, absent = 0, 0, 0, [], []
    for (label, month), (written, number) in expected.items():
        values = found.get((label, month), [])
        shown = f"{written} {month}: {number} expected"
        if not values or values == [None]:
            missing += 1
            absent.append(f"{shown}, none found")
        elif len(values) > 1:
            repeated += 1
            wrong.append(f"{shown}, {len(values)} rows found ({', '.join(str(v) for v in values[:3])})")
        elif (held := _figure(values[0])) is not None and math.fabs(held - float(number)) <= TOLERANCE:
            right += 1
        else:
            wrong.append(f"{shown}, {values[0]} found")

    reason = f"{right} of {len(expected)} figures match in {figure}; {missing} missing"
    if repeated:
        reason += f"; {repeated} with several rows"
    if extra:
        reason += f"; {extra} extra rows"
    if examples := (wrong + absent)[:3]:
        reason += f"; for example {'; '.join(examples)}"
    return right / len(expected), reason
