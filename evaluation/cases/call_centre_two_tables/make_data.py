"""Write the call centre tables, then the facts counted from those files.

Usage: python make_data.py [folder]    (default: the folder holding this script)
"""

import calendar
import csv
import random
import sys
from collections import Counter
from pathlib import Path

import yaml

SEED = 20251228
# team_id, team_name, site, usual calls in each month from January to December
TEAMS = [
    # fairly steady
    ("T01", "Harbour", "Hobart", [9, 11, 7, 10, 14, 9, 6, 11, 8, 12, 9, 8]),
    # shrinking
    ("T02", "Maple", "Hobart", [9, 8, 7, 7, 6, 5, 5, 4, 4, 3, 3, 3]),
    # summer peak (southern hemisphere)
    ("T03", "Summit", "Geelong", [21, 19, 16, 13, 11, 9, 8, 9, 11, 14, 17, 20]),
    # one busy month
    ("T04", "Willow", "Geelong", [3, 4, 3, 4, 3, 4, 3, 11, 4, 3, 4, 3]),
    # growing
    ("T05", "Granite", "Newcastle", [6, 7, 8, 9, 10, 12, 13, 14, 15, 16, 17, 18]),
    # winter peak
    ("T06", "Orchard", "Newcastle", [4, 4, 5, 7, 9, 11, 12, 10, 8, 6, 5, 4]),
]
REASONS = ["Billing question", "Technical fault", "Account change", "New service", "Complaint"]
REASON_WEIGHTS = [30, 28, 20, 14, 8]


def write_csv(path: Path, header: list[str], rows: list) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def monthly_counts(rng: random.Random, usual: list[int]) -> list[int]:
    """Usual counts give or take one: at least 2, and never the same two months running."""
    counts = []
    for level in usual:
        count = 0
        while count < 2 or counts[-1:] == [count]:
            count = level + rng.choices([-1, 0, 1])[0]
        counts.append(count)
    return counts


def write_data(folder: Path) -> None:
    rng = random.Random(SEED)
    calls = []
    for team_id, _, _, usual in TEAMS:
        for month, count in enumerate(monthly_counts(rng, usual), 1):
            days = range(1, calendar.monthrange(2025, month)[1] + 1)
            for _ in range(count):
                day = rng.choices(days)[0]
                reason = rng.choices(REASONS, REASON_WEIGHTS)[0]
                calls.append((f"2025-{month:02d}-{day:02d}", rng.random(), team_id, reason))
    calls.sort()
    write_csv(folder / "teams.csv", ["team_id", "team_name", "site"], [team[:3] for team in TEAMS])
    write_csv(folder / "calls.csv", ["call_id", "team_id", "call_date", "call_reason"],
              [(f"C{number:04d}", team_id, date, reason)
               for number, (date, _, team_id, reason) in enumerate(calls, 1)])


def write_facts(folder: Path) -> None:
    teams = read_csv(folder / "teams.csv")
    calls = read_csv(folder / "calls.csv")
    names = {team["team_id"]: team["team_name"] for team in teams}
    counts = Counter((names[c["team_id"]], c["call_date"][:7]) for c in calls if c["team_id"] in names)
    months = sorted({month for _, month in counts})
    facts = {
        "rows": {"teams.csv": len(teams), "calls.csv": len(calls)},
        "unmatched_calls": sum(c["team_id"] not in names for c in calls),
        "calls_by_team_and_month": {
            name: {month: counts[name, month] for month in months} for name in names.values()
        },
    }
    text = "# Written by make_data.py from the CSV files. Do not edit.\n" + yaml.safe_dump(facts, sort_keys=False)
    (folder / "facts.yaml").write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent
    write_data(target)
    write_facts(target)
