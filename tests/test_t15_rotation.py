from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import _pick_spirit_gems
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.rotation_optimizer import paid_detonation, rare_rotation_stats, swarm_pack_seconds
from poe2_engine.synergy import candidate_clear_skills, is_one_button_skill


def test_clear_skill_can_start_on_an_empty_map():
    gd = load_game_data(auto_extract=False)
    options = candidate_clear_skills(gd.find_gem("Exsanguinate"), gd, limit=100)
    assert options and all(is_one_button_skill(g)[0] for g in options)
    assert "Detonate Dead" not in {g.name for g in options}


def test_paid_cloud_counts_both_actions_and_charge_cost_once():
    det = load_game_data(auto_extract=False).find_gem("Detonating Arrow")
    base = BuildStats.from_dict({"speed": 2, "effectiveDPS": 200, "manaCost": 10})
    trigger = GroupWitness(2, "Detonator", det.name, speed=3, mana_cost=5,
                           mana_per_second_cost=10, life_cost=1, own_dps=500)
    result = paid_detonation(base, trigger, det)
    assert result.speed == pytest.approx(1 / (0.5 + 1 + 0.6))
    assert result.effective_dps == pytest.approx(100 * result.speed)
    assert result.mana_cost == 31 and result.life_cost == 1
    assert paid_detonation(base, replace(trigger, speed=0), det) is None
    assert paid_detonation(base, replace(trigger, gem_name="Ice Shot"), det) is None
    staged = replace(trigger, max_stages=5, channel_time=1, speed=1)
    assert paid_detonation(base, staged, det, duration=4.026) is None
    assert paid_detonation(base, staged, det, duration=5) is None
    paid = paid_detonation(base, staged, det, duration=6)
    assert paid.speed == pytest.approx(1 / 5.5)
    assert paid.mana_cost == 65 and paid.life_cost == 1


def test_rare_witness_already_includes_the_rotation():
    base = BuildStats.from_dict({"speed": 2, "effectiveDPS": 200, "manaCost": 10})
    rare = rare_rotation_stats(base, None, 0.5, 120)
    assert rare.effective_dps == 120 and rare.mana_cost == base.mana_cost
    assert rare_rotation_stats(base, None, 0.5).effective_dps == 100
    assert base.effective_dps == 200


def test_swarm_spawns_over_time_and_does_not_duplicate_poison_or_full_dps():
    base = BuildStats.from_dict({"activeMinionLimit": 6, "skillCooldown": 0.5,
                                 "minionHitDPS": 80, "effectiveDPS": 100, "minionSpeed": 3})
    assert base.minion_speed == 3
    assert swarm_pack_seconds(base, 0, 100, 100, 2, 8) == 1
    assert swarm_pack_seconds(base, 0, 240, 100, 2, 8) == 1.5
    assert swarm_pack_seconds(base, 3, 600, 100, 2, 8) == 1
    assert swarm_pack_seconds(base, 3, 100, 100, 2, 1) == 1
    assert swarm_pack_seconds(replace(base, full_dps=480), 3, 600, 100, 2, 8) == 3


def test_swarm_spends_spare_spirit_on_defences_without_reviving_minions():
    from poe2_engine.research_search import experiment

    gd = load_game_data(auto_extract=False)
    swarm = gd.find_gem("Ravenous Swarm")
    buffs = _pick_spirit_gems(gd, swarm, max_spirit=120, defense_profile="ci_evasion_es")
    names = [g.name for g in buffs]
    assert "Ghost Dance" in names
    assert "Wind Dancer" not in names and "Convalescence" not in names
    assert not any(n.startswith("Skeletal ") for n in names)
    assert swarm.spirit_cost + sum(g.spirit_cost for g in buffs) <= 120
    with experiment({"wind_dancer_stage_loss", "convalescence_recharge_end"}):
        exp_buffs = _pick_spirit_gems(gd, swarm, max_spirit=120, defense_profile="ci_evasion_es")
        assert [g.name for g in exp_buffs] == ["Ghost Dance", "Wind Dancer", "Convalescence"]
        assert swarm.spirit_cost + sum(g.spirit_cost for g in exp_buffs) <= 120
    solo = _pick_spirit_gems(gd, swarm, max_spirit=90, defense_profile="es_hybrid", one_button=True)
    assert [g.name for g in solo] == ["Time of Need"]
    assert not _pick_spirit_gems(gd, swarm, max_spirit=swarm.spirit_cost)
