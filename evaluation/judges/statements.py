"""Is what the page says true? One score for the statements, never combined with the charts'."""

from src.points import PAGE

from ..page_brief import HOW_TO_READ, build

VERSION = 1
POINT = PAGE
QUESTION = "Are the page's statements true?"
ANSWERS = ("yes", "no")
NO_CLAIM = "no claim"
YES_IS_GOOD = {"yes": "good", "no": "bad"}
READS = {"score": "share", "statement": YES_IS_GOOD, "limits": YES_IS_GOOD}
METHOD = {
    "sources": {
        "jade": {"use": "adapted", "takes": "Small questions, and a 0 to 1 score for the factual claims."},
        "dacomp": {"use": "adapted", "takes": "Only the choice of accuracy as a part to judge."},
        "husain_faq": {"use": "adapted", "takes": "Yes or no only, with no middle mark."},
        "anthropic_evals": {"use": "adapted", "takes": "A way out for a judge that lacks the information, partial "
                                                       "credit, and a separate judge for each part."},
    },
    "own": "Code, not the judge, lists the statements, one for each card or block. The score is the share of yes. "
           "Leaving 'can't tell' and 'no claim' out. The questions on limits and on the worst problem enter no score. "
           "What makes a statement false, and what counts as a limit.",
}
INSTRUCTIONS = f"""# Judge the statements of a finished page

A visitor asked for something and was given a page of text, tables and charts. Judge what the page says: whether each
statement agrees with the data, and whether it states the limits a reader needs. Use only the files in this folder.

## What the questions mean
- A statement does not agree with the data, and is answered "no", if any claim in it is false, however long it is.
- A limit is something about the data or the method that restricts what the figures can support, and that a reader
  couldn't tell from the page. It counts only if knowing it would change what a reader concludes.

## The files
- page.md: the text and result rows a visitor sees. Each statement to judge starts with its name in [brackets].
{HOW_TO_READ}"""


def brief(run, folder):
    files, statements, _ = build(run, folder, written=True)
    questions = [{"key": f"statement.{name}", "kind": "statement", "item": f"statement [{name}]",
                  "ask": f'Does it agree with the data? Answer "{NO_CLAIM}" if it says nothing that could be true or '
                         'false.', "answers": (*ANSWERS, NO_CLAIM)} for name in statements]
    questions.append({"key": "page.limits", "kind": "limits", "item": None,
                      "ask": "Does the page state every limit that would change what a reader concludes? Answer "
                             "\"yes\" also when there is no such limit."})
    questions.append({"key": "page.worst", "kind": "worst_problem", "item": None,
                      "ask": "What is the worst problem with what the page says? Name it in one sentence as your "
                             "reason.", "answers": ("named", "none found")})
    return files, questions


def totals(answers: list[dict]):
    """The share of yes among the statements answered yes or no."""
    given = [a["answer"] for a in answers if a["kind"] == "statement"]
    yes, no = given.count("yes"), given.count("no")
    reason = (f"Statements: yes {yes}, no {no}, can't tell {given.count("can't tell")}, "
              f"no claim {given.count(NO_CLAIM)}.")
    yield None, "score", round(yes / (yes + no), 4) if yes + no else "can't tell", reason
