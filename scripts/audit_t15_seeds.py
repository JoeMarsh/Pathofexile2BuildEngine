"""Replay saved T15 inputs on five seeds without selecting builds on the results."""
import argparse
import csv
import json
from concurrent.futures import ProcessPoolExecutor
from dataclasses import fields
from functools import lru_cache
from pathlib import Path

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.sim import SIM_VERSION, simulate_map_suite

SEEDS = (3700123, 174793, 829121, 5192167, 9078113)
GAME = lru_cache(maxsize=1)(load_game_data)


def evaluate(task):
    path, label, style, seed = task
    gd = GAME(auto_extract=False)
    data = json.loads(path.read_text(encoding="utf-8"))
    inputs = data["map_inputs"]
    gem = data["entry"]["main_skill"]
    names = {f.name for f in fields(BuildStats)}

    def stats(role):
        return BuildStats(**{k: v for k, v in inputs[role].items() if k in names})

    report = simulate_map_suite(
        stats=stats("pack"), boss_stats=stats("boss"), rare_stats=stats("rare"),
        main_gem=gd.find_gem(gem), clear_gem=gd.find_gem(inputs["clear"]) if inputs["clear"] else None,
        combo_rotation_mult=inputs["rotation"], playstyle=style, runs=1000, seed=seed,
        profile="waystone_t15_juiced",
    )
    count = round(1000 * report.deathless_rate)
    if count + sum(report.first_failure_counts.values()) != 1000:
        raise ValueError(f"Unaccounted outcomes for {label}")
    return dict(build=label, skill=gem, version=SIM_VERSION, style=style, seed=seed,
                deathless=count, finished=round(1000 * report.completion_rate),
                **report.first_failure_counts, scenarios=report.all_hc_scenarios_passed,
                seconds=report.avg_clear_seconds, mana_starved=report.mana_starved_contacts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--subset", nargs="+")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--league-only", action="store_true")
    args = parser.parse_args()
    tasks = []
    for path in sorted(args.inputs.glob("*.json")):
        if args.subset and path.stem not in args.subset:
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if "map_inputs" not in data:
            continue
        style = data["entry"]["playstyle"]
        for mode in ([style] if args.league_only or style == "hardcore" else [style, "hardcore"]):
            tasks.extend((path, path.stem, mode, seed) for seed in SEEDS)
    if not tasks:
        parser.error("No saved T15 inputs found")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(evaluate, tasks))
    with args.output.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(SIM_VERSION, len(rows), "batches", sum(r["deathless"] for r in rows), "deathless")


if __name__ == "__main__":
    main()
