"""Replay fixed PoB stats with the installed simulator and compare to the recorded control."""
from __future__ import annotations

import argparse
import csv
from dataclasses import replace
import json
from pathlib import Path

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.sim import SIM_VERSION, simulate_map_suite

DOCS = Path(__file__).resolve().parents[1] / "docs" / "research"
RUNS = 1000
SEED = 3700123


def replay(row, gd):
    pack = BuildStats(**row["pack"])
    boss = replace(pack, **row["boss_changes"])
    rare = replace(boss, effective_dps=row["rare_dps"])
    gem = gd.find_gem(row["skill"])
    result = simulate_map_suite(pack, gem, boss_stats=boss, rare_stats=rare, playstyle="hardcore",
                                profile="waystone_t15_juiced", seed=SEED, runs=RUNS)
    counts = dict(deathless=round(RUNS * result.deathless_rate), **result.first_failure_counts)
    if sum(counts.values()) != RUNS:
        raise ValueError(f"Unaccounted attempts for {row['export']}")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", choices=["before", "after"], help="Check all counts against a saved column group")
    parser.add_argument("--output", type=Path, help="Write the current version's attempt counts as CSV")
    args = parser.parse_args()
    inputs = json.loads((DOCS / "rare-inputs.json").read_text(encoding="utf-8"))
    gd = load_game_data(auto_extract=False)
    rows = []
    for row in inputs:
        counts = replay(row, gd)
        rows.append(dict(export=row["export"], skill=row["skill"], **counts))
    if args.output:
        with args.output.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    if args.check:
        with (DOCS / "rare-controls.csv").open(encoding="utf-8") as file:
            expected = {(r["export"], r["skill"]): r for r in csv.DictReader(file)}
        if len(expected) != len(rows):
            raise ValueError("Different number of controls")
        for r in rows:
            key = r["export"], r["skill"]
            saved = expected[key]
            for field, value in r.items():
                if field not in ("export", "skill") and int(saved[args.check + "_" + field]) != value:
                    raise ValueError(f"Unexpected {field} for {key} with {SIM_VERSION}: {value}")
    print(SIM_VERSION, len(rows), "controls,", sum(r["rare"] for r in rows), "rare first deaths,",
          sum(r["deathless"] for r in rows), "deathless")


if __name__ == "__main__":
    main()
