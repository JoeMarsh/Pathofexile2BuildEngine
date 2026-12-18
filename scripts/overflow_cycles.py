"""Paired full-payment replays on a saved build, independent of blind generation."""
from contextlib import closing
import argparse
import json
from pathlib import Path

from probe_overflow import controls
from poe2_engine.overflow_replay import replay_life
from poe2_engine.data_extractor import load_game_data
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("trials", type=Path, nargs="+")
    args = p.parse_args()
    gd = load_game_data(auto_extract=False)
    out = args.output.resolve()
    rows = []
    files = [p.resolve() for p in args.trials]
    with closing(PoBWorker()) as worker:
        for file in files:
            d = json.loads(file.read_bytes())
            entry = d["entry"]
            for choice, spec in zip(("Abundance", "Bait and Switch"), controls(gd, d)):
                report = verify_build_spec(worker, gd, spec, gd.find_gem(entry["main_skill"]),
                                           tier=BUDGET_TIERS[entry["budget_tier"]], inspect_roundtrip_xml=True)
                pay = report.charge_payment
                valid = bool(report.valid and report.xml_roundtrip_ok and not report.dropped_nodes
                             and not report.dropped_slots and pay)
                row = dict(seed=file.stem, choice=choice, verified=valid, issues=report.hard_violations,
                           dps=report.witnessed_effective_dps, ehp=report.total_ehp,
                           life_cost=pay.get("life"), overflow=pay.get("life_overflow"),
                           limit=pay.get("life_overflow_limit"), period=pay.get("period"))
                if valid:
                    ev = worker.evaluate_spec(dict(spec, config=report.witnessed_config, includeGroupWitness=True))
                    main = next(g for g in ev.group_witnesses if g.index == spec["mainSocketGroup"])
                    consumer = next((g for g in ev.group_witnesses if g.gem_name == pay["recovery_skill"]), None)
                    for label, damage in (("unopposed", 0.), ("pressure", ev.stats.life*.1)):
                        row[label] = replay_life(ev.stats, main, pay, consumer, damage=damage, pause_after=5, pause=3)
                rows.append(row)
                print(row, flush=True)
                out.write_text(json.dumps(rows, indent=2)+"\n",encoding="utf8")
