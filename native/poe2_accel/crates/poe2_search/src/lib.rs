//! Pure-Rust `#![no_std]` + `extern crate alloc` native batch search engine combining
//! `poe2_graph`, `poe2_sim`, `poe2_moddb`, and `poe2_calcs`.
//!
//! Upgrades implemented:
//! 1. Real `poe2_sim` combat simulation fitness inside the Rust inner loop (`combat_fitness`).
//! 2. Compact coupled multi-layer beam (`K = 4..8` CPU / `K = 64..256` GPU) (`coupled_beam`).
//! 3. Non-linear passive tree & keystone solver (`tree_search`).
//! 4. Speed-bounded dynamic rare affix & rune co-optimization (`affix_search`).
//! 5. Beam-width-8 combinatorial 5-link search (`link_beam`).
//! 5b. Pre-filtered legal unique-pair sweep (`unique_pairs`).

#![no_std]
extern crate alloc;

#[cfg(test)]
extern crate std;

use alloc::vec::Vec;
use poe2_moddb::math_nostd::f64_ln;
use poe2_moddb::{eval_delta, BuildSnapshot, CandidateDelta, DeltaScratch, ModTag};

pub mod affix_search;
pub mod combat_fitness;
pub mod coupled_beam;
pub mod link_beam;
pub mod tree_search;
pub mod types;
pub mod unique_pairs;
pub mod verified_rules;

pub use affix_search::{
    co_optimize_affixes_with_tree, search_affixes_and_runes, AffixSearchResult, AffixSelection,
};
pub use combat_fitness::{
    compute_real_combat_fitness, default_boss_params, default_map_params,
    eval_stats_to_boss_params, eval_stats_to_map_params, run_real_combat_sim,
    run_real_combat_sim_with_rules, CpuSimScoreProvider, GpuBatchScoreProvider,
};
pub use coupled_beam::{
    run_coupled_beam, run_coupled_beam_with_provider, CoupledSearchSpace,
};
pub use link_beam::{search_support_links, LinkBeamResult, LinkSelection};
pub use tree_search::{solve_tree_nonlinear, TreeSearchResult, TreeSwapCandidate};
pub use types::{
    CandidateEdit, Edit, EditKind, EvalStats, Playstyle, SearchConfig, SearchReport, SearchState,
    SimMetrics,
};
pub use unique_pairs::{sweep_unique_pairs, UniqueCombo, UniquePairResult};
pub use verified_rules::{
    apply_verified_rules, spark_boss_hit_multiplier, VerifiedRulesConfig, VerifiedSkillMeta,
    ARCHETYPE_DOEDRE_TOADS, ARCHETYPE_ETHEREAL_KNIVES, ARCHETYPE_GENERIC,
    ARCHETYPE_GREENTUSK_SPENDER, ARCHETYPE_OTHER_ATTACK, ARCHETYPE_SPARK,
    DEFAULT_DOEDRE_TOADS_RATE, DEFAULT_DOOM_BLAST_RATE, DEFAULT_EK_DECAY_VOLLEY_SHARE,
    DEFAULT_GREENTUSK_REFILL_PAUSE_S, PREREQ_DOEDRE_UNDOING, PREREQ_ENERGY_SECOND_DRIVER,
    PREREQ_GREENTUSK_PARRY_SOURCE, PREREQ_GREENTUSK_SINGLE_CHARGE, PREREQ_HERALD_OF_CHAYULA,
    PREREQ_IMMINENT_DOOM, PREREQ_NO_OTHER_CURSES, PREREQ_PERIODIC_DOT_MAIN, PREREQ_SPARK_INELIGIBLE,
    PREREQ_SPELL_CASCADE, RULE_DOEDRE_TOADS, RULE_ENERGY_SECOND_DRIVER,
    RULE_ENERGY_TRIGGERED_SPELL, RULE_GREENTUSK_PAIR_REFILL, RULE_HERALD_CHAYULA_DECAY_EK,
    RULE_SPARK_REPEAT_HITS, SPARK_PINNACLE_ARENA_RADIUS_M,
};

