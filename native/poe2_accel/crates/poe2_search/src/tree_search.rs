//! Upgrade #3: Non-linear passive tree & keystone solver in pure Rust.
//!
//! Combines `poe2_graph::CsrGraph::exchange_path` (zero-alloc `GraphScratch`),
//! `poe2_moddb::eval_delta`, and real `poe2_sim` combat fitness to evaluate:
//! - Single-node leaf-for-notable connected swaps
//! - Reachable Keystone toggles
//! - 2-node synergistic pairs (e.g. `CritChance + CritMult`, resist-freeing swaps)
//! - Deterministic `SplitMix64` simulated annealing / hill climbing over `tree_steps`

use alloc::vec::Vec;
use core::cmp::Ordering;
use poe2_graph::{CsrGraph, GraphScratch};
use poe2_moddb::{BuildSnapshot, CandidateDelta, DeltaScratch};
use poe2_sim::{BossTrialParams, MapPlanPackC, MapRunParams};

use crate::combat_fitness::{compute_real_combat_fitness, run_real_combat_sim};
use crate::types::{EvalStats, SearchConfig, SimMetrics};
use crate::{eval_stats_from_snapshot, f64_exp, hash_u32_sorted, merge_deltas, SplitMix64};

/// A single evaluated passive-tree swap candidate.
#[derive(Clone, Debug)]
pub struct TreeSwapCandidate {
    pub allocated_nodes: Vec<u32>,
    pub added: Vec<u32>,
    pub removed: Vec<u32>,
    pub touched_keystones: Vec<u32>,
    pub stats: EvalStats,
    pub sim: SimMetrics,
    pub fitness: f64,
    pub state_hash: u64,
}

