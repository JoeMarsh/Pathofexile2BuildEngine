"""Focused unit tests for Batch 7 Hardcore melee survivability scoring (E30)."""

from __future__ import annotations

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.scoring import score_evaluation


def _mk_eval(*, phys_mh: float, ele_mh: float, life_regen: float, life_leech: float, life_cost: float = 0.0) -> EvaluationResult:
    st = BuildStats(
        effective_dps=400_000.0,
        total_dps=400_000.0,
        combined_dps=400_000.0,
        full_dps=400_000.0,
        total_dot_dps=0.0,
        average_damage=266_666.0,
        crit_chance=15.0,
        crit_multiplier=200.0,
        hit_chance=100.0,
        total_ehp=80_000.0,
        life=3300.0,
        energy_shield=0.0,
        mana=800.0,
        mana_unreserved=700.0,
        armour=45_000.0,
        evasion=2_000.0,
        phys_max_hit=phys_mh,
        fire_max_hit=ele_mh,
        cold_max_hit=ele_mh,
        lightning_max_hit=ele_mh,
        min_ele_max_hit=ele_mh,
        chaos_max_hit=11_000.0,
        block_chance=30.0,
        move_speed_mod=1.2,
        fire_res=75.0,
        cold_res=75.0,
        lightning_res=75.0,
        chaos_res=75.0,
        speed=1.5,
        mana_cost=30.0,
        mana_regen=60.0,
        life_cost=life_cost,
        life_regen=life_regen,
        life_leech_rate=life_leech,
        spirit=150.0,
        spirit_unreserved=20.0,
        str_val=220.0,
        dex_val=160.0,
        int_val=160.0,
        req_str=160.0,
        req_dex=150.0,
        req_int=150.0,
    )
    return EvaluationResult(
        ok=True,
        stats=st,
        character_level=95,
        class_name="Duelist",
        ascendancy_name="Master at Arms",
        main_skill_name="Eviscerate",
        used_passives=119,
        used_ascendancy=8,
    )


def test_e30_hc_phys_max_hit_target_clears_stress_threshold():
    gd = load_game_data()
    evis = gd.gems_by_name["Eviscerate"]
    tier = BUDGET_TIERS["endgame"]

    # 5,700 phys max hit clears old 5,625 target but dies to 5,000 raw hit at 80% pool (needs 6,250+)
    fragile = score_evaluation(_mk_eval(phys_mh=5700.0, ele_mh=19500.0, life_regen=40.0, life_leech=140.0), tier, evis, 50.0, playstyle="hardcore")
    tanky = score_evaluation(_mk_eval(phys_mh=6600.0, ele_mh=19500.0, life_regen=40.0, life_leech=140.0), tier, evis, 50.0, playstyle="hardcore")
    assert any("Phys Max Hit" in v for v in fragile.violations)
    assert not any("Phys Max Hit" in v for v in tanky.violations)
    assert tanky.overall > fragile.overall


def test_e30_hc_sustained_recovery_and_net_life_drain_penalized():
    gd = load_game_data()
    evis = gd.gems_by_name["Eviscerate"]
    tier = BUDGET_TIERS["endgame"]

    no_rec = score_evaluation(_mk_eval(phys_mh=6600.0, ele_mh=19500.0, life_regen=10.0, life_leech=0.0), tier, evis, 50.0, playstyle="hardcore")
    good_rec = score_evaluation(_mk_eval(phys_mh=6600.0, ele_mh=19500.0, life_regen=60.0, life_leech=130.0), tier, evis, 50.0, playstyle="hardcore")
    assert any("Low HC Sustained Recovery" in v for v in no_rec.violations)
    assert not any("Low HC Sustained Recovery" in v for v in good_rec.violations)
    assert good_rec.overall > no_rec.overall + 25.0

    # Net-negative life cost (75% funded: 100 rec vs 135 drain) is penalized on HC
    bleed_bm = score_evaluation(_mk_eval(phys_mh=6600.0, ele_mh=19500.0, life_regen=20.0, life_leech=80.0, life_cost=90.0), tier, evis, 50.0, playstyle="hardcore")
    assert bleed_bm.overall < good_rec.overall - 20.0
