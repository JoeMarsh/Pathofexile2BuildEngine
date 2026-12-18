"""Roll back a recorded support improvement, then retest the open slot on the equipped build."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.charge_discovery import challenge_supports
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.support_recovery import improve_links
from poe2_engine.verifier import verify_build_spec


def compare(worker, gd, economy, data):
    prior = next(row for row in data["verification"]["paid_supports"] if row["reason"] == "selected")
    spec = deepcopy(data["audit_spec"])
    spec["config"] = {k: v for k, v in spec["config"].items() if k in ("enemyIsBoss", "enemyLevel", "enemyDistance")}
    group = spec["skills"][spec["mainSocketGroup"] - 1]["gems"]
    index = next(i for i, g in enumerate(group) if g["name"] == prior["support"])
    old = gd.find_gem(prior["replacing"])
    group[index] = dict(name=old.name, id=old.id, level=1, quality=0)
    main = gd.find_gem(group[0]["name"])
    tier = BUDGET_TIERS[data["entry"]["budget_tier"]]
    base = verify_build_spec(worker, gd, spec, main, tier=tier, inspect_roundtrip_xml=True)
    assert base.valid and base.charge_payment and base.xml_roundtrip_ok
    supports = [gd.find_gem(g["name"]) for g in group[1:]]
    locked = [s.name for s in supports if s.name != old.name]
    log = []
    option = challenge_supports(worker, gd, spec, main, supports, tier, economy, 0, base, locked, log)
    return dict(original_slot=old.name, baseline=base.witnessed_effective_dps,
                winner=option[1][index - 1].name if option else None,
                paid_dps=option[2].witnessed_effective_dps if option else None, attempts=log)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--challenge-original", action="store_true", help="Test every unlocked slot on the original")
    args = parser.parse_args()
    trial = json.loads(args.trial.read_bytes())
    economy = EconomySnapshot.from_dict(json.loads(args.quotes.read_bytes()))
    out = args.output.resolve()
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        if args.challenge_original:
            result = []
            spec = trial["audit_spec"]
            main = gd.find_gem(spec["skills"][spec["mainSocketGroup"] - 1]["gems"][0]["name"])
            tier = BUDGET_TIERS[trial["entry"]["budget_tier"]]
            improve_links(worker, gd, spec, main, tier, economy, 0, result)
            print([(row["support"], row["reason"], row["dps"]) for row in result], flush=True)
        else:
            result = compare(worker, gd, economy, trial)
            print(result["original_slot"], result["baseline"], result["winner"], result["paid_dps"], flush=True)
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
