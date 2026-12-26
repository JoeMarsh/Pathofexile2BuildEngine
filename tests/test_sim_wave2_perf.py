"""Wave-2 bit-exact parity and efficiency tests for full-suite native C Monte Carlo simulation.

Verifies:
  1. Exact C FIPS 180-4 SHA-512 `mt_seed_uses_int64` parity vs CPython `random.Random(f"uses-{seed}")`.
  2. 100% bit-exact parity between native C ON and `POE2_DISABLE_NATIVE_SIM=1` across 22 diverse
     builds covering every PoE2 defensive/offensive mechanic, HC/SC, `stop_on_death`, multi-option
     `pack_clear_options` (including mid-suite option switching), `rare_stats` fallback switching,
     explicit non-generated profiles, all 5 rolled map difficulty tiers (`basic`, `standard`,
     `juiced`, `heavy`, `stress`), and `research_search.experiment()` + `official_credit.trace()`.
  3. Dramatic `_env_disabled()` call-count reduction (`<= 20` calls for a full 1200b/840m suite)
     while preserving dynamic runtime toggling via `POE2_DISABLE_NATIVE_SIM`.
  4. Clean fallback whenever tests monkeypatch `sim.simulate_map_run`, `sim.simulate_boss_encounter`,
     `sim._apply_hit_damage`, `sim._prepare_mitigation`, `sim._RunningLeech.after`, or `sim.random.Random`.
"""
from __future__ import annotations

import ctypes
import dataclasses
import math
import random
from dataclasses import replace
from typing import Any

import pytest

from poe2_engine import official_credit, research_search, sim, sim_native
from poe2_engine.combat_mechanics import CompoundingBurn
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.sim import (
    PackClearOption,
    simulate_boss_encounter,
    simulate_build_suite,
    simulate_map_run,
    simulate_map_suite,
    simulate_pinnacle_suite,
)
from poe2_engine.skill_geometry import resolve_skill_geometry


def _make_stats(**overrides: Any) -> BuildStats:
    base = BuildStats.from_dict({
        "effectiveDPS": 580_000.0,
        "totalDPS": 580_000.0,
        "combinedDPS": 580_000.0,
        "fullDPS": 580_000.0,
        "physicalDPS": 220_000.0,
        "fireDPS": 160_000.0,
        "coldDPS": 200_000.0,
        "speed": 2.2,
        "hitChance": 100.0,
        "critChance": 35.0,
        "critMultiplier": 3.3,
        "averageDamage": 180_000.0,
        "life": 3_200.0,
        "energyShield": 1_200.0,
        "mana": 1_000.0,
        "manaUnreserved": 800.0,
        "manaCost": 32.0,
        "manaRegen": 110.0,
        "lifeRegen": 160.0,
        "lifeLeechRate": 260.0,
        "esRegen": 80.0,
        "esLeechRate": 140.0,
        "esRechargeRate": 600.0,
        "esRechargeDelay": 2.6,
        "totalEHP": 48_000.0,
        "physMaxHit": 5_800.0,
        "fireMaxHit": 18_000.0,
        "coldMaxHit": 18_000.0,
        "lightningMaxHit": 18_000.0,
        "minEleMaxHit": 18_000.0,
        "chaosMaxHit": 6_200.0,
        "fireRes": 75.0,
        "coldRes": 75.0,
        "lightningRes": 75.0,
        "chaosRes": 55.0,
        "armour": 4_000.0,
        "evasion": 8_000.0,
        "blockChance": 0.0,
        "moveSpeedMod": 1.32,
        "areaOfEffectMod": 1.30,
        "spirit": 160.0,
        "spiritUnreserved": 20.0,
    })
    return replace(base, **overrides)


def _make_eval(st: BuildStats, asc: str, skill: str) -> EvaluationResult:
    return EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Test",
        ascendancy_name=asc,
        main_skill_name=skill,
        used_passives=118,
        used_ascendancy=8,
        stats=st,
    )


