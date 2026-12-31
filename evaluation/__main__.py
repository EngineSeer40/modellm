"""Commands: python -m evaluation run <case> [--setup <name>] [--paid | --simulated], part <run> --from <point> [--to <point>]
[--setup <name>] [--edit <file>] [--allow <name>] [--paid | --simulated], experiment <name> [--paid], score <run folder>,
score-experiment <name>, compare-experiment <name> [--also <scorer>],
conclude-experiment <name> <setup> adopt|reject|not-proven --reason "<text>", list-experiments, open <run folder or ID>, brief <judge> <run>, brief-experiment <judge> <name>,
verdict <judge> <run> <file> --model <name>, and verdict-experiment <judge> <name> <folder> --model <name>."""

import argparse
import os
import sys
from pathlib import Path

from src.points import POINTS
from src.telemetry import configure_langfuse

from .case import CASES
from .compare import compare
from .conclusion import VERDICTS, conclude, conclusions_text, list_experiments
from .experiment import EXPERIMENTS, SERIES, describe, load_plan, open_series
from .judging import BRIEFS, store_verdict, write_brief
from .part_run import ALLOWED, STARTS, run_part
from .running import MAX_COST_USD, RUNS, run_case
from .scoring import ERROR, SCORES, inherited, load_record, score
from .series import read_journal, run_series, summary
from .series_scores import brief_series, score_series, sealed, verdict_series
from .setup_file import SETUPS
from .show import find_run, show
from .spending import SPENDING, total_text
from .tracing import DATASET, keep_in_step


SIMULATED_HELP = "in place of --paid: Claude Code answers, on your Claude plan and with no Bedrock money"


def _score(args, scores: Path) -> int:
    checked, broken = set(), []
    new, unreached, path = score(args.folder, scores, checked=checked, broken=broken)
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
    for point, name, why in broken:
        print(f"{point}  {name}: not loaded, so not scored: {' '.join(why.split())}")
    _send(args.folder, scores, checked)
    if path:
        print(f"Scores: {path}")
    return 1 if broken or any(s["value"] == ERROR for s in new) else 0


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


def _experiment(args, scores: Path) -> int:
    if args.paid:
        return run_series(args.name, args.experiments, series=args.series, setups=args.setups, cases=args.cases,
                          runs=args.runs, scores=scores, spending=args.spending, dataset=args.dataset)
    changed: list = []
    plan = open_series(args.name, args.experiments, series=args.series, cases=args.cases, runs=args.runs,
                       changed=changed)
    if changed:
        print(f"Experiment: {plan.name}\nSealed {plan.sealed_at} in {plan.folder}\nQuestion: {plan.question}\n")
        print("Changed since the start, so --paid refuses to make more runs:")
        print("\n".join(f"  {one}" for one in changed))
        print("It can still be scored, judged and compared.\n")
        print(summary(plan, read_journal(plan.folder), args.runs, "So far:"))
        print("\n" + total_text(args.spending, 0.0))
        # It can't go on, so this is still an error, as `--paid` would give.
        raise ValueError(f"Experiment '{args.name}' is sealed and can't go on: {'; '.join(changed)}")
    plan = (open_series(args.name, args.experiments, series=args.series, cases=args.cases, runs=args.runs)
            or load_plan(args.name, args.experiments, setups=args.setups, cases=args.cases, runs=args.runs))
    entries = read_journal(plan.folder) if plan.folder else []
    print(describe(plan, started=bool(entries)))
    if entries:
        print("\n" + summary(plan, entries, args.runs, "So far:"))
    # The most it could still spend: what is left of its cap, or what all its runs could cost if that is less.
    print("\n" + total_text(args.spending, min(plan.cap_usd, len(plan.runs) * MAX_COST_USD)))
    print(f"\nTo run it, or to go on with it, which costs money, add --paid:\n"
          f"  uv run --frozen --env-file .env python -m evaluation experiment {args.name} --paid")
    return 0


def _sealed(args):
    return sealed(args.name, args.experiments, series=args.series, cases=args.cases, runs=args.runs)


def _score_experiment(args, scores: Path) -> int:
    return score_series(_sealed(args), args.runs, scores, _send)


def _compare_experiment(args, scores: Path) -> int:
    changed: list = []
    plan = sealed(args.name, args.experiments, series=args.series, cases=args.cases, runs=args.runs,
                  changed=changed)
    print(compare(plan, args.runs, scores, changed, args.also))
    print("\n" + conclusions_text(plan))
    return 0


def _conclude_experiment(args, scores: Path) -> int:
    changed: list = []
    plan = sealed(args.name, args.experiments, series=args.series, cases=args.cases, runs=args.runs,
                  changed=changed)
    print(conclude(plan, args.setup, args.verdict, args.reason, args.runs, scores, changed))
    return 0


def _list_experiments(args, scores: Path) -> int:
    print(list_experiments(args.experiments, series=args.series, setups=args.setups, cases=args.cases,
                           runs=args.runs))
    return 0


def _brief_experiment(args, scores: Path) -> int:
    return brief_series(args.judge, _sealed(args), args.runs, args.briefs)


