"""Commands: python -m evaluation run <case> [--setup <name>] [--paid], part <run> --from <point> [--to <point>]
[--setup <name>] [--edit <file>] [--allow <name>] [--paid], score <run folder>, open <run folder or ID>, brief <judge> <run>,
and verdict <judge> <run> <file> --model <name>."""

import argparse
import os
import sys
from pathlib import Path

from src.points import POINTS
from src.telemetry import configure_langfuse

from .judging import BRIEFS, store_verdict, write_brief
from .part_run import ALLOWED, STARTS, run_part
from .running import MAX_COST_USD, RUNS, run_case
from .scoring import ERROR, SCORES, inherited, load_record, score
from .setup_file import SETUPS
from .show import find_run, show
from .tracing import DATASET, keep_in_step


def _score(args, scores: Path) -> int:
    checked = set()
    new, unreached, path = score(args.folder, scores, checked=checked)
    for s in new:
        about = s["metadata"]
        item = f"  {about['item']}" if about["item"] else ""
        answer, reason = (str(about.get(key, s[key])) for key in ("value", "comment"))
        print(f"{about['point']}  {s['name']} v{about['version']}{item}  {answer}  {' '.join(reason.split())}")
    for point in unreached:
        record = load_record(args.folder)
        why = ("inherited from an earlier run" if inherited(record, point)
               else "never reached by this run")
        print(f"{point}: {why}, so nothing is scored there")
    _send(args.folder, scores, checked)
    if path:
        print(f"Scores: {path}")
    return 1 if any(s["value"] == ERROR for s in new) else 0


def _send(folder: Path, scores: Path, checked: set) -> None:
    # The scores are saved by now. What Langfuse does with them never changes the exit code.
    os.environ["MODELLM_LANGFUSE_PUBLIC"] = "false"
    configure_langfuse()
    for line in keep_in_step(folder, scores, checked=checked):
        print(line)


def _brief(args, scores: Path) -> int:
    print(f"Brief: {write_brief(args.judge, find_run(args.run), args.briefs)}")
    return 0


def _verdict(args, scores: Path) -> int:
    folder = find_run(args.run)
    new, checked, path = store_verdict(args.judge, folder, args.file, args.model, scores, args.briefs)
    for s in new:
        about = s["metadata"]
        item = f"  {about['item']}" if about["item"] else ""
        print(f"{about['point']}  {s['name']} v{about['version']}{item}  {s['value']}")
    _send(folder, scores, checked)
    print(f"Scores: {path}")
    return 0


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


def main(argv: list[str] | None = None, scores: Path = SCORES, runs: Path = RUNS,
         dataset: str = DATASET, briefs: Path = BRIEFS, setups: Path = SETUPS) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation")
    commands = parser.add_subparsers(required=True)
    # No abbreviations, so that only the whole word --paid spends money.
    command = commands.add_parser("run", help="run a case; costs money only with --paid", allow_abbrev=False)
    command.add_argument("case", help="the case's folder name under evaluation/cases")
    command.add_argument("--setup", metavar="NAME", help="a setup's file name in evaluation/setups, without .yaml")
    command.add_argument("--paid", action="store_true", help="call the models, which costs money")
    command.add_argument("--max-cost", type=_max_cost, default=MAX_COST_USD, metavar="USD",
                         help=f"lower the cost limit of USD {MAX_COST_USD}")
    command.add_argument("--experiment", metavar="NAME",
                         help="the experiment's name in Langfuse, instead of the case and the run ID")
    command.set_defaults(handler=lambda args, scores: run_case(
        args.case, paid=args.paid, max_cost=args.max_cost, runs=runs, scores=scores, experiment=args.experiment,
        dataset=dataset, setup_name=args.setup, setups=setups))
    command = commands.add_parser("part", help="run part of the chain from an earlier run; costs money only with "
                                  "--paid", allow_abbrev=False)
    command.add_argument("run", help="the earlier run's folder, or its ID or the start of it")
    command.add_argument("--from", dest="start", required=True, choices=STARTS,
                         help="start from what the earlier run handed on here")
    command.add_argument("--to", dest="stop", default=POINTS[-1], choices=POINTS[1:], help="stop after this point")
    command.add_argument("--setup", metavar="NAME", help="a setup's file name in evaluation/setups, without .yaml")
    command.add_argument("--edit", type=Path, metavar="FILE",
                         help="change what the earlier run handed on at --from; the form is in edits.py")
    command.add_argument("--allow", action="append", default=[], choices=ALLOWED,
                         help="use a source that would be refused, and label the run; may be given more than once")
    command.add_argument("--paid", action="store_true", help="call the models, which costs money")
    command.add_argument("--max-cost", type=_max_cost, default=MAX_COST_USD, metavar="USD",
                         help=f"lower the cost limit of USD {MAX_COST_USD}")
    command.add_argument("--experiment", metavar="NAME", help="the experiment's name in Langfuse")
    command.set_defaults(handler=lambda args, scores: run_part(
        args.run, start=args.start, stop=args.stop, paid=args.paid, max_cost=args.max_cost, runs=runs,
        scores=scores, allow=args.allow, experiment=args.experiment, dataset=dataset, setup_name=args.setup,
        setups=setups, edit=args.edit))
    command = commands.add_parser("score", help="score a finished run")
    command.add_argument("folder", type=Path, help="the run's folder")
    command.set_defaults(handler=_score)
    command = commands.add_parser("open", help="show a run as plain text")
    command.add_argument("run", help="the run's folder, or its ID or the start of it")
    command.set_defaults(handler=_open)
    command = commands.add_parser("brief", help="write what a judge reads about a finished run")
    command.add_argument("judge", help="the judge's module name in evaluation/judges")
    command.add_argument("run", help="the run's folder, or its ID or the start of it")
    command.set_defaults(handler=_brief, briefs=briefs)
    command = commands.add_parser("verdict", help="keep a judge's answers as scores")
    command.add_argument("judge", help="the judge's module name in evaluation/judges")
    command.add_argument("run", help="the run's folder, or its ID or the start of it")
    command.add_argument("file", type=Path, help="the judge's answers, as JSON")
    command.add_argument("--model", required=True, help="the model that judged")
    command.set_defaults(handler=_verdict, briefs=briefs)
    args = parser.parse_args(argv)
    try:
        return args.handler(args, scores)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
