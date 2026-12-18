"""Repeat the previous 25 winners with identical gear, damage, defenses and seeds."""
import argparse
import csv
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from audit_conquerors import CACHE_DIR, ROOT, read_json
from audit_t15 import write_rows
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.sim import simulate_map_suite
from poe2_engine.trainer import _get_worker_game_data


def replay(path):
    old = read_json(path)
    e, inputs = old["entry"], old["map_inputs"]
    gd = _get_worker_game_data(str(CACHE_DIR))
    assert old["validation_seed"] == 3700123
    args = dict(
        stats=BuildStats(**inputs["pack"]), boss_stats=BuildStats(**inputs["boss"]),
        rare_stats=BuildStats(**inputs["rare"]), main_gem=gd.find_gem(e["main_skill"]),
        clear_gem=gd.find_gem(inputs["clear"]) if inputs["clear"] else None,
        combo_rotation_mult=inputs["rotation"], runs=1000, seed=old["validation_seed"],
    )
    league = simulate_map_suite(**args, playstyle=e["playstyle"])
    hc = league if e["playstyle"] == "hardcore" else simulate_map_suite(**args, playstyle="hardcore")
    return dict(build=path.stem, pair=e["archetype_key"],
                prior=round(old["validation"]["deathless_rate"] * 1000),
                fixed=round(league.deathless_rate * 1000),
                prior_hc=round(old["common_hc"]["deathless_rate"] * 1000),
                fixed_hc=round(hc.deathless_rate * 1000),
                prior_hc_rare=old["common_hc"]["first_failure_counts"]["rare"],
                **hc.first_failure_counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, default=ROOT / "build/hc-validated")
    parser.add_argument("--out", type=Path, default=ROOT / "build/calibrated/locked.csv")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    with (args.previous / "comparison.csv").open(encoding="utf-8") as file:
        paths = [args.previous / f"{r['league']}-{r['rank']}.json" for r in csv.DictReader(file)]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        write_rows(args.out, list(pool.map(replay, paths)))
