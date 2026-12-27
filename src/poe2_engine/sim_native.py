"""Optional native C simulation kernel bindings (`_sim_kernel.dll` / `.so` / `.dylib`).

Provides exact bit-for-bit CPython MT19937 parity and native C implementations for:
  - Kernel A: `uses_to_kill_c`, `whole_uses_c`, `hit_and_burn_c`
  - Kernel B: `boss_trial_loop_c` (full Monte Carlo tick loop of `simulate_boss_encounter`)
  - Kernel C: `prepare_map_run_native` / `run_map_packs_and_rares_c` (Section 2 packs + Section 3 rares of `simulate_map_run`)

Safety guarantees:
  - Safe to import on Pyodide / WASM / any platform without a compiled library (never raises on import).
  - Respects `POE2_DISABLE_NATIVE_SIM=1` dynamically at runtime so tests and parity checks can toggle native vs Python.
  - Verifies ABI version and C struct sizes on load; disables native acceleration cleanly on any mismatch.
"""

from __future__ import annotations

import math
import os
import random
import struct
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

try:
    import ctypes
    from ctypes import (
        POINTER,
        Structure,
        byref,
        c_double,
        c_int32,
        c_int64,
        c_uint32,
        sizeof,
    )
    _HAS_CTYPES = True
except Exception:  # pragma: no cover - Pyodide / restricted runtimes
    ctypes = None  # type: ignore[assignment]
    _HAS_CTYPES = False

EXPECTED_ABI_VERSION = 6
MT_N = 624
MAX_SCRIPT_ACTIONS = 16
MAX_ACTION_HITS = 10
MAX_SCRIPT_GROUPS = 16
MAX_PHASE_BREAKS = 16
MAX_CLIP_PARTS = 16
MAX_FRESH_BURNS = 64
MAX_GL_PAIRS = 64

PRESET_CODES: dict[str | None, int] = {
    "basic": 0,
    "standard": 1,
    "juiced": 2,
    "heavy": 3,
    "stress": 4,
    None: 5,
}

MAP_FAILURE_CAUSES: dict[int, str] = {
    1: "pack",
    2: "ground",
    3: "rare",
    4: "boss_timeout",
}


def _env_disabled() -> bool:
    val = os.environ.get("POE2_DISABLE_NATIVE_SIM")
    if not val:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on")


def _library_candidates() -> tuple[Path, ...]:
    here = Path(__file__).resolve().parent
    if sys.platform == "win32":
        return (here / "_sim_kernel.dll",)
    if sys.platform == "darwin":
        return (here / "_sim_kernel.dylib", here / "_sim_kernel.so")
    return (here / "_sim_kernel.so",)


if _HAS_CTYPES:

    class MTState(Structure):
        _fields_ = [
            ("mt", c_uint32 * MT_N),
            ("index", c_int32),
        ]

    class MitigationCurve(Structure):
        _fields_ = [
            ("mode", c_int32),
            ("_pad", c_int32),
            ("max_hit", c_double),
            ("pool", c_double),
            ("armour", c_double),
            ("armour_ratio", c_double),
            ("max_pdr", c_double),
            ("res_mult", c_double),
            ("other_mult", c_double),
        ]

    class ScriptMoveC(Structure):
        _fields_ = [
            ("windup", c_double),
            ("phys", c_double),
            ("ele", c_double),
            ("blood", c_double),
            ("heavy", c_int32),
            ("sure", c_int32),
        ]

    class ScriptActionC(Structure):
        _fields_ = [
            ("busy", c_double),
            ("cooldown", c_double),
            ("group_id", c_int32),
            ("n_hits", c_int32),
            ("hits", ScriptMoveC * MAX_ACTION_HITS),
        ]

    class ScriptBarrageC(Structure):
        _fields_ = [
            ("count", c_int32),
            ("_pad", c_int32),
            ("windup", c_double),
            ("spacing", c_double),
            ("immune", c_double),
            ("chance", c_double),
            ("phys", c_double),
            ("ele", c_double),
        ]

    class BossScriptC(Structure):
        _fields_ = [
            ("has_script", c_int32),
            ("n_opening", c_int32),
            ("n_later", c_int32),
            ("beam_index", c_int32),
            ("has_corridor", c_int32),
            ("has_chain", c_int32),
            ("downtime", c_double),
            ("corridor_at", c_double),
            ("chain_after", c_double),
            ("away", c_double),
            ("away_within", c_double),
            ("corridor", ScriptBarrageC),
            ("chain", ScriptBarrageC),
            ("opening", ScriptActionC * MAX_SCRIPT_ACTIONS),
            ("later", ScriptActionC * MAX_SCRIPT_ACTIONS),
        ]

    class BossTrialParams(Structure):
        _fields_ = [
            ("runs", c_int32),
            ("extra_portals", c_int32),
            ("stop_on_death", c_int32),
            ("n_phase_breaks", c_int32),
            ("phase_breaks", c_double * MAX_PHASE_BREAKS),
            ("scripted_post_phase_attack", c_int32),
            ("has_conv", c_int32),

            ("dt", c_double),
            ("boss_hp", c_double),
            ("boss_timeout_seconds", c_double),
            ("damage_required", c_double),
            ("eff_boss_hit_interval", c_double),
            ("eff_boss_slam_interval", c_double),
            ("boss_interval_mult", c_double),
            ("enfeeble_boss_dmg_mult", c_double),
            ("base_phys_hit", c_double),
            ("base_ele_hit", c_double),
            ("base_chaos_hit", c_double),
            ("slam_phys", c_double),
            ("slam_ele", c_double),
            ("slam_chaos", c_double),
            ("arena_dot_eff_ps", c_double),
            ("arena_tick", c_double),

            ("max_life", c_double),
            ("max_es", c_double),
            ("es_cap", c_double),
            ("max_mana", c_double),
            ("pool", c_double),
            ("mom_frac", c_double),
            ("chaos_es_mult", c_double),

            ("init_life", c_double),
            ("init_es", c_double),
            ("init_mana", c_double),
            ("init_life_flask_charges", c_double),
            ("init_mana_flask_charges", c_double),
            ("init_es_recharge_delay", c_double),
            ("init_ghost_shrouds", c_int32),
            ("_pad0", c_int32),
            ("init_conv_cd", c_double),
            ("init_ghost_shroud_timer", c_double),
            ("init_ghost_regen_timer", c_double),
            ("init_conv_uninterruptible", c_double),
            ("init_ton_timer", c_double),

            ("phys_taken", MitigationCurve),
            ("ele_taken", MitigationCurve),
            ("chaos_taken", MitigationCurve),

            ("calm_evade", c_double),
            ("calm_deflect", c_double),
            ("calm_taken", c_double),
            ("hit_evade", c_double),
            ("hit_deflect", c_double),
            ("hit_taken", c_double),

            ("block_p", c_double),
            ("spell_block_p", c_double),
            ("dmg_taken_on_block", c_double),
            ("deflect_mult", c_double),
            ("kite_avoid_p", c_double),
            ("slam_dodge_p", c_double),
            ("dodge_pause_s", c_double),
            ("blink_cooldown", c_double),
            ("stats_evasion", c_double),

            ("rec_m", c_double),
            ("es_delay_cfg", c_double),
            ("es_recharge_ps", c_double),
            ("life_recharge_ps", c_double),
            ("mana_gain", c_double),
            ("upkeep", c_double),
            ("mana_needed", c_double),
            ("raw_skill_cost", c_double),
            ("mana_flask_at", c_double),
            ("life_flask_at", c_double),
            ("life_flask_total", c_double),
            ("mana_flask_total", c_double),
            ("life_flask_rate", c_double),
            ("mana_flask_rate", c_double),

            ("lf_capacity", c_double),
            ("lf_cost", c_double),
            ("lf_duration", c_double),
            ("lf_gain", c_double),
            ("lf_instant", c_double),
            ("lf_regen", c_double),
            ("lf_lasts", c_int32),

            ("mf_lasts", c_int32),
            ("mf_capacity", c_double),
            ("mf_cost", c_double),
            ("mf_duration", c_double),
            ("mf_gain", c_double),
            ("mf_instant", c_double),
            ("mf_regen", c_double),

            ("life_regen_tick", c_double),
            ("es_regen_tick", c_double),
            ("es_leech_tick", c_double),
            ("life_gain_tick", c_double),
            ("leech_tick", c_double),
            ("life_remnant_gain", c_double),
            ("life_spend_ps", c_double),
            ("es_sacrifice_ps", c_double),
            ("es_sacrifice_pct_on_cast", c_double),
            ("es_sacrifice_more", c_double),
            ("es_cost_drain_ps", c_double),
            ("es_pause", c_double),
            ("self_ignite_dps", c_double),
            ("max_infernal_flame", c_double),
            ("infernal_nuke", c_double),

            ("conv_mana_cost", c_double),
            ("conv_cast_rate", c_double),
            ("conv_duration", c_double),
            ("conv_cooldown", c_double),

            ("base_uptime", c_double),
            ("damage_tick", c_double),
            ("ailment_tick", c_double),
            ("flows", c_double),
            ("cc_duration_s", c_double),
            ("cc_rate_per_s", c_double),

            ("stagger_delay_s", c_double),
            ("stagger_echo_ratio", c_double),
            ("stagger_is_dot", c_int32),

            ("can_overleech", c_int32),
            ("life_leech_overflow", c_int32),
            ("has_paid_overflow_fraction", c_int32),
            ("paid_overflow_fraction", c_double),
            ("life_leech_full_factor", c_double),

            ("chaos_immune", c_int32),
            ("normal_chaos_es", c_int32),
            ("eternal_life", c_int32),
            ("blood_magic", c_int32),
            ("has_infernal_flame", c_int32),
            ("no_life_flask_recovery", c_int32),
            ("has_ghost_dance", c_int32),
            ("has_time_of_need", c_int32),
            ("has_alchemist_boon", c_int32),
            ("has_blink", c_int32),
            ("is_passive_dmg", c_int32),
            ("pays_es", c_int32),

            ("has_uses", c_int32),
            ("use_ailments", c_int32),
            ("use_rate", c_double),
            ("use_crit", c_double),
            ("use_bonus", c_double),
            ("use_lost", c_double),
            ("use_chance", c_double),
            ("use_ordinary", c_double),
            ("use_rolls", c_double),
            ("use_many", c_double),
            ("use_limit", c_int32),
            ("use_steps", c_int32),
            ("use_each", c_int32),

            ("has_clips", c_int32),
            ("clip_size", c_double),
            ("clip_rate", c_double),
            ("clip_reload", c_double),
            ("clip_steady", c_double),
            ("clip_firing_share", c_double),
            ("clip_n_parts", c_int32),
            ("_pad1", c_int32),
            ("clip_part_window", c_double * MAX_CLIP_PARTS),
            ("clip_part_percent", c_double * MAX_CLIP_PARTS),

            ("ghost_shroud_interval", c_double),
            ("ghost_shroud_cap", c_int32),
            ("ghost_timer_runs_at_cap", c_int32),
            ("reset_ghost_shrouds", c_int32),
            ("_pad_gd", c_int32),

            ("clip_consume_factor", c_double),
            ("clip_head_start", c_int32),
            ("_pad_clip", c_int32),

            ("es_loss_ps", c_double),
            ("life_flask_instant_amt", c_double),
            ("conv_early_end_resumes_cd", c_int32),
            ("_pad_v5", c_int32),
        ]

    class BossTrialResult(Structure):
        _fields_ = [
            ("kills", c_int32),
            ("first_attempt_kills", c_int32),
            ("survivals", c_int32),
            ("one_shot_deaths", c_int32),
            ("attrition_deaths", c_int32),
            ("completed_runs", c_int32),
            ("total_kill_ttk", c_double),
            ("total_elapsed_all", c_double),
            ("elapsed_combat", c_double),
            ("total_realized_dps", c_double),
            ("total_mana_uptime", c_double),
            ("total_dmg_progress", c_double),
        ]

    class MapPlanPackC(Structure):
        _fields_ = [
            ("count", c_int32),
            ("magic", c_int32),
            ("gap", c_double),
            ("has_next", c_int32),
            ("next_magic", c_int32),
            ("next_count", c_int32),
            ("_pad", c_int32),
            ("next_gap", c_double),
            ("next_contact", c_double),
        ]

    class MapRunParams(Structure):
        _fields_ = [
            ("eff_num_packs", c_int32),
            ("mobs_per_pack", c_int32),
            ("num_rares", c_int32),
            ("has_map_plan", c_int32),
            ("has_device", c_int32),
            ("init_portals_left", c_int32),
            ("init_ghost_shrouds", c_int32),
            ("has_conv", c_int32),

            ("mob_hp", c_double),
            ("rare_hp", c_double),
            ("pack_hit", c_double),
            ("rare_burst_hit", c_double),
            ("boss_timeout_seconds", c_double),
            ("eff_pack_dist", c_double),
            ("move_mps", c_double),
            ("travel_scale", c_double),
            ("coverage", c_double),

            ("sc_mspd", c_double),
            ("sc_mdmg", c_double),
            ("sc_rare_hp", c_double),
            ("sc_rec", c_double),
            ("sc_shock_p", c_double),
            ("sc_ambush_p", c_double),
            ("sc_ground_p", c_double),

            ("max_life", c_double),
            ("max_es", c_double),
            ("es_cap", c_double),
            ("max_mana", c_double),
            ("mom_frac", c_double),
            ("chaos_es_mult", c_double),
            ("stats_evasion", c_double),
            ("stats_armour", c_double),
            ("stats_speed", c_double),
            ("stats_hits_per_use", c_double),
            ("stats_mana_cost", c_double),
            ("stats_clip_bonus", c_double),
            ("stats_ailment_seconds", c_double),
            ("stats_es_sacrifice_pct_on_cast", c_double),
            ("stats_es_sacrifice_more", c_double),
            ("stats_life_leech_rate", c_double),
            ("stats_life_on_hit_rate", c_double),
            ("stats_mana_leech_rate", c_double),

            ("phys_damage", MitigationCurve),
            ("ele_damage", MitigationCurve),
            ("chaos_damage", MitigationCurve),

            ("calm_evade", c_double),
            ("calm_deflect", c_double),
            ("calm_taken", c_double),
            ("hit_evade", c_double),
            ("hit_deflect", c_double),
            ("hit_taken", c_double),

            ("block_p", c_double),
            ("spell_block_p", c_double),
            ("dmg_taken_on_block", c_double),
            ("deflect_mult", c_double),

            ("pressure_mult", c_double),
            ("crit_chance", c_double),
            ("crit_mult", c_double),
            ("break_armour", c_double),
            ("ele_amp", c_double),
            ("ele_extra", c_double),
            ("phys_extra", c_double),
            ("chaos_extra", c_double),
            ("ele_res_mult", c_double),
            ("chaos_res_mult", c_double),

            ("eff_dps", c_double),
            ("pack_curse_factor", c_double),
            ("pack_base_dps", c_double),
            ("pack_min_clear_s", c_double),
            ("first_hit_s", c_double),
            ("neutralize_rate", c_double),
            ("cc_pack_frac", c_double),
            ("eff_range_buf", c_double),
            ("single_mob_raw", c_double),
            ("use_setup_s", c_double),
            ("pack_use_s", c_double),
            ("pack_use_hit", c_double),
            ("pack_runs", c_int32),
            ("pack_crit_rolls", c_int32),
            ("pack_crit_chance", c_double),
            ("pack_crit_bonus", c_double),
            ("has_pack_fresh", c_int32),
            ("n_pack_fresh_burns", c_int32),
            ("pack_fresh_hit_share", c_double),
            ("pack_fresh_hit", c_double),
            ("pack_fresh_burns", c_double * MAX_FRESH_BURNS),

            ("has_pack_burn", c_int32),
            ("_pad0", c_int32),
            ("pack_burn_mean", c_double),
            ("pack_burn_channel", c_double),

            ("mana_drain_ps_map", c_double),
            ("pack_upfront", c_double),
            ("pack_life_drain", c_double),
            ("pack_sacrifice", c_double),
            ("pack_es_drain", c_double),
            ("pack_pays_es", c_int32),
            ("uses_mana", c_int32),

            ("mana_regen", c_double),
            ("mana_kill", c_double),
            ("pack_mana_income", c_double),
            ("passive_life_regen", c_double),
            ("life_kill", c_double),
            ("es_regen", c_double),
            ("es_leech", c_double),
            ("es_kill", c_double),
            ("es_delay_cfg", c_double),
            ("es_recharge_map_ps", c_double),
            ("life_recharge_map_ps", c_double),
            ("remnants_ps", c_double),

            ("pack_leech_runs", c_int32),
            ("rare_leech_runs", c_int32),
            ("pack_leech_hit", c_double),
            ("pack_leech_rate_life", c_double),
            ("pack_leech_left_life", c_double),
            ("pack_leech_rate_es", c_double),
            ("pack_leech_left_es", c_double),
            ("pack_leech_rate_mana", c_double),
            ("pack_leech_left_mana", c_double),

            ("rare_leech_rate_life", c_double),
            ("rare_leech_left_life", c_double),
            ("rare_leech_rate_es", c_double),
            ("rare_leech_left_es", c_double),
            ("rare_leech_rate_mana", c_double),
            ("rare_leech_left_mana", c_double),

            ("flask_mult", c_double),
            ("flask_gain_default", c_double),
            ("mana_charge_loss", c_int32),
            ("life_charge_loss", c_int32),

            ("lf_capacity", c_double),
            ("lf_cost", c_double),
            ("lf_duration", c_double),
            ("lf_gain", c_double),
            ("lf_instant", c_double),
            ("lf_regen", c_double),
            ("lf_lasts", c_int32),
            ("life_flask_total", c_double),

            ("mf_capacity", c_double),
            ("mf_cost", c_double),
            ("mf_duration", c_double),
            ("mf_gain", c_double),
            ("mf_instant", c_double),
            ("mf_regen", c_double),
            ("mf_lasts", c_int32),
            ("mana_flask_total", c_double),

            ("rare_dps", c_double),
            ("rare_drain", c_double),
            ("rare_income", c_double),
            ("rare_range_buffer", c_double),
            ("rare_first_hit", c_double),
            ("cc_rare_frac", c_double),
            ("rare_dodge", c_double),
            ("rare_pause", c_double),
            ("rare_inc_dmg_mult", c_double),
            ("rare_upfront", c_double),
            ("rare_life_drain", c_double),
            ("rare_es_drain", c_double),
            ("rare_pays_es", c_int32),
            ("rare_crit_rolls", c_int32),
            ("rare_clip_bonus", c_double),
            ("rare_use_s", c_double),
            ("rare_ailment_seconds", c_double),
            ("rare_crit_chance", c_double),
            ("rare_crit_bonus", c_double),
            ("has_rare_fresh", c_int32),
            ("n_rare_fresh_burns", c_int32),
            ("rare_fresh_hit_share", c_double),
            ("rare_fresh_burns", c_double * MAX_FRESH_BURNS),

            ("has_rare_burn", c_int32),
            ("_pad1", c_int32),
            ("rare_burn_mean", c_double),
            ("rare_burn_channel", c_double),

            ("rare_life_income", c_double),
            ("rare_es_leech", c_double),
            ("rare_mana_regen", c_double),
            ("rare_life_leech_rate", c_double),
            ("rare_life_on_kill", c_double),
            ("rare_es_on_kill", c_double),
            ("rare_mana_on_kill", c_double),

            ("pack_ll_overflow", c_int32),
            ("pack_has_paid_ov", c_int32),
            ("pack_paid_ov", c_double),
            ("pack_ll_full_factor", c_double),

            ("rare_ll_overflow", c_int32),
            ("rare_has_paid_ov", c_int32),
            ("rare_paid_ov", c_double),
            ("rare_ll_full_factor", c_double),

            ("conv_mana_cost", c_double),
            ("conv_cast_rate", c_double),
            ("conv_duration", c_double),
            ("conv_cooldown", c_double),

            ("has_stagger", c_int32),
            ("stagger_is_dot", c_int32),
            ("prevented_ratio", c_double),
            ("stagger_seconds", c_double),

            ("life_only", c_int32),
            ("chaos_immune", c_int32),
            ("normal_chaos_es", c_int32),
            ("eternal_life", c_int32),
            ("no_life_flask_recovery", c_int32),
            ("has_ghost_dance", c_int32),
            ("has_time_of_need", c_int32),
            ("ghost_shroud_cap", c_int32),
            ("ghost_shroud_interval", c_double),
            ("ghost_timer_runs_at_cap", c_int32),
            ("_pad_gd", c_int32),

            ("stats_clip_window", c_double),
            ("stats_clip_cycle_s", c_double),
            ("rare_clip_window", c_double),
            ("rare_clip_cycle_s", c_double),

            ("rare_sacrifice", c_double),
            ("rare_es_sac_thresh", c_double),
            ("rare_es_sac_div", c_double),
            ("conv_early_end_resumes_cd", c_int32),
            ("flask_carry_fractions", c_int32),
        ]

    class MapRunResult(Structure):
        _fields_ = [
            ("life", c_double),
            ("es", c_double),
            ("mana", c_double),
            ("life_flask_charges", c_double),
            ("mana_flask_charges", c_double),
            ("es_recharge_delay", c_double),
            ("ghost_shrouds", c_int32),
            ("map_portals_left", c_int32),
            ("ghost_shroud_timer", c_double),
            ("ghost_regen_timer", c_double),
            ("conv_cd_map", c_double),
            ("conv_active", c_double),
            ("ton_timer_map", c_double),

            ("travel_t", c_double),
            ("pack_t", c_double),
            ("portal_penalty_t", c_double),
            ("dead", c_int32),
            ("had_death", c_int32),
            ("mana_starved_contacts", c_int32),
            ("first_failure_code", c_int32),
        ]

    class SuitePackC(Structure):
        _fields_ = [
            ("count", c_int32),
            ("magic", c_int32),
            ("has_next", c_int32),
            ("next_magic", c_int32),
            ("next_count", c_int32),
            ("next_gl_idx", c_int32),
            ("gap", c_double),
            ("next_gap", c_double),
        ]

    class StaticMapJobC(Structure):
        _fields_ = [
            ("seed_idx", c_int32),
            ("runs", c_int32),
            ("has_map_plan", c_int32),
            ("has_device", c_int32),
            ("eff_num_packs", c_int32),
            ("mobs_per_pack", c_int32),
            ("num_rares", c_int32),
            ("softcore_portals", c_int32),
            ("pack_offset", c_int32),
            ("n_packs", c_int32),
            ("preset_code", c_int32),
            ("_pad", c_int32),

            ("mob_hp", c_double),
            ("rare_hp", c_double),
            ("pack_hit", c_double),
            ("rare_burst_hit", c_double),
            ("distance_between_packs", c_double),
            ("boss_timeout_seconds", c_double),
            ("boss_base_hp", c_double),
            ("bp_base_phys_hit", c_double),
            ("bp_base_ele_hit", c_double),
            ("bp_base_chaos_hit", c_double),
            ("bp_slam_phys", c_double),
            ("bp_slam_ele", c_double),
            ("bp_slam_chaos", c_double),

            ("sc_range_comp", c_double),
            ("sc_mspd", c_double),
            ("sc_mdmg", c_double),
            ("sc_rare_hp", c_double),
            ("sc_rec", c_double),
            ("sc_extra_res", c_double),
            ("sc_shock_p", c_double),
            ("sc_ambush_p", c_double),
            ("sc_ground_p", c_double),

            ("dev_armour", c_double),
            ("dev_shield", c_double),
            ("dev_evasion", c_double),
            ("dev_accuracy", c_double),
            ("dev_cooldown", c_double),
            ("dev_crit_chance", c_double),
            ("dev_crit_bonus", c_double),
            ("dev_crit_defence", c_double),
            ("dev_enfeeble", c_double),
            ("dev_slow", c_double),
            ("dev_weakness", c_double),
            ("dev_chill", c_double),
            ("dev_flask", c_double),
            ("dev_curse_loss", c_double),
            ("dev_threshold", c_double),
            ("dev_stun_threshold", c_double),
            ("dev_stun", c_double),
            ("dev_ailments", c_double),
            ("dev_armour_break", c_double),
            ("dev_bleed", c_double),
            ("dev_poison", c_double),
            ("dev_penetration", c_double),
            ("dev_max_loss", c_double),
            ("dev_add_ele", c_double),
            ("dev_add_chaos", c_double),
            ("is_irradiated", c_int32),
            ("_pad_irr", c_int32),
        ]

    class ResInputsC(Structure):
        _fields_ = [
            ("ele", c_double),
            ("raw_total", c_double),
            ("total_1", c_double),
            ("phys_25", c_double),
            ("non_chaos", c_double),
            ("cd_den", c_double),
            ("bonus", c_double),
            ("one_plus_bonus", c_double),
            ("is_attack", c_int32),
            ("has_cd", c_int32),
        ]

    class RareBundleTemplateC(Structure):
        _fields_ = [
            ("valid", c_int32),
            ("rare_pays_es", c_int32),
            ("rare_crit_rolls", c_int32),
            ("has_rare_fresh", c_int32),
            ("n_rare_fresh_burns", c_int32),
            ("has_rare_burn", c_int32),
            ("rare_leech_runs", c_int32),
            ("rare_ll_overflow", c_int32),
            ("rare_has_paid_ov", c_int32),
            ("_pad", c_int32),

            ("rare_drain", c_double),
            ("rare_income", c_double),
            ("rare_range_buffer_base", c_double),
            ("rare_first_hit", c_double),
            ("cc_rare_frac", c_double),
            ("rare_dodge", c_double),
            ("rare_pause", c_double),
            ("rare_upfront", c_double),
            ("rare_life_drain", c_double),
            ("rare_es_drain", c_double),
            ("rare_clip_bonus", c_double),
            ("rare_clip_window", c_double),
            ("rare_clip_cycle_s", c_double),
            ("rare_use_s", c_double),
            ("rare_ailment_seconds", c_double),
            ("rare_crit_chance", c_double),
            ("rare_crit_bonus", c_double),
            ("rare_fresh_hit_share", c_double),
            ("rare_fresh_shares", c_double * MAX_FRESH_BURNS),
            ("rare_burn_mean", c_double),
            ("rare_burn_channel", c_double),
            ("rare_life_income", c_double),
            ("rare_es_leech", c_double),
            ("rare_mana_regen", c_double),
            ("rare_life_leech_rate", c_double),
            ("rare_life_on_kill", c_double),
            ("rare_es_on_kill", c_double),
            ("rare_mana_on_kill", c_double),
            ("rare_leech_rate_life", c_double),
            ("rare_leech_left_life", c_double),
            ("rare_leech_rate_es", c_double),
            ("rare_leech_left_es", c_double),
            ("rare_leech_rate_mana", c_double),
            ("rare_leech_left_mana", c_double),
            ("rare_paid_ov", c_double),
            ("rare_ll_full_factor", c_double),
            ("rare_sacrifice", c_double),
            ("rare_es_sac_thresh", c_double),
            ("rare_es_sac_div", c_double),
        ]

    class MapOptionTemplateC(Structure):
        _fields_ = [
            ("base_params", MapRunParams),

            ("engage_dist_mult", c_double),
            ("base_move_mps", c_double),
            ("base_evade_p", c_double),
            ("irr_base_evade_p", c_double),
            ("deflect_p", c_double),
            ("evade_cap", c_double),
            ("evasion_after_share", c_double),
            ("deflect_after_val", c_double),
            ("dmg_taken_after_hit", c_double),
            ("min_ele_res", c_double),
            ("base_eff_dps", c_double),
            ("base_pack_curse_factor", c_double),
            ("base_tc_curse_up", c_double),
            ("base_enf_curse_up", c_double),
            ("base_pack_min_clear_s", c_double),
            ("cooldown_interval", c_double),
            ("cooldown_floor_mult", c_double),
            ("base_cc_pack_frac", c_double),
            ("range_buffer_base", c_double),
            ("sk_up_times_rot", c_double),
            ("pack_fresh_shares", c_double * MAX_FRESH_BURNS),

            ("rare_eff_dps", c_double),
            ("single_rare_eff_dps", c_double),

            ("next_contact_base", c_double * MAX_GL_PAIRS),

            ("res_in_stats", ResInputsC),
            ("res_in_boss", ResInputsC),
            ("res_in_rare", ResInputsC),
            ("res_in_single", ResInputsC),

            ("rare_bundles", RareBundleTemplateC * 2),

            ("tc_active", c_int32),
            ("has_enfeeble_buff", c_int32),
            ("has_off_curse_map", c_int32),
            ("needs_cooldown_check", c_int32),
            ("has_rare_stats", c_int32),
            ("has_single_rare_fallback", c_int32),
            ("boss_tpl_idx", c_int32),
            ("_pad", c_int32),
        ]

    class BossSuiteTemplateC(Structure):
        _fields_ = [
            ("base_params", BossTrialParams),

            ("max_life_overleech", c_double),
            ("base_boss_interval_mult", c_double),
            ("base_enfeeble_dmg_mult", c_double),
            ("bp_hit_interval", c_double),
            ("bp_slam_interval", c_double),
            ("bp_arena_dot_dps", c_double),
            ("arena_dot_res_mult", c_double),
            ("es_recharge_base", c_double),
            ("life_recharge_base", c_double),
            ("life_flask_base", c_double),
            ("life_regen_pos", c_double),
            ("es_regen_val", c_double),
            ("es_leech_val", c_double),
            ("life_gain_base", c_double),
            ("life_leech_val", c_double),
            ("phase_fracs", c_double * MAX_PHASE_BREAKS),
            ("phases", c_int32),
            ("has_phase_thresholds", c_int32),
            ("irr_calm_evade", c_double),
            ("irr_hit_evade", c_double),
        ]

    class MapJobOutC(Structure):
        _fields_ = [
            ("completed_runs", c_int32),
            ("completions", c_int32),
            ("survivals", c_int32),
            ("mana_starved", c_int32),
            ("fail_pack", c_int32),
            ("fail_ground", c_int32),
            ("fail_rare", c_int32),
            ("fail_boss_death", c_int32),
            ("fail_boss_timeout", c_int32),
            ("_pad", c_int32),
            ("total_time", c_double),
            ("total_pack_time", c_double),
            ("total_travel_time", c_double),
            ("total_boss_time", c_double),
            ("total_raw_elapsed", c_double),
        ]


