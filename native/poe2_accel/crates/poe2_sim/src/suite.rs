//! Pure single-item full-suite simulation helpers (zero Python boundary crossings per map/boss).
//!
//! Designed so `poe2_accel_ffi` can fan items out deterministically across threads using
//! `std::thread::scope` and aggregate in index order for 100% bit-identical parallel vs serial output.

use crate::boss::boss_trial_loop;
use crate::map_run::map_run_packs_and_rares;
use crate::mt19937::MTState;
use crate::types::{
    BossScriptC, BossTrialParams, BossTrialResult, MapPlanC, MapRunParams, MapRunResult,
};

/// Result of one map run plus its optional map-boss encounter.
#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct MapSuiteItemResult {
    pub map: MapRunResult,
    pub boss: BossTrialResult,
    pub has_boss: i32,
    pub status: i32,
}

/// Deterministic aggregated metrics across a slice of `MapSuiteItemResult`.
#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct MapSuiteAggregate {
    pub completed_maps: i32,
    pub map_clears: i32,
    pub map_deaths: i32,
    pub first_attempt_clears: i32,
    pub boss_kills: i32,
    pub mana_starved_contacts: i32,
    pub first_failure_counts: [i32; 5],
    pub total_travel_t: f64,
    pub total_pack_t: f64,
    pub total_portal_penalty_t: f64,
    pub total_boss_elapsed_all: f64,
    pub total_boss_kill_ttk: f64,
    pub total_boss_dps: f64,
}

/// Derive a deterministic `use_rng` seed from a base `i64` seed (used when caller
/// does not supply a CPython SHA-512 `f"uses-{seed}"` `MTState`).
#[inline]
pub const fn derive_use_seed(seed: i64) -> i64 {
    (seed as u64)
        .wrapping_mul(0x9E37_79B9_7F4A_7C15_u64)
        .wrapping_add(0x5553_4553_u64) as i64
}

/// Run a single deterministic boss suite item (no script) with `seed`.
pub fn sim_boss_suite_item(
    params: &BossTrialParams,
    seed: i64,
    out: &mut BossTrialResult,
) -> i32 {
    sim_boss_suite_item_with_script(params, None, seed, out)
}

/// Run a single deterministic boss suite item with optional Pinnacle script and `seed`.
pub fn sim_boss_suite_item_with_script(
    params: &BossTrialParams,
    script: Option<&BossScriptC>,
    seed: i64,
    out: &mut BossTrialResult,
) -> i32 {
    let mut rng = MTState::from_seed_i64(seed);
    if params.has_uses != 0 {
        let mut use_rng = MTState::from_seed_i64(derive_use_seed(seed));
        boss_trial_loop(params, script, &mut rng, Some(&mut use_rng), out)
    } else {
        boss_trial_loop(params, script, &mut rng, None, out)
    }
}

/// Run a single deterministic boss suite item with caller-supplied MT19937 states
/// (allows exact CPython `random.Random(f"uses-{seed}")` parity).
pub fn sim_boss_suite_item_with_states(
    params: &BossTrialParams,
    script: Option<&BossScriptC>,
    rng: &mut MTState,
    use_rng: Option<&mut MTState>,
    out: &mut BossTrialResult,
) -> i32 {
    boss_trial_loop(params, script, rng, use_rng, out)
}

/// Run a single deterministic map suite item (packs + rares + optional boss using post-map state).
pub fn sim_map_suite_item(
    base_params: &MapRunParams,
    plan: &MapPlanC<'_>,
    boss_params: Option<&BossTrialParams>,
    seed: i64,
) -> MapSuiteItemResult {
    sim_map_suite_item_with_script(base_params, plan, boss_params, None, seed)
}

