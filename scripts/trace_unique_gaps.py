"""Collect the engine's native unique batch screen on a frozen candidate, without retraining it."""
import argparse
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace as NS

from audit_discovery import load, reference
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import GearPlan
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.uniques import (optimize_unique_synergies, rank_candidate_uniques, unique_search_tier,
                                 _unique_quote)


class ScreenComplete(Exception):
    """Stop after native shortlist generation and before accepting any gear."""


def trace(worker, gd, prices, trial, refs, limit):
    entry, spec = trial["entry"], trial["audit_spec"]
    main = gd.find_gem(entry["main_skill"])
    tier = BUDGET_TIERS[entry["budget_tier"]]
    asc = NS(name=entry["ascendancy_name"])
    gear = GearPlan(spec["items"], entry["estimated_divines"], entry["weapon_family"], entry["defense_profile"],
                    entry["offense_profile"], equipped_uniques=entry["equipped_uniques"], dual_wield=entry["dual_wield"])
    info = {}

    def make_spec(*args, **kwargs):
        if "single" in info:
            raise ScreenComplete
        return dict(spec, includeExports=False, includeGroupWitness=False)

    supports = [gd.find_gem(name) for name in entry["supports"]]
    try:
        optimize_unique_synergies(worker, gd, prices, None, asc, main, supports, [], gear, spec["nodes"],
                                  spec["attributeChoices"], tier, NS(ok=True), None, make_spec,
                                  max_divines_override=limit, candidate_limit=10, screen_trace=info)
    except ScreenComplete:
        pass
    assert info.get("batch") and info.get("dual"), "No native weapon results"
    heuristic = rank_candidate_uniques(gd, prices, main, gear.weapon_type, gear.defense_profile,
                                       unique_search_tier(tier, limit), info["remaining"], limit=10000,
                                       offense_profile=gear.offense_profile, ascendancy_name=asc.name,
                                       dual_wield=gear.dual_wield, per_slot_limit=None)
    ranks = {c.name: i for i, c in enumerate(heuristic, 1)}
    details = {}
    for ref in refs:
        for slot, raw in reference(load(ref), main.name)["gear"].items():
            if (not raw.startswith("Rarity: UNIQUE") or "Jewel" in slot or "Swap" in slot or "Set 3" in slot):
                continue
            name, base = raw.splitlines()[1:3]
            if name in details:
                continue
            actual = gd.uniques_by_name.get(name, {}).get("base")
            batch = info["batch"].get(name, {})
            rank = None
            if "score" in batch:
                rank = 1 + sum(v["score"] > batch["score"] for v in info["batch"].values()
                               if "score" in v and v["slot"] == batch["slot"])
            details[name] = dict(reference_base=base, catalog_base=actual, exact_base=(base == actual),
                                 reference_quote=prices.unique_prices_divine.get(name + "|" + base,
                                                                                prices.unique_prices_divine.get(name)),
                                 catalog_price=_unique_quote(prices, name, actual) if actual else None,
                                 heuristic_rank=ranks.get(name), native=batch or None, native_slot_rank=rank,
                                 single=name in info["single"], dual=name in info["dual"])
    return dict(original_tier_cap=tier.max_divines,
                **{k: v for k, v in info.items() if k != "batch"}, native_items=len(info["batch"]), uniques=details)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("refs", type=Path)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", type=Path, nargs="+")
    parser.add_argument("--budget", type=float, default=800)
    args = parser.parse_args()
    gd = load_game_data(auto_extract=False)
    prices = EconomySnapshot.from_dict(load(args.quotes))
    refs = sorted(args.refs.resolve().glob("*.json"))
    trials = [p.resolve() for p in args.trials]
    out = args.output.resolve()
    evidence = {}
    with closing(PoBWorker()) as worker:
        for path in trials:
            result = trace(worker, gd, prices, load(path), refs, args.budget)
            print(path.stem, result["dual"], flush=True)
            evidence[path.stem] = result
            out.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
