//! Real `poe2_sim` combat simulation fitness & GPU megabatch callback interface.
//!
//! Replaces proxy DPS/EHP ranking inside the Rust inner loop with actual
//! `poe2_sim::boss_trial_loop` and `poe2_sim::map_run_packs_and_rares` runs
//! using deterministic CPython 3.12 MT19937 per-index seeds.

use poe2_sim::{
    boss_trial_loop, map_run_packs_and_rares, BossTrialParams, BossTrialResult, MTState,
    MapPlanPackC, MapRunParams, MapRunResult, MitigationCurve,
};

use crate::f64_log10;
use crate::types::{EvalStats, Playstyle, SimMetrics};
use crate::verified_rules::{apply_verified_rules, VerifiedRulesConfig};

/// Trait allowing the native host or GPU megabatch backend (e.g., RTX 5070 Ti FP32+Philox)
/// to score flat candidate batches without adding CUDA or `std` dependencies to `poe2_search`.
pub trait GpuBatchScoreProvider {
    /// Populate `out_sim[..stats.len()]` for a flat batch of candidate `EvalStats`.
    /// Return `true` if handled, or `false` to fall back cleanly to CPU `poe2_sim`.
    fn score_batch(
        &mut self,
        stats: &[EvalStats],
        playstyle: Playstyle,
        boss_trials: i32,
        map_trials: i32,
        seed: i64,
        out_sim: &mut [SimMetrics],
    ) -> bool;
}

/// Default pure-Rust CPU provider backed by exact `poe2_sim` MT19937 trials.
pub struct CpuSimScoreProvider<'a> {
    pub base_boss: &'a BossTrialParams,
    pub base_map: &'a MapRunParams,
    pub map_packs: &'a [MapPlanPackC],
    pub verified_rules: VerifiedRulesConfig,
}

impl<'a> GpuBatchScoreProvider for CpuSimScoreProvider<'a> {
    fn score_batch(
        &mut self,
        stats: &[EvalStats],
        playstyle: Playstyle,
        boss_trials: i32,
        map_trials: i32,
        seed: i64,
        out_sim: &mut [SimMetrics],
    ) -> bool {
        let n = stats.len().min(out_sim.len());
        for i in 0..n {
            let adj = apply_verified_rules(&stats[i], &self.verified_rules);
            let mut m = run_real_combat_sim(
                &adj,
                self.base_boss,
                self.base_map,
                self.map_packs,
                boss_trials,
                map_trials,
                seed,
            );
            m.sim_fitness = compute_real_combat_fitness(&adj, &m, playstyle);
            out_sim[i] = m;
        }
        true
    }
}

/// Baseline realistic PoE2 Pinnacle boss parameters for headless search & tests.
pub fn default_boss_params() -> BossTrialParams {
    let pool = 4500.0;
    BossTrialParams {
        runs: 1,
        extra_portals: 0,
        stop_on_death: 0,
        dt: 0.10,
        boss_hp: 8_000_000.0,
        boss_timeout_seconds: 90.0,
        damage_required: 8_000_000.0,
        eff_boss_hit_interval: 1.8,
        eff_boss_slam_interval: 6.5,
        boss_interval_mult: 1.0,
        enfeeble_boss_dmg_mult: 1.0,
        base_phys_hit: 1800.0,
        base_ele_hit: 2200.0,
        base_chaos_hit: 900.0,
        slam_phys: 4500.0,
        slam_ele: 4800.0,
        slam_chaos: 1400.0,
        arena_dot_eff_ps: 140.0,
        arena_tick: 0.25,
        max_life: 3500.0,
        max_es: 1000.0,
        es_cap: 1000.0,
        max_mana: 800.0,
        pool,
        mom_frac: 0.0,
        chaos_es_mult: 2.0,
        init_life: 3500.0,
        init_es: 1000.0,
        init_mana: 800.0,
        init_life_flask_charges: 60.0,
        init_mana_flask_charges: 60.0,
        phys_taken: MitigationCurve {
            mode: 2,
            _pad: 0,
            max_hit: 6000.0,
            pool,
            armour: 4000.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 1.0,
            other_mult: 1.0,
        },
        ele_taken: MitigationCurve {
            mode: 1,
            _pad: 0,
            max_hit: 18_000.0,
            pool,
            armour: 0.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 0.25,
            other_mult: 1.0,
        },
        chaos_taken: MitigationCurve {
            mode: 1,
            _pad: 0,
            max_hit: 7500.0,
            pool,
            armour: 0.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 0.60,
            other_mult: 1.0,
        },
        calm_taken: 1.0,
        hit_taken: 1.0,
        dmg_taken_on_block: 0.0,
        deflect_mult: 0.60,
        kite_avoid_p: 0.25,
        slam_dodge_p: 0.65,
        dodge_pause_s: 0.60,
        rec_m: 1.0,
        es_delay_cfg: 4.0,
        es_recharge_ps: 125.0,
        mana_gain: 12.0,
        mana_needed: 6.0,
        raw_skill_cost: 60.0,
        mana_flask_at: 0.35,
        life_flask_at: 0.55,
        life_flask_total: 880.0,
        mana_flask_total: 480.0,
        life_flask_rate: 220.0,
        mana_flask_rate: 120.0,
        lf_capacity: 60.0,
        lf_cost: 20.0,
        lf_duration: 4.0,
        lf_regen: 220.0,
        lf_lasts: 1,
        mf_capacity: 60.0,
        mf_cost: 20.0,
        mf_duration: 4.0,
        mf_regen: 120.0,
        mf_lasts: 1,
        life_regen_tick: 12.0,
        es_regen_tick: 0.0,
        base_uptime: 0.78,
        damage_tick: 40_000.0,
        flows: 1.0,
        ..BossTrialParams::default()
    }
}

