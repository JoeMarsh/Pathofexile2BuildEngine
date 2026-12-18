"""Break an engine export and recover missing links without passing its original supports."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.support_recovery import recover_links


def run(worker, gd, spec, tier, economy, case):
    trial = deepcopy(spec)
    links = trial["skills"][trial["mainSocketGroup"] - 1]["gems"]
    gem = gd.find_gem(links[0]["name"])
    if case == "remove_three":
        del links[-3:]
    elif case == "empty_one":
        del links[3]
    elif case in ("remove_recovery", "recovery_blocked"):
        trial["skills"] = [group for group in trial["skills"] if not group["label"].startswith("Travel (")]
    log = []
    result = recover_links(worker, gd, trial, gem, tier, economy, 0, log,
                           allow_recovery=case != "recovery_blocked")
    row = dict(case=case, starting_links=[g["name"] for g in links[1:]], log=log, recovered=False)
    if result:
        final, report, extra = result
        row.update(recovered=True, final_links=[g["name"] for g in final["skills"][final["mainSocketGroup"]-1]["gems"][1:]],
                   paid_dps=report.witnessed_effective_dps, payment=report.charge_payment,
                   extra_divines=extra, xml=report.xml_roundtrip_checked and report.xml_roundtrip_ok)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = json.loads(args.trial.read_bytes())
    gd = load_game_data(auto_extract=False)
    tier = BUDGET_TIERS[data["entry"]["budget_tier"]]
    economy = EconomySnapshot.from_dict(json.loads(args.quotes.read_bytes()))
    out = args.output.resolve()
    rows = []
    with closing(PoBWorker()) as worker:
        for case in ("remove_recovery", "recovery_blocked", "remove_three", "empty_one"):
            row = run(worker, gd, data["audit_spec"], tier, economy, case)
            print(case, row.get("paid_dps"), row.get("final_links"), flush=True)
            rows.append(row)
            out.write_text(json.dumps(dict(seed=args.trial.stem, original=data["entry"]["effective_dps"],
                                           cases=rows), indent=2) + "\n", encoding="utf-8")