def _verdict_experiment(args, scores: Path) -> int:
    return verdict_series(args.judge, _sealed(args), args.folder, args.model, args.runs, scores, _send)


def main(argv: list[str] | None = None, scores: Path = SCORES, runs: Path = RUNS,
         dataset: str = DATASET, briefs: Path = BRIEFS, setups: Path = SETUPS, experiments: Path = EXPERIMENTS,
         cases: Path = CASES, spending: Path | None = None, series: Path = SERIES) -> int:
    spending = spending or SPENDING  # Looked up here, so that tests can give another for every call.
    parser = argparse.ArgumentParser(prog="python -m evaluation")
    commands = parser.add_subparsers(required=True)
    # No abbreviations, so that only the whole word --paid spends money.
    command = commands.add_parser("run", help="run a case; costs money only with --paid", allow_abbrev=False)
    command.add_argument("case", help="the case's folder name under evaluation/cases")
    command.add_argument("--setup", metavar="NAME", help="a setup's file name in evaluation/setups, without .yaml")
    command.add_argument("--paid", action="store_true", help="call the models, which costs money")
    command.add_argument("--simulated", action="store_true", help=SIMULATED_HELP)
    command.add_argument("--max-cost", type=_max_cost, default=MAX_COST_USD, metavar="USD",
                         help=f"lower the cost limit of USD {MAX_COST_USD}")
    command.add_argument("--experiment", metavar="NAME",
                         help="the experiment's name in Langfuse, instead of the case and the run ID")
    command.set_defaults(handler=lambda args, scores: run_case(
        args.case, paid=args.paid, simulated=args.simulated, max_cost=args.max_cost, runs=runs, scores=scores, spending=spending,
        experiment=args.experiment, dataset=dataset, setup_name=args.setup, setups=setups))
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
    command.add_argument("--simulated", action="store_true", help=SIMULATED_HELP)
    command.add_argument("--max-cost", type=_max_cost, default=MAX_COST_USD, metavar="USD",
                         help=f"lower the cost limit of USD {MAX_COST_USD}")
    command.add_argument("--experiment", metavar="NAME", help="the experiment's name in Langfuse")
    command.set_defaults(handler=lambda args, scores: run_part(
        args.run, start=args.start, stop=args.stop, paid=args.paid, simulated=args.simulated, max_cost=args.max_cost, runs=runs,
        scores=scores, spending=spending, allow=args.allow, experiment=args.experiment, dataset=dataset,
        setup_name=args.setup, setups=setups, edit=args.edit))
    command = commands.add_parser("experiment", help="show an experiment's plan and what it would cost, or run "
                                  "it; costs money only with --paid", allow_abbrev=False)
    command.add_argument("name", help="an experiment's file name in evaluation/experiments, without .yaml")
    command.add_argument("--paid", action="store_true", help="run it, or go on with it, which costs money")
    command.set_defaults(handler=_experiment, dataset=dataset, experiments=experiments, setups=setups, cases=cases,
                         runs=runs, spending=spending, series=series)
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
    of_experiment = dict(experiments=experiments, series=series, cases=cases, runs=runs)
    command = commands.add_parser("score-experiment", help="score every run of an experiment again")
    command.add_argument("name", help="the experiment's name")
    command.set_defaults(handler=_score_experiment, **of_experiment)
    command = commands.add_parser("compare-experiment", help="compare an experiment's setups, case by case")
    command.add_argument("name", help="the experiment's name")
    command.add_argument("--also", action="append", default=[], metavar="SCORER",
                         help="also show this scorer, added after the start; may be given more than once")
    command.set_defaults(handler=_compare_experiment, **of_experiment)
    command = commands.add_parser("conclude-experiment", help="record your conclusion about one setup")
    command.add_argument("name", help="the experiment's name")
    command.add_argument("setup", help="a setup of the experiment, not the baseline")
    command.add_argument("verdict", choices=VERDICTS)
    command.add_argument("--reason", required=True, help="why")
    command.set_defaults(handler=_conclude_experiment, **of_experiment)
    command = commands.add_parser("list-experiments", help="every experiment, newest first")
    command.set_defaults(handler=_list_experiments, setups=setups, **of_experiment)
    command = commands.add_parser("brief-experiment", help="write the briefs of an experiment's runs, to be judged "
                                  "blind")
    command.add_argument("judge", help="the judge's module name in evaluation/judges")
    command.add_argument("name", help="the experiment's name")
    command.set_defaults(handler=_brief_experiment, briefs=briefs, **of_experiment)
    command = commands.add_parser("verdict-experiment", help="keep a judge's answers about all of an experiment's "
                                  "runs, once all are in")
    command.add_argument("judge", help="the judge's module name in evaluation/judges")
    command.add_argument("name", help="the experiment's name")
    command.add_argument("folder", type=Path, help="holds <brief's folder name>.json for each brief")
    command.add_argument("--model", required=True, help="the model that judged")
    command.set_defaults(handler=_verdict_experiment, **of_experiment)
    args = parser.parse_args(argv)
    try:
        return args.handler(args, scores)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
