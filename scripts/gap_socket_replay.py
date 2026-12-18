"""Recheck saved blind candidates with no access to reference gear or targets."""
import argparse
from contextlib import closing
from pathlib import Path
import json
from audit_discovery import load
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.jewel_search import challenge_jewels
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.uniques import unique_search_tier
from poe2_engine.tree_recovery import challenge_nearby_notables
from poe2_engine.verifier import verify_build_spec


def run(w, gd, data, quotes, budget):
    e = data["entry"]
    spec = data["audit_spec"]
    tier = unique_search_tier(BUDGET_TIERS[e["budget_tier"]], budget)
    gem = gd.find_gem(e["main_skill"])
    baseline = verify_build_spec(w, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
    assert baseline.valid and baseline.xml_roundtrip_ok and baseline.charge_payment
    log = []
    result = challenge_jewels(w, gd, spec, gem, tier, quotes, budget-e["estimated_divines"], baseline, log,
                              socket_trials=2)
    trial, report, spent = result or (spec, baseline, 0)
    paths = []
    edit = challenge_nearby_notables(w, gd, trial, gem, tier, report, paths)
    if edit:
        trial, report = edit
    ev = w.evaluate_spec(dict(trial, config=report.witnessed_config, includeExports=True))
    assert ev.ok and ev.pob_xml
    return dict(dps=report.witnessed_effective_dps, ehp=report.total_ehp,
                original_dps=baseline.witnessed_effective_dps, original_ehp=baseline.total_ehp,
                extra_spend=spent, trace=log, notables=paths, code=encode_pob_code(ev.pob_xml))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("quotes", type=Path)
    p.add_argument("trials", type=Path, nargs="+")
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--budget", required=True, type=float)
    args = p.parse_args()
    econ = EconomySnapshot.from_dict(load(args.quotes))
    gd = load_game_data(auto_extract=False)
    out = args.out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    paths = [x.resolve() for x in args.trials]
    with closing(PoBWorker()) as w:
        for trial in paths:
            row = run(w, gd, load(trial), econ, args.budget)
            (out/(trial.stem+".pob")).write_text(row.pop("code"),encoding="ascii")
            print(trial.stem, row, flush=True)
            (out/(trial.stem+".json")).write_text(json.dumps(row, indent=2)+"\n",encoding="utf-8")
