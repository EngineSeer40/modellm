"""Does the Analyst's SQL do what the Analyst says it does? The judge isn't given the request."""

from src.points import RESULTS

from ..handoff_brief import ANSWERS, HOW_TO_READ, YES_IS_GOOD, index, total

VERSION = 1
POINT = RESULTS
QUESTION = "Does the SQL do what the analyst says it does?"
READS = {"score": "share", **dict.fromkeys(("population", "row", "measures"), YES_IS_GOOD)}
METHOD = {
    "sources": {},
    "own": "Our own, resting on no outside source: yes or no questions for each analysis on the population, the row "
           "and the measures, with the SQL read before the analyst's words. The score is the share of yes, leaving "
           "'can't tell' out.",
}
INSTRUCTIONS = f"""# Judge the SQL of an analysis

An analyst queried a data model and said what each query counts and calculates. Judge whether the SQL does what the
analyst says. Use only the files in this folder.

## The order of work
1. Read tables.md and every sql-N.md. Before you open any stated-N.md, note what each query does: which records it
   counts, what one row of its result is, and how each value in it is calculated.
2. Only then read the stated-N.md files, and compare them with what you noted.

## What the questions mean
- The population is which records are counted.
- One row is what one row of the query's result stands for.
- The question on measures is answered "no" if any one measure is calculated differently from its description.

## How to support an answer
Begin each reason with what the SQL does, as you noted it, then say how the analyst's words compare. As evidence, quote
the SQL that decides the answer.

## The files
- tables.md: the tables of the data model, with their columns and numbers of rows.
- sql-N.md: the SQL that was run for analysis N.
- stated-N.md: what the analyst says about analysis N.
{HOW_TO_READ}"""


def brief(run, folder):
    analyses = run.record["analysis"]["analyses"]
    results = run.record["analysis_results"]
    if len(analyses) != len(results):
        raise ValueError("The analyses and their results don't pair up")
    if run.database is None:
        raise ValueError("The run has no database")
    shared = {one["qualification_id"]: one for one in run.record["analysis"].get("qualifications") or []}
    queries, stated, questions = {}, {}, []
    for number, (analysis, result) in enumerate(zip(analyses, results), 1):
        queries[f"sql-{number}.md"] = f"# Analysis {number}: the SQL\n\n```sql\n{result['executed_sql']}\n```\n"
        stated[f"stated-{number}.md"] = _stated(number, analysis, shared)
        for kind, ask in (
                ("population", f"Does the SQL count the population that stated-{number}.md states?"),
                ("row", "Is one row of the result what the analyst says it is?"),
                ("measures", "Is each measure calculated as the analyst describes it?")):
            if kind != "measures" or analysis.get("measures"):
                questions.append({"key": f"analysis-{number}.{kind}", "kind": kind, "item": f"analysis {number}",
                                  "ask": ask})
    # The SQL comes before the analyst's words, as the judge reads the files in this order.
    files = {"tables.md": _tables(run), **queries, **stated}
    return {"index.md": index(files), **files}, questions


def _tables(run) -> str:
    lines = ["# The tables of the data model", ""]
    for name in run.record["model_names"]:
        columns = run.database.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name = ? ORDER BY ordinal_position", [name]).fetchall()
        quoted = name.replace('"', '""')
        rows = run.database.execute(f'SELECT count(*) FROM main."{quoted}"').fetchone()[0]
        lines.extend([f"## {name}: {rows:,} rows", *(f"- {column}: {kind}" for column, kind in columns), ""])
    return "\n".join(lines)


def _stated(number: int, analysis: dict, shared: dict) -> str:
    def identified_by(row_key) -> str:
        if row_key is None:  # An older record has no field either.
            return "none stated"
        return ", ".join(row_key) or "no combination of columns does"

    lines = [f"# Analysis {number}: what the analyst says", "",
             f"Population: {analysis['population_definition']}",
             f"One row is: {analysis['grain']}",
             f"Columns that identify a row: {identified_by(analysis.get('row_key'))}",
             f"Rules applied: {analysis.get('observation_rule') or 'none stated'}"]
    if name := analysis["query"].get("qualification_id"):
        population = shared[name]
        lines.extend(["", "## The shared population the query reads (__modellm_population)",
                      f"Population: {population['population_definition']}",
                      f"One row is: {population['grain']}",
                      f"Columns that identify a row: {identified_by(population.get('row_key'))}"])
    lines.extend(["", "## Measures"])
    for measure in analysis.get("measures") or []:
        lines.append(f"- {measure['field']} ({measure['semantic_type']}, {measure['additivity']}): "
                     f"{measure['description']}")
        if parts := measure.get("components"):
            lines.append(f"  Stated as {parts['numerator_field']} divided by {parts['denominator_field']}, "
                         f"times {parts.get('scale', 1.0):g}.")
    return "\n".join(lines) + "\n"


totals = total
