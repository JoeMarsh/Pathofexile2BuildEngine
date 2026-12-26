//! Upgrade #2: Compact coupled multi-layer beam (`K = 4..8` CPU / `K = 64..256` GPU).
//!
//! Evolves `(Tree + Keystones + Supports + Rare Affixes + Runes + Uniques)` simultaneously
//! across rounds using flat parallel-ready candidate batches, canonical 64-bit FNV-1a
//! deduplication, `poe2_moddb` delta composition, and either CPU `poe2_sim` trials or
//! an injected `GpuBatchScoreProvider` (e.g., RTX 5070 Ti CUDA FP32+Philox megabatch).

use alloc::vec;
use alloc::vec::Vec;
use core::cmp::Ordering;
use poe2_graph::{CsrGraph, GraphScratch};
use poe2_moddb::{BuildSnapshot, CandidateDelta, DeltaScratch};
use poe2_sim::{BossTrialParams, MapPlanPackC, MapRunParams};

use crate::combat_fitness::{
    compute_real_combat_fitness, CpuSimScoreProvider, GpuBatchScoreProvider,
};
use crate::tree_search::{apply_exchange, diff_nodes};
use crate::types::{CandidateEdit, EvalStats, SearchConfig, SearchReport, SearchState, SimMetrics};
use crate::verified_rules::{apply_verified_rules, VerifiedRulesConfig};
use crate::{eval_stats_from_snapshot, hash_state_slices, merge_deltas};

/// Borrowed multi-layer search space for coupled beam optimization.
pub struct CoupledSearchSpace<'a> {
    pub graph: &'a CsrGraph,
    pub initial_nodes: &'a [u32],
    pub root_id: u32,
    pub locked_ids: &'a [u32],
    /// `(node_id, delta, is_keystone)` for passive nodes & reachable keystones.
    pub tree_candidates: &'a [(u32, CandidateDelta, bool)],
    pub supports: &'a [CandidateEdit],
    pub affixes: &'a [CandidateEdit],
    pub uniques: &'a [CandidateEdit],
}

#[inline]
fn cmp_f64_desc(a: f64, b: f64) -> Ordering {
    b.total_cmp(&a)
}

#[inline]
fn build_sorted_node_lut(tree_candidates: &[(u32, CandidateDelta, bool)]) -> Vec<(u32, usize)> {
    let mut lut: Vec<(u32, usize)> = tree_candidates
        .iter()
        .enumerate()
        .map(|(i, (nid, _, _))| (*nid, i))
        .collect();
    lut.sort_unstable_by_key(|&(nid, _)| nid);
    lut
}

#[inline]
fn lookup_node(lut: &[(u32, usize)], nid: u32) -> Option<usize> {
    lut.binary_search_by_key(&nid, |&(k, _)| k)
        .ok()
        .map(|p| lut[p].1)
}

fn compose_state_delta(
    initial_sorted: &[u32],
    state: &SearchState,
    space: &CoupledSearchSpace<'_>,
    node_lut: &[(u32, usize)],
) -> CandidateDelta {
    let (added, removed) = diff_nodes(initial_sorted, &state.allocated_nodes);
    let mut parts: Vec<&CandidateDelta> = Vec::with_capacity(
        added.len()
            + removed.len()
            + state.selected_supports.len()
            + state.selected_affixes.len()
            + state.selected_uniques.len()
            + state.selected_keystones.len(),
    );
    let mut pushed_tree_idxs: Vec<usize> = Vec::new();
    for &nid in &added {
        if let Some(idx) = lookup_node(node_lut, nid) {
            parts.push(&space.tree_candidates[idx].1);
            pushed_tree_idxs.push(idx);
        }
    }
    for &nid in &removed {
        if let Some(idx) = lookup_node(node_lut, nid) {
            let d = &space.tree_candidates[idx].1;
            if !d.skip_base_indices.is_empty() || !d.skip_source_ids.is_empty() {
                parts.push(d);
                pushed_tree_idxs.push(idx);
            }
        }
    }
    for &kidx in &state.selected_keystones {
        let idx = kidx as usize;
        if idx < space.tree_candidates.len() && !pushed_tree_idxs.contains(&idx) {
            parts.push(&space.tree_candidates[idx].1);
        }
    }
    for &sidx in &state.selected_supports {
        let idx = sidx as usize;
        if idx < space.supports.len() {
            parts.push(&space.supports[idx].delta);
        }
    }
    for &aidx in &state.selected_affixes {
        let idx = aidx as usize;
        if idx < space.affixes.len() {
            parts.push(&space.affixes[idx].delta);
        }
    }
    for &uidx in &state.selected_uniques {
        let idx = uidx as usize;
        if idx < space.uniques.len() {
            parts.push(&space.uniques[idx].delta);
        }
    }

    if parts.is_empty() {
        CandidateDelta::default()
    } else if parts.len() == 1 {
        parts[0].clone()
    } else {
        merge_deltas(&parts)
    }
}