/// Merge multiple `CandidateDelta` overlays cleanly without duplicating
/// `skip_base_indices` / `skip_source_ids` and shifting all tag/var/ramp offsets.
pub fn merge_deltas(deltas: &[&CandidateDelta]) -> CandidateDelta {
    let mut mod_cap = 0usize;
    let mut tag_cap = 0usize;
    let mut var_cap = 0usize;
    let mut ramp_cap = 0usize;
    let mut skip_idx_cap = 0usize;
    let mut skip_src_cap = 0usize;
    for d in deltas {
        mod_cap += d.add_mods.len();
        tag_cap += d.add_tags.len();
        var_cap += d.add_var_lists.len();
        ramp_cap += d.add_ramps.len();
        skip_idx_cap += d.skip_base_indices.len();
        skip_src_cap += d.skip_source_ids.len();
    }

    let mut out = CandidateDelta {
        add_mods: Vec::with_capacity(mod_cap),
        add_tags: Vec::with_capacity(tag_cap),
        add_var_lists: Vec::with_capacity(var_cap),
        add_ramps: Vec::with_capacity(ramp_cap),
        skip_base_indices: Vec::with_capacity(skip_idx_cap),
        skip_source_ids: Vec::with_capacity(skip_src_cap),
        touches_keystone: false,
        touches_jewel_socket: false,
        touches_weapon: false,
        touches_skill_grant: false,
        has_unsupported_parse: false,
    };

    for d in deltas {
        let tag_off_shift = out.add_tags.len() as u32;
        let var_off_shift = out.add_var_lists.len() as u32;
        let ramp_off_shift = out.add_ramps.len() as u32;

        for m in &d.add_mods {
            let mut shifted = *m;
            if shifted.tag_len > 0 {
                shifted.tag_off = shifted.tag_off.saturating_add(tag_off_shift);
            }
            out.add_mods.push(shifted);
        }

        for t in &d.add_tags {
            let shifted_tag = match t {
                ModTag::ConditionAny { start, len, neg } => ModTag::ConditionAny {
                    start: start.saturating_add(var_off_shift),
                    len: *len,
                    neg: *neg,
                },
                ModTag::DistanceRamp { start, len } => ModTag::DistanceRamp {
                    start: start.saturating_add(ramp_off_shift),
                    len: *len,
                },
                other => other.clone(),
            };
            out.add_tags.push(shifted_tag);
        }

        out.add_var_lists.extend_from_slice(&d.add_var_lists);
        out.add_ramps.extend_from_slice(&d.add_ramps);
        out.skip_base_indices.extend_from_slice(&d.skip_base_indices);
        out.skip_source_ids.extend_from_slice(&d.skip_source_ids);

        out.touches_keystone |= d.touches_keystone;
        out.touches_jewel_socket |= d.touches_jewel_socket;
        out.touches_weapon |= d.touches_weapon;
        out.touches_skill_grant |= d.touches_skill_grant;
        out.has_unsupported_parse |= d.has_unsupported_parse;
    }

    if out.skip_base_indices.len() > 1 {
        out.skip_base_indices.sort_unstable();
        out.skip_base_indices.dedup();
    }
    if out.skip_source_ids.len() > 1 {
        out.skip_source_ids.sort_unstable();
        out.skip_source_ids.dedup();
    }

    out
}

/// Evaluate a `CandidateDelta` against a `BuildSnapshot` via `poe2_moddb::eval_delta`.
#[inline]
pub fn eval_stats_from_snapshot(
    snap: &BuildSnapshot,
    delta: &CandidateDelta,
    scratch: &mut DeltaScratch,
) -> EvalStats {
    let res = eval_delta(snap, delta, scratch);
    EvalStats::from_delta_result(
        &snap.baseline,
        snap.skill_meta.use_full_dps,
        &res,
        snap.skill_meta.enemy_accuracy,
    )
}

/// Pure `#![no_std]` base-10 logarithm reusing `poe2_moddb::math_nostd::f64_ln`.
#[inline]
pub(crate) fn f64_log10(x: f64) -> f64 {
    f64_ln(x) * core::f64::consts::LOG10_E
}