/// Baseline realistic Juiced T15 map encounter parameters for headless search & tests.
pub fn default_map_params() -> MapRunParams {
    let pool = 4500.0;
    MapRunParams {
        eff_num_packs: 18,
        mobs_per_pack: 10,
        num_rares: 4,
        has_map_plan: 0,
        has_device: 1,
        init_portals_left: 6,
        mob_hp: 45_000.0,
        rare_hp: 1_800_000.0,
        pack_hit: 1_600.0,
        rare_burst_hit: 3_600.0,
        boss_timeout_seconds: 120.0,
        eff_pack_dist: 14.0,
        move_mps: 5.0,
        travel_scale: 1.0,
        coverage: 7.0,
        sc_mspd: 1.0,
        sc_mdmg: 1.0,
        sc_rare_hp: 1.0,
        sc_rec: 1.0,
        sc_shock_p: 0.08,
        sc_ambush_p: 0.16,
        sc_ground_p: 0.12,
        max_life: 3500.0,
        max_es: 1000.0,
        es_cap: 1000.0,
        max_mana: 800.0,
        mom_frac: 0.0,
        chaos_es_mult: 2.0,
        stats_armour: 4000.0,
        stats_speed: 2.0,
        stats_hits_per_use: 1.0,
        stats_mana_cost: 30.0,
        phys_damage: MitigationCurve {
            mode: 2,
            _pad: 0,
            max_hit: 6000.0,
            pool,
            armour: 4000.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 1.0,
            other_mult: 1.0,
        },
        ele_damage: MitigationCurve {
            mode: 1,
            _pad: 0,
            max_hit: 18_000.0,
            pool,
            armour: 0.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 0.25,
            other_mult: 1.0,
        },
        chaos_damage: MitigationCurve {
            mode: 1,
            _pad: 0,
            max_hit: 7500.0,
            pool,
            armour: 0.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 0.60,
            other_mult: 1.0,
        },
        calm_taken: 1.0,
        hit_taken: 1.0,
        deflect_mult: 0.60,
        pressure_mult: 1.0,
        crit_chance: 0.05,
        crit_mult: 1.40,
        ele_res_mult: 1.0,
        chaos_res_mult: 1.0,
        eff_dps: 400_000.0,
        pack_curse_factor: 1.0,
        pack_base_dps: 400_000.0,
        pack_min_clear_s: 0.20,
        first_hit_s: 0.35,
        mana_drain_ps_map: 60.0,
        uses_mana: 1,
        mana_regen: 120.0,
        mana_kill: 15.0,
        pack_mana_income: 120.0,
        passive_life_regen: 120.0,
        life_kill: 25.0,
        es_delay_cfg: 4.0,
        es_recharge_map_ps: 125.0,
        flask_mult: 1.0,
        flask_gain_default: 1.0,
        lf_capacity: 60.0,
        lf_cost: 20.0,
        lf_duration: 4.0,
        lf_gain: 1.0,
        lf_regen: 220.0,
        lf_lasts: 1,
        life_flask_total: 880.0,
        mf_capacity: 60.0,
        mf_cost: 20.0,
        mf_duration: 4.0,
        mf_gain: 1.0,
        mf_regen: 120.0,
        mf_lasts: 1,
        mana_flask_total: 480.0,
        rare_dps: 400_000.0,
        rare_drain: 60.0,
        rare_income: 120.0,
        rare_first_hit: 0.40,
        rare_inc_dmg_mult: 1.0,
        rare_mana_regen: 120.0,
        rare_life_on_kill: 25.0,
        ..MapRunParams::default()
    }
}

#[inline]
fn safe_finite(v: f64, fallback: f64) -> f64 {
    if v.is_finite() {
        v
    } else {
        fallback
    }
}

