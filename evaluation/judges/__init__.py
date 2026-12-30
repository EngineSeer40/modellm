"""One module per judge. A judge's name must not be an evaluator's.

It declares:
- VERSION, and POINT, the point of the run it judges.
- METHOD, what it rests on, as an evaluator declares it (see ../evaluators/__init__.py). Every part and total of its
  answers is stored with it.
- QUESTION, what it judges as a whole.
- ANSWERS, the answers its questions allow unless a question says otherwise: words, or numbers such as 0, 0.5 and 1.
  `can't tell` is always allowed; `error` never is.
- INSTRUCTIONS, what the reader of the brief is told. The questions and how to answer are added after it.
- brief(run, folder), which returns (files, questions). `files` is {file name: text}: only what the judge may read,
  with no run ID, scores, cost or setup. `run` is as for an evaluator and `folder` is the run's folder, which must
  not be written to. The same run must give the same files and questions every time, or no verdict can be stored.

A question is a dict:
- "key", which names it, the same each time and no two alike.
- "kind", a plain name. Its answers are stored as scores named `<judge>.<kind>`, so questions of one kind share a
  name, whatever they are about.
- "item", what it is about, such as a chart; None for the whole point.
- "ask", the question in words.
- "answers", optional, what it allows instead of ANSWERS. A label, such as the type of the worst problem, is a
  question whose answers are words.
Anything else in it is the judge's own: the reader never sees it, and totals() gets it.

Optional: READS, how a comparison reads the answers, by kind (a total's name counts as a kind). Each entry is as an
evaluator declares it (see ../evaluators/__init__.py). A kind without one is shown and not compared.

Optional: totals(answers), which works out further scores from the checked answers, each its question with "answer",
"reason" and "evidence" added, and yields (item, name, value, reason). Each is stored as `<judge>.<name>`. The judge
never gives these.

The verdict file is JSON, with what the brief says to copy and one entry for each question, and nothing else:

    {"brief": "<copied from the instructions>", "answers": [{"key": "<key>", "answer": "<word or number>", "reason": "<text>", "evidence": "<quoted text>"}]}
"""
