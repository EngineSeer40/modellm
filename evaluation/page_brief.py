"""What the charts and statements judges read: a finished page, and what is needed to check it. Why there are two:
../docs/findings/2026-12-29-scoring-a-page.md."""

import base64
import json
import shutil
import tempfile
from pathlib import Path

import numpy as np

from src.database import connect
from src.storage import DUCKDB_FILENAME
from src.ui.saved_run import load_saved_run
from src.ui.static_demo import build_context, scrub

# How every brief's instructions end.
HOW_TO_READ = """- index.md: the names of all the files here. Read every one of them before answering.
- request.md: what was asked.
- chart-N.json: each chart as the page draws it, with its styling template removed.
- data.md: the source files. model.md: the data model built from them. result-N.md: the rows and SQL behind the results.

In those last files, what is marked "Visitor" is on the page. What is marked "Checking" is there only for you, to check
the page against: don't count it as something the page told the reader.

A long list or table is cut and says so. Its length, counts and ranges were worked out by code from all of it.

The page was built from the run's saved record with today's page code.

Answer each question from these files. Where they don't hold enough to tell, answer "can't tell". Quote what shows it."""

# Longer than the first number, a list or table is cut to the second.
ITEMS, FIRST_ITEMS = 150, 30
ROWS, FIRST_ROWS = 150, 40
VALUES = 30  # A column with no more different values than this has each listed with its number of rows.


def build(run, folder, written: bool) -> tuple[dict[str, str], list[str], int]:
    """The brief's files, the names of the page's statements and the number of its charts. Without `written`, no
    text by an agent is given, so there are no statements."""
    with tempfile.TemporaryDirectory() as temporary:
        # Building the page opens the database in a way that writes beside it, so it is only ever given a copy.
        copy = Path(temporary) / "run"
        copy.mkdir()
        folder = Path(folder)
        names = ["result.json", DUCKDB_FILENAME, f"{DUCKDB_FILENAME}.wal",
                 *(chart["file"] for chart in run.record.get("charts") or [])]
        for name in names:
            source = folder / name
            if source.resolve().is_relative_to(folder.resolve()) and source.is_file():
                (copy / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, copy / name)
        state = load_saved_run(copy)
        if state["status"] != "complete":
            raise ValueError("Only a complete run has a page to judge")
        context = build_context(state)
        files = {"request.md": f"# The request\n\n{context['request']}\n"}
        files["page.md"], statements, charts = _page(context) if written else _shown(context)
        for number, chart in enumerate(charts, 1):
            files[f"chart-{number}.json"] = _json(_chart(json.loads(context["chart_files"][chart]))) + "\n"
        database = copy / DUCKDB_FILENAME
        if database.is_file():
            with connect(database, read_only=True) as con:
                files["data.md"] = _sources(context, con)
                files["model.md"] = _model(state, context, con)
                files.update(_results(state, context, con))
    files["index.md"] = "\n".join(["# The files here", "", "instructions.md", *files]) + "\n"
    return files, statements, len(charts)


def _rows(result: dict) -> list[str]:
    """The result rows a visitor sees."""
    if not (table := result["table"]):
        return ["The result rows are not on the page.", ""]
    return [" | ".join(table["columns"]), *(" | ".join(row) for row in table["rows"]),
            f"First {table['shown']} of {table['total']} rows (all rows: result-{result['index'] + 1}.md)", ""]


def _charts(result: dict, charts: list[str]) -> list[str]:
    """A result's charts as the page lists them. Each drawn one is added to `charts`, which numbers them."""
    lines = []
    for chart in result["charts"]:
        if chart["src"]:
            charts.append(chart["src"])
            where = f"chart-{len(charts)}.json, drawn from result-{result['index'] + 1}.md"
        else:
            where = "This chart is unavailable."
        caption = f"Caption: {chart['title']}. " if chart["show_title"] else ""
        lines.append(f"- {caption}{where}")
    return [*lines, *(f"- Chart skipped: {title}." for title in result["skipped"])]


def _shown(context: dict) -> tuple[str, list[str], list[str]]:
    """The page without any text by an agent: headings, rows, captions and notices."""
    lines, charts = ["# The results and charts, as a visitor sees them", ""], []
    for section in context["sections"]:
        lines.extend([f"## {section['title']}", ""])
        for result in section["results"]:
            lines.extend([*_rows(result), *_charts(result, charts), ""])
    return "\n".join(lines), [], charts


