//! Upgrade #4: Speed-bounded dynamic rare affix & rune co-optimization.
//!
//! Screens 30-50+ rare prefixes, suffixes, and runes via `poe2_moddb` + real `poe2_sim`
//! fitness while enforcing `slot_group` mutual exclusivity, and supports explicit joint
//! `(affix + passive tree)` co-optimization so resist/attribute/life crafts unlock
//! stronger passive tree swaps.

use alloc::vec::Vec;
use core::cmp::Ordering;
use poe2_graph::CsrGraph;
use poe2_moddb::{BuildSnapshot, CandidateDelta, DeltaScratch};
use poe2_sim::{BossTrialParams, MapPlanPackC, MapRunParams};

use crate::combat_fitness::{compute_real_combat_fitness, run_real_combat_sim};
use crate::tree_search::solve_tree_nonlinear;
use crate::types::{CandidateEdit, EvalStats, SearchConfig, SimMetrics};
use crate::{eval_stats_from_snapshot, hash_state_slices, merge_deltas};

/// Selected rare affix/rune combination (plus optional jointly optimized tree swap).
#[derive(Clone, Debug)]
pub struct AffixSelection {
    pub selected_ids: Vec<u32>,
    pub selected_indices: Vec<usize>,
    pub tree_added: Vec<u32>,
    pub tree_removed: Vec<u32>,
    pub stats: EvalStats,
    pub sim: SimMetrics,
    pub fitness: f64,
    pub state_hash: u64,
}