_LIB: Any = None
LIB_PATH: Path | None = None
DLL_LOADED: bool = False
_LOAD_ERROR: str = ""


def _load_library() -> tuple[Any, Path | None, bool, str]:
    if not _HAS_CTYPES or sys.platform in ("emscripten", "wasi"):
        return None, None, False, "non-native platform"
    for cand in _library_candidates():
        if not cand.is_file():
            continue
        try:
            lib = ctypes.CDLL(str(cand))
            lib.sim_kernel_abi_version.argtypes = []
            lib.sim_kernel_abi_version.restype = c_int32
            if int(lib.sim_kernel_abi_version()) != EXPECTED_ABI_VERSION:
                return None, cand, False, "ABI version mismatch"

            # Verify exact struct layout parity between C compiler and ctypes.
            lib.sim_kernel_struct_sizes.argtypes = [POINTER(c_int32)]
            lib.sim_kernel_struct_sizes.restype = None
            lib.sim_kernel_map_result_size.argtypes = []
            lib.sim_kernel_map_result_size.restype = c_int32
            sizes = (c_int32 * 7)()
            lib.sim_kernel_struct_sizes(sizes)
            expected = (
                sizeof(MTState),
                sizeof(MitigationCurve),
                sizeof(BossScriptC),
                sizeof(BossTrialParams),
                sizeof(BossTrialResult),
                sizeof(MapPlanPackC),
                sizeof(MapRunParams),
            )
            if tuple(sizes) != expected or int(lib.sim_kernel_map_result_size()) != sizeof(MapRunResult):
                return None, cand, False, f"struct size mismatch: C={tuple(sizes)} py={expected}"

            lib.sim_kernel_suite_struct_sizes.argtypes = [POINTER(c_int32)]
            lib.sim_kernel_suite_struct_sizes.restype = None
            suite_sizes = (c_int32 * 7)()
            lib.sim_kernel_suite_struct_sizes(suite_sizes)
            expected_suite = (
                sizeof(SuitePackC),
                sizeof(StaticMapJobC),
                sizeof(ResInputsC),
                sizeof(RareBundleTemplateC),
                sizeof(MapOptionTemplateC),
                sizeof(BossSuiteTemplateC),
                sizeof(MapJobOutC),
            )
            if tuple(suite_sizes) != expected_suite:
                return None, cand, False, f"suite struct size mismatch: C={tuple(suite_sizes)} py={expected_suite}"

            # Bind MT19937 functions
            lib.mt_init_from_state.argtypes = [POINTER(MTState), POINTER(c_uint32), c_int32]
            lib.mt_init_from_state.restype = None
            lib.mt_export_state.argtypes = [POINTER(MTState), POINTER(c_uint32), POINTER(c_int32)]
            lib.mt_export_state.restype = None
            lib.mt_seed_int64.argtypes = [POINTER(MTState), c_int64]
            lib.mt_seed_int64.restype = None
            lib.mt_seed_uses_int64.argtypes = [POINTER(MTState), c_int64]
            lib.mt_seed_uses_int64.restype = None
            lib.mt_init_by_array.argtypes = [POINTER(MTState), POINTER(c_uint32), c_int32]
            lib.mt_init_by_array.restype = None
            lib.mt_genrand_uint32.argtypes = [POINTER(MTState)]
            lib.mt_genrand_uint32.restype = c_uint32
            lib.mt_random.argtypes = [POINTER(MTState)]
            lib.mt_random.restype = c_double
            lib.mt_uniform.argtypes = [POINTER(MTState), c_double, c_double]
            lib.mt_uniform.restype = c_double
            lib.mt_randbelow.argtypes = [POINTER(MTState), c_uint32]
            lib.mt_randbelow.restype = c_uint32
            lib.mt_fill_random.argtypes = [POINTER(MTState), POINTER(c_double), c_int32]
            lib.mt_fill_random.restype = None
            lib.mt_fill_uniform.argtypes = [POINTER(MTState), c_double, c_double, POINTER(c_double), c_int32]
            lib.mt_fill_uniform.restype = None
            lib.mt_fill_randbelow.argtypes = [POINTER(MTState), c_uint32, POINTER(c_uint32), c_int32]
            lib.mt_fill_randbelow.restype = None

            # Bind Kernel A
            lib.uses_to_kill_c.argtypes = [c_double, c_double, c_double, c_int32]
            lib.uses_to_kill_c.restype = c_double
            lib.whole_uses_c.argtypes = [
                c_double, c_double, c_double, c_double, c_double,
                c_int32, c_double, c_double, c_int32,
            ]
            lib.whole_uses_c.restype = c_double
            lib.hit_and_burn_c.argtypes = [
                c_double, c_double, c_double, c_double,
                POINTER(c_double), c_int32,
                c_double, c_double, c_double,
                c_double, c_double, c_int32,
                POINTER(c_double), POINTER(c_double),
            ]
            lib.hit_and_burn_c.restype = c_int32

            # Bind Kernel B
            lib.boss_trial_loop_c.argtypes = [
                POINTER(BossTrialParams),
                POINTER(BossScriptC),
                POINTER(MTState),
                POINTER(MTState),
                POINTER(BossTrialResult),
            ]
            lib.boss_trial_loop_c.restype = c_int32

            # Bind Kernel C
            lib.map_run_packs_and_rares_c.argtypes = [
                POINTER(MapRunParams),
                POINTER(MapPlanPackC),
                c_int32,
                POINTER(MTState),
                POINTER(MapRunResult),
            ]
            lib.map_run_packs_and_rares_c.restype = c_int32

            # Bind Kernel D (Full-suite batch map+boss kernel)
            lib.run_map_suite_c.argtypes = [
                POINTER(MapOptionTemplateC),
                c_int32,
                POINTER(BossSuiteTemplateC),
                c_int32,
                POINTER(StaticMapJobC),
                POINTER(SuitePackC),
                c_int32,
                POINTER(c_int32),
                c_int64,
                c_int32,
                c_int32,
                c_uint32,
                POINTER(MapJobOutC),
                POINTER(c_int32),
            ]
            lib.run_map_suite_c.restype = c_int32

            return lib, cand, True, ""
        except Exception as exc:
            return None, cand, False, str(exc)
    return None, None, False, "native library not found"


