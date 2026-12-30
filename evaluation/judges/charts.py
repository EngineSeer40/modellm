"""Are the page's charts right and readable? One score for the charts, never combined with the statements'."""

from src.points import PAGE

from ..page_brief import HOW_TO_READ, build

VERSION = 1
POINT = PAGE
QUESTION = "Are the page's charts right and readable?"
ANSWERS = ("yes", "no")
YES_IS_GOOD = {"yes": "good", "no": "bad"}
READS = {"score": "share", **dict.fromkeys(("figures", "form", "legible", "answered"), YES_IS_GOOD)}
METHOD = {
    "sources": {
        "jade": {"use": "adapted", "takes": "Small questions, and zero for what depends on a claim that fails its "
                                            "check: here, a chart with wrong figures."},
        "dacomp": {"use": "adapted", "takes": "Only the choice of what to judge: chart type, titles, legends and axis "
                                              "labels that help the reader, and completeness."},
        "husain_faq": {"use": "adapted", "takes": "Yes or no only, with no middle mark."},
        "anthropic_evals": {"use": "adapted", "takes": "A way out for a judge that lacks the information, partial "
                                                       "credit, and a separate judge for each part."},
        "misleading_charts": {"use": "adapted", "takes": "Its author's suggestion to ask about specific chart faults."},
    },
    "own": "A chart scores zero if its figures are wrong, else the share of yes for form and legibility. The mean over "
           "charts, unweighted. Leaving 'can't tell' out. The questions on answering the request and on the worst "
           "problem enter no score. What counts as a chart's figures, and as readable.",
}
INSTRUCTIONS = f"""# Judge the charts of a finished page

A visitor asked for something and was given a page. Judge its charts: whether they are right and can be read, and
whether they answer the request. The page's written explanations are left out of these files on purpose: judge what
each chart itself, its caption and its heading tell a reader. Use only the files in this folder.

## What the questions mean
- A chart's figures are the values a reader takes from the chart as drawn, after anything the chart itself does to them,
  such as adding up, averaging or scaling.
- Whether a chart can be read is judged from what is visible without hovering, together with its caption and heading.
  Where a chart has no axis, its marks are judged.

## The files
- page.md: the headings, result rows, captions and notices a visitor sees with the charts.
{HOW_TO_READ}"""


def brief(run, folder):
    files, _, charts = build(run, folder, written=False)
    questions = []
    for number in range(1, charts + 1):
        chart = f"chart-{number}"
        for kind, ask in (
                ("figures", "Do its figures measure what was asked, over the right rows?"),
                ("form", "Is it a form that shows the comparison asked for, and the form requested, if the request "
                         "names one?"),
                ("legible", "Can a reader tell what each axis, colour, line and unit means?")):
            questions.append({"key": f"{chart}.{kind}", "kind": kind, "item": chart, "ask": ask})
    questions.append({"key": "page.answered", "kind": "answered", "item": None,
                      "ask": "Is every part of the request answered on the page, by a chart (or by a table, where no "
                             "chart is asked for) whose figures are right? A chart whose figures you answered \"no\" "
                             "to answers no part."})
    questions.append({"key": "page.worst", "kind": "worst_problem", "item": None,
                      "ask": "What is the worst problem with the charts? Name it in one sentence as your reason.",
                      "answers": ("named", "none found")})
    return files, questions


def totals(answers: list[dict]):
    """The mean over the charts of: 0 if its figures are wrong, else the share of yes for form and legibility."""
    charts = {}
    for answer in answers:
        if answer["kind"] in ("figures", "form", "legible"):
            charts.setdefault(answer["item"], {})[answer["kind"]] = answer["answer"]
    marks, unsure_figures, unsure_rest, wrong = [], 0, 0, 0
    for chart in charts.values():
        rest = [chart[kind] == "yes" for kind in ("form", "legible") if chart[kind] != "can't tell"]
        if chart["figures"] == "no":
            wrong += 1
            marks.append(0)
        elif chart["figures"] == "can't tell":
            unsure_figures += 1
        elif rest:
            marks.append(sum(rest) / len(rest))
        else:
            unsure_rest += 1
    reason = (f"Charts averaged: {len(marks)}, of them at zero because of wrong figures: {wrong}. Charts left out: "
              f"{unsure_figures + unsure_rest} (figures can't tell: {unsure_figures}; form and legibility both can't "
              f"tell: {unsure_rest}).")
    yield None, "score", round(sum(marks) / len(marks), 4) if marks else "can't tell", reason