/// Run a single deterministic map suite item with optional scripted boss encounter.
pub fn sim_map_suite_item_with_script(
    base_params: &MapRunParams,
    plan: &MapPlanC<'_>,
    boss_params: Option<&BossTrialParams>,
    boss_script: Option<&BossScriptC>,
    seed: i64,
) -> MapSuiteItemResult {
    let mut rng = MTState::from_seed_i64(seed);
    let mut map_res = MapRunResult::default();
    let map_rc = map_run_packs_and_rares(base_params, plan.packs, &mut rng, &mut map_res);
    if map_rc != 0 {
        return MapSuiteItemResult {
            map: map_res,
            boss: BossTrialResult::default(),
            has_boss: 0,
            status: map_rc,
        };
    }

    let mut boss_res = BossTrialResult::default();
    let mut has_boss = 0;
    let mut boss_rc = 0;
    if map_res.dead == 0 {
        if let Some(bp) = boss_params {
            has_boss = 1;
            let mut carried = *bp;
            carried.init_life = map_res.life;
            carried.init_es = map_res.es;
            carried.init_mana = map_res.mana;
            carried.init_life_flask_charges = map_res.life_flask_charges;
            carried.init_mana_flask_charges = map_res.mana_flask_charges;
            carried.init_es_recharge_delay = map_res.es_recharge_delay;
            carried.init_ghost_shrouds = map_res.ghost_shrouds;
            carried.init_ghost_shroud_timer = map_res.ghost_shroud_timer;
            carried.init_ghost_regen_timer = map_res.ghost_regen_timer;
            carried.init_conv_cd = map_res.conv_cd_map;
            carried.init_conv_uninterruptible = map_res.conv_active;
            carried.init_ton_timer = map_res.ton_timer_map;
            carried.extra_portals = map_res.map_portals_left;

            if carried.has_uses != 0 {
                let mut use_rng = MTState::from_seed_i64(derive_use_seed(seed));
                boss_rc = boss_trial_loop(
                    &carried,
                    boss_script,
                    &mut rng,
                    Some(&mut use_rng),
                    &mut boss_res,
                );
            } else {
                boss_rc = boss_trial_loop(&carried, boss_script, &mut rng, None, &mut boss_res);
            }
        }
    }

    MapSuiteItemResult {
        map: map_res,
        boss: boss_res,
        has_boss,
        status: boss_rc,
    }
}

/// Deterministically fold per-item `BossTrialResult` values in exact slice order.
pub fn aggregate_boss_results(items: &[BossTrialResult]) -> BossTrialResult {
    let mut acc = BossTrialResult::default();
    for item in items {
        acc.kills += item.kills;
        acc.first_attempt_kills += item.first_attempt_kills;
        acc.survivals += item.survivals;
        acc.one_shot_deaths += item.one_shot_deaths;
        acc.attrition_deaths += item.attrition_deaths;
        acc.completed_runs += item.completed_runs;
        acc.total_kill_ttk += item.total_kill_ttk;
        acc.total_elapsed_all += item.total_elapsed_all;
        acc.elapsed_combat += item.elapsed_combat;
        acc.total_realized_dps += item.total_realized_dps;
        acc.total_mana_uptime += item.total_mana_uptime;
        acc.total_dmg_progress += item.total_dmg_progress;
    }
    acc
}

/// Deterministically fold per-item `MapSuiteItemResult` values in exact slice order.
pub fn aggregate_map_results(items: &[MapSuiteItemResult]) -> MapSuiteAggregate {
    let mut acc = MapSuiteAggregate::default();
    for item in items {
        if item.status != 0 {
            continue;
        }
        acc.completed_maps += 1;
        let map_dead = item.map.dead != 0;
        let boss_failed = item.has_boss != 0 && item.boss.kills < item.boss.completed_runs;
        if !map_dead && !boss_failed {
            acc.map_clears += 1;
            if item.map.had_death == 0 && (item.has_boss == 0 || item.boss.first_attempt_kills > 0)
            {
                acc.first_attempt_clears += 1;
            }
        }
        if map_dead || boss_failed {
            acc.map_deaths += 1;
        }
        if item.has_boss != 0 {
            acc.boss_kills += item.boss.kills;
            acc.total_boss_elapsed_all += item.boss.total_elapsed_all;
            acc.total_boss_kill_ttk += item.boss.total_kill_ttk;
            acc.total_boss_dps += item.boss.total_realized_dps;
        }
        acc.mana_starved_contacts += item.map.mana_starved_contacts;
        let fc = item.map.first_failure_code;
        if (0..5).contains(&fc) {
            acc.first_failure_counts[fc as usize] += 1;
        }
        acc.total_travel_t += item.map.travel_t;
        acc.total_pack_t += item.map.pack_t;
        acc.total_portal_penalty_t += item.map.portal_penalty_t;
    }
    acc
}