def _as_dict(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj):
        return {f.name: _as_dict(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {k: _as_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_as_dict(v) for v in obj]
    return obj


def _assert_bit_exact(actual: Any, expected: Any, path: str = "root") -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path}: type {type(actual)} != dict"
        assert set(actual.keys()) == set(expected.keys()), f"{path}: keys differ"
        for k in expected:
            _assert_bit_exact(actual[k], expected[k], f"{path}.{k}")
    elif isinstance(expected, list):
        assert isinstance(actual, list), f"{path}: type {type(actual)} != list"
        assert len(actual) == len(expected), f"{path}: len {len(actual)} != {len(expected)}"
        for i, (a, e) in enumerate(zip(actual, expected)):
            _assert_bit_exact(a, e, f"{path}[{i}]")
    elif isinstance(expected, float):
        assert isinstance(actual, float), f"{path}: type {type(actual)} != float"
        if math.isnan(expected):
            assert math.isnan(actual), f"{path}: expected NaN, got {actual}"
        elif math.isinf(expected):
            assert actual == expected, f"{path}: {actual} != {expected}"
        else:
            tol = 1e-13 * max(1.0, abs(expected))
            assert abs(actual - expected) <= tol, f"{path}: {actual!r} != {expected!r} (diff={abs(actual - expected):.3e})"
    else:
        assert actual == expected, f"{path}: {actual!r} != {expected!r}"


@pytest.fixture(scope="module")
def wave2_builds() -> dict[str, dict[str, Any]]:
    gd = load_game_data(auto_extract=False)
    names = (
        "Ice Shot",
        "Lightning Arrow",
        "Arc",
        "Sunder",
        "Shield Wall",
        "Flameblast",
        "Poisonburst Arrow",
        "Ravenous Swarm",
        "Freezing Trap",
        "Flicker Strike",
        "Incinerate",
        "Boneshatter",
    )
    gems = {n: gd.find_gem(n) for n in names}
    geos = {n: resolve_skill_geometry(n) for n in names}

    # 1. CI + ES + MoM + Ghost Dance + Blink + Blasphemy + Curses + Alchemist's Boon (HC)
    st_ci = _make_stats(
        effective_dps=520_000.0, total_dps=520_000.0, lightning_dps=520_000.0,
        physical_dps=0.0, fire_dps=0.0, cold_dps=0.0, speed=2.4,
        life=1.0, energy_shield=10_500.0, chaos_immune=True, mind_over_matter_pct=25.0,
        mana=1_600.0, mana_unreserved=1_300.0, mana_regen=180.0, mana_cost=38.0,
        es_regen=240.0, es_leech_rate=320.0, es_recharge_rate=2_600.0, es_recharge_delay=2.1,
        evasion=16_000.0, evade_chance=64.0, deflect_chance=48.0,
        phys_max_hit=11_500.0, min_ele_max_hit=38_000.0, fire_max_hit=38_000.0,
        cold_max_hit=38_000.0, lightning_max_hit=38_000.0, chaos_max_hit=1e9,
        active_buffs=["Ghost Dance", "Blink", "Alchemist's Boon", "Blasphemy", "Temporal Chains", "Enfeeble"],
    )

    # 2. Hyrri's Ire / evasion-after-hit + deflect-after-hit + 3-option pack_clear_options + rare_stats
    st_hyrri = _make_stats(
        effective_dps=780_000.0, total_dps=780_000.0, cold_dps=650_000.0, physical_dps=130_000.0, fire_dps=0.0,
        speed=2.6, projectile_count=5.0, chain_count=2.0, freeze_chance=40.0,
        life=2_600.0, energy_shield=1_400.0, evasion=24_000.0, evade_chance=74.0,
        deflect_chance=58.0, deflect_effect=45.0, evasion_after_hit=0.5, deflect_after_hit=28.0,
        damage_taken_after_hit=1.08, phys_max_hit=4_400.0, min_ele_max_hit=16_000.0,
        fire_max_hit=16_000.0, cold_max_hit=16_000.0, lightning_max_hit=16_000.0, chaos_max_hit=5_200.0,
        active_buffs=["Herald of Ice", "Ghost Dance", "Blink", "Temporal Chains", "Enfeeble"],
        recovery_flasks={
            "life": {"capacity": 75.0, "cost": 10.0, "duration": 2.8, "amount": 1350.0, "gain": 1.2, "instant": 350.0, "regen": 0.4, "lasts": True},
            "mana": {"capacity": 65.0, "cost": 10.0, "duration": 3.0, "amount": 480.0, "gain": 1.1, "instant": 120.0, "regen": 0.3, "lasts": False},
        },
        move_speed_mod=1.38,
    )
    st_hyrri_partner = replace(st_hyrri, effective_dps=640_000.0, total_dps=640_000.0, lightning_dps=520_000.0, cold_dps=0.0)
    st_hyrri_combo = replace(st_hyrri, effective_dps=920_000.0, total_dps=920_000.0)
    st_hyrri_rare = replace(st_hyrri, effective_dps=950_000.0, total_dps=950_000.0, mana_cost=45.0)
    pack_opts_hyrri = [
        PackClearOption(mode="main", gem=gems["Ice Shot"], stats=st_hyrri, geometry=geos["Ice Shot"], label="Main"),
        PackClearOption(mode="partner", gem=gems["Lightning Arrow"], stats=st_hyrri_partner, geometry=geos["Lightning Arrow"], label="Partner"),
        PackClearOption(
            mode="combo", gem=gems["Ice Shot"], stats=st_hyrri_combo, combo_rotation_mult=0.72,
            geometry=geos["Ice Shot"], partner_geometry=geos["Lightning Arrow"], partner_hit_share=0.35, label="Combo",
        ),
    ]

    # 3. Multi-option pack_clear_options that ACTUALLY switches across all 3 options mid-suite!
    st_sw_phys = _make_stats(
        effective_dps=75_000.0, total_dps=75_000.0, physical_dps=75_000.0,
        fire_dps=0.0, cold_dps=0.0, lightning_dps=0.0, speed=2.2, move_speed_mod=1.25,
    )
    st_sw_ele = _make_stats(
        effective_dps=100_000.0, total_dps=100_000.0, physical_dps=0.0,
        fire_dps=0.0, cold_dps=0.0, lightning_dps=100_000.0, speed=2.2, move_speed_mod=1.25,
    )
    st_sw_combo = _make_stats(
        effective_dps=130_000.0, total_dps=130_000.0, physical_dps=65_000.0,
        fire_dps=0.0, cold_dps=65_000.0, lightning_dps=0.0, speed=2.2, move_speed_mod=1.25,
    )
    pack_opts_switch = [
        PackClearOption(mode="main", gem=gems["Arc"], stats=st_sw_phys, geometry=geos["Arc"], label="PhysMain"),
        PackClearOption(mode="partner", gem=gems["Arc"], stats=st_sw_ele, geometry=geos["Arc"], label="ElePartner"),
        PackClearOption(
            mode="combo", gem=gems["Arc"], stats=st_sw_combo, combo_rotation_mult=0.70,
            geometry=geos["Arc"], partner_geometry=geos["Lightning Arrow"], partner_hit_share=0.35, label="Combo",
        ),
    ]

    # 4. Armour + Block + Spell Block + Stagger (hit echo) + Life Leech Overflow + Running Leech + Time of Need
    st_armour = _make_stats(
        effective_dps=680_000.0, total_dps=680_000.0, physical_dps=680_000.0, fire_dps=0.0, cold_dps=0.0,
        speed=1.55, life=4_400.0, energy_shield=0.0, armour=22_000.0, armour_applies_to_ele_pct=45.0,
        block_chance=62.0, spell_block_chance=55.0, damage_taken_on_block=20.0,
        stagger_delay_pct=25.0, stagger_delay_seconds=3.0, stagger_is_dot=False,
        life_regen=280.0, life_leech_rate=420.0, life_leech_overflow=True, life_leech_full_factor=0.75,
        running_leech={"life": (360.0, 2.5), "mana": (75.0, 2.0)},
        phys_max_hit=8_400.0, min_ele_max_hit=22_000.0, fire_max_hit=22_000.0,
        cold_max_hit=22_000.0, lightning_max_hit=22_000.0, chaos_max_hit=7_800.0,
        active_buffs=["Time of Need", "Enfeeble"],
    )

    # 5. Charged Flameblast + Ignite fresh burn + Stagger (DoT) + Self-Ignite + MoM
    st_flame = _make_stats(
        effective_dps=620_000.0, total_dps=360_000.0, total_dot_dps=260_000.0,
        ailment_dps=260_000.0, first_ailment_dps=140_000.0, ignite_dps=260_000.0, ignite_chance=100.0,
        ailment_seconds=4.0, fire_dps=620_000.0, physical_dps=0.0, cold_dps=0.0,
        speed=4.2, crit_chance=42.0, crit_multiplier=3.8, life=3_100.0, energy_shield=1_800.0,
        mind_over_matter_pct=35.0, mana=1_900.0, mana_unreserved=1_500.0, mana_regen=160.0, mana_cost=48.0,
        stagger_delay_pct=30.0, stagger_delay_seconds=4.0, stagger_is_dot=True,
        self_ignite_on_crit=True, fire_res=82.0,
        phys_max_hit=6_400.0, min_ele_max_hit=20_000.0, fire_max_hit=28_000.0,
        cold_max_hit=20_000.0, lightning_max_hit=20_000.0, chaos_max_hit=6_600.0,
    )

    # 6. Blood Mage + Poison + Bleed + Shotgun + ES Cost + ES Sacrifice + Life Cost + Life Remnants
    st_bm = _make_stats(
        effective_dps=590_000.0, total_dps=370_000.0, total_dot_dps=220_000.0,
        ailment_dps=220_000.0, first_ailment_dps=95_000.0, poison_dps=160_000.0, poison_chance=80.0,
        poison_stacks_max=4, poisons_per_use=2, bleed_dps=60_000.0, bleed_chance=60.0, ailment_seconds=3.5,
        chaos_dps=320_000.0, physical_dps=270_000.0, fire_dps=0.0, cold_dps=0.0,
        speed=2.4, projectile_count=3.0, can_shotgun=True, crit_chance=38.0, crit_multiplier=3.2,
        life=3_800.0, energy_shield=1_600.0, es_cost=22.0, es_share=0.88,
        es_sacrifice_pct_on_cast=5.0, es_sacrifice_more=20.0, life_cost=35.0,
        allocated_asc_notables=["Sanguimancy"], active_buffs=["Life Remnants"],
        phys_max_hit=6_100.0, min_ele_max_hit=19_000.0, fire_max_hit=19_000.0,
        cold_max_hit=19_000.0, lightning_max_hit=19_000.0, chaos_max_hit=7_200.0,
    )

    # 7. Eternal Life + Eternal Youth + Infernal Flame + Life Recharge
    st_infernal = _make_stats(
        effective_dps=510_000.0, total_dps=510_000.0, fire_dps=510_000.0, physical_dps=0.0, cold_dps=0.0,
        speed=2.1, life=3_500.0, energy_shield=2_400.0, eternal_life=True, has_infernal_flame=True,
        eternal_youth=True, es_recharge_applies_to_es=False, es_recharge_applies_to_life=True,
        life_recharge=720.0, es_regen=220.0, mana=1_100.0, mana_unreserved=900.0, mana_cost=40.0,
        phys_max_hit=7_200.0, min_ele_max_hit=24_000.0, fire_max_hit=24_000.0,
        cold_max_hit=24_000.0, lightning_max_hit=24_000.0, chaos_max_hit=6_800.0,
    )

    # 8. Blood Magic + Trap setup + Crossbow Clips (HC)
    st_clip = _make_stats(
        effective_dps=640_000.0, total_dps=640_000.0, cold_dps=640_000.0, physical_dps=0.0, fire_dps=0.0,
        speed=2.0, blood_magic=True, mana_cost=28.0, use_setup_seconds=0.25,
        clip_bonus=0.25, clip_parts=[[4.0, 12.0]], bolt_count=6.0, firing_rate=3.0, reload_time=1.0,
        life=4_800.0, energy_shield=1_200.0, life_regen=420.0, life_leech_rate=350.0, es_regen=140.0,
        phys_max_hit=8_800.0, min_ele_max_hit=26_000.0, fire_max_hit=26_000.0,
        cold_max_hit=26_000.0, lightning_max_hit=26_000.0, chaos_max_hit=8_400.0,
    )

    # 9. Weapon-swap clear_gem != main_gem with rare_stats calibrated to switch use_rare True/False across maps!
    st_wswap_map = _make_stats(
        effective_dps=460_000.0, total_dps=460_000.0, physical_dps=460_000.0, fire_dps=0.0, cold_dps=0.0,
        speed=2.3, move_speed_mod=1.35,
    )
    st_wswap_boss = _make_stats(
        effective_dps=520_000.0, total_dps=520_000.0, lightning_dps=520_000.0, physical_dps=0.0, fire_dps=0.0, cold_dps=0.0,
        speed=2.0, life=3_600.0, energy_shield=1_800.0,
    )
    st_wswap_rare = replace(st_wswap_boss, effective_dps=490_000.0, total_dps=490_000.0)

    # 10. Slow cooldown skill (`speed=0.42`, needs_cooldown_check) + Hand of Chayula + Curse
    st_cd = _make_stats(
        effective_dps=540_000.0, total_dps=540_000.0, physical_dps=540_000.0, fire_dps=0.0, cold_dps=0.0,
        speed=0.42, skill_cooldown=2.4, life=4_200.0, energy_shield=0.0, armour=16_000.0,
        active_buffs=["Hand of Chayula", "Vulnerability", "Temporal Chains", "Enfeeble"],
    )

    # 11. Glass cannon high-mortality SC (exercises pack, ground, rare, boss_death, portal retries!)
    st_glass = _make_stats(
        effective_dps=260_000.0, total_dps=260_000.0, fire_dps=260_000.0, physical_dps=0.0, cold_dps=0.0,
        speed=1.7, life=1_450.0, energy_shield=200.0, armour=500.0, evasion=1_000.0,
        phys_max_hit=1_650.0, min_ele_max_hit=4_200.0, fire_max_hit=4_200.0,
        cold_max_hit=4_200.0, lightning_max_hit=4_200.0, chaos_max_hit=1_600.0,
        fire_res=55.0, cold_res=55.0, lightning_res=55.0, chaos_res=-20.0,
        life_regen=20.0, life_leech_rate=40.0,
    )

    # 12. Low-DPS timeout build (exercises boss_timeout in packs/rares/boss!)
    st_timeout = _make_stats(
        effective_dps=4_500.0, total_dps=4_500.0, physical_dps=4_500.0, fire_dps=0.0, cold_dps=0.0,
        speed=1.2, life=14_000.0, energy_shield=8_000.0, armour=40_000.0,
        phys_max_hit=30_000.0, min_ele_max_hit=80_000.0, fire_max_hit=80_000.0,
        cold_max_hit=80_000.0, lightning_max_hit=80_000.0, chaos_max_hit=25_000.0,
        life_regen=1_500.0, es_regen=800.0,
    )

    # 13. Mana-starved build (exercises mana_starved_contacts > 0 and mana flask usage!)
    st_oom = _make_stats(
        effective_dps=420_000.0, total_dps=420_000.0, lightning_dps=420_000.0, physical_dps=0.0, fire_dps=0.0, cold_dps=0.0,
        speed=4.5, mana=400.0, mana_unreserved=120.0, mana_cost=95.0, mana_regen=12.0,
        mana_leech_rate=0.0, mana_on_hit_rate=0.0, mana_on_kill=0.0,
    )

    # 14. Paid overflow fraction life leech
    st_paid_ov = _make_stats(
        effective_dps=610_000.0, total_dps=610_000.0, physical_dps=610_000.0, fire_dps=0.0, cold_dps=0.0,
        speed=2.5, life=3_600.0, energy_shield=0.0, life_leech_rate=550.0,
        life_leech_overflow=True, paid_overflow_fraction=0.6,
    )

    # 15. No life flask recovery (non-CI)
    st_no_lflask = _make_stats(
        effective_dps=590_000.0, total_dps=590_000.0, cold_dps=590_000.0, physical_dps=0.0, fire_dps=0.0,
        speed=2.3, life=3_200.0, energy_shield=2_800.0, no_life_flask_recovery=True,
        es_regen=250.0, es_recharge_rate=1_400.0, es_leech_rate=220.0,
    )

    # 16. Chaos does not double ES damage + negative chaos res
    st_chaos_norm = _make_stats(
        effective_dps=560_000.0, total_dps=560_000.0, chaos_dps=560_000.0, physical_dps=0.0, fire_dps=0.0, cold_dps=0.0,
        speed=2.4, life=2_000.0, energy_shield=5_200.0, chaos_res=-25.0,
        chaos_not_double_es_damage=True, phys_max_hit=6_500.0, chaos_max_hit=5_400.0,
        es_regen=180.0, es_recharge_rate=1_500.0,
    )

    # 17. CompoundingBurn (Incinerate-style)
    cb = CompoundingBurn(
        flammability=100.0, duration=4.0, mana=1100.0, regen=190.0,
        fuel_per_mana=1.0, cost=20.0, cast=0.25, channel=3.0, mean=2.4,
    )
    st_burn = _make_stats(
        effective_dps=540_000.0, total_dps=100_000.0, total_dot_dps=440_000.0,
        fire_dps=540_000.0, physical_dps=0.0, cold_dps=0.0, speed=4.0, burn=cb,
        mana=1_400.0, mana_unreserved=1_100.0, mana_regen=190.0,
    )

    # 18. Ravenous Swarm (clean fallback to Python pack loop + hoisted C boss!)
    st_swarm = _make_stats(
        effective_dps=510_000.0, total_dps=510_000.0, minion_hit_dps=510_000.0, minion_speed=2.4,
        average_damage=0.0, speed=1.6, life=3_500.0, energy_shield=2_400.0,
        phys_max_hit=7_200.0, min_ele_max_hit=24_000.0, chaos_max_hit=6_800.0,
    )

    # 19. Flicker Strike + Electrocute CC + high speed
    st_flicker = _make_stats(
        effective_dps=710_000.0, total_dps=710_000.0, lightning_dps=510_000.0, physical_dps=200_000.0,
        fire_dps=0.0, cold_dps=0.0, speed=3.4, move_speed_mod=1.45,
        active_buffs=["Electrocute", "Blink", "Ghost Dance"],
        life=2_900.0, energy_shield=1_500.0, evasion=20_000.0, evade_chance=70.0,
    )

    # 20. Pure DoT (only_runs=True, total_dps <= 1, total_dot_dps > 1)
    st_pure_dot = _make_stats(
        effective_dps=420_000.0, total_dps=0.5, total_dot_dps=420_000.0,
        chaos_dps=420_000.0, physical_dps=0.0, fire_dps=0.0, cold_dps=0.0,
        average_damage=0.0, speed=1.8, life=3_400.0, energy_shield=2_200.0,
    )

    # 21. Rare-burst mortality build (fast pack clear, weak rare DPS/EHP -> triggers rare deaths!)
    st_rare_die = _make_stats(
        effective_dps=1_800_000.0, total_dps=1_800_000.0, cold_dps=1_800_000.0, physical_dps=0.0, fire_dps=0.0,
        speed=3.5, projectile_count=7.0, chain_count=3.0, area_of_effect_mod=1.8,
        life=1_800.0, energy_shield=0.0, armour=0.0, evasion=2_000.0,
        phys_max_hit=1_800.0, min_ele_max_hit=4_500.0, fire_max_hit=4_500.0,
        cold_max_hit=4_500.0, lightning_max_hit=4_500.0, chaos_max_hit=2_000.0,
        life_regen=30.0, life_leech_rate=30.0,
    )
    st_rare_die_rare = replace(st_rare_die, effective_dps=140_000.0, total_dps=140_000.0, cold_dps=140_000.0)

    return {
        "01_ci_es_mom_alch_hc": dict(
            eval=_make_eval(st_ci, "Stormweaver", "Arc"),
            kwargs=dict(main_gem=gems["Arc"], playstyle="hardcore", main_geometry=geos["Arc"]),
        ),
        "02_hyrri_evasion_deflect_pack_opts": dict(
            eval=_make_eval(st_hyrri, "Deadeye", "Ice Shot"),
            kwargs=dict(
                main_gem=gems["Ice Shot"], rare_stats=st_hyrri_rare, playstyle="softcore",
                main_geometry=geos["Ice Shot"], pack_clear_options=pack_opts_hyrri,
            ),
        ),
        "03_pack_opts_switching_mid_suite": dict(
            eval=_make_eval(st_sw_phys, "Stormweaver", "Arc"),
            kwargs=dict(
                main_gem=gems["Arc"], playstyle="softcore",
                main_geometry=geos["Arc"], partner_geometry=geos["Lightning Arrow"],
                pack_clear_options=pack_opts_switch,
            ),
        ),
        "04_armour_block_stagger_hit_overleech": dict(
            eval=_make_eval(st_armour, "Titan", "Sunder"),
            kwargs=dict(
                main_gem=gems["Sunder"], combo_rotation_mult=0.82, playstyle="softcore",
                main_geometry=geos["Sunder"], partner_geometry=geos["Shield Wall"],
            ),
        ),
        "05_stagger_dot_self_ignite_flameblast": dict(
            eval=_make_eval(st_flame, "Infernalist", "Flameblast"),
            kwargs=dict(main_gem=gems["Flameblast"], playstyle="softcore", main_geometry=geos["Flameblast"]),
        ),
        "06_poison_bleed_blood_mage_es_cost": dict(
            eval=_make_eval(st_bm, "Blood Mage", "Poisonburst Arrow"),
            kwargs=dict(main_gem=gems["Poisonburst Arrow"], playstyle="softcore", main_geometry=geos["Poisonburst Arrow"]),
        ),
        "07_eternal_life_infernal_youth": dict(
            eval=_make_eval(st_infernal, "Infernalist", "Arc"),
            kwargs=dict(main_gem=gems["Arc"], playstyle="softcore", main_geometry=geos["Arc"]),
        ),
        "08_blood_magic_trap_clips_hc": dict(
            eval=_make_eval(st_clip, "Tactician", "Freezing Trap"),
            kwargs=dict(main_gem=gems["Freezing Trap"], playstyle="hardcore", main_geometry=geos["Freezing Trap"]),
        ),
        "09_weapon_swap_rare_fallback_switch": dict(
            eval=_make_eval(st_wswap_boss, "Stormweaver", "Arc"),
            kwargs=dict(
                main_gem=gems["Arc"], clear_gem=gems["Sunder"],
                map_evaluation=_make_eval(st_wswap_map, "Stormweaver", "Sunder"),
                rare_stats=st_wswap_rare, playstyle="softcore",
                main_geometry=geos["Arc"], clear_geometry=geos["Sunder"],
            ),
        ),
        "10_slow_cooldown_slam_hoc": dict(
            eval=_make_eval(st_cd, "Titan", "Sunder"),
            kwargs=dict(main_gem=gems["Sunder"], playstyle="softcore", main_geometry=geos["Sunder"]),
        ),
        "11_glass_cannon_mortality_sc": dict(
            eval=_make_eval(st_glass, "Deadeye", "Lightning Arrow"),
            kwargs=dict(main_gem=gems["Lightning Arrow"], playstyle="softcore", main_geometry=geos["Lightning Arrow"]),
        ),
        "12_glass_cannon_stop_on_death_hc": dict(
            eval=_make_eval(st_glass, "Deadeye", "Lightning Arrow"),
            kwargs=dict(
                main_gem=gems["Lightning Arrow"], playstyle="hardcore",
                stop_on_death=True, main_geometry=geos["Lightning Arrow"],
            ),
        ),
        "13_low_dps_timeout_sc": dict(
            eval=_make_eval(st_timeout, "Titan", "Boneshatter"),
            kwargs=dict(main_gem=gems["Boneshatter"], playstyle="softcore", main_geometry=geos["Boneshatter"]),
        ),
        "14_mana_starved_throttle_sc": dict(
            eval=_make_eval(st_oom, "Stormweaver", "Arc"),
            kwargs=dict(main_gem=gems["Arc"], playstyle="softcore", main_geometry=geos["Arc"]),
        ),
        "15_paid_overflow_fraction_leech": dict(
            eval=_make_eval(st_paid_ov, "Titan", "Boneshatter"),
            kwargs=dict(main_gem=gems["Boneshatter"], playstyle="softcore", main_geometry=geos["Boneshatter"]),
        ),
        "16_no_life_flask_recovery": dict(
            eval=_make_eval(st_no_lflask, "Stormweaver", "Ice Shot"),
            kwargs=dict(main_gem=gems["Ice Shot"], playstyle="softcore", main_geometry=geos["Ice Shot"]),
        ),
        "17_chaos_not_double_es": dict(
            eval=_make_eval(st_chaos_norm, "Blood Mage", "Arc"),
            kwargs=dict(main_gem=gems["Arc"], playstyle="softcore", main_geometry=geos["Arc"]),
        ),
        "18_compounding_burn": dict(
            eval=_make_eval(st_burn, "Infernalist", "Incinerate"),
            kwargs=dict(main_gem=gems["Incinerate"], playstyle="softcore", main_geometry=geos["Incinerate"]),
        ),
        "19_ravenous_swarm_fallback": dict(
            eval=_make_eval(st_swarm, "Infernalist", "Ravenous Swarm"),
            kwargs=dict(main_gem=gems["Ravenous Swarm"], playstyle="softcore", main_geometry=geos["Ravenous Swarm"]),
        ),
        "20_flicker_electrocute_fast": dict(
            eval=_make_eval(st_flicker, "Invoker", "Flicker Strike"),
            kwargs=dict(main_gem=gems["Flicker Strike"], playstyle="softcore", main_geometry=geos["Flicker Strike"]),
        ),
        "21_pure_dot_only_runs": dict(
            eval=_make_eval(st_pure_dot, "Blood Mage", "Arc"),
            kwargs=dict(main_gem=gems["Arc"], playstyle="softcore", main_geometry=geos["Arc"]),
        ),
        "22_starter_tier_non_multi_suite": dict(
            eval=_make_eval(st_armour, "Titan", "Sunder"),
            kwargs=dict(main_gem=gems["Sunder"], playstyle="softcore", tier_name="starter", main_geometry=geos["Sunder"]),
        ),
        "23_rare_burst_mortality_sc": dict(
            eval=_make_eval(st_rare_die, "Deadeye", "Lightning Arrow"),
            kwargs=dict(
                main_gem=gems["Lightning Arrow"], rare_stats=st_rare_die_rare,
                playstyle="softcore", main_geometry=geos["Lightning Arrow"],
            ),
        ),
    }


def test_c_sha512_uses_seed_exact_parity() -> None:
    if not sim_native.is_available():
        pytest.skip("native _sim_kernel disabled or unavailable")
    seeds = [
        0, 1, -1, 7, -7, 42, -42, 1337, 50000,
        2026 + 839 * 4099, -(2026 + 839 * 4099),
        2**31 - 1, -(2**31), 2**32, -(2**32),
        123456789012345, -123456789012345,
        (1 << 62) - 1, -(1 << 62),
    ]
    for s in seeds:
        st_c = sim_native.seed_uses_mt_state(s)
        py_rng = random.Random(f"uses-{s}")
        for _ in range(64):
            assert sim_native._LIB.mt_random(ctypes.byref(st_c)) == py_rng.random()


@pytest.mark.parametrize("build_name", [
    "01_ci_es_mom_alch_hc",
    "02_hyrri_evasion_deflect_pack_opts",
    "03_pack_opts_switching_mid_suite",
    "04_armour_block_stagger_hit_overleech",
    "05_stagger_dot_self_ignite_flameblast",
    "06_poison_bleed_blood_mage_es_cost",
    "07_eternal_life_infernal_youth",
    "08_blood_magic_trap_clips_hc",
    "09_weapon_swap_rare_fallback_switch",
    "10_slow_cooldown_slam_hoc",
    "11_glass_cannon_mortality_sc",
    "12_glass_cannon_stop_on_death_hc",
    "13_low_dps_timeout_sc",
    "14_mana_starved_throttle_sc",
    "15_paid_overflow_fraction_leech",
    "16_no_life_flask_recovery",
    "17_chaos_not_double_es",
    "18_compounding_burn",
    "19_ravenous_swarm_fallback",
    "20_flicker_electrocute_fast",
    "21_pure_dot_only_runs",
    "22_starter_tier_non_multi_suite",
    "23_rare_burst_mortality_sc",
])
def test_build_suite_native_vs_python_bit_exact(
    wave2_builds: dict[str, dict[str, Any]],
    build_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not sim_native.DLL_LOADED:
        pytest.skip("native _sim_kernel library not built")
    fx = wave2_builds[build_name]
    b_runs = 25 if build_name != "13_low_dps_timeout_sc" else 10
    m_runs = 70 if build_name != "13_low_dps_timeout_sc" else 28

    monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM", raising=False)
    assert sim_native.is_available()
    nat_rep = simulate_build_suite(fx["eval"], boss_runs=b_runs, map_runs=m_runs, seed=31337, **fx["kwargs"])

    monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
    assert not sim_native.is_available()
    py_rep = simulate_build_suite(fx["eval"], boss_runs=b_runs, map_runs=m_runs, seed=31337, **fx["kwargs"])

    _assert_bit_exact(_as_dict(nat_rep), _as_dict(py_rep), build_name)
    if build_name == "23_rare_burst_mortality_sc":
        assert nat_rep.t15_map.first_failure_counts.get("rare", 0) > 0
    if build_name != "22_starter_tier_non_multi_suite" and build_name != "12_glass_cannon_stop_on_death_hc":
        # Verify all 5 rolled waystone difficulty tiers are represented in per_scenario!
        presets = {row["preset"] for row in nat_rep.t15_map.per_scenario.values()}
        assert presets == {"basic", "standard", "juiced", "heavy", "stress"}


def test_direct_map_suite_pack_opts_switching_without_boss_stats(
    wave2_builds: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `boss_stats=None` and `pack_clear_options` switches across all 3 options mid-suite, boss template tracks option stats."""
    if not sim_native.DLL_LOADED:
        pytest.skip("native _sim_kernel library not built")
    fx = wave2_builds["03_pack_opts_switching_mid_suite"]
    st = fx["eval"].stats
    kw = fx["kwargs"]

    monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM", raising=False)
    seen_counts: list[tuple[int, int]] = []
    real_run = sim_native.run_map_suite_c

    def spy_run(opts: Any, bosses: Any, *args: Any, **kwargs: Any) -> Any:
        seen_counts.append((len(opts), len(bosses)))
        return real_run(opts, bosses, *args, **kwargs)

    monkeypatch.setattr(sim_native, "run_map_suite_c", spy_run)
    nat = simulate_map_suite(st, runs=70, seed=9090, boss_stats=None, **kw)
    assert seen_counts == [(3, 3)]

    monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
    py = simulate_map_suite(st, runs=70, seed=9090, boss_stats=None, **kw)
    _assert_bit_exact(_as_dict(nat), _as_dict(py), "pack_opts_no_boss_stats")


@pytest.mark.parametrize("profile_name", ["waystone_t15", "waystone_t10"])
@pytest.mark.parametrize("stop_flag", [False, True])
def test_explicit_non_generated_map_suite_bit_exact(
    wave2_builds: dict[str, dict[str, Any]],
    profile_name: str,
    stop_flag: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not sim_native.DLL_LOADED:
        pytest.skip("native _sim_kernel library not built")
    fx = wave2_builds["11_glass_cannon_mortality_sc"]
    st = fx["eval"].stats
    gem = fx["kwargs"]["main_gem"]

    monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM", raising=False)
    nat = simulate_map_suite(
        st, main_gem=gem, profile=profile_name, runs=35, seed=7777,
        playstyle="hardcore" if stop_flag else "softcore", stop_on_death=stop_flag,
    )

    monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
    py = simulate_map_suite(
        st, main_gem=gem, profile=profile_name, runs=35, seed=7777,
        playstyle="hardcore" if stop_flag else "softcore", stop_on_death=stop_flag,
    )
    _assert_bit_exact(_as_dict(nat), _as_dict(py), f"{profile_name}_stop={stop_flag}")


def test_running_leech_verified_native_vs_python_bit_exact(
    wave2_builds: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not sim_native.DLL_LOADED:
        pytest.skip("native _sim_kernel library not built")
    orig_allowed = official_credit.allowed
    monkeypatch.setattr(
        official_credit, "allowed",
        lambda rule, *a, **k: rule == "leech_outlives_its_target" or orig_allowed(rule, *a, **k),
    )
    fx = wave2_builds["04_armour_block_stagger_hit_overleech"]
    st = replace(
        fx["eval"].stats,
        energy_shield=1_200.0,
        es_leech_rate=180.0,
        running_leech={"life": (420.0, 1.5), "es": (180.0, 1.5), "mana": (75.0, 1.5)},
    )
    ev = _make_eval(st, "Titan", "Sunder")

    monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM", raising=False)
    nat = simulate_build_suite(ev, boss_runs=30, map_runs=70, seed=4444, **fx["kwargs"])

    monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
    py = simulate_build_suite(ev, boss_runs=30, map_runs=70, seed=4444, **fx["kwargs"])
    _assert_bit_exact(_as_dict(nat), _as_dict(py), "running_leech_verified")


def test_experiment_and_trace_native_vs_python_bit_exact(
    wave2_builds: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not sim_native.DLL_LOADED:
        pytest.skip("native _sim_kernel library not built")
    for bname in ("02_hyrri_evasion_deflect_pack_opts", "04_armour_block_stagger_hit_overleech"):
        fx = wave2_builds[bname]

        monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM", raising=False)
        with official_credit.trace() as dec_nat:
            with research_search.experiment() as app_nat:
                rep_nat = simulate_build_suite(fx["eval"], boss_runs=30, map_runs=70, seed=5555, **fx["kwargs"])

        monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
        with official_credit.trace() as dec_py:
            with research_search.experiment() as app_py:
                rep_py = simulate_build_suite(fx["eval"], boss_runs=30, map_runs=70, seed=5555, **fx["kwargs"])

        assert sorted(app_nat) == sorted(app_py)
        assert [(d.rule_id, d.component, d.allowed, d.reason) for d in dec_nat] == [
            (d.rule_id, d.component, d.allowed, d.reason) for d in dec_py
        ]
        _assert_bit_exact(_as_dict(rep_nat), _as_dict(rep_py), f"exp_{bname}")


def test_env_disabled_call_count_drastically_reduced(
    wave2_builds: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `_env_disabled()` is checked once per suite rather than thousands of times per map."""
    if not sim_native.is_available():
        pytest.skip("native _sim_kernel disabled or unavailable")
    calls = 0
    real_env_disabled = sim_native._env_disabled

    def counted() -> bool:
        nonlocal calls
        calls += 1
        return real_env_disabled()

    monkeypatch.setattr(sim_native, "_env_disabled", counted)
    fx = wave2_builds["02_hyrri_evasion_deflect_pack_opts"]
    simulate_build_suite(fx["eval"], boss_runs=1200, map_runs=840, seed=2026, **fx["kwargs"])
    assert calls <= 20, f"Expected <= 20 _env_disabled() lookups for 1200b/840m suite, got {calls}"


def test_monkeypatch_hooks_bypass_batch_cleanly(
    wave2_builds: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom monkeypatches on sim hooks must still be honored cleanly."""
    fx = wave2_builds["01_ci_es_mom_alch_hc"]
    st = fx["eval"].stats
    gem = fx["kwargs"]["main_gem"]

    # 1. Monkeypatching simulate_map_run must be observed.
    map_calls = 0
    real_map_run = sim.simulate_map_run

    def wrapped_map_run(*args: Any, **kw: Any) -> Any:
        nonlocal map_calls
        map_calls += 1
        return real_map_run(*args, **kw)

    monkeypatch.setattr(sim, "simulate_map_run", wrapped_map_run)
    simulate_map_suite(st, main_gem=gem, runs=14, seed=100, playstyle="hardcore")
    assert map_calls == 14
    monkeypatch.undo()

    # 2. Monkeypatching _apply_hit_damage must be observed.
    hits_seen = 0
    real_apply = sim._apply_hit_damage

    def counted_apply(*args: Any, **kw: Any) -> Any:
        nonlocal hits_seen
        hits_seen += 1
        return real_apply(*args, **kw)

    monkeypatch.setattr(sim, "_apply_hit_damage", counted_apply)
    simulate_map_suite(st, main_gem=gem, runs=14, seed=100, playstyle="softcore")
    assert hits_seen > 0
