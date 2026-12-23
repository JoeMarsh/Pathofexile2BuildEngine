"""A warcry whose bonus counts all the time is used whenever it is ready, and every use takes time and Mana."""
import pytest

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, utility_upkeep


@pytest.fixture(scope="module")
def gd():
    return load_game_data(CACHE_DIR, auto_extract=False)


def cry(index=2, label="Warcry (Infernal Cry)", name="Infernal Cry", cast=.8, cooldown=8., mana=88., **more):
    return GroupWitness(index, label, name, warcry_cast_time=cast, cooldown=cooldown, mana_cost=mana, **more)


def rend(gd, *groups):
    stats = BuildStats.from_dict(dict(effectiveDPS=100000, speed=2, hitChance=100, mana=5000, manaRegen=5000))
    return evaluate_paid_boss_cycle(gd.find_gem("Rend"), [], stats, [GroupWitness(1, "", "Rend", speed=2), *groups], game_data=gd)


def test_every_use_takes_its_cast_time(gd):
    assert rend(gd, cry()).utility_overhead_frac == pytest.approx(.8 / 8.8, abs=1e-4)
    assert rend(gd, cry(cast=.625, cooldown=8.02)).utility_overhead_frac == pytest.approx(.0723, abs=1e-4)
    assert rend(gd, cry(), cry(3, name="Seismic Cry")).utility_overhead_frac == pytest.approx(2 * .8 / 8.8, abs=1e-4)
    assert rend(gd, cry(cast=0.)).utility_overhead_frac == 0, "an instant cry costs no time"
    assert rend(gd, cry(cast=0., cooldown=0.)).utility_overhead_frac == 0, "switched off by the verifier"


def test_every_use_costs_mana_once():
    main = GroupWitness(1, "", "Rend", speed=2)
    assert utility_upkeep([main, cry()]) == pytest.approx(10.)
    assert utility_upkeep([main, cry()], one_button=True) == 0
    assert utility_upkeep([main, cry(label="Combo (Infernal Cry)")]) == 0, "the pair pays for its partner"
    assert utility_upkeep([GroupWitness(1, "", "Shield Wall", speed=2), cry()]) == 0, "the replay of a wall pays each cry"
