"""A warcry that the wall rotation never shouts pays nothing. One that it shouts keeps its bonus."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_optimizer import _price_xml_rotation
from poe2_engine.pob_runtime import GroupWitness, PoBWorker
from poe2_engine.verifier import idle_warcries, verify_build_spec

BUILD = json.loads((Path(__file__).parent / "fixtures" / "shield_wall_lineage_build.json").read_text(encoding="utf-8"))["spec"]
# Brutality II beside Pure Brutality, as this old build has it, is not legal any more.
SLAM = dict(BUILD["skills"][-1], gems=[g for g in BUILD["skills"][-1]["gems"] if g["name"] != "Brutality II"])
CONDITIONS = "conditionUsedWarcryRecently", "conditionUsedWarcryInPast8Seconds"


def cry(name="Infernal Cry", **group):
    return dict(label=f"Warcry ({name})", gems=[dict(name=name, level=20, quality=20)], **group)


def test_only_cries_that_set_off_a_wall_are_used():
    def idle(payment, *names, weapon_set=1):
        return idle_warcries([GroupWitness(1, "", "Shield Wall", weapon_set=1), GroupWitness(2, "", "Sunder", weapon_set=1), *(
            GroupWitness(n, "", name, warcry_cast_time=.8, weapon_set=weapon_set) for n, name in enumerate(names, 3))], payment)

    slam = dict(partner="Sunder")
    assert idle(slam, "Infernal Cry") == {"Infernal Cry"}
    assert idle(dict(slam, extra_triggers={"Infernal Cry": 5}), "Infernal Cry", "Seismic Cry") == {"Seismic Cry"}
    assert idle(dict(slam, extra_triggers={"Infernal Cry": 0}), "Infernal Cry") == {"Infernal Cry"}
    assert not idle(dict(partner="Infernal Cry"), "Infernal Cry")
    assert not idle({}, "Infernal Cry"), "without a paid wall the general share of the time pays for the cry"
    assert not idle(slam, "Infernal Cry", weapon_set=2), "it cannot set off this wall and pays the general share too"


@pytest.fixture(scope="module")
def setup():
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        def price(*skills):
            spec = deepcopy(BUILD)
            spec["skills"] = [*spec["skills"][:-1], *map(deepcopy, skills)]
            return verify_build_spec(worker, gd, spec, gd.find_gem("Shield Wall"))
        yield gd, worker, price


def test_an_idle_cry_adds_nothing_and_a_used_one_keeps_its_bonus(setup):
    gd, worker, price = setup
    alone, idle, off = price(SLAM), price(SLAM, cry()), price(SLAM, cry(enabled=False))
    assert alone.valid and alone.rage_price["payment"]["partner"] == "Stampede"
    assert idle.rage_price["payment"]["partner"] == "Stampede" and not idle.rage_price["payment"].get("extra_triggers")
    assert idle.suppressed_mark_buffs == ["Infernal Cry"] and not any(idle.witnessed_config.get(k) for k in CONDITIONS)
    assert idle.witnessed_effective_dps == pytest.approx(alone.witnessed_effective_dps)
    assert idle.raw_pob_dps == pytest.approx(alone.raw_pob_dps)
    assert off.witnessed_effective_dps == pytest.approx(alone.witnessed_effective_dps)
    switched = cry()
    switched["gems"][0]["enableGlobal1"] = False  # As the trainer saves it: pricing the saved build again changes nothing.
    again = price(SLAM, switched)
    assert again.witnessed_effective_dps == pytest.approx(alone.witnessed_effective_dps)
    assert again.suppressed_mark_buffs == ["Infernal Cry"]

    # Positive control: here the cry sets off the walls. It takes its time and Mana, so its bonus counts.
    used = price(cry())
    assert used.valid and used.rage_price["payment"]["partner"] == "Infernal Cry"
    assert used.suppressed_mark_buffs == [] and all(used.witnessed_config.get(k) for k in CONDITIONS)
    turns = price(cry(), cry("Seismic Cry")).rage_price["payment"]
    assert {turns["partner"], *turns["extra_triggers"]} == {"Infernal Cry", "Seismic Cry"}
    assert price(cry(), cry("Seismic Cry")).suppressed_mark_buffs == []
    silent = deepcopy(BUILD)
    silent["skills"] = [*silent["skills"][:-1], cry()]
    silent["config"] = used.witnessed_config
    loud = worker.evaluate_spec(silent).stats.effective_dps
    silent["skills"][-1]["gems"][0]["enableGlobal1"] = False
    assert used.raw_pob_dps == pytest.approx(loud)
    assert loud > 1.01 * worker.evaluate_spec(silent).stats.effective_dps


def test_an_imported_build_follows_the_same_rule(setup):
    gd, worker, _ = setup
    wall = gd.find_gem("Shield Wall")

    def imported(*skills):
        spec = dict(deepcopy(BUILD), includeExports=True)
        spec["skills"] = [*spec["skills"][:-1], *map(deepcopy, skills)]
        ev = worker.evaluate_spec(spec)
        assert ev.ok, ev.error
        return _price_xml_rotation(worker, gd, wall, [], ev.pob_xml, 1)

    alone, idle, used = imported(SLAM), imported(SLAM, cry()), imported(cry())
    assert idle[2] == pytest.approx(alone[2]) and 'enableGlobal1="false"' in idle[0]
    assert used[4]["payment"]["partner"] == "Infernal Cry" and 'enableGlobal1="false"' not in used[0]
