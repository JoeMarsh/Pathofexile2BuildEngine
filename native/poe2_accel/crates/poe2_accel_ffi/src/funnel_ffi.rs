//! Zero-Lua Tier-A -> Tier-B Funnel C-ABI exports (`v3.2.0` Stage 1):
//! - `poe2_funnel_struct_sizes`
//! - `poe2_funnel_eval_tier_b_batch`: Parallel bit-exact `poe2_sim` Kernel D MT19937
//!   Pinnacle + T15 Map simulation returning exact `CTierBResult` structs for BOTH
//!   candidate finalists AND the archive incumbent on the identical Tier-B scale.
//! - `poe2_funnel_screen_and_rerank`: Evaluates thousands of coupled
//!   `(Tree + Keystones + Uniques + Supports + Affixes + Runes)` candidates via zero-Lua
//!   `poe2_patch_data.bin` + `poe2_calcs` + optional RTX 5070 Ti GPU megabatch (Tier A,
//!   freezing the exotic offensive baseline when `needs_oracle == true` so defenses/tree/
//!   affixes/runes/survival STILL optimize cleanly!), then re-ranks the top `K` (`16..32`)
//!   survivors through parallel bit-exact `poe2_sim` MT19937 (Tier B) and returns sorted
//!   finalists + timings!

use std::ffi::c_void;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Instant;

use poe2_calcs::run_full_calc;
use poe2_moddb::Mod;
use poe2_patchdata::{
    fill_gpu_combat_params, AssemblyScratch, BuildAssemblyRequest, GpuBossProfile,
};
use poe2_search::{
    apply_verified_rules, default_boss_params, default_map_params, run_real_combat_sim_with_rules,
    EvalStats, Playstyle, VerifiedRulesConfig, VerifiedSkillMeta,
};
use poe2_sim::{BossTrialParams, MapPlanPackC, MapRunParams};

use crate::patchdata_ffi::{
    decode_c_build_req, decode_c_item, CAffixInst, CBuildItem, CBuildReq, CExtraSkillGroup,
    CGpuBossProfile, CSkillLevelBonus, PatchDataHandle,
};
use crate::{parallel_for, resolve_threads};

/// Exact Tier-B combat simulation result (identical scale for finalists & archive incumbent!).
#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CTierBResult {
    pub tier_b_fitness: f64,
    pub boss_kill_rate: f64,
    pub boss_deathless_rate: f64,
    pub boss_one_shot_rate: f64,
    pub boss_ttk: f64,
    pub map_survival_rate: f64,
    pub map_clear_rate: f64,
    pub maps_per_hour: f64,
    pub mana_uptime: f64,
    pub effective_dps: f64,
    pub total_ehp: f64,
    pub life: f64,
    pub energy_shield: f64,
    pub oracle_reasons: u32,
    pub needs_oracle: u8,
    pub _pad: [u8; 3],
}

/// Coupled `(Tree + Keystones + Uniques + Supports + Affixes + Runes)` candidate edit
/// applied cleanly on top of a base `CBuildReq` (with exact slot & `skip_source_ids` subtraction).
#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CFunnelCandidateSpec {
    /// Caller-assigned edit ID returned verbatim in `CFunnelRankedOut::edit_id`.
    pub edit_id: u32,
    pub add_nodes_start: u32,
    pub add_nodes_len: u32,
    pub rem_nodes_start: u32,
    pub rem_nodes_len: u32,
    pub repl_items_start: u32,
    pub repl_items_len: u32,
    pub repl_supports_start: u32,
    pub repl_supports_len: u32,
    pub skip_sources_start: u32,
    pub skip_sources_len: u32,
    pub extra_mods_start: u32,
    pub extra_mods_len: u32,
    /// Optional override for `main_gem_level` (0 = keep base).
    pub override_gem_level: u8,
    /// Optional override for `main_active_count` (0 = keep base).
    pub override_active_count: u8,
    pub _pad: u16,
    pub _pad2: u32,
}

/// Ranked Top-K finalist returned by `poe2_funnel_screen_and_rerank`.
#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CFunnelRankedOut {
    pub candidate_index: u32,
    pub edit_id: u32,
    pub tier_a_score: f64,
    pub tier_b: CTierBResult,
}

/// Funnel timing & diagnostic summary returned by `poe2_funnel_screen_and_rerank`.
#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CFunnelSummary {
    pub n_candidates: u32,
    pub n_tier_a_valid: u32,
    pub n_tier_b_reranked: u32,
    pub n_exotic_frozen: u32,
    pub used_gpu_tier_a: u32,
    pub _pad: u32,
    pub tier_a_ms: f64,
    pub tier_b_ms: f64,
    pub total_ms: f64,
    pub base_tier_b: CTierBResult,
}

