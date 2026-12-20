"""Compare paired training campaigns. Missing or invalid outcomes cannot become winners."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import mean, median


def metrics(rows, seconds):
    rows = [r for r in rows if r["elapsed"] <= seconds]
    legal = [r for r in rows if r["verified"]]
    best = {}
    hosts = defaultdict(set)
    for r in legal:
        name = r["main_skill"]
        hosts[name].add(r["ascendancy_name"])
        if name not in best or best[name]["fitness"] < r["fitness"]:
            best[name] = r
    values = [r["fitness"] for r in best.values()]
    # Keep the strongest result for each archive key. Repeated polish of one
    # character should not occupy every leaderboard position.
    ranked = {}
    for row in sorted(legal, key=lambda r: r["fitness"], reverse=True):
        ranked.setdefault((row["main_skill"], row["ascendancy_name"]), row)
    top = list(ranked.values())[:5]
    successes = [r for r in legal if r["pinnacle_kill_rate"] > 0]
    return dict(completed=len(rows), valid=len(legal), invalid=len(rows) - len(legal),
                first_boss_kill_seconds=round(successes[0]["elapsed"], 1) if successes else None,
                any_boss_kill=len(successes), boss_kill_families=len({r["main_skill"] for r in successes}),
                distinct_skills=len(hosts), two_hosts=sum(len(h) >= 2 for h in hosts.values()),
                skills_at_fitness={str(floor): sum(v >= floor for v in values)
                                   for floor in (20, 30, 40, 50, 60, 70)},
                skills_at_75pct_kills_by_survival={
                    str(floor): len({r["main_skill"] for r in legal
                                     if r["pinnacle_kill_rate"] >= .75 and r["map_survival_rate"] >= floor})
                    for floor in (.5, .8, .9)},
                mean_best=round(mean(values), 2) if values else None,
                median_best=round(median(values), 2) if values else None,
                peak=max(values, default=None),
                top_five_mean=round(mean(r["fitness"] for r in top), 2) if len(top) == 5 else None,
                leaders=[{k: r.get(k) for k in ("episode", "elapsed", "main_skill", "ascendancy_name",
                                                "combo_partner", "fitness", "effective_dps", "total_ehp",
                                                "pinnacle_kill_rate", "map_survival_rate", "maps_per_hour")}
                         for r in top],
                maps_per_hour=round(mean(r["maps_per_hour"] for r in legal), 2) if legal else None,
                survival=round(mean(r["map_survival_rate"] for r in legal), 3) if legal else None,
                winners={name: {k: row[k] for k in ("fitness", "ascendancy_name", "combo_partner",
                                                      "pinnacle_kill_rate", "map_survival_rate")}
                         for name, row in sorted(best.items())})


def compare(root, seconds=None, *, partial=False):
    runs = defaultdict(dict)
    match = None
    for path in sorted(root.glob("*/manifest.json")):
        m = json.loads(path.read_bytes())
        params = {k: m[k] for k in ("preview", "files", "hash_seed", "cohort",
                                    "episodes", "iterations", "seconds", "workers")}
        params["ascendancy"] = m.get("ascendancy")
        if match is not None and params != match:
            raise ValueError(f"Unmatched inputs at {path}")
        match = params
        dest = path.parent
        file = dest / "trials.jsonl"
        records = [json.loads(line) for line in file.read_bytes().splitlines()] if file.exists() else []
        end = dest / "completed.json"
        done = json.loads(end.read_bytes()) if end.exists() else {}
        if not done and not partial:
            raise ValueError(f"Incomplete run at {path}")
        limit = done.get("elapsed_seconds", records[-1]["elapsed"] if records else 0)
        if m["seconds"]:
            limit = min(limit, m["seconds"])
        if m["policy"] in runs[m["seed"]]:
            raise ValueError("Duplicate policy and seed")
        runs[m["seed"]][m["policy"]] = (records, limit, done)
    if not runs:
        raise ValueError("No runs")
    policies = set().union(*(set(r) for r in runs.values()))
    output = {}
    for seed, group in runs.items():
        if set(group) != policies or "current" not in group:
            raise ValueError(f"Unpaired policies for seed {seed}")
        horizon = min(t for _, t, _ in group.values())
        if seconds is not None:
            if seconds <= 0 or seconds > horizon:
                raise ValueError(f"Invalid common horizon. Maximum for {seed} is {horizon}")
            horizon = seconds
        results = {}
        for policy, (records, t, done) in group.items():
            equal = metrics(records, horizon)
            equal["elapsed"] = t
            equal["total_records"] = len(records)
            equal["worker_failures"] = done.get("episodes_run", len(records)) - len(records)
            equal["finished"] = bool(done)
            equal["whole_run"] = metrics(records, t)
            results[policy] = equal
        control = results["current"]["winners"]
        for r in results.values():
            shared = sorted(set(r["winners"]).intersection(control))
            r["paired_fitness_deltas"] = {k: round(r["winners"][k]["fitness"] - control[k]["fitness"], 2)
                                          for k in shared}
            deltas = list(r["paired_fitness_deltas"].values())
            r["paired_median_delta"] = median(deltas) if deltas else None
            r["paired_wins"] = sum(delta > 0 for delta in deltas)
        output[seed] = dict(matched_seconds=round(horizon, 2), policies=results)
    return dict(settings=match, seeds=output)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--seconds", type=float)
    p.add_argument("--partial", action="store_true")
    p.add_argument("--output", type=Path)
    args = p.parse_args()
    report = compare(args.root, args.seconds, partial=args.partial)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2), encoding="utf8")
    print("seed seconds policy completed valid skills two_hosts boss_families median_best peak common_skills")
    for seed, data in report["seeds"].items():
        for policy, r in data["policies"].items():
            print(seed, data["matched_seconds"], policy, r["completed"], r["valid"], r["distinct_skills"],
                  r["two_hosts"], r["boss_kill_families"], r["median_best"], r["peak"], len(r["paired_fitness_deltas"]))


if __name__ == "__main__":
    main()
