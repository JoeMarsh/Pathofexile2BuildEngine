"""Campaign trials must respect local unlocks, gear, resources and actual triggers."""
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import GroupWitness, PoBWorker
from poe2_engine.progression_skills import (
    _available, _can_trigger, _clean, _conditional_clear, _environment, _legal,
    _skill_group, _unique_links, select_stage_skills,
)


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_weapon_and_uncut_access(gd):
    mace = {"Two Hand Mace"}
    shield = {"One Hand Mace", "Shield"}
    for name, gear, unlock in (("Perfect Strike", mace, 14), ("Leap Slam", mace, 22),
                               ("Shield Charge", shield, 6), ("Shield Wall", shield, 22)):
        gem = gd.find_gem(name)
        assert not _available(gd, gem, gear, unlock - 1)
        assert _available(gd, gem, gear, unlock)
    assert not _available(gd, gd.find_gem("Shield Charge"), mace, 40)
    assert not _available(gd, gd.find_gem("Shield Wall"), mace, 40)
    assert not _available(gd, gd.find_gem("Mace Strike"), shield, 40)
    assert _conditional_clear(gd.find_gem("Boneshatter"))


def test_clean_links_respects_tiers_families_and_sockets(gd):
    skill = gd.find_gem("Time of Need")
    links = [gd.find_gem(name) for name in ("Vitality II", "Vitality I", "Clarity I")]
    group = _skill_group(skill, 90, skill.name, links)
    def clean(level, slots):
        test = _clean(gd, deepcopy(group), level, slots)
        return [s["name"] for s in test["gems"][1:]]
    assert clean(31, 2) == ["Vitality I", "Clarity I"]
    assert clean(50, 2) == ["Vitality II", "Clarity I"]
    assert clean(50, 1) == ["Vitality II"]


def test_herald_needs_an_independent_bleeding_hit(gd):
    herald = gd.find_gem("Herald of Blood")
    self_hit = GroupWitness(2, "Spirit", herald.name, is_herald=True, average_damage=50, bleed_chance=100)
    attack = GroupWitness(1, "Main Skill", "Earthquake", average_damage=80)
    assert not _can_trigger(herald, [attack, self_hit])
    attack.bleed_chance = 20
    assert _can_trigger(herald, [attack, self_hit])
    attack.average_damage = 0
    assert not _can_trigger(herald, [attack, self_hit])


def test_ordinary_supports_can_recur_across_groups(gd):
    pair = [gd.find_gem("Concentrated Area"), gd.find_gem("Uul-Netol's Embrace")]
    groups = [_skill_group(gd.find_gem(name), 90, name, pair) for name in ("Shield Wall", "Earthquake")]
    groups.extend(_skill_group(gd.find_gem(name), 90, name, [gd.find_gem("Clarity I")])
                  for name in ("Time of Need", "Magma Barrier"))
    _unique_links(gd, groups)
    assert [len(g["gems"]) for g in groups] == [3, 2, 2, 1]
    assert groups[1]["gems"][1]["name"] == "Concentrated Area"


def test_campaign_does_not_inherit_endgame_toggles():
    spec = dict(config=dict(questAct1=True, resistancePenalty=-10, multiplierRage=30,
                            conditionEnemyArmourFullyBroken=True, conditionLeeching=True))
    assert _environment(spec, 45) == dict(questAct1=True, resistancePenalty=-10,
                                          enemyLevel=45, enemyIsBoss="Boss", purpleFlameStacks=0)
    spec["config"]["purpleFlameStacks"] = 10
    assert _environment(spec, 45)["purpleFlameStacks"] == 0


def test_trial_checks_resources_and_attributes():
    s = SimpleNamespace(spirit_unreserved=0, mana_unreserved=10, mana_cost=10, life=100,
                        life_cost=0, blood_magic=False, has_infernal_flame=False,
                        str_val=10, req_str=10, dex_val=0, req_dex=0, int_val=0, req_int=0)
    ev = SimpleNamespace(ok=True, stats=s)
    assert _legal(ev)
    for field, value in (("spirit_unreserved", -1), ("mana_cost", 11), ("life_cost", 100), ("req_str", 11)):
        test = deepcopy(ev)
        setattr(test.stats, field, value)
        assert not _legal(test)


def test_native_first_act_selects_a_legal_starter_and_boss(gd):
    spec = dict(level=15, classId=6, ascendancyId=0, attributeChoices={}, nodes=[],
                mainSocketGroup=1, activeWeaponSet=1, config={},
                items=[dict(slot="Weapon 1", raw="Rarity: RARE\nTesting\nForge Maul\n"
                            "Implicits: 1\nCrushes Enemies on Hit\n+35 to all Attributes")],
                skills=[_skill_group(gd.find_gem("Perfect Strike"), 15, "Main Skill"),
                        _skill_group(gd.find_gem("Herald of Blood"), 15, "Herald of Blood")])
    before = deepcopy(spec)
    with closing(PoBWorker()) as worker:
        result = select_stage_skills(worker, gd, spec, {}, target=gd.find_gem("Shield Wall"), hardcore=True)
        assert spec == before
        evidence = result["evidence"]
        assert evidence["starter"]["unlockLevel"] == 1
        assert evidence["starter"]["skill"] == evidence["clearSkill"]
        assert evidence["clearScore"] > 0 and evidence["bossDps"] >= evidence["referenceBoss"] > 0
        assert "movement" not in evidence
        assert "Herald of Blood" not in result["stage"]["spiritGems"]
        assert any("no independent trigger" in item for item in evidence["removed"])
        ev = worker.evaluate_spec(dict(result["spec"], includeExports=True))
        assert _legal(ev)
        imported = worker.evaluate_xml(ev.pob_xml)
        assert imported.ok and imported.main_skill_name == result["stage"]["skill"]
        assert imported.stats.effective_dps == pytest.approx(ev.stats.effective_dps)
