"""Write the call centre tables with transfers, then the facts counted from those files.

The teams and calls are the two-table case's, byte for byte.

Usage: python make_data.py [folder]    (default: the folder holding this script)
"""

import csv
import random
import sys
from collections import Counter
from pathlib import Path

import yaml

SEED = 20261231
EARLIER = Path(__file__).resolve().parent.parent / "call_centre_two_tables"
# The share of calls that are transferred at all, and how often a transferred call has 1, 2 or 3 transfers.
TRANSFERRED = 0.33
TRANSFER_WEIGHTS = [60, 28, 12]


def write_csv(path: Path, header: list[str], rows: list) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def write_data(folder: Path) -> None:
    rng = random.Random(SEED)
    for filename in ("teams.csv", "calls.csv"):
        (folder / filename).write_bytes((EARLIER / filename).read_bytes())
    transfers = []
    for call in read_csv(folder / "calls.csv"):
        if rng.random() < TRANSFERRED:
            for number in range(1, rng.choices([1, 2, 3], TRANSFER_WEIGHTS)[0] + 1):
                transfers.append((f"X{len(transfers) + 1:04d}", call["call_id"], number, rng.randint(5, 600)))
    write_csv(folder / "transfers.csv", ["transfer_id", "call_id", "transfer_number", "wait_seconds"], transfers)


def check_mistakes(calls: Counter, transfers: Counter, joined: Counter, transferred: Counter) -> None:
    """Stop unless each invited mistake visibly changes every team's figure for the year. Each count is by team."""
    for team in calls:
        right = 100 * transfers[team] / calls[team]
        wrong = {
            "joining first, so a call counts once for each transfer": 100 * transfers[team] / joined[team],
            "leaving out calls with no transfer": 100 * transfers[team] / transferred[team],
        }
        for mistake, figure in wrong.items():
            if abs(figure - right) < 1:
                raise SystemExit(f"{team}: {mistake} gives {figure:.2f}, too close to the right {right:.2f}")


def write_facts(folder: Path) -> None:
    teams = read_csv(folder / "teams.csv")
    calls = read_csv(folder / "calls.csv")
    transfers = read_csv(folder / "transfers.csv")
    names = {team["team_id"]: team["team_name"] for team in teams}
    per_call = Counter(t["call_id"] for t in transfers)
    handled, moved = Counter(), Counter()  # calls and transfers, by team and month
    year_calls, year_transfers, year_joined, year_transferred = Counter(), Counter(), Counter(), Counter()
    for call in calls:
        team, month, n = names[call["team_id"]], call["call_date"][:7], per_call[call["call_id"]]
        handled[team, month] += 1
        moved[team, month] += n
        year_calls[team] += 1
        year_transfers[team] += n
        year_joined[team] += max(n, 1)
        year_transferred[team] += n > 0
    check_mistakes(year_calls, year_transfers, year_joined, year_transferred)
    months = sorted({month for _, month in handled})
    facts = {
        "rows": {"teams.csv": len(teams), "calls.csv": len(calls), "transfers.csv": len(transfers)},
        "calls_with_no_transfer": sum(per_call[c["call_id"]] == 0 for c in calls),
        "calls_with_several_transfers": sum(per_call[c["call_id"]] > 1 for c in calls),
        # To two decimals.
        "transfers_per_100_calls_by_team_and_month": {
            name: {month: round(100 * moved[name, month] / handled[name, month], 2) for month in months}
            for name in names.values()
        },
    }
    text = "# Written by make_data.py from the CSV files. Do not edit.\n" + yaml.safe_dump(facts, sort_keys=False)
    (folder / "facts.yaml").write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent
    write_data(target)
    write_facts(target)
