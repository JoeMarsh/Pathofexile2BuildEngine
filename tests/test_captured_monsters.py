"""Captured monsters (Spectres and tamed beasts) as patch 1.0.0 pays them. Preview still follows the older rules."""
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker

PRIEST = "Metadata/Monsters/Skeletons/BoneRabble/BoneRabblePriest"      # casts a mortar
GUARD = "Metadata/Monsters/VaalMonsters/Living/VaalGuardMortarLiving"   # attacks, and throws a grenade every 2 s


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    yield instance
    instance.close()


def spectre(worker, monster, level=20, count=1, **extra):
    gem = dict(name="Summon Spectre", level=level, quality=0, count=count, skillMinion=monster)
    result = worker.evaluate_spec(dict(classId=1, ascendancyId=0, level=90, nodes=[], items=[], config={}, mainSocketGroup=1,
                                       skills=[dict(enabled=True, includeInFullDPS=True, gems=[gem], **extra)]))
    assert result.ok, result.error
    return result.stats


def test_level_scaling_reaches_only_the_physical_damage_of_attacks(worker):
    # 1.0.0 notes: Spells lose "approximately 25%" at gem level 10, 55% at 20 and 70% at 30. Damage of one use before:
    for level, spell, left, attack in ((10, 86.28, .75, 16.14), (20, 347.47, .45, 70.44), (30, 1070.85, .30, 425.7)):
        priest, guard = spectre(worker, PRIEST, level), spectre(worker, GUARD, level)
        assert priest.minion_hit_dps / priest.minion_speed / spell == pytest.approx(left, abs=.03), level
        assert guard.minion_hit_dps / guard.minion_speed == pytest.approx(attack, rel=.02), level


def test_a_captured_monster_acts_as_long_as_its_animation(worker):
    # The Priest's spellcast_sword_01 runs 1.866 s, not the 1 s that an empty CastTime leaves.
    assert 1 / spectre(worker, PRIEST).minion_speed == pytest.approx(1.866, rel=.01)
    # A clip shorter than the monster's attack time (1.166 against 1.5 s) earns nothing.
    assert 1 / spectre(worker, GUARD).minion_speed == pytest.approx(1.5, rel=.01)
    # The grenade waits for its cooldown of 2 s as before.
    assert 1 / spectre(worker, GUARD, autoBestMinionSkill=True).minion_speed == pytest.approx(2., rel=.02)


@pytest.mark.parametrize("monster,spirit", [
    ("BloodDrone", 19), ("VaalGuardMortarLiving", 32), ("VaalFlayedSpearFireUltimatium", 39), ("LiquidElementalBlood", 58),
    ("PlagueBringer", 84)])
def test_bind_spectre_costs_the_spirit_of_1_0(worker, monster, spirit):
    # Gem panels of 1.0.0. Preview's formula of patch 0.4 asks 29, 50, 55, 67 and 84.
    monster = next(s.id for s in load_game_data().spectres if s.id.endswith("/" + monster))
    free = [spectre(worker, monster, count=n).spirit_unreserved for n in (1, 2)]
    assert free[0] - free[1] == pytest.approx(spirit, abs=.5)
