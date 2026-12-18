"""Reprice an independently generated build with one held-out weapon pair at a time."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from audit_discovery import load, reference
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.tree_recovery import repair_tree, weapon_requirement_issues
from poe2_engine.verifier import verify_build_spec


def weapon_class(gd, raw):
    lines = raw.strip().splitlines()
    names = set(lines[1:3])
    return next((kind for kind, bases in gd.bases_by_type.items()
                 if any(base["name"] in names for base in bases)), None)


def controls(w, gd, trial, targets):
    e = trial["entry"]
    spec = trial["audit_spec"]
    gem = gd.find_gem(e["main_skill"])
    tier = BUDGET_TIERS[e["budget_tier"]]
    slots = ("Weapon 1", "Weapon 2")
    equipment = {x["slot"]:x["raw"] for x in spec["items"]}
    types = [weapon_class(gd, equipment.get(k, "")) for k in slots]

    def evaluate(test, label, **details):
        test = deepcopy(test)
        test["config"] = {"enemyIsBoss":"Pinnacle", "enemyLevel":82}
        r = verify_build_spec(w, gd, test, gem, tier=tier, inspect_roundtrip_xml=True)
        valid = bool(r.valid and r.charge_payment and r.xml_roundtrip_checked and r.xml_roundtrip_ok
                     and not r.dropped_nodes and not r.dropped_slots and not weapon_requirement_issues(gd, test)
                     and not any(m.startswith("xml_roundtrip_dps_drift") for m in r.warnings))
        return dict(case=label, valid=valid, types=types, reasons=r.hard_violations, warnings=r.warnings,
                    dps=r.witnessed_effective_dps if valid else None, ehp=r.total_ehp if valid else None,
                    payment=r.charge_payment, **details)

    if not all(types):
        return
    for k, data in targets.items():
        other = reference(data, gem.name)
        gear = other["gear"]
        if other["asc"] != e["ascendancy_name"] or types != [weapon_class(gd, gear.get(s, "")) for s in slots]:
            continue
        changed = deepcopy(spec)
        for item in changed["items"]:
            if item["slot"] in slots:
                item["raw"] = gear[item["slot"]]
        names = [gear[s].splitlines()[1] for s in slots]
        yield evaluate(changed, k, names=names)
        repaired = repair_tree(w, gd, changed)
        if not repaired.spec:
            yield dict(case=k+" repair", valid=False, reasons=[repaired.error])
            continue
        if repaired.spec["attributeChoices"] != spec["attributeChoices"]:
            yield evaluate(repaired.spec, k+" repair", names=names, repair=repaired.changes)
    yield evaluate(spec, "unchanged")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("refs", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("trials", nargs="+", type=Path)
    args = p.parse_args()
    out = args.out.resolve()
    files = [v.resolve() for v in args.trials]
    targets = {v.stem:load(v) for v in sorted(args.refs.glob("*.json"))}
    gd = load_game_data(auto_extract=False)
    records = []
    with closing(PoBWorker()) as w:
        for path in files:
            for row in controls(w, gd, load(path), targets):
                records.append(dict(seed=path.stem, **row))
                print(path.stem, row["case"], row["valid"], row.get("dps"), row.get("reasons"), flush=True)
                out.write_text(json.dumps(records, indent=2)+"\n", encoding="utf8")
