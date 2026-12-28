"""One module per evaluator: VERSION, QUESTION, and evaluate(run) yielding (item, answer, reason).

`run.record` is the run's result.json as plain data; `run.database` is a read-only connection to its
database, or None if the run has none. Attach a module to a point in ../evaluators.yaml.
"""
