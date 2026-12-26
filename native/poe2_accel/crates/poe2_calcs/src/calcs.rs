//! Mirror of PoB2 Preview `src/Modules/Calcs.lua`.
//!
//! Top-level `FullCalcOutput` struct, `run_full_calc`, `run_full_calc_from_snapshot`,
//! and relative-error comparison helpers for differential verification.

use alloc::string::String;
use poe2_moddb::math_nostd::{f64_abs, f64_max};
use poe2_moddb::{BuildSnapshot, DamageType, KeywordFlag};

use crate::calc_defence::DefenceOutputs;
use crate::calc_offence::OffenceOutputs;
use crate::calc_perform::perform;
use crate::calc_setup::{CalcEnv, RawEnvOverrides, ReqCheck, SpiritState};
use crate::calc_triggers::MetaTriggerOutput;

/// Safety-guard bitflag: active skill is minion-offence (player calc outputs 0 DPS).
pub const ORACLE_MINION_OFFENCE: u32 = 1 << 0;
/// Safety-guard bitflag: build uses multi-group `FullDPS` (single-skill calc covers 1 group).
pub const ORACLE_MULTI_FULL_DPS: u32 = 1 << 1;

/// Complete from-scratch PoB2 calculation output.
#[derive(Copy, Clone, Debug, Default)]
pub struct FullCalcOutput {
    pub str_val: f64,
    pub dex_val: f64,
    pub int_val: f64,
    pub req: ReqCheck,
    pub life: f64,
    pub mana: f64,
    pub energy_shield: f64,
    pub ward: f64,
    pub spirit: f64,
    pub spirit_state: SpiritState,
    pub armour: f64,
    pub evasion: f64,
    pub evade_chance: f64,
    pub deflect_chance: f64,
    pub block_chance: f64,
    pub spell_block_chance: f64,
    /// Indexed by `DamageType`: 0=Phys(0), 1=Light, 2=Cold, 3=Fire, 4=Chaos.
    pub resist: [f64; 5],
    pub resist_total: [f64; 5],
    pub resist_overcap: [f64; 5],
    pub resist_max: [f64; 5],
    /// Indexed by `DamageType`: 0=Phys, 1=Light, 2=Cold, 3=Fire, 4=Chaos.
    pub max_hit: [f64; 5],
    pub total_ehp: f64,
    pub speed: f64,
    pub hit_speed: f64,
    pub crit_chance: f64,
    pub crit_multiplier: f64,
    pub accuracy: f64,
    pub hit_chance: f64,
    pub average_hit: f64,
    pub average_damage: f64,
    pub total_dps: f64,
    pub ignite_dps: f64,
    pub bleed_dps: f64,
    pub poison_dps: f64,
    pub total_dot_dps: f64,
    pub combined_dps: f64,
    pub effective_dps: f64,
    pub life_regen_recovery: f64,
    pub mana_regen_recovery: f64,
    pub es_regen_recovery: f64,
    pub mana_cost: f64,
    pub meta_trigger: Option<MetaTriggerOutput>,
    pub needs_oracle: bool,
    pub oracle_reasons: u32,
    pub defence: DefenceOutputs,
    pub offence: OffenceOutputs,
}

impl FullCalcOutput {
    #[inline(always)]
    pub fn fire_resist(&self) -> f64 {
        self.resist[DamageType::Fire as usize]
    }
    #[inline(always)]
    pub fn cold_resist(&self) -> f64 {
        self.resist[DamageType::Cold as usize]
    }
    #[inline(always)]
    pub fn lightning_resist(&self) -> f64 {
        self.resist[DamageType::Lightning as usize]
    }
    #[inline(always)]
    pub fn chaos_resist(&self) -> f64 {
        self.resist[DamageType::Chaos as usize]
    }
    #[inline(always)]
    pub fn phys_max_hit(&self) -> f64 {
        self.max_hit[DamageType::Physical as usize]
    }
    #[inline(always)]
    pub fn light_max_hit(&self) -> f64 {
        self.max_hit[DamageType::Lightning as usize]
    }
    #[inline(always)]
    pub fn cold_max_hit(&self) -> f64 {
        self.max_hit[DamageType::Cold as usize]
    }
    #[inline(always)]
    pub fn fire_max_hit(&self) -> f64 {
        self.max_hit[DamageType::Fire as usize]
    }
    #[inline(always)]
    pub fn chaos_max_hit(&self) -> f64 {
        self.max_hit[DamageType::Chaos as usize]
    }
}

