"""Negative controls. Synthetic global modifiers are for testing only, never for export."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.build_recovery import recover_spec
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def exercise(worker, gd, data, economy, seed):
    original = data["audit_spec"]
    tier = BUDGET_TIERS[data["entry"]["budget_tier"]]
    skill = gd.find_gem(data["entry"]["main_skill"])
    for blocked in (False, True):
        spec = deepcopy(original)
        if blocked:
            target = next(it for it in spec["items"] if it["slot"] == "Amulet")
            target["raw"] += "\nCannot Leech Life\n"
        ev = worker.evaluate_spec(dict(spec, includeGroupWitness=True))
        assert ev.ok
        leech = max(g.blood_loss_consume_leech or 0 for g in ev.group_witnesses)
        if blocked:
            assert leech == ev.stats.life_leech_rate == 0
        check = verify_build_spec(worker, gd, spec, skill, tier=tier, inspect_roundtrip_xml=True)
        row = dict(seed=seed, blocked=blocked, life_leech=ev.stats.life_leech_rate, blood_loss_leech=leech,
                   valid=check.valid, issues=check.hard_violations, warnings=check.warnings, payment=check.charge_payment)
        if not check.valid:
            result = recover_spec(worker, gd, spec, tier, economy, 0)
            row.update(recovered=bool(result.spec), reason=result.error)
            alternative = recover_spec(worker, gd, spec, tier, economy, 15, allow_gear_replacement=True)
            record = dict(error=alternative.error, estimate=alternative.extra_divines,
                          edits=[v for v in alternative.trace if v.get("step") == "alternate_payment"])
            if alternative.spec:
                assert any("Cannot Leech Life" in item["raw"] for item in alternative.spec["items"])
                record.update(payment=alternative.report.charge_payment, xml=alternative.report.xml_roundtrip_ok,
                              dps=alternative.report.witnessed_effective_dps)
            row["gear_replacement"] = record
        print(seed, blocked, row, flush=True)
        yield row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", type=Path, nargs="+")
    args = parser.parse_args()
    econ = EconomySnapshot.from_dict(json.loads(args.quotes.read_bytes()))
    trials = [(path.stem, json.loads(path.read_bytes())) for path in args.trials]
    out = args.output.resolve()
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        rows = [row for seed, data in trials for row in exercise(worker, gd, data, econ, seed)]
    out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