/// Output summary of `solve_tree_nonlinear`.
#[derive(Clone, Debug, Default)]
pub struct TreeSearchResult {
    pub candidates: Vec<TreeSwapCandidate>,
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
fn build_sorted_lookup(candidate_nodes: &[(u32, CandidateDelta, bool)]) -> Vec<(u32, usize)> {
    let mut lut: Vec<(u32, usize)> = candidate_nodes
        .iter()
        .enumerate()
        .map(|(idx, (nid, _, _))| (*nid, idx))
        .collect();
    lut.sort_unstable_by_key(|&(nid, _)| nid);
    lut
}

#[inline]
fn lookup_cand(lut: &[(u32, usize)], nid: u32) -> Option<usize> {
    lut.binary_search_by_key(&nid, |&(k, _)| k)
        .ok()
        .map(|pos| lut[pos].1)
}

#[inline]
fn contains_sorted(sorted: &[u32], val: u32) -> bool {
    sorted.binary_search(&val).is_ok()
}

pub(crate) fn apply_exchange(current_sorted: &[u32], added: &[u32], removed: &[u32]) -> Vec<u32> {
    let mut next: Vec<u32> = Vec::with_capacity(current_sorted.len() + added.len());
    for &n in current_sorted {
        if !contains_sorted(removed, n) && !removed.contains(&n) {
            next.push(n);
        }
    }
    for &a in added {
        next.push(a);
    }
    next.sort_unstable();
    next.dedup();
    next
}

pub(crate) fn diff_nodes(initial_sorted: &[u32], current_sorted: &[u32]) -> (Vec<u32>, Vec<u32>) {
    let mut added = Vec::new();
    let mut removed = Vec::new();
    let (mut i, mut j) = (0usize, 0usize);
    while i < initial_sorted.len() && j < current_sorted.len() {
        match initial_sorted[i].cmp(&current_sorted[j]) {
            Ordering::Less => {
                removed.push(initial_sorted[i]);
                i += 1;
            }
            Ordering::Greater => {
                added.push(current_sorted[j]);
                j += 1;
            }
            Ordering::Equal => {
                i += 1;
                j += 1;
            }
        }
    }
    while i < initial_sorted.len() {
        removed.push(initial_sorted[i]);
        i += 1;
    }
    while j < current_sorted.len() {
        added.push(current_sorted[j]);
        j += 1;
    }
    (added, removed)
}

pub(crate) fn build_tree_delta(
    initial_sorted: &[u32],
    current_sorted: &[u32],
    candidate_nodes: &[(u32, CandidateDelta, bool)],
    lut: &[(u32, usize)],
    base_delta: Option<&CandidateDelta>,
) -> (CandidateDelta, Vec<u32>) {
    let (added, removed) = diff_nodes(initial_sorted, current_sorted);
    let mut parts: Vec<&CandidateDelta> = Vec::with_capacity(added.len() + removed.len() + 1);
    if let Some(bd) = base_delta {
        parts.push(bd);
    }
    let mut touched_ks = Vec::new();

    for &nid in &added {
        if let Some(idx) = lookup_cand(lut, nid) {
            let (_, ref d, is_ks) = candidate_nodes[idx];
            parts.push(d);
            if is_ks {
                touched_ks.push(nid);
            }
        }
    }
    for &nid in &removed {
        if let Some(idx) = lookup_cand(lut, nid) {
            let (_, ref d, is_ks) = candidate_nodes[idx];
            // Only apply removal delta for initially allocated nodes when it actually skips base mods.
            if !d.skip_base_indices.is_empty() || !d.skip_source_ids.is_empty() {
                parts.push(d);
            }
            if is_ks {
                touched_ks.push(nid);
            }
        }
    }
    touched_ks.sort_unstable();
    touched_ks.dedup();

    let merged = if parts.is_empty() {
        CandidateDelta::default()
    } else if parts.len() == 1 {
        parts[0].clone()
    } else {
        merge_deltas(&parts)
    };
    (merged, touched_ks)
}

#[allow(clippy::too_many_arguments)]
fn eval_tree_state(
    snap: &BuildSnapshot,
    initial_sorted: &[u32],
    nodes_sorted: Vec<u32>,
    candidate_nodes: &[(u32, CandidateDelta, bool)],
    lut: &[(u32, usize)],
    base_delta: Option<&CandidateDelta>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
    dscratch: &mut DeltaScratch,
    evals_calcs: &mut u64,
    evals_sim: &mut u64,
    oracle_traps: &mut u64,
) -> Option<TreeSwapCandidate> {
    let (added, removed) = diff_nodes(initial_sorted, &nodes_sorted);
    let (merged, touched_keystones) =
        build_tree_delta(initial_sorted, &nodes_sorted, candidate_nodes, lut, base_delta);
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
    let state_hash = hash_u32_sorted(&nodes_sorted);
    Some(TreeSwapCandidate {
        allocated_nodes: nodes_sorted,
        added,
        removed,
        touched_keystones,
        stats,
        sim,
        fitness,
        state_hash,
    })
}

fn push_unique_hash(seen: &mut Vec<u64>, h: u64) -> bool {
    if seen.contains(&h) {
        false
    } else {
        seen.push(h);
        true
    }
}

/// Non-linear passive tree & keystone solver using connected `exchange_path` swaps,
/// reachable keystone toggles, 2-node synergistic pairs, and deterministic SA.
#[allow(clippy::too_many_arguments)]
pub fn solve_tree_nonlinear(
    snap: &BuildSnapshot,
    graph: &CsrGraph,
    initial_nodes: &[u32],
    root_id: u32,
    locked_ids: &[u32],
    candidate_nodes: &[(u32, CandidateDelta, bool)],
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
    base_delta: Option<&CandidateDelta>,
) -> TreeSearchResult {
    let mut initial_sorted: Vec<u32> = initial_nodes.to_vec();
    initial_sorted.sort_unstable();
    initial_sorted.dedup();

    let lut = build_sorted_lookup(candidate_nodes);
    let mut gscratch = GraphScratch::with_capacity(graph.len());
    let mut dscratch = DeltaScratch::default();

    let mut evals_calcs = 0u64;
    let mut evals_sim = 0u64;
    let mut oracle_traps = 0u64;
    let mut seen_hashes: Vec<u64> = Vec::new();
    let mut results: Vec<TreeSwapCandidate> = Vec::new();

    // Baseline evaluation.
    let base_cand = eval_tree_state(
        snap,
        &initial_sorted,
        initial_sorted.clone(),
        candidate_nodes,
        &lut,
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
    let baseline_fitness = match base_cand {
        Some(c) => {
            seen_hashes.push(c.state_hash);
            let f = c.fitness;
            results.push(c);
            f
        }
        None => {
            let bstats = EvalStats::from_baseline(&snap.baseline, snap.skill_meta.use_full_dps);
            let mut bsim = run_real_combat_sim(
                &bstats,
                base_boss,
                base_map,
                map_packs,
                cfg.boss_trials,
                cfg.map_trials,
                cfg.seed,
            );
            let f = compute_real_combat_fitness(&bstats, &bsim, cfg.playstyle);
            bsim.sim_fitness = f;
            evals_sim += 1;
            let h = hash_u32_sorted(&initial_sorted);
            seen_hashes.push(h);
            results.push(TreeSwapCandidate {
                allocated_nodes: initial_sorted.clone(),
                added: Vec::new(),
                removed: Vec::new(),
                touched_keystones: Vec::new(),
                stats: bstats,
                sim: bsim,
                fitness: f,
                state_hash: h,
            });
            f
        }
    };

    let budget_steps = cfg.tree_steps.max(1);
    let mut steps_used = 0usize;

    // Phase 1: Single-node connected swaps + reachable keystone toggles.
    let mut single_scores: Vec<(usize, f64, bool)> = Vec::new();
    for (idx, &(target_id, _, is_ks)) in candidate_nodes.iter().enumerate() {
        if steps_used >= budget_steps {
            break;
        }
        if contains_sorted(&initial_sorted, target_id) {
            continue;
        }
        let ex = match graph.exchange_path(
            &initial_sorted,
            &[],
            root_id,
            target_id,
            locked_ids,
            cfg.tree_budget,
            0,
            Some(cfg.max_hop),
            None,
            &mut gscratch,
        ) {
            Some(e) => e,
            None => continue,
        };
        let next_nodes = apply_exchange(&initial_sorted, &ex.added, &ex.removed);
        let h = hash_u32_sorted(&next_nodes);
        if !push_unique_hash(&mut seen_hashes, h) {
            continue;
        }
        steps_used += 1;
        if let Some(cand) = eval_tree_state(
            snap,
            &initial_sorted,
            next_nodes,
            candidate_nodes,
            &lut,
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
            single_scores.push((idx, cand.fitness, is_ks));
            results.push(cand);
        }
    }

    // Phase 2: 2-node synergistic pairs (all reachable keystones + top-P screened singles).
    single_scores.sort_by(|a, b| cmp_f64_desc(a.1, b.1));
    let pair_cap = (budget_steps / 3).clamp(6, 20);
    let mut pair_pool: Vec<usize> = Vec::new();
    for &(idx, _, is_ks) in &single_scores {
        if is_ks && !pair_pool.contains(&idx) {
            pair_pool.push(idx);
        }
    }
    for &(idx, _, _) in &single_scores {
        if pair_pool.len() >= pair_cap {
            break;
        }
        if !pair_pool.contains(&idx) {
            pair_pool.push(idx);
        }
    }

    let mut locked_with_a: Vec<u32> = Vec::with_capacity(locked_ids.len() + 4);
    for i in 0..pair_pool.len() {
        if steps_used >= budget_steps {
            break;
        }
        let target_a = candidate_nodes[pair_pool[i]].0;
        let ex_a = match graph.exchange_path(
            &initial_sorted,
            &[],
            root_id,
            target_a,
            locked_ids,
            cfg.tree_budget,
            0,
            Some(cfg.max_hop),
            None,
            &mut gscratch,
        ) {
            Some(e) => e,
            None => continue,
        };
        let nodes_a = apply_exchange(&initial_sorted, &ex_a.added, &ex_a.removed);
        locked_with_a.clear();
        locked_with_a.extend_from_slice(locked_ids);
        locked_with_a.extend_from_slice(&ex_a.added);

        for j in (i + 1)..pair_pool.len() {
            if steps_used >= budget_steps {
                break;
            }
            let target_b = candidate_nodes[pair_pool[j]].0;
            if contains_sorted(&nodes_a, target_b) {
                continue;
            }
            let ex_b = match graph.exchange_path(
                &nodes_a,
                &[],
                root_id,
                target_b,
                &locked_with_a,
                cfg.tree_budget,
                0,
                Some(cfg.max_hop),
                None,
                &mut gscratch,
            ) {
                Some(e) => e,
                None => continue,
            };
            let nodes_ab = apply_exchange(&nodes_a, &ex_b.added, &ex_b.removed);
            let h = hash_u32_sorted(&nodes_ab);
            if !push_unique_hash(&mut seen_hashes, h) {
                continue;
            }
            steps_used += 1;
            if let Some(cand) = eval_tree_state(
                snap,
                &initial_sorted,
                nodes_ab,
                candidate_nodes,
                &lut,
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
                results.push(cand);
            }
        }
    }

    // Phase 3: Deterministic SplitMix64 simulated annealing / hill climbing over remaining steps.
    if !candidate_nodes.is_empty() && steps_used < budget_steps {
        results.sort_by(|a, b| cmp_f64_desc(a.fitness, b.fitness));
        let mut cur_nodes = results[0].allocated_nodes.clone();
        let mut cur_fit = results[0].fitness;
        let mut rng = SplitMix64::new((cfg.seed as u64) ^ 0x517C_C1B7_2722_0A95);
        let remaining = budget_steps - steps_used;
        let sa_steps = remaining.min(128);

        for step in 0..sa_steps {
            let t_frac = 1.0 - (step as f64) / (sa_steps.max(1) as f64);
            let temp = (15.0 * t_frac).max(0.25);

            let pick = rng.next_usize(candidate_nodes.len());
            let target_id = candidate_nodes[pick].0;
            if contains_sorted(&cur_nodes, target_id) {
                continue;
            }
            let ex = match graph.exchange_path(
                &cur_nodes,
                &[],
                root_id,
                target_id,
                locked_ids,
                cfg.tree_budget,
                0,
                Some(cfg.max_hop),
                None,
                &mut gscratch,
            ) {
                Some(e) => e,
                None => continue,
            };
            let next_nodes = apply_exchange(&cur_nodes, &ex.added, &ex.removed);
            let h = hash_u32_sorted(&next_nodes);
            if !push_unique_hash(&mut seen_hashes, h) {
                continue;
            }
            steps_used += 1;
            if let Some(cand) = eval_tree_state(
                snap,
                &initial_sorted,
                next_nodes.clone(),
                candidate_nodes,
                &lut,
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
                let df = cand.fitness - cur_fit;
                if df >= 0.0 || rng.next_f64() < f64_exp(df / temp) {
                    cur_nodes = next_nodes;
                    cur_fit = cand.fitness;
                }
                results.push(cand);
            }
            if steps_used >= budget_steps {
                break;
            }
        }
    }

    results.sort_by(|a, b| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    });
    let best_fitness = results
        .first()
        .map(|r| r.fitness)
        .unwrap_or(baseline_fitness);

    TreeSearchResult {
        candidates: results,
        evals_calcs,
        evals_sim,
        oracle_traps,
        baseline_fitness,
        best_fitness,
    }
}
