"""Bit-exact parity regression tests for pure-Python sim.py performance optimizations.

All golden snapshots below were captured verbatim from unmodified commit 193f8f0c
before any optimization edits were applied to `src/poe2_engine/sim.py`.
"""
from __future__ import annotations

import dataclasses
import math
import random
from collections import deque
from dataclasses import replace
from typing import Any

import pytest

from poe2_engine import official_credit, research_search, sim
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.sim import (
    CHARGE_LOST,
    CHARGE_LOST_ELSEWHERE,
    ConvalescenceProbe,
    PackClearOption,
    _UseClock,
    _critical_hits,
    _hit_and_burn,
    _mean_smaller,
    _uses_per_second,
    _whole_uses,
    simulate_boss_encounter,
    simulate_build_suite,
    simulate_map_run,
    simulate_map_suite,
    simulate_pinnacle_suite,
)
from poe2_engine.skill_geometry import resolve_skill_geometry


def _make_stats(**overrides: Any) -> BuildStats:
    base = BuildStats.from_dict({
        "effectiveDPS": 550_000.0,
        "totalDPS": 550_000.0,
        "combinedDPS": 550_000.0,
        "fullDPS": 550_000.0,
        "physicalDPS": 200_000.0,
        "fireDPS": 150_000.0,
        "coldDPS": 200_000.0,
        "speed": 2.2,
        "hitChance": 100.0,
        "critChance": 35.0,
        "critMultiplier": 3.4,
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


def _compact_suite(rep: Any) -> dict[str, Any]:
    b = rep.pinnacle_boss
    m = rep.t15_map
    h = rep.hc_stress
    return {
        "combined_sim_score": rep.combined_sim_score,
        "bosser_sim_score": rep.bosser_sim_score,
        "mapper_sim_score": rep.mapper_sim_score,
        "tank_sim_score": rep.tank_sim_score,
        "boss": {
            "runs": b.runs,
            "kill_rate": b.kill_rate,
            "survival_rate": b.survival_rate,
            "avg_ttk_seconds": b.avg_ttk_seconds,
            "kill_ttk_seconds": b.kill_ttk_seconds,
            "realized_dps": b.realized_dps,
            "mana_uptime": b.mana_uptime,
            "first_attempt_rate": b.first_attempt_rate,
            "deathless_rate": b.deathless_rate,
            "kills_per_hour": b.kills_per_hour,
            "one_shot_deaths": b.one_shot_deaths,
            "attrition_deaths": b.attrition_deaths,
            "boss_score": b.boss_score,
            "kill_efficiency": b.kill_efficiency,
        },
        "map": {
            "runs": m.runs,
            "completion_rate": m.completion_rate,
            "survival_rate": m.survival_rate,
            "deathless_rate": m.deathless_rate,
            "avg_clear_seconds": m.avg_clear_seconds,
            "maps_per_hour": m.maps_per_hour,
            "completed_maps_per_elapsed_hour": m.completed_maps_per_elapsed_hour,
            "pack_clear_seconds": m.pack_clear_seconds,
            "travel_seconds": m.travel_seconds,
            "boss_seconds": m.boss_seconds,
            "coverage_factor": m.coverage_factor,
            "map_score": m.map_score,
            "mana_starved_contacts": m.mana_starved_contacts,
            "xp_efficiency_factor": m.xp_efficiency_factor,
            "required_deathless_rate": m.required_deathless_rate,
            "all_hc_scenarios_passed": m.all_hc_scenarios_passed,
            "first_failure_counts": dict(m.first_failure_counts),
            "elapsed_seconds": m.elapsed_seconds,
            "selected_pack_mode": m.selected_pack_mode,
            "selected_pack_skill": m.selected_pack_skill,
        },
        "hc_stress": {
            "passed": h.passed,
            "margin_score": h.margin_score,
            "worst_remaining_pool_pct": h.worst_remaining_pool_pct,
            "failed_checks": list(h.failed_checks),
        },
    }


def _report_dict(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj):
        return {f.name: _report_dict(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {k: _report_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_report_dict(v) for v in obj]
    return obj


@pytest.fixture(scope="module")
def diverse_builds() -> dict[str, dict[str, Any]]:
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
    )
    gems = {name: gd.find_gem(name) for name in names}
    geos = {name: resolve_skill_geometry(name) for name in names}

    st1 = _make_stats(
        effective_dps=780_000.0,
        total_dps=780_000.0,
        cold_dps=650_000.0,
        physical_dps=130_000.0,
        fire_dps=0.0,
        speed=2.6,
        projectile_count=5.0,
        chain_count=2.0,
        freeze_chance=40.0,
        life=2_600.0,
        energy_shield=1_400.0,
        evasion=24_000.0,
        evade_chance=74.0,
        deflect_chance=58.0,
        deflect_effect=45.0,
        evasion_after_hit=0.5,
        deflect_after_hit=28.0,
        damage_taken_after_hit=1.08,
        phys_max_hit=4_400.0,
        min_ele_max_hit=16_000.0,
        fire_max_hit=16_000.0,
        cold_max_hit=16_000.0,
        lightning_max_hit=16_000.0,
        chaos_max_hit=5_200.0,
        active_buffs=["Herald of Ice", "Ghost Dance", "Blink", "Temporal Chains", "Enfeeble"],
        blink_cooldown=3.5,
        recovery_flasks={
            "life": {"capacity": 75.0, "cost": 10.0, "duration": 2.8, "amount": 1350.0, "gain": 1.2, "instant": 350.0, "regen": 0.4, "lasts": True},
            "mana": {"capacity": 65.0, "cost": 10.0, "duration": 3.0, "amount": 480.0, "gain": 1.1, "instant": 120.0, "regen": 0.3, "lasts": False},
        },
        move_speed_mod=1.38,
    )
    st1_partner = replace(st1, effective_dps=640_000.0, total_dps=640_000.0, lightning_dps=520_000.0, cold_dps=0.0)
    st1_combo = replace(st1, effective_dps=920_000.0, total_dps=920_000.0)
    st1_rare = replace(st1, effective_dps=950_000.0, total_dps=950_000.0, mana_cost=45.0)
    pack_opts_1 = [
        PackClearOption(mode="main", gem=gems["Ice Shot"], stats=st1, geometry=geos["Ice Shot"], label="Main"),
        PackClearOption(mode="partner", gem=gems["Lightning Arrow"], stats=st1_partner, geometry=geos["Lightning Arrow"], label="Partner"),
        PackClearOption(
            mode="combo",
            gem=gems["Ice Shot"],
            stats=st1_combo,
            combo_rotation_mult=0.72,
            geometry=geos["Ice Shot"],
            partner_geometry=geos["Lightning Arrow"],
            partner_hit_share=0.35,
            label="Combo",
        ),
    ]

    st2 = _make_stats(
        effective_dps=520_000.0,
        total_dps=520_000.0,
        lightning_dps=520_000.0,
        physical_dps=0.0,
        fire_dps=0.0,
        cold_dps=0.0,
        speed=2.4,
        life=1.0,
        energy_shield=10_500.0,
        chaos_immune=True,
        mind_over_matter_pct=25.0,
        mana=1_600.0,
        mana_unreserved=1_300.0,
        mana_regen=180.0,
        mana_cost=38.0,
        es_regen=240.0,
        es_leech_rate=320.0,
        es_recharge_rate=2_600.0,
        es_recharge_delay=2.1,
        evasion=16_000.0,
        evade_chance=64.0,
        deflect_chance=48.0,
        phys_max_hit=11_500.0,
        min_ele_max_hit=38_000.0,
        fire_max_hit=38_000.0,
        cold_max_hit=38_000.0,
        lightning_max_hit=38_000.0,
        chaos_max_hit=1e9,
        total_ehp=105_000.0,
        active_buffs=["Ghost Dance", "Blink", "Alchemist's Boon", "Blasphemy", "Temporal Chains", "Enfeeble", "Convalescence"],
        blink_cooldown=3.5,
    )

    st3 = _make_stats(
        effective_dps=680_000.0,
        total_dps=680_000.0,
        physical_dps=680_000.0,
        fire_dps=0.0,
        cold_dps=0.0,
        speed=1.55,
        life=4_400.0,
        energy_shield=0.0,
        armour=22_000.0,
        armour_applies_to_ele_pct=45.0,
        block_chance=62.0,
        spell_block_chance=55.0,
        damage_taken_on_block=20.0,
        stagger_delay_pct=25.0,
        stagger_delay_seconds=3.0,
        stagger_is_dot=False,
        life_regen=280.0,
        life_leech_rate=420.0,
        life_leech_overflow=True,
        life_leech_full_factor=0.75,
        running_leech={"life": (360.0, 2.5), "mana": (75.0, 2.0)},
        phys_max_hit=8_400.0,
        min_ele_max_hit=22_000.0,
        fire_max_hit=22_000.0,
        cold_max_hit=22_000.0,
        lightning_max_hit=22_000.0,
        chaos_max_hit=7_800.0,
        active_buffs=["Time of Need", "Enfeeble"],
    )

    st4 = _make_stats(
        effective_dps=620_000.0,
        total_dps=360_000.0,
        total_dot_dps=260_000.0,
        ailment_dps=260_000.0,
        first_ailment_dps=140_000.0,
        ignite_dps=260_000.0,
        ignite_chance=100.0,
        ailment_seconds=4.0,
        fire_dps=620_000.0,
        physical_dps=0.0,
        cold_dps=0.0,
        speed=4.2,
        crit_chance=42.0,
        crit_multiplier=3.8,
        life=3_100.0,
        energy_shield=1_800.0,
        mind_over_matter_pct=35.0,
        mana=1_900.0,
        mana_unreserved=1_500.0,
        mana_regen=160.0,
        mana_cost=48.0,
        stagger_delay_pct=30.0,
        stagger_delay_seconds=4.0,
        stagger_is_dot=True,
        self_ignite_on_crit=True,
        fire_res=82.0,
        phys_max_hit=6_400.0,
        min_ele_max_hit=20_000.0,
        fire_max_hit=28_000.0,
        cold_max_hit=20_000.0,
        lightning_max_hit=20_000.0,
        chaos_max_hit=6_600.0,
    )

    st5 = _make_stats(
        effective_dps=590_000.0,
        total_dps=370_000.0,
        total_dot_dps=220_000.0,
        ailment_dps=220_000.0,
        first_ailment_dps=95_000.0,
        poison_dps=160_000.0,
        poison_chance=80.0,
        poison_stacks_max=4,
        poisons_per_use=2,
        bleed_dps=60_000.0,
        bleed_chance=60.0,
        ailment_seconds=3.5,
        chaos_dps=320_000.0,
        physical_dps=270_000.0,
        fire_dps=0.0,
        cold_dps=0.0,
        speed=2.4,
        projectile_count=3.0,
        can_shotgun=True,
        crit_chance=38.0,
        crit_multiplier=3.2,
        life=3_800.0,
        energy_shield=1_600.0,
        es_cost=22.0,
        es_share=0.88,
        es_sacrifice_pct_on_cast=5.0,
        es_sacrifice_more=20.0,
        life_cost=35.0,
        allocated_asc_notables=["Sanguimancy"],
        active_buffs=["Life Remnants"],
        phys_max_hit=6_100.0,
        min_ele_max_hit=19_000.0,
        fire_max_hit=19_000.0,
        cold_max_hit=19_000.0,
        lightning_max_hit=19_000.0,
        chaos_max_hit=7_200.0,
    )

    st6 = _make_stats(
        effective_dps=510_000.0,
        total_dps=510_000.0,
        minion_hit_dps=510_000.0,
        minion_speed=2.4,
        average_damage=0.0,
        speed=1.6,
        life=3_500.0,
        energy_shield=2_400.0,
        eternal_life=True,
        has_infernal_flame=True,
        eternal_youth=True,
        es_recharge_applies_to_es=False,
        es_recharge_applies_to_life=True,
        life_recharge=720.0,
        es_regen=220.0,
        mana=1_100.0,
        mana_unreserved=900.0,
        mana_cost=40.0,
        phys_max_hit=7_200.0,
        min_ele_max_hit=24_000.0,
        fire_max_hit=24_000.0,
        cold_max_hit=24_000.0,
        lightning_max_hit=24_000.0,
        chaos_max_hit=6_800.0,
    )

    st7 = _make_stats(
        effective_dps=640_000.0,
        total_dps=640_000.0,
        cold_dps=640_000.0,
        physical_dps=0.0,
        fire_dps=0.0,
        speed=2.0,
        blood_magic=True,
        mana_cost=28.0,
        use_setup_seconds=0.25,
        clip_bonus=0.25,
        clip_parts=[[4.0, 12.0]],
        bolt_count=6.0,
        firing_rate=3.0,
        reload_time=1.0,
        life=4_800.0,
        energy_shield=1_200.0,
        life_regen=420.0,
        life_leech_rate=350.0,
        es_regen=140.0,
        phys_max_hit=8_800.0,
        min_ele_max_hit=26_000.0,
        fire_max_hit=26_000.0,
        cold_max_hit=26_000.0,
        lightning_max_hit=26_000.0,
        chaos_max_hit=8_400.0,
    )

    return {
        "evasion_deflect_hyrri_pack_opts": {
            "eval": _make_eval(st1, "Deadeye", "Ice Shot"),
            "kwargs": dict(
                main_gem=gems["Ice Shot"],
                rare_stats=st1_rare,
                playstyle="softcore",
                main_geometry=geos["Ice Shot"],
                pack_clear_options=pack_opts_1,
            ),
        },
        "ci_es_mom_curses_alch_hc": {
            "eval": _make_eval(st2, "Stormweaver", "Arc"),
            "kwargs": dict(
                main_gem=gems["Arc"],
                playstyle="hardcore",
                main_geometry=geos["Arc"],
            ),
        },
        "armour_block_stagger_overleech_sunder": {
            "eval": _make_eval(st3, "Titan", "Sunder"),
            "kwargs": dict(
                main_gem=gems["Sunder"],
                combo_rotation_mult=0.82,
                playstyle="softcore",
                main_geometry=geos["Sunder"],
                partner_geometry=geos["Shield Wall"],
            ),
        },
        "ignite_charged_ailment_mom_stagger_dot": {
            "eval": _make_eval(st4, "Infernalist", "Flameblast"),
            "kwargs": dict(
                main_gem=gems["Flameblast"],
                playstyle="softcore",
                main_geometry=geos["Flameblast"],
            ),
        },
        "poison_bleed_blood_mage_es_cost": {
            "eval": _make_eval(st5, "Blood Mage", "Poisonburst Arrow"),
            "kwargs": dict(
                main_gem=gems["Poisonburst Arrow"],
                playstyle="softcore",
                main_geometry=geos["Poisonburst Arrow"],
            ),
        },
        "minion_eternal_life_infernal_youth": {
            "eval": _make_eval(st6, "Infernalist", "Ravenous Swarm"),
            "kwargs": dict(
                main_gem=gems["Ravenous Swarm"],
                playstyle="softcore",
                main_geometry=geos["Ravenous Swarm"],
            ),
        },
        "trap_blood_magic_clip_hc": {
            "eval": _make_eval(st7, "Tactician", "Freezing Trap"),
            "kwargs": dict(
                main_gem=gems["Freezing Trap"],
                playstyle="hardcore",
                main_geometry=geos["Freezing Trap"],
            ),
        },
    }


# Golden snapshots captured from unmodified commit 193f8f0c (seed=50000).
GOLDEN_200: dict[str, dict[str, Any]] = {'armour_block_stagger_overleech_sunder': {'boss': {'attrition_deaths': 0,
                                                    'avg_ttk_seconds': 39.64,
                                                    'boss_score': 75.3,
                                                    'deathless_rate': 1.0,
                                                    'first_attempt_rate': 1.0,
                                                    'kill_efficiency': 0.3857,
                                                    'kill_rate': 1.0,
                                                    'kill_ttk_seconds': 39.64,
                                                    'kills_per_hour': 122.0,
                                                    'mana_uptime': 1.0,
                                                    'one_shot_deaths': 0,
                                                    'realized_dps': 316414.3,
                                                    'runs': 200,
                                                    'survival_rate': 1.0},
                                           'bosser_sim_score': 75.3,
                                           'combined_sim_score': 61.24,
                                           'hc_stress': {'failed_checks': [],
                                                         'margin_score': 84.98,
                                                         'passed': True,
                                                         'worst_remaining_pool_pct': 35.3},
                                           'map': {'all_hc_scenarios_passed': True,
                                                   'avg_clear_seconds': 237.0,
                                                   'boss_seconds': 10.1,
                                                   'completed_maps_per_elapsed_hour': 15.19,
                                                   'completion_rate': 1.0,
                                                   'coverage_factor': 4.35,
                                                   'deathless_rate': 1.0,
                                                   'elapsed_seconds': 33185.44124920659,
                                                   'first_failure_counts': {'boss_death': 0,
                                                                            'boss_timeout': 0,
                                                                            'ground': 0,
                                                                            'pack': 0,
                                                                            'rare': 0},
                                                   'mana_starved_contacts': 0,
                                                   'map_score': 68.41,
                                                   'maps_per_hour': 15.2,
                                                   'pack_clear_seconds': 95.2,
                                                   'required_deathless_rate': 1.0,
                                                   'runs': 140,
                                                   'selected_pack_mode': 'main',
                                                   'selected_pack_skill': 'Sunder',
                                                   'survival_rate': 1.0,
                                                   'travel_seconds': 131.8,
                                                   'xp_efficiency_factor': 1.0},
                                           'mapper_sim_score': 68.41,
                                           'tank_sim_score': 94.74},
 'ci_es_mom_curses_alch_hc': {'boss': {'attrition_deaths': 0,
                                       'avg_ttk_seconds': 41.71,
                                       'boss_score': 82.5,
                                       'deathless_rate': 1.0,
                                       'first_attempt_rate': 1.0,
                                       'kill_efficiency': 0.5196,
                                       'kill_rate': 1.0,
                                       'kill_ttk_seconds': 41.71,
                                       'kills_per_hour': 119.0,
                                       'mana_uptime': 1.0,
                                       'one_shot_deaths': 0,
                                       'realized_dps': 303857.6,
                                       'runs': 200,
                                       'survival_rate': 1.0},
                              'bosser_sim_score': 82.5,
                              'combined_sim_score': 81.26,
                              'hc_stress': {'failed_checks': [],
                                            'margin_score': 84.16,
                                            'passed': True,
                                            'worst_remaining_pool_pct': 34.3},
                              'map': {'all_hc_scenarios_passed': True,
                                      'avg_clear_seconds': 203.4,
                                      'boss_seconds': 11.2,
                                      'completed_maps_per_elapsed_hour': 17.7,
                                      'completion_rate': 1.0,
                                      'coverage_factor': 6.5,
                                      'deathless_rate': 1.0,
                                      'elapsed_seconds': 28471.97641607307,
                                      'first_failure_counts': {'boss_death': 0,
                                                               'boss_timeout': 0,
                                                               'ground': 0,
                                                               'pack': 0,
                                                               'rare': 0},
                                      'mana_starved_contacts': 0,
                                      'map_score': 73.94,
                                      'maps_per_hour': 17.7,
                                      'pack_clear_seconds': 60.4,
                                      'required_deathless_rate': 1.0,
                                      'runs': 140,
                                      'selected_pack_mode': 'main',
                                      'selected_pack_skill': 'Arc',
                                      'survival_rate': 1.0,
                                      'travel_seconds': 131.8,
                                      'xp_efficiency_factor': 1.0},
                              'mapper_sim_score': 73.94,
                              'tank_sim_score': 94.46},
 'evasion_deflect_hyrri_pack_opts': {'boss': {'attrition_deaths': 0,
                                              'avg_ttk_seconds': 31.48,
                                              'boss_score': 78.6,
                                              'deathless_rate': 0.985,
                                              'first_attempt_rate': 0.985,
                                              'kill_efficiency': 0.4705,
                                              'kill_rate': 1.0,
                                              'kill_ttk_seconds': 31.48,
                                              'kills_per_hour': 144.1,
                                              'mana_uptime': 1.0,
                                              'one_shot_deaths': 4,
                                              'realized_dps': 418949.5,
                                              'runs': 200,
                                              'survival_rate': 0.985},
                                     'bosser_sim_score': 78.6,
                                     'combined_sim_score': 72.2,
                                     'hc_stress': {'failed_checks': ['missed_phys_heavy_oneshot',
                                                                     'juiced_rare_phys_oneshot'],
                                                   'margin_score': 10.0,
                                                   'passed': False,
                                                   'worst_remaining_pool_pct': -10.0},
                                     'map': {'all_hc_scenarios_passed': True,
                                             'avg_clear_seconds': 167.5,
                                             'boss_seconds': 8.5,
                                             'completed_maps_per_elapsed_hour': 21.49,
                                             'completion_rate': 1.0,
                                             'coverage_factor': 10.14,
                                             'deathless_rate': 1.0,
                                             'elapsed_seconds': 23450.156851007327,
                                             'first_failure_counts': {'boss_death': 0,
                                                                      'boss_timeout': 0,
                                                                      'ground': 0,
                                                                      'pack': 0,
                                                                      'rare': 0},
                                             'mana_starved_contacts': 0,
                                             'map_score': 82.28,
                                             'maps_per_hour': 21.5,
                                             'pack_clear_seconds': 43.3,
                                             'required_deathless_rate': 1.0,
                                             'runs': 140,
                                             'selected_pack_mode': 'partner',
                                             'selected_pack_skill': 'Lightning Arrow',
                                             'survival_rate': 1.0,
                                             'travel_seconds': 115.7,
                                             'xp_efficiency_factor': 1.0},
                                     'mapper_sim_score': 82.28,
                                     'tank_sim_score': 67.97},
 'ignite_charged_ailment_mom_stagger_dot': {'boss': {'attrition_deaths': 0,
                                                     'avg_ttk_seconds': 56.63,
                                                     'boss_score': 69.54,
                                                     'deathless_rate': 1.0,
                                                     'first_attempt_rate': 1.0,
                                                     'kill_efficiency': 0.2494,
                                                     'kill_rate': 1.0,
                                                     'kill_ttk_seconds': 56.63,
                                                     'kills_per_hour': 91.6,
                                                     'mana_uptime': 1.0,
                                                     'one_shot_deaths': 0,
                                                     'realized_dps': 230175.6,
                                                     'runs': 200,
                                                     'survival_rate': 1.0},
                                            'bosser_sim_score': 69.54,
                                            'combined_sim_score': 50.21,
                                            'hc_stress': {'failed_checks': ['missed_phys_recovery_followup_death'],
                                                          'margin_score': 25.0,
                                                          'passed': False,
                                                          'worst_remaining_pool_pct': -10.0},
                                            'map': {'all_hc_scenarios_passed': True,
                                                    'avg_clear_seconds': 361.8,
                                                    'boss_seconds': 20.6,
                                                    'completed_maps_per_elapsed_hour': 9.79,
                                                    'completion_rate': 0.979,
                                                    'coverage_factor': 5.76,
                                                    'deathless_rate': 0.979,
                                                    'elapsed_seconds': 50387.92792221265,
                                                    'first_failure_counts': {'boss_death': 0,
                                                                             'boss_timeout': 0,
                                                                             'ground': 0,
                                                                             'pack': 3,
                                                                             'rare': 0},
                                                    'mana_starved_contacts': 0,
                                                    'map_score': 52.87,
                                                    'maps_per_hour': 9.8,
                                                    'pack_clear_seconds': 188.0,
                                                    'required_deathless_rate': 1.0,
                                                    'runs': 140,
                                                    'selected_pack_mode': 'main',
                                                    'selected_pack_skill': 'Flameblast',
                                                    'survival_rate': 0.979,
                                                    'travel_seconds': 153.2,
                                                    'xp_efficiency_factor': 0.614},
                                            'mapper_sim_score': 52.87,
                                            'tank_sim_score': 73.12},
 'minion_eternal_life_infernal_youth': {'boss': {'attrition_deaths': 0,
                                                 'avg_ttk_seconds': 38.87,
                                                 'boss_score': 75.47,
                                                 'deathless_rate': 1.0,
                                                 'first_attempt_rate': 1.0,
                                                 'kill_efficiency': 0.3899,
                                                 'kill_rate': 1.0,
                                                 'kill_ttk_seconds': 38.87,
                                                 'kills_per_hour': 122.3,
                                                 'mana_uptime': 1.0,
                                                 'one_shot_deaths': 0,
                                                 'realized_dps': 320338.1,
                                                 'runs': 200,
                                                 'survival_rate': 1.0},
                                        'bosser_sim_score': 75.47,
                                        'combined_sim_score': 68.18,
                                        'hc_stress': {'failed_checks': [],
                                                      'margin_score': 62.36,
                                                      'passed': True,
                                                      'worst_remaining_pool_pct': 8.7},
                                        'map': {'all_hc_scenarios_passed': True,
                                                'avg_clear_seconds': 169.5,
                                                'boss_seconds': 10.3,
                                                'completed_maps_per_elapsed_hour': 21.24,
                                                'completion_rate': 1.0,
                                                'coverage_factor': 6.7,
                                                'deathless_rate': 1.0,
                                                'elapsed_seconds': 23725.854451287654,
                                                'first_failure_counts': {'boss_death': 0,
                                                                         'boss_timeout': 0,
                                                                         'ground': 0,
                                                                         'pack': 0,
                                                                         'rare': 0},
                                                'mana_starved_contacts': 0,
                                                'map_score': 81.73,
                                                'maps_per_hour': 21.2,
                                                'pack_clear_seconds': 27.4,
                                                'required_deathless_rate': 1.0,
                                                'runs': 140,
                                                'selected_pack_mode': 'main',
                                                'selected_pack_skill': 'Ravenous Swarm',
                                                'survival_rate': 1.0,
                                                'travel_seconds': 131.8,
                                                'xp_efficiency_factor': 1.0},
                                        'mapper_sim_score': 81.73,
                                        'tank_sim_score': 86.83},
 'poison_bleed_blood_mage_es_cost': {'boss': {'attrition_deaths': 0,
                                              'avg_ttk_seconds': 37.85,
                                              'boss_score': 75.96,
                                              'deathless_rate': 0.995,
                                              'first_attempt_rate': 0.995,
                                              'kill_efficiency': 0.4035,
                                              'kill_rate': 1.0,
                                              'kill_ttk_seconds': 37.85,
                                              'kills_per_hour': 126.3,
                                              'mana_uptime': 1.0,
                                              'one_shot_deaths': 1,
                                              'realized_dps': 337748.2,
                                              'runs': 200,
                                              'survival_rate': 0.995},
                                     'bosser_sim_score': 75.96,
                                     'combined_sim_score': 61.89,
                                     'hc_stress': {'failed_checks': ['missed_phys_heavy_oneshot'],
                                                   'margin_score': 25.0,
                                                   'passed': False,
                                                   'worst_remaining_pool_pct': -10.0},
                                     'map': {'all_hc_scenarios_passed': True,
                                             'avg_clear_seconds': 226.3,
                                             'boss_seconds': 9.8,
                                             'completed_maps_per_elapsed_hour': 15.91,
                                             'completion_rate': 1.0,
                                             'coverage_factor': 3.54,
                                             'deathless_rate': 1.0,
                                             'elapsed_seconds': 31682.194087578424,
                                             'first_failure_counts': {'boss_death': 0,
                                                                      'boss_timeout': 0,
                                                                      'ground': 0,
                                                                      'pack': 0,
                                                                      'rare': 0},
                                             'mana_starved_contacts': 0,
                                             'map_score': 70.0,
                                             'maps_per_hour': 15.9,
                                             'pack_clear_seconds': 84.8,
                                             'required_deathless_rate': 1.0,
                                             'runs': 140,
                                             'selected_pack_mode': 'main',
                                             'selected_pack_skill': 'Poisonburst Arrow',
                                             'survival_rate': 1.0,
                                             'travel_seconds': 131.8,
                                             'xp_efficiency_factor': 1.0},
                                     'mapper_sim_score': 70.0,
                                     'tank_sim_score': 73.57},
 'trap_blood_magic_clip_hc': {'boss': {'attrition_deaths': 0,
                                       'avg_ttk_seconds': 29.45,
                                       'boss_score': 86.88,
                                       'deathless_rate': 1.0,
                                       'first_attempt_rate': 1.0,
                                       'kill_efficiency': 0.6264,
                                       'kill_rate': 1.0,
                                       'kill_ttk_seconds': 29.45,
                                       'kills_per_hour': 151.2,
                                       'mana_uptime': 1.0,
                                       'one_shot_deaths': 0,
                                       'realized_dps': 465929.2,
                                       'runs': 200,
                                       'survival_rate': 1.0},
                              'bosser_sim_score': 86.88,
                              'combined_sim_score': 79.12,
                              'hc_stress': {'failed_checks': [],
                                            'margin_score': 76.25,
                                            'passed': True,
                                            'worst_remaining_pool_pct': 25.0},
                              'map': {'all_hc_scenarios_passed': True,
                                      'avg_clear_seconds': 272.2,
                                      'boss_seconds': 8.6,
                                      'completed_maps_per_elapsed_hour': 13.22,
                                      'completion_rate': 1.0,
                                      'coverage_factor': 5.13,
                                      'deathless_rate': 1.0,
                                      'elapsed_seconds': 38112.856918120444,
                                      'first_failure_counts': {'boss_death': 0,
                                                               'boss_timeout': 0,
                                                               'ground': 0,
                                                               'pack': 0,
                                                               'rare': 0},
                                      'mana_starved_contacts': 0,
                                      'map_score': 64.09,
                                      'maps_per_hour': 13.2,
                                      'pack_clear_seconds': 102.4,
                                      'required_deathless_rate': 1.0,
                                      'runs': 140,
                                      'selected_pack_mode': 'main',
                                      'selected_pack_skill': 'Freezing Trap',
                                      'survival_rate': 1.0,
                                      'travel_seconds': 161.2,
                                      'xp_efficiency_factor': 1.0},
                              'mapper_sim_score': 64.09,
                              'tank_sim_score': 91.69}}

GOLDEN_1200: dict[str, dict[str, Any]] = {'evasion_deflect_hyrri_pack_opts': {'boss': {'attrition_deaths': 0,
                                              'avg_ttk_seconds': 31.45,
                                              'boss_score': 78.77,
                                              'deathless_rate': 0.995,
                                              'first_attempt_rate': 0.995,
                                              'kill_efficiency': 0.4716,
                                              'kill_rate': 1.0,
                                              'kill_ttk_seconds': 31.45,
                                              'kills_per_hour': 144.5,
                                              'mana_uptime': 1.0,
                                              'one_shot_deaths': 7,
                                              'realized_dps': 418952.2,
                                              'runs': 1200,
                                              'survival_rate': 0.995},
                                     'bosser_sim_score': 78.77,
                                     'combined_sim_score': 72.11,
                                     'hc_stress': {'failed_checks': ['missed_phys_heavy_oneshot',
                                                                     'juiced_rare_phys_oneshot'],
                                                   'margin_score': 10.0,
                                                   'passed': False,
                                                   'worst_remaining_pool_pct': -10.0},
                                     'map': {'all_hc_scenarios_passed': True,
                                             'avg_clear_seconds': 168.9,
                                             'boss_seconds': 8.5,
                                             'completed_maps_per_elapsed_hour': 21.31,
                                             'completion_rate': 1.0,
                                             'coverage_factor': 10.14,
                                             'deathless_rate': 1.0,
                                             'elapsed_seconds': 141906.83252820483,
                                             'first_failure_counts': {'boss_death': 0,
                                                                      'boss_timeout': 0,
                                                                      'ground': 0,
                                                                      'pack': 0,
                                                                      'rare': 0},
                                             'mana_starved_contacts': 0,
                                             'map_score': 81.88,
                                             'maps_per_hour': 21.3,
                                             'pack_clear_seconds': 43.2,
                                             'required_deathless_rate': 1.0,
                                             'runs': 840,
                                             'selected_pack_mode': 'partner',
                                             'selected_pack_skill': 'Lightning Arrow',
                                             'survival_rate': 1.0,
                                             'travel_seconds': 117.2,
                                             'xp_efficiency_factor': 1.0},
                                     'mapper_sim_score': 81.88,
                                     'tank_sim_score': 68.32},
 'ignite_charged_ailment_mom_stagger_dot': {'boss': {'attrition_deaths': 0,
                                                     'avg_ttk_seconds': 56.64,
                                                     'boss_score': 69.37,
                                                     'deathless_rate': 1.0,
                                                     'first_attempt_rate': 1.0,
                                                     'kill_efficiency': 0.2455,
                                                     'kill_rate': 1.0,
                                                     'kill_ttk_seconds': 56.64,
                                                     'kills_per_hour': 89.9,
                                                     'mana_uptime': 1.0,
                                                     'one_shot_deaths': 0,
                                                     'realized_dps': 231584.5,
                                                     'runs': 1200,
                                                     'survival_rate': 1.0},
                                            'bosser_sim_score': 69.37,
                                            'combined_sim_score': 51.98,
                                            'hc_stress': {'failed_checks': ['missed_phys_recovery_followup_death'],
                                                          'margin_score': 25.0,
                                                          'passed': False,
                                                          'worst_remaining_pool_pct': -10.0},
                                            'map': {'all_hc_scenarios_passed': False,
                                                    'avg_clear_seconds': 363.0,
                                                    'boss_seconds': 19.3,
                                                    'completed_maps_per_elapsed_hour': 9.85,
                                                    'completion_rate': 0.992,
                                                    'coverage_factor': 5.76,
                                                    'deathless_rate': 0.992,
                                                    'elapsed_seconds': 304320.70865641185,
                                                    'first_failure_counts': {'boss_death': 0,
                                                                             'boss_timeout': 0,
                                                                             'ground': 0,
                                                                             'pack': 7,
                                                                             'rare': 0},
                                                    'mana_starved_contacts': 0,
                                                    'map_score': 55.25,
                                                    'maps_per_hour': 9.9,
                                                    'pack_clear_seconds': 187.6,
                                                    'required_deathless_rate': 0.9984,
                                                    'runs': 840,
                                                    'selected_pack_mode': 'main',
                                                    'selected_pack_skill': 'Flameblast',
                                                    'survival_rate': 0.992,
                                                    'travel_seconds': 156.1,
                                                    'xp_efficiency_factor': 0.85},
                                            'mapper_sim_score': 55.25,
                                            'tank_sim_score': 73.51}}

GOLDEN_EXP: dict[str, dict[str, Any]] = {'armour_block_stagger_overleech_sunder': {'applied': ['sunder_cascade_contact',
                                                       'waystone_adjacent_pack_exposure'],
                                           'report': {'boss': {'attrition_deaths': 0,
                                                               'avg_ttk_seconds': 40.2,
                                                               'boss_score': 75.19,
                                                               'deathless_rate': 1.0,
                                                               'first_attempt_rate': 1.0,
                                                               'kill_efficiency': 0.3832,
                                                               'kill_rate': 1.0,
                                                               'kill_ttk_seconds': 40.2,
                                                               'kills_per_hour': 121.7,
                                                               'mana_uptime': 1.0,
                                                               'one_shot_deaths': 0,
                                                               'realized_dps': 314727.1,
                                                               'runs': 100,
                                                               'survival_rate': 1.0},
                                                      'bosser_sim_score': 75.19,
                                                      'combined_sim_score': 63.22,
                                                      'hc_stress': {'failed_checks': [],
                                                                    'margin_score': 84.98,
                                                                    'passed': True,
                                                                    'worst_remaining_pool_pct': 35.3},
                                                      'map': {'all_hc_scenarios_passed': True,
                                                              'avg_clear_seconds': 216.5,
                                                              'boss_seconds': 10.0,
                                                              'completed_maps_per_elapsed_hour': 16.63,
                                                              'completion_rate': 1.0,
                                                              'coverage_factor': 5.68,
                                                              'deathless_rate': 1.0,
                                                              'elapsed_seconds': 15122.587695893923,
                                                              'first_failure_counts': {'boss_death': 0,
                                                                                       'boss_timeout': 0,
                                                                                       'ground': 0,
                                                                                       'pack': 0,
                                                                                       'rare': 0},
                                                              'mana_starved_contacts': 0,
                                                              'map_score': 71.59,
                                                              'maps_per_hour': 16.6,
                                                              'pack_clear_seconds': 73.2,
                                                              'required_deathless_rate': 1.0,
                                                              'runs': 70,
                                                              'selected_pack_mode': 'main',
                                                              'selected_pack_skill': 'Sunder',
                                                              'survival_rate': 1.0,
                                                              'travel_seconds': 133.2,
                                                              'xp_efficiency_factor': 1.0},
                                                      'mapper_sim_score': 71.59,
                                                      'tank_sim_score': 94.74}},
 'evasion_deflect_hyrri_pack_opts': {'applied': ['blink_roll_availability',
                                                 'ghost_dance_shroud_recovery',
                                                 'ice_shot_spray_at_every_hit',
                                                 'waystone_adjacent_pack_exposure'],
                                     'report': {'boss': {'attrition_deaths': 0,
                                                         'avg_ttk_seconds': 31.23,
                                                         'boss_score': 78.87,
                                                         'deathless_rate': 1.0,
                                                         'first_attempt_rate': 1.0,
                                                         'kill_efficiency': 0.4722,
                                                         'kill_rate': 1.0,
                                                         'kill_ttk_seconds': 31.23,
                                                         'kills_per_hour': 144.4,
                                                         'mana_uptime': 1.0,
                                                         'one_shot_deaths': 0,
                                                         'realized_dps': 419069.7,
                                                         'runs': 100,
                                                         'survival_rate': 1.0},
                                                'bosser_sim_score': 78.87,
                                                'combined_sim_score': 72.96,
                                                'hc_stress': {'failed_checks': ['missed_phys_heavy_oneshot',
                                                                                'juiced_rare_phys_oneshot'],
                                                              'margin_score': 10.0,
                                                              'passed': False,
                                                              'worst_remaining_pool_pct': -10.0},
                                                'map': {'all_hc_scenarios_passed': True,
                                                        'avg_clear_seconds': 161.7,
                                                        'boss_seconds': 8.4,
                                                        'completed_maps_per_elapsed_hour': 22.26,
                                                        'completion_rate': 1.0,
                                                        'coverage_factor': 10.14,
                                                        'deathless_rate': 1.0,
                                                        'elapsed_seconds': 11302.17845776779,
                                                        'first_failure_counts': {'boss_death': 0,
                                                                                 'boss_timeout': 0,
                                                                                 'ground': 0,
                                                                                 'pack': 0,
                                                                                 'rare': 0},
                                                        'mana_starved_contacts': 0,
                                                        'map_score': 83.69,
                                                        'maps_per_hour': 22.3,
                                                        'pack_clear_seconds': 43.2,
                                                        'required_deathless_rate': 1.0,
                                                        'runs': 70,
                                                        'selected_pack_mode': 'partner',
                                                        'selected_pack_skill': 'Lightning Arrow',
                                                        'survival_rate': 1.0,
                                                        'travel_seconds': 110.1,
                                                        'xp_efficiency_factor': 1.0},
                                                'mapper_sim_score': 83.69,
                                                'tank_sim_score': 68.5}},
 'ignite_charged_ailment_mom_stagger_dot': {'applied': ['waystone_adjacent_pack_exposure'],
                                            'report': {'boss': {'attrition_deaths': 0,
                                                                'avg_ttk_seconds': 57.47,
                                                                'boss_score': 69.14,
                                                                'deathless_rate': 1.0,
                                                                'first_attempt_rate': 1.0,
                                                                'kill_efficiency': 0.2403,
                                                                'kill_rate': 1.0,
                                                                'kill_ttk_seconds': 57.47,
                                                                'kills_per_hour': 88.7,
                                                                'mana_uptime': 1.0,
                                                                'one_shot_deaths': 0,
                                                                'realized_dps': 224591.6,
                                                                'runs': 100,
                                                                'survival_rate': 1.0},
                                                       'bosser_sim_score': 69.14,
                                                       'combined_sim_score': 52.86,
                                                       'hc_stress': {'failed_checks': ['missed_phys_recovery_followup_death'],
                                                                     'margin_score': 25.0,
                                                                     'passed': False,
                                                                     'worst_remaining_pool_pct': -10.0},
                                                       'map': {'all_hc_scenarios_passed': True,
                                                               'avg_clear_seconds': 366.6,
                                                               'boss_seconds': 18.8,
                                                               'completed_maps_per_elapsed_hour': 9.82,
                                                               'completion_rate': 1.0,
                                                               'coverage_factor': 5.76,
                                                               'deathless_rate': 1.0,
                                                               'elapsed_seconds': 25602.29792427066,
                                                               'first_failure_counts': {'boss_death': 0,
                                                                                        'boss_timeout': 0,
                                                                                        'ground': 0,
                                                                                        'pack': 0,
                                                                                        'rare': 0},
                                                               'mana_starved_contacts': 0,
                                                               'map_score': 56.6,
                                                               'maps_per_hour': 9.8,
                                                               'pack_clear_seconds': 191.4,
                                                               'required_deathless_rate': 1.0,
                                                               'runs': 70,
                                                               'selected_pack_mode': 'main',
                                                               'selected_pack_skill': 'Flameblast',
                                                               'survival_rate': 1.0,
                                                               'travel_seconds': 156.4,
                                                               'xp_efficiency_factor': 1.0},
                                                       'mapper_sim_score': 56.6,
                                                       'tank_sim_score': 73.75}}}

GOLDEN_TRACE: dict[str, list[tuple[str, str, bool, str]]] = {
    "armour_block_stagger_overleech_sunder": [
        ("sunder_cascade_contact", "shockwave_kills", False, "rule_unverified:applied_in_experiment_only"),
        ("leech_outlives_its_target", "after_kill", False, "rule_unverified"),
        ("recovery_flask_charge_income", "fractions_and_reduced_gain", False, "rule_unverified"),
    ],
    "evasion_deflect_hyrri_pack_opts": [
        ("ghost_dance_shroud_recovery", "loss_and_timer", False, "rule_unverified:applied_in_experiment_only"),
        ("temporal_chains_slow", "share_by_hand_boss", False, "rule_unverified"),
        ("blink_roll_availability", "dodge_adjustment", False, "rule_unverified:applied_in_experiment_only"),
        ("ghost_dance_shroud_recovery", "opening_stock", False, "rule_unverified:applied_in_experiment_only"),
        ("ice_shot_spray_at_every_hit", "further_spray", False, "rule_unverified:applied_in_experiment_only"),
        ("blink_roll_availability", "map_move_speed", False, "rule_unverified:applied_in_experiment_only"),
        ("temporal_chains_slow", "share_packs", False, "rule_unverified"),
        ("recovery_flask_charge_income", "fractions_and_reduced_gain", False, "rule_unverified"),
    ],
    "ignite_charged_ailment_mom_stagger_dot": [
        ("charge_lost_to_a_dodge", "partial_charge_kept", False, "rule_unverified"),
        ("recovery_flask_charge_income", "fractions_and_reduced_gain", False, "rule_unverified"),
    ],
}

GOLDEN_DIRECT: dict[str, dict[str, Any]] = {
    "conv_boss": {
        "attrition_deaths": 0, "avg_ttk_seconds": 75.91, "boss_score": 69.44, "damage_required": 15322000.0,
        "deathless_rate": 1.0, "elapsed_combat_seconds": 1518.25, "encounter_name": "The Arbiter of Ash (Lv 82)",
        "first_attempt_rate": 1.0, "kill_efficiency": None, "kill_rate": 1.0, "kill_ttk_seconds": 75.91,
        "kills_per_hour": 43.9, "mana_uptime": 1.0, "one_shot_deaths": 0, "per_encounter": {},
        "realized_dps": 215454.7, "runs": 20, "survival_rate": 1.0,
    },
    "conv_map": {
        "all_hc_scenarios_passed": True, "avg_clear_seconds": 140.5, "boss_defeat_seconds": None,
        "boss_seconds": 8.1, "completed_maps_per_elapsed_hour": 25.63, "completion_rate": 1.0,
        "coverage_factor": 7.69, "deathless_rate": 1.0, "effective_enemy_accuracy": None,
        "effective_enemy_level": None, "effective_evade_prob": None, "elapsed_seconds": 1404.6933851975286,
        "first_failure_counts": {"boss_death": 0, "boss_timeout": 0, "ground": 0, "pack": 0, "rare": 0},
        "full_route_seconds": None, "last_required_rare_seconds": None, "mana_starved_contacts": 0,
        "map_name": "T15 Waystone", "map_score": 87.39, "maps_per_hour": 25.6, "objective_seconds": None,
        "pack_clear_seconds": 18.2, "per_scenario": {}, "required_deathless_rate": None, "route_id": None,
        "runs": 10, "selected_pack_mode": "main", "selected_pack_skill": "Arc", "stop_at_objective": False,
        "survival_rate": 1.0, "travel_seconds": 114.2, "xp_efficiency_factor": 1.0,
    },
}


@pytest.mark.parametrize("build_name", sorted(GOLDEN_200))
def test_suite_200_140_bit_exact_parity(diverse_builds: dict[str, dict[str, Any]], build_name: str) -> None:
    fx = diverse_builds[build_name]
    rep = simulate_build_suite(fx["eval"], seed=50000, boss_runs=200, map_runs=140, **fx["kwargs"])
    assert _compact_suite(rep) == GOLDEN_200[build_name]


@pytest.mark.parametrize("build_name", sorted(GOLDEN_1200))
def test_suite_1200_840_bit_exact_parity(diverse_builds: dict[str, dict[str, Any]], build_name: str) -> None:
    fx = diverse_builds[build_name]
    rep = simulate_build_suite(fx["eval"], seed=50000, boss_runs=1200, map_runs=840, **fx["kwargs"])
    assert _compact_suite(rep) == GOLDEN_1200[build_name]


@pytest.mark.parametrize("build_name", sorted(GOLDEN_EXP))
def test_research_experiment_and_credit_trace_bit_exact_parity(
    diverse_builds: dict[str, dict[str, Any]], build_name: str
) -> None:
    fx = diverse_builds[build_name]
    with official_credit.trace() as decisions:
        with research_search.experiment() as applied:
            rep = simulate_build_suite(fx["eval"], seed=50000, boss_runs=100, map_runs=70, **fx["kwargs"])
    assert sorted(applied) == GOLDEN_EXP[build_name]["applied"]
    assert _compact_suite(rep) == GOLDEN_EXP[build_name]["report"]
    assert [(d.rule_id, d.component, d.allowed, d.reason) for d in decisions] == GOLDEN_TRACE[build_name]


def test_direct_convalescence_probe_bit_exact_parity(diverse_builds: dict[str, dict[str, Any]]) -> None:
    fx = diverse_builds["ci_es_mom_curses_alch_hc"]
    st = fx["eval"].stats
    gem = fx["kwargs"]["main_gem"]
    conv = ConvalescenceProbe(
        mana_cost=40.0, cast_rate=2.0, duration=4.0, cooldown=20.0, legal_reservation=True, enabled_action=True
    )
    conv_boss = simulate_boss_encounter(st, "pinnacle_arbiter", runs=20, seed=777, main_gem=gem, _convalescence_probe=conv)
    conv_map = simulate_map_run(st, main_gem=gem, profile="waystone_t15", runs=10, seed=778, _convalescence_probe=conv)
    assert _report_dict(conv_boss) == GOLDEN_DIRECT["conv_boss"]
    assert _report_dict(conv_map) == GOLDEN_DIRECT["conv_map"]


def test_prepared_hoisting_matches_unhoisted_per_call(
    diverse_builds: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = diverse_builds["evasion_deflect_hyrri_pack_opts"]
    st = fx["eval"].stats
    kwargs = fx["kwargs"]

    hoisted_map = simulate_map_suite(st, runs=28, seed=12345, **kwargs)
    hoisted_boss = simulate_pinnacle_suite(
        st, runs=25, seed=12345, main_gem=kwargs["main_gem"],
        playstyle=kwargs["playstyle"], main_geometry=kwargs["main_geometry"],
    )

    real_map_run = sim.simulate_map_run
    real_boss_enc = sim.simulate_boss_encounter

    def unhoisted_map(*args: Any, **kw: Any) -> Any:
        kw.pop("_setup", None)
        return real_map_run(*args, **kw)

    def unhoisted_boss(*args: Any, **kw: Any) -> Any:
        kw.pop("_prepared", None)
        return real_boss_enc(*args, **kw)

    monkeypatch.setattr(sim, "simulate_map_run", unhoisted_map)
    monkeypatch.setattr(sim, "simulate_boss_encounter", unhoisted_boss)

    plain_map = simulate_map_suite(st, runs=28, seed=12345, **kwargs)
    plain_boss = simulate_pinnacle_suite(
        st, runs=25, seed=12345, main_gem=kwargs["main_gem"],
        playstyle=kwargs["playstyle"], main_geometry=kwargs["main_geometry"],
    )
    assert _report_dict(hoisted_map) == _report_dict(plain_map)
    assert _report_dict(hoisted_boss) == _report_dict(plain_boss)


def test_official_experiment_alternation_and_mutation_isolation(diverse_builds: dict[str, dict[str, Any]]) -> None:
    fx = diverse_builds["evasion_deflect_hyrri_pack_opts"]
    off1 = _compact_suite(simulate_build_suite(fx["eval"], seed=50000, boss_runs=50, map_runs=35, **fx["kwargs"]))
    with research_search.experiment() as applied:
        exp = _compact_suite(simulate_build_suite(fx["eval"], seed=50000, boss_runs=50, map_runs=35, **fx["kwargs"]))
    off2 = _compact_suite(simulate_build_suite(fx["eval"], seed=50000, boss_runs=50, map_runs=35, **fx["kwargs"]))
    assert off1 == off2
    assert "blink_roll_availability" in applied
    assert exp["mapper_sim_score"] > off1["mapper_sim_score"]


def test_use_clock_matches_reference_deque_implementation() -> None:
    class _RefUseClock:
        def __init__(self, gem: Any, stats: BuildStats, ailments: float, charged: bool, dt: float) -> None:
            self.rate = max(0.005, _uses_per_second(gem, stats))
            self.crit, self.bonus = min(1.0, max(0.0, stats.crit_chance / 100.0)), max(1.0, stats.crit_multiplier) - 1.0
            if charged:
                if gem.name in CHARGE_LOST:
                    self.lost = CHARGE_LOST[gem.name]
                elif official_credit.allowed("charge_lost_to_a_dodge", "partial_charge_kept", actor=gem.name, source="sim"):
                    self.lost = CHARGE_LOST_ELSEWHERE
                else:
                    self.lost = 1.0
            else:
                self.lost = 0.0
            self.dt, self.ailments = dt, ailments > 0
            if not self.ailments:
                return
            _, chance, limit = max(
                ((stats.ignite_dps, stats.ignite_chance, 1), (stats.bleed_dps, stats.bleed_chance, 1),
                 (stats.poison_dps, stats.poison_chance, stats.poison_stacks_max)),
                key=lambda kind: kind[0],
            )
            self.chance, self.limit = min(1.0, (chance or 100.0) / 100.0), max(1, round(limit))
            self.steps = max(1, round(stats.ailment_seconds / dt))
            self.each = stats.poisons_per_use if stats.poison_dps > max(stats.ignite_dps, stats.bleed_dps) else 1
            self.many = many = self.rate * stats.ailment_seconds * self.each
            mean = 1.0 + self.crit * self.bonus
            if many <= 1.0:
                self.ordinary, self.chance, self.rolls = 1.0 / many / mean, 1.0, 0.0
                return
            self.ordinary = min(1.0, stats.first_ailment_dps / ailments) / mean
            at = lambda n: self.strength(_mean_smaller(self.limit, n, self.chance), _mean_smaller(self.limit, n, self.chance * self.crit))
            self.rolls = 0.0
            self.rolls = 1.0 / (at(int(many)) * (1.0 - many % 1) + at(int(many) + 1) * (many % 1)) - 1.0
            if stats.first_ailment_dps >= ailments:
                self.ordinary, self.rolls = self.ordinary * (1.0 + self.rolls), 0.0

        def begin(self, rng: random.Random) -> None:
            self.rng, self.part, self.total, self.critical, self.now = rng, 0.0, 0, 0, 0.0
            self.recent = deque([(0, 0)] * self.steps) if self.ailments else None

        def strength(self, burning: float, critical: float) -> float:
            more = 1.0 + self.rolls * (1.0 - 1.0 / burning) / (1.0 - 1.0 / self.many) if self.rolls and burning > 1 else 1.0
            return self.ordinary * more * (min(self.limit, burning) + self.bonus * min(self.limit, critical))

        def advance(self, share: float, target: bool = True) -> tuple[float, float]:
            self.part += self.rate * share * self.dt
            landed = int(self.part)
            self.part -= landed
            hits, new, critical = 0.0, 0, 0
            for _ in range(landed if target else 0):
                crit = self.rng.random() < self.crit
                hits += 1.0 + self.bonus * crit
                if self.ailments and (self.chance >= 1.0 or self.rng.random() < self.chance):
                    new += self.each
                    critical += crit * self.each
            burns = 0.0
            if self.ailments:
                burns, (gone, gone_critical) = self.now, self.recent.popleft()
                self.recent.append((new, critical))
                if new or gone:
                    self.total += new - gone
                    self.critical += critical - gone_critical
                    self.now = self.strength(self.total, self.critical)
                burns = 0.5 * (burns + self.now) if target else 0.0
            return hits / (1.0 + self.crit * self.bonus) / (self.rate * self.dt), burns

        def interrupt(self) -> None:
            self.part *= 1.0 - self.lost

    gd = load_game_data(auto_extract=False)
    cases = [
        (gd.find_gem("Flameblast"), _make_stats(speed=5.5, crit_chance=42.0, crit_multiplier=3.8, ignite_dps=260_000.0, ignite_chance=100.0, ailment_dps=260_000.0, first_ailment_dps=140_000.0, ailment_seconds=4.0), 260_000.0, True),
        (gd.find_gem("Flameblast"), _make_stats(speed=6.0, crit_chance=35.0, crit_multiplier=3.2), 0.0, True),
        (gd.find_gem("Poisonburst Arrow"), _make_stats(speed=2.6, crit_chance=38.0, crit_multiplier=3.1, poison_dps=180_000.0, poison_chance=75.0, poison_stacks_max=4, poisons_per_use=2, ailment_dps=180_000.0, first_ailment_dps=85_000.0, ailment_seconds=3.5), 180_000.0, False),
        (gd.find_gem("Arc"), _make_stats(speed=0.4, crit_chance=15.0, crit_multiplier=2.5, ignite_dps=50_000.0, ignite_chance=60.0, ailment_dps=50_000.0, first_ailment_dps=40_000.0, ailment_seconds=1.5), 50_000.0, False),
    ]
    for gem, st, ailments, charged in cases:
        fast = _UseClock(gem, st, ailments, charged, 0.25)
        ref = _RefUseClock(gem, st, ailments, charged, 0.25)
        for trial in range(3):
            fast.begin(random.Random(100 + trial))
            ref.begin(random.Random(100 + trial))
            for step in range(120):
                share = 0.0 if step % 17 == 0 else (0.85 if step % 3 else 1.0)
                target = step % 23 != 0
                assert fast.advance(share, target) == ref.advance(share, target)
                if step % 19 == 0:
                    fast.interrupt()
                    ref.interrupt()


def test_hit_and_burn_matches_reference_generator_implementation() -> None:
    def ref_hit_and_burn(
        first: float, use: float, life: float, hit: float, burns: list[float], lasts: float,
        reaches: float, least: float = 0.0, crit: tuple[float, float, int] = (0.0, 0.0, 1),
    ) -> tuple[float, float]:
        if life <= 0:
            return max(first, least), max(first, least)
        best = attack = math.inf
        reaches, top = max(1.0, reaches), burns[-1]
        chance, bonus, rolls = crit
        ordinary = hit / (1.0 + chance * bonus) / rolls
        uses = max(1, math.ceil((life - top * (lasts - use)) / (hit + top * use) - 1e-6))
        burnt = sum(burns[:uses - 1]) * min(use, lasts)
        while uses <= len(burns):
            busy = first + (reaches * uses - 1.0) * use
            if busy >= best:
                break
            none, *some = _critical_hits(uses * rolls, chance)
            weakest = burns[uses - 1] * (none + (1.0 - none) / (1.0 + bonus))
            wait = (none * max(0.0, life - uses * rolls * ordinary - burnt) + sum(
                share * max(0.0, life - (uses * rolls + k * bonus) * ordinary - burnt) for k, share in enumerate(some, 1)
            ) / (1.0 + bonus)) / weakest
            if wait <= lasts:
                if busy + wait >= best:
                    break
                best, attack = busy + wait, busy
            burnt += burns[uses - 1] * min(use, lasts)
            uses += 1
        if best == math.inf:
            best = attack = _whole_uses(first, use, life, hit + top * use, reaches,
                                        crit=(chance, bonus * hit / (hit + top * use), rolls))
        if hit > 0.0 and (plain := _whole_uses(first, use, life, hit, reaches, crit=crit)) < best:
            best = attack = plain
        return max(best, least), min(max(best, least), max(attack, least))

    burns = [20_000.0 * (1.0 + 0.04 * i) for i in range(40)]
    test_cases = [
        (0.35, 0.4, 0.0, 40_000.0, burns, 4.0, 1.5, 0.2, (0.35, 2.4, 1)),
        (0.35, 0.4, 5.0, 40_000.0, burns, 4.0, 1.5, 0.0, (0.35, 2.4, 1)),  # tiny life/hit < 0.001
        (0.35, 0.4, 30_000.0, 40_000.0, burns, 4.0, 1.8, 0.35, (0.0, 2.0, 1)),
        (0.35, 0.4, 95_000.0, 40_000.0, burns, 4.0, 1.8, 0.35, (0.42, 2.8, 1)),
        (0.35, 0.4, 240_000.0, 40_000.0, burns, 4.0, 2.4, 0.35, (0.38, 2.2, 3)),
        (0.35, 0.4, 120_000.0, 0.0, burns, 4.0, 1.0, 0.35, (0.50, 2.5, 2)),
        (0.35, 0.4, 200_000.0, 60_000.0, burns, 4.0, 1.0, 0.0, (1.0, 2.5, 2)),
        (0.35, 0.4, 9_500_000.0, 40_000.0, burns, 4.0, 1.0, 0.0, (0.35, 2.4, 1)),  # best == inf fallback
        (0.35, 0.4, 70_000.0, 80_000.0, [500.0] * 40, 4.0, 1.2, 0.0, (0.45, 3.0, 1)),  # plain < best
    ]
    for args in test_cases:
        assert _hit_and_burn(*args) == ref_hit_and_burn(*args)