/// Optional GPU megabatch Tier-A screening callback: receives contiguous `40 * n` `f32`
/// `GpuCombatBuildParams` and writes `n` `f64` screening scores. Return `1` if handled.
pub type FunnelGpuScreenCb = Option<
    extern "C" fn(
        user_data: *mut c_void,
        gpu_params_f32: *const f32,
        n_builds: u32,
        out_scores: *mut f64,
    ) -> i32,
>;

#[inline]
fn playstyle_from_u8(v: u8) -> Playstyle {
    match v {
        0 => Playstyle::Softcore,
        2 => Playstyle::Hardcore,
        _ => Playstyle::Balanced,
    }
}

#[inline]
fn eval_tier_b_one(
    stats: &EvalStats,
    rules: &VerifiedRulesConfig,
    playstyle: Playstyle,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    boss_runs: i32,
    map_runs: i32,
    seed: i64,
) -> CTierBResult {
    let (adj, sim) = run_real_combat_sim_with_rules(
        stats,
        rules,
        playstyle,
        base_boss,
        base_map,
        map_packs,
        boss_runs,
        map_runs,
        seed,
    );
    CTierBResult {
        tier_b_fitness: sim.sim_fitness,
        boss_kill_rate: sim.boss_kill_rate,
        boss_deathless_rate: sim.boss_deathless_rate,
        boss_one_shot_rate: sim.boss_one_shot_rate,
        boss_ttk: sim.boss_ttk,
        map_survival_rate: sim.map_survival_rate,
        map_clear_rate: sim.map_clear_rate,
        maps_per_hour: sim.maps_per_hour,
        mana_uptime: sim.mana_uptime,
        effective_dps: adj.dps,
        total_ehp: adj.ehp,
        life: adj.life,
        energy_shield: adj.es,
        oracle_reasons: stats.guard_reasons,
        needs_oracle: if stats.needs_oracle { 1 } else { 0 },
        _pad: [0; 3],
    }
}

/// Fast zero-Lua Tier-A screening score (log-DPS + log-EHP + max-hit + resist/mana/spirit cliff)
/// aligned with `compute_real_combat_fitness` so Tier-A top-K survivors reliably capture Tier-B winners.
#[inline]
fn tier_a_screen_score(stats: &EvalStats, playstyle: Playstyle) -> f64 {
    let stag_f = if stats.stagger_delay_pct.is_finite() {
        stats.stagger_delay_pct.clamp(0.0, 75.0) * 0.01
    } else {
        0.0
    };
    let stagger_adj = if stag_f > 0.0 {
        let is_dot = (stats.post_hit_flags & 1) != 0;
        let red = if is_dot { (stag_f * 0.40).min(0.12) } else { (stag_f * 0.25).min(0.10) };
        (1.0 - stag_f) / (1.0 - red).max(0.75)
    } else {
        1.0
    };
    let dt_after = if stats.damage_taken_after_hit.is_finite() && stats.damage_taken_after_hit > 0.0 {
        stats.damage_taken_after_hit
    } else {
        1.0
    };
    let dt_div = dt_after.max(1.0);
    let ev_share = if stats.evasion_after_hit.is_finite() && stats.evasion_after_hit > 0.0 {
        stats.evasion_after_hit
    } else {
        1.0
    };
    let mut adj_ehp = stats.ehp.max(0.0) * stagger_adj;
    if (ev_share - 1.0).abs() > 1e-6 || (dt_after - 1.0).abs() > 1e-6 {
        let evade = (stats.evade_chance / 100.0).clamp(0.0, 0.95);
        let ev_after = if (ev_share - 1.0).abs() > 1e-6 && evade > 0.0 && evade < 0.95 {
            (0.95 * ev_share / (ev_share + 0.95 / evade - 1.0)).clamp(0.0, 0.95)
        } else {
            evade
        };
        adj_ehp *= (1.0 - evade) / (1.0 - ev_after).max(0.05) / dt_after.max(0.05);
    }
    let dps_t = 18.0 * (1.0 + stats.dps.max(0.0) / 10_000.0).log10();
    let ehp_t = 14.0 * (1.0 + adj_ehp / 2_000.0).log10();
    let min_mh = (stats.phys_max_hit * stagger_adj / dt_div)
        .min(stats.ele_max_hit * stagger_adj / dt_div)
        .min((stats.chaos_max_hit.max(1.0) * stagger_adj) / dt_div);
    let mh_t = 16.0 * (1.0 + min_mh.max(0.0) / 1_500.0).log10();
    let min_ele_res = stats.resists[1].min(stats.resists[2]).min(stats.resists[3]);
    let res_pen = if min_ele_res < 75.0 {
        (75.0 - min_ele_res) * 0.9
    } else {
        0.0
    };
    let chaos_pen = if stats.resists[4] < 0.0 {
        (-stats.resists[4]) * 0.25
    } else {
        0.0
    };
    let spirit_pen = if stats.spirit_unreserved < 0.0 {
        stats.spirit_unreserved.abs() * 1.5
    } else {
        0.0
    };
    let mana_ps = stats.mana_cost.max(0.0) * stats.speed.max(0.0);
    let mana_avail = stats.mana_regen.max(0.0) + stats.mana.max(0.0) / 25.0;
    let mana_ratio = if mana_ps > 1e-6 {
        (mana_avail / mana_ps).clamp(0.0, 1.0)
    } else {
        1.0
    };
    let mana_pen = if mana_ratio < 0.65 {
        35.0 * (0.65 - mana_ratio) / 0.65
    } else {
        0.0
    };
    let score = match playstyle {
        Playstyle::Softcore => 1.25 * dps_t + 0.75 * ehp_t + 0.85 * mh_t,
        Playstyle::Balanced => dps_t + ehp_t + mh_t,
        Playstyle::Hardcore => 0.65 * dps_t + 1.45 * ehp_t + 1.60 * mh_t,
    } - res_pen
        - chaos_pen
        - spirit_pen
        - mana_pen;
    if score.is_finite() {
        score
    } else {
        -1e9
    }
}

