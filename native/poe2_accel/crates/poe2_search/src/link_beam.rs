//! Upgrade #5: Beam-width-8 combinatorial 5-link support search.
//!
//! Searches legal mutually-exclusive `SupportGem` combinations (`slot_group` = `gemFamily`)
//! directly through `poe2_moddb` delta composition and real `poe2_sim` combat fitness,
//! capturing non-linear support interactions (`CritChance + CritMult`, speed vs mana drain,
//! etc.) that greedy 1-at-a-time selection misses.

use alloc::vec::Vec;
use core::cmp::Ordering;
use poe2_moddb::{BuildSnapshot, CandidateDelta, DeltaScratch};
use poe2_sim::{BossTrialParams, MapPlanPackC, MapRunParams};

use crate::combat_fitness::{compute_real_combat_fitness, run_real_combat_sim};
use crate::types::{CandidateEdit, EvalStats, SearchConfig, SimMetrics};
use crate::{eval_stats_from_snapshot, hash_usize_sorted, merge_deltas};

/// A single evaluated support-gem link combination.
#[derive(Clone, Debug)]
pub struct LinkSelection {
    pub selected_indices: Vec<usize>,
    pub selected_ids: Vec<u32>,
    pub stats: EvalStats,
    pub sim: SimMetrics,
    pub fitness: f64,
    pub state_hash: u64,
}

/// Output summary of `search_support_links`.
#[derive(Clone, Debug, Default)]
pub struct LinkBeamResult {
    pub selections: Vec<LinkSelection>,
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

#[allow(clippy::too_many_arguments)]
fn eval_link_combo(
    snap: &BuildSnapshot,
    supports: &[CandidateEdit],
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
) -> Option<LinkSelection> {
    let mut parts: Vec<&CandidateDelta> = Vec::with_capacity(indices_sorted.len() + 1);
    if let Some(bd) = base_delta {
        parts.push(bd);
    }
    let mut selected_ids = Vec::with_capacity(indices_sorted.len());
    for &idx in indices_sorted {
        parts.push(&supports[idx].delta);
        selected_ids.push(supports[idx].id);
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
    Some(LinkSelection {
        selected_indices: indices_sorted.to_vec(),
        selected_ids,
        stats,
        sim,
        fitness,
        state_hash,
    })
}

fn select_beam_with_diversity(
    mut candidates: Vec<LinkSelection>,
    beam_width: usize,
    diversity_fraction: f64,
) -> Vec<LinkSelection> {
    let k = beam_width.max(1);
    if candidates.len() <= k {
        candidates.sort_by(|a, b| {
            cmp_f64_desc(a.fitness, b.fitness)
                .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
                .then_with(|| a.state_hash.cmp(&b.state_hash))
        });
        return candidates;
    }
    candidates.sort_by(|a, b| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    });
    let div_slots = if k >= 4 {
        ((k as f64) * diversity_fraction.clamp(0.0, 0.5)) as usize
    } else {
        0
    };
    let primary_slots = k.saturating_sub(div_slots);

    let mut chosen: Vec<LinkSelection> = Vec::with_capacity(k);
    let mut chosen_hashes: Vec<u64> = Vec::with_capacity(k);
    for c in candidates.iter().take(primary_slots) {
        chosen_hashes.push(c.state_hash);
        chosen.push(c.clone());
    }

    if div_slots > 0 {
        let mut by_div: Vec<&LinkSelection> = candidates.iter().skip(primary_slots).collect();
        // Reserve diversity slots for higher survival / mana uptime so synergistic utility gems survive.
        by_div.sort_by(|a, b| {
            cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate)
                .then_with(|| cmp_f64_desc(a.sim.mana_uptime, b.sim.mana_uptime))
                .then_with(|| cmp_f64_desc(a.fitness, b.fitness))
                .then_with(|| a.state_hash.cmp(&b.state_hash))
        });
        for c in by_div {
            if chosen.len() >= k {
                break;
            }
            if !chosen_hashes.contains(&c.state_hash) {
                chosen_hashes.push(c.state_hash);
                chosen.push(c.clone());
            }
        }
    }

    chosen.sort_by(|a, b| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    });
    chosen
}

/// Combinatorial beam search over legal `SupportGem` edits selecting up to `cfg.link_slots`
/// mutually exclusive gems (enforcing distinct `slot_group` = `gemFamily`).
#[allow(clippy::too_many_arguments)]
pub fn search_support_links(
    snap: &BuildSnapshot,
    supports: &[CandidateEdit],
    base_delta: Option<&CandidateDelta>,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    cfg: &SearchConfig,
) -> LinkBeamResult {
    let mut dscratch = DeltaScratch::default();
    let mut evals_calcs = 0u64;
    let mut evals_sim = 0u64;
    let mut oracle_traps = 0u64;

    let base_sel = eval_link_combo(
        snap,
        supports,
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
    let baseline_fitness = base_sel.as_ref().map(|s| s.fitness).unwrap_or(-1e6);
    let mut beam: Vec<LinkSelection> = match base_sel {
        Some(s) => alloc::vec![s],
        None => alloc::vec![],
    };

    let beam_width = cfg.beam_width.max(1);
    let max_slots = cfg.link_slots.min(supports.len());
    let mut all_best: Vec<LinkSelection> = beam.clone();

    for _depth in 0..max_slots {
        let mut seen: Vec<u64> = Vec::new();
        let mut next_level: Vec<LinkSelection> = Vec::new();

        for cur in &beam {
            for i in 0..supports.len() {
                let grp = supports[i].slot_group;
                if cur.selected_indices.contains(&i)
                    || cur
                        .selected_indices
                        .iter()
                        .any(|&ex| supports[ex].slot_group == grp)
                {
                    continue;
                }
                let mut combo = cur.selected_indices.clone();
                combo.push(i);
                combo.sort_unstable();
                let h = hash_usize_sorted(&combo);
                if seen.contains(&h) {
                    continue;
                }
                seen.push(h);
                if let Some(sel) = eval_link_combo(
                    snap,
                    supports,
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
                    next_level.push(sel);
                }
            }
        }

        if next_level.is_empty() {
            break;
        }
        beam = select_beam_with_diversity(next_level, beam_width, cfg.diversity_fraction);
        for b in &beam {
            if !all_best.iter().any(|x| x.state_hash == b.state_hash) {
                all_best.push(b.clone());
            }
        }
    }

    // Prefer full-depth best states, while keeping any higher-fitness shorter link if adding a support hurt.
    all_best.sort_by(|a, b| {
        cmp_f64_desc(a.fitness, b.fitness)
            .then_with(|| cmp_f64_desc(a.sim.map_survival_rate, b.sim.map_survival_rate))
            .then_with(|| a.state_hash.cmp(&b.state_hash))
    });
    let best_fitness = all_best
        .first()
        .map(|s| s.fitness)
        .unwrap_or(baseline_fitness);

    LinkBeamResult {
        selections: all_best,
        evals_calcs,
        evals_sim,
        oracle_traps,
        baseline_fitness,
        best_fitness,
    }
}
