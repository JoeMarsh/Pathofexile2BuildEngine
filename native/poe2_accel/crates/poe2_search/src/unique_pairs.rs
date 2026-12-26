//! Upgrade #5b: Offline pre-filtered legal unique-pair sweep helper.
//!
//! Evaluates all legal single `UniqueItem` edits and distinct-slot pairs `(u1, u2)`
//! (up to `cfg.max_unique_pairs`) through `poe2_moddb` and real `poe2_sim` fitness,
//! discovering synergistic 2-unique combinations while strictly enforcing `slot_group`
//! equipment-slot exclusivity.

use alloc::vec::Vec;
use core::cmp::Ordering;
use poe2_moddb::{BuildSnapshot, CandidateDelta, DeltaScratch};
use poe2_sim::{BossTrialParams, MapPlanPackC, MapRunParams};

use crate::combat_fitness::{compute_real_combat_fitness, run_real_combat_sim};
use crate::types::{CandidateEdit, EvalStats, SearchConfig, SimMetrics};
use crate::{eval_stats_from_snapshot, hash_usize_sorted, merge_deltas};

/// An evaluated single unique or distinct-slot unique pair.
#[derive(Clone, Debug)]
pub struct UniqueCombo {
    pub selected_indices: Vec<usize>,
    pub selected_ids: Vec<u32>,
    pub cost_divines: f64,
    pub stats: EvalStats,
    pub sim: SimMetrics,
    pub fitness: f64,
    pub state_hash: u64,
}

/// Output summary of `sweep_unique_pairs`.
#[derive(Clone, Debug, Default)]
pub struct UniquePairResult {
    pub combos: Vec<UniqueCombo>,
    pub evals_calcs: u64,
    pub evals_sim: u64,
    pub oracle_traps: u64,
    pub baseline_fitness: f64,
    pub best_fitness: f64,
}

#[inline]
fn cmp_f64_desc(a: f64, b: f64) -> Ordering {
    b.total_cmp(&a)
}

#[inline]
fn cmp_f64_asc(a: f64, b: f64) -> Ordering {
    a.total_cmp(&b)
}

#[allow(clippy::too_many_arguments)]
fn eval_unique_combo(
    snap: &BuildSnapshot,
    uniques: &[CandidateEdit],
    indices_sorted: &[usize],
    base_delta: Option<&CandidateDelta>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
    dscratch: &mut DeltaScratch,
    evals_calcs: &mut u64,
    evals_sim: &mut u64,
    oracle_traps: &mut u64,
) -> Option<UniqueCombo> {
    let mut parts: Vec<&CandidateDelta> = Vec::with_capacity(indices_sorted.len() + 1);
    if let Some(bd) = base_delta {
        parts.push(bd);
    }
    let mut selected_ids = Vec::with_capacity(indices_sorted.len());
    let mut cost_divines = 0.0;
    for &idx in indices_sorted {
        parts.push(&uniques[idx].delta);
        selected_ids.push(uniques[idx].id);
        cost_divines += uniques[idx].cost_divines.max(0.0);
    }
    let merged = if parts.is_empty() {
        CandidateDelta::default()
    } else if parts.len() == 1 {
        parts[0].clone()
    } else {
        merge_deltas(&parts)
    };
    let stats = eval_stats_from_snapshot(snap, &merged, dscratch);
    *evals_calcs += 1;
    if stats.needs_oracle {
        *oracle_traps += 1;
        return None;
    }
    let mut sim = run_real_combat_sim(
        &stats,
        base_boss,
        base_map,
        map_packs,
        cfg.boss_trials,
        cfg.map_trials,
        cfg.seed,
    );
    let fitness = compute_real_combat_fitness(&stats, &sim, cfg.playstyle);
    sim.sim_fitness = fitness;
    *evals_sim += 1;
    let state_hash = hash_usize_sorted(indices_sorted);
    Some(UniqueCombo {
        selected_indices: indices_sorted.to_vec(),
        selected_ids,
        cost_divines,
        stats,
        sim,
        fitness,
        state_hash,
    })
}

/// Evaluate all legal single uniques and distinct-slot pairs `(u1, u2)` up to
/// `cfg.max_unique_pairs`.
#[allow(clippy::too_many_arguments)]
pub fn sweep_unique_pairs(
    snap: &BuildSnapshot,
    uniques: &[CandidateEdit],
    base_delta: Option<&CandidateDelta>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
) -> UniquePairResult {
    let mut dscratch = DeltaScratch::default();
    let mut evals_calcs = 0u64;
    let mut evals_sim = 0u64;
    let mut oracle_traps = 0u64;
    let mut combos: Vec<UniqueCombo> = Vec::new();

    let base_combo = eval_unique_combo(
        snap,
        uniques,
        &[],
        base_delta,
        base_boss,
        base_map,
        map_packs,
        cfg,
        &mut dscratch,
        &mut evals_calcs,
        &mut evals_sim,
        &mut oracle_traps,
    );
    let baseline_fitness = base_combo.as_ref().map(|c| c.fitness).unwrap_or(-1e6);
    if let Some(c) = base_combo {
        combos.push(c);
    }

    // Evaluate all single uniques.
    let mut valid_singles: Vec<(usize, f64)> = Vec::new();
    for i in 0..uniques.len() {
        if let Some(c) = eval_unique_combo(
            snap,
            uniques,
            &[i],
            base_delta,
            base_boss,
            base_map,
            map_packs,
            cfg,
            &mut dscratch,
            &mut evals_calcs,
            &mut evals_sim,
            &mut oracle_traps,
        ) {
            valid_singles.push((i, c.fitness));
            combos.push(c);
        }
    }

    // Sort singles descending so pair cap prioritizes strongest uniques if N is large.
    valid_singles.sort_by(|a, b| cmp_f64_desc(a.1, b.1).then_with(|| a.0.cmp(&b.0)));

    let mut pairs_evaluated = 0usize;
    let pair_cap = cfg.max_unique_pairs;
    'outer: for a in 0..valid_singles.len() {
        let i = valid_singles[a].0;
        let grp_i = uniques[i].slot_group;
        for b in (a + 1)..valid_singles.len() {
            if pairs_evaluated >= pair_cap {
                break 'outer;
            }
            let j = valid_singles[b].0;
            if uniques[j].slot_group == grp_i {
                continue;
            }
            let pair = if i < j { [i, j] } else { [j, i] };
            pairs_evaluated += 1;
            if let Some(c) = eval_unique_combo(
                snap,
                uniques,
                &pair,
                base_delta,
                base_boss,
                base_map,
                map_packs,
                cfg,
                &mut dscratch,
                &mut evals_calcs,
                &mut evals_sim,
                &mut oracle_traps,
            ) {
                combos.push(c);
            }
        }
    }

    combos.sort_by(|a, b| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| cmp_f64_asc(a.cost_divines, b.cost_divines))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    });
    let best_fitness = combos
        .first()
        .map(|c| c.fitness)
        .unwrap_or(baseline_fitness);

    UniquePairResult {
        combos,
        evals_calcs,
        evals_sim,
        oracle_traps,
        baseline_fitness,
        best_fitness,
    }
}
