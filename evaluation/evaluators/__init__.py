"""One module per evaluator: VERSION, QUESTION, METHOD, and evaluate(run) yielding (item, answer, reason).

Attach a module to a point in ../evaluators.yaml.

`run.record` is the run's result.json as plain data. `run.database` is a read-only connection to its database, or
None if the run has none. `run.case` is the case with its facts, or None if the run has no evaluation.json. An
answer is a string, a number or a boolean; answer `can't tell` when the record lacks a field the check needs.
`error` is reserved for a check that raised.

METHOD says what the method rests on. It is stored with every score, and a module without it is refused:

    {"sources": {"<key in ../sources.yaml>": {"takes": "<what, in words>", "use": "as published" or "adapted"}},
     "own": "<what is our own choice>"}

With no outside source, "sources" is empty and "own" says so in words. Changing what a method declares it takes from
a source means a new VERSION; correcting a typing error doesn't.

Optional: a fourth value beside an answer, a dict naming the `agent` and `attempt` it is about; DATA_TYPE, the
answers' Langfuse type when it isn't the Python type's (a word is never sent as NUMERIC or BOOLEAN); and KIND,
who scores, "code" unless said otherwise, such as "judge".
"""