#[no_mangle]
pub extern "C" fn poe2_funnel_struct_sizes(out7: *mut u32) -> i32 {
    if out7.is_null() {
        return -1;
    }
    unsafe {
        let s = slice::from_raw_parts_mut(out7, 7);
        s[0] = std::mem::size_of::<VerifiedRulesConfig>() as u32;
        s[1] = std::mem::size_of::<EvalStats>() as u32;
        s[2] = std::mem::size_of::<CTierBResult>() as u32;
        s[3] = std::mem::size_of::<CFunnelCandidateSpec>() as u32;
        s[4] = std::mem::size_of::<CFunnelRankedOut>() as u32;
        s[5] = std::mem::size_of::<CFunnelSummary>() as u32;
        s[6] = std::mem::size_of::<CExtraSkillGroup>() as u32;
    }
    0
}

/// Evaluate a batch of `n_builds` `EvalStats` through full bit-exact **Tier B** (`poe2_sim`
/// Kernel D MT19937 Pinnacle + T15 Map simulation) in parallel with `VerifiedRulesConfig`.
///
/// Use this exact function for BOTH candidate finalists AND the current archive incumbent
/// so Tier-C archive gating compares apples-to-apples on the identical Tier-B scale!
#[allow(clippy::too_many_arguments)]
#[no_mangle]
pub unsafe extern "C" fn poe2_funnel_eval_tier_b_batch(
    stats_ptr: *const EvalStats,
    n_builds: u32,
    verified_rules_opt: *const VerifiedRulesConfig,
    boss_params_opt: *const BossTrialParams,
    map_params_opt: *const MapRunParams,
    map_packs_ptr: *const MapPlanPackC,
    n_map_packs: u32,
    playstyle: u8,
    boss_runs: i32,
    map_runs: i32,
    seed: i64,
    n_threads: u32,
    out_results: *mut CTierBResult,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let nb = n_builds as usize;
        if out_results.is_null() {
            return -1;
        }
        if nb == 0 {
            return 0;
        }
        if stats_ptr.is_null() {
            return -1;
        }
        let stats = slice::from_raw_parts(stats_ptr, nb);
        let rules = if verified_rules_opt.is_null() {
            VerifiedRulesConfig::default()
        } else {
            *verified_rules_opt
        };
        let base_boss = if boss_params_opt.is_null() {
            default_boss_params()
        } else {
            *boss_params_opt
        };
        let base_map = if map_params_opt.is_null() {
            default_map_params()
        } else {
            *map_params_opt
        };
        let packs = if n_map_packs > 0 && !map_packs_ptr.is_null() {
            slice::from_raw_parts(map_packs_ptr, n_map_packs as usize)
        } else {
            &[]
        };
        let ps = playstyle_from_u8(playstyle);
        let br = boss_runs.max(0);
        let mr = map_runs.max(0);
        let out_addr = out_results as usize;

        parallel_for(nb, n_threads, |i| {
            let res = eval_tier_b_one(
                &stats[i],
                &rules,
                ps,
                &base_boss,
                &base_map,
                packs,
                br,
                mr,
                seed,
            );
            *(out_addr as *mut CTierBResult).add(i) = res;
        });

        nb as i32
    }))
    .unwrap_or(-1)
}

