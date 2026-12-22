"""Focused regression tests for Batch 5 website-training readiness fixes (E20-E24)."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_rare_jewel
from poe2_engine.optimizer import (
    _pick_spirit_gems,
    _spirit_weapon_compatible,
    _stats_can_elemental_ailment,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.scoring import score_evaluation
from poe2_engine.sim import (
    BOSS_PROFILES,
    BossSimReport,
    _effective_max_life,
    run_deterministic_hc_stress_test,
    simulate_boss_encounter,
    simulate_map_run,
)
from poe2_engine.config import BUDGET_TIERS


def _mk_stats(**overrides) -> BuildStats:
    base = dict(
        effective_dps=1000.0, total_dps=1000.0, combined_dps=1000.0, full_dps=1000.0,
        total_dot_dps=0.0, average_damage=500.0, speed=2.0, crit_chance=10.0,
        crit_multiplier=2.0, hit_chance=100.0, mana_cost=10.0, life=2000.0,
        energy_shield=1000.0, mana=1000.0, spirit=100.0, spirit_unreserved=20.0,
        total_ehp=10000.0, phys_max_hit=5000.0, fire_max_hit=10000.0, cold_max_hit=10000.0,
        lightning_max_hit=10000.0, chaos_max_hit=5000.0, min_ele_max_hit=10000.0,
        fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=75.0,
        armour=1000.0, evasion=1000.0, block_chance=0.0, life_regen=50.0,
        mana_regen=50.0, move_speed_mod=1.0, str_val=100.0, dex_val=100.0,
        int_val=100.0, req_str=50.0, req_dex=50.0, req_int=50.0,
    )
    base.update(overrides)
    return BuildStats(**base)


def test_e20_boss_timeout_reports_zero_deathless_and_preserves_map_survival():
    """0-kill boss timeout must report deathless_rate=0.0 (not 1.0) and survival_rate=1.0 in maps."""
    # Direct BossSimReport post_init guard
    rep_direct = BossSimReport(
        encounter_name="Test", runs=1, kill_rate=0.0, survival_rate=1.0,
        avg_ttk_seconds=120.0, realized_dps=10.0, mana_uptime=1.0,
        one_shot_deaths=0, attrition_deaths=0, boss_score=10.0,
        first_attempt_rate=0.0, deathless_rate=0.0,
    )
    assert rep_direct.deathless_rate == 0.0

    # Tanky 1-DPS build times out without dying
    tank = _mk_stats(
        effective_dps=1.0, total_dps=1.0, combined_dps=1.0, full_dps=1.0,
        life=5000.0, energy_shield=15000.0, life_regen=500.0, es_regen=2000.0,
        phys_max_hit=100000.0, min_ele_max_hit=100000.0, chaos_max_hit=100000.0,
        total_ehp=200000.0,
    )
    from dataclasses import replace
    tiny_timeout = replace(BOSS_PROFILES["pinnacle_boss"], hp=100_000_000.0, timeout_seconds=1.0)
    b_rep = simulate_boss_encounter(tank, tiny_timeout, runs=2, seed=7)
    assert b_rep.kill_rate == 0.0
    assert b_rep.first_attempt_rate == 0.0
    assert b_rep.deathless_rate == 0.0
    assert b_rep.survival_rate == 1.0

    from poe2_engine.sim import MAP_PROFILES
    mp = replace(MAP_PROFILES["waystone_t15_juiced"], num_rares=0, boss_profile=tiny_timeout)
    # Enough damage for the packs, or the run ends there and not at the boss.
    tank = replace(tank, effective_dps=1e6)
    m_rep = simulate_map_run(tank, profile=mp, runs=2, seed=7)
    assert m_rep.completion_rate == 0.0
    assert m_rep.survival_rate == 1.0
    assert m_rep.first_failure_counts["boss_timeout"] == 2
    assert m_rep.first_failure_counts["boss_death"] == 0


def test_e20_life_unreserved_respected_for_beidat_style_reservation():
    reserved = _mk_stats(life=3000.0, life_unreserved=1020.0, energy_shield=0.0, phys_max_hit=1020.0)
    assert _effective_max_life(reserved) == pytest.approx(1020.0)
    unreserved_default = _mk_stats(life=3000.0, life_unreserved=0.0)
    assert _effective_max_life(unreserved_default) == pytest.approx(3000.0)
    hc_res = run_deterministic_hc_stress_test(reserved, tier_name="endgame")
    assert not hc_res.passed


def test_e21_scoring_rejects_unfunded_life_cost_drain_matching_verifier():
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Fragmentation Rounds")
    tier = BUDGET_TIERS["endgame"]
    st_bad = _mk_stats(life=2500.0, life_cost=80.0, speed=2.0, life_regen=0.0, life_leech_rate=0.0, life_on_hit_rate=0.0)
    ev_bad = EvaluationResult(
        ok=True, stats=st_bad, ascendancy_name="Blood Mage", main_skill_name="Fragmentation Rounds",
        character_level=95, class_name="Witch", used_passives=100, used_ascendancy=8,
    )
    sc_bad = score_evaluation(ev_bad, tier, gem, 5.0)
    assert any("Unfunded Life Cost Drain" in v for v in sc_bad.violations)

    # Positive control: funded Life cost (rec >= 0.5 * drain) passes without unfunded violation
    st_ok = _mk_stats(life=2500.0, life_cost=80.0, speed=2.0, life_regen=100.0, life_leech_rate=0.0, life_on_hit_rate=0.0)
    ev_ok = EvaluationResult(
        ok=True, stats=st_ok, ascendancy_name="Blood Mage", main_skill_name="Fragmentation Rounds",
        character_level=95, class_name="Witch", used_passives=100, used_ascendancy=8,
    )
    sc_ok = score_evaluation(ev_ok, tier, gem, 5.0)
    assert not any("Unfunded Life Cost Drain" in v for v in sc_ok.violations)


def test_e22_sapphire_jewel_poe2_1_0_caps():
    gd = load_game_data(auto_extract=False)
    ed = gd.find_gem("Essence Drain")
    fb = gd.find_gem("Fireball")
    raw_ed = synthesize_rare_jewel(ed, "es_hybrid", "endgame", offense_profile="chaos_dot", variant_index=0)
    m_mana = re.search(r"(\d+)% increased Mana Regeneration Rate", raw_ed)
    assert m_mana and 8 <= int(m_mana.group(1)) <= 12
    raw_fb = synthesize_rare_jewel(fb, "es_hybrid", "endgame", offense_profile="ignite", variant_index=0)
    m_es = re.search(r"(\d+)% increased maximum Energy Shield", raw_fb)
    m_ign = re.search(r"(\d+)% increased Ignite Magnitude", raw_fb)
    m_fl = re.search(r"(\d+)% increased Flammability Magnitude", raw_fb)
    m_fa = re.search(r"(\d+)% faster", raw_fb)
    assert m_es and 12 <= int(m_es.group(1)) <= 18
    assert m_ign and 8 <= int(m_ign.group(1)) <= 12
    assert m_fl and 12 <= int(m_fl.group(1)) <= 18
    assert m_fa and 4 <= int(m_fa.group(1)) <= 6


def test_e23_wind_dancer_blocked_on_wand_and_mana_remnants_gated_on_elemental():
    gd = load_game_data(auto_extract=False)
    wd = gd.gems_by_name["Wind Dancer"]
    assert not _spirit_weapon_compatible(wd, "Wand")
    assert not _spirit_weapon_compatible(wd, "Sceptre")
    assert _spirit_weapon_compatible(wd, "Bow")
    assert _spirit_weapon_compatible(wd, "Quarterstaff")

    ed = gd.find_gem("Essence Drain")
    sp_ed = [g.name for g in _pick_spirit_gems(gd, ed, 200, "ci_evasion_es", "balanced", "Wand", offense_profile="chaos_dot")]
    assert "Wind Dancer" not in sp_ed
    assert "Mana Remnants" not in sp_ed

    spark = gd.find_gem("Spark")
    sp_spark = [g.name for g in _pick_spirit_gems(gd, spark, 200, "es_hybrid", "balanced", "Wand", offense_profile="hit_crit")]
    assert "Mana Remnants" in sp_spark
    assert "Wind Dancer" not in sp_spark

    assert not _stats_can_elemental_ailment(_mk_stats(fire_dps=0.0, cold_dps=0.0, lightning_dps=0.0))
    assert _stats_can_elemental_ailment(_mk_stats(cold_dps=500.0))


def test_e24_blood_mage_prior_gates_dead_crit_and_boosts_vitality_siphon():
    src = (Path(__file__).resolve().parents[1] / "src/poe2_engine/tree_optimizer.py").read_text(encoding="utf-8")
    assert 'elif "sunder the flesh" in nlow and zero_live_impact:' in src
    assert 'elif "gore spike" in nlow and zero_live_impact:' in src
    idx = src.find('elif "vitality siphon" in nlow:')
    assert idx != -1
    assert "bonus += 6.0" in src[idx : idx + 80]