/// Run the full from-scratch PoB2 calculation pipeline on a reusable `CalcEnv`.
pub fn run_full_calc(env: &mut CalcEnv) -> FullCalcOutput {
    let r = perform(env);
    let mut oracle_reasons = 0u32;
    if env.skill.flags.is_minion || (env.skill.kw_flags & KeywordFlag::Minion) != 0 {
        oracle_reasons |= ORACLE_MINION_OFFENCE;
    }
    if env.skill.flags.use_full_dps && env.skill.full_dps_groups > 1 {
        oracle_reasons |= ORACLE_MULTI_FULL_DPS;
    }
    FullCalcOutput {
        str_val: r.str_val,
        dex_val: r.dex_val,
        int_val: r.int_val,
        req: r.req,
        life: r.defence.pools.life,
        mana: r.defence.pools.mana,
        energy_shield: r.defence.pools.energy_shield,
        ward: r.defence.pools.ward,
        spirit: r.defence.pools.spirit,
        spirit_state: r.spirit,
        armour: r.defence.pools.armour,
        evasion: r.defence.pools.evasion,
        evade_chance: r.defence.evade_chance,
        deflect_chance: r.defence.deflect_chance,
        block_chance: r.defence.block_chance,
        spell_block_chance: r.defence.spell_block_chance,
        resist: r.defence.resist,
        resist_total: r.defence.resist_total,
        resist_overcap: r.defence.resist_overcap,
        resist_max: r.defence.resist_max,
        max_hit: r.defence.max_hit,
        total_ehp: r.defence.total_ehp,
        speed: r.offence.speed,
        hit_speed: r.offence.hit_speed,
        crit_chance: r.offence.crit_chance,
        crit_multiplier: r.offence.crit_multiplier,
        accuracy: r.offence.accuracy,
        hit_chance: r.offence.hit_chance,
        average_hit: r.offence.average_hit,
        average_damage: r.offence.average_damage,
        total_dps: r.offence.total_dps,
        ignite_dps: r.offence.ailments.ignite_dps,
        bleed_dps: r.offence.ailments.bleed_dps,
        poison_dps: r.offence.ailments.poison_dps,
        total_dot_dps: r.offence.ailments.total_dot_dps,
        combined_dps: r.offence.combined_dps,
        effective_dps: r.offence.combined_dps,
        life_regen_recovery: r.defence.life_regen_recovery,
        mana_regen_recovery: r.defence.mana_regen_recovery,
        es_regen_recovery: r.defence.es_regen_recovery,
        mana_cost: r.offence.mana_cost,
        meta_trigger: r.meta_trigger,
        needs_oracle: oracle_reasons != 0,
        oracle_reasons,
        defence: r.defence,
        offence: r.offence,
    }
}

/// Convenience entrypoint: construct a raw-input `CalcEnv` from `BuildSnapshot`
/// (NEVER reading derived `snap.baseline` outputs!) and execute `run_full_calc`.
pub fn run_full_calc_from_snapshot(
    snap: &BuildSnapshot,
    source_names: &[String],
    overrides: &RawEnvOverrides,
) -> FullCalcOutput {
    let mut env = CalcEnv::from_snapshot_raw(snap, source_names, overrides);
    let mut out = run_full_calc(&mut env);
    if snap.baseline.minion_combined_dps > 0.0 {
        out.oracle_reasons |= ORACLE_MINION_OFFENCE;
        out.needs_oracle = true;
    }
    out
}

/// Relative error helper: returns `|got - expected| / max(1.0, |expected|)`.
/// (Uses denominator `max(1.0, |expected|)` so zero-valued fields report absolute error cleanly.)
#[inline]
pub fn rel_err(got: f64, expected: f64) -> f64 {
    if !got.is_finite() || !expected.is_finite() {
        return if got == expected { 0.0 } else { f64::INFINITY };
    }
    f64_abs(got - expected) / f64_max(1.0, f64_abs(expected))
}
