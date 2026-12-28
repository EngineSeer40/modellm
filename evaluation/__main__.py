"""Commands: python -m evaluation run <case> [--paid], score <run folder>, and open <run folder or ID>."""

import argparse
import sys
from pathlib import Path

from .running import MAX_COST_USD, RUNS, run_case
from .scoring import SCORES, score
from .show import find_run, show


def _score(args, scores: Path) -> int:
    new, unreached, path = score(args.folder, scores)
    for s in new:
        answer = s["answer"] if s["status"] == "scored" else "error"
        item = f"  {s['item']}" if s["item"] else ""
        print(f"{s['point']}  {s['evaluator']} v{s['version']}{item}  {answer}  {' '.join(s['reason'].split())}")
    for point in unreached:
        print(f"{point}: never reached by this run, so nothing is scored there")
    if path:
        print(f"Scores: {path}")
    return 1 if any(s["status"] == "error" for s in new) else 0


def _max_cost(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not 0 < value <= MAX_COST_USD:  # Also refuses nan.
        raise argparse.ArgumentTypeError(f"must be above 0 and at most {MAX_COST_USD}, not {text}")
    return value


def _open(args, scores: Path) -> int:
    print(show(find_run(args.run), scores), end="")
    return 0


def main(argv: list[str] | None = None, scores: Path = SCORES, runs: Path = RUNS) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation")
    commands = parser.add_subparsers(required=True)
    # No abbreviations, so that only the whole word --paid spends money.
    command = commands.add_parser("run", help="run a case; costs money only with --paid", allow_abbrev=False)
    command.add_argument("case", help="the case's folder name under evaluation/cases")
    command.add_argument("--paid", action="store_true", help="call the models, which costs money")
    command.add_argument("--max-cost", type=_max_cost, default=MAX_COST_USD, metavar="USD",
                         help=f"lower the cost limit of USD {MAX_COST_USD}")
    command.set_defaults(handler=lambda args, scores: run_case(
        args.case, paid=args.paid, max_cost=args.max_cost, runs=runs, scores=scores))
    command = commands.add_parser("score", help="score a finished run")
    command.add_argument("folder", type=Path, help="the run's folder")
    command.set_defaults(handler=_score)
    command = commands.add_parser("open", help="show a run as plain text")
    command.add_argument("run", help="the run's folder, or its ID or the start of it")
    command.set_defaults(handler=_open)
    args = parser.parse_args(argv)
    try:
        return args.handler(args, scores)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