/// Zero-Lua Tier-A -> Tier-B Funnel:
/// 1. Evaluates `n_candidates` coupled `(Tree + Keystones + Uniques + Supports + Affixes + Runes)`
///    edits via `poe2_patch_data.bin` + `poe2_calcs` + optional RTX 5070 Ti GPU megabatch (Tier A).
///    When `needs_oracle == true` for an exotic main skill, freezes the exotic offensive baseline
///    and STILL optimizes passive tree, defenses, rare affixes, runes, and T15/boss survival!
/// 2. Automatically re-ranks the top `top_k_tier_b` (`16..32`) Tier-A survivors through full
///    bit-exact `poe2_sim` Kernel D MT19937 Pinnacle + T15 Map simulation (Tier B) in parallel!
/// 3. Writes sorted Top-K finalists into `out_ranked` and timings + base incumbent Tier-B score
///    into `out_summary`. Returns number of ranked finalists written (`>= 0`) or `-1` on error.
#[allow(clippy::too_many_arguments)]
#[no_mangle]
pub unsafe extern "C" fn poe2_funnel_screen_and_rerank(
    pd_handle: *const PatchDataHandle,
    base_build: *const CBuildReq,
    // Base flat arrays
    base_nodes_flat: *const u32,
    n_base_nodes: u32,
    base_attr_nids: *const u32,
    base_attr_ch: *const u8,
    n_base_attrs: u32,
    base_items_flat: *const CBuildItem,
    n_base_items: u32,
    base_affixes_flat: *const CAffixInst,
    n_base_affixes: u32,
    base_runes_flat: *const u32,
    n_base_runes: u32,
    base_slvls_flat: *const CSkillLevelBonus,
    n_base_slvls: u32,
    base_supports_flat: *const u32,
    n_base_supports: u32,
    base_conds_flat: *const u32,
    n_base_conds: u32,
    base_econds_flat: *const u32,
    n_base_econds: u32,
    base_mult_ids: *const u32,
    base_mult_vals: *const f64,
    n_base_mults: u32,
    base_extra_groups: *const CExtraSkillGroup,
    n_base_extra_groups: u32,
    base_verified_meta_opt: *const VerifiedSkillMeta,
    frozen_exotic_dps: f64,
    // Candidate coupled edits search space
    candidates_ptr: *const CFunnelCandidateSpec,
    n_candidates: u32,
    cand_add_nodes_flat: *const u32,
    n_cand_add_nodes: u32,
    cand_rem_nodes_flat: *const u32,
    n_cand_rem_nodes: u32,
    cand_repl_items_flat: *const CBuildItem,
    n_cand_repl_items: u32,
    cand_affixes_flat: *const CAffixInst,
    n_cand_affixes: u32,
    cand_runes_flat: *const u32,
    n_cand_runes: u32,
    cand_slvls_flat: *const CSkillLevelBonus,
    n_cand_slvls: u32,
    cand_repl_supports_flat: *const u32,
    n_cand_repl_supports: u32,
    cand_skip_sources_flat: *const u32,
    n_cand_skip_sources: u32,
    cand_extra_mods_flat: *const Mod,
    n_cand_extra_mods: u32,
    // Rules, GPU callback, sim params & tuning
    verified_rules_opt: *const VerifiedRulesConfig,
    gpu_boss_profile_opt: *const CGpuBossProfile,
    gpu_screen_cb: FunnelGpuScreenCb,
    gpu_user_data: *mut c_void,
    boss_params_opt: *const BossTrialParams,
    map_params_opt: *const MapRunParams,
    map_packs_ptr: *const MapPlanPackC,
    n_map_packs: u32,
    playstyle: u8,
    top_k_tier_b: u32,
    tier_b_boss_runs: i32,
    tier_b_map_runs: i32,
    seed: i64,
    n_threads: u32,
    // Outputs
    out_ranked: *mut CFunnelRankedOut,
    out_ranked_cap: u32,
    out_summary: *mut CFunnelSummary,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let t_total = Instant::now();
        if pd_handle.is_null() || base_build.is_null() || out_ranked.is_null() {
            return -1;
        }
        let nc = n_candidates as usize;
        if nc == 0 {
            if !out_summary.is_null() {
                *out_summary = CFunnelSummary::default();
            }
            return 0;
        }
        if candidates_ptr.is_null() || out_ranked_cap == 0 {
            return -1;
        }

        let pd = &(*pd_handle).data;
        let sl = |p: *const u32, n: u32| -> &[u32] {
            if n > 0 && !p.is_null() {
                slice::from_raw_parts(p, n as usize)
            } else {
                &[]
            }
        };

        let mut base_req = BuildAssemblyRequest::default();
        decode_c_build_req(
            &*base_build,
            sl(base_nodes_flat, n_base_nodes),
            sl(base_attr_nids, n_base_attrs),
            if n_base_attrs > 0 && !base_attr_ch.is_null() {
                slice::from_raw_parts(base_attr_ch, n_base_attrs as usize)
            } else {
                &[]
            },
            if n_base_items > 0 && !base_items_flat.is_null() {
                slice::from_raw_parts(base_items_flat, n_base_items as usize)
            } else {
                &[]
            },
            if n_base_affixes > 0 && !base_affixes_flat.is_null() {
                slice::from_raw_parts(base_affixes_flat, n_base_affixes as usize)
            } else {
                &[]
            },
            sl(base_runes_flat, n_base_runes),
            if n_base_slvls > 0 && !base_slvls_flat.is_null() {
                slice::from_raw_parts(base_slvls_flat, n_base_slvls as usize)
            } else {
                &[]
            },
            sl(base_supports_flat, n_base_supports),
            sl(base_conds_flat, n_base_conds),
            sl(base_econds_flat, n_base_econds),
            sl(base_mult_ids, n_base_mults),
            if n_base_mults > 0 && !base_mult_vals.is_null() {
                slice::from_raw_parts(base_mult_vals, n_base_mults as usize)
            } else {
                &[]
            },
            if n_base_extra_groups > 0 && !base_extra_groups.is_null() {
                slice::from_raw_parts(base_extra_groups, n_base_extra_groups as usize)
            } else {
                &[]
            },
            &mut base_req,
        );

        let rules = if verified_rules_opt.is_null() {
            VerifiedRulesConfig::default()
        } else {
            *verified_rules_opt
        };
        let base_meta_opt = if base_verified_meta_opt.is_null() {
            None
        } else {
            Some(*base_verified_meta_opt)
        };
        let gpu_boss = if gpu_boss_profile_opt.is_null() {
            GpuBossProfile::default()
        } else {
            let bp = &*gpu_boss_profile_opt;
            GpuBossProfile {
                boss_hp: bp.boss_hp,
                timeout_s: bp.timeout_s,
                dt: bp.dt,
                boss_hit_interval: bp.boss_hit_interval,
                boss_slam_interval: bp.boss_slam_interval,
                hit_phys: bp.hit_phys,
                hit_ele: bp.hit_ele,
                hit_chaos: bp.hit_chaos,
                slam_phys: bp.slam_phys,
                slam_ele: bp.slam_ele,
                slam_chaos: bp.slam_chaos,
                slam_dodge_p: bp.slam_dodge_p,
            }
        };
        let base_boss = if boss_params_opt.is_null() {
            default_boss_params()
        } else {
            *boss_params_opt
        };
        let base_map = if map_params_opt.is_null() {
            default_map_params()
        } else {
            *map_params_opt
        };
        let packs = if n_map_packs > 0 && !map_packs_ptr.is_null() {
            slice::from_raw_parts(map_packs_ptr, n_map_packs as usize)
        } else {
            &[]
        };
        let ps = playstyle_from_u8(playstyle);

        // Evaluate base incumbent first to determine whether exotic offensive freeze applies.
        let mut base_env = pd.new_calc_env();
        let mut base_scratch = AssemblyScratch::with_capacity(pd.stat_names.len());
        let base_calc = match pd.assemble_and_calc(&base_req, &mut base_env, &mut base_scratch) {
            Ok(o) => o,
            Err(_) => return -1,
        };
        let mut base_stats = EvalStats::from_full_calc(&base_calc);
        if let Some(bm) = base_meta_opt {
            base_stats.verified_meta = bm;
        }
        let freeze_exotic_anchor = if base_stats.needs_oracle {
            if frozen_exotic_dps > 0.0 && frozen_exotic_dps.is_finite() {
                frozen_exotic_dps
            } else if base_stats.dps > 0.0 {
                base_stats.dps
            } else {
                250_000.0
            }
        } else {
            0.0
        };
        if freeze_exotic_anchor > 0.0 {
            base_stats.dps = freeze_exotic_anchor;
            if base_stats.speed <= 0.0 {
                base_stats.speed = 2.0;
            }
        }

        let candidates = slice::from_raw_parts(candidates_ptr, nc);
        let c_add_nodes = sl(cand_add_nodes_flat, n_cand_add_nodes);
        let c_rem_nodes = sl(cand_rem_nodes_flat, n_cand_rem_nodes);
        let c_repl_items = if n_cand_repl_items > 0 && !cand_repl_items_flat.is_null() {
            slice::from_raw_parts(cand_repl_items_flat, n_cand_repl_items as usize)
        } else {
            &[]
        };
        let c_affixes = if n_cand_affixes > 0 && !cand_affixes_flat.is_null() {
            slice::from_raw_parts(cand_affixes_flat, n_cand_affixes as usize)
        } else {
            &[]
        };
        let c_runes = sl(cand_runes_flat, n_cand_runes);
        let c_slvls = if n_cand_slvls > 0 && !cand_slvls_flat.is_null() {
            slice::from_raw_parts(cand_slvls_flat, n_cand_slvls as usize)
        } else {
            &[]
        };
        let c_repl_sups = sl(cand_repl_supports_flat, n_cand_repl_supports);
        let c_skip_srcs = sl(cand_skip_sources_flat, n_cand_skip_sources);
        let c_extra_mods = if n_cand_extra_mods > 0 && !cand_extra_mods_flat.is_null() {
            slice::from_raw_parts(cand_extra_mods_flat, n_cand_extra_mods as usize)
        } else {
            &[]
        };

        // =========================================================================
        // TIER A: Zero-Lua parallel assembly + poe2_calcs + VerifiedRules (+ GPU params)
        // =========================================================================
        let t_a = Instant::now();
        let mut tier_a_stats: Vec<EvalStats> = vec![EvalStats::default(); nc];
        let mut tier_a_valid: Vec<u8> = vec![0u8; nc];
        let mut tier_a_scores: Vec<f64> = vec![f64::NEG_INFINITY; nc];
        let has_gpu_cb = gpu_screen_cb.is_some();
        let mut gpu_params_buf: Vec<f32> = if has_gpu_cb {
            vec![0.0f32; nc * 40]
        } else {
            Vec::new()
        };

        let stats_addr = tier_a_stats.as_mut_ptr() as usize;
        let valid_addr = tier_a_valid.as_mut_ptr() as usize;
        let scores_addr = tier_a_scores.as_mut_ptr() as usize;
        let gpu_addr = gpu_params_buf.as_mut_ptr() as usize;
        let frozen_count = AtomicUsize::new(0);
        let valid_count = AtomicUsize::new(0);

        let eval_tier_a_idx = |i: usize,
                               env: &mut poe2_calcs::CalcEnv,
                               scratch: &mut AssemblyScratch,
                               req_buf: &mut BuildAssemblyRequest| {
            let cs = &candidates[i];
            req_buf.clone_from(&base_req);

            // 1. Passive tree & keystones edits (remove first, then add unique)
            let rms = cs.rem_nodes_start as usize;
            let rme = rms.saturating_add(cs.rem_nodes_len as usize).min(c_rem_nodes.len());
            if rms < rme {
                let rem_slice = &c_rem_nodes[rms..rme];
                req_buf.allocated_nodes.retain(|n| !rem_slice.contains(n));
            }
            let ads = cs.add_nodes_start as usize;
            let ade = ads.saturating_add(cs.add_nodes_len as usize).min(c_add_nodes.len());
            if ads < ade {
                for &nid in &c_add_nodes[ads..ade] {
                    if !req_buf.allocated_nodes.contains(&nid) {
                        req_buf.allocated_nodes.push(nid);
                    }
                }
            }

            // 2. Replacement items (Uniques / crafted Rares + Affixes + Runes): exact slot subtraction!
            let ris = cs.repl_items_start as usize;
            let rie = ris.saturating_add(cs.repl_items_len as usize).min(c_repl_items.len());
            if ris < rie {
                for ci in &c_repl_items[ris..rie] {
                    let repl = decode_c_item(ci, c_affixes, c_runes, c_slvls);
                    if repl.slot != 0 {
                        req_buf.items.retain(|it| it.slot != repl.slot);
                    }
                    req_buf.items.push(repl);
                }
            }

            // 3. Replacement supports
            let rss = cs.repl_supports_start as usize;
            let rse = rss
                .saturating_add(cs.repl_supports_len as usize)
                .min(c_repl_sups.len());
            if rss < rse {
                req_buf.support_gem_idxs.clear();
                req_buf.support_gem_idxs.extend_from_slice(&c_repl_sups[rss..rse]);
            }

            if cs.override_gem_level > 0 {
                req_buf.main_gem_level = cs.override_gem_level;
            }
            if cs.override_active_count > 0 {
                req_buf.main_active_count = cs.override_active_count as u32;
            }

            if pd.assemble_into_env(req_buf, env, scratch).is_err() {
                return;
            }

            // 4. Explicit `skip_source_ids` subtraction + optional extra Mod overlay
            let sks = cs.skip_sources_start as usize;
            let ske = sks
                .saturating_add(cs.skip_sources_len as usize)
                .min(c_skip_srcs.len());
            if sks < ske {
                env.raw
                    .skip_player_source_ids
                    .extend_from_slice(&c_skip_srcs[sks..ske]);
            }
            let ems = cs.extra_mods_start as usize;
            let eme = ems
                .saturating_add(cs.extra_mods_len as usize)
                .min(c_extra_mods.len());
            if ems < eme {
                // Inject extra overlay mods cleanly into player_db via rebuild
                let mut merged_mods = env.player_db.mods.clone();
                merged_mods.extend_from_slice(&c_extra_mods[ems..eme]);
                let num_stats = pd.stat_names.len();
                env.player_db = poe2_moddb::ModDB::from_mods(
                    num_stats,
                    merged_mods,
                    env.player_db.tags.clone(),
                    env.player_db.var_lists.clone(),
                    env.player_db.ramps.clone(),
                );
            }

            let mut calc_out = run_full_calc(env);
            let mut st = EvalStats::from_full_calc(&calc_out);
            if let Some(bm) = base_meta_opt {
                st.verified_meta = bm;
                st.verified_meta.ignite_dps = calc_out.ignite_dps;
                st.verified_meta.total_dot_dps = calc_out.total_dot_dps;
            }

            // Exotic baseline freeze: when `needs_oracle == true`, freeze offensive baseline so
            // Tier A & Tier B STILL optimize passive tree, defenses, affixes, runes & survival!
            if st.needs_oracle {
                let anchor = if freeze_exotic_anchor > 0.0 {
                    freeze_exotic_anchor
                } else if frozen_exotic_dps > 0.0 && frozen_exotic_dps.is_finite() {
                    frozen_exotic_dps
                } else if st.dps > 0.0 {
                    st.dps
                } else {
                    250_000.0
                };
                st.dps = anchor;
                if st.speed <= 0.0 {
                    st.speed = 2.0;
                }
                calc_out.effective_dps = anchor;
                calc_out.speed = st.speed;
                frozen_count.fetch_add(1, Ordering::Relaxed);
            }

            let adj = apply_verified_rules(&st, &rules);
            let a_score = tier_a_screen_score(&adj, ps);

            *(stats_addr as *mut EvalStats).add(i) = st;
            *(valid_addr as *mut u8).add(i) = 1;
            *(scores_addr as *mut f64).add(i) = a_score;
            valid_count.fetch_add(1, Ordering::Relaxed);

            if has_gpu_cb {
                calc_out.effective_dps = adj.dps;
                calc_out.mana_cost = adj.mana_cost;
                calc_out.speed = adj.speed;
                let gp = fill_gpu_combat_params(&calc_out, &gpu_boss);
                let gptr = (gpu_addr as *mut f32).add(i * 40);
                slice::from_raw_parts_mut(gptr, 40).copy_from_slice(&gp);
            }
        };

        let threads = resolve_threads(n_threads).min(nc);
        if threads <= 1 || nc < 16 {
            let mut env = pd.new_calc_env();
            let mut scratch = AssemblyScratch::with_capacity(pd.stat_names.len());
            let mut req_buf = BuildAssemblyRequest::default();
            for i in 0..nc {
                eval_tier_a_idx(i, &mut env, &mut scratch, &mut req_buf);
            }
        } else {
            let next = AtomicUsize::new(0);
            let chunk = (nc / (threads * 4)).clamp(4, 32);
            std::thread::scope(|scope| {
                for _ in 0..threads {
                    let next_ref = &next;
                    let eval_ref = &eval_tier_a_idx;
                    scope.spawn(move || {
                        let mut env = pd.new_calc_env();
                        let mut scratch = AssemblyScratch::with_capacity(pd.stat_names.len());
                        let mut req_buf = BuildAssemblyRequest::default();
                        loop {
                            let start = next_ref.fetch_add(chunk, Ordering::Relaxed);
                            if start >= nc {
                                break;
                            }
                            let end = (start + chunk).min(nc);
                            for i in start..end {
                                eval_ref(i, &mut env, &mut scratch, &mut req_buf);
                            }
                        }
                    });
                }
            });
        }

        // Optional RTX 5070 Ti GPU megabatch Tier-A screening override
        let mut used_gpu_tier_a = 0u32;
        if let Some(cb) = gpu_screen_cb {
            let mut gpu_scores = vec![f64::NEG_INFINITY; nc];
            if cb(gpu_user_data, gpu_params_buf.as_ptr(), nc as u32, gpu_scores.as_mut_ptr()) == 1 {
                for i in 0..nc {
                    if tier_a_valid[i] != 0 && gpu_scores[i].is_finite() {
                        tier_a_scores[i] = gpu_scores[i];
                    }
                }
                used_gpu_tier_a = 1;
            }
        }

        let mut survivor_indices: Vec<usize> = (0..nc).filter(|&i| tier_a_valid[i] != 0).collect();
        survivor_indices.sort_by(|&a, &b| {
            tier_a_scores[b]
                .total_cmp(&tier_a_scores[a])
                .then_with(|| a.cmp(&b))
        });
        let k_req = if top_k_tier_b == 0 {
            16usize
        } else {
            top_k_tier_b as usize
        };
        let k_rerank = k_req.min(survivor_indices.len()).min(out_ranked_cap as usize);
        survivor_indices.truncate(k_rerank);
        let tier_a_ms = t_a.elapsed().as_secs_f64() * 1000.0;

        // =========================================================================
        // TIER B: Parallel bit-exact `poe2_sim` Kernel D MT19937 re-ranking!
        // =========================================================================
        let t_b = Instant::now();
        let br = tier_b_boss_runs.max(1);
        let mr = tier_b_map_runs.max(1);

        // Score base incumbent + Top-K survivors on the IDENTICAL Tier-B scale & seed!
        let mut tier_b_results = vec![CTierBResult::default(); k_rerank + 1];
        let tb_addr = tier_b_results.as_mut_ptr() as usize;
        let surv_ref = &survivor_indices;
        let stats_ref = &tier_a_stats;

        parallel_for(k_rerank + 1, n_threads, |slot| {
            let st_ref = if slot == 0 {
                &base_stats
            } else {
                &stats_ref[surv_ref[slot - 1]]
            };
            let res = eval_tier_b_one(
                st_ref, &rules, ps, &base_boss, &base_map, packs, br, mr, seed,
            );
            *(tb_addr as *mut CTierBResult).add(slot) = res;
        });

        let base_tier_b = tier_b_results[0];
        let mut ranked: Vec<CFunnelRankedOut> = Vec::with_capacity(k_rerank);
        for (pos, &cand_idx) in survivor_indices.iter().enumerate() {
            ranked.push(CFunnelRankedOut {
                candidate_index: cand_idx as u32,
                edit_id: candidates[cand_idx].edit_id,
                tier_a_score: tier_a_scores[cand_idx],
                tier_b: tier_b_results[pos + 1],
            });
        }
        ranked.sort_by(|a, b| {
            b.tier_b
                .tier_b_fitness
                .total_cmp(&a.tier_b.tier_b_fitness)
                .then_with(|| b.tier_a_score.total_cmp(&a.tier_a_score))
                .then_with(|| a.candidate_index.cmp(&b.candidate_index))
        });

        for (i, r) in ranked.iter().enumerate() {
            *out_ranked.add(i) = *r;
        }
        let tier_b_ms = t_b.elapsed().as_secs_f64() * 1000.0;
        let total_ms = t_total.elapsed().as_secs_f64() * 1000.0;

        if !out_summary.is_null() {
            *out_summary = CFunnelSummary {
                n_candidates: nc as u32,
                n_tier_a_valid: valid_count.load(Ordering::Relaxed) as u32,
                n_tier_b_reranked: k_rerank as u32,
                n_exotic_frozen: frozen_count.load(Ordering::Relaxed) as u32,
                used_gpu_tier_a,
                _pad: 0,
                tier_a_ms,
                tier_b_ms,
                total_ms,
                base_tier_b,
            };
        }

        ranked.len() as i32
    }))
    .unwrap_or(-1)
}