#[inline]
fn effective_pool(stats: &EvalStats, mom_frac: f64) -> (f64, f64, f64, f64) {
    let eff_life = safe_finite(stats.life, 1.0).max(1.0);
    let eff_es = safe_finite(stats.es, 0.0).max(0.0);
    let eff_mana = safe_finite(stats.mana, 0.0).max(0.0);
    let mom = mom_frac.clamp(0.0, 1.0);
    // Match scoring.py: CI (1 Life) + MoM without EB does not shield Energy Shield.
    let mom_mana = if eff_life <= 1.5 && eff_es > 100.0 {
        0.0
    } else {
        eff_mana * mom
    };
    let pool = (eff_life + eff_es + mom_mana).max(1.0);
    (eff_life, eff_es, eff_mana, pool)
}

#[inline]
fn build_mitigation_curve(
    base: &MitigationCurve,
    pool: f64,
    max_hit: f64,
    armour: f64,
    res_pct: f64,
    is_phys: bool,
) -> MitigationCurve {
    let mh = safe_finite(max_hit, pool).max(1.0);
    if mh >= 1e8 {
        return MitigationCurve {
            mode: 0,
            _pad: 0,
            max_hit: 1e9,
            pool,
            armour: 0.0,
            armour_ratio: 10.0,
            max_pdr: 0.90,
            res_mult: 0.0,
            other_mult: 0.0,
        };
    }
    if is_phys && armour > 0.0 {
        let armour_ratio = if base.armour_ratio > 0.0 {
            base.armour_ratio
        } else {
            10.0
        };
        let max_pdr = if base.max_pdr > 0.0 && base.max_pdr < 1.0 {
            base.max_pdr
        } else {
            0.90
        };
        let pdr_at_mh = (armour / (armour + armour_ratio * mh)).min(max_pdr);
        let other_mult = ((pool / mh) / (1.0 - pdr_at_mh).max(0.05)).clamp(1e-4, 25.0);
        return MitigationCurve {
            mode: 2,
            _pad: 0,
            max_hit: mh,
            pool,
            armour,
            armour_ratio,
            max_pdr,
            res_mult: 1.0,
            other_mult,
        };
    }
    if !is_phys && base.mode == 2 && armour > 0.0 {
        // Preserve caller-configured armour-applies-to-elemental curve when requested.
        let armour_ratio = if base.armour_ratio > 0.0 {
            base.armour_ratio
        } else {
            10.0
        };
        let max_pdr = if base.max_pdr > 0.0 && base.max_pdr < 1.0 {
            base.max_pdr
        } else {
            0.90
        };
        let res_mult = (1.0 - res_pct / 100.0).clamp(0.05, 3.0);
        let pdr_at_mh = (armour / (armour + armour_ratio * mh * res_mult)).min(max_pdr);
        let other_mult = ((pool / mh) / (1.0 - pdr_at_mh).max(0.05)).clamp(1e-4, 25.0);
        return MitigationCurve {
            mode: 2,
            _pad: 0,
            max_hit: mh,
            pool,
            armour,
            armour_ratio,
            max_pdr,
            res_mult,
            other_mult,
        };
    }
    MitigationCurve {
        mode: 1,
        _pad: 0,
        max_hit: mh,
        pool,
        armour: 0.0,
        armour_ratio: 10.0,
        max_pdr: 0.90,
        res_mult: (1.0 - res_pct / 100.0).clamp(0.05, 3.0),
        other_mult: 1.0,
    }
}

#[inline]
fn scale_calm_hit_prob(new_calm: f64, base_calm: f64, base_hit: f64, cap: f64) -> (f64, f64) {
    let calm = safe_finite(new_calm, 0.0).clamp(0.0, cap);
    let hit = if base_calm > 1e-6 {
        (calm * (base_hit / base_calm)).clamp(0.0, cap)
    } else {
        calm
    };
    (calm, hit)
}

