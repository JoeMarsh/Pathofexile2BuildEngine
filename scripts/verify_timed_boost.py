"""Probe conditional physical damage and leech on the same weapon and gem."""
from contextlib import closing
import json
from pathlib import Path

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker


def check(worker, gd, trial):
    group = trial["skills"][0]
    support = gd.find_gem("Vampirism")
    trial["includeGroupWitness"] = True
    trial["config"] = {"enemyIsBoss": "Pinnacle", "useFrenzyCharges": True}
    results = {}
    for enabled in (False, True):
        group["gems"][1:] = [dict(id=support.id, name=support.name, level=1, quality=0, enabled=enabled)]
        for boosted in (False, True):
            trial["config"]["ascVampiricBoost"] = boosted
            ev = worker.evaluate_spec(trial)
            assert ev.ok, ev.error
            st = ev.stats
            results[enabled, boosted] = st
            print(enabled, boosted, st.vampiric_support_interval, st.total_dps, st.life_leech_rate, flush=True)
    assert results[False, False].total_dps == results[False, True].total_dps
    assert results[False, True].vampiric_support_interval == 0
    assert results[True, False].vampiric_support_interval == 6
    assert results[True, True].total_dps > results[True, False].total_dps
    assert results[True, True].life_leech_rate > results[True, False].life_leech_rate


if __name__ == "__main__":
    trial = json.loads(Path("docs/research/fixtures/trial-506.json").read_bytes())["audit_spec"]
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        check(worker, gd, trial)
