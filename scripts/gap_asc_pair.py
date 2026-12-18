"""Reprice candidates rejected for low EHP after adding a separately verified defensive branch."""
from argparse import ArgumentParser
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.dependency_search import variant_trials, optional_reservations
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def replay(worker, gd, data, branch_checks, limit):
    spec, entry = data["audit_spec"], data["entry"]
    gem = gd.find_gem(entry["main_skill"])
    tier = BUDGET_TIERS[entry["budget_tier"]]
    report = data["discovery"]["dependencies"]
    baseline = next(row for row in branch_checks if row["label"] == "baseline")
    guards = [row for row in branch_checks if row["label"].startswith("branch ") and row["verified"]
              and row["ehp"] > baseline["ehp"]]
    if not guards:
        return
    guard = max(guards, key=lambda row: row["ehp"])
    graph = gd.ascendancy_graphs[entry["ascendancy_name"]]
    for old, new, changed in variant_trials(gd, entry["ascendancy_name"], spec, set()):
        ids = {int(n) for n in changed["nodes"] if int(n) in graph}
        choices = {str(n): opt["name"] for n in ids for opt in gd.nodes[n].get("variantOptions", [])
                   if opt["effectId"] == changed["attributeChoices"].get(str(n))}
        if ids == set(map(int, guard["ascendancy"])) and choices == guard["variants"]:
            break
    else:
        raise ValueError("The search cannot generate this measured branch")
    options = [row for row in report["attempts"] if row["status"] == "lower_ehp"
               and row["dps"] > report["baseline_dps"]]
    reservations = {name: idx for idx, name in optional_reservations(gd, spec, set(entry["spirit_gems"]))}
    for option in sorted(options, key=lambda row: -row["dps"])[:limit]:
        trial = deepcopy(changed)
        if option["old"] not in trial["nodes"] or option["new"] in trial["nodes"]:
            continue
        trial["nodes"] = [option["new"] if n == option["old"] else n for n in trial["nodes"]]
        if option["removed"]:
            idx = reservations[option["removed"]]
            del trial["skills"][idx]
            if idx < trial.get("mainSocketGroup", 1) - 1:
                trial["mainSocketGroup"] -= 1
        trial["config"] = {k:v for k,v in spec["config"].items()
                           if k in ("enemyLevel", "enemyIsBoss", "enemyDistance", "enemyPhysicalReduction")}
        r = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
        valid = bool(r.valid and r.xml_roundtrip_checked and r.xml_roundtrip_ok and not r.dropped_slots
                     and not r.dropped_nodes and r.charge_payment)
        yield dict(guard=guard["label"], choice=option["choice"], removed=option["removed"],
                   verified=valid, reasons=r.hard_violations, warnings=r.warnings,
                   dps=r.witnessed_effective_dps if valid else None, ehp=r.total_ehp if valid else None,
                   payment=r.charge_payment)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("checks", type=Path)
    parser.add_argument("trial", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--limit", type=int, default=4)
    args = parser.parse_args()
    checks = [r for r in json.loads(args.checks.read_bytes()) if r["seed"] == args.trial.stem]
    data = json.loads(args.trial.read_bytes())
    out = args.output.resolve()
    gd = load_game_data(auto_extract=False)
    rows = []
    with closing(PoBWorker()) as worker:
        for row in replay(worker, gd, data, checks, args.limit):
            print(row["choice"], row["removed"], row["dps"], row["ehp"], flush=True)
            rows.append(row)
            out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
