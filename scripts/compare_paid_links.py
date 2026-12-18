"""After generation, test held-out support sets on a saved build with its own gear."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from audit_discovery import load, reference
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def comparisons(worker, gd, trial, refs):
    data = load(trial)
    spec, entry = data["audit_spec"], data["entry"]
    gem = gd.find_gem(entry["main_skill"])
    tier = BUDGET_TIERS[entry["budget_tier"]]
    if not entry["verified"] or not data["verification"].get("charge_payment"):
        raise ValueError(f"Requires a verified charge cycle in {trial}")

    def assess(name, edited):
        report = verify_build_spec(worker, gd, deepcopy(edited), gem, tier=tier, inspect_roundtrip_xml=True)
        passed = (report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok
                  and not report.dropped_nodes and not report.dropped_slots and bool(report.charge_payment))
        return dict(trial=trial.stem, reference=name, passed=passed, violations=report.hard_violations,
                    warnings=report.warnings, dropped_nodes=report.dropped_nodes, dropped_slots=report.dropped_slots,
                    dps=round(report.witnessed_effective_dps) if passed else None,
                    ehp=round(report.total_ehp) if passed else None, payment=report.charge_payment)

    yield assess("original", spec)
    without = deepcopy(spec)
    without["skills"][data["verification"]["charge_payment"]["index"] - 1]["enabled"] = False
    yield assess("disable producer", without)
    for ref in sorted(refs.glob("*.json")):
        target = reference(load(ref), gem.name)
        if target["asc"] != entry["ascendancy_name"]:
            raise ValueError(f"Unexpected ascendancy in {ref}")
        names = max((g for g, sets in target["groups"] if g[0] == gem.name and sets), key=len)[1:]
        edit = deepcopy(spec)
        main = edit["skills"][edit["mainSocketGroup"] - 1]["gems"]
        assert main[0]["name"] == gem.name
        main[1:] = [dict(id=gd.find_gem(n).id, name=n, level=1, quality=0) for n in names]
        yield dict(assess(ref.stem, edit), supports=names)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("references", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", type=Path, nargs="+")
    args = parser.parse_args()
    paths = [p.resolve() for p in args.trials]
    refs = args.references.resolve()
    out = args.output.resolve()
    data = load_game_data(auto_extract=False)
    rows = []
    with closing(PoBWorker()) as worker:
        for p in paths:
            for row in comparisons(worker, data, p, refs):
                print(row["trial"], row["reference"], row["dps"], row["violations"], flush=True)
                rows.append(row)
    out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
