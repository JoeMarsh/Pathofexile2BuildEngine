"""Exposure as patch 1.0.0 describes it, and an aura that only counts near the boss."""
import pytest

from poe2_engine.pob_runtime import PoBWorker

STAFF = "Rarity: RARE\nTest Staff\nChiming Staff\n--------\nImplicits: 0\n"


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    yield instance
    instance.close()


def stats(worker, *gems, **config):
    result = worker.evaluate_spec(dict(
        classId=1, ascendancyId=0, level=90, nodes=[], mainSocketGroup=1, items=[dict(slot="Weapon 1", raw=STAFF)],
        config=dict(enemyLevel=82, enemyFireResist=0, enemyColdResist=0, enemyLightningResist=0, **config),
        skills=[dict(enabled=True, includeInFullDPS=not i, gems=[dict(name=name, level=20, quality=0, count=1)])
                for i, name in enumerate(gems)]))
    assert result.ok, result.error
    return result.stats


@pytest.mark.parametrize("skill,element", [("Fireball", "Fire"), ("Comet", "Cold"), ("Arc", "Lightning")])
def test_exposure_lowers_resistance_by_30_and_half_of_that_on_a_boss(worker, skill, element):
    source = dict(customMods="Inflict Fire, Cold, and Lightning Exposure on Hit")
    exposed = {f"conditionEnemy{element}Exposure": True}
    for boss, gain in (("None", 1.30), ("Pinnacle", 1.15)):
        plain = stats(worker, skill, enemyIsBoss=boss, **source)
        paid = stats(worker, skill, enemyIsBoss=boss, **source, **exposed)
        assert paid.total_dps / plain.total_dps == pytest.approx(gain, rel=.003), boss


def test_overwhelming_presence_waits_for_the_time_a_boss_spends_in_it(worker):
    ask = dict(enemyIsBoss="Pinnacle", customMods="+500 to Spirit")
    alone, aided = stats(worker, "Arc", **ask), stats(worker, "Arc", "Overwhelming Presence", **ask)
    assert aided.shock_chance == pytest.approx(alone.shock_chance), "24% less threshold, but only within 4 metres"