def _page(context: dict) -> tuple[str, list[str], list[str]]:
    """The page as text, the names of its statements, and its charts' names in the context."""
    lines, statements, charts = ["# The page, as a visitor sees it", ""], [], []

    def statement(name: str, *text: str) -> None:
        statements.append(name)
        lines.extend([f"[{name}] {text[0]}", *text[1:], ""])

    def card(name: str, headline: str, detail, *more: str) -> None:
        same = " ".join(str(detail or "").split()) in ("", " ".join(headline.split()))
        statement(name, headline, *([] if same else [f"In the agent's words: {detail}"]), *more)

    statement("headline", context["question"])
    lines.append("The request is shown under it (request.md).\n")
    for (heading, cards, _), prefix in zip(context["noticed"], ("noticed", "assumed", "unsettled")):
        lines.append(f"## {heading}\n")
        if not cards:
            lines.append("None recorded\n")
        for number, item in enumerate(cards, 1):
            card(f"{prefix}-{number}", item["headline"], item["detail"])
    lines.append("## Why it's built this way\n")
    for number, fact in enumerate(context["facts"], 1):
        card(f"fact-{number}", fact["fact"] if fact["fallback"] else fact["headline"], fact["detail"],
             *(f"Table {fact['fact']} joins to {join['Joins to']} on {join['On']}" for join in fact["joins"]))
    lines.append("## The data model (its tables and fields are drawn as a diagram: model.md)\n")
    if context["model_rows"]:
        statement("model-table", "Table | Role | One row is",
                  *(" | ".join(row.values()) for row in context["model_rows"]))
    if test := context["test_line"]:
        lines.append(f"Built with dbt: {test['passed']} of {test['total']} data tests passed\n")
    if context["dbt_explanation"]:
        statement("explanation", "How it was built:", context["dbt_explanation"])
    lines.append("## Answers in SQL\n")
    for number, section in enumerate(context["sections"], 1):
        statement(f"section-{number}", section["title"], section["question"] or "")
        for result in section["results"]:
            index = result["index"] + 1
            lines.extend(_rows(result))
            statement(f"method-{index}", "How this was calculated:",
                      *(f"{label}: {value}" for label, value in result["calculation"]))
    lines.append("## Charts\n")
    for section in context["drawn_sections"]:
        lines.append(f"### {section['title']}")
        for result in section["results"]:
            lines.extend(_charts(result, charts))
        lines.append("")
    return "\n".join(lines), statements, charts


def _value(value):
    """A cell as something JSON can hold, unrounded."""
    value = value.item() if isinstance(value, np.generic) else value
    if value is None or isinstance(value, float) and not np.isfinite(value):
        return None
    return value if isinstance(value, (bool, int, float)) else scrub(str(value))


def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _about(values: list) -> dict:
    """How many, how many different, and their range: of a list too long to show, or of a column."""
    held = [value for value in values if value is not None]
    about = {"length": len(values), "blank": len(values) - len(held), "distinct": len(set(map(_text, held)))}
    for kinds in ((int, float), str):
        if held and all(isinstance(value, kinds) for value in held):
            about.update(min=min(held), max=max(held))
    return about


def _chart(value):
    """Plotly's JSON with its packed arrays as numbers, no styling template, and long lists cut."""
    if isinstance(value, dict):
        if "bdata" in value:
            array = np.frombuffer(base64.b64decode(value["bdata"]), dtype=value["dtype"])
            if "shape" in value:
                array = array.reshape([int(size) for size in str(value["shape"]).split(",")])
            return _chart(array.tolist())
        return {key: _chart(item) for key, item in value.items() if key != "template"}
    if isinstance(value, float) and not np.isfinite(value):
        return None
    if not isinstance(value, list):
        return value
    items = [_chart(item) for item in value]
    if len(items) <= ITEMS:
        return items
    cut = {"cut": f"only the first {FIRST_ITEMS} are shown", "first": items[:FIRST_ITEMS]}
    if all(isinstance(item, list) for item in items):  # Rows: what each position holds.
        width = max(map(len, items))
        return {**cut, "length": len(items),
                "positions": [_about([row[i] for row in items if i < len(row)]) for i in range(width)]}
    if any(isinstance(item, (dict, list)) for item in items):
        return {**cut, "length": len(items)}
    return {**cut, **_about(items)}


def _json(value, indent: str = "") -> str:
    """JSON in short lines, as whoever reads it may be shown only the start of a long one."""
    if len(flat := _text(value)) <= 100 or not isinstance(value, (dict, list)):
        return flat
    deeper = indent + " "
    if isinstance(value, dict):
        parts = [f"{_text(key)}: {_json(item, deeper)}" for key, item in value.items()]
        return "{\n" + ",\n".join(deeper + part for part in parts) + f"\n{indent}}}"
    if any(isinstance(item, (dict, list)) for item in value):
        return "[\n" + ",\n".join(deeper + _json(item, deeper) for item in value) + f"\n{indent}]"
    lines = [""]
    for item in map(_text, value):
        if lines[-1] and len(lines[-1]) + len(item) > 100:
            lines.append("")
        lines[-1] += item + ", "
    return "[\n" + "\n".join(deeper + line.rstrip() for line in lines).rstrip(",") + f"\n{indent}]"


