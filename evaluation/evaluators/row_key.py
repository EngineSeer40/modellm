"""Does each result's declared row_key identify one row?"""

import json

from src.tools.result_tools import quoted

VERSION = 1
QUESTION = "Does the declared row_key identify one row?"
READS = {"pass": "good", "fail": "bad"}
METHOD = {"sources": {}, "own": (
    "No published method. Our own test of a promise FactFlow's contracts declare: row_key "
    "identifies one row.")}


def evaluate(run):
    # Results are matched to their analyses by position: older records give them no shared ID.
    analyses = (run.record.get("analysis") or {}).get("analyses") or []
    for position, result in enumerate(run.record["analysis_results"]):
        spec = analyses[position] if position < len(analyses) else {}
        item = f"{result.get('result_id') or position}: {result.get('title')}"
        yield item, *_judge(spec, result, run.database)


def _judge(spec: dict, result: dict, database) -> tuple[str, str]:
    if "row_key" not in spec:
        return "can't tell", "The record has no row_key field"
    key = spec["row_key"]
    if key is None:
        return "doesn't apply", "No row_key was declared"
    if not key:
        return "doesn't apply", "The declared row_key is empty: no combination of columns identifies a row"
    if database is None:
        return "can't tell", "The run has no database"

    table = result.get("relation", "").removeprefix("analysis.").strip('"')
    # DuckDB names don't depend on case.
    columns = {name.lower(): name for (name,) in database.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'analysis' AND table_name = ?",
        [table]).fetchall()}
    if not columns:
        return "can't tell", "The result's table is not in the database"
    missing = [name for name in key if name.lower() not in columns]
    if missing:
        return "can't tell", f"The result's table has no column {', '.join(missing)}"
    relation = f"analysis.{quoted(table)}"
    rows = database.execute(f"SELECT count(*) FROM {relation}").fetchone()[0]
    if not rows:
        return "can't tell", "The result has no rows"

    names = ", ".join(quoted(columns[name.lower()]) for name in key)
    # GROUP BY puts blanks together. The window counts the repeated keys before LIMIT keeps one.
    repeated = database.execute(
        f"SELECT {names}, count(*), count(*) OVER () FROM {relation} GROUP BY {names} "
        f"HAVING count(*) > 1 ORDER BY count(*) DESC, {names} LIMIT 1").fetchone()
    if repeated is None:
        return "pass", f"No two of {rows} rows share the same {', '.join(key)}"
    *values, times, keys = repeated
    example = json.dumps(dict(zip(key, values)), default=str)
    return "fail", f"{keys} repeated key(s); for example {example} appears {times} times"
