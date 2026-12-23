"""Aftershocks of the skills that leave Molten Fissures, as patch 1.0.0 pays them. Preview pays them like the first hit."""
import pytest

from poe2_engine.pob_runtime import PoBWorker

CHANCE = "50% Surpassing chance for Slam Skills to cause an Aftershock"


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    yield instance
    instance.close()


def damage(worker, skill, mods):
    base = "Familial Talisman" if skill in ("Fury of the Mountain", "Molten Crash") else "Massive Greathammer"
    result = worker.evaluate_spec(dict(
        classId=1, ascendancyId=0, level=90, nodes=[], mainSocketGroup=1, config=dict(customMods=mods),
        items=[dict(slot="Weapon 1", raw=f"Rarity: RARE\nTest Weapon\n{base}\n--------\nImplicits: 0\n")],
        skills=[dict(enabled=True, includeInFullDPS=True, gems=[dict(name=skill, level=20, quality=0, count=1)])]))
    assert result.ok, result.error
    return result.stats.total_dps


@pytest.mark.parametrize("skill,share", [
    ("Volcanic Fissure", .30), ("Fury of the Mountain", .30),
    ("Sunder", 1.),          # no Molten Fissures
    ("Molten Crash", 1.)])   # the client gives the 70% less to its fissures alone, and the slam is what is priced
def test_an_aftershock_of_a_molten_fissure_deals_70_percent_less(worker, skill, share):
    assert damage(worker, skill, CHANCE) / damage(worker, skill, "") == pytest.approx(1 + .5 * share, rel=.002)