def _table(con, schema: str, name: str) -> tuple[list[str], list[tuple]] | None:
    quoted = ".".join('"' + str(part).replace('"', '""') + '"' for part in (schema, name))
    if not con.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
                       [schema, str(name)]).fetchone():
        return None
    cursor = con.execute(f"SELECT * FROM {quoted}")
    columns = [column[0] for column in cursor.description]
    return columns, [tuple(map(_value, row)) for row in cursor.fetchall()]


def _columns(columns: list[str], rows: list[tuple]) -> list[str]:
    """One line for each column, over every row."""
    lines = []
    for position, column in enumerate(columns):
        values = [row[position] for row in rows]
        about = _about(values)
        line = f"- {column}: " + ", ".join(f"{key} {_text(item)}" for key, item in about.items() if key != "length")
        if about["distinct"] <= VALUES:
            counts = {}
            for value in map(_text, values):
                counts[value] = counts.get(value, 0) + 1
            line += "; rows with each value: " + ", ".join(f"{value} x{counts[value]}" for value in sorted(counts))
        lines.append(line)
    return lines


def _sources(context: dict, con) -> str:
    lines = ["# Source files", ""]
    for file in context["files"]:
        lines.extend([f"## {file['name']}: {file['rows']} rows, {file['columns']} columns", ""])
        if "rows" in (preview := file["preview"]):
            lines.extend([f"Visitor. {preview['caption']}:", " | ".join(preview["columns"]),
                          *(" | ".join(scrub(row)) for row in preview["rows"]), ""])
        lines.extend(["Visitor. Column profile (column | type | nulls | distinct values | unique):",
                      *(" | ".join(map(str, row)) for row in file["profile"]), ""])
        if table := _table(con, "raw", file["name"]):
            lines.extend([f"Checking. Every column over all {len(table[1]):,} rows:", *_columns(*table), ""])
    return "\n".join(lines)


def _model(state: dict, context: dict, con) -> str:
    plan = state.get("plan") or {}
    target = plan.get("target_model", plan)
    lines = ["# The data model", ""]
    for name in state.get("model_names") or []:
        if not (table := _table(con, "main", name)):
            continue
        lines.extend([f"## {name}: {len(table[1]):,} rows", f"Visitor. Fields: {', '.join(table[0])}",
                      "Checking. Every field over all rows:", *_columns(*table), ""])
    lines.extend(["## Joins", ""])
    for fact in target.get("facts") or []:
        for link in fact.get("dimension_links") or []:
            pairs = [(p["fact_field"], p["dimension_field"]) for p in link.get("key_pairs") or []]
            fact_name, dimension = fact["name"], link["dimension_model"]
            on = " and ".join(f"{fact_name}.{a} = {dimension}.{b}" for a, b in pairs)
            lines.append(f"Visitor. {fact_name} joins to {dimension}" + (f" on {on}" if on else ""))
            left, right = _table(con, "main", fact_name), _table(con, "main", dimension)
            if pairs and left and right and all(a in left[0] and b in right[0] for a, b in pairs):
                keys = {tuple(row[right[0].index(b)] for _, b in pairs) for row in right[1]}
                held = [tuple(row[left[0].index(a)] for a, _ in pairs) for row in left[1]]
                blank = sum(None in key for key in held)
                unmatched = sum(None not in key and key not in keys for key in held)
                lines.append(f"Checking. Of {len(held):,} rows, {blank:,} have a blank key and {unmatched:,} have a key "
                             f"that matches nothing in {dimension}.")
    return "\n".join(lines) + "\n"


def _results(state: dict, context: dict, con) -> dict[str, str]:
    records = state.get("analysis_results") or []
    files = {}
    for section in context["sections"]:
        for result in section["results"]:
            index = result["index"]
            record = records[index] if index < len(records) else {}
            lines = [f"# Result {index + 1}: {section['title']}", "", "Visitor, on opening \"The SQL\":", "```sql",
                     result["sql"], "```", ""]
            if table := _table(con, "analysis", record.get("result_id")):
                columns, rows = table
                shown = rows if len(rows) <= ROWS else rows[:FIRST_ROWS]
                which = (f"All {len(rows):,} rows" if len(shown) == len(rows)
                         else f"Cut: only the first {len(shown)} of {len(rows):,} rows")
                lines.extend([f"Checking. Every column over all {len(rows):,} rows:", *_columns(columns, rows), "",
                              f"Checking. {which} (the page shows the first few):", _text(columns),
                              *(_text(list(row)) for row in shown)])
            files[f"result-{index + 1}.md"] = "\n".join(lines) + "\n"
    return files
