"""Post-search public gear substitutions on a fixed engine candidate. No optimisation hints."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from audit_discovery import load, reference
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import cap_charms_to_belt
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.uniques import format_unique_for_pob
from poe2_engine.verifier import verify_build_spec


def variants(gd, main, refs, spec):
    yield "baseline", {}
    seen = set()
    for ref in refs:
        gear = reference(load(ref), main.name)["gear"]
        primary = {k: v for k, v in gear.items()
                   if k in ("Weapon 1", "Weapon 2", "Helmet", "Belt") and v.startswith("Rarity: UNIQUE")}
        for key, raw in primary.items():
            name = raw.splitlines()[1]
            if (name, key) not in seen:
                yield ref.stem + " " + key, {key: raw}
                if key == "Belt":
                    yield ref.stem + " catalog belt", {key: format_unique_for_pob(
                        gd.uniques_by_name[name]["raw"], slot=key, tier_name="endgame",
                        main_gem_name=main.name, offense_profile=spec["offenseProfile"])}
                seen.add((name, key))
        if "Weapon 1" in primary and "Weapon 2" in primary:
            weapons = {k: v for k, v in primary.items() if k.startswith("Weapon ")}
            yield ref.stem + " paired weapons", weapons
            slots = {i["slot"]: i["raw"] for i in spec["items"]}
            yield ref.stem + " catalog pair", {
                k: format_unique_for_pob(gd.uniques_by_name[raw.splitlines()[1]]["raw"],
                                         replaced_rare_raw=slots[k], slot=k, tier_name="endgame",
                                         main_gem_name=main.name, offense_profile=spec["offenseProfile"])
                for k, raw in weapons.items()}
            if len(primary) > 2:
                yield ref.stem + " whole unique core", primary


def rows(worker, gd, path, refs, prices):
    result = load(path)
    spec = result["audit_spec"]
    entry = result["entry"]
    main = gd.find_gem(entry["main_skill"])
    tier = BUDGET_TIERS[entry["budget_tier"]]
    for desc, replacements in variants(gd, main, refs, spec):
        trial = deepcopy(spec)
        trial["config"] = {key: val for key, val in trial["config"].items()
                           if key in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
        names = {}
        quotes = {}
        for item in trial["items"]:
            slot = item["slot"]
            if slot in replacements:
                item["raw"] = replacements[slot]
                name, base = item["raw"].splitlines()[1:3]
                names[slot] = name
                quotes[slot] = prices.get(name + "|" + base, prices.get(name))
        assert names.keys() == replacements.keys()
        trial["items"] = cap_charms_to_belt(trial["items"])
        report = verify_build_spec(worker, gd, trial, main, tier=tier, inspect_roundtrip_xml=True)
        ok = bool(report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok
                  and not report.dropped_nodes and not report.dropped_slots and report.charge_payment)
        row = dict(seed=path.stem, case=desc, slots=names, quotes=quotes, valid=ok,
                   reasons=report.hard_violations, warnings=report.warnings,
                   raw_dps=round(report.raw_pob_dps), paid_dps=round(report.witnessed_effective_dps) if ok else None,
                   ehp=round(report.total_ehp) if ok else None, payment=report.charge_payment,
                   xml=report.xml_roundtrip_checked and report.xml_roundtrip_ok,
                   charms_removed=len(spec["items"]) - len(trial["items"]))
        print(path.stem, desc, row["paid_dps"], row["ehp"], row["reasons"], flush=True)
        yield row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("refs", type=Path)
    parser.add_argument("prices", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", nargs="+", type=Path)
    args = parser.parse_args()
    refs = sorted(args.refs.resolve().glob("*.json"))
    prices = load(args.prices)["unique_prices_divine"]
    trials = [x.resolve() for x in args.trials]
    out = args.output.resolve()
    data = load_game_data(auto_extract=False)
    records = []
    with closing(PoBWorker()) as worker:
        for path in trials:
            for row in rows(worker, data, path, refs, prices):
                records.append(row)
                out.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
