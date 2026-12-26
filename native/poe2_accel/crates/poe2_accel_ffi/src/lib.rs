//! C-ABI `cdylib` host crate wrapping the WASM-clean `#![no_std]` core crates:
//! - `poe2_graph`: flat-CSR passive tree solver (`exchange_path`, `exchange_main_set_path`, `solve_mwcs_steiner`)
//! - `poe2_sim`: bit-exact CPython 3.12 MT19937 + Kernel A/B/C + parallel full-suite runners + SIMD batch
//! - `poe2_moddb`: L1-resident incremental delta engine + `CompiledBuildDag` (AVX-512F / AVX2+FMA / scalar)
//!
//! No `-C target-cpu=native` required: a single binary runs on any x64/ARM64 machine
//! with runtime CPUID + OSXSAVE + XCR0 dispatch.

use std::ffi::CStr;
use std::os::raw::c_char;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;
use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};

pub mod funnel_ffi;
pub mod patchdata_ffi;

use poe2_graph::{CsrGraph, GraphScratch};
use poe2_moddb::{
    eval_delta, ActorKind, BaselineOutputs, BuildSnapshot, CandidateDelta, CompiledBuildDag,
    ConversionMatrix, DeltaScratch, EvalContext, EvalStatus, Mod, ModDB, ModTag, SkillMeta,
    DAG_OUT_COUNT, DAG_PARAM_COUNT,
};
use poe2_sim::{
    aggregate_boss_results, aggregate_map_results, batch_mitigation_eval_dispatch,
    boss_trial_loop, detect_cpu_features, fill_philox_f32, hit_and_burn,
    map_run_packs_and_rares, sim_boss_suite_item_with_script, sim_map_suite_item_with_script,
    uses_to_kill, whole_uses, BossScriptC, BossTrialParams, BossTrialResult, MTState, MapPlanC,
    MapPlanPackC, MapRunParams, MapRunResult, MapSuiteAggregate, MapSuiteItemResult,
    MitigationCurve,
};

pub const ABI_VERSION: u32 = 1;

static CONFIGURED_THREADS: AtomicU32 = AtomicU32::new(0);

#[inline]
fn resolve_threads(requested: u32) -> usize {
    if requested > 0 {
        return requested.clamp(1, 64) as usize;
    }
    let cfg = CONFIGURED_THREADS.load(Ordering::Relaxed);
    if cfg > 0 {
        return cfg.clamp(1, 64) as usize;
    }
    std::thread::available_parallelism()
        .map(|n| n.get().clamp(1, 16))
        .unwrap_or(1)
}

/// Deterministic atomic work-stealing parallel-for using `std::thread::scope`.
/// Zero external crates, exact thread count control, zero idle spin.
fn parallel_for<F>(count: usize, requested_threads: u32, f: F)
where
    F: Fn(usize) + Sync,
{
    if count <= 1 {
        if count == 1 {
            f(0);
        }
        return;
    }
    let n_threads = resolve_threads(requested_threads).min(count);
    if n_threads <= 1 {
        for i in 0..count {
            f(i);
        }
        return;
    }
    let next = AtomicUsize::new(0);
    std::thread::scope(|scope| {
        for _ in 0..n_threads {
            let next_ref = &next;
            let f_ref = &f;
            scope.spawn(move || loop {
                let idx = next_ref.fetch_add(1, Ordering::Relaxed);
                if idx >= count {
                    break;
                }
                f_ref(idx);
            });
        }
    });
}

// =========================================================================
// Runtime / Diagnostics
// =========================================================================

#[no_mangle]
pub extern "C" fn poe2_accel_abi_version() -> u32 {
    ABI_VERSION
}

#[no_mangle]
pub extern "C" fn poe2_accel_cpu_features() -> u32 {
    let mut feat = detect_cpu_features();
    #[cfg(target_arch = "x86_64")]
    {
        if !std::is_x86_feature_detected!("avx512f") {
            feat &= !poe2_sim::CPU_AVX512F;
        }
        if !std::is_x86_feature_detected!("avx2") {
            feat &= !poe2_sim::CPU_AVX2;
        }
        if !std::is_x86_feature_detected!("fma") {
            feat &= !poe2_sim::CPU_FMA;
        }
    }
    feat
}

#[no_mangle]
pub extern "C" fn poe2_accel_set_threads(n: u32) -> u32 {
    let clamped = if n == 0 { 0 } else { n.clamp(1, 64) };
    CONFIGURED_THREADS.store(clamped, Ordering::Relaxed);
    resolve_threads(0) as u32
}

#[no_mangle]
pub extern "C" fn poe2_accel_get_threads() -> u32 {
    resolve_threads(0) as u32
}

#[no_mangle]
pub extern "C" fn poe2_accel_moddb_simd_tier() -> u8 {
    poe2_moddb::detect_simd_tier() as u8
}

// =========================================================================
// poe2_graph C-ABI
// =========================================================================