_LIB, LIB_PATH, DLL_LOADED, _LOAD_ERROR = _load_library()
AVAILABLE: bool = DLL_LOADED and not _env_disabled()


def is_available() -> bool:
    """Return True when the native DLL is loaded and not disabled via `POE2_DISABLE_NATIVE_SIM=1`."""
    return DLL_LOADED and not _env_disabled()


def abi_version() -> int:
    if not DLL_LOADED or _LIB is None:
        return 0
    return int(_LIB.sim_kernel_abi_version())


# =========================================================================
# MT19937 State Helpers & Python RNG Sync
# =========================================================================

_PACK_624I = struct.Struct("<624I")
_UNPACK_JOB_OUT = struct.Struct("<10i5d")


def py_rng_to_mt_state(rng: random.Random) -> MTState:
    """Copy CPython `random.Random` state into a C `MTState` struct."""
    _, internal, _ = rng.getstate()
    st = MTState()
    raw = _PACK_624I.pack(*internal[:MT_N])
    ctypes.memmove(st.mt, raw, MT_N * 4)
    st.index = int(internal[MT_N])
    return st


def mt_state_to_py_rng(st: MTState, rng: random.Random) -> None:
    """Copy a C `MTState` struct back into a CPython `random.Random` object."""
    words = _PACK_624I.unpack(bytes(st.mt))
    rng.setstate((3, words + (int(st.index),), None))


def seed_mt_state(seed: Any) -> MTState:
    """Initialize a C `MTState` matching `random.Random(seed)` bit-for-bit."""
    if isinstance(seed, int) and not isinstance(seed, bool) and -0x7FFFFFFFFFFFFFFF <= seed <= 0x7FFFFFFFFFFFFFFF:
        st = MTState()
        _LIB.mt_seed_int64(byref(st), c_int64(seed))
        return st
    return py_rng_to_mt_state(random.Random(seed))


def seed_uses_mt_state(seed: Any) -> MTState:
    """Initialize a C `MTState` matching `random.Random(f'uses-{seed}')` bit-for-bit."""
    if isinstance(seed, int) and not isinstance(seed, bool) and -0x7FFFFFFFFFFFFFFF <= seed <= 0x7FFFFFFFFFFFFFFF:
        st = MTState()
        _LIB.mt_seed_uses_int64(byref(st), c_int64(seed))
        return st
    return py_rng_to_mt_state(random.Random(f"uses-{seed}"))


class MT19937Native:
    """Thin wrapper around the C MT19937 implementation for testing & direct usage."""

    def __init__(self, seed: Any = None) -> None:
        if not is_available():
            raise RuntimeError("Native sim kernel is not available")
        self.state = MTState()
        if seed is not None:
            self.seed(seed)

    def seed(self, seed: Any) -> None:
        self.state = seed_mt_state(seed)

    def from_py_rng(self, rng: random.Random) -> None:
        self.state = py_rng_to_mt_state(rng)

    def to_py_rng(self, rng: random.Random) -> None:
        mt_state_to_py_rng(self.state, rng)

    def random(self) -> float:
        return float(_LIB.mt_random(byref(self.state)))

    def uniform(self, a: float, b: float) -> float:
        return float(_LIB.mt_uniform(byref(self.state), c_double(a), c_double(b)))

    def randrange(self, stop: int) -> int:
        if stop <= 0:
            raise ValueError("empty range for randrange()")
        return int(_LIB.mt_randbelow(byref(self.state), c_uint32(stop)))

    def fill_random(self, n: int) -> list[float]:
        buf = (c_double * n)()
        _LIB.mt_fill_random(byref(self.state), buf, c_int32(n))
        return list(buf)

    def fill_uniform(self, a: float, b: float, n: int) -> list[float]:
        buf = (c_double * n)()
        _LIB.mt_fill_uniform(byref(self.state), c_double(a), c_double(b), buf, c_int32(n))
        return list(buf)

    def fill_randbelow(self, bound: int, n: int) -> list[int]:
        buf = (c_uint32 * n)()
        _LIB.mt_fill_randbelow(byref(self.state), c_uint32(bound), buf, c_int32(n))
        return list(buf)


# =========================================================================
# Mitigation Curve Packing
# =========================================================================

def make_mitigation_curve(
    max_hit_taken: float,
    pool: float,
    armour: float = 0.0,
    *,
    is_phys: bool = False,
    is_ele: bool = False,
    armour_applies_to_ele_pct: float = 0.0,
    ele_res: float = 75.0,
    armour_ratio: float = 10.0,
    max_pdr: float = 0.90,
) -> MitigationCurve:
    """Pack `_prepare_mitigation(...)` parameters into a C `MitigationCurve`."""
    c = MitigationCurve()
    c.max_hit = float(max_hit_taken)
    c.pool = float(pool)
    if max_hit_taken <= 1.0:
        c.mode = 0
        return c
    if armour <= 0.0 or not (is_phys or (is_ele and armour_applies_to_ele_pct > 0.0)):
        c.mode = 1
        return c
    c.mode = 2
    eff_armour = float(armour)
    if is_phys:
        res_mult = 1.0
    else:
        eff_armour *= armour_applies_to_ele_pct / 100.0
        res_mult = max(0.05, 1.0 - min(90.0, ele_res) / 100.0)
    ar = max(1.0, float(armour_ratio))
    mp = min(1.0, max(0.0, float(max_pdr)))
    pdr_mh = min(mp, eff_armour / (eff_armour + ar * max_hit_taken * res_mult))
    other_mult = pool / max(1.0, max_hit_taken * (1.0 - pdr_mh))
    c.armour = eff_armour
    c.armour_ratio = ar
    c.max_pdr = mp
    c.res_mult = res_mult
    c.other_mult = other_mult
    return c


# =========================================================================
# Kernel A: `_uses_to_kill`, `_whole_uses`, `_hit_and_burn`
# =========================================================================

if _HAS_CTYPES:
    _HAB_BUF_SIZE = 128
    _HAB_BURNS_BUF = (c_double * _HAB_BUF_SIZE)()
    _HAB_OUT_BEST = c_double()
    _HAB_OUT_ATTACK = c_double()
    _HAB_OUT_BEST_REF = byref(_HAB_OUT_BEST)
    _HAB_OUT_ATTACK_REF = byref(_HAB_OUT_ATTACK)
    _ARRAY_TYPE_CACHE: dict[int, Any] = {}


def uses_to_kill_c(life: float, crit: float, bonus: float, rolls: int = 1, *, _checked: bool = False) -> float | None:
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return None
    val = _LIB.uses_to_kill_c(life, crit, bonus, rolls)
    return None if math.isnan(val) else val


def whole_uses_c(
    first: float,
    use: float,
    life: float,
    hit: float,
    reaches: float,
    runs: bool = False,
    crit: tuple[float, float, int] = (0.0, 0.0, 1),
    *,
    _checked: bool = False,
) -> float | None:
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return None
    val = _LIB.whole_uses_c(
        first, use, life, hit, reaches,
        1 if runs else 0, crit[0], crit[1], crit[2],
    )
    return None if math.isnan(val) else val


def hit_and_burn_c(
    first: float,
    use: float,
    life: float,
    hit: float,
    burns: list[float] | tuple[float, ...],
    lasts: float,
    reaches: float,
    least: float = 0.0,
    crit: tuple[float, float, int] = (0.0, 0.0, 1),
    *,
    _checked: bool = False,
) -> tuple[float, float] | None:
    """Native C equivalent of `sim._hit_and_burn`. Returns `None` on fallback."""
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return None
    n_burns = len(burns)
    if n_burns <= 0:
        return None
    if n_burns <= _HAB_BUF_SIZE:
        buf = _HAB_BURNS_BUF
        buf[:n_burns] = burns
    else:
        arr_t = _ARRAY_TYPE_CACHE.get(n_burns)
        if arr_t is None:
            arr_t = c_double * n_burns
            _ARRAY_TYPE_CACHE[n_burns] = arr_t
        buf = arr_t(*burns)
    rc = _LIB.hit_and_burn_c(
        first, use, life, hit,
        buf, n_burns,
        lasts, reaches, least,
        crit[0], crit[1], crit[2],
        _HAB_OUT_BEST_REF, _HAB_OUT_ATTACK_REF,
    )
    if rc != 0:
        return None
    return _HAB_OUT_BEST.value, _HAB_OUT_ATTACK.value


# =========================================================================
# Kernel B: `boss_trial_loop_c`
# =========================================================================

@lru_cache(maxsize=32)
def _pack_boss_script(script: Any) -> BossScriptC | None:
    if script is None:
        return None
    if len(script.opening) > MAX_SCRIPT_ACTIONS or len(script.later) > MAX_SCRIPT_ACTIONS:
        return None
    sc = BossScriptC()
    sc.has_script = 1
    sc.n_opening = len(script.opening)
    sc.n_later = len(script.later)
    sc.downtime = float(script.downtime)
    sc.corridor_at = float(script.corridor_at)
    sc.chain_after = float(script.chain_after)
    sc.away = float(script.away)
    sc.away_within = float(script.away_within)

    if script.beam is not None:
        sc.beam_index = script.opening.index(script.beam)
    else:
        sc.beam_index = -1

    if script.corridor is not None:
        sc.has_corridor = 1
        sc.corridor.count = int(script.corridor.count)
        sc.corridor.windup = float(script.corridor.windup)
        sc.corridor.spacing = float(script.corridor.spacing)
        sc.corridor.immune = float(script.corridor.immune)
        sc.corridor.chance = float(script.corridor.chance)
        sc.corridor.phys = float(script.corridor.phys)
        sc.corridor.ele = float(script.corridor.ele)

    if script.chain is not None:
        sc.has_chain = 1
        sc.chain.count = int(script.chain.count)
        sc.chain.windup = float(script.chain.windup)
        sc.chain.spacing = float(script.chain.spacing)
        sc.chain.immune = float(script.chain.immune)
        sc.chain.chance = float(script.chain.chance)
        sc.chain.phys = float(script.chain.phys)
        sc.chain.ele = float(script.chain.ele)

    def _fill_actions(src: tuple[Any, ...], dst: Any) -> bool:
        group_map: dict[Any, int] = {}
        for i, act in enumerate(src):
            if len(act.hits) > MAX_ACTION_HITS:
                return False
            key = act.group or i
            gid = group_map.get(key)
            if gid is None:
                gid = len(group_map)
                if gid >= MAX_SCRIPT_GROUPS:
                    return False
                group_map[key] = gid
            dst[i].busy = float(act.busy)
            dst[i].cooldown = float(act.cooldown)
            dst[i].group_id = gid
            dst[i].n_hits = len(act.hits)
            for j, mv in enumerate(act.hits):
                dst[i].hits[j].windup = float(mv.windup)
                dst[i].hits[j].phys = float(mv.phys)
                dst[i].hits[j].ele = float(mv.ele)
                dst[i].hits[j].blood = float(mv.blood)
                dst[i].hits[j].heavy = 1 if mv.heavy else 0
                dst[i].hits[j].sure = 1 if mv.sure else 0
        return True

    if not _fill_actions(script.opening, sc.opening):
        return None
    if not _fill_actions(script.later, sc.later):
        return None
    return sc


def can_use_native_boss(
    *,
    burn: Any = None,
    remnant_rule: Any = None,
    clips: Any = None,
    script: Any = None,
    n_phase_breaks: int = 0,
    _checked: bool = False,
) -> bool:
    """Return True if the boss trial loop can execute in the native C kernel."""
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return False
    if burn is not None or bool(remnant_rule):
        return False
    if n_phase_breaks > MAX_PHASE_BREAKS:
        return False
    if clips is not None and len(clips.parts) > MAX_CLIP_PARTS:
        return False
    if script is not None and _pack_boss_script(script) is None:
        return False
    return True


