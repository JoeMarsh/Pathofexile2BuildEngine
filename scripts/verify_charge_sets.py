"""Ablate each hand using an engine trial, without importing a ladder character."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.uniques import format_unique_for_pob


def check(worker, data, spec):
    raw = format_unique_for_pob(data.uniques_by_name["Greentusk"]["raw"])
    index = next(i for i, g in enumerate(spec["skills"], 1) if g["gems"][0]["name"] == "Engage")
    for main, off in ((False, False), (True, False), (False, True), (True, True)):
        trial = deepcopy(spec)
        trial.update(activeWeaponSet=3, mainSocketGroup=index, includeGroupWitness=True, includeExports=True,
                     config={"enemyIsBoss": "Pinnacle"})
        assert not any(it["slot"].endswith(" Set 3") for it in trial["items"])
        for hand, equip in enumerate((main, off), 1):
            trial["items"].append({"slot": f"Weapon {hand} Set 3",
                                   "raw": raw if equip else "Rarity: NORMAL\nMesser"})
        result = worker.evaluate_spec(trial)
        assert result.ok and result.active_weapon_set == 3 and not result.stats.disabled_item_slots
        assert result.pob_xml.count("Greentusk") == int(main) + int(off)
        groups = {w.gem_name: w for w in result.group_witnesses if w.weapon_set == 3}
        generator = groups["Engage"]
        assert generator.frenzy_on_parried_consumption == 3
        assert generator.applies_parried_on_hit == off
        assert generator.preserves_parried_on_hit == main
        assert generator.counts_as_consuming_parried == main
        spender = groups["Eviscerate"]
        assert not spender.applies_parried_on_hit and not spender.frenzy_on_parried_consumption
        trial["activeWeaponSet"] = 1
        back = worker.evaluate_spec(trial)
        original = next(w for w in back.group_witnesses if w.gem_name == "Engage" and w.weapon_set == 1)
        assert not (original.counts_as_consuming_parried or original.applies_parried_on_hit
                    or original.preserves_parried_on_hit)
        print("PASS", main, off, generator.frenzy_on_parried_consumption, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    original = json.loads(args.trial.read_bytes())["audit_spec"]
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        check(w, gd, original)
