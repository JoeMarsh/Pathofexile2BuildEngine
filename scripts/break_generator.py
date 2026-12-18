"""Factor out the linked critical buff before testing a blind generator repair."""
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


def exercise(worker, gd, economy, trial):
    spec = deepcopy(trial["audit_spec"])
    entry = trial["entry"]
    tier = BUDGET_TIERS[entry["budget_tier"]]
    main = gd.find_gem(entry["main_skill"])
    name = entry["charge_setup"]["skill"]
    group = next(g for g in spec["skills"] if g["gems"][0]["name"] == name)
    spec["includeGroupWitness"] = True
    rows = []
    for crit, active in [(False, False), (True, False), (True, True)]:
        raw = worker.evaluate_spec(dict(spec, config=dict(spec["config"], conditionCritRecently=crit,
                                                         conditionBlazingCritical=active)))
        assert raw.ok
        rows.append(dict(crit_recently=crit, buff=active, raw=raw.stats.effective_dps))
    def record(label, trial_spec, report):
        assert report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok and report.charge_payment
        links = next(g for g in trial_spec["skills"] if g["gems"][0]["name"] == name)
        rows.append(dict(case=label, links=[g["name"] for g in links["gems"]],
                         paid_dps=report.witnessed_effective_dps, payment=report.charge_payment))
        print(label, rows[-1]["paid_dps"], flush=True)
    for label in ["original", "unlinked"]:
        record(label, spec, verify_build_spec(worker, gd, spec, main, tier=tier, inspect_roundtrip_xml=True))
        del group["gems"][1:]
    spec["skills"].remove(group)
    spec.pop("exportMeta", None)
    spec["config"] = {"enemyIsBoss": "Pinnacle", "enemyLevel": 82}
    repaired, report, details = try_charge_setup(worker, gd, spec, main, tier, economy, 0)
    assert details["additional_divines"] == 0
    record("rebuilt", repaired, report)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("trial", "quotes", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    trial = json.loads(args.trial.read_bytes())
    econ = EconomySnapshot.from_dict(json.loads(args.quotes.read_bytes()))
    gd = load_game_data(auto_extract=False)
    out = args.output.resolve()
    with closing(PoBWorker()) as worker:
        result = exercise(worker, gd, econ, trial)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
