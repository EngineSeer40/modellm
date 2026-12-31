"""Can the request be answered from the Modeller's plan? The judge isn't given any SQL."""

from src.points import PLAN

from ..handoff_brief import ANSWERS, HOW_TO_READ, YES_IS_GOOD, index, total
from ..page_brief import _json

VERSION = 1
POINT = PLAN
QUESTION = "Can the request be answered correctly from the plan of the data model?"
READS = {"score": "share", **dict.fromkeys(("grain", "joins", "answerable"), YES_IS_GOOD)}
METHOD = {
    "sources": {},
    "own": "Our own, resting on no outside source: yes or no questions on each fact table's row meaning and joins, and "
           "on whether the plan as a whole can answer the request. The score is the share of yes, leaving 'can't "
           "tell' out.",
}
INSTRUCTIONS = f"""# Judge the plan of a data model

A modeller was given a request and source files, and planned the tables to build from them. Nothing of what was done
with the plan is here. Judge whether the request can be answered correctly from it. Use only the files in this folder.

## What the questions mean
- A fact table's row meaning, also called its grain, is what one row of it stands for.
- A fact table's joins are its links to dimension tables: the key pairs of each link, and the source paths that lead
  to them.

## The files
- request.md: what was asked.
- profiles.md: each source file's number of rows, and what is known of each of its columns.
- candidate-joins.md: joins between the source files that code proposed. They are candidates, not decisions.
- plan.json: the modeller's plan.
{HOW_TO_READ}"""


def brief(run, folder):
    plan = run.record["plan"]
    # The summary restates the plan in plain words for the page's reader, and decides nothing.
    plan = {key: value for key, value in plan.get("target_model", plan).items() if key != "summary"}
    joins = run.record.get("relationships")
    files = {
        "request.md": f"# The request\n\n{run.record['request']}\n",
        "profiles.md": f"# The source files' column profiles\n\n{_json(run.record['profiles'])}\n",
        "candidate-joins.md": f"# Candidate joins\n\n{_json(joins) if joins else 'None were found.'}\n",
        "plan.json": _json(plan) + "\n",
    }
    questions = []
    for fact in plan["facts"]:
        name = fact["name"]
        asked = [("grain", "Does its row meaning keep what the request needs from the source files?")]
        if fact.get("dimension_links"):
            asked.append(("joins", "Are its joins on the right columns?"))
        questions.extend({"key": f"{name}.{kind}", "kind": kind, "item": name, "ask": ask} for kind, ask in asked)
    questions.append({"key": "plan.answerable", "kind": "answerable", "item": None,
                      "ask": "Can the request be answered correctly from this plan?"})
    return {"index.md": index(files), **files}, questions


totals = total
