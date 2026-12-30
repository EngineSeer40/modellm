"""Write the call centre tables with surveys and unmatched calls, then the facts counted from those files.

The transfers are the three-table case's, byte for byte. The teams and calls are its too, except that the team's
key has another name in each file and that some calls have a blank or an unknown team.

Usage: python make_data.py [folder]    (default: the folder holding this script)
"""

import csv
import random
import sys
from collections import Counter
from pathlib import Path

import yaml

SEED = 20261231
EARLIER = Path(__file__).resolve().parent.parent / "call_centre_three_tables"
UNKNOWN = "Unknown team"
UNKNOWN_CODES = ["T07", "T08"]
BLANK_A_MONTH = 2
UNKNOWN_A_MONTH = 2
SURVEYED = 0.7
BLANK_SCORE = 0.18
SCORE_WEIGHTS = [8, 12, 20, 34, 26]  # for the scores 1 to 5
CHANNELS = ["Phone", "SMS", "Email"]


def write_csv(path: Path, header: list[str], rows: list) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def unmatch(rng: random.Random, calls: list[dict]) -> None:
    """In each month, give some calls a blank or an unknown team. Every team keeps at least two calls a month."""
    for month in sorted({c["call_date"][:7] for c in calls}):
        in_month = [c for c in calls if c["call_date"].startswith(month)]
        left = Counter(c["team_id"] for c in in_month)
        rng.shuffle(in_month)
        codes = [""] * BLANK_A_MONTH + [rng.choice(UNKNOWN_CODES) for _ in range(UNKNOWN_A_MONTH)]
        for call in in_month:
            if codes and left[call["team_id"]] > 2:
                left[call["team_id"]] -= 1
                call["team_id"] = codes.pop()


def write_data(folder: Path) -> None:
    rng = random.Random(SEED)
    (folder / "transfers.csv").write_bytes((EARLIER / "transfers.csv").read_bytes())
    teams = read_csv(EARLIER / "teams.csv")
    calls = read_csv(EARLIER / "calls.csv")
    known = {team["team_id"] for team in teams}
    unmatch(rng, calls)
    write_csv(folder / "teams.csv", ["team_code", "team_name", "site"], [list(team.values()) for team in teams])
    write_csv(folder / "calls.csv", ["call_id", "handled_by", "call_date", "call_reason"],
              [list(call.values()) for call in calls])

    # One call for each team and month, "Unknown team" included, is sure to have a score.
    lines = {}
    for call in calls:
        line = call["team_id"] if call["team_id"] in known else UNKNOWN
        lines.setdefault((line, call["call_date"][:7]), []).append(call["call_id"])
    sure = {rng.choice(ids) for ids in lines.values()}
    surveys = []
    for call in calls:
        if call["call_id"] in sure or rng.random() < SURVEYED:
            blank = call["call_id"] not in sure and rng.random() < BLANK_SCORE
            score = "" if blank else rng.choices([1, 2, 3, 4, 5], SCORE_WEIGHTS)[0]
            surveys.append((f"S{len(surveys) + 1:04d}", call["call_id"], score, rng.choice(CHANNELS)))
    write_csv(folder / "surveys.csv", ["survey_id", "call_ref", "score", "channel"], surveys)


def check_mistakes(right: dict, blank_as_zero: dict, known_only: dict) -> None:
    """Stop unless each invited mistake visibly changes the figures. Each holds a year's average by line."""
    for line, figure in right.items():
        if abs(blank_as_zero[line] - figure) < 0.1:
            raise SystemExit(f"{line}: counting blank scores as zero gives {blank_as_zero[line]:.2f}, "
                             f"too close to the right {figure:.2f}")
    if UNKNOWN not in right or UNKNOWN in known_only:
        raise SystemExit(f"Dropping calls with no known team does not lose the '{UNKNOWN}' line")


def average(rows: list[tuple[str, str]], key) -> dict:
    """The average score by key(line, month), from (line, month, score) rows."""
    scores = {}
    for line, month, score in rows:
        scores.setdefault(key(line, month), []).append(score)
    return {group: sum(values) / len(values) for group, values in scores.items()}


def write_facts(folder: Path) -> None:
    teams = read_csv(folder / "teams.csv")
    calls = read_csv(folder / "calls.csv")
    transfers = read_csv(folder / "transfers.csv")
    surveys = read_csv(folder / "surveys.csv")
    names = {team["team_code"]: team["team_name"] for team in teams}
    by_id = {call["call_id"]: call for call in calls}
    answers = [(names.get(by_id[s["call_ref"]]["handled_by"], UNKNOWN), by_id[s["call_ref"]]["call_date"][:7],
                s["score"]) for s in surveys]
    scored = [(line, month, int(score)) for line, month, score in answers if score]
    check_mistakes(
        average(scored, lambda line, _: line),
        average([(line, month, int(score or 0)) for line, month, score in answers], lambda line, _: line),
        average([row for row in scored if row[0] != UNKNOWN], lambda line, _: line),
    )
    figures = average(scored, lambda line, month: (line, month))
    months = sorted({month for _, month in figures})
    lines = [*names.values(), UNKNOWN]
    missing = [(line, month) for line in lines for month in months if (line, month) not in figures]
    if missing:
        raise SystemExit(f"No score for: {missing}")
    facts = {
        "rows": {"teams.csv": len(teams), "calls.csv": len(calls), "transfers.csv": len(transfers),
                 "surveys.csv": len(surveys)},
        "calls_with_blank_team": sum(not c["handled_by"] for c in calls),
        "calls_with_unknown_team": sum(bool(c["handled_by"]) and c["handled_by"] not in names for c in calls),
        "blank_scores": sum(not s["score"] for s in surveys),
        # To two decimals.
        "average_score_by_team_and_month": {
            line: {month: round(figures[line, month], 2) for month in months} for line in lines
        },
    }
    text = "# Written by make_data.py from the CSV files. Do not edit.\n" + yaml.safe_dump(facts, sort_keys=False)
    (folder / "facts.yaml").write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent
    write_data(target)
    write_facts(target)
