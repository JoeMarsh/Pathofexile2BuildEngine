"""Run one blind family search or diagnose its saved trials. No target character is loaded."""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import closing
from dataclasses import asdict
import json
import math
from pathlib import Path
from unittest.mock import patch

from poe2_engine import trainer
from poe2_engine.charge_discovery import discover_charge_setup
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.optimizer import enumerate_archetypes
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


class _Planned(Exception):
    """Stop the cheap planning pass before any support or tree search."""


def planned_layout(gd, task, *, include_scaling=False):
    synthesize = trainer.synthesize_gear_plan

    def stop_after_gear(*args, **kwargs):
        gear = synthesize(*args, **kwargs)
        layout = (gear.weapon_type, gear.dual_wield, gear.giants_blood_shield, gear.empty_offhand)
        raise _Planned(*layout, *([gear.offense_profile] if include_scaling else []))

    with patch.object(trainer, "synthesize_gear_plan", stop_after_gear):
        try:
            trainer._run_loadout(None, gd, task)
        except _Planned as plan:
            return plan.args
    raise RuntimeError("Trainer did not reach gear synthesis")


def load_ceilings(path, seed, count, fallback):
    """Only numeric ceilings cross the blind boundary. No reference identifiers or gear."""
    if path is None:
        return {i: fallback for i in range(seed, seed + count)}
    values = json.loads(path.read_bytes())
    if not isinstance(values, list) or len(values) != count or any(
        type(n) not in (int, float) or not math.isfinite(n) or n <= 0 for n in values
    ):
        raise ValueError("Provide one finite positive budget per declared seed in order")
    return dict(enumerate(values, seed))


def blind_task(asc, skill, cid, seed, mode, economy, ceiling, *, control=False):
    return dict(cache_dir=str(CACHE_DIR), ep_idx=1, arm_key=f"{asc}::{skill}", class_id=cid,
                ascendancy_name=asc, main_skill=skill, budget_name="endgame", mode="explore",
                tree_iterations=12, playstyle=mode, audit_map_runs=6, economy=economy.to_dict(),
                seed=seed, max_divines_override=ceiling, discovery_trace=True,
                dependency_search=not control, explore_layouts=True)


def search(args, gd, economy):
    """Sample each distinct layout in seed order, independent of validation results."""
    asc, skill = args.ascendancy, args.skill
    cid = next(c.id for c, a, g in enumerate_archetypes(gd) if (a.name, g.name) == (asc, skill))
    layouts = defaultdict(list)
    tasks = {}
    ceilings = load_ceilings(getattr(args, "ceilings", None), args.seed, args.starts, args.budget)
    for seed in range(args.seed, args.seed + args.starts):
        task = blind_task(asc, skill, cid, seed, args.mode, economy, ceilings[seed], control=args.control)
        layouts[str(planned_layout(gd, task, include_scaling=args.scaling))].append(seed)
        tasks[seed] = task
    out = args.output
    out.mkdir(parents=True, exist_ok=False)
    selected = [s for group in layouts.values() for s in group[:args.per_layout]]
    (out / "plans.json").write_text(json.dumps(dict(layouts=layouts, selected=selected,
        tasks={s: tasks[s] for s in selected}), indent=2), encoding="utf-8")
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(trainer._parallel_episode_entrypoint, tasks[s]): s for s in selected}
        for future in as_completed(futures):
            seed = futures[future]
            trial = future.result()
            (out / f"{seed}.json").write_text(json.dumps(trial, indent=2), encoding="utf-8")
            print(seed, trial.get("error") or trial["entry"]["verification_violations"], flush=True)


def diagnose(args, gd, economy):
    """Verify the original separately from proposals. No proposal changes its score."""
    out = args.output.resolve()
    ceilings = load_ceilings(getattr(args, "ceilings", None), args.seed, args.starts, args.budget)
    rows = []
    with closing(PoBWorker()) as worker:
        for path in sorted(out.glob("[0-9]*.json")):
            result = json.loads(path.read_bytes())
            if not result.get("ok"):
                rows.append(dict(seed=path.stem, error=result.get("error")))
                continue
            entry, spec = result["entry"], result["audit_spec"]
            if (entry["ascendancy_name"], entry["main_skill"], entry["playstyle"]) != (
                    args.ascendancy, args.skill, args.mode):
                raise ValueError(f"Trial identity mismatch in {path}")
            gem = gd.find_gem(entry["main_skill"])
            tier = BUDGET_TIERS[entry["budget_tier"]]
            cap = ceilings[int(path.stem)] if getattr(args, "ceilings", None) else args.budget
            remaining = (cap if cap is not None else tier.max_divines) - entry["estimated_divines"]
            options = list(discover_charge_setup(worker, gd, spec, gem, economy, remaining))
            report = verify_build_spec(worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
            rows.append(dict(seed=path.stem, valid=report.valid,
                             xml=report.xml_roundtrip_checked and report.xml_roundtrip_ok,
                             reasons=report.hard_violations, proposals=[asdict(x) for x in options]))
            print(rows[-1], flush=True)
    if not rows:
        raise ValueError("No trials found")
    (out / "diagnosis.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ascendancy")
    parser.add_argument("skill")
    parser.add_argument("quotes", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--scaling", action="store_true", help="Also stratify by generated damage profile")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--control", action="store_true", help="Record screens with dependency search off")
    parser.add_argument("--mode", choices=("softcore", "hardcore"), default="softcore")
    pricing = parser.add_mutually_exclusive_group()
    pricing.add_argument("--budget", type=float)
    pricing.add_argument("--ceilings", type=Path, help="JSON array with one numeric cap per seed")
    parser.add_argument("--starts", type=int, default=24)
    parser.add_argument("--seed", type=int, default=125)
    parser.add_argument("--per-layout", type=int, default=2)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if min(args.starts, args.per_layout, args.workers) <= 0 or args.seed < 0:
        parser.error("Use positive sample sizes and a nonnegative seed")
    econ = EconomySnapshot.from_dict(json.loads(args.quotes.read_bytes()))
    (diagnose if args.diagnose else search)(args, load_game_data(auto_extract=False), econ)
