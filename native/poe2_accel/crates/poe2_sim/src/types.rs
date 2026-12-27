//! Exact `#[repr(C)]` FFI structs matching `_sim_kernel.c` and `sim_native.py` byte-for-byte,
//! plus shared combat math helpers.

use crate::math::{ceil_f64, rint_ties_even_f64, sqrt_f64};

pub const MAX_SCRIPT_ACTIONS: usize = 16;
pub const MAX_ACTION_HITS: usize = 10;
pub const MAX_SCRIPT_GROUPS: usize = 16;
pub const MAX_PHASE_BREAKS: usize = 16;
pub const MAX_CLIP_PARTS: usize = 16;
pub const MAX_FRESH_BURNS: usize = 64;
pub(crate) const MAX_LANDING_INTERNAL: usize = 64;
pub(crate) const MAX_CLIP_RELOADS_INTERNAL: usize = 64;
pub(crate) const MAX_STAGGER_ITEMS_INTERNAL: usize = 256;

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct MitigationCurve {
    pub mode: i32,
    pub _pad: i32,
    pub max_hit: f64,
    pub pool: f64,
    pub armour: f64,
    pub armour_ratio: f64,
    pub max_pdr: f64,
    pub res_mult: f64,
    pub other_mult: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct ScriptMoveC {
    pub windup: f64,
    pub phys: f64,
    pub ele: f64,
    pub blood: f64,
    pub heavy: i32,
    pub sure: i32,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct ScriptActionC {
    pub busy: f64,
    pub cooldown: f64,
    pub group_id: i32,
    pub n_hits: i32,
    pub hits: [ScriptMoveC; MAX_ACTION_HITS],
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct ScriptBarrageC {
    pub count: i32,
    pub _pad: i32,
    pub windup: f64,
    pub spacing: f64,
    pub immune: f64,
    pub chance: f64,
    pub phys: f64,
    pub ele: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct BossScriptC {
    pub has_script: i32,
    pub n_opening: i32,
    pub n_later: i32,
    pub beam_index: i32,
    pub has_corridor: i32,
    pub has_chain: i32,
    pub downtime: f64,
    pub corridor_at: f64,
    pub chain_after: f64,
    pub away: f64,
    pub away_within: f64,
    pub corridor: ScriptBarrageC,
    pub chain: ScriptBarrageC,
    pub opening: [ScriptActionC; MAX_SCRIPT_ACTIONS],
    pub later: [ScriptActionC; MAX_SCRIPT_ACTIONS],
}

impl Default for BossScriptC {
    fn default() -> Self {
        Self {
            has_script: 0,
            n_opening: 0,
            n_later: 0,
            beam_index: -1,
            has_corridor: 0,
            has_chain: 0,
            downtime: 0.0,
            corridor_at: 0.0,
            chain_after: 0.0,
            away: 0.0,
            away_within: 0.0,
            corridor: ScriptBarrageC::default(),
            chain: ScriptBarrageC::default(),
            opening: [ScriptActionC::default(); MAX_SCRIPT_ACTIONS],
            later: [ScriptActionC::default(); MAX_SCRIPT_ACTIONS],
        }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct BossTrialParams {
    pub runs: i32,
    pub extra_portals: i32,
    pub stop_on_death: i32,
    pub n_phase_breaks: i32,
    pub phase_breaks: [f64; MAX_PHASE_BREAKS],
    pub scripted_post_phase_attack: i32,
    pub has_conv: i32,

    pub dt: f64,
    pub boss_hp: f64,
    pub boss_timeout_seconds: f64,
    pub damage_required: f64,
    pub eff_boss_hit_interval: f64,
    pub eff_boss_slam_interval: f64,
    pub boss_interval_mult: f64,
    pub enfeeble_boss_dmg_mult: f64,
    pub base_phys_hit: f64,
    pub base_ele_hit: f64,
    pub base_chaos_hit: f64,
    pub slam_phys: f64,
    pub slam_ele: f64,
    pub slam_chaos: f64,
    pub arena_dot_eff_ps: f64,
    pub arena_tick: f64,

    pub max_life: f64,
    pub max_es: f64,
    pub es_cap: f64,
    pub max_mana: f64,
    pub pool: f64,
    pub mom_frac: f64,
    pub chaos_es_mult: f64,

    pub init_life: f64,
    pub init_es: f64,
    pub init_mana: f64,
    pub init_life_flask_charges: f64,
    pub init_mana_flask_charges: f64,
    pub init_es_recharge_delay: f64,
    pub init_ghost_shrouds: i32,
    pub _pad0: i32,
    pub init_conv_cd: f64,
    pub init_ghost_shroud_timer: f64,
    pub init_ghost_regen_timer: f64,
    pub init_conv_uninterruptible: f64,
    pub init_ton_timer: f64,

    pub phys_taken: MitigationCurve,
    pub ele_taken: MitigationCurve,
    pub chaos_taken: MitigationCurve,

    pub calm_evade: f64,
    pub calm_deflect: f64,
    pub calm_taken: f64,
    pub hit_evade: f64,
    pub hit_deflect: f64,
    pub hit_taken: f64,

    pub block_p: f64,
    pub spell_block_p: f64,
    pub dmg_taken_on_block: f64,
    pub deflect_mult: f64,
    pub kite_avoid_p: f64,
    pub slam_dodge_p: f64,
    pub dodge_pause_s: f64,
    pub blink_cooldown: f64,
    pub stats_evasion: f64,

    pub rec_m: f64,
    pub es_delay_cfg: f64,
    pub es_recharge_ps: f64,
    pub life_recharge_ps: f64,
    pub mana_gain: f64,
    pub upkeep: f64,
    pub mana_needed: f64,
    pub raw_skill_cost: f64,
    pub mana_flask_at: f64,
    pub life_flask_at: f64,
    pub life_flask_total: f64,
    pub mana_flask_total: f64,
    pub life_flask_rate: f64,
    pub mana_flask_rate: f64,

    pub lf_capacity: f64,
    pub lf_cost: f64,
    pub lf_duration: f64,
    pub lf_gain: f64,
    pub lf_instant: f64,
    pub lf_regen: f64,
    pub lf_lasts: i32,

    pub mf_lasts: i32,
    pub mf_capacity: f64,
    pub mf_cost: f64,
    pub mf_duration: f64,
    pub mf_gain: f64,
    pub mf_instant: f64,
    pub mf_regen: f64,

    pub life_regen_tick: f64,
    pub es_regen_tick: f64,
    pub es_leech_tick: f64,
    pub life_gain_tick: f64,
    pub leech_tick: f64,
    pub life_remnant_gain: f64,
    pub life_spend_ps: f64,
    pub es_sacrifice_ps: f64,
    pub es_sacrifice_pct_on_cast: f64,
    pub es_sacrifice_more: f64,
    pub es_cost_drain_ps: f64,
    pub es_pause: f64,
    pub self_ignite_dps: f64,
    pub max_infernal_flame: f64,
    pub infernal_nuke: f64,

    pub conv_mana_cost: f64,
    pub conv_cast_rate: f64,
    pub conv_duration: f64,
    pub conv_cooldown: f64,

    pub base_uptime: f64,
    pub damage_tick: f64,
    pub ailment_tick: f64,
    pub flows: f64,
    pub cc_duration_s: f64,
    pub cc_rate_per_s: f64,

    pub stagger_delay_s: f64,
    pub stagger_echo_ratio: f64,
    pub stagger_is_dot: i32,

    pub can_overleech: i32,
    pub life_leech_overflow: i32,
    pub has_paid_overflow_fraction: i32,
    pub paid_overflow_fraction: f64,
    pub life_leech_full_factor: f64,

    pub chaos_immune: i32,
    pub normal_chaos_es: i32,
    pub eternal_life: i32,
    pub blood_magic: i32,
    pub has_infernal_flame: i32,
    pub no_life_flask_recovery: i32,
    pub has_ghost_dance: i32,
    pub has_time_of_need: i32,
    pub has_alchemist_boon: i32,
    pub has_blink: i32,
    pub is_passive_dmg: i32,
    pub pays_es: i32,

    pub has_uses: i32,
    pub use_ailments: i32,
    pub use_rate: f64,
    pub use_crit: f64,
    pub use_bonus: f64,
    pub use_lost: f64,
    pub use_chance: f64,
    pub use_ordinary: f64,
    pub use_rolls: f64,
    pub use_many: f64,
    pub use_limit: i32,
    pub use_steps: i32,
    pub use_each: i32,

    pub has_clips: i32,
    pub clip_size: f64,
    pub clip_rate: f64,
    pub clip_reload: f64,
    pub clip_steady: f64,
    pub clip_firing_share: f64,
    pub clip_n_parts: i32,
    pub _pad1: i32,
    pub clip_part_window: [f64; MAX_CLIP_PARTS],
    pub clip_part_percent: [f64; MAX_CLIP_PARTS],

    pub ghost_shroud_interval: f64,
    pub ghost_shroud_cap: i32,
    pub ghost_timer_runs_at_cap: i32,
    pub reset_ghost_shrouds: i32,
    pub _pad_gd: i32,

    pub clip_consume_factor: f64,
    pub clip_head_start: i32,
    pub _pad_clip: i32,

    pub es_loss_ps: f64,
    pub life_flask_instant_amt: f64,
    pub conv_early_end_resumes_cd: i32,
    pub _pad_v5: i32,
}

impl Default for BossTrialParams {
    fn default() -> Self {
        // Safety: all fields are integers or IEEE-754 floats where all-zeros is valid.
        unsafe { core::mem::zeroed() }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct BossTrialResult {
    pub kills: i32,
    pub first_attempt_kills: i32,
    pub survivals: i32,
    pub one_shot_deaths: i32,
    pub attrition_deaths: i32,
    pub completed_runs: i32,
    pub total_kill_ttk: f64,
    pub total_elapsed_all: f64,
    pub elapsed_combat: f64,
    pub total_realized_dps: f64,
    pub total_mana_uptime: f64,
    pub total_dmg_progress: f64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct MapPlanPackC {
    pub count: i32,
    pub magic: i32,
    pub gap: f64,
    pub has_next: i32,
    pub next_magic: i32,
    pub next_count: i32,
    pub _pad: i32,
    pub next_gap: f64,
    pub next_contact: f64,
}

/// Borrowed slice wrapper representing a compiled map plan for `suite.rs`.
#[derive(Clone, Copy, Debug)]
pub struct MapPlanC<'a> {
    pub packs: &'a [MapPlanPackC],
}

impl<'a> MapPlanC<'a> {
    #[inline]
    pub const fn empty() -> Self {
        Self { packs: &[] }
    }

    #[inline]
    pub const fn new(packs: &'a [MapPlanPackC]) -> Self {
        Self { packs }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct MapRunParams {
    pub eff_num_packs: i32,
    pub mobs_per_pack: i32,
    pub num_rares: i32,
    pub has_map_plan: i32,
    pub has_device: i32,
    pub init_portals_left: i32,
    pub init_ghost_shrouds: i32,
    pub has_conv: i32,

    pub mob_hp: f64,
    pub rare_hp: f64,
    pub pack_hit: f64,
    pub rare_burst_hit: f64,
    pub boss_timeout_seconds: f64,
    pub eff_pack_dist: f64,
    pub move_mps: f64,
    pub travel_scale: f64,
    pub coverage: f64,

    pub sc_mspd: f64,
    pub sc_mdmg: f64,
    pub sc_rare_hp: f64,
    pub sc_rec: f64,
    pub sc_shock_p: f64,
    pub sc_ambush_p: f64,
    pub sc_ground_p: f64,

    pub max_life: f64,
    pub max_es: f64,
    pub es_cap: f64,
    pub max_mana: f64,
    pub mom_frac: f64,
    pub chaos_es_mult: f64,
    pub stats_evasion: f64,
    pub stats_armour: f64,
    pub stats_speed: f64,
    pub stats_hits_per_use: f64,
    pub stats_mana_cost: f64,
    pub stats_clip_bonus: f64,
    pub stats_ailment_seconds: f64,
    pub stats_es_sacrifice_pct_on_cast: f64,
    pub stats_es_sacrifice_more: f64,
    pub stats_life_leech_rate: f64,
    pub stats_life_on_hit_rate: f64,
    pub stats_mana_leech_rate: f64,

    pub phys_damage: MitigationCurve,
    pub ele_damage: MitigationCurve,
    pub chaos_damage: MitigationCurve,

    pub calm_evade: f64,
    pub calm_deflect: f64,
    pub calm_taken: f64,
    pub hit_evade: f64,
    pub hit_deflect: f64,
    pub hit_taken: f64,

    pub block_p: f64,
    pub spell_block_p: f64,
    pub dmg_taken_on_block: f64,
    pub deflect_mult: f64,

    pub pressure_mult: f64,
    pub crit_chance: f64,
    pub crit_mult: f64,
    pub break_armour: f64,
    pub ele_amp: f64,
    pub ele_extra: f64,
    pub phys_extra: f64,
    pub chaos_extra: f64,
    pub ele_res_mult: f64,
    pub chaos_res_mult: f64,

    pub eff_dps: f64,
    pub pack_curse_factor: f64,
    pub pack_base_dps: f64,
    pub pack_min_clear_s: f64,
    pub first_hit_s: f64,
    pub neutralize_rate: f64,
    pub cc_pack_frac: f64,
    pub eff_range_buf: f64,
    pub single_mob_raw: f64,
    pub use_setup_s: f64,
    pub pack_use_s: f64,
    pub pack_use_hit: f64,
    pub pack_runs: i32,
    pub pack_crit_rolls: i32,
    pub pack_crit_chance: f64,
    pub pack_crit_bonus: f64,
    pub has_pack_fresh: i32,
    pub n_pack_fresh_burns: i32,
    pub pack_fresh_hit_share: f64,
    pub pack_fresh_hit: f64,
    pub pack_fresh_burns: [f64; MAX_FRESH_BURNS],

    pub has_pack_burn: i32,
    pub _pad0: i32,
    pub pack_burn_mean: f64,
    pub pack_burn_channel: f64,

    pub mana_drain_ps_map: f64,
    pub pack_upfront: f64,
    pub pack_life_drain: f64,
    pub pack_sacrifice: f64,
    pub pack_es_drain: f64,
    pub pack_pays_es: i32,
    pub uses_mana: i32,

    pub mana_regen: f64,
    pub mana_kill: f64,
    pub pack_mana_income: f64,
    pub passive_life_regen: f64,
    pub life_kill: f64,
    pub es_regen: f64,
    pub es_leech: f64,
    pub es_kill: f64,
    pub es_delay_cfg: f64,
    pub es_recharge_map_ps: f64,
    pub life_recharge_map_ps: f64,
    pub remnants_ps: f64,

    pub pack_leech_runs: i32,
    pub rare_leech_runs: i32,
    pub pack_leech_hit: f64,
    pub pack_leech_rate_life: f64,
    pub pack_leech_left_life: f64,
    pub pack_leech_rate_es: f64,
    pub pack_leech_left_es: f64,
    pub pack_leech_rate_mana: f64,
    pub pack_leech_left_mana: f64,

    pub rare_leech_rate_life: f64,
    pub rare_leech_left_life: f64,
    pub rare_leech_rate_es: f64,
    pub rare_leech_left_es: f64,
    pub rare_leech_rate_mana: f64,
    pub rare_leech_left_mana: f64,

    pub flask_mult: f64,
    pub flask_gain_default: f64,
    pub mana_charge_loss: i32,
    pub life_charge_loss: i32,

    pub lf_capacity: f64,
    pub lf_cost: f64,
    pub lf_duration: f64,
    pub lf_gain: f64,
    pub lf_instant: f64,
    pub lf_regen: f64,
    pub lf_lasts: i32,
    pub life_flask_total: f64,

    pub mf_capacity: f64,
    pub mf_cost: f64,
    pub mf_duration: f64,
    pub mf_gain: f64,
    pub mf_instant: f64,
    pub mf_regen: f64,
    pub mf_lasts: i32,
    pub mana_flask_total: f64,

    pub rare_dps: f64,
    pub rare_drain: f64,
    pub rare_income: f64,
    pub rare_range_buffer: f64,
    pub rare_first_hit: f64,
    pub cc_rare_frac: f64,
    pub rare_dodge: f64,
    pub rare_pause: f64,
    pub rare_inc_dmg_mult: f64,
    pub rare_upfront: f64,
    pub rare_life_drain: f64,
    pub rare_es_drain: f64,
    pub rare_pays_es: i32,
    pub rare_crit_rolls: i32,
    pub rare_clip_bonus: f64,
    pub rare_use_s: f64,
    pub rare_ailment_seconds: f64,
    pub rare_crit_chance: f64,
    pub rare_crit_bonus: f64,
    pub has_rare_fresh: i32,
    pub n_rare_fresh_burns: i32,
    pub rare_fresh_hit_share: f64,
    pub rare_fresh_burns: [f64; MAX_FRESH_BURNS],

    pub has_rare_burn: i32,
    pub _pad1: i32,
    pub rare_burn_mean: f64,
    pub rare_burn_channel: f64,

    pub rare_life_income: f64,
    pub rare_es_leech: f64,
    pub rare_mana_regen: f64,
    pub rare_life_leech_rate: f64,
    pub rare_life_on_kill: f64,
    pub rare_es_on_kill: f64,
    pub rare_mana_on_kill: f64,

    pub pack_ll_overflow: i32,
    pub pack_has_paid_ov: i32,
    pub pack_paid_ov: f64,
    pub pack_ll_full_factor: f64,

    pub rare_ll_overflow: i32,
    pub rare_has_paid_ov: i32,
    pub rare_paid_ov: f64,
    pub rare_ll_full_factor: f64,

    pub conv_mana_cost: f64,
    pub conv_cast_rate: f64,
    pub conv_duration: f64,
    pub conv_cooldown: f64,

    pub has_stagger: i32,
    pub stagger_is_dot: i32,
    pub prevented_ratio: f64,
    pub stagger_seconds: f64,

    pub life_only: i32,
    pub chaos_immune: i32,
    pub normal_chaos_es: i32,
    pub eternal_life: i32,
    pub no_life_flask_recovery: i32,
    pub has_ghost_dance: i32,
    pub has_time_of_need: i32,
    pub ghost_shroud_cap: i32,
    pub ghost_shroud_interval: f64,
    pub ghost_timer_runs_at_cap: i32,
    pub _pad_gd: i32,

    pub stats_clip_window: f64,
    pub stats_clip_cycle_s: f64,
    pub rare_clip_window: f64,
    pub rare_clip_cycle_s: f64,

    pub rare_sacrifice: f64,
    pub rare_es_sac_thresh: f64,
    pub rare_es_sac_div: f64,
    pub conv_early_end_resumes_cd: i32,
    pub flask_carry_fractions: i32,
}

impl Default for MapRunParams {
    fn default() -> Self {
        unsafe { core::mem::zeroed() }
    }
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct MapRunResult {
    pub life: f64,
    pub es: f64,
    pub mana: f64,
    pub life_flask_charges: f64,
    pub mana_flask_charges: f64,
    pub es_recharge_delay: f64,
    pub ghost_shrouds: i32,
    pub map_portals_left: i32,
    pub ghost_shroud_timer: f64,
    pub ghost_regen_timer: f64,
    pub conv_cd_map: f64,
    pub conv_active: f64,
    pub ton_timer_map: f64,

    pub travel_t: f64,
    pub pack_t: f64,
    pub portal_penalty_t: f64,
    pub dead: i32,
    pub had_death: i32,
    pub mana_starved_contacts: i32,
    pub first_failure_code: i32,
}

// Compile-time layout assertions matching CPython ctypes on 64-bit platforms.
const _: () = assert!(core::mem::size_of::<crate::mt19937::MTState>() == 2500);
const _: () = assert!(core::mem::size_of::<MitigationCurve>() == 64);
const _: () = assert!(core::mem::size_of::<ScriptMoveC>() == 40);
const _: () = assert!(core::mem::size_of::<ScriptActionC>() == 424);
const _: () = assert!(core::mem::size_of::<ScriptBarrageC>() == 56);
const _: () = assert!(core::mem::size_of::<BossScriptC>() == 13744);
const _: () = assert!(core::mem::size_of::<BossTrialParams>() == 1712);
const _: () = assert!(core::mem::size_of::<BossTrialResult>() == 72);
const _: () = assert!(core::mem::size_of::<MapPlanPackC>() == 48);
const _: () = assert!(core::mem::size_of::<MapRunParams>() == 2712);
const _: () = assert!(core::mem::size_of::<MapRunResult>() == 136);

// =========================================================================
// Shared combat helpers (bit-exact match to `_sim_kernel.c`, no FMA)
// =========================================================================

#[inline]
pub fn mitigate_hit(c: &MitigationCurve, raw: f64) -> f64 {
    if raw <= 0.0 {
        return 0.0;
    }
    if c.mode == 0 {
        return c.pool * 2.0;
    }
    if c.mode == 1 {
        return (raw / c.max_hit) * c.pool;
    }
    let pdr = c.armour / (c.armour + c.armour_ratio * raw * c.res_mult);
    let eff = if pdr < c.max_pdr { pdr } else { c.max_pdr };
    raw * (1.0 - eff) * c.other_mult
}

#[allow(clippy::too_many_arguments)]
#[inline]
pub(crate) fn apply_hit_damage(
    dmg_val: f64,
    cur_es: &mut f64,
    cur_mana: &mut f64,
    cur_life: &mut f64,
    mom_frac: f64,
    is_chaos: bool,
    chaos_immune: bool,
    eternal_life: bool,
    chaos_not_double_es_damage: bool,
    chaos_es_mult: f64,
) -> f64 {
    if dmg_val <= 0.0 || (is_chaos && chaos_immune) {
        return 0.0;
    }
    let mut rem = if *cur_es > 0.0 {
        if is_chaos && !chaos_not_double_es_damage {
            let scaled = dmg_val * chaos_es_mult;
            let es_loss = if *cur_es < scaled { *cur_es } else { scaled };
            *cur_es -= es_loss;
            let r = dmg_val - es_loss / chaos_es_mult;
            if r < 0.0 { 0.0 } else { r }
        } else {
            let es_loss = if *cur_es < dmg_val { *cur_es } else { dmg_val };
            *cur_es -= es_loss;
            let r = dmg_val - es_loss;
            if r < 0.0 { 0.0 } else { r }
        }
    } else {
        dmg_val
    };
    if rem <= 0.0 {
        return 0.0;
    }
    if mom_frac > 0.0 && *cur_mana > 0.0 {
        let want = rem * mom_frac;
        let mana_abs = if *cur_mana < want { *cur_mana } else { want };
        *cur_mana -= mana_abs;
        rem -= mana_abs;
    }
    if rem > 0.0 && !(eternal_life && *cur_es > 0.0) {
        *cur_life -= rem;
        return rem;
    }
    0.0
}

#[allow(clippy::too_many_arguments)]
#[inline]
pub(crate) fn recover_life(
    life: f64,
    maximum: f64,
    net_gain: f64,
    leech: f64,
    life_leech_overflow: bool,
    has_paid_overflow_fraction: bool,
    paid_overflow_fraction: f64,
    life_leech_full_factor: f64,
) -> f64 {
    let target = life + net_gain;
    if target <= maximum {
        return target;
    }
    let base = if maximum > life { maximum } else { life };
    let ordinary = if base < target { base } else { target };
    if leech <= 0.0 || !life_leech_overflow {
        return ordinary;
    }
    let cap = 1.5 * maximum;
    if has_paid_overflow_fraction {
        let a = leech * paid_overflow_fraction;
        let b = target - ordinary;
        let extra = if a < b { a } else { b };
        let res = ordinary + extra;
        return if cap < res { cap } else { res };
    }
    let b = target - ordinary;
    let extra = if leech < b { leech } else { b };
    let res = ordinary + extra * life_leech_full_factor;
    if cap < res { cap } else { res }
}

#[inline]
pub(crate) fn fresh_boss(seconds: f64) -> f64 {
    if seconds >= 4.25 {
        return 1.0;
    }
    0.14 + (1.0 - 0.14) * seconds / 4.25
}

#[inline]
pub(crate) fn corrupted_blood(
    life: &mut f64,
    max_life: f64,
    lost: f64,
    debuff: &mut f64,
    inflicted: f64,
) {
    let pos_lost = if lost > 0.0 { lost } else { 0.0 };
    let extra = if *debuff < pos_lost { *debuff } else { pos_lost };
    *life -= extra;
    let next_d = *debuff - extra + inflicted;
    let cap = max_life / 2.0;
    *debuff = if next_d < cap { next_d } else { cap };
}

#[inline]
pub(crate) fn flask_fraction(instant: f64, duration: f64, seconds: f64) -> f64 {
    let s = if seconds > 0.0 { seconds } else { 0.0 };
    let mut ratio = s / duration;
    if ratio > 1.0 {
        ratio = 1.0;
    }
    instant + (1.0 - instant) * ratio
}

#[inline]
pub(crate) fn cold_clip(
    seconds: f64,
    gap: f64,
    bonus: f64,
    window: f64,
    clip_cycle_s: f64,
) -> f64 {
    if bonus <= 0.0 || seconds <= 0.0 || gap <= 0.0 {
        return seconds;
    }
    let full = seconds * (1.0 + bonus);
    let b = gap - full;
    let t_share = (sqrt_f64(b * b + 4.0 * (1.0 + bonus) * full * gap) - b) / (2.0 * (1.0 + bonus));
    if window <= 0.0 {
        return t_share;
    }
    let t_cold = if clip_cycle_s > 0.0 {
        if full <= clip_cycle_s {
            full
        } else {
            clip_cycle_s + (full - clip_cycle_s) / (1.0 + bonus)
        }
    } else {
        full
    };
    if t_cold <= t_share {
        return t_share;
    }
    let carry = 1.0 - gap / window;
    if carry <= 0.0 {
        return t_cold;
    }
    carry * t_share + (1.0 - carry) * t_cold
}

#[inline]
pub(crate) fn burn_fresh_target(seconds: f64, burn_mean: f64, burn_channel: f64) -> f64 {
    const BURN_TICK: f64 = 0.075;
    let s = if seconds > 0.0 { seconds } else { 0.0 };
    let work = s * burn_mean / BURN_TICK;
    let full = rint_ties_even_f64(burn_channel / BURN_TICK);
    let ignites = ceil_f64((sqrt_f64(1.0 + 8.0 * work) - 1.0) / 2.0 - 1e-9);
    if ignites <= full {
        let v = ignites * BURN_TICK;
        return if seconds > v { seconds } else { v };
    }
    let v = burn_channel + (work - full * (full + 1.0) / 2.0) * BURN_TICK / burn_mean;
    if seconds > v { seconds } else { v }
}
