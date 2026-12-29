"""How many rows of each planned join name a dimension row that isn't there?"""

from src.tools.result_tools import quoted

VERSION = 1
QUESTION = "How many rows have a key that matches nothing in the dimension?"
METHOD = {"sources": {}, "own": (
    "No published method. Our own count against a promise FactFlow's contracts declare, a planned "
    "join: the rows whose key matches nothing in the dimension.")}


def evaluate(run):
    facts = (run.record.get("plan") or {}).get("facts")
    if facts is None:
        yield "plan", "can't tell", "The record has no planned facts"
        return
    for fact in facts:
        if "dimension_links" not in fact:
            yield fact["name"], "can't tell", "The record has no dimension_links field"
            continue
        for link in fact["dimension_links"]:
            keys = ", ".join(pair["fact_field"] for pair in link["key_pairs"])
            # The key is named too: a fact can join one dimension twice.
            yield f"{fact['name']} ({keys}) -> {link['dimension_model']}", *_count(fact["name"], link, run.database)


def _count(fact: str, link: dict, database) -> tuple[int | str, str]:
    if database is None:
        return "can't tell", "The run has no database"
    pairs = link["key_pairs"]
    sides = []
    for table, names in ((fact, [pair["fact_field"] for pair in pairs]),
                         (link["dimension_model"], [pair["dimension_field"] for pair in pairs])):
        # DuckDB names don't depend on case.
        columns = {name.lower() for (name,) in database.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'main' AND lower(table_name) = lower(?)", [table]).fetchall()}
        if not columns:
            return "can't tell", f"The database has no table {table}"
        missing = [name for name in names if name.lower() not in columns]
        if missing:
            return "can't tell", f"Table {table} has no column {', '.join(missing)}"
        sides.append([quoted(name) for name in names])

    filled = " AND ".join(f"f.{name} IS NOT NULL" for name in sides[0])
    same = " AND ".join(f"d.{dimension} = f.{name}" for name, dimension in zip(*sides))
    total, blank, unmatched = database.execute(
        f"SELECT count(*), count(*) FILTER (WHERE NOT ({filled})), "
        f"count(*) FILTER (WHERE {filled} AND NOT EXISTS "
        f"(SELECT 1 FROM main.{quoted(link['dimension_model'])} d WHERE {same})) "
        f"FROM main.{quoted(fact)} f").fetchone()
    return unmatched, f"{total} rows, {blank} with a blank key; declared policy: {link['unmatched_policy']}"
