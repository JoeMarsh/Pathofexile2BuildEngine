"""Compare held-out gear and jewel packages, after discovery only."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from audit_discovery import load, reference
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import cap_charms_to_belt
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def experiment(w, gd, data, refs):
    spec = deepcopy(data["audit_spec"])
    e = data["entry"]
    gem = gd.find_gem(e["main_skill"])
    tier = BUDGET_TIERS[e["budget_tier"]]
    spec["config"] = {"enemyIsBoss": "Pinnacle", "enemyLevel": 82}
    sockets = sorted(str(n) for n in spec["nodes"] if gd.nodes[n].get("isJewelSocket")
                     and str(n) not in spec["weaponSets"] and not gd.nodes[n].get("ascendancyName"))
    assert sockets and not spec.get("uniqueJewel")

    def score(ref, case, jewels, swap, links=None):
        trial = deepcopy(spec)
        assert len(jewels) <= len(sockets)
        trial["socketJewels"] = dict(zip(sockets, jewels))
        for item in trial["items"]:
            if item["slot"] in swap:
                item["raw"] = swap[item["slot"]]
        trial["items"] = cap_charms_to_belt(trial["items"])
        if links:
            main = trial["skills"][trial["mainSocketGroup"] - 1]["gems"]
            main[1:] = [dict(name=n,id=gd.find_gem(n).id,level=1,quality=0) for n in links]
        report = verify_build_spec(w, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
        valid = bool(report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok
                     and report.charge_payment and not report.dropped_slots and not report.dropped_nodes)
        names = {n: raw.splitlines()[1] for n, raw in trial["socketJewels"].items()}
        if valid and names:
            trial.update(config=report.witnessed_config, includeExports=True)
            ev = w.evaluate_spec(trial)
            xml = ET.fromstring(ev.pob_xml)
            items = {i.get("id"):i.text.strip().splitlines()[1] for i in xml.findall("Items/Item")}
            equipped = {s.get("nodeId"):items.get(s.get("itemId")) for s in xml.findall("Tree/Spec/Sockets/Socket")}
            assert all(equipped.get(n) == name for n, name in names.items()), (names, equipped)
        return dict(reference=ref, case=case, jewels=names, changes={k:v.splitlines()[1] for k,v in swap.items()},
                    valid=valid, reasons=report.hard_violations, warnings=report.warnings,
                    dps=report.witnessed_effective_dps if valid else None,
                    ehp=report.total_ehp if valid else None, payment=report.charge_payment)
    yield score("", "baseline", [], {})
    for p in sorted(refs.glob("*.json")):
        r = reference(load(p), gem.name)
        assert r["asc"] == e["ascendancy_name"]
        gear = r["gear"]
        jewels = [raw for k,raw in gear.items() if k.startswith("Jewel ") and raw.startswith("Rarity: UNIQUE")
                  and "jewel sockets" not in raw.lower()]
        swap = {k:v for k,v in gear.items() if k in ("Weapon 1","Weapon 2","Belt","Helmet")
                and v.startswith("Rarity: UNIQUE")}
        swap.update({k:v for k,v in gear.items() if k.startswith("Charm ") and v.startswith("Rarity: UNIQUE")
                     and any(item["slot"] == k for item in spec["items"])})
        matched = [raw for raw in jewels if " Affinity" in raw]
        yield score(p.stem, "affinity alone", matched, {})
        yield score(p.stem, "jewels", jewels, {})
        if swap:
            yield score(p.stem, "gear", [], swap)
            yield score(p.stem, "combined", jewels, swap)
            links = max((g for g, sets in r["groups"] if g[0] == gem.name and 1 in sets), key=len)[1:]
            yield score(p.stem, "combined with public supports", jewels, swap, links)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("trial", "refs", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    data = load(args.trial)
    refs, output = args.refs.resolve(), args.output.resolve()
    gd = load_game_data(auto_extract=False)
    results = []
    with closing(PoBWorker()) as w:
        for r in experiment(w, gd, data, refs):
            print(r["reference"], r["case"], r["dps"], r["ehp"], r["reasons"], flush=True)
            results.append(r)
            output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
