//! Bit-exact `#![no_std]` + `extern crate alloc` combat simulation crate mirroring
//! `_sim_kernel.c` (Kernel A, B, C), CPython 3.12 MT19937, Philox4x32-10, full-suite
//! single-item runners, and runtime-dispatched x86_64 SIMD batch kernels.

#![no_std]
extern crate alloc;

pub mod boss;
pub mod kernel_a;
pub mod map_run;
mod math;
pub mod mt19937;
pub mod philox;
pub mod simd_batch;
pub mod suite;
pub mod types;

pub use boss::boss_trial_loop;
pub use kernel_a::{comb_f64, comb_u64, hit_and_burn, uses_to_kill, whole_uses};
pub use map_run::map_run_packs_and_rares;
pub use mt19937::{MTState, MT_N};
pub use philox::{
    fill_philox_f32, fill_philox_f64, philox4x32_10, u32_pair_to_uniform_f64, u32_to_uniform_f32,
    Philox4x32State,
};
pub use simd_batch::{
    batch_mitigation_eval_dispatch, batch_mitigation_eval_scalar, batch_philox_f32_dispatch,
    detect_cpu_features, CPU_AVX2, CPU_AVX512BW, CPU_AVX512DQ, CPU_AVX512F, CPU_AVX512VL, CPU_FMA,
    CPU_SSE41,
};
pub use suite::{
    aggregate_boss_results, aggregate_map_results, derive_use_seed, sim_boss_suite_item,
    sim_boss_suite_item_with_script, sim_boss_suite_item_with_states, sim_map_suite_item,
    sim_map_suite_item_with_script, MapSuiteAggregate, MapSuiteItemResult,
};
pub use types::{
    mitigate_hit, BossScriptC, BossTrialParams, BossTrialResult, MapPlanC, MapPlanPackC,
    MapRunParams, MapRunResult, MitigationCurve, ScriptActionC, ScriptBarrageC, ScriptMoveC,
    MAX_ACTION_HITS, MAX_CLIP_PARTS, MAX_FRESH_BURNS, MAX_PHASE_BREAKS, MAX_SCRIPT_ACTIONS,
    MAX_SCRIPT_GROUPS,
};