/// Pure `#![no_std]` `exp(x)` for simulated annealing acceptance probabilities.
#[inline]
pub(crate) fn f64_exp(x: f64) -> f64 {
    if !x.is_finite() {
        return if x.is_nan() {
            f64::NAN
        } else if x > 0.0 {
            f64::INFINITY
        } else {
            0.0
        };
    }
    if x <= -708.0 {
        return 0.0;
    }
    if x >= 709.0 {
        return f64::INFINITY;
    }
    const INV_LN2: f64 = core::f64::consts::LOG2_E;
    const LN2_HI: f64 = 6.931_471_803_691_238e-1;
    const LN2_LO: f64 = 1.908_214_929_270_587_7e-10;

    let kf = (x * INV_LN2 + if x >= 0.0 { 0.5 } else { -0.5 }) as i32;
    let kd = kf as f64;
    let r = (x - kd * LN2_HI) - kd * LN2_LO;

    // Degree-10 Horner polynomial on |r| <= ln(2)/2 ~= 0.3466 (error < 1e-11).
    let p = 1.0
        + r * (1.0
            + r * (1.0 / 2.0
                + r * (1.0 / 6.0
                    + r * (1.0 / 24.0
                        + r * (1.0 / 120.0
                            + r * (1.0 / 720.0
                                + r * (1.0 / 5040.0
                                    + r * (1.0 / 40_320.0
                                        + r * (1.0 / 362_880.0 + r * (1.0 / 3_628_800.0))))))))));
    let scale_bits = ((kf + 1023) as u64) << 52;
    p * f64::from_bits(scale_bits)
}

/// Deterministic zero-dependency `SplitMix64` PRNG for search / annealing.
#[derive(Clone, Copy, Debug)]
pub(crate) struct SplitMix64 {
    state: u64,
}

impl SplitMix64 {
    #[inline]
    pub(crate) const fn new(seed: u64) -> Self {
        Self { state: seed }
    }

    #[inline]
    pub(crate) fn next_u64(&mut self) -> u64 {
        self.state = self.state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    #[inline]
    pub(crate) fn next_f64(&mut self) -> f64 {
        ((self.next_u64() >> 11) as f64) * (1.0 / 9_007_199_254_740_992.0)
    }

    #[inline]
    pub(crate) fn next_usize(&mut self, bound: usize) -> usize {
        if bound <= 1 {
            0
        } else {
            (self.next_u64() % (bound as u64)) as usize
        }
    }
}

const FNV_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
const FNV_PRIME: u64 = 0x0000_0100_0000_01b3;

#[inline]
pub(crate) fn fnv1a_byte(h: u64, b: u8) -> u64 {
    (h ^ (b as u64)).wrapping_mul(FNV_PRIME)
}

#[inline]
pub(crate) fn fnv1a_u16(mut h: u64, v: u16) -> u64 {
    for b in v.to_le_bytes() {
        h = fnv1a_byte(h, b);
    }
    h
}

#[inline]
pub(crate) fn fnv1a_u32(mut h: u64, v: u32) -> u64 {
    for b in v.to_le_bytes() {
        h = fnv1a_byte(h, b);
    }
    h
}

/// Canonical FNV-1a 64-bit hash over sorted layer slices with domain separators.
pub(crate) fn hash_state_slices(
    nodes_sorted: &[u32],
    supports_sorted: &[u16],
    affixes_sorted: &[u16],
    keystones_sorted: &[u16],
    uniques_sorted: &[u16],
) -> u64 {
    let mut h = FNV_OFFSET;
    h = fnv1a_byte(h, 0x01);
    for &n in nodes_sorted {
        h = fnv1a_u32(h, n);
    }
    h = fnv1a_byte(h, 0x02);
    for &s in supports_sorted {
        h = fnv1a_u16(h, s);
    }
    h = fnv1a_byte(h, 0x03);
    for &a in affixes_sorted {
        h = fnv1a_u16(h, a);
    }
    h = fnv1a_byte(h, 0x04);
    for &k in keystones_sorted {
        h = fnv1a_u16(h, k);
    }
    h = fnv1a_byte(h, 0x05);
    for &u in uniques_sorted {
        h = fnv1a_u16(h, u);
    }
    h
}

#[inline]
pub(crate) fn hash_u32_sorted(vals: &[u32]) -> u64 {
    let mut h = FNV_OFFSET;
    for &v in vals {
        h = fnv1a_u32(h, v);
    }
    h
}

#[inline]
pub(crate) fn hash_usize_sorted(vals: &[usize]) -> u64 {
    let mut h = FNV_OFFSET;
    for &v in vals {
        h = fnv1a_u32(h, v as u32);
    }
    h
}
