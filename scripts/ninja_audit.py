"""Blind, unlimited currency research only. Never train a website archive or publish."""
import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
from dataclasses import dataclass
import math
import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from audit_discovery import reference
from discovery_benchmark import dump, table
from discovery_campaign import compare, verify
from discovery_evidence import environment, fingerprint, load
from discovery_gate import require
from discovery_search import blind_task, planned_layout
from poe2_engine import trainer
from poe2_engine.config import PROJECT_ROOT
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.optimizer import enumerate_archetypes


ROSTER = PROJECT_ROOT / "docs/research/ninja-top20.csv"
RUNS = PROJECT_ROOT / "build/ninja-audit"
UNLIMITED = "unlimited"
STARTS = 20


@dataclass(frozen=True)
class Family:
    key: str
    ascendancy: str
    skill: str
    playstyle: str


def roster(path=ROSTER):
    families = {}
    styles = {"SC": "softcore", "HC": "hardcore"}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            if not row["rank"]:
                continue
            league = row["league"]
            key = f"{league}{int(row['rank']):02d}"
            require(key not in families, f"Duplicate roster rank {key}")
            families[key] = Family(key, row["ascendancy"], row["main_skill"], styles[league])
    expected = {f"{league}{i:02d}" for league, n in (("SC", 20), ("HC", 5)) for i in range(1, n+1)}
    require(set(families) == expected, "Expected ranks SC01..20 and HC01..05")
    require(len({(f.playstyle, f.ascendancy, f.skill) for f in families.values()}) == len(expected),
            "Repeated family within league")
    return families


def economy():
    # Keep the engine's positive accounting units for inventory logic. No live market or offers.
    return EconomySnapshot(league="audit", fetched_at=0.0, source="ninja-audit-unlimited")


def runtime(task):
    require(task["max_divines_override"] == UNLIMITED, "Expected an unlimited audit task")
    return dict(task, max_divines_override=math.inf)