fn state_hash_of(st: &SearchState) -> u64 {
    hash_state_slices(
        &st.allocated_nodes,
        &st.selected_supports,
        &st.selected_affixes,
        &st.selected_keystones,
        &st.selected_uniques,
    )
}

fn push_candidate_dedup(
    out: &mut Vec<SearchState>,
    seen: &mut Vec<u64>,
    mut st: SearchState,
) {
    st.allocated_nodes.sort_unstable();
    st.allocated_nodes.dedup();
    st.selected_supports.sort_unstable();
    st.selected_affixes.sort_unstable();
    st.selected_keystones.sort_unstable();
    st.selected_uniques.sort_unstable();
    let h = state_hash_of(&st);
    if seen.contains(&h) {
        return;
    }
    st.state_hash = h;
    seen.push(h);
    out.push(st);
}

fn expand_layer_edits(
    survivor: &SearchState,
    pool: &[CandidateEdit],
    current: &[u16],
    max_slots: usize,
    round: usize,
    per_survivor_cap: usize,
    out: &mut Vec<SearchState>,
    seen: &mut Vec<u64>,
    apply_fn: impl Fn(&mut SearchState, Vec<u16>),
) {
    if pool.is_empty() || max_slots == 0 {
        return;
    }
    let len = pool.len();
    let start = (round.wrapping_mul(3)) % len;
    let mut emitted = 0usize;

    // Add moves (when under max_slots).
    if current.len() < max_slots {
        for off in 0..len {
            if emitted >= per_survivor_cap {
                break;
            }
            let idx = (start + off) % len;
            if idx >= u16::MAX as usize {
                continue;
            }
            let idx_u16 = idx as u16;
            if current.contains(&idx_u16) {
                continue;
            }
            let grp = pool[idx].slot_group;
            if current.iter().any(|&ex| pool[ex as usize].slot_group == grp) {
                continue;
            }
            let mut next_vec = current.to_vec();
            next_vec.push(idx_u16);
            let mut next_state = survivor.clone();
            apply_fn(&mut next_state, next_vec);
            push_candidate_dedup(out, seen, next_state);
            emitted += 1;
        }
    }

    // Replace moves (swap one equipped item/gem/affix for another legal candidate).
    for (pos, &old_idx) in current.iter().enumerate() {
        let old_grp = pool[old_idx as usize].slot_group;
        for off in 0..len {
            if emitted >= per_survivor_cap {
                return;
            }
            let idx = (start + off) % len;
            if idx >= u16::MAX as usize {
                continue;
            }
            let idx_u16 = idx as u16;
            if current.contains(&idx_u16) {
                continue;
            }
            let new_grp = pool[idx].slot_group;
            let conflicts_other = current.iter().enumerate().any(|(p, &ex)| {
                p != pos && pool[ex as usize].slot_group == new_grp
            });
            if conflicts_other {
                continue;
            }
            let _ = old_grp;
            let mut next_vec = current.to_vec();
            next_vec[pos] = idx_u16;
            let mut next_state = survivor.clone();
            apply_fn(&mut next_state, next_vec);
            push_candidate_dedup(out, seen, next_state);
            emitted += 1;
        }
    }
}

