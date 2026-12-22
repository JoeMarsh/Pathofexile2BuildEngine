"""Focused regression tests for Batch 4 generic engine and PoB2 Preview fixes (P5-P6, E15-E19)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from poe2_engine.gear import (
    is_rune_allowed_for_slot_kind,
    load_mod_rune_rules,
)
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.rare_affix_optimizer import _scaled_jewel_pools
from poe2_engine.sim import BOSS_PROFILES, run_deterministic_hc_stress_test, simulate_boss_encounter
from poe2_engine.verifier import witness_earned_config


def test_e17_mod_runes_lua_rules_and_focus_legality():
    limited, slot_types = load_mod_rune_rules()
    assert "Soul Core of Ticaba" in limited
    assert "Hedgewitch Assandra's Rune of Wisdom" in limited
    assert len(limited) >= 200
    assert not is_rune_allowed_for_slot_kind("Perfect Iron Rune", "focus")
    assert not is_rune_allowed_for_slot_kind("Atmohua's Soul Core of Retreat", "shield")
    assert is_rune_allowed_for_slot_kind("Atmohua's Soul Core of Retreat", "focus")
    assert is_rune_allowed_for_slot_kind("Owl Idol", "focus")
    assert is_rune_allowed_for_slot_kind("Soul Core of Ticaba", "weapon")


def test_e17_rare_jewel_caps_match_poe2_1_0():
    prefixes, suffixes = _scaled_jewel_pools("endgame")
    assert "12% increased Chaos Damage" in [line for _, line in prefixes]
    assert "12% increased Spell Damage" in [line for _, line in prefixes]
    assert "Damaging Ailments deal damage 6% faster" in [line for _, line in suffixes]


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


def test_e16_life_percent_and_es_cost_drain():
    st = _mk_stats(
        life=3040.0,
        energy_shield=1000.0,
        speed=2.33,
        life_cost=0.0,
        life_percent_cost=8.0,
        es_cost=120.0,
        active_buffs=["Covenant of K'Tash"],
    )
    assert st.effective_life_drain_per_sec() == pytest.approx(3040.0 * 0.08 * 2.33, rel=1e-4)
    assert st.effective_es_drain_per_sec() == pytest.approx(120.0 * 2.33 + 50.0, rel=1e-4)


def test_e19_hc_stress_covenant_es_degen_and_convalescence_gate():
    ci_cov = _mk_stats(
        life=1.0,
        energy_shield=11426.0,
        mana=1200.0,
        mana_unreserved=1200.0,
        fire_res=75.0,
        cold_res=75.0,
        lightning_res=75.0,
        chaos_res=100.0,
        chaos_immune=True,
        phys_max_hit=11427.0,
        min_ele_max_hit=45708.0,
        chaos_max_hit=1e9,
        life_regen=0.0,
        es_regen=0.0,
        es_recharge_rate=2500.0,
        es_recharge_delay=3.45,
        active_buffs=["Covenant of K'Tash", "Convalescence"],
    )
    rep_cov = run_deterministic_hc_stress_test(ci_cov, tier_name="endgame")
    assert not rep_cov.passed
    assert "standing_es_degen" in rep_cov.failed_checks

    # Burst Convalescence alone (0 continuous recovery, es_delay > 2.5s) must NOT unlock natural ES recharge
    # Neither a protected window nor passive recharge can be inferred from the name.
    ci_conv = _mk_stats(
        life=1.0,
        energy_shield=10000.0,
        mana=1200.0,
        mana_unreserved=1200.0,
        fire_res=75.0,
        cold_res=75.0,
        lightning_res=75.0,
        chaos_res=100.0,
        chaos_immune=True,
        phys_max_hit=10001.0,
        min_ele_max_hit=40004.0,
        chaos_max_hit=1e9,
        life_regen=0.0,
        es_regen=0.0,
        es_recharge_rate=1000.0,
        es_recharge_delay=3.45,
        active_buffs=["Convalescence"],
    )
    rep_conv = run_deterministic_hc_stress_test(ci_conv, tier_name="endgame")
    assert not rep_conv.passed
    assert any(c.startswith("weak_reduced_recovery_") for c in rep_conv.failed_checks)

    # Positive control: genuine continuous ES regen >= 50/s unlocks natural ES recharge
    ci_ok = _mk_stats(
        life=1.0,
        energy_shield=10000.0,
        mana=1200.0,
        mana_unreserved=1200.0,
        fire_res=75.0,
        cold_res=75.0,
        lightning_res=75.0,
        chaos_res=100.0,
        chaos_immune=True,
        phys_max_hit=10001.0,
        min_ele_max_hit=40004.0,
        chaos_max_hit=1e9,
        life_regen=0.0,
        es_regen=120.0,
        es_recharge_rate=2000.0,
        es_recharge_delay=3.45,
        active_buffs=["Convalescence"],
    )
    rep_ok = run_deterministic_hc_stress_test(ci_ok, tier_name="endgame")
    assert rep_ok.passed


def test_e18_eclipse_gated_on_stealth_source_and_eldritch_empowerment_wired():
    gem = MagicMock()
    gem.name = "Blade of Night"
    gem.tags = ("attack", "melee")
    st_no_stealth = _mk_stats(energy_shield=5000.0, allocated_asc_notables=["Eldritch Empowerment"])
    sup = MagicMock()
    sup.name = "Eclipse"
    cfg_no, _ = witness_earned_config({}, gem, [], [], st_no_stealth, supports=[sup])
    assert not cfg_no.get("conditionInStealth")
    assert not cfg_no.get("conditionAmbushing")
    assert cfg_no.get("eldritchEmpowermentSacrifice") is True

    # Positive control: real Stealth source allows Eclipse
    st_with_stealth = _mk_stats(energy_shield=5000.0, allocated_asc_notables=["Embrace the Darkness"])
    cfg_yes, _ = witness_earned_config({}, gem, [], [], st_with_stealth, supports=[sup])
    assert cfg_yes.get("conditionInStealth") is True
    assert cfg_yes.get("conditionAmbushing") is True


def test_e18_no_unearned_isolated_leak_in_optimizer():
    gem = MagicMock()
    gem.name = "Wild Protector"
    gem.tags = ("minion",)
    gem.tier = 1
    cfg = infer_earned_config({"enemyIsBoss": "Pinnacle"}, gem, [], [], eval_stats=_mk_stats())
    assert not cfg.get("conditionEnemyIsolated")


def test_p5_p6_and_e15_e16_live_pob_controls():
    """Live PoB2 checks against Preview P5/P6 and engine_bridge E15/E16."""
    repo_root = Path(__file__).resolve().parents[1]
    sc14_spec_path = repo_root / "build/ninja-audit/SC14/781001/accepted/781016.json"
    hc01_spec_path = repo_root / "build/ninja-audit/HC01/791001/accepted/791018.json"
    if not sc14_spec_path.is_file() or not hc01_spec_path.is_file():
        pytest.skip("Frozen audit fixtures not present")

    worker = PoBWorker()
    try:
        # E16: SC14/781016 Exsanguinate reports non-zero life_percent_cost
        sc14 = json.loads(sc14_spec_path.read_text(encoding="utf-8"))
        ev14 = worker.evaluate_spec(sc14["audit_spec"])
        assert ev14.ok
        assert ev14.stats.life_percent_cost >= 5.0
        assert ev14.stats.effective_life_drain_per_sec() > 400.0

        # E15: HC01/791018 ArmourAppliesTo{Fire,Cold,Lightning} exported (>0)
        hc01 = json.loads(hc01_spec_path.read_text(encoding="utf-8"))
        ev01 = worker.evaluate_spec(hc01["audit_spec"])
        assert ev01.ok
        assert ev01.stats.armour_applies_to_ele_pct >= 40.0

        # E16: HC04/797017 Derange reports non-zero es_cost / es_per_second_cost
        hc04_path = repo_root / "build/ninja-audit/HC04/797001/accepted/797017.json"
        if hc04_path.is_file():
            hc04 = json.loads(hc04_path.read_text(encoding="utf-8"))
            ev04 = worker.evaluate_spec(hc04["audit_spec"])
            assert ev04.ok
            assert ev04.stats.es_cost > 0.0
            assert ev04.stats.effective_es_drain_per_sec() > 150.0
    finally:
        worker.close()


def test_e18b_mark_herald_commit_preserves_weighted_choice_dps():
    """E18b: select_mark_herald commit must store rounded choice['dps'] so entry.effective_dps
    matches mark_search.py:386 and verify_recovery_archive.py replay_socket_dps()."""
    trainer_src = (
        Path(__file__).resolve().parents[1] / "src/poe2_engine/trainer.py"
    ).read_text(encoding="utf-8")
    anchor = 'eff_combo_mult = (ver_rep.freeze_duty_cycle.duty_cycle_mult * choice["dps"]'
    idx = trainer_src.find(anchor)
    assert idx != -1
    block = trainer_src[idx : idx + 260]
    assert 'ver_rep.witnessed_effective_dps = choice["dps"]' in block

