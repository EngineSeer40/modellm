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

Optional: READS, how a comparison reads the answers. Either which answers are good and which bad, such as
{"pass": "good", "fail": "bad"} (any other answer is neither), or for numbers "higher" or "lower", whichever is
better, or "share" for a 0 to 1 share where higher is better and a failed run counts as zero. A module without it
is shown and not compared.

Optional: a fourth value beside an answer, a dict naming the `agent` and `attempt` it is about; DATA_TYPE, the
answers' Langfuse type when it isn't the Python type's (a word is never sent as NUMERIC or BOOLEAN); and KIND,
who scores, "code" unless said otherwise, such as "judge".

A module that can also act during a run has `act(run)`, which returns

    None                          let the work through
    ("send_back", "<why>")        send it back to the agent that made it; only at plan, models and results
    ("stop", "<why>")             end the run here, on purpose

A setup names it for a point (`checks: {results: <module>}`); evaluators.yaml plays no part in that. `run` is as
for `evaluate`, but holds the run as it stands, with the work at the point and before anything later, so
`run.record` has no final status. The reason of a send-back is what the agent is told. It counts against the
agent's retry limit, and with no retry left the run fails with it. An `act` that raises, or returns anything
else, fails the run. It calls no model: that wouldn't be counted against the run's limits.
"""