def boss_trial_loop_c(
    *,
    runs: int,
    seed: Any = None,
    rng: random.Random | None = None,
    use_rng: random.Random | None = None,
    boss: Any,
    script: Any,
    stats: Any,
    extra_portals: int,
    stop_on_death: bool,
    damage_required: float,
    dt: float,
    max_life: float,
    max_es: float,
    es_cap: float,
    max_mana: float,
    pool: float,
    chaos_pool: float,
    mom_frac: float,
    gc: dict[str, Any] | None = None,
    chaos_es_mult: float | None = None,
    armour_ratio: float | None = None,
    max_pdr: float | None = None,
    phys_mh: float,
    ele_mh: float,
    chaos_mh: float,
    armour_ele_pct: float,
    min_ele_res: float,
    recent_hit: Any,
    block_p: float,
    spell_block_p: float,
    dmg_taken_on_block: float,
    deflect_mult: float,
    kite_avoid_p: float,
    slam_dodge_p: float,
    dodge_pause_s: float,
    blink_cooldown: float,
    boss_interval_mult: float,
    enfeeble_boss_dmg_mult: float,
    arena_dot_eff_ps: float,
    arena_tick: float,
    rec_m: float,
    es_delay_cfg: float,
    es_recharge_ps: float,
    life_recharge_ps: float,
    mana_gain: float,
    upkeep: float,
    mana_needed: float,
    raw_skill_cost: float,
    mana_flask_at: float,
    life_flask_at: float,
    life_flask_total: float,
    mana_flask_total: float,
    life_flask_rate: float,
    mana_flask_rate: float,
    lf: Any,
    mf: Any,
    life_regen_tick: float,
    es_regen_tick: float,
    es_leech_tick: float,
    life_gain_tick: float,
    leech_tick: float,
    can_overleech: bool,
    life_remnant_gain: float,
    life_spend_ps: float,
    es_sacrifice_ps: float,
    es_loss_ps: float = 0.0,
    es_cost_drain_ps: float,
    pays_es: bool,
    es_pause: float = 0.0,
    life_flask_instant_amt: float | None = None,
    conv_early_end_resumes_cd: bool = False,
    self_ignite_dps: float,
    max_infernal_flame: float,
    conv: Any,
    base_uptime: float,
    damage_tick: float,
    ailment_tick: float,
    flows: float,
    cc_duration_s: float,
    cc_rate_per_s: float,
    stagger_delay_s: float,
    stagger_echo_ratio: float,
    stagger_is_dot: bool,
    chaos_immune: bool,
    normal_chaos_es: bool,
    eternal_life: bool,
    blood_magic: bool,
    has_infernal_flame: bool,
    has_ghost_dance: bool,
    has_time_of_need: bool,
    has_alchemist_boon: bool,
    has_blink: bool,
    is_passive_dmg: bool,
    opening_shrouds: int,
    ghost_shroud_interval: float | None = None,
    ghost_shroud_cap: int | None = None,
    ghost_timer_runs_at_cap: bool = False,
    reset_ghost_shrouds: int | None = None,
    initial_state: dict[str, float] | None = None,
    uses: Any = None,
    clips: Any = None,
    burn: Any = None,
    remnant_rule: Any = None,
    sync_rng: bool = False,
) -> tuple[int, int, int, int, int, float, float, float, float, float, float, int] | None:
    """Run the full Monte Carlo boss loop in C.

    Returns `(kills, first_attempt_kills, survivals, one_shot_deaths, attrition_deaths,
              total_kill_ttk, total_elapsed_all, elapsed_combat, total_realized_dps,
              total_mana_uptime, total_dmg_progress, completed_runs)` or `None` to fall back.
    """
    if boss.phase_thresholds:
        phase_breaks = [boss.hp * frac for frac in boss.phase_thresholds]
    else:
        phase_breaks = [boss.hp * (1.0 - p_i / boss.phases) for p_i in range(1, boss.phases)]

    if not can_use_native_boss(
        burn=burn,
        remnant_rule=remnant_rule,
        clips=clips,
        script=script,
        n_phase_breaks=len(phase_breaks),
    ):
        return None

    sc_c = _pack_boss_script(script) if script is not None else None
    g = gc or {}
    eff_armour_ratio = max(1.0, float(g.get("armourRatio", 10.0))) if armour_ratio is None else float(armour_ratio)
    eff_max_pdr = min(1.0, max(0.0, float(g.get("maxPlayerPDR", 90.0)) / 100.0)) if max_pdr is None else float(max_pdr)
    eff_chaos_es_mult = max(1.0, float(g.get("chaosEsDamageMult", 2.0))) if chaos_es_mult is None else float(chaos_es_mult)

    p = BossTrialParams()
    p.runs = int(runs)
    p.extra_portals = int(extra_portals)
    p.stop_on_death = 1 if stop_on_death else 0
    p.n_phase_breaks = len(phase_breaks)
    for i, brk in enumerate(phase_breaks):
        p.phase_breaks[i] = float(brk)
    p.scripted_post_phase_attack = 1 if boss.scripted_post_phase_attack else 0
    p.has_conv = 1 if conv is not None else 0

    p.dt = float(dt)
    p.boss_hp = float(boss.hp)
    p.boss_timeout_seconds = float(boss.timeout_seconds)
    p.damage_required = float(damage_required)
    p.eff_boss_hit_interval = float(boss.hit_interval * boss_interval_mult)
    p.eff_boss_slam_interval = float(boss.slam_interval * boss_interval_mult)
    p.boss_interval_mult = float(boss_interval_mult)
    p.enfeeble_boss_dmg_mult = float(enfeeble_boss_dmg_mult)
    p.base_phys_hit = float(boss.base_phys_hit)
    p.base_ele_hit = float(boss.base_ele_hit)
    p.base_chaos_hit = float(boss.base_chaos_hit)
    p.slam_phys = float(boss.slam_phys)
    p.slam_ele = float(boss.slam_ele)
    p.slam_chaos = float(boss.slam_chaos)
    p.arena_dot_eff_ps = float(arena_dot_eff_ps)
    p.arena_tick = float(arena_tick)

    p.max_life = float(max_life)
    p.max_es = float(max_es)
    p.es_cap = float(es_cap)
    p.max_mana = float(max_mana)
    p.pool = float(pool)
    p.mom_frac = float(mom_frac)
    p.chaos_es_mult = max(1.0, eff_chaos_es_mult)

    if initial_state is not None:
        p.init_life = min(max_life * (1.5 if stats.life_leech_overflow else 1.0), max(1.0, float(initial_state.get("life", max_life))))
        p.init_es = min(max_es, max(0.0, float(initial_state.get("es", max_es))))
        p.init_mana = min(max_mana, max(0.0, float(initial_state.get("mana", max_mana))))
        p.init_life_flask_charges = 0.0 if stats.no_life_flask_recovery else max(0.0, min(lf.capacity, float(initial_state.get("life_flask_charges", lf.capacity))))
        p.init_mana_flask_charges = max(0.0, min(mf.capacity, float(initial_state.get("mana_flask_charges", mf.capacity))))
        p.init_es_recharge_delay = max(0.0, float(initial_state.get("es_recharge_delay", 0.0)))
        p.init_ghost_shrouds = int(opening_shrouds)
        p.init_conv_cd = max(0.0, float(initial_state.get("conv_cd", 0.0)))
        p.init_ghost_shroud_timer = float(initial_state.get("ghost_shroud_timer", 0.0))
        p.init_ghost_regen_timer = float(initial_state.get("ghost_regen_timer", 0.0))
        p.init_conv_uninterruptible = float(initial_state.get("conv_uninterruptible", 0.0)) if conv is not None else 0.0
        p.init_ton_timer = float(initial_state.get("ton_timer", 0.0))
    else:
        p.init_life = float(max_life)
        p.init_es = float(max_es)
        p.init_mana = float(max_mana)
        p.init_life_flask_charges = 0.0 if stats.no_life_flask_recovery else float(lf.capacity)
        p.init_mana_flask_charges = float(mf.capacity)
        p.init_es_recharge_delay = 0.0
        p.init_ghost_shrouds = int(opening_shrouds)
        p.init_conv_cd = 0.0
        p.init_ghost_shroud_timer = 0.0
        p.init_ghost_regen_timer = 0.0
        p.init_conv_uninterruptible = 0.0
        p.init_ton_timer = 0.0

    p.phys_taken = make_mitigation_curve(
        phys_mh, pool, stats.armour, is_phys=True, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.ele_taken = make_mitigation_curve(
        ele_mh, pool, stats.armour, is_ele=True, armour_applies_to_ele_pct=armour_ele_pct,
        ele_res=min_ele_res, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.chaos_taken = make_mitigation_curve(
        chaos_mh, chaos_pool, 0.0, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )

    p.calm_evade, p.calm_deflect, p.calm_taken = (float(x) for x in recent_hit.calm)
    p.hit_evade, p.hit_deflect, p.hit_taken = (float(x) for x in recent_hit.hit)

    p.block_p = float(block_p)
    p.spell_block_p = float(spell_block_p)
    p.dmg_taken_on_block = float(dmg_taken_on_block)
    p.deflect_mult = float(deflect_mult)
    p.kite_avoid_p = float(kite_avoid_p)
    p.slam_dodge_p = float(slam_dodge_p)
    p.dodge_pause_s = float(dodge_pause_s)
    p.blink_cooldown = float(blink_cooldown)
    p.stats_evasion = float(stats.evasion)

    p.rec_m = float(rec_m)
    p.es_delay_cfg = float(es_delay_cfg)
    p.es_recharge_ps = float(es_recharge_ps)
    p.life_recharge_ps = float(life_recharge_ps)
    p.mana_gain = float(mana_gain)
    p.upkeep = float(upkeep)
    p.mana_needed = float(mana_needed)
    p.raw_skill_cost = float(raw_skill_cost)
    p.mana_flask_at = float(mana_flask_at)
    p.life_flask_at = float(life_flask_at)
    p.life_flask_total = float(life_flask_total)
    p.mana_flask_total = float(mana_flask_total)
    p.life_flask_rate = float(life_flask_rate)
    p.mana_flask_rate = float(mana_flask_rate)

    p.lf_capacity = float(lf.capacity)
    p.lf_cost = float(lf.cost)
    p.lf_duration = float(lf.duration)
    p.lf_gain = float(lf.gain)
    p.lf_instant = float(lf.instant)
    p.lf_regen = float(lf.regen + (getattr(lf, "alchemists_boon_regen", 0.0) if has_alchemist_boon else 0.0))
    p.lf_lasts = 1 if lf.lasts else 0

    p.mf_lasts = 1 if mf.lasts else 0
    p.mf_capacity = float(mf.capacity)
    p.mf_cost = float(mf.cost)
    p.mf_duration = float(mf.duration)
    p.mf_gain = float(mf.gain)
    p.mf_instant = float(mf.instant)
    p.mf_regen = float(mf.regen + (getattr(mf, "alchemists_boon_regen", 0.0) if has_alchemist_boon else 0.0))

    p.life_regen_tick = float(life_regen_tick)
    p.es_regen_tick = float(es_regen_tick)
    p.es_leech_tick = float(es_leech_tick)
    p.life_gain_tick = float(life_gain_tick)
    p.leech_tick = float(leech_tick)
    p.life_remnant_gain = float(life_remnant_gain)
    p.life_spend_ps = float(life_spend_ps)
    p.es_sacrifice_ps = float(es_sacrifice_ps)
    p.es_loss_ps = float(es_loss_ps)
    p.es_sacrifice_pct_on_cast = float(stats.es_sacrifice_pct_on_cast)
    p.es_sacrifice_more = float(stats.es_sacrifice_more)
    p.es_cost_drain_ps = float(es_cost_drain_ps)
    p.es_pause = float(es_pause)
    p.life_flask_instant_amt = float(
        life_flask_instant_amt
        if life_flask_instant_amt is not None
        else (float(lf.instant) * float(life_flask_total) / max(0.10, float(rec_m)))
    )
    p.conv_early_end_resumes_cd = 1 if conv_early_end_resumes_cd else 0
    p.self_ignite_dps = float(self_ignite_dps)
    p.max_infernal_flame = float(max_infernal_flame)
    p.infernal_nuke = (max_life + max_es) * max(0.10, 1.0 - min(90.0, float(stats.fire_res)) / 100.0)

    if conv is not None:
        p.conv_mana_cost = float(conv.mana_cost)
        p.conv_cast_rate = float(conv.cast_rate)
        p.conv_duration = float(conv.duration)
        p.conv_cooldown = float(conv.cooldown)

    p.base_uptime = float(base_uptime)
    p.damage_tick = float(damage_tick)
    p.ailment_tick = float(ailment_tick)
    p.flows = float(flows)
    p.cc_duration_s = float(cc_duration_s)
    p.cc_rate_per_s = float(cc_rate_per_s)

    p.stagger_delay_s = float(stagger_delay_s)
    p.stagger_echo_ratio = float(stagger_echo_ratio)
    p.stagger_is_dot = 1 if stagger_is_dot else 0

    p.can_overleech = 1 if can_overleech else 0
    p.life_leech_overflow = 1 if stats.life_leech_overflow else 0
    p.has_paid_overflow_fraction = 1 if stats.paid_overflow_fraction is not None else 0
    p.paid_overflow_fraction = float(stats.paid_overflow_fraction or 0.0)
    p.life_leech_full_factor = float(stats.life_leech_full_factor)

    p.chaos_immune = 1 if chaos_immune else 0
    p.normal_chaos_es = 1 if normal_chaos_es else 0
    p.eternal_life = 1 if eternal_life else 0
    p.blood_magic = 1 if blood_magic else 0
    p.has_infernal_flame = 1 if has_infernal_flame else 0
    p.no_life_flask_recovery = 1 if stats.no_life_flask_recovery else 0
    p.has_ghost_dance = 1 if has_ghost_dance else 0
    p.has_time_of_need = 1 if has_time_of_need else 0
    p.has_alchemist_boon = 1 if has_alchemist_boon else 0
    p.has_blink = 1 if has_blink else 0
    p.is_passive_dmg = 1 if is_passive_dmg else 0
    p.pays_es = 1 if pays_es else 0
    p.ghost_shroud_interval = float(
        ghost_shroud_interval if ghost_shroud_interval is not None
        else (getattr(stats, "ghost_shroud_interval", 0.0) or 10.1)
    )
    p.ghost_shroud_cap = int(
        ghost_shroud_cap if ghost_shroud_cap is not None
        else (getattr(stats, "ghost_shroud_cap", 0) or 3)
    )
    p.ghost_timer_runs_at_cap = 1 if ghost_timer_runs_at_cap else 0
    p.reset_ghost_shrouds = int(opening_shrouds if reset_ghost_shrouds is None else reset_ghost_shrouds)

    if uses is not None:
        p.has_uses = 1
        p.use_ailments = 1 if uses.ailments else 0
        p.use_rate = float(uses.rate)
        p.use_crit = float(uses.crit)
        p.use_bonus = float(uses.bonus)
        p.use_lost = float(uses.lost)
        if uses.ailments:
            p.use_chance = float(uses.chance)
            p.use_ordinary = float(uses.ordinary)
            p.use_rolls = float(uses.rolls)
            p.use_many = float(uses.many)
            p.use_limit = int(uses.limit)
            p.use_steps = int(uses.steps)
            p.use_each = int(uses.each)

    if clips is not None:
        p.has_clips = 1
        p.clip_size = float(clips.size)
        p.clip_rate = float(clips.rate)
        p.clip_reload = float(clips.reload)
        p.clip_steady = float(clips.steady)
        p.clip_firing_share = float(clips.firing_share)
        p.clip_consume_factor = float(clips.consume_factor)
        p.clip_head_start = 1 if clips.head_start else 0
        p.clip_n_parts = len(clips.parts)
        for i, (win, pct) in enumerate(clips.parts):
            p.clip_part_window[i] = float(win)
            p.clip_part_percent[i] = float(pct)

    # Initialize RNG states cleanly (fast C seeding when fresh int seed is supplied).
    if rng is not None:
        rng_c = py_rng_to_mt_state(rng)
    else:
        rng_c = seed_mt_state(seed)

    use_rng_c = None
    if uses is not None:
        if use_rng is not None:
            use_rng_c = py_rng_to_mt_state(use_rng)
        else:
            use_rng_c = seed_uses_mt_state(seed)

    out = BossTrialResult()
    rc = int(_LIB.boss_trial_loop_c(
        byref(p),
        byref(sc_c) if sc_c is not None else None,
        byref(rng_c),
        byref(use_rng_c) if use_rng_c is not None else None,
        byref(out),
    ))
    if rc != 0:
        return None

    if sync_rng:
        if rng is not None:
            mt_state_to_py_rng(rng_c, rng)
        if use_rng is not None and use_rng_c is not None:
            mt_state_to_py_rng(use_rng_c, use_rng)

    return (
        int(out.kills),
        int(out.first_attempt_kills),
        int(out.survivals),
        int(out.one_shot_deaths),
        int(out.attrition_deaths),
        float(out.total_kill_ttk),
        float(out.total_elapsed_all),
        float(out.elapsed_combat),
        float(out.total_realized_dps),
        float(out.total_mana_uptime),
        float(out.total_dmg_progress),
        int(out.completed_runs),
    )


class PreparedBossNative:
    """Reusable packed C `BossTrialParams` + `BossScriptC` for zero-overhead repeated boss calls."""

    __slots__ = (
        "params", "script_c", "has_uses", "max_life", "max_life_overleech", "max_es", "max_mana",
        "lf_capacity", "mf_capacity", "no_life_flask_recovery", "has_conv", "opening_shrouds_default",
        "base_boss_interval_mult", "base_enfeeble_dmg_mult", "arena_dot_res_mult",
        "es_recharge_base", "life_recharge_base", "life_flask_base",
        "life_regen_pos", "es_regen_val", "es_leech_val", "life_gain_base", "life_leech_val",
        "ghost_shroud_base_interval",
    )

    def __init__(
        self,
        params: BossTrialParams,
        script_c: BossScriptC | None,
        has_uses: bool,
        max_life: float,
        max_life_overleech: float,
        max_es: float,
        max_mana: float,
        lf_capacity: float,
        mf_capacity: float,
        no_life_flask_recovery: bool,
        has_conv: bool,
        opening_shrouds_default: int,
        base_boss_interval_mult: float = 1.0,
        base_enfeeble_dmg_mult: float = 1.0,
        arena_dot_res_mult: float = 0.0,
        es_recharge_base: float = 0.0,
        life_recharge_base: float = 0.0,
        life_flask_base: float = 0.0,
        life_regen_pos: float = 0.0,
        es_regen_val: float = 0.0,
        es_leech_val: float = 0.0,
        life_gain_base: float = 0.0,
        life_leech_val: float = 0.0,
        ghost_shroud_base_interval: float = 10.1,
    ) -> None:
        self.params = params
        self.script_c = script_c
        self.has_uses = has_uses
        self.max_life = max_life
        self.max_life_overleech = max_life_overleech
        self.max_es = max_es
        self.max_mana = max_mana
        self.lf_capacity = lf_capacity
        self.mf_capacity = mf_capacity
        self.no_life_flask_recovery = no_life_flask_recovery
        self.has_conv = has_conv
        self.opening_shrouds_default = opening_shrouds_default
        self.base_boss_interval_mult = base_boss_interval_mult
        self.base_enfeeble_dmg_mult = base_enfeeble_dmg_mult
        self.arena_dot_res_mult = arena_dot_res_mult
        self.es_recharge_base = es_recharge_base
        self.life_recharge_base = life_recharge_base
        self.life_flask_base = life_flask_base
        self.life_regen_pos = life_regen_pos
        self.es_regen_val = es_regen_val
        self.es_leech_val = es_leech_val
        self.life_gain_base = life_gain_base
        self.life_leech_val = life_leech_val
        self.ghost_shroud_base_interval = ghost_shroud_base_interval

    def update_dynamic(
        self,
        boss: Any,
        damage_required: float,
        rec_m: float,
        dmg_m: float,
        mspd_m: float,
        *,
        cooldown_mult: float = 1.0,
    ) -> None:
        """Update per-encounter varying scalars in-place without rebuilding MitigationCurves."""
        p = self.params
        dt = p.dt
        boss_hp = float(boss.hp)
        p.boss_hp = boss_hp
        p.damage_required = float(damage_required)
        if boss.phase_thresholds:
            p.n_phase_breaks = len(boss.phase_thresholds)
            for i, frac in enumerate(boss.phase_thresholds):
                p.phase_breaks[i] = boss_hp * frac
        else:
            n_pb = boss.phases - 1
            p.n_phase_breaks = n_pb if n_pb > 0 else 0
            for i in range(p.n_phase_breaks):
                p.phase_breaks[i] = boss_hp * (1.0 - (i + 1) / boss.phases)
        boss_interval_mult = self.base_boss_interval_mult / mspd_m
        p.boss_interval_mult = boss_interval_mult
        p.eff_boss_hit_interval = float(boss.hit_interval * boss_interval_mult)
        p.eff_boss_slam_interval = float(boss.slam_interval * boss_interval_mult)
        p.enfeeble_boss_dmg_mult = self.base_enfeeble_dmg_mult * dmg_m
        p.base_ele_hit = float(boss.base_ele_hit)
        p.base_chaos_hit = float(boss.base_chaos_hit)
        p.slam_ele = float(boss.slam_ele)
        p.slam_chaos = float(boss.slam_chaos)
        arena_dot_eff_ps = (boss.arena_dot_dps * dmg_m) * self.arena_dot_res_mult
        p.arena_dot_eff_ps = arena_dot_eff_ps
        p.arena_tick = arena_dot_eff_ps * dt

        p.rec_m = rec_m
        p.es_recharge_ps = self.es_recharge_base * rec_m
        p.life_recharge_ps = self.life_recharge_base * rec_m
        life_flask_total = self.life_flask_base * rec_m
        p.life_flask_total = life_flask_total
        p.life_flask_rate = life_flask_total * (1.0 - p.lf_instant) / p.lf_duration
        p.life_regen_tick = 0.0 if self.no_life_flask_recovery else self.life_regen_pos * rec_m * dt
        p.es_regen_tick = self.es_regen_val * rec_m * dt
        p.es_leech_tick = self.es_leech_val * rec_m * dt
        p.life_gain_tick = self.life_gain_base * rec_m * dt
        leech_tick = self.life_leech_val * rec_m * dt
        p.leech_tick = leech_tick
        p.can_overleech = 1 if (p.life_leech_overflow and leech_tick > 0.0) else 0
        cd_m = float(cooldown_mult) if cooldown_mult and cooldown_mult > 0.0 else 1.0
        if cd_m < 0.25:
            cd_m = 0.25
        p.ghost_shroud_interval = self.ghost_shroud_base_interval / cd_m


def prepare_boss_from_prepared(
    prep: Any,
    boss: Any,
    script: Any,
    damage_required: float,
    *,
    rec_m: float,
    dmg_m: float,
    mspd_m: float,
    boss_acc: float,
    gc: dict[str, Any],
    opening_shrouds_default: int,
    cooldown_mult: float = 1.0,
    clips: Any = None,
    conv_early_end_resumes_cd: bool = False,
    _checked: bool = False,
) -> PreparedBossNative | None:
    """Build a reusable `PreparedBossNative` directly from `sim._PreparedBossSetup`."""
    if boss.phase_thresholds:
        phase_breaks = [boss.hp * frac for frac in boss.phase_thresholds]
    else:
        phase_breaks = [boss.hp * (1.0 - p_i / boss.phases) for p_i in range(1, boss.phases)]

    if not can_use_native_boss(
        burn=prep.burn,
        remnant_rule=prep.remnant_rule,
        clips=clips,
        script=script,
        n_phase_breaks=len(phase_breaks),
        _checked=_checked,
    ):
        return None

    sc_c = _pack_boss_script(script) if script is not None else None
    stats = prep.stats
    dt = prep.dt
    eff_armour_ratio = max(1.0, float(gc.get("armourRatio", 10.0)))
    eff_max_pdr = min(1.0, max(0.0, float(gc.get("maxPlayerPDR", 90.0)) / 100.0))

    rh_calm, rh_hit = prep.get_evade(boss_acc)
    ele_key = script.ele if script else ""
    if ele_key:
        min_ele_res = getattr(stats, f"{ele_key}_res")
        typed_mh = getattr(stats, f"{ele_key}_max_hit")
        ele_mh = max(1.0, typed_mh if typed_mh > 0 else stats.min_ele_max_hit)
    else:
        min_ele_res = prep.default_min_ele_res
        ele_mh = max(1.0, stats.min_ele_max_hit)
    chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(prep.phys_mh, ele_mh)

    boss_interval_mult = prep.base_boss_interval_mult / mspd_m
    enfeeble_boss_dmg_mult = prep.base_enfeeble_dmg_mult * dmg_m
    es_recharge_ps = prep.es_recharge_base * rec_m
    life_recharge_ps = prep.life_recharge_base * rec_m
    life_flask_total = prep.life_flask_base * rec_m
    lf = prep.lf
    mf = prep.mf
    mob_up = boss.mobility_uptime_melee if prep.is_melee_boss else boss.mobility_uptime_ranged
    if prep.is_passive_dmg and mob_up < 0.96:
        mob_up = 0.96
    base_uptime = prep.base_uptime_no_mob * mob_up

    _ele_res_c = 90.0 if min_ele_res > 90.0 else min_ele_res
    _aem = 1.0 - _ele_res_c / 100.0
    arena_ele_mult = _aem if _aem > 0.10 else 0.10
    arena_dot_res_mult = 0.70 * arena_ele_mult + 0.30 * prep.arena_chaos_mult
    arena_dot_eff_ps = (boss.arena_dot_dps * dmg_m) * arena_dot_res_mult
    leech_tick = prep.life_leech_val * rec_m * dt

    p = BossTrialParams()
    p.n_phase_breaks = len(phase_breaks)
    for i, brk in enumerate(phase_breaks):
        p.phase_breaks[i] = float(brk)
    p.scripted_post_phase_attack = 1 if boss.scripted_post_phase_attack else 0
    p.has_conv = 1 if prep.conv is not None else 0

    p.dt = dt
    p.boss_hp = float(boss.hp)
    p.boss_timeout_seconds = float(boss.timeout_seconds)
    p.damage_required = float(damage_required)
    p.eff_boss_hit_interval = float(boss.hit_interval * boss_interval_mult)
    p.eff_boss_slam_interval = float(boss.slam_interval * boss_interval_mult)
    p.boss_interval_mult = boss_interval_mult
    p.enfeeble_boss_dmg_mult = enfeeble_boss_dmg_mult
    p.base_phys_hit = float(boss.base_phys_hit)
    p.base_ele_hit = float(boss.base_ele_hit)
    p.base_chaos_hit = float(boss.base_chaos_hit)
    p.slam_phys = float(boss.slam_phys)
    p.slam_ele = float(boss.slam_ele)
    p.slam_chaos = float(boss.slam_chaos)
    p.arena_dot_eff_ps = arena_dot_eff_ps
    p.arena_tick = arena_dot_eff_ps * dt

    p.max_life = prep.max_life
    p.max_es = prep.max_es
    p.es_cap = prep.es_cap
    p.max_mana = prep.max_mana
    p.pool = prep.pool
    p.mom_frac = prep.mom_frac
    p.chaos_es_mult = prep.chaos_es_mult

    p.phys_taken = make_mitigation_curve(
        prep.phys_mh, prep.pool, stats.armour, is_phys=True, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.ele_taken = make_mitigation_curve(
        ele_mh, prep.pool, stats.armour, is_ele=True, armour_applies_to_ele_pct=prep.armour_ele_pct,
        ele_res=min_ele_res, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.chaos_taken = make_mitigation_curve(
        chaos_mh, prep.chaos_pool, 0.0, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )

    p.calm_evade, p.calm_deflect, p.calm_taken = rh_calm
    p.hit_evade, p.hit_deflect, p.hit_taken = rh_hit
    p.block_p = prep.block_p
    p.spell_block_p = prep.spell_block_p
    p.dmg_taken_on_block = prep.dmg_taken_on_block
    p.deflect_mult = prep.deflect_mult
    p.kite_avoid_p = prep.kite_avoid_p
    p.slam_dodge_p = prep.slam_dodge_p
    p.dodge_pause_s = prep.dodge_pause_s
    p.blink_cooldown = prep.blink_cd
    p.stats_evasion = float(stats.evasion)

    p.rec_m = rec_m
    p.es_delay_cfg = prep.es_delay_cfg
    p.es_recharge_ps = es_recharge_ps
    p.life_recharge_ps = life_recharge_ps
    p.mana_gain = prep.mana_gain
    p.upkeep = prep.upkeep
    p.mana_needed = prep.mana_needed
    p.raw_skill_cost = prep.raw_skill_cost
    p.mana_flask_at = prep.mana_flask_at
    p.life_flask_at = prep.life_flask_at
    p.life_flask_total = life_flask_total
    p.mana_flask_total = prep.mana_flask_total
    p.life_flask_rate = life_flask_total * (1.0 - lf.instant) / lf.duration
    p.mana_flask_rate = prep.mana_flask_rate

    p.lf_capacity = float(lf.capacity)
    p.lf_cost = float(lf.cost)
    p.lf_duration = float(lf.duration)
    p.lf_gain = float(lf.gain)
    p.lf_instant = float(lf.instant)
    p.lf_regen = float(prep.lf_regen)
    p.lf_lasts = 1 if lf.lasts else 0

    p.mf_lasts = 1 if mf.lasts else 0
    p.mf_capacity = float(mf.capacity)
    p.mf_cost = float(mf.cost)
    p.mf_duration = float(mf.duration)
    p.mf_gain = float(mf.gain)
    p.mf_instant = float(mf.instant)
    p.mf_regen = float(prep.mf_regen)

    p.life_regen_tick = 0.0 if prep.no_life_flask_recovery else prep.life_regen_pos * rec_m * dt
    p.es_regen_tick = prep.es_regen_val * rec_m * dt
    p.es_leech_tick = prep.es_leech_val * rec_m * dt
    p.life_gain_tick = prep.life_gain_base * rec_m * dt
    p.leech_tick = leech_tick
    p.life_remnant_gain = prep.life_remnant_gain
    p.life_spend_ps = prep.life_spend_ps
    p.es_sacrifice_ps = prep.es_sacrifice_ps
    p.es_loss_ps = float(getattr(prep, "es_loss_ps", 0.0) or 0.0)
    p.es_sacrifice_pct_on_cast = float(stats.es_sacrifice_pct_on_cast)
    p.es_sacrifice_more = float(stats.es_sacrifice_more)
    p.es_cost_drain_ps = prep.es_cost_drain_ps
    p.es_pause = prep.es_pause
    p.life_flask_instant_amt = float(prep.life_flask_base * float(lf.instant))
    p.conv_early_end_resumes_cd = 1 if conv_early_end_resumes_cd else 0
    p.self_ignite_dps = prep.self_ignite_dps
    p.max_infernal_flame = prep.max_infernal_flame
    p.infernal_nuke = (prep.max_life + prep.max_es) * prep.fire_nuke_mult

    conv = prep.conv
    if conv is not None:
        p.conv_mana_cost = float(conv.mana_cost)
        p.conv_cast_rate = float(conv.cast_rate)
        p.conv_duration = float(conv.duration)
        p.conv_cooldown = float(conv.cooldown)

    p.base_uptime = base_uptime
    p.damage_tick = prep.damage_tick
    p.ailment_tick = prep.ailment_tick
    p.flows = prep.flows
    p.cc_duration_s = prep.cc_duration_s
    p.cc_rate_per_s = prep.cc_rate_per_s

    p.stagger_delay_s = prep.stagger_delay_s
    p.stagger_echo_ratio = prep.stagger_echo_ratio
    p.stagger_is_dot = 1 if prep.stagger_is_dot else 0

    p.can_overleech = 1 if (prep.life_leech_overflow and leech_tick > 0.0) else 0
    p.life_leech_overflow = 1 if prep.life_leech_overflow else 0
    p.has_paid_overflow_fraction = 1 if stats.paid_overflow_fraction is not None else 0
    p.paid_overflow_fraction = float(stats.paid_overflow_fraction or 0.0)
    p.life_leech_full_factor = float(stats.life_leech_full_factor)

    p.chaos_immune = 1 if prep.chaos_immune else 0
    p.normal_chaos_es = 1 if prep.normal_chaos_es else 0
    p.eternal_life = 1 if prep.eternal_life else 0
    p.blood_magic = 1 if prep.blood_magic else 0
    p.has_infernal_flame = 1 if prep.has_infernal_flame else 0
    p.no_life_flask_recovery = 1 if prep.no_life_flask_recovery else 0
    p.has_ghost_dance = 1 if prep.has_ghost_dance else 0
    p.has_time_of_need = 1 if prep.has_time_of_need else 0
    p.has_alchemist_boon = 1 if prep.has_alchemist_boon else 0
    p.has_blink = 1 if prep.has_blink else 0
    p.is_passive_dmg = 1 if prep.is_passive_dmg else 0
    p.pays_es = 1 if prep.pays_es else 0
    cd_m = float(cooldown_mult) if cooldown_mult and cooldown_mult > 0.0 else 1.0
    if cd_m < 0.25:
        cd_m = 0.25
    gd_base_int = float(getattr(prep, "ghost_shroud_base_interval", 10.1) or 10.1)
    p.ghost_shroud_interval = gd_base_int / cd_m
    p.ghost_shroud_cap = int(getattr(prep, "ghost_shroud_cap", 3) or 3)
    p.ghost_timer_runs_at_cap = 1 if getattr(prep, "ghost_timer_runs_at_cap", False) else 0
    p.reset_ghost_shrouds = int(opening_shrouds_default)

    uses = prep.uses
    if uses is not None:
        p.has_uses = 1
        p.use_ailments = 1 if uses.ailments else 0
        p.use_rate = float(uses.rate)
        p.use_crit = float(uses.crit)
        p.use_bonus = float(uses.bonus)
        p.use_lost = float(uses.lost)
        if uses.ailments:
            p.use_chance = float(uses.chance)
            p.use_ordinary = float(uses.ordinary)
            p.use_rolls = float(uses.rolls)
            p.use_many = float(uses.many)
            p.use_limit = int(uses.limit)
            p.use_steps = int(uses.steps)
            p.use_each = int(uses.each)

    if clips is not None:
        p.has_clips = 1
        p.clip_size = float(clips.size)
        p.clip_rate = float(clips.rate)
        p.clip_reload = float(clips.reload)
        p.clip_steady = float(clips.steady)
        p.clip_firing_share = float(clips.firing_share)
        p.clip_consume_factor = float(clips.consume_factor)
        p.clip_head_start = 1 if clips.head_start else 0
        p.clip_n_parts = len(clips.parts)
        for i, (win, pct) in enumerate(clips.parts):
            p.clip_part_window[i] = float(win)
            p.clip_part_percent[i] = float(pct)

    return PreparedBossNative(
        params=p,
        script_c=sc_c,
        has_uses=uses is not None,
        max_life=prep.max_life,
        max_life_overleech=prep.max_life_overleech,
        max_es=prep.max_es,
        max_mana=prep.max_mana,
        lf_capacity=float(lf.capacity),
        mf_capacity=float(mf.capacity),
        no_life_flask_recovery=bool(prep.no_life_flask_recovery),
        has_conv=conv is not None,
        opening_shrouds_default=int(opening_shrouds_default),
        base_boss_interval_mult=prep.base_boss_interval_mult,
        base_enfeeble_dmg_mult=prep.base_enfeeble_dmg_mult,
        arena_dot_res_mult=arena_dot_res_mult,
        es_recharge_base=prep.es_recharge_base,
        life_recharge_base=prep.life_recharge_base,
        life_flask_base=prep.life_flask_base,
        life_regen_pos=prep.life_regen_pos,
        es_regen_val=prep.es_regen_val,
        es_leech_val=prep.es_leech_val,
        life_gain_base=prep.life_gain_base,
        life_leech_val=prep.life_leech_val,
        ghost_shroud_base_interval=gd_base_int,
    )


def run_prepared_boss_c(
    prepared: PreparedBossNative,
    *,
    runs: int,
    seed: Any,
    extra_portals: int,
    stop_on_death: bool = False,
    initial_state: dict[str, float] | None = None,
    _checked: bool = False,
) -> tuple[int, int, int, int, int, float, float, float, float, float, float, int] | None:
    """Execute a pre-packed `PreparedBossNative` with minimal per-call marshalling."""
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return None
    p = prepared.params
    p.runs = int(runs)
    p.extra_portals = int(extra_portals)
    p.stop_on_death = 1 if stop_on_death else 0
    if initial_state is not None:
        _il = float(initial_state.get("life", prepared.max_life))
        if _il < 1.0:
            _il = 1.0
        p.init_life = prepared.max_life_overleech if _il > prepared.max_life_overleech else _il
        _ie = float(initial_state.get("es", prepared.max_es))
        p.init_es = 0.0 if _ie < 0.0 else (prepared.max_es if _ie > prepared.max_es else _ie)
        _im = float(initial_state.get("mana", prepared.max_mana))
        p.init_mana = 0.0 if _im < 0.0 else (prepared.max_mana if _im > prepared.max_mana else _im)
        if prepared.no_life_flask_recovery:
            p.init_life_flask_charges = 0.0
        else:
            _ilf = float(initial_state.get("life_flask_charges", prepared.lf_capacity))
            p.init_life_flask_charges = 0.0 if _ilf < 0.0 else (prepared.lf_capacity if _ilf > prepared.lf_capacity else _ilf)
        _imf = float(initial_state.get("mana_flask_charges", prepared.mf_capacity))
        p.init_mana_flask_charges = 0.0 if _imf < 0.0 else (prepared.mf_capacity if _imf > prepared.mf_capacity else _imf)
        _id = float(initial_state.get("es_recharge_delay", 0.0))
        p.init_es_recharge_delay = _id if _id > 0.0 else 0.0
        p.init_ghost_shrouds = int(initial_state["ghost_shrouds"]) if "ghost_shrouds" in initial_state else prepared.opening_shrouds_default
        _icd = float(initial_state.get("conv_cd", 0.0))
        p.init_conv_cd = _icd if _icd > 0.0 else 0.0
        p.init_ghost_shroud_timer = float(initial_state.get("ghost_shroud_timer", 0.0))
        p.init_ghost_regen_timer = float(initial_state.get("ghost_regen_timer", 0.0))
        p.init_conv_uninterruptible = float(initial_state.get("conv_uninterruptible", 0.0)) if prepared.has_conv else 0.0
        p.init_ton_timer = float(initial_state.get("ton_timer", 0.0))
    else:
        p.init_life = prepared.max_life
        p.init_es = prepared.max_es
        p.init_mana = prepared.max_mana
        p.init_life_flask_charges = 0.0 if prepared.no_life_flask_recovery else prepared.lf_capacity
        p.init_mana_flask_charges = prepared.mf_capacity
        p.init_es_recharge_delay = 0.0
        p.init_ghost_shrouds = prepared.opening_shrouds_default
        p.init_conv_cd = 0.0
        p.init_ghost_shroud_timer = 0.0
        p.init_ghost_regen_timer = 0.0
        p.init_conv_uninterruptible = 0.0
        p.init_ton_timer = 0.0

    rng_c = seed_mt_state(seed)
    use_rng_c = seed_uses_mt_state(seed) if prepared.has_uses else None
    out = BossTrialResult()
    rc = _LIB.boss_trial_loop_c(
        byref(p),
        byref(prepared.script_c) if prepared.script_c is not None else None,
        byref(rng_c),
        byref(use_rng_c) if use_rng_c is not None else None,
        byref(out),
    )
    if rc != 0:
        return None
    return (
        out.kills,
        out.first_attempt_kills,
        out.survivals,
        out.one_shot_deaths,
        out.attrition_deaths,
        out.total_kill_ttk,
        out.total_elapsed_all,
        out.elapsed_combat,
        out.total_realized_dps,
        out.total_mana_uptime,
        out.total_dmg_progress,
        out.completed_runs,
    )


# =========================================================================
# Kernel C: `prepare_map_run_native` / `run_map_packs_and_rares_c`
# =========================================================================

def can_use_native_map(
    *,
    p_name_low: str = "",
    pack_fresh_len: int = 0,
    rare_fresh_len: int = 0,
    _checked: bool = False,
) -> bool:
    """Return True if the map packs + rares loop can execute in the native C kernel."""
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return False
    if p_name_low == "ravenous swarm":
        return False
    if pack_fresh_len > MAX_FRESH_BURNS or rare_fresh_len > MAX_FRESH_BURNS:
        return False
    return True


class PreparedMapRunNative:
    """Reusable packed C parameters for `simulate_map_run` across `runs`."""

    __slots__ = ("params", "plan_packs", "n_plan_packs")

    def __init__(self, params: MapRunParams, plan_packs: Any, n_plan_packs: int) -> None:
        self.params = params
        self.plan_packs = plan_packs
        self.n_plan_packs = n_plan_packs


def prepare_map_run_native(
    *,
    p_name_low: str,
    mp: Any,
    eff_num_packs: int,
    map_plan: dict[str, Any] | None,
    next_contact: dict[tuple[float, float], float] | None,
    device: dict[str, Any] | None,
    init_portals_left: int,
    init_ghost_shrouds: int,
    conv: Any,
    eff_pack_dist: float,
    move_mps: float,
    travel_scale: float,
    coverage: float,
    sc_mspd: float,
    sc_mdmg: float,
    sc_rare_hp: float,
    sc_rec: float,
    sc_shock_p: float,
    sc_ambush_p: float,
    sc_ground_p: float,
    stats: Any,
    rare_source: Any,
    max_life: float,
    max_es: float,
    es_cap: float,
    max_mana: float,
    pool: float,
    chaos_pool: float,
    mom_frac: float,
    gc: dict[str, Any] | None = None,
    chaos_es_mult: float | None = None,
    armour_ratio: float | None = None,
    max_pdr: float | None = None,
    phys_mh: float,
    ele_mh: float,
    chaos_mh: float,
    armour_ele_pct: float,
    min_ele_res: float,
    recent_hit: Any,
    block_p: float,
    spell_block_p: float,
    dmg_taken_on_block: float,
    deflect_mult: float,
    pressure_mult: float = 1.0,
    crit_chance: float = 0.0,
    crit_mult: float = 1.0,
    break_armour: float = 0.0,
    ele_amp: float = 1.0,
    ele_extra: float = 0.0,
    phys_extra: float = 0.0,
    chaos_extra: float = 0.0,
    ele_res_mult: float = 0.25,
    chaos_res_mult: float = 1.0,
    eff_dps: float,
    pack_curse_factor: float,
    pack_base_dps: float,
    pack_min_clear_s: float,
    first_hit_s: float,
    neutralize_rate: float,
    cc_pack_frac: float,
    eff_range_buf: float,
    single_mob_raw: float,
    use_setup_s: float,
    pack_use_s: float,
    pack_use_hit: float,
    pack_runs: bool,
    pack_crits: tuple[float, float, int],
    pack_fresh: tuple[float, list[float]] | None,
    fresh_hit: float = 0.0,
    fresh_burns: list[float] | None = None,
    pack_burn: Any = None,
    mana_drain_ps_map: float,
    pack_upfront: float,
    pack_life_drain: float,
    pack_sacrifice: float,
    pack_es_drain: float,
    pack_pays_es: bool,
    uses_mana: bool,
    mana_regen: float,
    mana_kill: float,
    pack_mana_income: float,
    passive_life_regen: float,
    life_kill: float,
    es_regen: float,
    es_leech: float,
    es_kill: float,
    es_delay_cfg: float,
    es_recharge_map_ps: float,
    life_recharge_map_ps: float,
    remnants_ps: float,
    pack_leech: Any,
    rare_leech: Any,
    flask_mult: float,
    flask_gain_default: float,
    mana_charge_loss: bool,
    life_charge_loss: bool,
    lf: Any,
    mf: Any,
    life_flask_total: float,
    mana_flask_total: float,
    rare_dps: float,
    rare_drain: float,
    rare_income: float,
    rare_range_buffer: float,
    rare_first_hit: float,
    cc_rare_frac: float,
    rare_dodge: float,
    rare_pause: float,
    rare_inc_dmg_mult: float,
    rare_upfront: float,
    rare_life_drain: float,
    rare_sacrifice: float = 0.0,
    rare_es_sac_thresh: float = 0.0,
    rare_es_sac_div: float = 1.0,
    rare_es_drain: float,
    conv_early_end_resumes_cd: bool = False,
    flask_carry_fractions: bool = False,
    rare_use_s: float,
    rare_crits: tuple[float, float, int],
    rare_fresh: tuple[float, list[float]] | None,
    rare_burn: Any,
    rare_life_income: float,
    rare_es_leech: float,
    rare_mana_regen: float,
    stagger_pct: float,
    life_only: bool,
    chaos_immune: bool,
    normal_chaos_es: bool,
    eternal_life: bool,
    has_ghost_dance: bool,
    has_time_of_need: bool,
    ghost_shroud_interval: float = 10.1,
    ghost_shroud_cap: int = 3,
    ghost_timer_runs_at_cap: bool = False,
    _checked: bool = False,
) -> PreparedMapRunNative | None:
    """Pack invariant map run parameters once before iterating `for run_idx in range(runs):`."""
    pf_len = len(fresh_burns) if (pack_fresh and fresh_burns) else 0
    rf_len = len(rare_fresh[1]) if rare_fresh else 0
    if not can_use_native_map(p_name_low=p_name_low, pack_fresh_len=pf_len, rare_fresh_len=rf_len, _checked=_checked):
        return None

    g = gc or {}
    eff_armour_ratio = max(1.0, float(g.get("armourRatio", 10.0))) if armour_ratio is None else float(armour_ratio)
    eff_max_pdr = min(1.0, max(0.0, float(g.get("maxPlayerPDR", 90.0)) / 100.0)) if max_pdr is None else float(max_pdr)
    eff_chaos_es_mult = max(1.0, float(g.get("chaosEsDamageMult", 2.0))) if chaos_es_mult is None else float(chaos_es_mult)

    p = MapRunParams()
    p.eff_num_packs = int(eff_num_packs)
    p.mobs_per_pack = int(mp.mobs_per_pack)
    p.num_rares = int(mp.num_rares)
    p.has_map_plan = 1 if map_plan else 0
    p.has_device = 1 if device else 0
    p.init_portals_left = int(init_portals_left)
    p.init_ghost_shrouds = int(init_ghost_shrouds)
    p.has_conv = 1 if conv is not None else 0

    p.mob_hp = float(mp.mob_hp)
    p.rare_hp = float(mp.rare_hp)
    p.pack_hit = float(mp.pack_hit)
    p.rare_burst_hit = float(mp.rare_burst_hit)
    p.boss_timeout_seconds = float(mp.boss_profile.timeout_seconds)
    p.eff_pack_dist = float(eff_pack_dist)
    p.move_mps = float(move_mps)
    p.travel_scale = float(travel_scale)
    p.coverage = float(coverage)

    p.sc_mspd = float(sc_mspd)
    p.sc_mdmg = float(sc_mdmg)
    p.sc_rare_hp = float(sc_rare_hp)
    p.sc_rec = float(sc_rec)
    p.sc_shock_p = float(sc_shock_p)
    p.sc_ambush_p = float(sc_ambush_p)
    p.sc_ground_p = float(sc_ground_p)

    p.max_life = float(max_life)
    p.max_es = float(max_es)
    p.es_cap = float(es_cap)
    p.max_mana = float(max_mana)
    p.mom_frac = float(mom_frac)
    p.chaos_es_mult = max(1.0, eff_chaos_es_mult)
    p.stats_evasion = float(stats.evasion)
    p.stats_armour = float(stats.armour)
    p.stats_speed = float(stats.speed)
    p.stats_hits_per_use = float(stats.hits_per_use())
    p.stats_mana_cost = float(stats.mana_cost)
    p.stats_clip_bonus = float(stats.clip_bonus)
    from .sim import _clip_cold_params
    _sc_win, _sc_cyc = _clip_cold_params(stats)
    p.stats_clip_window = float(_sc_win)
    p.stats_clip_cycle_s = float(_sc_cyc)
    p.stats_ailment_seconds = float(stats.ailment_seconds)
    p.stats_es_sacrifice_pct_on_cast = float(stats.es_sacrifice_pct_on_cast)
    p.stats_es_sacrifice_more = float(stats.es_sacrifice_more)
    p.stats_life_leech_rate = max(0.0, float(stats.life_leech_rate))
    p.stats_life_on_hit_rate = max(0.0, float(stats.life_on_hit_rate))
    p.stats_mana_leech_rate = max(0.0, float(stats.mana_leech_rate))

    p.phys_damage = make_mitigation_curve(
        phys_mh, pool, stats.armour, is_phys=True, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.ele_damage = make_mitigation_curve(
        ele_mh, pool, stats.armour, is_ele=True, armour_applies_to_ele_pct=armour_ele_pct,
        ele_res=min_ele_res, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.chaos_damage = make_mitigation_curve(
        chaos_mh, chaos_pool, 0.0, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )

    p.calm_evade, p.calm_deflect, p.calm_taken = (float(x) for x in recent_hit.calm)
    p.hit_evade, p.hit_deflect, p.hit_taken = (float(x) for x in recent_hit.hit)
    p.block_p = float(block_p)
    p.spell_block_p = float(spell_block_p)
    p.dmg_taken_on_block = float(dmg_taken_on_block)
    p.deflect_mult = float(deflect_mult)

    p.pressure_mult = float(pressure_mult)
    p.crit_chance = float(crit_chance)
    p.crit_mult = float(crit_mult)
    p.break_armour = float(break_armour)
    p.ele_amp = float(ele_amp)
    p.ele_extra = float(ele_extra)
    p.phys_extra = float(phys_extra)
    p.chaos_extra = float(chaos_extra)
    p.ele_res_mult = float(ele_res_mult)
    p.chaos_res_mult = float(chaos_res_mult)

    p.eff_dps = float(eff_dps)
    p.pack_curse_factor = float(pack_curse_factor)
    p.pack_base_dps = float(pack_base_dps)
    p.pack_min_clear_s = float(pack_min_clear_s)
    p.first_hit_s = float(first_hit_s)
    p.neutralize_rate = float(neutralize_rate)
    p.cc_pack_frac = float(cc_pack_frac)
    p.eff_range_buf = float(eff_range_buf)
    p.single_mob_raw = float(single_mob_raw)
    p.use_setup_s = float(use_setup_s)
    p.pack_use_s = float(pack_use_s)
    p.pack_use_hit = float(pack_use_hit)
    p.pack_runs = 1 if pack_runs else 0
    p.pack_crit_chance = float(pack_crits[0])
    p.pack_crit_bonus = float(pack_crits[1])
    p.pack_crit_rolls = int(pack_crits[2])

    if pack_fresh and fresh_burns:
        p.has_pack_fresh = 1
        p.n_pack_fresh_burns = len(fresh_burns)
        p.pack_fresh_hit_share = float(pack_fresh[0])
        p.pack_fresh_hit = float(fresh_hit)
        for i, b in enumerate(fresh_burns):
            p.pack_fresh_burns[i] = float(b)

    if pack_burn is not None:
        p.has_pack_burn = 1
        p.pack_burn_mean = float(pack_burn.mean)
        p.pack_burn_channel = float(pack_burn.channel)

    p.mana_drain_ps_map = float(mana_drain_ps_map)
    p.pack_upfront = float(pack_upfront)
    p.pack_life_drain = float(pack_life_drain)
    p.pack_sacrifice = float(pack_sacrifice)
    p.pack_es_drain = float(pack_es_drain)
    p.pack_pays_es = 1 if pack_pays_es else 0
    p.uses_mana = 1 if uses_mana else 0

    p.mana_regen = float(mana_regen)
    p.mana_kill = float(mana_kill)
    p.pack_mana_income = float(pack_mana_income)
    p.passive_life_regen = float(passive_life_regen)
    p.life_kill = float(life_kill)
    p.es_regen = float(es_regen)
    p.es_leech = float(es_leech)
    p.es_kill = float(es_kill)
    p.es_delay_cfg = float(es_delay_cfg)
    p.es_recharge_map_ps = float(es_recharge_map_ps)
    p.life_recharge_map_ps = float(life_recharge_map_ps)
    p.remnants_ps = float(remnants_ps)

    p.pack_leech_runs = 1 if pack_leech.runs else 0
    p.pack_leech_hit = float(pack_leech.hit)
    p.pack_leech_rate_life = float(pack_leech.rates.get("life", 0.0))
    p.pack_leech_left_life = float(pack_leech.left.get("life", 0.0))
    p.pack_leech_rate_es = float(pack_leech.rates.get("es", 0.0))
    p.pack_leech_left_es = float(pack_leech.left.get("es", 0.0))
    p.pack_leech_rate_mana = float(pack_leech.rates.get("mana", 0.0))
    p.pack_leech_left_mana = float(pack_leech.left.get("mana", 0.0))

    p.rare_leech_runs = 1 if rare_leech.runs else 0
    p.rare_leech_rate_life = float(rare_leech.rates.get("life", 0.0))
    p.rare_leech_left_life = float(rare_leech.left.get("life", 0.0))
    p.rare_leech_rate_es = float(rare_leech.rates.get("es", 0.0))
    p.rare_leech_left_es = float(rare_leech.left.get("es", 0.0))
    p.rare_leech_rate_mana = float(rare_leech.rates.get("mana", 0.0))
    p.rare_leech_left_mana = float(rare_leech.left.get("mana", 0.0))

    p.flask_mult = float(flask_mult)
    p.flask_gain_default = float(flask_gain_default)
    p.mana_charge_loss = 1 if mana_charge_loss else 0
    p.life_charge_loss = 1 if life_charge_loss else 0

    p.lf_capacity = float(lf.capacity)
    p.lf_cost = float(lf.cost)
    p.lf_duration = float(lf.duration)
    p.lf_gain = float(lf.gain)
    p.lf_instant = float(lf.instant)
    p.lf_regen = float(lf.regen)
    p.lf_lasts = 1 if lf.lasts else 0
    p.life_flask_total = float(life_flask_total)

    p.mf_capacity = float(mf.capacity)
    p.mf_cost = float(mf.cost)
    p.mf_duration = float(mf.duration)
    p.mf_gain = float(mf.gain)
    p.mf_instant = float(mf.instant)
    p.mf_regen = float(mf.regen)
    p.mf_lasts = 1 if mf.lasts else 0
    p.mana_flask_total = float(mana_flask_total)

    p.rare_dps = float(rare_dps)
    p.rare_drain = float(rare_drain)
    p.rare_income = float(rare_income)
    p.rare_range_buffer = float(rare_range_buffer)
    p.rare_first_hit = float(rare_first_hit)
    p.cc_rare_frac = float(cc_rare_frac)
    p.rare_dodge = float(rare_dodge)
    p.rare_pause = float(rare_pause)
    p.rare_inc_dmg_mult = float(rare_inc_dmg_mult)
    p.rare_upfront = float(rare_upfront)
    p.rare_life_drain = float(rare_life_drain)
    p.rare_sacrifice = float(rare_sacrifice)
    p.rare_es_sac_thresh = float(rare_es_sac_thresh)
    p.rare_es_sac_div = float(rare_es_sac_div)
    p.rare_es_drain = float(rare_es_drain)
    p.conv_early_end_resumes_cd = 1 if conv_early_end_resumes_cd else 0
    p.flask_carry_fractions = 1 if flask_carry_fractions else 0
    p.rare_pays_es = 1 if (rare_source.es_cost > 0 or rare_source.es_per_second_cost > 0) else 0
    p.rare_clip_bonus = float(rare_source.clip_bonus)
    _rc_win, _rc_cyc = _clip_cold_params(rare_source)
    p.rare_clip_window = float(_rc_win)
    p.rare_clip_cycle_s = float(_rc_cyc)
    p.rare_use_s = float(rare_use_s)
    p.rare_ailment_seconds = float(rare_source.ailment_seconds)
    p.rare_crit_chance = float(rare_crits[0])
    p.rare_crit_bonus = float(rare_crits[1])
    p.rare_crit_rolls = int(rare_crits[2])

    if rare_fresh:
        p.has_rare_fresh = 1
        p.n_rare_fresh_burns = len(rare_fresh[1])
        p.rare_fresh_hit_share = float(rare_fresh[0])
        for i, share in enumerate(rare_fresh[1]):
            p.rare_fresh_burns[i] = float(rare_dps * share)

    if rare_burn is not None:
        p.has_rare_burn = 1
        p.rare_burn_mean = float(rare_burn.mean)
        p.rare_burn_channel = float(rare_burn.channel)

    p.rare_life_income = float(rare_life_income)
    p.rare_es_leech = float(rare_es_leech)
    p.rare_mana_regen = float(rare_mana_regen)
    p.rare_life_leech_rate = float(rare_source.life_leech_rate)
    p.rare_life_on_kill = max(0.0, float(rare_source.life_on_kill))
    p.rare_es_on_kill = max(0.0, float(rare_source.es_on_kill))
    p.rare_mana_on_kill = max(0.0, float(rare_source.mana_on_kill))

    p.pack_ll_overflow = 1 if stats.life_leech_overflow else 0
    p.pack_has_paid_ov = 1 if stats.paid_overflow_fraction is not None else 0
    p.pack_paid_ov = float(stats.paid_overflow_fraction or 0.0)
    p.pack_ll_full_factor = float(stats.life_leech_full_factor)

    p.rare_ll_overflow = 1 if rare_source.life_leech_overflow else 0
    p.rare_has_paid_ov = 1 if rare_source.paid_overflow_fraction is not None else 0
    p.rare_paid_ov = float(rare_source.paid_overflow_fraction or 0.0)
    p.rare_ll_full_factor = float(rare_source.life_leech_full_factor)

    if conv is not None:
        p.conv_mana_cost = float(conv.mana_cost)
        p.conv_cast_rate = float(conv.cast_rate)
        p.conv_duration = float(conv.duration)
        p.conv_cooldown = float(conv.cooldown)

    if stagger_pct > 0.0:
        p.has_stagger = 1
        p.stagger_is_dot = 1 if stats.stagger_is_dot else 0
        p.prevented_ratio = float(stagger_pct / (100.0 - stagger_pct))
        p.stagger_seconds = float(max(0.5, stats.stagger_delay_seconds))

    p.life_only = 1 if life_only else 0
    p.chaos_immune = 1 if chaos_immune else 0
    p.normal_chaos_es = 1 if normal_chaos_es else 0
    p.eternal_life = 1 if eternal_life else 0
    p.no_life_flask_recovery = 1 if stats.no_life_flask_recovery else 0
    p.has_ghost_dance = 1 if has_ghost_dance else 0
    p.has_time_of_need = 1 if has_time_of_need else 0
    p.ghost_shroud_cap = int(ghost_shroud_cap) if ghost_shroud_cap and ghost_shroud_cap > 0 else 3
    p.ghost_shroud_interval = float(ghost_shroud_interval) if ghost_shroud_interval and ghost_shroud_interval > 0.0 else 10.1
    p.ghost_timer_runs_at_cap = 1 if ghost_timer_runs_at_cap else 0

    plan_packs_arr = None
    n_plan_packs = 0
    if map_plan:
        packs = map_plan["packs"]
        n_plan_packs = len(packs)
        plan_packs_arr = (MapPlanPackC * n_plan_packs)()
        nc = next_contact or {}
        for i, q in enumerate(packs):
            entry = plan_packs_arr[i]
            entry.count = int(q["count"])
            entry.magic = 1 if q["magic"] else 0
            entry.gap = float(q["gap"])
            if i + 1 < n_plan_packs:
                nxt = packs[i + 1]
                entry.has_next = 1
                entry.next_magic = 1 if nxt["magic"] else 0
                entry.next_count = int(nxt["count"])
                entry.next_gap = float(nxt["gap"])
                entry.next_contact = float(nc.get((nxt["gap"], nxt["lateral"]), 0.0))
            else:
                entry.has_next = 0

    return PreparedMapRunNative(p, plan_packs_arr, n_plan_packs)


def run_map_packs_and_rares_c(
    prepared: PreparedMapRunNative,
    rng_state: MTState,
    *,
    _checked: bool = False,
) -> MapRunResult | None:
    """Execute one run's pack clearing (Section 2) + rares (Section 3) in C."""
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return None
    out = MapRunResult()
    rc = int(_LIB.map_run_packs_and_rares_c(
        byref(prepared.params),
        prepared.plan_packs,
        c_int32(prepared.n_plan_packs),
        byref(rng_state),
        byref(out),
    ))
    if rc != 0:
        return None
    return out


# =========================================================================
# Kernel D: Full-Suite Batch Map+Boss Native Execution (`run_map_suite_c`)
# =========================================================================

class StaticMapSuiteWorkload:
    """Immutable pre-packed C workload arrays for a full `simulate_map_suite` run."""

    __slots__ = (
        "n_jobs",
        "static_jobs",
        "static_packs",
        "unique_gl_pairs",
        "job_meta",
        "select_inputs",
        "generated",
        "device_dicts",
        "extra_res_list",
    )

    def __init__(
        self,
        n_jobs: int,
        static_jobs: Any,
        static_packs: Any,
        unique_gl_pairs: tuple[tuple[float, float], ...],
        job_meta: tuple[tuple[Any, ...], ...],
        select_inputs: tuple[tuple[float, int, float, float, float], ...],
        generated: bool,
        device_dicts: tuple[dict[str, Any] | None, ...],
        extra_res_list: tuple[float, ...],
    ) -> None:
        self.n_jobs = n_jobs
        self.static_jobs = static_jobs
        self.static_packs = static_packs
        self.unique_gl_pairs = unique_gl_pairs
        self.job_meta = job_meta
        self.select_inputs = select_inputs
        self.generated = generated
        self.device_dicts = device_dicts
        self.extra_res_list = extra_res_list


_STATIC_WORKLOAD_CACHE: dict[tuple[Any, ...], StaticMapSuiteWorkload] = {}


def get_static_waystone_workload(
    runs: int,
    alloc: list[tuple[Any, int]],
    base_mp: Any,
    workload_fn: Any,
    irradiated_life: float,
    scenarios_id: int,
) -> StaticMapSuiteWorkload | None:
    """Build or retrieve cached static C arrays for `waystone_t15_juiced` with `runs` maps."""
    if not _HAS_CTYPES:
        return None
    cache_key = (int(runs), scenarios_id, id(base_mp), id(workload_fn))
    cached = _STATIC_WORKLOAD_CACHE.get(cache_key)
    if cached is not None:
        return cached

    bp = base_mp.boss_profile
    jobs_raw: list[tuple[Any, Any, float]] = []
    gl_map: dict[tuple[float, float], int] = {}
    gl_pairs: list[tuple[float, float]] = []
    total_packs = 0

    for idx, (sc, count) in enumerate(alloc):
        w_each = sc.weight / count
        for repeat in range(count):
            plan = workload_fn(idx, repeat)
            packs = plan["packs"]
            total_packs += len(packs)
            for q in packs[1:]:
                key = (q["gap"], q["lateral"])
                if key not in gl_map:
                    gl_map[key] = len(gl_pairs)
                    gl_pairs.append(key)
            jobs_raw.append((sc, plan, w_each))

    if len(gl_pairs) > MAX_GL_PAIRS:
        return None

    n_jobs = len(jobs_raw)
    static_jobs = (StaticMapJobC * n_jobs)()
    static_packs = (SuitePackC * total_packs)() if total_packs > 0 else None
    job_meta: list[tuple[Any, ...]] = []
    select_inputs: list[tuple[float, int, float, float, float]] = []
    device_dicts: list[dict[str, Any] | None] = []
    extra_res_list: list[float] = []

    from .sim import IRRADIATED_DAMAGE
    pack_cursor = 0
    for j, (sc, plan, w_each) in enumerate(jobs_raw):
        e = plan["effects"]
        preset = plan["preset"]
        pcode = PRESET_CODES.get(preset, 5)
        is_irr = bool(plan["irradiated"])
        hp = e["life"] * e["potency"] * (irradiated_life if is_irr else 1.0)
        dmg_m = IRRADIATED_DAMAGE if is_irr else 1.0
        boss_base_hp = bp.hp * hp * (1 + 0.12 * plan["overseers"] + 0.08 * e["bossMods"])
        packs = plan["packs"]
        n_p = len(packs)
        mobs_per_pack = round(base_mp.mobs_per_pack * e["pack"])
        mob_hp = base_mp.mob_hp * hp
        rare_hp = base_mp.rare_hp * hp
        eff_num_packs = n_p if n_p >= 10 else 10
        sc_mspd = float(e["speed"])
        sc_mdmg = float(e["damage"])
        sc_rare_hp = float(1 + 0.12 * e["rarity"])
        sc_rec = float(e["recovery"])
        sc_extra_res = float(e["resistance"])
        sc_shock_p = 0.24 if e["shock"] else 0.0
        sc_ambush_p = float(sc.ambush_p)
        sc_ground_p = 0.22 if e["burn"] else 0.04
        sc_range_comp = float(sc.range_compression)
        extra = e["extra"]

        sj = static_jobs[j]
        sj.seed_idx = int(plan["seed"])
        sj.runs = 1
        sj.has_map_plan = 1
        sj.has_device = 1
        sj.eff_num_packs = int(eff_num_packs)
        sj.mobs_per_pack = int(mobs_per_pack)
        sj.num_rares = int(plan["rares"])
        sj.softcore_portals = int(plan["revives"])
        sj.pack_offset = pack_cursor
        sj.n_packs = n_p
        sj.preset_code = pcode
        sj.is_irradiated = 1 if is_irr else 0

        sj.mob_hp = float(mob_hp)
        sj.rare_hp = float(rare_hp)
        sj.pack_hit = float(base_mp.pack_hit * dmg_m)
        sj.rare_burst_hit = float(base_mp.rare_burst_hit * dmg_m)
        sj.distance_between_packs = float(base_mp.distance_between_packs)
        sj.boss_timeout_seconds = float(bp.timeout_seconds)
        sj.boss_base_hp = float(boss_base_hp)
        sj.bp_base_phys_hit = float(bp.base_phys_hit * dmg_m)
        sj.bp_base_ele_hit = float(bp.base_ele_hit * dmg_m)
        sj.bp_base_chaos_hit = float(bp.base_chaos_hit * dmg_m)
        sj.bp_slam_phys = float(bp.slam_phys * dmg_m)
        sj.bp_slam_ele = float(bp.slam_ele * dmg_m)
        sj.bp_slam_chaos = float(bp.slam_chaos * dmg_m)

        sj.sc_range_comp = sc_range_comp
        sj.sc_mspd = sc_mspd
        sj.sc_mdmg = sc_mdmg
        sj.sc_rare_hp = sc_rare_hp
        sj.sc_rec = sc_rec
        sj.sc_extra_res = sc_extra_res
        sj.sc_shock_p = sc_shock_p
        sj.sc_ambush_p = sc_ambush_p
        sj.sc_ground_p = sc_ground_p

        sj.dev_armour = float(e["armour"])
        sj.dev_shield = float(e["shield"])
        sj.dev_evasion = float(e["evasion"])
        sj.dev_accuracy = float(e["accuracy"])
        sj.dev_cooldown = float(e["cooldown"])
        sj.dev_crit_chance = float(e["critChance"])
        sj.dev_crit_bonus = float(e["critBonus"])
        sj.dev_crit_defence = float(e["critDefence"])
        sj.dev_enfeeble = 1.0 if e["enfeeble"] else 0.0
        sj.dev_slow = 1.0 if e["slow"] else 0.0
        sj.dev_weakness = 1.0 if e["weakness"] else 0.0
        sj.dev_chill = float(e["chill"])
        sj.dev_flask = float(e["flask"])
        sj.dev_curse_loss = float(e["curseLoss"])
        sj.dev_threshold = float(e["threshold"])
        sj.dev_stun_threshold = float(e["stunThreshold"])
        sj.dev_stun = float(e["stun"])
        sj.dev_ailments = float(e["ailments"])
        sj.dev_armour_break = float(e["armourBreak"])
        sj.dev_bleed = float(e["bleed"])
        sj.dev_poison = float(e["poison"])
        sj.dev_penetration = float(e["penetration"])
        sj.dev_max_loss = float(e["maxLoss"])
        sj.dev_add_ele = float(extra["Fire"] + extra["Cold"] + extra["Lightning"])
        sj.dev_add_chaos = float(extra["Chaos"])

        for pi, q in enumerate(packs):
            sp = static_packs[pack_cursor + pi]
            sp.count = int(q["count"])
            sp.magic = 1 if q["magic"] else 0
            sp.gap = float(q["gap"])
            if pi + 1 < n_p:
                nxt = packs[pi + 1]
                sp.has_next = 1
                sp.next_magic = 1 if nxt["magic"] else 0
                sp.next_count = int(nxt["count"])
                sp.next_gl_idx = gl_map[(nxt["gap"], nxt["lateral"])]
                sp.next_gap = float(nxt["gap"])
            else:
                sp.has_next = 0
        pack_cursor += n_p

        sc_id = f"{preset}-{plan['seed']}"
        sc_label = f"T15 {preset} · {sc.route_area}"
        tablets_tuple = tuple(t["kind"] for t in plan["tablets"])
        affixes_tuple = tuple(r["id"] for r in plan["mods"] + plan["bonus"])
        job_meta.append((
            sc_id,
            sc_label,
            w_each,
            preset,
            plan["labels"],
            tablets_tuple,
            affixes_tuple,
            plan["atlas"],
            n_p,
            int(plan["rares"]),
            pcode,
        ))
        select_inputs.append((mob_hp, int(mobs_per_pack), sc_extra_res, sc_range_comp, sc_mspd))
        device_dicts.append(e)
        extra_res_list.append(sc_extra_res)

    wl = StaticMapSuiteWorkload(
        n_jobs=n_jobs,
        static_jobs=static_jobs,
        static_packs=static_packs,
        unique_gl_pairs=tuple(gl_pairs),
        job_meta=tuple(job_meta),
        select_inputs=tuple(select_inputs),
        generated=True,
        device_dicts=tuple(device_dicts),
        extra_res_list=tuple(extra_res_list),
    )
    if len(_STATIC_WORKLOAD_CACHE) >= 32:
        _STATIC_WORKLOAD_CACHE.clear()
    _STATIC_WORKLOAD_CACHE[cache_key] = wl
    return wl


def build_explicit_suite_workload(
    alloc: list[tuple[Any, int]],
    mp: Any,
) -> StaticMapSuiteWorkload | None:
    """Build C workload arrays for a non-generated explicit `MapProfile` suite (<=7 scenarios)."""
    if not _HAS_CTYPES:
        return None
    bp = mp.boss_profile
    n_jobs = len(alloc)
    static_jobs = (StaticMapJobC * n_jobs)()
    job_meta: list[tuple[Any, ...]] = []
    select_inputs: list[tuple[float, int, float, float, float]] = []
    device_dicts: list[dict[str, Any] | None] = []
    extra_res_list: list[float] = []

    for idx, (sc, count) in enumerate(alloc):
        eff_num_packs = int(round(mp.num_packs * float(sc.pack_density_mult)))
        if eff_num_packs < 10:
            eff_num_packs = 10
        sj = static_jobs[idx]
        sj.seed_idx = idx
        sj.runs = int(count)
        sj.has_map_plan = 0
        sj.has_device = 0
        sj.eff_num_packs = eff_num_packs
        sj.mobs_per_pack = int(mp.mobs_per_pack)
        sj.num_rares = int(mp.num_rares)
        sj.softcore_portals = 1
        sj.pack_offset = 0
        sj.n_packs = 0
        sj.preset_code = 5

        sj.mob_hp = float(mp.mob_hp)
        sj.rare_hp = float(mp.rare_hp)
        sj.pack_hit = float(mp.pack_hit)
        sj.rare_burst_hit = float(mp.rare_burst_hit)
        sj.distance_between_packs = float(mp.distance_between_packs)
        sj.boss_timeout_seconds = float(bp.timeout_seconds)
        sj.boss_base_hp = float(bp.hp)
        sj.bp_base_phys_hit = float(bp.base_phys_hit)
        sj.bp_base_ele_hit = float(bp.base_ele_hit)
        sj.bp_base_chaos_hit = float(bp.base_chaos_hit)
        sj.bp_slam_phys = float(bp.slam_phys)
        sj.bp_slam_ele = float(bp.slam_ele)
        sj.bp_slam_chaos = float(bp.slam_chaos)

        sj.sc_range_comp = float(sc.range_compression)
        sj.sc_mspd = float(sc.monster_speed_mult)
        sj.sc_mdmg = float(sc.monster_dmg_mult)
        sj.sc_rare_hp = float(sc.rare_hp_mult)
        sj.sc_rec = float(sc.recovery_mult)
        sj.sc_extra_res = float(sc.extra_ele_res)
        sj.sc_shock_p = float(sc.shock_ground_p)
        sj.sc_ambush_p = float(sc.ambush_p)
        sj.sc_ground_p = float(sc.ground_hazard_p)

        job_meta.append((
            sc.id,
            sc.label,
            float(sc.weight),
            None,
            None,
            None,
            None,
            None,
            0,
            int(mp.num_rares),
            bool(sc.dangerous_for_hc),
        ))
        select_inputs.append((float(mp.mob_hp), int(mp.mobs_per_pack), float(sc.extra_ele_res), float(sc.range_compression), float(sc.monster_speed_mult)))
        device_dicts.append(None)
        extra_res_list.append(float(sc.extra_ele_res))

    return StaticMapSuiteWorkload(
        n_jobs=n_jobs,
        static_jobs=static_jobs,
        static_packs=None,
        unique_gl_pairs=(),
        job_meta=tuple(job_meta),
        select_inputs=tuple(select_inputs),
        generated=False,
        device_dicts=tuple(device_dicts),
        extra_res_list=tuple(extra_res_list),
    )


def _pack_res_inputs(rin: tuple[Any, ...] | None) -> ResInputsC:
    r = ResInputsC()
    if rin is None:
        return r
    ele, raw_total, total_1, phys_25, non_chaos, is_attack, has_cd, cd_den, bonus, one_plus_bonus = rin
    r.ele = float(ele)
    r.raw_total = float(raw_total)
    r.total_1 = float(total_1)
    r.phys_25 = float(phys_25)
    r.non_chaos = float(non_chaos)
    r.cd_den = float(cd_den)
    r.bonus = float(bonus)
    r.one_plus_bonus = float(one_plus_bonus)
    r.is_attack = 1 if is_attack else 0
    r.has_cd = 1 if has_cd else 0
    return r


def _pack_rare_bundle_template(rb: Any) -> RareBundleTemplateC | None:
    out = RareBundleTemplateC()
    if rb is None:
        out.valid = 0
        return out
    if rb.rare_fresh and len(rb.rare_fresh[1]) > MAX_FRESH_BURNS:
        return None
    out.valid = 1
    out.rare_pays_es = 1 if rb.rare_pays_es else 0
    out.rare_crit_rolls = int(rb.rare_crits[2])
    out.rare_crit_chance = float(rb.rare_crits[0])
    out.rare_crit_bonus = float(rb.rare_crits[1])
    if rb.rare_fresh:
        out.has_rare_fresh = 1
        out.n_rare_fresh_burns = len(rb.rare_fresh[1])
        out.rare_fresh_hit_share = float(rb.rare_fresh[0])
        for i, share in enumerate(rb.rare_fresh[1]):
            out.rare_fresh_shares[i] = float(share)
    if rb.rare_burn is not None:
        out.has_rare_burn = 1
        out.rare_burn_mean = float(rb.rare_burn.mean)
        out.rare_burn_channel = float(rb.rare_burn.channel)

    out.rare_drain = float(rb.rare_drain)
    out.rare_income = float(rb.rare_income)
    out.rare_range_buffer_base = float(rb.rare_range_buffer_base)
    out.rare_first_hit = float(rb.rare_first_hit)
    out.cc_rare_frac = float(rb.cc_rare_frac)
    out.rare_dodge = float(rb.rare_dodge)
    out.rare_pause = float(rb.rare_pause)
    out.rare_upfront = float(rb.rare_upfront)
    out.rare_life_drain = float(rb.rare_life_drain)
    out.rare_es_drain = float(rb.rare_es_drain)
    out.rare_clip_bonus = float(rb.rare_clip_bonus)
    out.rare_clip_window = float(rb.rare_clip_window)
    out.rare_clip_cycle_s = float(rb.rare_clip_cycle_s)
    out.rare_use_s = float(rb.rare_use_s)
    out.rare_ailment_seconds = float(rb.rare_ailment_seconds)
    out.rare_life_income = float(rb.rare_life_income)
    out.rare_es_leech = float(rb.rare_es_leech)
    out.rare_mana_regen = float(rb.rare_mana_regen)
    out.rare_life_leech_rate = float(rb.rare_life_leech_rate)
    out.rare_life_on_kill = float(rb.rare_life_on_kill)
    out.rare_es_on_kill = float(rb.rare_es_on_kill)
    out.rare_mana_on_kill = float(rb.rare_mana_on_kill)

    rl = rb.rare_leech
    out.rare_leech_runs = 1 if rl.runs else 0
    out.rare_leech_rate_life = float(rl.rates.get("life", 0.0))
    out.rare_leech_left_life = float(rl.left.get("life", 0.0))
    out.rare_leech_rate_es = float(rl.rates.get("es", 0.0))
    out.rare_leech_left_es = float(rl.left.get("es", 0.0))
    out.rare_leech_rate_mana = float(rl.rates.get("mana", 0.0))
    out.rare_leech_left_mana = float(rl.left.get("mana", 0.0))

    rs = rb.rare_source
    out.rare_ll_overflow = 1 if rs.life_leech_overflow else 0
    out.rare_has_paid_ov = 1 if rs.paid_overflow_fraction is not None else 0
    out.rare_paid_ov = float(rs.paid_overflow_fraction or 0.0)
    out.rare_ll_full_factor = float(rs.life_leech_full_factor)
    out.rare_sacrifice = float(getattr(rb, "rare_sacrifice", 0.0) or 0.0)
    out.rare_es_sac_thresh = float(getattr(rb, "rare_es_sac_thresh", 0.0) or 0.0)
    out.rare_es_sac_div = float(getattr(rb, "rare_es_sac_div", 1.0) or 1.0)
    return out


def pack_map_option_template(
    mprep: Any,
    rbundles_by_flag: dict[bool, Any],
    next_contact_base: list[float] | tuple[float, ...],
    *,
    rare_stats: Any,
    tc_active: bool,
    init_shrouds: int,
    gc: dict[str, Any],
    boss_tpl_idx: int,
    conv_early_end_resumes_cd: bool = False,
    flask_carry_fractions: bool = False,
) -> MapOptionTemplateC | None:
    """Pack a suite-invariant `sim._PreparedMapOption` into a C `MapOptionTemplateC`."""
    pf_len = len(mprep.pack_fresh[1]) if mprep.pack_fresh else 0
    if not can_use_native_map(p_name_low=mprep.p_name_low, pack_fresh_len=pf_len, rare_fresh_len=0, _checked=True):
        return None
    if len(next_contact_base) > MAX_GL_PAIRS:
        return None

    rb0 = _pack_rare_bundle_template(rbundles_by_flag.get(False))
    rb1 = _pack_rare_bundle_template(rbundles_by_flag.get(True))
    if rb0 is None or rb1 is None:
        return None

    eff_armour_ratio = max(1.0, float(gc.get("armourRatio", 10.0)))
    eff_max_pdr = min(1.0, max(0.0, float(gc.get("maxPlayerPDR", 90.0)) / 100.0))

    tpl = MapOptionTemplateC()
    p = tpl.base_params
    stats = mprep.stats
    conv = mprep.conv
    lf = mprep.lf
    mf = mprep.mf

    p.init_ghost_shrouds = int(init_shrouds)
    p.has_conv = 1 if conv is not None else 0
    p.coverage = float(mprep.coverage)

    p.max_life = float(mprep.max_life)
    p.max_es = float(mprep.max_es)
    p.es_cap = float(mprep.es_cap)
    p.max_mana = float(mprep.max_mana)
    p.mom_frac = float(mprep.mom_frac)
    p.chaos_es_mult = float(mprep.chaos_es_mult)
    p.stats_evasion = float(stats.evasion)
    p.stats_armour = float(stats.armour)
    p.stats_speed = float(stats.speed)
    p.stats_hits_per_use = float(mprep.stats_hits_per_use)
    p.stats_mana_cost = float(stats.mana_cost)
    p.stats_clip_bonus = float(stats.clip_bonus)
    from .sim import _clip_cold_params
    _sc_win, _sc_cyc = _clip_cold_params(stats)
    p.stats_clip_window = float(_sc_win)
    p.stats_clip_cycle_s = float(_sc_cyc)
    p.stats_ailment_seconds = float(stats.ailment_seconds)
    p.stats_es_sacrifice_pct_on_cast = float(stats.es_sacrifice_pct_on_cast)
    p.stats_es_sacrifice_more = float(stats.es_sacrifice_more)
    p.stats_life_leech_rate = float(mprep.stats_life_leech_pos)
    p.stats_life_on_hit_rate = float(mprep.stats_life_on_hit_pos)
    p.stats_mana_leech_rate = float(mprep.stats_mana_leech_pos)

    p.phys_damage = make_mitigation_curve(
        mprep.phys_mh, mprep.pool, stats.armour, is_phys=True, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.ele_damage = make_mitigation_curve(
        mprep.ele_mh, mprep.pool, stats.armour, is_ele=True,
        armour_applies_to_ele_pct=mprep.armour_ele_pct, ele_res=mprep.min_ele_res,
        armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )
    p.chaos_damage = make_mitigation_curve(
        mprep.chaos_mh, mprep.chaos_pool, 0.0, armour_ratio=eff_armour_ratio, max_pdr=eff_max_pdr,
    )

    p.calm_evade, p.calm_deflect, p.calm_taken = mprep.base_rh_calm
    p.hit_evade, p.hit_deflect, p.hit_taken = mprep.base_rh_hit
    p.block_p = float(mprep.block_p)
    p.spell_block_p = float(mprep.spell_block_p)
    p.dmg_taken_on_block = float(mprep.dmg_taken_on_block)
    p.deflect_mult = float(mprep.deflect_mult)
    p.ele_res_mult = float(mprep.ele_res_mult)
    p.chaos_res_mult = float(mprep.chaos_res_mult)

    p.first_hit_s = float(mprep.first_hit_s)
    p.neutralize_rate = float(mprep.neutralize_rate)
    p.use_setup_s = float(mprep.use_setup_s)
    p.pack_use_s = float(mprep.pack_use_s)
    p.pack_runs = 1 if mprep.pack_runs else 0
    p.pack_crit_chance = float(mprep.pack_crits[0])
    p.pack_crit_bonus = float(mprep.pack_crits[1])
    p.pack_crit_rolls = int(mprep.pack_crits[2])

    if mprep.pack_fresh:
        p.has_pack_fresh = 1
        p.n_pack_fresh_burns = len(mprep.pack_fresh[1])
        p.pack_fresh_hit_share = float(mprep.pack_fresh[0])
        for i, share in enumerate(mprep.pack_fresh[1]):
            tpl.pack_fresh_shares[i] = float(share)

    if mprep.pack_burn is not None:
        p.has_pack_burn = 1
        p.pack_burn_mean = float(mprep.pack_burn.mean)
        p.pack_burn_channel = float(mprep.pack_burn.channel)

    p.mana_drain_ps_map = float(mprep.mana_drain_ps_map)
    p.pack_upfront = float(mprep.pack_upfront)
    p.pack_life_drain = float(mprep.pack_life_drain)
    p.pack_sacrifice = float(mprep.pack_sacrifice)
    p.pack_es_drain = float(mprep.pack_es_drain)
    p.pack_pays_es = 1 if mprep.pack_pays_es else 0
    p.uses_mana = 1 if mprep.uses_mana else 0

    p.mana_regen = float(mprep.mana_regen)
    p.mana_kill = float(mprep.mana_kill)
    p.pack_mana_income = float(mprep.pack_mana_income)
    p.passive_life_regen = float(mprep.passive_life_regen)
    p.life_kill = float(mprep.life_kill)
    p.es_regen = float(mprep.es_regen)
    p.es_leech = float(mprep.es_leech)
    p.es_kill = float(mprep.es_kill)
    p.es_delay_cfg = float(mprep.es_delay_cfg)
    p.es_recharge_map_ps = float(mprep.es_recharge_map_ps)
    p.life_recharge_map_ps = float(mprep.life_recharge_map_ps)
    p.remnants_ps = float(mprep.remnants_ps)

    pl = mprep.pack_leech
    p.pack_leech_runs = 1 if pl.runs else 0
    p.pack_leech_hit = float(pl.hit)
    p.pack_leech_rate_life = float(pl.rates.get("life", 0.0))
    p.pack_leech_left_life = float(pl.left.get("life", 0.0))
    p.pack_leech_rate_es = float(pl.rates.get("es", 0.0))
    p.pack_leech_left_es = float(pl.left.get("es", 0.0))
    p.pack_leech_rate_mana = float(pl.rates.get("mana", 0.0))
    p.pack_leech_left_mana = float(pl.left.get("mana", 0.0))

    p.lf_capacity = float(lf.capacity)
    p.lf_cost = float(lf.cost)
    p.lf_duration = float(lf.duration)
    p.lf_gain = float(lf.gain)
    p.lf_instant = float(lf.instant)
    p.lf_regen = float(mprep.lf_regen)
    p.lf_lasts = 1 if lf.lasts else 0
    p.life_flask_total = float(mprep.life_flask_total)

    p.mf_capacity = float(mf.capacity)
    p.mf_cost = float(mf.cost)
    p.mf_duration = float(mf.duration)
    p.mf_gain = float(mf.gain)
    p.mf_instant = float(mf.instant)
    p.mf_regen = float(mprep.mf_regen)
    p.mf_lasts = 1 if mf.lasts else 0
    p.mana_flask_total = float(mprep.mana_flask_total)

    p.pack_ll_overflow = 1 if stats.life_leech_overflow else 0
    p.pack_has_paid_ov = 1 if stats.paid_overflow_fraction is not None else 0
    p.pack_paid_ov = float(stats.paid_overflow_fraction or 0.0)
    p.pack_ll_full_factor = float(stats.life_leech_full_factor)

    if conv is not None:
        p.conv_mana_cost = float(conv.mana_cost)
        p.conv_cast_rate = float(conv.cast_rate)
        p.conv_duration = float(conv.duration)
        p.conv_cooldown = float(conv.cooldown)

    if mprep.has_stagger:
        p.has_stagger = 1
        p.stagger_is_dot = 1 if mprep.stagger_is_dot else 0
        p.prevented_ratio = float(mprep.prevented_ratio)
        p.stagger_seconds = float(mprep.stagger_seconds)

    p.life_only = 1 if mprep.life_only else 0
    p.chaos_immune = 1 if mprep.chaos_immune else 0
    p.normal_chaos_es = 1 if mprep.normal_chaos_es else 0
    p.eternal_life = 1 if mprep.eternal_life else 0
    p.no_life_flask_recovery = 1 if mprep.stats_no_life_flask else 0
    p.has_ghost_dance = 1 if mprep.has_ghost_dance else 0
    p.has_time_of_need = 1 if mprep.has_time_of_need else 0
    p.ghost_shroud_cap = int(getattr(mprep, "ghost_shroud_cap", 3) or 3)
    p.ghost_shroud_interval = float(getattr(mprep, "ghost_shroud_base_interval", 10.1) or 10.1)
    p.ghost_timer_runs_at_cap = 1 if getattr(mprep, "ghost_timer_runs_at_cap", False) else 0
    p.conv_early_end_resumes_cd = 1 if conv_early_end_resumes_cd else 0
    p.flask_carry_fractions = 1 if flask_carry_fractions else 0

    tpl.engage_dist_mult = float(mprep.engage_dist_mult)
    tpl.base_move_mps = float(mprep.base_move_mps)
    tpl.base_evade_p = float(mprep.base_evade_p)
    from .sim import MAP_PROFILES, _evasion_avoid_prob, _monster_accuracy
    _t15_bp = MAP_PROFILES["waystone_t15"].boss_profile
    _irr_pack_acc = _monster_accuracy(_t15_bp.enemy_level + 1, _t15_bp.enemy_accuracy)
    tpl.irr_base_evade_p = float(_evasion_avoid_prob(stats.evasion, enemy_accuracy=_irr_pack_acc, pob_evade_chance=stats.evade_chance))
    tpl.deflect_p = float(mprep.deflect_p)
    tpl.evade_cap = float(mprep.evade_cap)
    tpl.evasion_after_share = float(mprep.evasion_after_share)
    tpl.deflect_after_val = float(mprep.deflect_after_val)
    tpl.dmg_taken_after_hit = float(mprep.dmg_taken_after_hit)
    tpl.min_ele_res = float(mprep.min_ele_res)
    tpl.base_eff_dps = float(mprep.base_eff_dps)
    tpl.base_pack_curse_factor = float(mprep.base_pack_curse_factor)
    tpl.base_tc_curse_up = float(mprep.base_tc_curse_up)
    tpl.base_enf_curse_up = float(mprep.base_enf_curse_up)
    tpl.base_pack_min_clear_s = float(mprep.base_pack_min_clear_s)
    if mprep.needs_cooldown_check:
        spd = float(stats.speed)
        tpl.cooldown_interval = 1.0 / (spd if spd > 0.08 else 0.08)
        tpl.cooldown_floor_mult = 0.72 if spd < 0.35 else 0.50
    tpl.base_cc_pack_frac = float(mprep.base_cc_pack_frac)
    tpl.range_buffer_base = float(mprep.range_buffer_base)
    tpl.sk_up_times_rot = float(mprep.sk_up_times_rot)

    if rare_stats is not None:
        tpl.has_rare_stats = 1
        tpl.rare_eff_dps = float(rare_stats.effective_dps)
        if mprep.single_rare_fallback is not None:
            tpl.has_single_rare_fallback = 1
            tpl.single_rare_eff_dps = float(mprep.single_rare_fallback.effective_dps)

    for i, val in enumerate(next_contact_base):
        tpl.next_contact_base[i] = float(val)

    tpl.res_in_stats = _pack_res_inputs(mprep.res_in_stats)
    tpl.res_in_boss = _pack_res_inputs(mprep.res_in_boss)
    tpl.res_in_rare = _pack_res_inputs(mprep.res_in_rare)
    tpl.res_in_single = _pack_res_inputs(mprep.res_in_single)
    tpl.rare_bundles[0] = rb0
    tpl.rare_bundles[1] = rb1

    tpl.tc_active = 1 if tc_active else 0
    tpl.has_enfeeble_buff = 1 if mprep.has_enfeeble_buff else 0
    tpl.has_off_curse_map = 1 if mprep.has_off_curse_map else 0
    tpl.needs_cooldown_check = 1 if mprep.needs_cooldown_check else 0
    tpl.boss_tpl_idx = int(boss_tpl_idx)
    return tpl


def pack_boss_suite_template(
    bprep: Any,
    bp_base: Any,
    *,
    boss_acc: float,
    gc: dict[str, Any],
    opening_shrouds_default: int,
    clips: Any = None,
    conv_early_end_resumes_cd: bool = False,
) -> BossSuiteTemplateC | None:
    """Pack a suite-invariant map boss `_PreparedBossSetup` into a C `BossSuiteTemplateC`."""
    if bp_base.script:
        return None
    nat = prepare_boss_from_prepared(
        bprep,
        bp_base,
        None,
        float(bp_base.hp),
        rec_m=1.0,
        dmg_m=1.0,
        mspd_m=1.0,
        boss_acc=boss_acc,
        gc=gc,
        opening_shrouds_default=opening_shrouds_default,
        clips=clips,
        conv_early_end_resumes_cd=conv_early_end_resumes_cd,
        _checked=True,
    )
    if nat is None:
        return None
    tpl = BossSuiteTemplateC()
    tpl.base_params = nat.params
    tpl.max_life_overleech = float(nat.max_life_overleech)
    tpl.base_boss_interval_mult = float(nat.base_boss_interval_mult)
    tpl.base_enfeeble_dmg_mult = float(nat.base_enfeeble_dmg_mult)
    tpl.bp_hit_interval = float(bp_base.hit_interval)
    tpl.bp_slam_interval = float(bp_base.slam_interval)
    tpl.bp_arena_dot_dps = float(bp_base.arena_dot_dps)
    tpl.arena_dot_res_mult = float(nat.arena_dot_res_mult)
    tpl.es_recharge_base = float(nat.es_recharge_base)
    tpl.life_recharge_base = float(nat.life_recharge_base)
    tpl.life_flask_base = float(nat.life_flask_base)
    tpl.life_regen_pos = float(nat.life_regen_pos)
    tpl.es_regen_val = float(nat.es_regen_val)
    tpl.es_leech_val = float(nat.es_leech_val)
    tpl.life_gain_base = float(nat.life_gain_base)
    tpl.life_leech_val = float(nat.life_leech_val)
    if bp_base.phase_thresholds:
        tpl.has_phase_thresholds = 1
        tpl.phases = len(bp_base.phase_thresholds)
        for i, frac in enumerate(bp_base.phase_thresholds):
            tpl.phase_fracs[i] = float(frac)
    else:
        tpl.has_phase_thresholds = 0
        tpl.phases = int(bp_base.phases)
    from .sim import _monster_accuracy
    irr_acc = _monster_accuracy(bp_base.enemy_level + 1, bp_base.enemy_accuracy)
    irr_calm, irr_hit = bprep.get_evade(irr_acc)
    tpl.irr_calm_evade = float(irr_calm[0])
    tpl.irr_hit_evade = float(irr_hit[0])
    return tpl


def run_map_suite_c(
    options: list[MapOptionTemplateC],
    boss_templates: list[BossSuiteTemplateC],
    workload: StaticMapSuiteWorkload,
    opt_indices: list[int] | None,
    *,
    base_seed: int,
    is_softcore: bool,
    stop_on_death: bool,
    required_preset_mask: int,
    _checked: bool = False,
) -> tuple[Any, int] | None:
    """Execute an entire `simulate_map_suite` (all packs, rares, AND map bosses) in a single C call."""
    if not (DLL_LOADED and (_checked or not _env_disabled())):
        return None
    n_options = len(options)
    n_boss = len(boss_templates)
    n_jobs = workload.n_jobs
    if n_options <= 0 or n_boss <= 0 or n_jobs <= 0:
        return None

    opts_arr = (MapOptionTemplateC * n_options)(*options)
    boss_arr = (BossSuiteTemplateC * n_boss)(*boss_templates)
    opt_idx_arr = (c_int32 * n_jobs)(*opt_indices) if opt_indices is not None else None
    out_jobs = (MapJobOutC * n_jobs)()
    n_completed = c_int32(0)

    rc = int(_LIB.run_map_suite_c(
        opts_arr,
        c_int32(n_options),
        boss_arr,
        c_int32(n_boss),
        workload.static_jobs,
        workload.static_packs,
        c_int32(n_jobs),
        opt_idx_arr,
        c_int64(base_seed),
        c_int32(1 if is_softcore else 0),
        c_int32(1 if stop_on_death else 0),
        c_uint32(required_preset_mask),
        out_jobs,
        byref(n_completed),
    ))
    if rc != 0:
        return None
    n_done = int(n_completed.value)
    if _UNPACK_JOB_OUT.size == sizeof(MapJobOutC):
        buf = memoryview(out_jobs).cast("B")[: n_done * _UNPACK_JOB_OUT.size]
        return tuple(_UNPACK_JOB_OUT.iter_unpack(buf)), n_done
    return tuple(
        (
            jo.completed_runs, jo.completions, jo.survivals, jo.mana_starved,
            jo.fail_pack, jo.fail_ground, jo.fail_rare, jo.fail_boss_death,
            jo.fail_boss_timeout, 0,
            jo.total_time, jo.total_pack_time, jo.total_travel_time,
            jo.total_boss_time, jo.total_raw_elapsed,
        )
        for jo in (out_jobs[i] for i in range(n_done))
    ), n_done
