#![no_std]

extern crate alloc;

pub mod arch6_dag;
pub mod calc_defence;
pub mod calc_offence;
pub mod delta_eval;
pub mod math_nostd;
pub mod mod_db;
pub mod snapshot;

pub use arch6_dag::{
    detect_simd_tier, CompiledBuildDag, DagNode, DagOp, DagParams, SimdTier,
    DAG_OUT_COUNT, DAG_PARAM_COUNT,
};
pub use calc_defence::{
    armour_reduction_f, deflect_chance, monster_hit_chance, player_hit_chance, recompute_defence,
    DefenceResult,
};
pub use calc_offence::{
    apply_conversion_and_gain, calc_hit_damage_range, recompute_offence, OffenceResult,
};
pub use delta_eval::{eval_delta, eval_deltas_batch};
pub use mod_db::{
    match_keyword_flags, ActorKind, EvalContext, KeywordFlag, Mod, ModDB, ModFlag, ModTag,
    ModType, QueryView, StatBucket, WellKnownStats, STAT_UNSET,
};
pub use snapshot::{
    BaselineOutputs, BuildSnapshot, CandidateDelta, ConversionMatrix, DamageType, DeltaEvalResult,
    DeltaScratch, EvalStatus, GuardFlags, SkillMeta,
};

#[cfg(test)]
extern crate std;