/// Output summary of affix/rune screening or joint craft+tree co-optimization.
#[derive(Clone, Debug, Default)]
pub struct AffixSearchResult {
    pub selections: Vec<AffixSelection>,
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
fn affix_hash(indices: &[usize], tree_nodes: &[u32]) -> u64 {
    let mut idxs: Vec<u16> = indices.iter().map(|&i| i as u16).collect();
    idxs.sort_unstable();
    hash_state_slices(tree_nodes, &[], &idxs, &[], &[])
}

#[inline]
fn eval_affix_combo(
    snap: &BuildSnapshot,
    affixes: &[CandidateEdit],
    indices: &[usize],
    base_delta: Option<&CandidateDelta>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
    dscratch: &mut DeltaScratch,
    evals_calcs: &mut u64,
    evals_sim: &mut u64,
    oracle_traps: &mut u64,
) -> Option<AffixSelection> {
    let mut parts: Vec<&CandidateDelta> = Vec::with_capacity(indices.len() + 1);
    if let Some(bd) = base_delta {
        parts.push(bd);
    }
    let mut selected_ids = Vec::with_capacity(indices.len());
    for &idx in indices {
        parts.push(&affixes[idx].delta);
        selected_ids.push(affixes[idx].id);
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
    let mut sorted_idx = indices.to_vec();
    sorted_idx.sort_unstable();
    let state_hash = affix_hash(&sorted_idx, &[]);
    Some(AffixSelection {
        selected_ids,
        selected_indices: sorted_idx,
        tree_added: Vec::new(),
        tree_removed: Vec::new(),
        stats,
        sim,
        fitness,
        state_hash,
    })
}

/// Screen rare affix and rune edits, enforcing `slot_group` mutual exclusivity,
/// and return top `affix_top_k`-bounded combinations sorted by real combat fitness.
#[allow(clippy::too_many_arguments)]
pub fn search_affixes_and_runes(
    snap: &BuildSnapshot,
    affixes: &[CandidateEdit],
    base_delta: Option<&CandidateDelta>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
) -> AffixSearchResult {
    let mut dscratch = DeltaScratch::default();
    let mut evals_calcs = 0u64;
    let mut evals_sim = 0u64;
    let mut oracle_traps = 0u64;
    let mut seen: Vec<u64> = Vec::new();
    let mut selections: Vec<AffixSelection> = Vec::new();

    // Baseline (0 affixes).
    let baseline_sel = eval_affix_combo(
        snap,
        affixes,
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
    let baseline_fitness = baseline_sel.as_ref().map(|s| s.fitness).unwrap_or(-1e6);
    if let Some(s) = baseline_sel {
        seen.push(s.state_hash);
        selections.push(s);
    }

    // Screen all single affixes/runes.
    let mut singles: Vec<(usize, f64, f64)> = Vec::new();
    for i in 0..affixes.len() {
        if let Some(sel) = eval_affix_combo(
            snap,
            affixes,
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
            if !seen.contains(&sel.state_hash) {
                seen.push(sel.state_hash);
                singles.push((i, sel.fitness, sel.sim.map_survival_rate));
                selections.push(sel);
            }
        }
    }

    // Greedy/beam multi-affix expansion up to `affix_top_k` with `slot_group` exclusivity.
    let top_k = cfg.affix_top_k.min(affixes.len());
    if top_k >= 2 && singles.len() >= 2 {
        singles.sort_by(|a, b| cmp_f64_desc(a.1, b.1));
        let screen_cap = 16.min(singles.len());
        let mut beam: Vec<AffixSelection> = selections
            .iter()
            .filter(|s| s.selected_indices.len() == 1)
            .cloned()
            .collect();
        beam.sort_by(|a, b| cmp_f64_desc(a.fitness, b.fitness));
        beam.truncate(screen_cap);

        let mut pool_idxs: Vec<usize> = singles.iter().take(screen_cap).map(|x| x.0).collect();
        // Keep top survival enablers in the pair pool too.
        let mut by_surv = singles.clone();
        by_surv.sort_by(|a, b| cmp_f64_desc(a.2, b.2).then_with(|| cmp_f64_desc(a.1, b.1)));
        for &(idx, _, _) in by_surv.iter().take(4) {
            if !pool_idxs.contains(&idx) {
                pool_idxs.push(idx);
            }
        }

        for _depth in 1..top_k {
            let mut next_beam: Vec<AffixSelection> = Vec::new();
            for cur in &beam {
                for &idx in &pool_idxs {
                    let grp = affixes[idx].slot_group;
                    if cur.selected_indices.contains(&idx)
                        || cur
                            .selected_indices
                            .iter()
                            .any(|&ex| affixes[ex].slot_group == grp)
                    {
                        continue;
                    }
                    let mut combo = cur.selected_indices.clone();
                    combo.push(idx);
                    combo.sort_unstable();
                    let h = affix_hash(&combo, &[]);
                    if seen.contains(&h) {
                        continue;
                    }
                    seen.push(h);
                    if let Some(sel) = eval_affix_combo(
                        snap,
                        affixes,
                        &combo,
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
                        selections.push(sel.clone());
                        next_beam.push(sel);
                    }
                }
            }
            if next_beam.is_empty() {
                break;
            }
            next_beam.sort_by(|a, b| cmp_f64_desc(a.fitness, b.fitness));
            next_beam.truncate(cfg.beam_width.max(4));
            beam = next_beam;
        }
    }

    selections.sort_by(|a, b| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    });
    let best_fitness = selections
        .first()
        .map(|s| s.fitness)
        .unwrap_or(baseline_fitness);

    AffixSearchResult {
        selections,
        evals_calcs,
        evals_sim,
        oracle_traps,
        baseline_fitness,
        best_fitness,
    }
}

/// Explicit joint rare-affix/rune + passive-tree co-optimization.
///
/// Screens affixes including defensive/resist/resource enablers (so e.g. a Chaos Res
/// or Life ring is NOT pruned before seeing the stronger passive swap it unlocks),
/// then runs `solve_tree_nonlinear` on each top craft candidate.
#[allow(clippy::too_many_arguments)]
pub fn co_optimize_affixes_with_tree(
    snap: &BuildSnapshot,
    graph: &CsrGraph,
    initial_nodes: &[u32],
    root_id: u32,
    locked_ids: &[u32],
    candidate_nodes: &[(u32, CandidateDelta, bool)],
    affixes: &[CandidateEdit],
    base_delta: Option<&CandidateDelta>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
) -> AffixSearchResult {
    let screened = search_affixes_and_runes(
        snap,
        affixes,
        base_delta,
        base_boss,
        base_map,
        map_packs,
        cfg,
    );

    let mut evals_calcs = screened.evals_calcs;
    let mut evals_sim = screened.evals_sim;
    let mut oracle_traps = screened.oracle_traps;
    let mut selections: Vec<AffixSelection> = Vec::new();
    let mut seen: Vec<u64> = Vec::new();

    // Pick top fitness candidates + top survival/resist/mana enablers + empty affix baseline.
    let mut probe_list: Vec<AffixSelection> = Vec::new();
    if let Some(empty) = screened
        .selections
        .iter()
        .find(|s| s.selected_indices.is_empty())
    {
        probe_list.push(empty.clone());
    }
    for s in screened.selections.iter().take(cfg.beam_width.clamp(4, 8)) {
        if !probe_list.iter().any(|p| p.state_hash == s.state_hash) {
            probe_list.push(s.clone());
        }
    }
    // Include defensive/resist/resource enablers that might unlock a better tree swap.
    let mut by_ehp = screened.selections.clone();
    by_ehp.sort_by(|a, b| {
        cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate)
            .then_with(|| cmp_f64_desc(a.stats.ehp, b.stats.ehp))
            .then_with(|| cmp_f64_desc(a.stats.mana_regen, b.stats.mana_regen))
    });
    for s in by_ehp.iter().take(4) {
        if !probe_list.iter().any(|p| p.state_hash == s.state_hash) {
            probe_list.push(s.clone());
        }
    }
    // Also ensure every distinct single affix with positive resist/life/ehp gain can be probed
    // when the affix pool is compact.
    if affixes.len() <= 12 {
        for s in screened
            .selections
            .iter()
            .filter(|s| s.selected_indices.len() == 1)
        {
            if !probe_list.iter().any(|p| p.state_hash == s.state_hash) {
                probe_list.push(s.clone());
            }
        }
    }

    let mut tree_cfg = cfg.clone();
    tree_cfg.tree_steps = cfg.tree_steps.min(96).max(16);

    for sel in &probe_list {
        let mut parts: Vec<&CandidateDelta> = Vec::with_capacity(sel.selected_indices.len() + 1);
        if let Some(bd) = base_delta {
            parts.push(bd);
        }
        for &idx in &sel.selected_indices {
            parts.push(&affixes[idx].delta);
        }
        let merged = if parts.is_empty() {
            None
        } else if parts.len() == 1 {
            Some(parts[0].clone())
        } else {
            Some(merge_deltas(&parts))
        };

        let tres = solve_tree_nonlinear(
            snap,
            graph,
            initial_nodes,
            root_id,
            locked_ids,
            candidate_nodes,
            base_boss,
            base_map,
            map_packs,
            &tree_cfg,
            merged.as_ref(),
        );
        evals_calcs += tres.evals_calcs;
        evals_sim += tres.evals_sim;
        oracle_traps += tres.oracle_traps;

        for tc in tres.candidates.into_iter().take(3) {
            let h = affix_hash(&sel.selected_indices, &tc.allocated_nodes);
            if seen.contains(&h) {
                continue;
            }
            seen.push(h);
            selections.push(AffixSelection {
                selected_ids: sel.selected_ids.clone(),
                selected_indices: sel.selected_indices.clone(),
                tree_added: tc.added,
                tree_removed: tc.removed,
                stats: tc.stats,
                sim: tc.sim,
                fitness: tc.fitness,
                state_hash: h,
            });
        }
    }

    selections.sort_by(|a, b| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    });
    let best_fitness = selections
        .first()
        .map(|s| s.fitness)
        .unwrap_or(screened.baseline_fitness);

    AffixSearchResult {
        selections,
        evals_calcs,
        evals_sim,
        oracle_traps,
        baseline_fitness: screened.baseline_fitness,
        best_fitness,
    }
}