def serializable(value, key=None):
    """JSON has no Infinity. Only currency ceilings may use the internal sentinel."""
    if isinstance(value, dict):
        return {k: serializable(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [serializable(v, key) for v in value]
    if value == math.inf and key in {"budget_cap", "per_item_cap", "remaining", "cap", "limit", "available"}:
        return UNLIMITED
    return value


def plan_for(gd, family, seed, count):
    cid = next(c.id for c, a, g in enumerate_archetypes(gd)
               if (a.name, g.name) == (family.ascendancy, family.skill))
    seeds = list(range(seed, seed + count))
    tasks, layouts = {}, defaultdict(list)
    for i in seeds:
        task = blind_task(family.ascendancy, family.skill, cid, i, family.playstyle, economy(), UNLIMITED)
        layouts[str(planned_layout(gd, runtime(task), include_scaling=True))].append(i)
        tasks[str(i)] = task
    return dict(family=family.key, currency=UNLIMITED, selected=seeds, tasks=tasks, layouts=dict(layouts))


def state():
    return dict(environment(), scripts=fingerprint((PROJECT_ROOT / "scripts").glob("*.py"), PROJECT_ROOT))


def seal(folder, plan):
    raw = folder / "blind"
    expected = {"plans.json", *(f"{i}.json" for i in plan["selected"])}
    require({p.name for p in raw.glob("*.json")} == expected, "Incomplete or stale blind trial set")
    require(load(raw / "plans.json") == plan, "Changed blind task or layout")
    require(load(folder / "environment.json") == state(), "Engine, scripts, Preview or cache changed")
    return dict(count=len(plan["selected"]), sha256=fingerprint(
        [folder / "environment.json", *raw.glob("*.json")], folder))


def generate(folder, family, seed, count, workers):
    raw = folder / "blind"
    folder.mkdir(parents=True, exist_ok=False)
    raw.mkdir()
    dump(folder / "environment.json", state())
    plan = plan_for(load_game_data(auto_extract=False), family, seed, count)
    dump(raw / "plans.json", plan)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(trainer._parallel_episode_entrypoint, runtime(task)): name
                for name, task in plan["tasks"].items()}
        for job in as_completed(jobs):
            name = jobs[job]
            trial = job.result()
            dump(raw / f"{name}.json", serializable(trial))
            print(name, trial.get("error") or trial["entry"]["verification_violations"], flush=True)
    dump(folder / "frozen.json", seal(folder, plan))
    print("Frozen", folder, flush=True)


def check_references(refs, family):
    """Only called after the full seed window is frozen and verified."""
    players, codes = set(), set()
    league = "conquerorsofwraeclast" + ("hc" if family.playstyle == "hardcore" else "")
    for path in sorted(refs.glob("*.json")):
        data = load(path)
        url = urlsplit(data["url"])
        parts = unquote(url.path).strip("/").split("/")
        require(url.hostname == "poe.ninja" and len(parts) == 6 and
                parts[:4] == ["poe2", "builds", league, "character"] and all(parts[4:]),
                f"Wrong league or character URL in {path.name}")
        require(reference(data, family.skill)["asc"] == family.ascendancy,
                f"Wrong ascendancy in {path.name}")
        player = tuple(parts[4:])
        code = data["code"].strip()
        require(player not in players and code not in codes, f"Duplicate reference {path.name}")
        players.add(player)
        codes.add(code)
    require(players, "No references")
    return fingerprint(refs.glob("*.json"), refs)


def performance(folder, plan, family):
    outcomes = load(folder / "outcomes.json")
    rows = []
    for seed in plan["selected"]:
        trial = load(folder / "blind" / f"{seed}.json")
        entry = trial.get("entry") or {}
        if trial.get("ok"):
            require((entry["ascendancy_name"], entry["main_skill"], entry["playstyle"]) ==
                    (family.ascendancy, family.skill, family.playstyle), "Trial identity mismatch")
        rows.append(dict(seed=seed, issues=" | ".join(outcomes[str(seed)]),
                         **{k: entry.get(k) for k in ("fitness", "effective_dps", "total_ehp",
                            "map_survival_rate", "pinnacle_deathless_rate", "hc_stress_passed")}))
    table(folder / "performance.csv", rows)
    valid = [r for r in rows if not r["issues"]]
    return max(valid, key=lambda r: r["fitness"])["seed"]


def review(folder, family, seed, refs, workers):
    frozen = load(folder / "frozen.json")
    plan = plan_for(load_game_data(auto_extract=False), family, seed, frozen["count"])
    require(seal(folder, plan) == frozen, "Changed blind trials")
    passed = verify(folder, plan, economy(), None, unlimited=True)
    preferred = performance(folder, plan, family)
    cohort = check_references(refs, family)
    result = compare(folder, refs, family.skill, plan, passed, workers)
    require(fingerprint(refs.glob("*.json"), refs) == cohort, "References changed during review")
    require(seal(folder, plan) == frozen, "Inputs changed during review")
    result.update(family=family.key, playstyle=family.playstyle, currency=UNLIMITED,
                  candidate_player_pairs=len(passed) * result["sources"],
                  differences=result.pop("comparisons"),
                  preferred_seed=preferred, mechanics_review="required")
    dump(folder / "summary.json", result)
    print(result, flush=True)


def main():
    families = roster()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    for action in ("generate", "review"):
        command = commands.add_parser(action)
        command.add_argument("family", choices=families)
        command.add_argument("--seed", type=int, required=True)
        if action == "generate":
            command.add_argument("--count", type=int, default=STARTS)
            command.add_argument("--workers", type=int, default=2)
        else:
            command.add_argument("--references", type=Path, required=True)
            command.add_argument("--probe-workers", type=int, default=1)
    args = parser.parse_args()
    if args.action == "list":
        for f in families.values():
            print(f.key, f.playstyle, f.ascendancy, "/", f.skill)
        return
    require(__debug__ and os.environ.get("PYTHONHASHSEED") == "0",
            "Enable assertions and set PYTHONHASHSEED=0 before starting Python")
    family = families[args.family]
    folder = RUNS / family.key / str(args.seed)
    require(args.seed >= 0, "Invalid seed")
    if args.action == "generate":
        require(min(args.count, args.workers) > 0, "Invalid count or workers")
        generate(folder, family, args.seed, args.count, args.workers)
    else:
        require(args.probe_workers > 0, "Invalid probe worker count")
        review(folder, family, args.seed, args.references.resolve(), args.probe_workers)


if __name__ == "__main__":
    main()
