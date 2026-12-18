"""Damage several subsystems of a saved trial and verify repair and negative controls."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from break_tree import cases
from poe2_engine.build_recovery import recover_spec
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code


def damage(gd, spec):
    trial = next(t for name, t, blocked in cases(gd, spec) if name == "combined")
    trial["items"] = [it for it in trial["items"] if not it["slot"].endswith(" Set 3")]
    trial["skills"] = [g for g in trial["skills"] if not g["label"].startswith(("Travel (", "Combo ("))]
    del trial["skills"][0]["gems"][-3:]
    # No exporter annotations or cached conditions reach the recovery search.
    trial.pop("exportMeta", None)
    trial["config"] = {"enemyIsBoss": "Pinnacle", "enemyLevel": 82}
    return trial


def run(args):
    ref = json.loads(args.trial.read_bytes())
    tier = BUDGET_TIERS[ref["entry"]["budget_tier"]]
    gd = load_game_data(auto_extract=False)
    economy = EconomySnapshot.from_dict(json.loads(args.quotes.read_bytes()))
    broken = damage(gd, ref["audit_spec"])
    snapshot = deepcopy(broken)
    dest = args.output.resolve()
    rows = []
    with closing(PoBWorker()) as worker:
        for budget, allow in [(0, True), (.18, False), (.18, True)]:
            result = recover_spec(worker, gd, broken, tier, economy, budget, allow_recovery=allow)
            assert broken == snapshot
            record = dict(additional_budget=budget, allow_recovery=allow, error=result.error, trace=result.trace)
            if result.spec is not None:
                report = result.report
                ev = worker.evaluate_spec(dict(result.spec, includeExports=True))
                assert ev.ok
                record.update(dps=report.witnessed_effective_dps, payment=report.charge_payment,
                              xml=report.xml_roundtrip_ok, cost=result.extra_divines,
                              main_links=[g["name"] for g in result.spec["skills"][0]["gems"]])
                dest.with_suffix(".pob").write_text(encode_pob_code(ev.pob_xml), encoding="ascii")
            rows.append(record)
            print(budget, allow, result.error, record.get("dps"), flush=True)
            dest.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("trial", "quotes", "output"):
        parser.add_argument(key, type=Path)
    run(parser.parse_args())
