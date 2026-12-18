"""Melee setups must be available, chosen on compatible gear and paid exactly once."""
from dataclasses import replace
import xml.etree.ElementTree as ET

import pytest

from poe2_engine.config import PROJECT_ROOT
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import GearPlan
from poe2_engine.melee_discovery import melee_blueprints
from poe2_engine.optimizer import (
    _default_stat_set_for_gem, _pick_utility_skill_groups, resolve_stat_set_conditions_from_groups,
)
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, melee_setup_costs
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.verifier import witness_earned_config


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.mark.parametrize(("name", "dual", "profile", "partner"), [
    ("Cyclone", True, "hit_crit", "Gladiator's Prowess"),
    ("Perforate", False, "bleed", "Bloodied Blade"),
    ("Perforate", False, "hit_crit", "Sand Scour"),
])
def test_stance_discovery_and_solo_replay(gd, name, dual, profile, partner):
    gem = gd.find_gem(name)
    gear = GearPlan([], 0, "Two Hand Sword", "life_armour", offense_profile=profile, dual_wield=dual)
    graph = get_synergy_graph(gd)
    choices = graph.candidate_combo_partners(gem, dual_wield=dual, bleed=profile == "bleed")
    assert choices[0].partner_skill == partner
    assert any(p.partner_skill == "Gladiator's Prowess" for p in choices) == dual
    groups = _pick_utility_skill_groups(gd, gem, gear=gear, offense_profile=profile)
    combo = next(g for g in groups if g["label"].startswith("Combo ("))
    assert combo["gems"][0]["name"] == partner and not combo["includeInFullDPS"]
    assert any(g["label"] == "Clear (Rending Dash)" for g in groups)
    for opts in (dict(one_button=True), dict(allow_auto_combo=False)):
        disabled = _pick_utility_skill_groups(gd, gem, gear=gear, **opts)
        assert not any("[ready_stance]" in g["label"] for g in disabled)
    assert melee_blueprints(gd, gem) and not melee_blueprints(gd, gd.find_gem("Fireball"))


def test_ready_stat_set_requires_active_measured_setup(gd):
    gem = gd.find_gem("Perforate")
    groups = [dict(gems=[dict(name="Sand Scour")])]
    stance = GroupWitness(2, "Combo (Sand Scour)", "Sand Scour", speed=1)
    stats = BuildStats.from_dict(dict(speed=2, effectiveDPS=300))
    for source, one_button, expected in (
        (stance, False, 2), (stance, True, 1),
        (replace(stance, speed=0), False, 1), (replace(stance, label="Clear (Sand Scour)"), False, 1),
    ):
        cfg, _ = witness_earned_config({}, gem, [], groups, stats, [source], one_button, game_data=gd)
        conditions = resolve_stat_set_conditions_from_groups(cfg, groups, game_data=gd)
        assert _default_stat_set_for_gem(gem, **conditions) == expected
        assert _default_stat_set_for_gem(gd.find_gem("Cyclone"), **conditions) == 1
        assert not resolve_stat_set_conditions_from_groups(cfg, [], game_data=gd)["has_ready_stance"]
        assert "bloodSandStance" not in cfg
    paid = evaluate_paid_boss_cycle(gem, [], stats, [stance], gd)
    assert paid.realized_paid_dps == pytest.approx(100)
    assert paid.utility_overhead_frac == 0


def test_channel_pays_one_setup_per_recently_window(gd):
    stats = BuildStats.from_dict(dict(speed=5, effectiveDPS=300, manaPerSecondCost=50))
    stance = GroupWitness(2, "Combo (Sand Scour)", "Sand Scour", speed=1, mana_cost=25, life_cost=5)
    mult, costed = melee_setup_costs(stats, gd.find_gem("Cyclone"), stance, 1, fully_broken=False)
    assert mult == pytest.approx(0.8)
    assert costed.effective_mana_drain_per_sec() == pytest.approx(45)
    assert costed.effective_life_drain_per_sec() == pytest.approx(1)


def test_armour_break_threshold_and_payoff(gd):
    gem = gd.find_gem("Sunder")
    choices = get_synergy_graph(gd).candidate_combo_partners(gem, limit=10)
    assert not any("persistent" in gd.find_gem(c.partner_skill).tags for c in choices)
    groups = _pick_utility_skill_groups(gd, gem)
    combo = next(g for g in groups if g["label"].startswith("Combo ("))
    assert [g["name"] for g in combo["gems"]] == ["Armour Breaker", "Rapid Attacks II", "Armour Demolisher II"]
    assert any(g["label"] == "Clear (Earthshatter)" and not g["includeInFullDPS"] for g in groups)
    stats = BuildStats.from_dict(dict(speed=1, effectiveDPS=1300, canArmourBreak=True))
    opener = GroupWitness.from_dict(dict(index=2, gemName="Armour Breaker", label=combo["label"],
                                         speed=2, hitChance=100, armourBreakPerHit=4918, enemyBaseArmour=8063))
    cfg, duty = witness_earned_config({}, gem, [], groups, stats, [opener], game_data=gd)
    assert cfg["conditionEnemyArmourBroken"] and cfg["conditionEnemySunderedArmour"]
    assert duty.realized_paid_dps == pytest.approx(1300 * 15 / 16)
    _, slower = witness_earned_config({}, gem, [], groups, stats,
                                     [replace(opener, hit_chance=50, armour_break_duration=18.75)], game_data=gd)
    assert slower.realized_paid_dps == pytest.approx(1300 * 18 / 20)
    for witnesses in ([], [replace(opener, speed=0)], [replace(opener, hit_chance=0)],
                      [replace(opener, armour_break_per_hit=0)]):
        cfg, _ = witness_earned_config(cfg, gem, [], groups, stats, witnesses, game_data=gd)
        assert not cfg.get("conditionEnemySunderedArmour") and not cfg.get("conditionEnemyArmourBroken")


def test_import_excludes_off_set_setup_and_remaps_main(monkeypatch):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "scripts"))
    from hc_melee_import import _active_groups
    from types import SimpleNamespace

    root = ET.fromstring("""<PathOfBuilding><Build mainSocketGroup="2"/><Skills><SkillSet>
      <Skill set1="false"><Gem nameSpec="Sand Scour"/></Skill>
      <Skill set1="true"><Gem nameSpec="Perforate"/></Skill>
    </SkillSet></Skills></PathOfBuilding>""")
    boss = SimpleNamespace(active_weapon_set=1, group_witnesses=[
        GroupWitness(1, "", "Sand Scour"), GroupWitness(2, "", "Perforate"),
    ])
    assert [(w.index, w.gem_name) for w in _active_groups(root, boss)] == [(1, "Perforate")]
