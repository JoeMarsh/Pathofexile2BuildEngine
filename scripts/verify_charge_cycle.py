"""Native Preview regression checks. Use a saved engine trial, never a public character."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker


def check(worker, data, spec):
    trial = deepcopy(spec)
    support = data.find_gem("Medved's Felling")
    group = trial["skills"][trial.get("mainSocketGroup", 1) - 1]
    group["gems"][1:] = []
    trial.update(includeGroupWitness=True,
                 config={"enemyIsBoss": "Pinnacle", "useFrenzyCharges": True, "multiplierRage": 0})
    base = worker.evaluate_spec(trial)
    assert base.ok, base.error
    print("base", base.stats.rage_on_hit, base.stats.maximum_rage, flush=True)
    group["gems"][1:] = [dict(id=support.id, name=support.name, level=1, quality=0)]
    speeds = []
    for rage in (0, 4, 5, 30):
        trial.update(includeGroupWitness=True,
                     config={"enemyIsBoss": "Pinnacle", "useFrenzyCharges": True, "multiplierRage": rage})
        result = worker.evaluate_spec(trial)
        assert result.ok, result.error
        stats = result.stats
        assert stats.current_rage == rage
        assert stats.life_loss_percent_per_five_rage == 1
        assert stats.rage_life_loss_on_use == stats.life * (rage // 5) // 100
        assert stats.rage_on_hit == base.stats.rage_on_hit + stats.maximum_rage // 5, stats.rage_on_hit
        speeds.append(stats.speed)
        print(rage, stats.rage_on_hit, stats.rage_life_loss_on_use, stats.speed, flush=True)
    assert speeds[0] == speeds[1] < speeds[2] < speeds[3]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path, nargs="?", default=Path("docs/research/fixtures/trial-506.json"))
    args = parser.parse_args()
    original = json.loads(args.trial.read_bytes())["audit_spec"]
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        check(w, gd, original)