/// Update a base `BossTrialParams` from evaluated `EvalStats` while preserving encounter settings.
pub fn eval_stats_to_boss_params(stats: &EvalStats, base: &BossTrialParams) -> BossTrialParams {
    let mut p = *base;
    let dt = if p.dt > 0.0 { p.dt } else { 0.10 };
    p.dt = dt;
    if p.boss_timeout_seconds <= 0.0 {
        p.boss_timeout_seconds = 90.0;
    }
    if p.boss_hp <= 0.0 {
        p.boss_hp = 8_000_000.0;
    }
    if p.damage_required <= 0.0 {
        p.damage_required = p.boss_hp;
    }
    if p.boss_interval_mult <= 0.0 {
        p.boss_interval_mult = 1.0;
    }
    if p.enfeeble_boss_dmg_mult <= 0.0 {
        p.enfeeble_boss_dmg_mult = 1.0;
    }
    if p.rec_m <= 0.0 {
        p.rec_m = 1.0;
    }
    if p.calm_taken <= 0.0 {
        p.calm_taken = 1.0;
    }
    if p.hit_taken <= 0.0 {
        p.hit_taken = 1.0;
    }
    if p.deflect_mult <= 0.0 {
        p.deflect_mult = 0.60;
    }
    if p.chaos_es_mult <= 0.0 {
        p.chaos_es_mult = 2.0;
    }

    let (eff_life, eff_es, eff_mana, pool) = effective_pool(stats, p.mom_frac);
    let es_cap = if base.max_es > 0.0 && base.es_cap > base.max_es {
        eff_es * (base.es_cap / base.max_es)
    } else {
        eff_es
    };
    p.max_life = eff_life;
    p.max_es = eff_es;
    p.es_cap = es_cap;
    p.max_mana = eff_mana;
    p.pool = pool;
    p.init_life = eff_life;
    p.init_es = eff_es;
    p.init_mana = eff_mana;
    p.stats_evasion = safe_finite(stats.evasion, 0.0).max(0.0);

    if base.max_es > 0.0 && base.es_recharge_ps > 0.0 {
        p.es_recharge_ps = base.es_recharge_ps * (eff_es / base.max_es);
    }

    let worst_ele_res = stats.resists[1].min(stats.resists[2]).min(stats.resists[3]);
    let chaos_res = stats.resists[4];
    let armour = safe_finite(stats.armour, 0.0).max(0.0);

    p.phys_taken = build_mitigation_curve(&base.phys_taken, pool, stats.phys_max_hit, armour, 0.0, true);
    p.ele_taken = build_mitigation_curve(
        &base.ele_taken,
        pool,
        stats.ele_max_hit,
        armour,
        worst_ele_res,
        false,
    );
    p.chaos_taken = build_mitigation_curve(
        &base.chaos_taken,
        pool,
        stats.chaos_max_hit,
        0.0,
        chaos_res,
        false,
    );
    p.chaos_immune = if stats.chaos_max_hit >= 1e8 {
        1
    } else {
        0
    };

    let (ce, mut he) = scale_calm_hit_prob(stats.evade_chance / 100.0, base.calm_evade, base.hit_evade, 0.95);
    let ev_share = safe_finite(stats.evasion_after_hit, 1.0);
    if ev_share > 0.0 && (ev_share - 1.0).abs() > 1e-6 {
        he = if ce > 0.0 && ce < 0.95 {
            (0.95 * ev_share / (ev_share + 0.95 / ce - 1.0)).clamp(0.0, 0.95)
        } else {
            ce
        };
    }
    p.calm_evade = ce;
    p.hit_evade = he;

    let (mut cd, mut hd) = scale_calm_hit_prob(
        stats.deflect_chance / 100.0,
        base.calm_deflect,
        base.hit_deflect,
        0.95,
    );
    if (stats.post_hit_flags & 2) != 0 {
        hd = safe_finite(stats.deflect_after_hit / 100.0, 0.0).clamp(0.0, 0.95);
        if stats.deflect_chance >= 100.0 {
            cd = 0.0;
        }
    }
    p.calm_deflect = cd;
    p.hit_deflect = hd;

    let dt_after = safe_finite(stats.damage_taken_after_hit, 1.0);
    if dt_after > 0.0 && (dt_after - 1.0).abs() > 1e-6 {
        p.hit_taken = dt_after;
    }

    let stag_pct = safe_finite(stats.stagger_delay_pct, 0.0).clamp(0.0, 75.0);
    if stag_pct > 0.0 {
        let frac = stag_pct * 0.01;
        p.stagger_echo_ratio = frac / (1.0 - frac);
        p.stagger_delay_s = 4.0;
        p.stagger_is_dot = if (stats.post_hit_flags & 1) != 0 { 1 } else { 0 };
    }

    let bp = safe_finite(stats.block_chance / 100.0, 0.0).clamp(0.0, 0.90);
    p.block_p = bp;
    p.spell_block_p = if base.block_p > 1e-6 {
        (bp * (base.spell_block_p / base.block_p)).clamp(0.0, 0.90)
    } else {
        base.spell_block_p.clamp(0.0, 0.90)
    };

    // Scale boss DPS tick cleanly (preserving caller ailment split if present).
    let eff_dps = safe_finite(stats.dps, 0.0).max(1.0);
    let base_total_tick = base.damage_tick + base.ailment_tick;
    if base_total_tick > 0.0 && base.ailment_tick > 0.0 {
        let ail_share = (base.ailment_tick / base_total_tick).clamp(0.0, 1.0);
        p.damage_tick = eff_dps * dt * (1.0 - ail_share);
        p.ailment_tick = eff_dps * dt * ail_share;
    } else {
        p.damage_tick = eff_dps * dt;
        p.ailment_tick = 0.0;
        if p.flows <= 0.0 {
            p.flows = 1.0;
        }
    }
    if p.base_uptime <= 0.0 {
        p.base_uptime = 0.78;
    }

    // Mana economy update (speed spikes or high cost supports can starve mana uptime).
    if p.blood_magic != 0 || p.has_infernal_flame != 0 || eff_mana <= 0.0 {
        p.mana_gain = 0.0;
        p.mana_needed = 0.0;
        p.upkeep = 0.0;
        p.raw_skill_cost = 0.0;
    } else {
        let mana_regen_ps = safe_finite(stats.mana_regen, 0.0).max(0.0);
        let speed = safe_finite(stats.speed, 0.0).max(0.0);
        let cost = safe_finite(stats.mana_cost, 0.0).max(0.0);
        let drain_ps = cost * speed;
        p.mana_gain = mana_regen_ps * dt;
        p.mana_needed = drain_ps * dt;
        p.upkeep = 0.0;
        p.raw_skill_cost = drain_ps;
    }

    p
}