pub struct GraphHandle {
    graph: CsrGraph,
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_create(
    node_ids: *const u32,
    n_nodes: u32,
    offsets: *const u32,
    neighbors: *const u32,
    n_neighbors: u32,
    flags: *const u16,
    stats_len: *const u8,
    unlock_offsets: *const u32,
    unlock_deps: *const u32,
    n_unlock_deps: u32,
) -> *mut GraphHandle {
    catch_unwind(AssertUnwindSafe(|| {
        let n = n_nodes as usize;
        if n == 0 || node_ids.is_null() || offsets.is_null() || flags.is_null() || stats_len.is_null() {
            return std::ptr::null_mut();
        }
        let ids = slice::from_raw_parts(node_ids, n).to_vec();
        let offs = slice::from_raw_parts(offsets, n + 1).to_vec();
        let neighs = if n_neighbors > 0 && !neighbors.is_null() {
            slice::from_raw_parts(neighbors, n_neighbors as usize).to_vec()
        } else {
            Vec::new()
        };
        let flgs = slice::from_raw_parts(flags, n).to_vec();
        let slens = slice::from_raw_parts(stats_len, n).to_vec();
        let u_offs = if !unlock_offsets.is_null() {
            slice::from_raw_parts(unlock_offsets, n + 1).to_vec()
        } else {
            vec![0u32; n + 1]
        };
        let u_deps = if n_unlock_deps > 0 && !unlock_deps.is_null() {
            slice::from_raw_parts(unlock_deps, n_unlock_deps as usize).to_vec()
        } else {
            Vec::new()
        };
        match CsrGraph::from_raw(ids, offs, neighs, flgs, slens, u_offs, u_deps) {
            Ok(graph) => Box::into_raw(Box::new(GraphHandle { graph })),
            Err(_) => std::ptr::null_mut(),
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_free(handle: *mut GraphHandle) {
    if !handle.is_null() {
        let _ = Box::from_raw(handle);
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_len(handle: *const GraphHandle) -> u32 {
    if handle.is_null() {
        return 0;
    }
    (*handle).graph.len() as u32
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_bfs_distances(
    handle: *const GraphHandle,
    sources: *const u32,
    n_sources: u32,
    cutoff: i32,
    out_dists: *mut i32,
    out_len: u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || out_dists.is_null() {
            return -1;
        }
        let g = &(*handle).graph;
        if (out_len as usize) < g.len() {
            return -2;
        }
        let srcs = if n_sources > 0 && !sources.is_null() {
            slice::from_raw_parts(sources, n_sources as usize)
        } else {
            &[]
        };
        let cut = if cutoff >= 0 { Some(cutoff as u32) } else { None };
        let mut scratch = GraphScratch::with_capacity(g.len());
        let dists = g.bfs_distances(srcs, cut, None, &mut scratch);
        slice::from_raw_parts_mut(out_dists, g.len()).copy_from_slice(&dists);
        g.len() as i32
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_bfs_distances_ids(
    handle: *const GraphHandle,
    sources: *const u32,
    n_sources: u32,
    cutoff: i32,
    out_ids: *mut u32,
    out_dists: *mut i32,
    out_cap: u32,
    out_count: *mut u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || out_ids.is_null() || out_dists.is_null() || out_count.is_null() {
            return -1;
        }
        let g = &(*handle).graph;
        let srcs = if n_sources > 0 && !sources.is_null() {
            slice::from_raw_parts(sources, n_sources as usize)
        } else {
            &[]
        };
        let cut = if cutoff >= 0 { Some(cutoff as u32) } else { None };
        let mut scratch = GraphScratch::with_capacity(g.len());
        let dists = g.bfs_distances(srcs, cut, None, &mut scratch);
        let ids_buf = slice::from_raw_parts_mut(out_ids, out_cap as usize);
        let dists_buf = slice::from_raw_parts_mut(out_dists, out_cap as usize);
        let mut k = 0usize;
        for (idx, &d) in dists.iter().enumerate() {
            if d >= 0 {
                if k >= out_cap as usize {
                    return -2;
                }
                ids_buf[k] = g.node_id(idx as u32);
                dists_buf[k] = d;
                k += 1;
            }
        }
        *out_count = k as u32;
        0
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_check_connectivity(
    handle: *const GraphHandle,
    used_ids: *const u32,
    n_used: u32,
    bind_ids: *const u32,
    bind_sets: *const u8,
    n_bind: u32,
    root_id: u32,
    out_connected4: *mut u8,
    out_branch4: *mut u32,
    out_active4: *mut u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || out_connected4.is_null() || out_branch4.is_null() || out_active4.is_null() {
            return -1;
        }
        let g = &(*handle).graph;
        let used = if n_used > 0 && !used_ids.is_null() {
            slice::from_raw_parts(used_ids, n_used as usize)
        } else {
            &[]
        };
        let mut bindings = Vec::with_capacity(n_bind as usize);
        if n_bind > 0 && !bind_ids.is_null() && !bind_sets.is_null() {
            let bids = slice::from_raw_parts(bind_ids, n_bind as usize);
            let bsets = slice::from_raw_parts(bind_sets, n_bind as usize);
            for i in 0..bids.len() {
                bindings.push((bids[i], bsets[i]));
            }
        }
        let mut scratch = GraphScratch::with_capacity(g.len());
        let rep = g.check_tree_connectivity(used, &bindings, root_id, &mut scratch);
        let oc = slice::from_raw_parts_mut(out_connected4, 4);
        let ob = slice::from_raw_parts_mut(out_branch4, 4);
        let oa = slice::from_raw_parts_mut(out_active4, 4);
        for i in 0..4 {
            oc[i] = u8::from(rep.sets[i].connected);
            ob[i] = rep.sets[i].branch_count as u32;
            oa[i] = rep.sets[i].active_count as u32;
        }
        if rep.is_all_connected() { 1 } else { 0 }
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_exchange_path(
    handle: *const GraphHandle,
    used_ids: *const u32,
    n_used: u32,
    bound_ids: *const u32,
    n_bound: u32,
    root_id: u32,
    target_id: u32,
    locked_ids: *const u32,
    n_locked: u32,
    budget: u32,
    largest_branch: u32,
    max_hops: i32,
    val_ids: *const u32,
    val_scores: *const f64,
    n_vals: u32,
    out_added: *mut u32,
    added_cap: u32,
    out_added_len: *mut u32,
    out_removed: *mut u32,
    removed_cap: u32,
    out_removed_len: *mut u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || out_added_len.is_null() || out_removed_len.is_null() {
            return -1;
        }
        let g = &(*handle).graph;
        let used = if n_used > 0 && !used_ids.is_null() {
            slice::from_raw_parts(used_ids, n_used as usize)
        } else {
            &[]
        };
        let bound = if n_bound > 0 && !bound_ids.is_null() {
            slice::from_raw_parts(bound_ids, n_bound as usize)
        } else {
            &[]
        };
        let locked = if n_locked > 0 && !locked_ids.is_null() {
            slice::from_raw_parts(locked_ids, n_locked as usize)
        } else {
            &[]
        };
        let hops = if max_hops >= 0 { Some(max_hops as u32) } else { None };
        let vals_vec = if n_vals > 0 && !val_ids.is_null() && !val_scores.is_null() {
            let mut v = vec![0.0_f64; g.len()];
            let vids = slice::from_raw_parts(val_ids, n_vals as usize);
            let vscores = slice::from_raw_parts(val_scores, n_vals as usize);
            for i in 0..vids.len() {
                if let Some(idx) = g.idx_of(vids[i]) {
                    v[idx as usize] = vscores[i];
                }
            }
            Some(v)
        } else {
            None
        };
        let mut scratch = GraphScratch::with_capacity(g.len());
        match g.exchange_path(
            used,
            bound,
            root_id,
            target_id,
            locked,
            budget as usize,
            largest_branch as usize,
            hops,
            vals_vec.as_deref(),
            &mut scratch,
        ) {
            None => 0,
            Some(res) => {
                *out_added_len = res.added.len() as u32;
                *out_removed_len = res.removed.len() as u32;
                if res.added.len() > added_cap as usize || res.removed.len() > removed_cap as usize {
                    return -2;
                }
                if !res.added.is_empty() && !out_added.is_null() {
                    slice::from_raw_parts_mut(out_added, res.added.len()).copy_from_slice(&res.added);
                }
                if !res.removed.is_empty() && !out_removed.is_null() {
                    slice::from_raw_parts_mut(out_removed, res.removed.len()).copy_from_slice(&res.removed);
                }
                1
            }
        }
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_exchange_main_set_path(
    handle: *const GraphHandle,
    used_ids: *const u32,
    n_used: u32,
    bind_ids: *const u32,
    bind_sets: *const u8,
    n_bind: u32,
    root_id: u32,
    target_id: u32,
    locked_ids: *const u32,
    n_locked: u32,
    budget: u32,
    weapon_set_cap: u32,
    max_hops: i32,
    out_added: *mut u32,
    added_cap: u32,
    out_added_len: *mut u32,
    out_removed: *mut u32,
    removed_cap: u32,
    out_removed_len: *mut u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || out_added_len.is_null() || out_removed_len.is_null() {
            return -1;
        }
        let g = &(*handle).graph;
        let used = if n_used > 0 && !used_ids.is_null() {
            slice::from_raw_parts(used_ids, n_used as usize)
        } else {
            &[]
        };
        let mut bindings = Vec::with_capacity(n_bind as usize);
        if n_bind > 0 && !bind_ids.is_null() && !bind_sets.is_null() {
            let bids = slice::from_raw_parts(bind_ids, n_bind as usize);
            let bsets = slice::from_raw_parts(bind_sets, n_bind as usize);
            for i in 0..bids.len() {
                bindings.push((bids[i], bsets[i]));
            }
        }
        let locked = if n_locked > 0 && !locked_ids.is_null() {
            slice::from_raw_parts(locked_ids, n_locked as usize)
        } else {
            &[]
        };
        let hops = if max_hops >= 0 { Some(max_hops as u32) } else { None };
        let mut scratch = GraphScratch::with_capacity(g.len());
        match g.exchange_main_set_path(
            used,
            &bindings,
            root_id,
            target_id,
            locked,
            budget as usize,
            weapon_set_cap as usize,
            hops,
            &mut scratch,
        ) {
            None => 0,
            Some(res) => {
                *out_added_len = res.added.len() as u32;
                *out_removed_len = res.removed.len() as u32;
                if res.added.len() > added_cap as usize || res.removed.len() > removed_cap as usize {
                    return -2;
                }
                if !res.added.is_empty() && !out_added.is_null() {
                    slice::from_raw_parts_mut(out_added, res.added.len()).copy_from_slice(&res.added);
                }
                if !res.removed.is_empty() && !out_removed.is_null() {
                    slice::from_raw_parts_mut(out_removed, res.removed.len()).copy_from_slice(&res.removed);
                }
                1
            }
        }
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_graph_solve_mwcs_steiner(
    handle: *const GraphHandle,
    root_id: u32,
    max_passives: u32,
    weight_ids: *const u32,
    weight_vals: *const f64,
    n_weights: u32,
    protected_ids: *const u32,
    n_prot: u32,
    max_hop: u32,
    two_opt_rounds: u32,
    allowed_ids: *const u32,
    n_allowed: u32,
    out_nodes: *mut u32,
    nodes_cap: u32,
    out_nodes_len: *mut u32,
    out_total_weight: *mut f64,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || out_nodes_len.is_null() || out_total_weight.is_null() {
            return -1;
        }
        let g = &(*handle).graph;
        let mut weights = vec![0.0_f64; g.len()];
        if n_weights > 0 && !weight_ids.is_null() && !weight_vals.is_null() {
            let wids = slice::from_raw_parts(weight_ids, n_weights as usize);
            let wvs = slice::from_raw_parts(weight_vals, n_weights as usize);
            for i in 0..wids.len() {
                if let Some(idx) = g.idx_of(wids[i]) {
                    weights[idx as usize] = wvs[i];
                }
            }
        }
        let prot = if n_prot > 0 && !protected_ids.is_null() {
            slice::from_raw_parts(protected_ids, n_prot as usize)
        } else {
            &[]
        };
        let allowed_mask = if n_allowed > 0 && !allowed_ids.is_null() {
            let words = (g.len() + 63) / 64;
            let mut mask = vec![0u64; words];
            let aids = slice::from_raw_parts(allowed_ids, n_allowed as usize);
            for &nid in aids {
                if let Some(idx) = g.idx_of(nid) {
                    mask[(idx as usize) >> 6] |= 1u64 << (idx & 63);
                }
            }
            Some(mask)
        } else {
            None
        };
        let mut scratch = GraphScratch::with_capacity(g.len());
        let res = g.solve_mwcs_steiner(
            root_id,
            max_passives as usize,
            &weights,
            prot,
            max_hop as usize,
            two_opt_rounds as usize,
            allowed_mask.as_deref(),
            &mut scratch,
        );
        *out_nodes_len = res.nodes.len() as u32;
        *out_total_weight = res.total_weight;
        if res.nodes.len() > nodes_cap as usize {
            return -2;
        }
        if !res.nodes.is_empty() && !out_nodes.is_null() {
            slice::from_raw_parts_mut(out_nodes, res.nodes.len()).copy_from_slice(&res.nodes);
        }
        0
    }))
    .unwrap_or(-1)
}

// =========================================================================
// poe2_sim C-ABI
// =========================================================================

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_mt_seed_int64(s: *mut MTState, seed: i64) {
    if !s.is_null() {
        (*s).seed_int64(seed);
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_mt_random(s: *mut MTState) -> f64 {
    if s.is_null() { return 0.0; }
    (*s).random()
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_mt_uniform(s: *mut MTState, a: f64, b: f64) -> f64 {
    if s.is_null() { return a; }
    (*s).uniform(a, b)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_mt_randbelow(s: *mut MTState, n: u32) -> u32 {
    if s.is_null() || n == 0 { return 0; }
    (*s).randbelow(n)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_mt_fill_random(s: *mut MTState, out: *mut f64, n: i32) {
    if s.is_null() || out.is_null() || n <= 0 { return; }
    (*s).fill_random(slice::from_raw_parts_mut(out, n as usize));
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_philox_fill_f32(
    seed: u64,
    counter_start: u64,
    out: *mut f32,
    n: usize,
) {
    if out.is_null() || n == 0 { return; }
    fill_philox_f32(seed, counter_start, slice::from_raw_parts_mut(out, n));
}

#[no_mangle]
pub extern "C" fn poe2_sim_uses_to_kill(
    life: f64,
    crit: f64,
    bonus: f64,
    rolls: i32,
) -> f64 {
    uses_to_kill(life, crit, bonus, rolls)
}

#[no_mangle]
pub extern "C" fn poe2_sim_whole_uses(
    first: f64,
    use_s: f64,
    life: f64,
    hit: f64,
    reaches: f64,
    runs: i32,
    crit: f64,
    bonus: f64,
    rolls: i32,
) -> f64 {
    whole_uses(first, use_s, life, hit, reaches, runs != 0, crit, bonus, rolls)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_hit_and_burn(
    first: f64,
    use_s: f64,
    life: f64,
    hit: f64,
    burns: *const f64,
    n_burns: usize,
    lasts: f64,
    reaches: f64,
    least: f64,
    crit_chance: f64,
    crit_bonus: f64,
    crit_rolls: i32,
    out_best: *mut f64,
    out_attack: *mut f64,
) -> i32 {
    if burns.is_null() || n_burns == 0 || out_best.is_null() || out_attack.is_null() {
        return -1;
    }
    match hit_and_burn(
        first,
        use_s,
        life,
        hit,
        slice::from_raw_parts(burns, n_burns),
        lasts,
        reaches,
        least,
        crit_chance,
        crit_bonus,
        crit_rolls,
    ) {
        Some((b, a)) => {
            *out_best = b;
            *out_attack = a;
            0
        }
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_boss_trial_loop(
    params: *const BossTrialParams,
    script: *const BossScriptC,
    rng: *mut MTState,
    use_rng: *mut MTState,
    out: *mut BossTrialResult,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if params.is_null() || rng.is_null() || out.is_null() {
            return -1;
        }
        let sc = if script.is_null() { None } else { Some(&*script) };
        let urng = if use_rng.is_null() { None } else { Some(&mut *use_rng) };
        boss_trial_loop(&*params, sc, &mut *rng, urng, &mut *out)
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_map_run_packs_and_rares(
    params: *const MapRunParams,
    plan_packs: *const MapPlanPackC,
    n_plan_packs: i32,
    rng: *mut MTState,
    out: *mut MapRunResult,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if params.is_null() || rng.is_null() || out.is_null() {
            return -1;
        }
        let packs = if n_plan_packs > 0 && !plan_packs.is_null() {
            slice::from_raw_parts(plan_packs, n_plan_packs as usize)
        } else {
            &[]
        };
        map_run_packs_and_rares(&*params, packs, &mut *rng, &mut *out)
    }))
    .unwrap_or(-1)
}

/// Parallel deterministic batch runner for Pinnacle/boss suite items.
/// Each item runs with its own deterministic `seeds[i]`, producing bit-identical
/// results regardless of `n_threads`.
#[no_mangle]
pub unsafe extern "C" fn poe2_sim_boss_suite_batch(
    params: *const BossTrialParams,
    scripts: *const BossScriptC,
    has_scripts: u8,
    seeds: *const i64,
    n_items: u32,
    out_results: *mut BossTrialResult,
    out_agg: *mut BossTrialResult,
    n_threads: u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let n = n_items as usize;
        if n == 0 || params.is_null() || seeds.is_null() || out_results.is_null() {
            return -1;
        }
        let params_s = slice::from_raw_parts(params, n);
        let seeds_s = slice::from_raw_parts(seeds, n);
        let scripts_s = if has_scripts != 0 && !scripts.is_null() {
            Some(slice::from_raw_parts(scripts, n))
        } else {
            None
        };
        let mut results = vec![BossTrialResult::default(); n];
        // SAFETY: each index `i` writes exclusively to `results[i]`.
        let res_ptr = results.as_mut_ptr() as usize;
        parallel_for(n, n_threads, |i| {
            let slot = &mut *(res_ptr as *mut BossTrialResult).add(i);
            let sc = scripts_s.map(|s| &s[i]);
            let _ = sim_boss_suite_item_with_script(&params_s[i], sc, seeds_s[i], slot);
        });
        slice::from_raw_parts_mut(out_results, n).copy_from_slice(&results);
        if !out_agg.is_null() {
            *out_agg = aggregate_boss_results(&results);
        }
        0
    }))
    .unwrap_or(-1)
}

/// Parallel deterministic full-suite runner for map packs + rares + optional map boss.
#[no_mangle]
pub unsafe extern "C" fn poe2_sim_map_suite_batch(
    base_params: *const MapRunParams,
    packs_flat: *const MapPlanPackC,
    n_packs_flat: u32,
    pack_offsets: *const u32,
    boss_params: *const BossTrialParams,
    boss_script: *const BossScriptC,
    seeds: *const i64,
    n_items: u32,
    out_items: *mut MapSuiteItemResult,
    out_agg: *mut MapSuiteAggregate,
    n_threads: u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let n = n_items as usize;
        if n == 0 || base_params.is_null() || pack_offsets.is_null() || seeds.is_null() || out_items.is_null() {
            return -1;
        }
        let base = &*base_params;
        let all_packs = if n_packs_flat > 0 && !packs_flat.is_null() {
            slice::from_raw_parts(packs_flat, n_packs_flat as usize)
        } else {
            &[]
        };
        let offs = slice::from_raw_parts(pack_offsets, n + 1);
        let bp = if boss_params.is_null() { None } else { Some(&*boss_params) };
        let bs = if boss_script.is_null() { None } else { Some(&*boss_script) };
        let seeds_s = slice::from_raw_parts(seeds, n);

        let mut results = vec![MapSuiteItemResult::default(); n];
        let res_ptr = results.as_mut_ptr() as usize;
        parallel_for(n, n_threads, |i| {
            let start = offs[i] as usize;
            let end = offs[i + 1] as usize;
            let slice_packs = if start <= end && end <= all_packs.len() {
                &all_packs[start..end]
            } else {
                &[]
            };
            let plan = MapPlanC { packs: slice_packs };
            let slot = &mut *(res_ptr as *mut MapSuiteItemResult).add(i);
            *slot = sim_map_suite_item_with_script(base, &plan, bp, bs, seeds_s[i]);
        });
        slice::from_raw_parts_mut(out_items, n).copy_from_slice(&results);
        if !out_agg.is_null() {
            *out_agg = aggregate_map_results(&results);
        }
        0
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_sim_batch_mitigation_eval(
    hits: *const f64,
    n_hits: usize,
    curve: *const MitigationCurve,
    out: *mut f64,
) -> i32 {
    if hits.is_null() || curve.is_null() || out.is_null() {
        return -1;
    }
    let feat = poe2_accel_cpu_features();
    batch_mitigation_eval_dispatch(
        slice::from_raw_parts(hits, n_hits),
        &*curve,
        slice::from_raw_parts_mut(out, n_hits),
        feat,
    );
    0
}

// =========================================================================
// poe2_moddb & arch6_dag C-ABI
// =========================================================================

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CModTag {
    pub kind: u8,
    pub actor: u8,
    pub neg: u8,
    pub flag_a: u8, // upper / floor / has_limit bit0 | limit_total bit1 | invert bit2 | equals bit3
    pub stat_id: u16,
    pub aux_u16: u16, // threshold_stat or skill_type
    pub var: u32,
    pub aux_u32: u32,
    pub p0: f64, // div / threshold / percent / limit
    pub p1: f64, // limit / threshold_percent
    pub p2: f64, // base
    pub flags_u64: u64,
}

fn actor_from_u8(v: u8) -> ActorKind {
    match v {
        0 => ActorKind::SelfActor,
        1 => ActorKind::Player,
        2 => ActorKind::Enemy,
        3 => ActorKind::Parent,
        _ => ActorKind::Unknown,
    }
}

fn ctag_to_modtag(t: &CModTag) -> ModTag {
    let actor = actor_from_u8(t.actor);
    let neg = t.neg != 0;
    let upper = (t.flag_a & 1) != 0;
    let floor = (t.flag_a & 1) != 0;
    let has_limit = (t.flag_a & 2) != 0;
    let limit_total = (t.flag_a & 4) != 0;
    let invert = (t.flag_a & 8) != 0;
    let equals = (t.flag_a & 16) != 0;
    match t.kind {
        0 => ModTag::Condition { var: t.var, neg },
        1 => ModTag::NotCondition { var: t.var },
        2 => ModTag::ActorCondition { actor, var: t.var, neg },
        3 => ModTag::Multiplier {
            var: t.var,
            actor,
            div: t.p0,
            limit: t.p1,
            has_limit,
            limit_total,
            base: t.p2,
            invert,
        },
        4 => ModTag::MultiplierThreshold {
            var: t.var,
            actor,
            threshold: t.p0,
            upper,
            equals,
        },
        5 => ModTag::PerStat {
            stat_id: t.stat_id,
            actor,
            div: t.p0,
            limit: t.p1,
            has_limit,
            limit_total,
            base: t.p2,
        },
        6 => ModTag::PercentStat {
            stat_id: t.stat_id,
            actor,
            percent: t.p0,
            floor,
            limit: t.p1,
            has_limit,
            limit_total,
            base: t.p2,
        },
        7 => ModTag::StatThreshold {
            stat_id: t.stat_id,
            threshold: t.p0,
            threshold_stat: t.aux_u16,
            threshold_percent: t.p1,
            upper,
        },
        8 => ModTag::SkillFlag { var: t.var, neg },
        9 => ModTag::SkillType { skill_type: t.aux_u16, neg },
        10 => ModTag::ModFlagOr { mod_flags: t.flags_u64 },
        11 => ModTag::KeywordFlagAnd { kw_flags: t.aux_u32 },
        12 => ModTag::Limit { limit: t.p0, neg },
        _ => ModTag::Unsupported { raw_tag: t.aux_u32 },
    }
}

#[repr(C)]
#[derive(Copy, Clone, Debug)]
pub struct CSkillMeta {
    pub main_socket_group: u32,
    pub flags_bits: u32, // b0=atk, b1=spell, b2=melee, b3=proj, b4=area, b5=dot, b6=dw, b7=show_avg, b8=use_full, b9=trig_or_min
    pub full_dps_groups: u32,
    pub active_skill_count: u32,
    pub mod_flags: u64,
    pub kw_flags: u32,
    pub _pad: u32,
    pub base_min: [f64; 5],
    pub base_max: [f64; 5],
    pub summed_min: [f64; 5],
    pub summed_max: [f64; 5],
    pub hit_avg: [f64; 5],
    pub base_multiplier: f64,
    pub damage_effectiveness: f64,
    pub base_crit: f64,
    pub crit_chance_cap: f64,
    pub base_time: f64,
    pub action_speed_mod: f64,
    pub dps_multiplier: f64,
    pub quantity_multiplier: f64,
    pub cull_multiplier: f64,
    pub reservation_dps_multiplier: f64,
    pub enemy_evasion: f64,
    pub enemy_accuracy: f64,
    pub enemy_block_chance: f64,
    pub enemy_level: f64,
    pub convert: [f64; 25], // row-major 5x5
    pub remain: [f64; 5],
    pub gain: [f64; 25],
}

#[repr(C)]
#[derive(Copy, Clone, Debug)]
pub struct CBaseline {
    pub str_val: f64,
    pub dex_val: f64,
    pub int_val: f64,
    pub req_str: f64,
    pub req_dex: f64,
    pub req_int: f64,
    pub life: f64,
    pub mana: f64,
    pub energy_shield: f64,
    pub ward: f64,
    pub spirit: f64,
    pub spirit_unreserved: f64,
    pub armour: f64,
    pub evasion: f64,
    pub gear_armour: f64,
    pub gear_evasion: f64,
    pub gear_es: f64,
    pub gear_ward: f64,
    pub block_chance: f64,
    pub block_chance_max: f64,
    pub spell_block_chance: f64,
    pub spell_block_chance_max: f64,
    pub evade_chance: f64,
    pub melee_evade_chance: f64,
    pub projectile_evade_chance: f64,
    pub spell_evade_chance: f64,
    pub spell_projectile_evade_chance: f64,
    pub deflection_rating: f64,
    pub deflect_chance: f64,
    pub deflect_effect: f64,
    pub resist: [f64; 5],
    pub resist_total: [f64; 5],
    pub resist_overcap: [f64; 5],
    pub resist_max: [f64; 5],
    pub total_ehp: f64,
    pub max_hit: [f64; 5],
    pub total_hit_pool: [f64; 5],
    pub taken_hit: [f64; 5],
    pub enemy_damage: [f64; 5],
    pub enemy_damage_mult: [f64; 5],
    pub enemy_pen: [f64; 5],
    pub enemy_overwhelm: [f64; 5],
    pub after_reduction_taken_multi: [f64; 5],
    pub taken_flat: [f64; 5],
    pub es_bypass: [f64; 5],
    pub phys_damage_reduction_max: f64,
    pub phys_flat_dr: f64,
    pub armour_defense: f64,
    pub damage_shift: [f64; 25],
    pub total_enemy_damage_in: f64,
    pub configured_not_hit_chance: f64,
    pub configured_damage_chance: f64,
    pub number_of_damaging_hits: f64,
    pub speed: f64,
    pub hit_speed: f64,
    pub crit_chance: f64,
    pub crit_multiplier: f64,
    pub accuracy: f64,
    pub accuracy_hit_chance: f64,
    pub hit_chance: f64,
    pub average_hit: f64,
    pub average_damage: f64,
    pub total_dps: f64,
    pub total_dot_dps: f64,
    pub combined_dps: f64,
    pub full_dps: f64,
    pub minion_combined_dps: f64,
    pub mana_regen_recovery: f64,
    pub life_regen_recovery: f64,
    pub es_regen_recovery: f64,
    pub mana_cost: f64,
    pub bool_flags: u32, // b0=ci, b1=chaos_not_2x, b2=no_es, b3=ir, b4=mom, b5=reflect, b6=dmg_cat_avg
    pub _pad: u32,
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CDeltaOut {
    pub status: u8,
    pub _pad: [u8; 3],
    pub guard_reasons: u32,
    pub metrics: [f64; 6],
    pub new_dps: f64,
    pub new_ehp: f64,
    pub new_phys_max_hit: f64,
    pub new_ele_max_hit: f64,
    pub new_chaos_max_hit: f64,
    pub new_spirit: f64,
    pub new_mana_regen: f64,
    pub new_life: f64,
    pub new_mana: f64,
    pub new_es: f64,
    pub new_armour: f64,
    pub new_evasion: f64,
    pub new_crit_chance: f64,
    pub new_crit_multiplier: f64,
    pub new_speed: f64,
    pub new_hit_chance: f64,
    pub new_resists: [f64; 5],
}

pub struct SnapshotHandle {
    snap: BuildSnapshot,
    dag: CompiledBuildDag,
}

#[no_mangle]
pub unsafe extern "C" fn poe2_moddb_snapshot_create(
    stat_names_csv: *const c_char,
    player_mods: *const Mod,
    n_player_mods: u32,
    player_tags: *const CModTag,
    n_player_tags: u32,
    skill_mods: *const Mod,
    n_skill_mods: u32,
    skill_tags: *const CModTag,
    n_skill_tags: u32,
    enemy_mods: *const Mod,
    n_enemy_mods: u32,
    enemy_tags: *const CModTag,
    n_enemy_tags: u32,
    player_conds: *const u8,
    n_player_conds: u32,
    enemy_conds: *const u8,
    n_enemy_conds: u32,
    skill_flags: *const u8,
    n_skill_flags: u32,
    skill_types_ids: *const u16,
    n_skill_types_ids: u32,
    player_mults: *const f64,
    n_player_mults: u32,
    enemy_mults: *const f64,
    n_enemy_mults: u32,
    player_stats_vals: *const f64,
    n_player_stats_vals: u32,
    enemy_stats_vals: *const f64,
    n_enemy_stats_vals: u32,
    skill_meta_c: *const CSkillMeta,
    baseline_c: *const CBaseline,
) -> *mut SnapshotHandle {
    catch_unwind(AssertUnwindSafe(|| {
        if stat_names_csv.is_null() || skill_meta_c.is_null() || baseline_c.is_null() {
            return std::ptr::null_mut();
        }
        let names_str = match CStr::from_ptr(stat_names_csv).to_str() {
            Ok(s) => s,
            Err(_) => return std::ptr::null_mut(),
        };
        let stat_names: Vec<String> = if names_str.is_empty() {
            Vec::new()
        } else {
            names_str.split('\n').map(|s| s.to_string()).collect()
        };
        let n_stats = stat_names.len();

        let pmods = if n_player_mods > 0 && !player_mods.is_null() {
            slice::from_raw_parts(player_mods, n_player_mods as usize).to_vec()
        } else { Vec::new() };
        let ptags: Vec<ModTag> = if n_player_tags > 0 && !player_tags.is_null() {
            slice::from_raw_parts(player_tags, n_player_tags as usize).iter().map(ctag_to_modtag).collect()
        } else { Vec::new() };

        let smods = if n_skill_mods > 0 && !skill_mods.is_null() {
            slice::from_raw_parts(skill_mods, n_skill_mods as usize).to_vec()
        } else { Vec::new() };
        let stags: Vec<ModTag> = if n_skill_tags > 0 && !skill_tags.is_null() {
            slice::from_raw_parts(skill_tags, n_skill_tags as usize).iter().map(ctag_to_modtag).collect()
        } else { Vec::new() };

        let emods = if n_enemy_mods > 0 && !enemy_mods.is_null() {
            slice::from_raw_parts(enemy_mods, n_enemy_mods as usize).to_vec()
        } else { Vec::new() };
        let etags: Vec<ModTag> = if n_enemy_tags > 0 && !enemy_tags.is_null() {
            slice::from_raw_parts(enemy_tags, n_enemy_tags as usize).iter().map(ctag_to_modtag).collect()
        } else { Vec::new() };

        let player_db = ModDB::from_mods(n_stats, pmods, ptags, Vec::new(), Vec::new());
        let skill_db = ModDB::from_mods(n_stats, smods, stags, Vec::new(), Vec::new());
        let enemy_db = ModDB::from_mods(n_stats, emods, etags, Vec::new(), Vec::new());

        let sm = &*skill_meta_c;
        let b = &*baseline_c;

        let mut convert = [[0.0_f64; 5]; 5];
        let mut gain = [[0.0_f64; 5]; 5];
        let mut shift = [[0.0_f64; 5]; 5];
        for r in 0..5 {
            for c in 0..5 {
                convert[r][c] = sm.convert[r * 5 + c];
                gain[r][c] = sm.gain[r * 5 + c];
                shift[r][c] = b.damage_shift[r * 5 + c];
            }
        }

        let fb = sm.flags_bits;
        let skill_meta = SkillMeta {
            main_socket_group: sm.main_socket_group,
            skill_name: String::new(),
            is_attack: (fb & (1 << 0)) != 0,
            is_spell: (fb & (1 << 1)) != 0,
            is_melee: (fb & (1 << 2)) != 0,
            is_projectile: (fb & (1 << 3)) != 0,
            is_area: (fb & (1 << 4)) != 0,
            is_dot: (fb & (1 << 5)) != 0,
            is_dual_wielding: (fb & (1 << 6)) != 0,
            show_average: (fb & (1 << 7)) != 0,
            use_full_dps: (fb & (1 << 8)) != 0,
            full_dps_groups: sm.full_dps_groups,
            active_skill_count: sm.active_skill_count,
            has_triggers_or_minions: (fb & (1 << 9)) != 0,
            mod_flags: sm.mod_flags,
            kw_flags: sm.kw_flags,
            base_min: sm.base_min,
            base_max: sm.base_max,
            summed_min: sm.summed_min,
            summed_max: sm.summed_max,
            hit_avg: sm.hit_avg,
            base_multiplier: sm.base_multiplier,
            damage_effectiveness: sm.damage_effectiveness,
            base_crit: sm.base_crit,
            crit_chance_cap: sm.crit_chance_cap,
            base_time: sm.base_time,
            action_speed_mod: sm.action_speed_mod,
            dps_multiplier: sm.dps_multiplier,
            quantity_multiplier: sm.quantity_multiplier,
            cull_multiplier: sm.cull_multiplier,
            reservation_dps_multiplier: sm.reservation_dps_multiplier,
            enemy_evasion: sm.enemy_evasion,
            enemy_accuracy: sm.enemy_accuracy,
            enemy_block_chance: sm.enemy_block_chance,
            enemy_level: sm.enemy_level,
            conversion: ConversionMatrix { convert, remain: sm.remain, gain },
        };

        let bf = b.bool_flags;
        let baseline = BaselineOutputs {
            str_val: b.str_val,
            dex_val: b.dex_val,
            int_val: b.int_val,
            req_str: b.req_str,
            req_dex: b.req_dex,
            req_int: b.req_int,
            life: b.life,
            mana: b.mana,
            energy_shield: b.energy_shield,
            ward: b.ward,
            spirit: b.spirit,
            spirit_unreserved: b.spirit_unreserved,
            armour: b.armour,
            evasion: b.evasion,
            gear_armour: b.gear_armour,
            gear_evasion: b.gear_evasion,
            gear_es: b.gear_es,
            gear_ward: b.gear_ward,
            block_chance: b.block_chance,
            block_chance_max: b.block_chance_max,
            spell_block_chance: b.spell_block_chance,
            spell_block_chance_max: b.spell_block_chance_max,
            evade_chance: b.evade_chance,
            melee_evade_chance: b.melee_evade_chance,
            projectile_evade_chance: b.projectile_evade_chance,
            spell_evade_chance: b.spell_evade_chance,
            spell_projectile_evade_chance: b.spell_projectile_evade_chance,
            deflection_rating: b.deflection_rating,
            deflect_chance: b.deflect_chance,
            deflect_effect: b.deflect_effect,
            resist: b.resist,
            resist_total: b.resist_total,
            resist_overcap: b.resist_overcap,
            resist_max: b.resist_max,
            total_ehp: b.total_ehp,
            max_hit: b.max_hit,
            total_hit_pool: b.total_hit_pool,
            taken_hit: b.taken_hit,
            enemy_damage: b.enemy_damage,
            enemy_damage_mult: b.enemy_damage_mult,
            enemy_pen: b.enemy_pen,
            enemy_overwhelm: b.enemy_overwhelm,
            after_reduction_taken_multi: b.after_reduction_taken_multi,
            taken_flat: b.taken_flat,
            es_bypass: b.es_bypass,
            phys_damage_reduction_max: b.phys_damage_reduction_max,
            phys_flat_dr: b.phys_flat_dr,
            armour_defense: b.armour_defense,
            damage_shift: shift,
            total_enemy_damage_in: b.total_enemy_damage_in,
            configured_not_hit_chance: b.configured_not_hit_chance,
            configured_damage_chance: b.configured_damage_chance,
            number_of_damaging_hits: b.number_of_damaging_hits,
            damage_category_average: (bf & (1 << 6)) != 0,
            speed: b.speed,
            hit_speed: b.hit_speed,
            crit_chance: b.crit_chance,
            crit_multiplier: b.crit_multiplier,
            accuracy: b.accuracy,
            accuracy_hit_chance: b.accuracy_hit_chance,
            hit_chance: b.hit_chance,
            average_hit: b.average_hit,
            average_damage: b.average_damage,
            total_dps: b.total_dps,
            total_dot_dps: b.total_dot_dps,
            combined_dps: b.combined_dps,
            full_dps: b.full_dps,
            minion_combined_dps: b.minion_combined_dps,
            mana_regen_recovery: b.mana_regen_recovery,
            life_regen_recovery: b.life_regen_recovery,
            es_regen_recovery: b.es_regen_recovery,
            mana_cost: b.mana_cost,
            chaos_inoculation: (bf & (1 << 0)) != 0,
            chaos_not_double_es: (bf & (1 << 1)) != 0,
            cannot_have_es: (bf & (1 << 2)) != 0,
            iron_reflexes: (bf & (1 << 3)) != 0,
            mind_over_matter: (bf & (1 << 4)) != 0,
            any_taken_reflect: (bf & (1 << 5)) != 0,
        };

        let read_bools = |ptr: *const u8, len: u32| -> Vec<bool> {
            if len > 0 && !ptr.is_null() {
                slice::from_raw_parts(ptr, len as usize).iter().map(|&x| x != 0).collect()
            } else { Vec::new() }
        };
        let read_f64s = |ptr: *const f64, len: u32| -> Vec<f64> {
            if len > 0 && !ptr.is_null() {
                slice::from_raw_parts(ptr, len as usize).to_vec()
            } else { Vec::new() }
        };

        let mut skill_types_vec = Vec::new();
        if n_skill_types_ids > 0 && !skill_types_ids.is_null() {
            let st_ids = slice::from_raw_parts(skill_types_ids, n_skill_types_ids as usize);
            let max_st = st_ids.iter().copied().max().unwrap_or(0) as usize;
            if max_st < 4096 {
                skill_types_vec.resize(max_st + 1, false);
                for &id in st_ids {
                    skill_types_vec[id as usize] = true;
                }
            }
        }
        let ctx = EvalContext {
            flags: skill_meta.mod_flags,
            kw_flags: skill_meta.kw_flags,
            skill_dist: None,
            player_conditions: read_bools(player_conds, n_player_conds),
            enemy_conditions: read_bools(enemy_conds, n_enemy_conds),
            skill_flags: read_bools(skill_flags, n_skill_flags),
            skill_types: skill_types_vec,
            player_multipliers: read_f64s(player_mults, n_player_mults),
            enemy_multipliers: read_f64s(enemy_mults, n_enemy_mults),
            player_stats: read_f64s(player_stats_vals, n_player_stats_vals),
            enemy_stats: read_f64s(enemy_stats_vals, n_enemy_stats_vals),
        };

        let snap = BuildSnapshot::new(
            stat_names, player_db, skill_db, enemy_db, ctx, skill_meta, baseline, Vec::new(),
        );
        let dag = CompiledBuildDag::specialize(&snap);
        Box::into_raw(Box::new(SnapshotHandle { snap, dag }))
    }))
    .unwrap_or(std::ptr::null_mut())
}

#[no_mangle]
pub unsafe extern "C" fn poe2_moddb_snapshot_free(handle: *mut SnapshotHandle) {
    if !handle.is_null() {
        let _ = Box::from_raw(handle);
    }
}

/// Evaluate a batch of flat candidate deltas against an immutable `SnapshotHandle`.
/// `delta_mod_offsets` has length `n_deltas + 1`; `delta_tag_offsets` has length `n_deltas + 1`;
/// `delta_flags` has length `n_deltas` (b0=keystone, b1=jewel, b2=weapon, b3=skill_grant, b4=unsup_parse).
#[no_mangle]
pub unsafe extern "C" fn poe2_moddb_eval_deltas_batch(
    handle: *const SnapshotHandle,
    mods_flat: *const Mod,
    n_mods_flat: u32,
    mod_offsets: *const u32,
    tags_flat: *const CModTag,
    n_tags_flat: u32,
    tag_offsets: *const u32,
    delta_flags: *const u8,
    n_deltas: u32,
    out_results: *mut CDeltaOut,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let n = n_deltas as usize;
        if handle.is_null() || mod_offsets.is_null() || tag_offsets.is_null() || out_results.is_null() {
            return -1;
        }
        if n == 0 {
            return 0;
        }
        let snap = &(*handle).snap;
        let all_mods = if n_mods_flat > 0 && !mods_flat.is_null() {
            slice::from_raw_parts(mods_flat, n_mods_flat as usize)
        } else { &[] };
        let all_tags = if n_tags_flat > 0 && !tags_flat.is_null() {
            slice::from_raw_parts(tags_flat, n_tags_flat as usize)
        } else { &[] };
        let moffs = slice::from_raw_parts(mod_offsets, n + 1);
        let toffs = slice::from_raw_parts(tag_offsets, n + 1);
        let dflags = if !delta_flags.is_null() {
            slice::from_raw_parts(delta_flags, n)
        } else { &[] };
        let out_s = slice::from_raw_parts_mut(out_results, n);

        let mut scratch = DeltaScratch::default();
        let mut delta = CandidateDelta::default();
        let mut exact_count = 0i32;

        for i in 0..n {
            delta.add_mods.clear();
            delta.add_tags.clear();
            let ms = moffs[i] as usize;
            let me = moffs[i + 1] as usize;
            if ms <= me && me <= all_mods.len() {
                delta.add_mods.extend_from_slice(&all_mods[ms..me]);
            }
            let ts = toffs[i] as usize;
            let te = toffs[i + 1] as usize;
            if ts <= te && te <= all_tags.len() {
                for ct in &all_tags[ts..te] {
                    delta.add_tags.push(ctag_to_modtag(ct));
                }
            }
            let fl = dflags.get(i).copied().unwrap_or(0);
            delta.touches_keystone = (fl & (1 << 0)) != 0;
            delta.touches_jewel_socket = (fl & (1 << 1)) != 0;
            delta.touches_weapon = (fl & (1 << 2)) != 0;
            delta.touches_skill_grant = (fl & (1 << 3)) != 0;
            delta.has_unsupported_parse = (fl & (1 << 4)) != 0;

            let r = eval_delta(snap, &delta, &mut scratch);
            if r.status == EvalStatus::Exact {
                exact_count += 1;
            }
            out_s[i] = CDeltaOut {
                status: r.status as u8,
                _pad: [0; 3],
                guard_reasons: r.guard_reasons.0,
                metrics: r.metrics,
                new_dps: r.new_dps,
                new_ehp: r.new_ehp,
                new_phys_max_hit: r.new_phys_max_hit,
                new_ele_max_hit: r.new_ele_max_hit,
                new_chaos_max_hit: r.new_chaos_max_hit,
                new_spirit: r.new_spirit,
                new_mana_regen: r.new_mana_regen,
                new_life: r.new_life,
                new_mana: r.new_mana,
                new_es: r.new_es,
                new_armour: r.new_armour,
                new_evasion: r.new_evasion,
                new_crit_chance: r.new_crit_chance,
                new_crit_multiplier: r.new_crit_multiplier,
                new_speed: r.new_speed,
                new_hit_chance: r.new_hit_chance,
                new_resists: r.new_resists,
            };
        }
        exact_count
    }))
    .unwrap_or(-1)
}

/// Evaluate a batch of 16-parameter variants through the specialized AVX-512F / AVX2+FMA / scalar
/// straight-line Expression DAG (`CompiledBuildDag`).
#[no_mangle]
pub unsafe extern "C" fn poe2_moddb_dag_eval_batch(
    handle: *const SnapshotHandle,
    params_flat: *const f64,
    n_variants: usize,
    out_flat: *mut f64,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || params_flat.is_null() || out_flat.is_null() {
            return -1;
        }
        if n_variants == 0 {
            return 0;
        }
        let dag = &(*handle).dag;
        let params: &[[f64; DAG_PARAM_COUNT]] =
            slice::from_raw_parts(params_flat as *const [f64; DAG_PARAM_COUNT], n_variants);
        let out: &mut [[f64; DAG_OUT_COUNT]] =
            slice::from_raw_parts_mut(out_flat as *mut [f64; DAG_OUT_COUNT], n_variants);
        dag.eval_batch(params, out);
        0
    }))
    .unwrap_or(-1)
}

/// Compile and batch-evaluate a DAG in parallel across `n_threads` (for huge sweeps).
#[no_mangle]
pub unsafe extern "C" fn poe2_moddb_dag_eval_batch_parallel(
    handle: *const SnapshotHandle,
    params_flat: *const f64,
    n_variants: usize,
    out_flat: *mut f64,
    n_threads: u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || params_flat.is_null() || out_flat.is_null() {
            return -1;
        }
        if n_variants == 0 {
            return 0;
        }
        let dag = &(*handle).dag;
        let chunk = 4096usize;
        let n_chunks = (n_variants + chunk - 1) / chunk;
        let p_addr = params_flat as usize;
        let o_addr = out_flat as usize;
        parallel_for(n_chunks, n_threads, |ci| {
            let start = ci * chunk;
            let len = chunk.min(n_variants - start);
            let p_ptr = (p_addr as *const [f64; DAG_PARAM_COUNT]).add(start);
            let o_ptr = (o_addr as *mut [f64; DAG_OUT_COUNT]).add(start);
            dag.eval_batch(slice::from_raw_parts(p_ptr, len), slice::from_raw_parts_mut(o_ptr, len));
        });
        0
    }))
    .unwrap_or(-1)
}

/// Return the number of straight-line ops in the compiled Expression DAG.
#[no_mangle]
pub unsafe extern "C" fn poe2_moddb_dag_op_count(handle: *const SnapshotHandle) -> u32 {
    if handle.is_null() {
        return 0;
    }
    (*handle).dag.nodes.len() as u32
}

/// Return exact size of `CMod`, `CModTag`, `CSkillMeta`, `CBaseline`, `CDeltaOut`, `MapSuiteItemResult`, `MapSuiteAggregate`
/// for Python `ctypes` ABI self-check on load.
#[no_mangle]
pub extern "C" fn poe2_accel_struct_sizes(out7: *mut u32) -> i32 {
    if out7.is_null() { return -1; }
    unsafe {
        let s = slice::from_raw_parts_mut(out7, 7);
        s[0] = std::mem::size_of::<Mod>() as u32;
        s[1] = std::mem::size_of::<CModTag>() as u32;
        s[2] = std::mem::size_of::<CSkillMeta>() as u32;
        s[3] = std::mem::size_of::<CBaseline>() as u32;
        s[4] = std::mem::size_of::<CDeltaOut>() as u32;
        s[5] = std::mem::size_of::<MapSuiteItemResult>() as u32;
        s[6] = std::mem::size_of::<MapSuiteAggregate>() as u32;
    }
    0
}

// =========================================================================
// Arch 5: poe2_search Coupled Multi-Layer Beam C-ABI
// =========================================================================

use poe2_search::{
    default_boss_params, default_map_params, run_coupled_beam, run_coupled_beam_with_provider,
    CandidateEdit, CoupledSearchSpace, EditKind, EvalStats, GpuBatchScoreProvider, Playstyle,
    SearchConfig, SimMetrics,
};

#[repr(C)]
#[derive(Copy, Clone, Debug)]
pub struct CSearchConfig {
    pub playstyle: u8,
    pub _pad: [u8; 3],
    pub beam_width: u32,
    pub tree_budget: u32,
    pub tree_steps: u32,
    pub max_hop: u32,
    pub affix_top_k: u32,
    pub link_slots: u32,
    pub boss_trials: i32,
    pub map_trials: i32,
    pub rounds: u32,
    pub max_unique_pairs: u32,
    pub diversity_fraction: f64,
    pub seed: i64,
}

#[repr(C)]
#[derive(Copy, Clone, Debug)]
pub struct CSearchTreeCand {
    pub node_id: u32,
    pub mod_start: u32,
    pub mod_len: u32,
    pub tag_start: u32,
    pub tag_len: u32,
    pub skip_src_start: u32,
    pub skip_src_len: u32,
    pub is_keystone: u8,
    pub delta_flags: u8, // b0=keystone, b1=jewel, b2=weapon, b3=skill_grant, b4=unsup
    pub _pad: [u8; 2],
}

#[repr(C)]
#[derive(Copy, Clone, Debug)]
pub struct CSearchEdit {
    pub id: u32,
    pub slot_group: u16,
    pub kind: u8,
    pub delta_flags: u8,
    pub mod_start: u32,
    pub mod_len: u32,
    pub tag_start: u32,
    pub tag_len: u32,
    pub skip_src_start: u32,
    pub skip_src_len: u32,
    pub cost_divines: f64,
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CSearchFinalist {
    pub fitness: f64,
    pub dps: f64,
    pub ehp: f64,
    pub life: f64,
    pub mana: f64,
    pub es: f64,
    pub armour: f64,
    pub evasion: f64,
    pub phys_max_hit: f64,
    pub ele_max_hit: f64,
    pub chaos_max_hit: f64,
    pub boss_kill_rate: f64,
    pub boss_deathless_rate: f64,
    pub boss_one_shot_rate: f64,
    pub boss_ttk: f64,
    pub map_survival_rate: f64,
    pub map_clear_rate: f64,
    pub maps_per_hour: f64,
    pub mana_uptime: f64,
    pub added_off: u32,
    pub added_len: u32,
    pub removed_off: u32,
    pub removed_len: u32,
    pub supports_off: u32,
    pub supports_len: u32,
    pub affixes_off: u32,
    pub affixes_len: u32,
    pub uniques_off: u32,
    pub uniques_len: u32,
    pub _pad: u32,
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CSearchReportHeader {
    pub evals_calcs: u64,
    pub evals_sim: u64,
    pub oracle_traps: u64,
    pub baseline_fitness: f64,
    pub best_fitness: f64,
    pub baseline_map_survival: f64,
    pub best_map_survival: f64,
    pub n_finalists: u32,
    pub _pad: u32,
}

pub type CSearchBatchCb = Option<
    extern "C" fn(
        ctx: *mut std::ffi::c_void,
        stats_ptr: *const EvalStats,
        n: u32,
        out_sim_ptr: *mut SimMetrics,
    ) -> i32,
>;

struct ExternalCallbackProvider {
    cb: extern "C" fn(
        ctx: *mut std::ffi::c_void,
        stats_ptr: *const EvalStats,
        n: u32,
        out_sim_ptr: *mut SimMetrics,
    ) -> i32,
    ctx: *mut std::ffi::c_void,
}

impl GpuBatchScoreProvider for ExternalCallbackProvider {
    fn score_batch(
        &mut self,
        stats: &[EvalStats],
        _playstyle: Playstyle,
        _boss_trials: i32,
        _map_trials: i32,
        _seed: i64,
        out_sim: &mut [SimMetrics],
    ) -> bool {
        if stats.is_empty() || out_sim.len() < stats.len() {
            return false;
        }
        (self.cb)(self.ctx, stats.as_ptr(), stats.len() as u32, out_sim.as_mut_ptr()) == 1
    }
}

#[allow(clippy::too_many_arguments)]
fn build_delta_from_slices(
    all_mods: &[Mod],
    all_tags: &[CModTag],
    all_skip_srcs: &[u32],
    mod_start: u32,
    mod_len: u32,
    tag_start: u32,
    tag_len: u32,
    skip_src_start: u32,
    skip_src_len: u32,
    delta_flags: u8,
) -> CandidateDelta {
    let ms = mod_start as usize;
    let me = ms.saturating_add(mod_len as usize).min(all_mods.len());
    let ts = tag_start as usize;
    let te = ts.saturating_add(tag_len as usize).min(all_tags.len());
    let ss = skip_src_start as usize;
    let se = ss.saturating_add(skip_src_len as usize).min(all_skip_srcs.len());
    let add_mods = if ms <= me { all_mods[ms..me].to_vec() } else { Vec::new() };
    let add_tags = if ts <= te {
        all_tags[ts..te].iter().map(ctag_to_modtag).collect()
    } else {
        Vec::new()
    };
    let mut skip_source_ids = if ss <= se {
        all_skip_srcs[ss..se].to_vec()
    } else {
        Vec::new()
    };
    if skip_source_ids.len() > 1 {
        skip_source_ids.sort_unstable();
        skip_source_ids.dedup();
    }
    CandidateDelta {
        add_mods,
        add_tags,
        add_var_lists: Vec::new(),
        add_ramps: Vec::new(),
        skip_base_indices: Vec::new(),
        skip_source_ids,
        touches_keystone: (delta_flags & (1 << 0)) != 0,
        touches_jewel_socket: (delta_flags & (1 << 1)) != 0,
        touches_weapon: (delta_flags & (1 << 2)) != 0,
        touches_skill_grant: (delta_flags & (1 << 3)) != 0,
        has_unsupported_parse: (delta_flags & (1 << 4)) != 0,
    }
}

#[no_mangle]
pub extern "C" fn poe2_search_struct_sizes(out6: *mut u32) -> i32 {
    if out6.is_null() {
        return -1;
    }
    unsafe {
        let s = slice::from_raw_parts_mut(out6, 6);
        s[0] = std::mem::size_of::<CSearchConfig>() as u32;
        s[1] = std::mem::size_of::<CSearchTreeCand>() as u32;
        s[2] = std::mem::size_of::<CSearchEdit>() as u32;
        s[3] = std::mem::size_of::<EvalStats>() as u32;
        s[4] = std::mem::size_of::<SimMetrics>() as u32;
        s[5] = std::mem::size_of::<CSearchFinalist>() as u32;
    }
    0
}

#[no_mangle]
pub unsafe extern "C" fn poe2_search_coupled_beam(
    snap_handle: *const SnapshotHandle,
    graph_handle: *const GraphHandle,
    initial_nodes: *const u32,
    n_initial: u32,
    root_id: u32,
    locked_ids: *const u32,
    n_locked: u32,
    all_mods: *const Mod,
    n_all_mods: u32,
    all_tags: *const CModTag,
    n_all_tags: u32,
    skip_source_ids: *const u32,
    n_skip_source_ids: u32,
    tree_cands: *const CSearchTreeCand,
    n_tree_cands: u32,
    support_edits: *const CSearchEdit,
    n_supports: u32,
    affix_edits: *const CSearchEdit,
    n_affixes: u32,
    unique_edits: *const CSearchEdit,
    n_uniques: u32,
    base_boss_opt: *const BossTrialParams,
    base_map_opt: *const MapRunParams,
    cfg_c: *const CSearchConfig,
    batch_cb: CSearchBatchCb,
    batch_ctx: *mut std::ffi::c_void,
    out_header: *mut CSearchReportHeader,
    out_finalists: *mut CSearchFinalist,
    finalist_cap: u32,
    out_node_ids: *mut u32,
    node_ids_cap: u32,
    out_edit_ids: *mut u32,
    edit_ids_cap: u32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if snap_handle.is_null() || graph_handle.is_null() || cfg_c.is_null() || out_header.is_null() {
            return -1;
        }
        let snap = &(*snap_handle).snap;
        let graph = &(*graph_handle).graph;
        let init_s = if n_initial > 0 && !initial_nodes.is_null() {
            slice::from_raw_parts(initial_nodes, n_initial as usize)
        } else { &[] };
        let lock_s = if n_locked > 0 && !locked_ids.is_null() {
            slice::from_raw_parts(locked_ids, n_locked as usize)
        } else { &[] };
        let mods_s = if n_all_mods > 0 && !all_mods.is_null() {
            slice::from_raw_parts(all_mods, n_all_mods as usize)
        } else { &[] };
        let tags_s = if n_all_tags > 0 && !all_tags.is_null() {
            slice::from_raw_parts(all_tags, n_all_tags as usize)
        } else { &[] };
        let skip_srcs_s = if n_skip_source_ids > 0 && !skip_source_ids.is_null() {
            slice::from_raw_parts(skip_source_ids, n_skip_source_ids as usize)
        } else { &[] };

        let mut tree_vec = Vec::with_capacity(n_tree_cands as usize);
        if n_tree_cands > 0 && !tree_cands.is_null() {
            for tc in slice::from_raw_parts(tree_cands, n_tree_cands as usize) {
                let d = build_delta_from_slices(
                    mods_s, tags_s, skip_srcs_s,
                    tc.mod_start, tc.mod_len, tc.tag_start, tc.tag_len,
                    tc.skip_src_start, tc.skip_src_len, tc.delta_flags,
                );
                tree_vec.push((tc.node_id, d, tc.is_keystone != 0));
            }
        }
        let decode_edits = |ptr: *const CSearchEdit, len: u32, default_kind: EditKind| -> Vec<CandidateEdit> {
            let mut v = Vec::with_capacity(len as usize);
            if len > 0 && !ptr.is_null() {
                for ce in slice::from_raw_parts(ptr, len as usize) {
                    let kind = match ce.kind {
                        0 => EditKind::PassiveNode,
                        1 => EditKind::Keystone,
                        2 => EditKind::SupportGem,
                        3 => EditKind::RareAffix,
                        4 => EditKind::Rune,
                        5 => EditKind::UniqueItem,
                        _ => default_kind,
                    };
                    let delta = build_delta_from_slices(
                        mods_s, tags_s, skip_srcs_s,
                        ce.mod_start, ce.mod_len, ce.tag_start, ce.tag_len,
                        ce.skip_src_start, ce.skip_src_len, ce.delta_flags,
                    );
                    v.push(CandidateEdit { id: ce.id, slot_group: ce.slot_group, kind, cost_divines: ce.cost_divines, delta });
                }
            }
            v
        };
        let sup_vec = decode_edits(support_edits, n_supports, EditKind::SupportGem);
        let aff_vec = decode_edits(affix_edits, n_affixes, EditKind::RareAffix);
        let uni_vec = decode_edits(unique_edits, n_uniques, EditKind::UniqueItem);

        let cc = &*cfg_c;
        let playstyle = match cc.playstyle {
            0 => Playstyle::Softcore,
            2 => Playstyle::Hardcore,
            _ => Playstyle::Balanced,
        };
        let cfg = SearchConfig {
            playstyle,
            beam_width: cc.beam_width.max(1) as usize,
            tree_budget: cc.tree_budget as usize,
            tree_steps: cc.tree_steps as usize,
            max_hop: cc.max_hop,
            affix_top_k: cc.affix_top_k as usize,
            link_slots: cc.link_slots as usize,
            boss_trials: cc.boss_trials.max(1),
            map_trials: cc.map_trials.max(1),
            rounds: cc.rounds.max(1) as usize,
            diversity_fraction: cc.diversity_fraction.clamp(0.0, 0.5),
            max_unique_pairs: cc.max_unique_pairs as usize,
            seed: cc.seed,
            verified_rules: Default::default(),
        };
        let boss_owned = if base_boss_opt.is_null() { default_boss_params() } else { *base_boss_opt };
        let map_owned = if base_map_opt.is_null() { default_map_params() } else { *base_map_opt };

        let space = CoupledSearchSpace {
            graph,
            initial_nodes: init_s,
            root_id,
            locked_ids: lock_s,
            tree_candidates: &tree_vec,
            supports: &sup_vec,
            affixes: &aff_vec,
            uniques: &uni_vec,
        };

        let report = if let Some(cb) = batch_cb {
            let mut ext = ExternalCallbackProvider { cb, ctx: batch_ctx };
            run_coupled_beam_with_provider(snap, &space, &boss_owned, &map_owned, &[], &cfg, &mut ext)
        } else {
            run_coupled_beam(snap, &space, &boss_owned, &map_owned, &[], &cfg)
        };

        let mut init_sorted = init_s.to_vec();
        init_sorted.sort_unstable();
        init_sorted.dedup();

        let n_out = report.best_states.len().min(finalist_cap as usize);
        *out_header = CSearchReportHeader {
            evals_calcs: report.evals_calcs,
            evals_sim: report.evals_sim,
            oracle_traps: report.oracle_traps,
            baseline_fitness: report.baseline_fitness,
            best_fitness: report.best_fitness,
            baseline_map_survival: report.baseline_map_survival,
            best_map_survival: report.best_map_survival,
            n_finalists: n_out as u32,
            _pad: 0,
        };

        if n_out > 0 && !out_finalists.is_null() {
            let fin_buf = slice::from_raw_parts_mut(out_finalists, n_out);
            let nid_buf = if node_ids_cap > 0 && !out_node_ids.is_null() {
                slice::from_raw_parts_mut(out_node_ids, node_ids_cap as usize)
            } else { &mut [] };
            let eid_buf = if edit_ids_cap > 0 && !out_edit_ids.is_null() {
                slice::from_raw_parts_mut(out_edit_ids, edit_ids_cap as usize)
            } else { &mut [] };
            let mut n_cursor = 0usize;
            let mut e_cursor = 0usize;

            for (i, st) in report.best_states.iter().take(n_out).enumerate() {
                let mut cur_sorted = st.allocated_nodes.clone();
                cur_sorted.sort_unstable();
                cur_sorted.dedup();
                let added: Vec<u32> = cur_sorted.iter().copied().filter(|n| init_sorted.binary_search(n).is_err()).collect();
                let removed: Vec<u32> = init_sorted.iter().copied().filter(|n| cur_sorted.binary_search(n).is_err()).collect();

                let add_off = n_cursor;
                let add_len = added.len().min(nid_buf.len().saturating_sub(n_cursor));
                nid_buf[n_cursor..n_cursor + add_len].copy_from_slice(&added[..add_len]);
                n_cursor += add_len;

                let rem_off = n_cursor;
                let rem_len = removed.len().min(nid_buf.len().saturating_sub(n_cursor));
                nid_buf[n_cursor..n_cursor + rem_len].copy_from_slice(&removed[..rem_len]);
                n_cursor += rem_len;

                let push_edits = |idxs: &[u16], edits: &[CandidateEdit], buf: &mut [u32], cur: &mut usize| -> (usize, usize) {
                    let off = *cur;
                    let mut cnt = 0usize;
                    for &ix in idxs {
                        if *cur >= buf.len() { break; }
                        if let Some(e) = edits.get(ix as usize) {
                            buf[*cur] = e.id;
                            *cur += 1;
                            cnt += 1;
                        }
                    }
                    (off, cnt)
                };
                let (sup_off, sup_len) = push_edits(&st.selected_supports, &sup_vec, eid_buf, &mut e_cursor);
                let (aff_off, aff_len) = push_edits(&st.selected_affixes, &aff_vec, eid_buf, &mut e_cursor);
                let (uni_off, uni_len) = push_edits(&st.selected_uniques, &uni_vec, eid_buf, &mut e_cursor);

                fin_buf[i] = CSearchFinalist {
                    fitness: st.fitness,
                    dps: st.stats.dps,
                    ehp: st.stats.ehp,
                    life: st.stats.life,
                    mana: st.stats.mana,
                    es: st.stats.es,
                    armour: st.stats.armour,
                    evasion: st.stats.evasion,
                    phys_max_hit: st.stats.phys_max_hit,
                    ele_max_hit: st.stats.ele_max_hit,
                    chaos_max_hit: st.stats.chaos_max_hit,
                    boss_kill_rate: st.sim.boss_kill_rate,
                    boss_deathless_rate: st.sim.boss_deathless_rate,
                    boss_one_shot_rate: st.sim.boss_one_shot_rate,
                    boss_ttk: st.sim.boss_ttk,
                    map_survival_rate: st.sim.map_survival_rate,
                    map_clear_rate: st.sim.map_clear_rate,
                    maps_per_hour: st.sim.maps_per_hour,
                    mana_uptime: st.sim.mana_uptime,
                    added_off: add_off as u32,
                    added_len: add_len as u32,
                    removed_off: rem_off as u32,
                    removed_len: rem_len as u32,
                    supports_off: sup_off as u32,
                    supports_len: sup_len as u32,
                    affixes_off: aff_off as u32,
                    affixes_len: aff_len as u32,
                    uniques_off: uni_off as u32,
                    uniques_len: uni_len as u32,
                    _pad: 0,
                };
            }
        }
        0
    }))
    .unwrap_or(-1)
}
