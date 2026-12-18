"""Post-search ceiling test with a supplied inventory, isolated from blind generation."""
import argparse
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import json

from audit_discovery import reference, load
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot, CHASE_UNIQUE_FLOOR_DIVINES
from poe2_engine.jewel_search import challenge_jewels
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def inventory(refs, gem, econ):
    offers = []
    for p in sorted(refs.glob("*.json")):
        for key, raw in reference(load(p), gem)["gear"].items():
            if not key.startswith("Jewel ") or not raw.startswith("Rarity: UNIQUE") or "jewel sockets" in raw.lower():
                continue
            name = raw.splitlines()[1]
            floor = max(CHASE_UNIQUE_FLOOR_DIVINES.get(name.lower(), 0), econ.price_of_unique(name,0))
            if floor > 0:
                offers.append(dict(raw=raw, divines=floor, origin=p.stem))
    return offers


def run(w, gd, data, econ, offers):
    e = data["entry"]
    spec = data["audit_spec"]
    gem = gd.find_gem(e["main_skill"])
    tier = BUDGET_TIERS[e["budget_tier"]]
    before = verify_build_spec(w, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
    assert before.valid and before.charge_payment and before.xml_roundtrip_ok
    for label, pool in (("catalog", []), ("inventory", offers), ("reversed", list(reversed(offers)))):
        log = []
        improved = challenge_jewels(w, gd, spec, gem, tier, replace(econ, jewel_offers=pool),
                                    800-e["estimated_divines"], before, log)
        final, report, cost = improved or (spec, before, 0)
        for entry in log:
            if entry.get("source") == "inventory":
                entry["origin"] = pool[entry["offer"]]["origin"]
        yield dict(scenario=label, original=before.witnessed_effective_dps, original_ehp=before.total_ehp,
                   dps=report.witnessed_effective_dps, ehp=report.total_ehp, nominal_increment=cost,
                   xml=report.xml_roundtrip_ok, trace=log, selected=final.get("socketJewels",{}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("trial","refs","quotes","output"):
        parser.add_argument(key,type=Path)
    args = parser.parse_args()
    econ = EconomySnapshot.from_dict(load(args.quotes))
    data = load(args.trial)
    offers = inventory(args.refs, data["entry"]["main_skill"], econ)
    out = args.output.resolve()
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        results = []
        for row in run(w, gd, data, econ, offers):
            results.append(row)
            print(row["scenario"], row["original"], row["dps"], row["ehp"], flush=True)
            out.write_text(json.dumps(results,indent=2)+"\n", encoding="utf-8")
