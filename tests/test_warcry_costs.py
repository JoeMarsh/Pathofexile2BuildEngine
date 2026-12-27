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


def nova(gd, *groups, name="Ice Nova", one_button=False, **st):
    st = {**dict(effectiveDPS=100000, speed=2, hitChance=100, mana=600, manaRegen=100, manaCost=60), **st}
    return evaluate_paid_boss_cycle(gd.find_gem(name), [], BuildStats.from_dict(st), [
        GroupWitness(1, "", name, speed=2., stat_set=1), *groups], game_data=gd, one_button=one_button)


def bomb(label="Combo (Frost Bomb)", name="Frost Bomb", mana=90., **more):
    return GroupWitness(2, label, name, speed=.25, action_rate=2., cooldown=4., mana_cost=mana, **more)


def test_a_combo_partner_costs_mana_and_not_only_time(gd):
    alone, dear, free = nova(gd), nova(gd, bomb()), nova(gd, bomb(mana=0.))
    # 100 a second and the pool over a minute feed 120. A bomb of 90 Mana every 4.5 seconds takes 20 of that.
    assert alone.mana_throttle_mult == free.mana_throttle_mult == pytest.approx(110 / 120, abs=1e-4)
    assert dear.mana_throttle_mult == pytest.approx(90 / 120, abs=1e-4)
    assert dear.realized_paid_dps / free.realized_paid_dps == pytest.approx(90 / 110, abs=1e-3)
    # The encounter takes both costs from the live pool, so it has to know the partner's.
    assert dear.own_mana_only and dear.partner_mana == pytest.approx(20.) and free.partner_mana == alone.partner_mana == 0
    cried = nova(gd, cry(label="Combo (Infernal Cry)", mana=90.))
    assert cried.partner_mana > 0, "nobody else pays the cry of a combo"


def test_a_partner_is_not_paid_twice(gd):
    mark = nova(gd, bomb(label="Combo (Sniper's Mark)", name="Sniper's Mark", is_mark=True, duration=8.))
    assert mark.partner_mana == 0 and mark.mana_throttle_mult < nova(gd).mana_throttle_mult, "a Mark is upkeep already"
    assert nova(gd, bomb(trigger_rate=.2)).partner_mana == 0, "a triggered skill is not cast"
    assert nova(gd, bomb(label="Clear (Frost Bomb)")).partner_mana == 0
    assert nova(gd, bomb(), one_button=True).partner_mana == 0


def test_a_storm_hides_the_time_of_its_partner_but_not_the_mana(gd):
    from poe2_engine.research_search import experiment

    storm = lambda *g: nova(gd, *g, name="Firestorm", skillDuration=6.)
    alone = storm()
    # Officially `rain_bolt_spread` is unverified so partner cast time is still charged.
    assert storm(bomb(mana=0.)).realized_paid_dps < alone.realized_paid_dps
    with experiment({"rain_bolt_spread"}):
        dear = storm(bomb())
        assert storm(bomb(mana=0.)).realized_paid_dps == alone.realized_paid_dps
        assert dear.partner_mana == pytest.approx(90 / 4) and dear.mana_throttle_mult <= alone.mana_throttle_mult
