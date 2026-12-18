"""Resume the final ascendancy step on frozen engine trials without reference data.

Write only the inputs needed to verify the revised archive. Do not reuse old
mapping, simulation, or ranking scores as results of the continuation.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.dependency_search import optimise_choices
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def resume(worker, gd, data):
    spec, entry = data["audit_spec"], data["entry"]
    name = entry["ascendancy_name"]
    gem = gd.find_gem(entry["main_skill"])
    tier = BUDGET_TIERS[entry["budget_tier"]]
    spec["config"] = {k: v for k, v in spec["config"].items()
                      if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
    baseline = verify_build_spec(worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
    assert baseline.valid and baseline.xml_roundtrip_ok and baseline.charge_payment
    assert baseline.witnessed_effective_dps == entry["effective_dps"]
    log = {}
    choice = optimise_choices(worker, gd, spec, gem, tier, name, baseline, set(), log,
                              partner=bool(entry.get("combo_partner") and not entry.get("one_button")))
    report = baseline
    if choice:
        assert not choice.removed
        spec, report = choice.spec, choice.report
        entry.update(ascendancy_nodes=[int(n) for n in spec["nodes"] if int(n) in gd.ascendancy_graphs[name]],
                     attribute_choices=spec["attributeChoices"], effective_dps=report.witnessed_effective_dps,
                     total_ehp=report.total_ehp)
    spec["config"] = report.witnessed_config
    for k in list(entry):
        if k.startswith(("sim_", "map_", "pinnacle_", "hc_stress_")) or k in (
                "maps_per_hour", "fitness", "pob_score", "mana_uptime", "deflect_chance"):
            entry[k] = None
    entry["behavior_cell"] = "unscored"
    return dict(entry=entry, audit_spec=spec, final_choices=log,
                verification=dict(charge_payment=report.charge_payment))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("files", type=Path, nargs="+")
    args = p.parse_args()
    out = args.out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    files = [f.resolve() for f in args.files]
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        for f in files:
            trial = resume(w, gd, json.loads(f.read_bytes()))
            log = trial["final_choices"]
            print(f.stem, log["baseline_dps"], trial["entry"]["effective_dps"],
                  [r for r in log["attempts"] if r["status"] == "selected"], flush=True)
            (out / f.name).write_text(json.dumps(trial, indent=2)+"\n", encoding="utf8")