/// Update a base `MapRunParams` from evaluated `EvalStats` while preserving encounter settings.
pub fn eval_stats_to_map_params(stats: &EvalStats, base: &MapRunParams) -> MapRunParams {
    let mut p = *base;
    if p.move_mps <= 0.0 {
        p.move_mps = 4.5;
    }
    if p.travel_scale <= 0.0 {
        p.travel_scale = 1.0;
    }
    if p.coverage <= 0.0 {
        p.coverage = 6.0;
    }
    if p.sc_mspd <= 0.0 {
        p.sc_mspd = 1.0;
    }
    if p.sc_mdmg <= 0.0 {
        p.sc_mdmg = 1.0;
    }
    if p.sc_rare_hp <= 0.0 {
        p.sc_rare_hp = 1.0;
    }
    if p.sc_rec <= 0.0 {
        p.sc_rec = 1.0;
    }
    if p.pressure_mult <= 0.0 {
        p.pressure_mult = 1.0;
    }
    if p.pack_curse_factor <= 0.0 {
        p.pack_curse_factor = 1.0;
    }
    if p.rare_inc_dmg_mult <= 0.0 {
        p.rare_inc_dmg_mult = 1.0;
    }
    if p.calm_taken <= 0.0 {
        p.calm_taken = 1.0;
    }
    if p.hit_taken <= 0.0 {
        p.hit_taken = 1.0;
    }
    if p.deflect_mult <= 0.0 {
        p.deflect_mult = 0.60;
    }
    if p.chaos_es_mult <= 0.0 {
        p.chaos_es_mult = 2.0;
    }
    if p.mob_hp <= 0.0 {
        p.mob_hp = 35_000.0;
    }
    if p.rare_hp <= 0.0 {
        p.rare_hp = 650_000.0;
    }

    let (eff_life, eff_es, eff_mana, pool) = effective_pool(stats, p.mom_frac);
    let es_cap = if base.max_es > 0.0 && base.es_cap > base.max_es {
        eff_es * (base.es_cap / base.max_es)
    } else {
        eff_es
    };
    p.max_life = eff_life;
    p.max_es = eff_es;
    p.es_cap = es_cap;
    p.max_mana = eff_mana;
    p.stats_evasion = safe_finite(stats.evasion, 0.0).max(0.0);
    p.stats_armour = safe_finite(stats.armour, 0.0).max(0.0);
    p.stats_speed = safe_finite(stats.speed, 0.25).max(0.25);
    p.stats_mana_cost = safe_finite(stats.mana_cost, 0.0).max(0.0);

    if base.max_es > 0.0 && base.es_recharge_map_ps > 0.0 {
        p.es_recharge_map_ps = base.es_recharge_map_ps * (eff_es / base.max_es);
    }

    let worst_ele_res = stats.resists[1].min(stats.resists[2]).min(stats.resists[3]);
    let chaos_res = stats.resists[4];
    let armour = p.stats_armour;

    p.phys_damage = build_mitigation_curve(&base.phys_damage, pool, stats.phys_max_hit, armour, 0.0, true);
    p.ele_damage = build_mitigation_curve(
        &base.ele_damage,
        pool,
        stats.ele_max_hit,
        armour,
        worst_ele_res,
        false,
    );
    p.chaos_damage = build_mitigation_curve(
        &base.chaos_damage,
        pool,
        stats.chaos_max_hit,
        0.0,
        chaos_res,
        false,
    );
    p.chaos_immune = if stats.chaos_max_hit >= 1e8 { 1 } else { 0 };

    let (ce, mut he) = scale_calm_hit_prob(stats.evade_chance / 100.0, base.calm_evade, base.hit_evade, 0.95);
    let ev_share = safe_finite(stats.evasion_after_hit, 1.0);
    if ev_share > 0.0 && (ev_share - 1.0).abs() > 1e-6 {
        he = if ce > 0.0 && ce < 0.95 {
            (0.95 * ev_share / (ev_share + 0.95 / ce - 1.0)).clamp(0.0, 0.95)
        } else {
            ce
        };
    }
    p.calm_evade = ce;
    p.hit_evade = he;

    let (mut cd, mut hd) = scale_calm_hit_prob(
        stats.deflect_chance / 100.0,
        base.calm_deflect,
        base.hit_deflect,
        0.95,
    );
    if (stats.post_hit_flags & 2) != 0 {
        hd = safe_finite(stats.deflect_after_hit / 100.0, 0.0).clamp(0.0, 0.95);
        if stats.deflect_chance >= 100.0 {
            cd = 0.0;
        }
    }
    p.calm_deflect = cd;
    p.hit_deflect = hd;

    let dt_after = safe_finite(stats.damage_taken_after_hit, 1.0);
    if dt_after > 0.0 && (dt_after - 1.0).abs() > 1e-6 {
        p.hit_taken = dt_after;
    }

    let stag_pct = safe_finite(stats.stagger_delay_pct, 0.0).clamp(0.0, 75.0);
    if stag_pct > 0.0 {
        let frac = stag_pct * 0.01;
        p.has_stagger = 1;
        p.prevented_ratio = frac / (1.0 - frac);
        p.stagger_seconds = 4.0;
        p.stagger_is_dot = if (stats.post_hit_flags & 1) != 0 { 1 } else { 0 };
    }

    let bp = safe_finite(stats.block_chance / 100.0, 0.0).clamp(0.0, 0.90);
    p.block_p = bp;
    p.spell_block_p = if base.block_p > 1e-6 {
        (bp * (base.spell_block_p / base.block_p)).clamp(0.0, 0.90)
    } else {
        base.spell_block_p.clamp(0.0, 0.90)
    };

    let eff_dps = safe_finite(stats.dps, 0.0).max(1.0);
    p.eff_dps = eff_dps;
    p.pack_base_dps = if base.eff_dps > 0.0 && base.pack_base_dps > 0.0 {
        (eff_dps * (base.pack_base_dps / base.eff_dps)).max(1.0)
    } else {
        eff_dps
    };
    p.rare_dps = if base.eff_dps > 0.0 && base.rare_dps > 0.0 {
        (eff_dps * (base.rare_dps / base.eff_dps)).max(1.0)
    } else {
        eff_dps
    };

    if p.pack_use_s > 0.0 {
        p.pack_crit_chance = safe_finite(stats.crit_chance / 100.0, 0.0).clamp(0.0, 1.0);
        p.pack_crit_bonus = safe_finite(stats.crit_mult - 1.0, 0.0).max(0.0);
    }
    if p.rare_use_s > 0.0 {
        p.rare_crit_chance = safe_finite(stats.crit_chance / 100.0, 0.0).clamp(0.0, 1.0);
        p.rare_crit_bonus = safe_finite(stats.crit_mult - 1.0, 0.0).max(0.0);
    }

    let mana_regen_ps = safe_finite(stats.mana_regen, 0.0).max(0.0);
    let drain_ps = if p.uses_mana != 0 && eff_mana > 0.0 {
        safe_finite(stats.mana_cost, 0.0).max(0.0) * safe_finite(stats.speed, 0.0).max(0.0)
    } else {
        0.0
    };
    let pack_bonus_income = (base.pack_mana_income - base.mana_regen).max(0.0);
    let rare_bonus_income = (base.rare_income - base.rare_mana_regen).max(0.0);
    p.mana_regen = mana_regen_ps;
    p.rare_mana_regen = mana_regen_ps;
    p.mana_drain_ps_map = drain_ps;
    p.pack_mana_income = mana_regen_ps + pack_bonus_income;
    p.rare_drain = drain_ps;
    p.rare_income = mana_regen_ps + rare_bonus_income;

    // Avoid `-1` error when caller did not provide plan packs.
    if p.has_map_plan != 0 && p.eff_num_packs < 0 {
        p.eff_num_packs = 0;
    }

    p
}

