"""Cross the two frozen sets of main supports after search, holding common links fixed."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from itertools import combinations
from pathlib import Path

from audit_discovery import load
from discovery_benchmark import dump, table
from discovery_diagnostics import initialise, execute, digest
from discovery_gate import require, state


def crosses(original, target):
    if len(set(original)) != len(original) or len(set(target)) != len(target) or len(original) != len(target):
        raise ValueError("Need equal-length groups without duplicate supports")
    lost = [g for g in original if g not in target]
    gained = [g for g in target if g not in original]
    for count in range(len(lost) + 1):
        for removed in combinations(lost, count):
            for added in combinations(gained, count):
                new = iter(added)
                group = [next(new) if g in removed else g for g in original]
                if count == len(lost) and lost:
                    group = target[:]
                yield removed, added, group


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("prices", type=Path)
    parser.add_argument("seed")
    parser.add_argument("player")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    folder = args.folder.resolve()
    require(load(folder/"environment.json") == state(args.prices), "Changed experiment")
    plan = load(folder/"inventory-plan.json")
    path = folder / "accepted" / (args.seed + ".json")
    trial = load(path)
    require(digest(trial) == plan["inputs"][args.seed], "Changed seed")
    pair, = (p for p in plan["pairs"] if (p["seed"], p["player"]) == (args.seed, args.player))
    key, = (g["key"] for g in pair["goals"] if g["category"] == "main_links")
    source = plan["tasks"][key]["goal"]
    require(key == digest([args.seed, source])[:24], "Changed goal")
    jobs = {}
    choices = {}
    for removed, added, group in crosses(trial["entry"]["supports"], source["links"]):
        goal = dict(source, links=group)
        k = digest([args.seed, goal])[:24]
        choices[k] = (removed, added)
        jobs[k] = dict(seed=args.seed, goal=goal)
    output = folder / ("links-" + key)
    output.mkdir(exist_ok=False)
    dump(output/"tasks.json", jobs)
    results, rows = {}, []
    with ProcessPoolExecutor(max_workers=args.workers, initializer=initialise, initargs=([path], False)) as pool:
        for k, result in pool.map(execute, jobs.items()):
            results[k] = result
            removed, added = choices[k]
            rows.append(dict(key=k, swaps=len(removed), removed=" | ".join(removed), added=" | ".join(added),
                             status=result["status"], reason=" | ".join(result["errors"]),
                             warnings=" | ".join(result.get("warnings", [])), dps=result.get("dps"),
                             delta_dps=result.get("dps_delta"), delta_ehp=result.get("ehp_delta")))
            if len(rows) % 10 == 0:
                print(len(rows), "of", len(jobs), flush=True)
                dump(output/"results.json", results)
    dump(output/"results.json", results)
    table(output/"changes.csv", rows)
    require(all(r["status"] in ("verified", "blocked") for r in rows), "Probe error")
    require(rows[0]["delta_dps"] == rows[0]["delta_ehp"] == 0, "Control drift")
    require(load(folder/"environment.json") == state(args.prices), "Inputs changed during ablation")


if __name__ == "__main__":
    main()
