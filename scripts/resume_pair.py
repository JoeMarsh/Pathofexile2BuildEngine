"""Run the same paid second-copy challenge as training on archived candidates."""
import argparse
import json
from contextlib import closing
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.dependency_search import complete_weapon_pair
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.uniques import unique_search_tier
from poe2_engine.verifier import verify_build_spec


def resume(worker, gd, trial, budget):
    spec, e = trial["audit_spec"], trial["entry"]
    tier = unique_search_tier(BUDGET_TIERS[e["budget_tier"]], budget)
    log = trial["paired_weapon"] = {}
    if not e["dual_wield"]:
        return
    gem = gd.find_gem(e["main_skill"])
    baseline = verify_build_spec(worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
    assert baseline.valid and baseline.witnessed_effective_dps == e["effective_dps"]
    result = complete_weapon_pair(worker, gd, spec, gem, tier, baseline, e["equipped_uniques"],
                                  budget - e["estimated_divines"], log,
                                  partner=bool(e.get("combo_partner") and not e.get("one_button")))
    if result:
        revised, report, item = result
        e["equipped_uniques"].append(item)
        e["estimated_divines"] = round(e["estimated_divines"] + item["divines"], 6)
        e["custom_rare_items"].pop(item["slot"], None)
        e.update(effective_dps=report.witnessed_effective_dps, total_ehp=report.total_ehp)
        trial.update(audit_spec=revised, verification=dict(charge_payment=report.charge_payment))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("files", type=Path, nargs="+")
    p.add_argument("--budget", required=True, type=float)
    args = p.parse_args()
    out = args.out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    paths = [f.resolve() for f in args.files]
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        for f in paths:
            trial = json.loads(f.read_bytes())
            resume(w, gd, trial, args.budget)
            print(f.stem, trial["paired_weapon"], flush=True)
            (out / f.name).write_text(json.dumps(trial, indent=2)+"\n", encoding="utf8")