/// Execute real `poe2_sim` boss and map loops after applying registry-gated `VerifiedRulesConfig`.
pub fn run_real_combat_sim_with_rules(
    stats: &EvalStats,
    rules: &VerifiedRulesConfig,
    playstyle: Playstyle,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    boss_trials: i32,
    map_trials: i32,
    seed: i64,
) -> (EvalStats, SimMetrics) {
    let adj = apply_verified_rules(stats, rules);
    let mut m = run_real_combat_sim(
        &adj,
        base_boss,
        base_map,
        map_packs,
        boss_trials,
        map_trials,
        seed,
    );
    m.sim_fitness = compute_real_combat_fitness(&adj, &m, playstyle);
    (adj, m)
}

/// Execute real `poe2_sim` boss and map loops using exact CPython 3.12 MT19937 per-index seeds.
pub fn run_real_combat_sim(
    stats: &EvalStats,
    base_boss: &BossTrialParams,
    base_map: &MapRunParams,
    map_packs: &[MapPlanPackC],
    boss_trials: i32,
    map_trials: i32,
    seed: i64,
) -> SimMetrics {
    let mut out = SimMetrics::default();

    // Boss trials (1 trial per deterministic per-index MT19937 seed).
    if boss_trials > 0 {
        let mut boss_p = eval_stats_to_boss_params(stats, base_boss);
        boss_p.runs = 1;

        let mut kills = 0i64;
        let mut survivals = 0i64;
        let mut one_shots = 0i64;
        let mut total_ttk = 0.0;
        let mut total_realized_dps = 0.0;
        let mut total_mana_uptime = 0.0;
        let mut completed = 0i64;

        for i in 0..boss_trials {
            let trial_seed = seed.wrapping_add(i as i64);
            let mut rng = MTState::from_seed_i64(trial_seed);
            let mut res = BossTrialResult::default();
            let rc = boss_trial_loop(&boss_p, None, &mut rng, None, &mut res);
            if rc != 0 {
                continue;
            }
            completed += 1;
            kills += res.kills as i64;
            survivals += res.survivals as i64;
            one_shots += res.one_shot_deaths as i64;
            total_ttk += res.total_kill_ttk;
            total_realized_dps += res.total_realized_dps;
            total_mana_uptime += res.total_mana_uptime;
        }

        if completed > 0 {
            let denom = completed as f64;
            out.boss_kill_rate = (kills as f64) / denom;
            out.boss_deathless_rate = (survivals as f64) / denom;
            out.boss_one_shot_rate = (one_shots as f64) / denom;
            out.boss_ttk = if kills > 0 {
                total_ttk / (kills as f64)
            } else {
                boss_p.boss_timeout_seconds
            };
            out.boss_realized_dps = total_realized_dps / denom;
            out.mana_uptime = (total_mana_uptime / denom).clamp(0.0, 1.0);
        }
    } else {
        out.mana_uptime = 1.0;
    }

    // Map trials (1 run per deterministic per-index MT19937 seed).
    if map_trials > 0 {
        let mut map_p = eval_stats_to_map_params(stats, base_map);
        if map_p.has_map_plan != 0 && (map_packs.len() as i32) < map_p.eff_num_packs {
            map_p.has_map_plan = 0;
        }
        let packs_slice = if map_p.has_map_plan != 0 {
            map_packs
        } else {
            &[]
        };

        let mut survived = 0i64;
        let mut cleared = 0i64;
        let mut died = 0i64;
        let mut total_map_time = 0.0;
        let mut completed = 0i64;

        for i in 0..map_trials {
            let trial_seed = seed.wrapping_add(1_000_003).wrapping_add(i as i64);
            let mut rng = MTState::from_seed_i64(trial_seed);
            let mut res = MapRunResult::default();
            let rc = map_run_packs_and_rares(&map_p, packs_slice, &mut rng, &mut res);
            if rc != 0 {
                continue;
            }
            completed += 1;
            let did_clear = res.dead == 0;
            let had_death = res.had_death != 0 || res.dead != 0;
            if did_clear {
                cleared += 1;
            }
            if had_death {
                died += 1;
            } else {
                survived += 1;
            }
            let elapsed = (res.travel_t + res.pack_t + res.portal_penalty_t).max(10.0);
            total_map_time += elapsed;
        }

        if completed > 0 {
            let denom = completed as f64;
            out.map_survival_rate = (survived as f64) / denom;
            out.map_clear_rate = (cleared as f64) / denom;
            out.map_death_rate = (died as f64) / denom;
            out.maps_per_hour = if total_map_time > 0.0 {
                3600.0 * (cleared as f64) / total_map_time
            } else {
                0.0
            };
        }
    }

    out.sim_fitness = compute_real_combat_fitness(stats, &out, Playstyle::Balanced);
    out
}

