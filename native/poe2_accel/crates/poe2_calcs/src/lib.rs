//! Stage 3 (`poe2_calcs`): full from-scratch native Rust PoB2 calculation pipeline.
//!
//! 1:1 module mirror of PoB2 Preview `src/Modules/`:
//! - `calc_tools` (`CalcTools.lua`)
//! - `calc_active_skill` (`CalcActiveSkill.lua`)
//! - `calc_triggers` (`CalcTriggers.lua`)
//! - `calc_setup` (`CalcSetup.lua`)
//! - `calc_perform` (`CalcPerform.lua`)
//! - `calc_defence` (`CalcDefence.lua`)
//! - `calc_offence` (`CalcOffence.lua`)
//! - `calcs` (`Calcs.lua`)
//!
//! Pure `#![no_std]` + `extern crate alloc`, zero external crates, 100% WASM-clean.

#![no_std]

extern crate alloc;

#[cfg(test)]
extern crate std;

pub mod calc_active_skill;
pub mod calc_defence;
pub mod calc_offence;
pub mod calc_perform;
pub mod calc_setup;
pub mod calc_tools;
pub mod calc_triggers;
pub mod calcs;

pub use calc_active_skill::{
    apply_conversion_and_gain_matrix, build_conversion_table, resolve_base_damage,
    ActiveSkillConfig, MinionConfig, SkillFlags,
};
pub use calc_defence::{
    armour_reduction_f, compute_defence, compute_pools_and_defences, deflect_chance,
    monster_hit_chance, DefenceOutputs, PoolOutputs,
};
pub use calc_offence::{
    compute_minion_offence, compute_offence, player_hit_chance, AilmentOutputs,
    FullDpsAccumulator, OffenceOutputs,
};
pub use calc_perform::{perform, PerformResult};
pub use calc_setup::{
    CalcEnv, DamageCategory, ExtraFullDpsGroup, ExtraStats, RawEnvInputs, RawEnvOverrides,
    ReqCheck, SlotDefence, SlotDefenceMod, SpiritState,
};
pub use calc_triggers::{
    calc_cooldown_alignment_impact, calc_meta_gem_trigger, calc_skill_cooldown,
    calc_socketed_skill_energy, calc_trigger_rate, round_energy, CooldownResult, CooldownStatIds,
    MetaTriggerInput, MetaTriggerKind, MetaTriggerOutput, TriggerInput, TriggerOutput,
    SERVER_TICK_RATE, SERVER_TICK_TIME,
};
pub use calcs::{
    rel_err, run_full_calc, run_full_calc_from_snapshot, FullCalcOutput, ORACLE_MINION_OFFENCE,
    ORACLE_MULTI_FULL_DPS,
};