fn select_coupled_beam(
    mut pool: Vec<SearchState>,
    beam_width: usize,
    diversity_fraction: f64,
) -> Vec<SearchState> {
    let k = beam_width.max(1);
    let cmp_primary = |a: &SearchState, b: &SearchState| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| cmp_f64_desc(a.stats.dps, b.stats.dps))
            .then_with(|| cmp_f64_desc(a.stats.ehp, b.stats.ehp))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    };
    pool.sort_by(cmp_primary);
    if pool.len() <= k {
        return pool;
    }

    let div_slots = if k >= 4 {
        ((k as f64) * diversity_fraction.clamp(0.0, 0.5)) as usize
    } else {
        0
    };
    let primary_slots = k.saturating_sub(div_slots);

    let mut chosen: Vec<SearchState> = Vec::with_capacity(k);
    let mut chosen_hashes: Vec<u64> = Vec::with_capacity(k);
    for st in pool.iter().take(primary_slots) {
        chosen_hashes.push(st.state_hash);
        chosen.push(st.clone());
    }

    if div_slots > 0 {
        let mut by_surv: Vec<&SearchState> = pool.iter().skip(primary_slots).collect();
        by_surv.sort_by(|a, b| {
            cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate)
                .then_with(|| cmp_f64_desc(a.sim.boss_deathless_rate, b.sim.boss_deathless_rate))
                .then_with(|| cmp_f64_desc(a.fitness, b.fitness))
                .then_with(|| a.state_hash.cmp(&b.state_hash))
        });
        for st in by_surv {
            if chosen.len() >= k {
                break;
            }
            if !chosen_hashes.contains(&st.state_hash) {
                chosen_hashes.push(st.state_hash);
                chosen.push(st.clone());
            }
        }
    }

    chosen.sort_by(cmp_primary);
    chosen
}

fn score_batch_with_fallback<P: GpuBatchScoreProvider + ?Sized>(
    provider: &mut P,
    fallback_cpu: &mut CpuSimScoreProvider<'_>,
    stats_batch: &[EvalStats],
    cfg: &SearchConfig,
    out_sim: &mut [SimMetrics],
) {
    if !provider.score_batch(
        stats_batch,
        cfg.playstyle,
        cfg.boss_trials,
        cfg.map_trials,
        cfg.seed,
        out_sim,
    ) {
        let _ = fallback_cpu.score_batch(
            stats_batch,
            cfg.playstyle,
            cfg.boss_trials,
            cfg.map_trials,
            cfg.seed,
            out_sim,
        );
    }
}