/// Real combat fitness mirroring PoE2 Build Engine `scoring.py` semantics with a hard survival cliff.
///
/// A fragile `3.9M DPS / 0% map survival` glass cannon is crushed far below a balanced
/// `400K DPS / 95%+ map survival` survivor in `Softcore`, `Balanced`, AND `Hardcore`.
pub fn compute_real_combat_fitness(
    stats: &EvalStats,
    sim: &SimMetrics,
    playstyle: Playstyle,
) -> f64 {
    let eff_dps = (0.55 * sim.boss_realized_dps.max(0.0) + 0.45 * stats.dps.max(0.0)).max(0.0);
    let dps_term = 18.0 * f64_log10(1.0 + eff_dps / 10_000.0);
    let kill_term = 22.0 * sim.boss_kill_rate.clamp(0.0, 1.0);
    let mph_term = 14.0 * f64_log10(1.0 + sim.maps_per_hour.max(0.0) / 4.0);
    let map_surv = sim.map_survival_rate.clamp(0.0, 1.0);
    let map_clear = sim.map_clear_rate.clamp(0.0, 1.0);
    let map_death = sim.map_death_rate.clamp(0.0, 1.0);
    let boss_surv = sim.boss_deathless_rate.clamp(0.0, 1.0);
    let boss_os = sim.boss_one_shot_rate.clamp(0.0, 1.0);
    let mana_up = sim.mana_uptime.clamp(0.0, 1.0);
    let stag_f = safe_finite(stats.stagger_delay_pct, 0.0).clamp(0.0, 75.0) * 0.01;
    let stagger_adj = if stag_f > 0.0 {
        let is_dot = (stats.post_hit_flags & 1) != 0;
        let red = if is_dot { (stag_f * 0.40).min(0.12) } else { (stag_f * 0.25).min(0.10) };
        (1.0 - stag_f) / (1.0 - red).max(0.75)
    } else {
        1.0
    };
    let mut adj_ehp = stats.ehp.max(0.0) * stagger_adj;
    let dt_after = safe_finite(stats.damage_taken_after_hit, 1.0);
    let ev_share = safe_finite(stats.evasion_after_hit, 1.0);
    if (ev_share > 0.0 && (ev_share - 1.0).abs() > 1e-6) || (dt_after > 0.0 && (dt_after - 1.0).abs() > 1e-6) {
        let evade = (stats.evade_chance / 100.0).clamp(0.0, 0.95);
        let ev_after = if ev_share > 0.0 && (ev_share - 1.0).abs() > 1e-6 && evade > 0.0 && evade < 0.95 {
            (0.95 * ev_share / (ev_share + 0.95 / evade - 1.0)).clamp(0.0, 0.95)
        } else {
            evade
        };
        let dt_div = if dt_after > 0.0 { dt_after } else { 1.0 };
        adj_ehp *= (1.0 - evade) / (1.0 - ev_after).max(0.05) / dt_div.max(0.05);
    }
    let ehp_term = 8.0 * f64_log10(1.0 + adj_ehp / 2_000.0);

    let mut score = match playstyle {
        Playstyle::Softcore => {
            dps_term * 1.15
                + kill_term
                + mph_term * 1.15
                + 38.0 * map_surv
                + 12.0 * map_clear
                + 24.0 * boss_surv
                + 10.0 * mana_up
                + ehp_term * 0.75
        }
        Playstyle::Balanced => {
            dps_term
                + kill_term
                + mph_term
                + 44.0 * map_surv
                + 12.0 * map_clear
                + 30.0 * boss_surv
                + 10.0 * mana_up
                + ehp_term
        }
        Playstyle::Hardcore => {
            dps_term * 0.65
                + kill_term * 0.85
                + mph_term * 0.60
                + 56.0 * map_surv
                + 10.0 * map_clear
                + 42.0 * boss_surv
                + 10.0 * mana_up
                + ehp_term * 1.65
        }
    };

    // Hard survival cliffs — impossible for raw DPS spikes to beat reliable survivors.
    let mut penalty = 0.0;
    match playstyle {
        Playstyle::Softcore => {
            if map_surv < 0.85 {
                penalty += 65.0 * (0.85 - map_surv) / 0.85;
            }
            if map_surv < 0.50 {
                penalty += 110.0 * (0.50 - map_surv) / 0.50;
            }
            penalty += boss_os * 45.0;
            penalty += (1.0 - boss_surv) * 18.0;
        }
        Playstyle::Balanced => {
            if map_surv < 0.92 {
                penalty += 85.0 * (0.92 - map_surv) / 0.92;
            }
            if map_surv < 0.65 {
                penalty += 140.0 * (0.65 - map_surv) / 0.65;
            }
            penalty += boss_os * 70.0;
            penalty += (1.0 - boss_surv) * 30.0;
        }
        Playstyle::Hardcore => {
            let any_death = map_death > 0.0 || boss_surv < 1.0 || boss_os > 0.0;
            if any_death {
                penalty += 250.0;
                penalty += 220.0 * map_death;
                penalty += 180.0 * (1.0 - boss_surv);
                penalty += 120.0 * boss_os;
            }
        }
    }

    // Over-reserved spirit & low mana uptime guardrails.
    if stats.spirit_unreserved < 0.0 {
        penalty += stats.spirit_unreserved.abs() * 1.5;
    }
    if mana_up < 0.55 {
        penalty += 30.0 * (0.55 - mana_up) / 0.55;
    }

    score -= penalty;
    if score.is_finite() {
        score
    } else {
        -1e6
    }
}
