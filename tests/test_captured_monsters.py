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


@pytest.mark.parametrize("monster,base_spirit,exp_spirit", [
    ("BloodDrone", 29, 19),
    ("VaalGuardMortarLiving", 50, 32),
    ("VaalFlayedSpearFireUltimatium", 55, 39),
    ("LiquidElementalBlood", 67, 58),
    ("PlagueBringer", 84, 84),
])
def test_bind_spectre_costs_the_spirit_of_1_0(worker, monkeypatch, monster, base_spirit, exp_spirit):
    # Official mode keeps conservative un-discounted Spirit while captured_monster_values is unverified;
    # opening captured_monster_values/spirit applies the 1.0.0 gem-panel curve (19, 32, 39, 58, 84).
    from poe2_engine import official_credit

    monster_id = next(s.id for s in load_game_data().spectres if s.id.endswith("/" + monster))
    off_free = [spectre(worker, monster_id, count=n).spirit_unreserved for n in (1, 2)]
    assert off_free[0] - off_free[1] == pytest.approx(base_spirit, abs=.5)
    real_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda rule, part="", *a, **k: (rule == "captured_monster_values" and part == "spirit") or real_allowed(rule, part, *a, **k),
    )
    exp_free = [spectre(worker, monster_id, count=n).spirit_unreserved for n in (1, 2)]
    assert exp_free[0] - exp_free[1] == pytest.approx(exp_spirit, abs=.5)
    monkeypatch.setattr(official_credit, "allowed", real_allowed)
    # Verify bridge resets back to conservative Official Spirit when closed again.
    reset_free = [spectre(worker, monster_id, count=n).spirit_unreserved for n in (1, 2)]
    assert reset_free[0] - reset_free[1] == pytest.approx(base_spirit, abs=.5)