/// Run coupled multi-layer beam search using a caller-supplied `GpuBatchScoreProvider`
/// (supports `beam_width = 64..=256` megabatch scoring with automatic CPU fallback).
pub fn run_coupled_beam_with_provider<P: GpuBatchScoreProvider + ?Sized>(
    snap: &BuildSnapshot,
    space: &CoupledSearchSpace<'_>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
    provider: &mut P,
) -> SearchReport {
    let mut initial_sorted = space.initial_nodes.to_vec();
    initial_sorted.sort_unstable();
    initial_sorted.dedup();

    let node_lut = build_sorted_node_lut(space.tree_candidates);
    let mut gscratch = GraphScratch::with_capacity(space.graph.len());
    let mut dscratch = DeltaScratch::default();
    let mut cpu_fallback = CpuSimScoreProvider {
        base_boss,
        base_map,
        map_packs,
        verified_rules: VerifiedRulesConfig::default(), // already applied once before batching
    };

    let mut evals_calcs = 0u64;
    let mut evals_sim = 0u64;
    let mut oracle_traps = 0u64;

    // Seed baseline state.
    let mut base_state = SearchState {
        allocated_nodes: initial_sorted.clone(),
        selected_supports: Vec::new(),
        selected_affixes: Vec::new(),
        selected_keystones: Vec::new(),
        selected_uniques: Vec::new(),
        stats: EvalStats::default(),
        sim: SimMetrics::default(),
        fitness: 0.0,
        state_hash: 0,
    };
    base_state.refresh_hash();

    let base_stats = apply_verified_rules(
        &EvalStats::from_baseline(&snap.baseline, snap.skill_meta.use_full_dps),
        &cfg.verified_rules,
    );
    let mut base_sim = [SimMetrics::default()];
    score_batch_with_fallback(
        provider,
        &mut cpu_fallback,
        &[base_stats],
        cfg,
        &mut base_sim,
    );
    evals_calcs += 1;
    evals_sim += 1;
    let base_fitness = compute_real_combat_fitness(&base_stats, &base_sim[0], cfg.playstyle);
    base_sim[0].sim_fitness = base_fitness;
    base_state.stats = base_stats;
    base_state.sim = base_sim[0];
    base_state.fitness = base_fitness;
    let baseline_map_survival = base_sim[0].map_survival_rate;

    let mut beam: Vec<SearchState> = vec![base_state];
    let beam_k = cfg.beam_width.max(1);
    let rounds = cfg.rounds.max(1);

    let mut raw_batch: Vec<SearchState> = Vec::new();
    let mut seen_hashes: Vec<u64> = Vec::new();
    let mut valid_batch: Vec<SearchState> = Vec::new();
    let mut stats_batch: Vec<EvalStats> = Vec::new();
    let mut sim_batch: Vec<SimMetrics> = Vec::new();

    for round in 0..rounds {
        // Keep per-survivor expansion wide on round 0 (when beam.len() == 1) and crisp
        // once K = 32..=256 GPU megabatch beams fill up.
        let tree_per_surv = if beam.len() >= 16 { 6usize } else { 12usize };
        let layer_per_surv = if beam.len() >= 16 { 6usize } else { 10usize };

        raw_batch.clear();
        seen_hashes.clear();
        // Retain current beam survivors untouched so fitness can never regress.
        for s in &beam {
            seen_hashes.push(s.state_hash);
        }

        for survivor in &beam {
            // 1. Tree swaps & reachable Keystone toggles.
            if !space.tree_candidates.is_empty() {
                let tlen = space.tree_candidates.len();
                let tstart = (round.wrapping_mul(5)) % tlen;
                let mut t_emitted = 0usize;
                for off in 0..tlen {
                    if t_emitted >= tree_per_surv {
                        break;
                    }
                    let cidx = (tstart + off) % tlen;
                    let (target_id, _, is_ks) = space.tree_candidates[cidx];
                    if survivor.allocated_nodes.binary_search(&target_id).is_ok() {
                        continue;
                    }
                    let ex = match space.graph.exchange_path(
                        &survivor.allocated_nodes,
                        &[],
                        space.root_id,
                        target_id,
                        space.locked_ids,
                        cfg.tree_budget,
                        0,
                        Some(cfg.max_hop),
                        None,
                        &mut gscratch,
                    ) {
                        Some(e) => e,
                        None => continue,
                    };
                    let mut next_state = survivor.clone();
                    next_state.allocated_nodes =
                        apply_exchange(&survivor.allocated_nodes, &ex.added, &ex.removed);
                    if is_ks && cidx < u16::MAX as usize {
                        let ku = cidx as u16;
                        if !next_state.selected_keystones.contains(&ku) {
                            next_state.selected_keystones.push(ku);
                        }
                    }
                    push_candidate_dedup(&mut raw_batch, &mut seen_hashes, next_state);
                    t_emitted += 1;
                }
            }

            // 2. Support gem swaps (enforcing `slot_group` = `gemFamily`).
            expand_layer_edits(
                survivor,
                space.supports,
                &survivor.selected_supports,
                cfg.link_slots,
                round,
                layer_per_surv,
                &mut raw_batch,
                &mut seen_hashes,
                |st, v| st.selected_supports = v,
            );

            // 3. Rare affix & rune swaps (enforcing `slot_group`).
            expand_layer_edits(
                survivor,
                space.affixes,
                &survivor.selected_affixes,
                cfg.affix_top_k,
                round,
                layer_per_surv,
                &mut raw_batch,
                &mut seen_hashes,
                |st, v| st.selected_affixes = v,
            );

            // 4. Optional legal unique swaps (enforcing `slot_group`).
            expand_layer_edits(
                survivor,
                space.uniques,
                &survivor.selected_uniques,
                2,
                round,
                layer_per_surv.min(6),
                &mut raw_batch,
                &mut seen_hashes,
                |st, v| st.selected_uniques = v,
            );
        }

        // 4b. Bounded distinct-slot unique-pair sweep on round 0 (up to `cfg.max_unique_pairs`).
        if round == 0 && cfg.max_unique_pairs > 0 && space.uniques.len() >= 2 {
            if let Some(seed_state) = beam.first() {
                let mut pairs_emitted = 0usize;
                'pair_outer: for i in 0..space.uniques.len() {
                    if i >= u16::MAX as usize {
                        break;
                    }
                    let grp_i = space.uniques[i].slot_group;
                    for j in (i + 1)..space.uniques.len() {
                        if pairs_emitted >= cfg.max_unique_pairs {
                            break 'pair_outer;
                        }
                        if j >= u16::MAX as usize {
                            break;
                        }
                        if space.uniques[j].slot_group == grp_i {
                            continue;
                        }
                        let mut next_state = seed_state.clone();
                        next_state.selected_uniques = vec![i as u16, j as u16];
                        push_candidate_dedup(&mut raw_batch, &mut seen_hashes, next_state);
                        pairs_emitted += 1;
                    }
                }
            }
        }

        if raw_batch.is_empty() {
            break;
        }

        // Evaluate all merged deltas through `poe2_moddb::eval_delta`.
        valid_batch.clear();
        stats_batch.clear();
        for mut cand in raw_batch.drain(..) {
            let delta = compose_state_delta(&initial_sorted, &cand, space, &node_lut);
            let raw_stats = eval_stats_from_snapshot(snap, &delta, &mut dscratch);
            evals_calcs += 1;
            if raw_stats.needs_oracle {
                oracle_traps += 1;
                continue;
            }
            let stats = apply_verified_rules(&raw_stats, &cfg.verified_rules);
            cand.stats = stats;
            stats_batch.push(stats);
            valid_batch.push(cand);
        }

        if valid_batch.is_empty() {
            break;
        }

        // Score the entire flat candidate batch in ONE provider call (GPU megabatch-ready!).
        sim_batch.resize(valid_batch.len(), SimMetrics::default());
        score_batch_with_fallback(
            provider,
            &mut cpu_fallback,
            &stats_batch,
            cfg,
            &mut sim_batch,
        );
        evals_sim += valid_batch.len() as u64;

        for (i, cand) in valid_batch.iter_mut().enumerate() {
            let mut m = sim_batch[i];
            let f = compute_real_combat_fitness(&cand.stats, &m, cfg.playstyle);
            m.sim_fitness = f;
            cand.sim = m;
            cand.fitness = f;
        }

        let mut merged_pool = Vec::with_capacity(beam.len() + valid_batch.len());
        merged_pool.extend(beam.into_iter());
        merged_pool.extend(valid_batch.drain(..));
        beam = select_coupled_beam(merged_pool, beam_k, cfg.diversity_fraction);
    }

    let best_fitness = beam.first().map(|s| s.fitness).unwrap_or(base_fitness);
    let best_map_survival = beam
        .first()
        .map(|s| s.sim.map_survival_rate)
        .unwrap_or(baseline_map_survival);

    SearchReport {
        best_states: beam,
        evals_calcs,
        evals_sim,
        oracle_traps,
        baseline_fitness: base_fitness,
        best_fitness,
        baseline_map_survival,
        best_map_survival,
    }
}

/// Run coupled multi-layer beam search using exact CPU `poe2_sim` MT19937 combat simulation.
pub fn run_coupled_beam(
    snap: &BuildSnapshot,
    space: &CoupledSearchSpace<'_>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
) -> SearchReport {
    let mut cpu = CpuSimScoreProvider {
        base_boss,
        base_map,
        map_packs,
        verified_rules: VerifiedRulesConfig::default(), // applied once before batching in run_coupled_beam_with_provider
    };
    run_coupled_beam_with_provider(snap, space, base_boss, base_map, map_packs, cfg, &mut cpu)
}
