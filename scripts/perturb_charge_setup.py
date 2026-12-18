"""Exercise independent opener repair on a saved build. Never feed the removed parts into recovery."""
from __future__ import annotations

import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.charge_discovery import try_charge_setup
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def cases(original):
    spec = original["audit_spec"]
    setup = original["entry"]["charge_setup"]
    assert setup["weapon_set"] == 3
    for hands, action, budget in (
        ((1,), "keep", 1), ((2,), "keep", 1), ((1, 2), "keep", 2),
        ((), "remove", 0), ((1, 2), "remove", 2), ((1, 2), "disable", 2),
        ((1, 2), "keep", 1), ((1, 2), "one button", 2), ((1, 2), "occupied", 2),
        ((1, 2), "keep", 0),
    ):
        trial = deepcopy(spec)
        trial["items"] = [i for i in trial["items"] if i["slot"] not in
                          {f"Weapon {hand} Set 3" for hand in hands}]
        producer = next(g for g in trial["skills"] if g["gems"][0]["name"] == setup["skill"])
        if action == "remove":
            trial["skills"].remove(producer)
        elif action == "disable":
            producer["enabled"] = False
        elif action == "one button":
            trial["one_button"] = True
        elif action == "occupied":
            trial["items"].append({"slot": "Weapon 2 Set 3", "raw": "Rarity: NORMAL\nMesser"})
        yield hands, action, budget, trial


def measure(report):
    return dict(verified=report.valid, xml=report.xml_roundtrip_checked and report.xml_roundtrip_ok,
                violations=report.hard_violations, dps=report.witnessed_effective_dps if report.valid else None,
                charges=report.witnessed_config.get("overrideFrenzyCharges"), payment=report.charge_payment)


def exercise(worker, gd, original, economy, budget_only=False):
    entry = original["entry"]
    tier = BUDGET_TIERS[entry["budget_tier"]]
    gem = gd.find_gem(entry["main_skill"])
    for hands, action, budget, trial in cases(original):
        if budget_only and not (len(hands) == 2 and action == "keep" and budget < 2):
            continue
        remaining = budget * economy.price_of_unique(entry["charge_setup"]["item"])
        before = deepcopy(trial)
        check = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
        row = dict(removed_hands=hands, edit=action, remaining=remaining, before=measure(check))
        result = try_charge_setup(worker, gd, trial, gem, tier, economy, remaining)
        assert before == trial
        if result:
            recovered, report, setup = result
            assert setup["additional_divines"] <= remaining
            assert all(i in recovered["items"] for i in trial["items"])
            assert report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok
            assert not report.dropped_nodes and not report.dropped_slots and report.charge_payment
            row.update(after=measure(report), setup=setup)
        print(hands, action, remaining, check.valid, bool(result), flush=True)
        yield row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("economy", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--budget-only", action="store_true")
    args = parser.parse_args()
    out = args.output.resolve()
    original = json.loads(args.trial.read_bytes())
    economy = EconomySnapshot.from_dict(json.loads(args.economy.read_bytes()))
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        rows = list(exercise(worker, gd, original, economy, args.budget_only))
    out.write_text(json.dumps(dict(trial=args.trial.stem, cases=rows), indent=2) + "\n", encoding="utf-8")
