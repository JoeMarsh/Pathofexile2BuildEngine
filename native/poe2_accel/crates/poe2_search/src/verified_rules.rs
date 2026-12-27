//! Registry-driven verified engine-layer multipliers (`#![no_std]`, `#[repr(C)]`).
//!
//! **CRITICAL INVARIANT:** ZERO rules are hardcoded ON inside Rust!
//! `VerifiedRulesConfig::default()` has `enabled_mask = 0` (every multiplier = 1.0).
//! Python's `official_credit.py` / `verified_interactions.json` is the sole source of truth
//! and passes the exact allowed bitmask + cautious rates via `VerifiedRulesConfig`.
//!
//! Mirrors the verified Python engine rules verbatim:
//! - `RULE_SPARK_REPEAT_HITS` (`spark_repeat_hits` — `src/poe2_engine/spark_hits.py`)
//! - `RULE_ENERGY_TRIGGERED_SPELL` (`energy_triggered_spell` + `second_skill_budgeted` — `energy_trigger.py`)
//! - `RULE_DOEDRE_TOADS` (`doedre_toads` + `doom_blast_on_recast` — `toads.py`)
//! - `RULE_GREENTUSK_PAIR_REFILL` (`greentusk_pair_refill` — `charge_cycle.py`)
//! - `RULE_HERALD_CHAYULA_DECAY_EK` (`herald_of_chayula_decay_any_attack` — `granted_synergies.py` + `blade_rotation.py`,
//!   strictly `Ethereal Knives` cautious `0.25` volley share; all other attacks earn `0` credit!)

use core::f64::consts::PI;
use poe2_moddb::math_nostd::{f64_clamp, f64_floor, f64_max, f64_min};

use crate::f64_exp;
use crate::types::EvalStats;

// =========================================================================
// Explicit Verified Rule Bitflags (passed from Python official_credit.py!)
// =========================================================================

pub const RULE_SPARK_REPEAT_HITS: u64 = 1 << 0;
pub const RULE_ENERGY_TRIGGERED_SPELL: u64 = 1 << 1;
pub const RULE_DOEDRE_TOADS: u64 = 1 << 2;
pub const RULE_GREENTUSK_PAIR_REFILL: u64 = 1 << 3;
pub const RULE_HERALD_CHAYULA_DECAY_EK: u64 = 1 << 4;
pub const RULE_ENERGY_SECOND_DRIVER: u64 = 1 << 5;

// Archetype dispatch tags (`VerifiedSkillMeta::archetype`)
pub const ARCHETYPE_GENERIC: u8 = 0;
pub const ARCHETYPE_SPARK: u8 = 1;
pub const ARCHETYPE_DOEDRE_TOADS: u8 = 2;
pub const ARCHETYPE_GREENTUSK_SPENDER: u8 = 3;
pub const ARCHETYPE_ETHEREAL_KNIVES: u8 = 4;
/// Any non-EK attack (e.g., Whirling Blades): strictly earns 0 Decay volley credit.
pub const ARCHETYPE_OTHER_ATTACK: u8 = 5;

// Prerequisite bitflags (`VerifiedSkillMeta::prereq_flags`)
pub const PREREQ_DOEDRE_UNDOING: u32 = 1 << 0;
pub const PREREQ_IMMINENT_DOOM: u32 = 1 << 1;
pub const PREREQ_SPELL_CASCADE: u32 = 1 << 2;
pub const PREREQ_NO_OTHER_CURSES: u32 = 1 << 3;
pub const PREREQ_HERALD_OF_CHAYULA: u32 = 1 << 4;
pub const PREREQ_ENERGY_SECOND_DRIVER: u32 = 1 << 5;
pub const PREREQ_GREENTUSK_PARRY_SOURCE: u32 = 1 << 6;
pub const PREREQ_GREENTUSK_SINGLE_CHARGE: u32 = 1 << 7;
pub const PREREQ_PERIODIC_DOT_MAIN: u32 = 1 << 8;
pub const PREREQ_SPARK_INELIGIBLE: u32 = 1 << 9;

// Exact Python engine constants
pub const SPARK_BASE_SPEED_MPS: f64 = 9.2;
pub const SPARK_LOCKOUT_S: f64 = 1.0;
pub const SPARK_PINNACLE_ARENA_RADIUS_M: f64 = 13.0;
pub const SPARK_BOSS_CONTACT_WIDTH_M: f64 = 1.2;

pub const DOEDRE_MOST_AREAS: f64 = 2.0;
pub const DOEDRE_MOST_CASTS: f64 = 4.0;
pub const DOOM_MAX_CASTS: f64 = 2.7;
pub const DEFAULT_DOEDRE_TOADS_RATE: f64 = 1.35;
pub const DEFAULT_DOOM_BLAST_RATE: f64 = 0.70;
pub const DEFAULT_GREENTUSK_REFILL_PAUSE_S: f64 = 0.90;
pub const DEFAULT_EK_DECAY_VOLLEY_SHARE: f64 = 0.25;
pub const DECAY_BUILD_SECONDS: f64 = 15.0;
pub const CONSUMED_IMMUNITY_SECONDS: f64 = 1.0;
pub const SUSTAINED_BOSS_HORIZON_SECONDS: f64 = 25.0;

const SECOND_DRIVER_GRID: [f64; 6] = [0.15, 0.25, 0.50, 0.75, 0.90, 1.0];

#[inline]
fn f64_ceil_nostd(x: f64) -> f64 {
    let f = f64_floor(x);
    if x > f {
        f + 1.0
    } else {
        f
    }
}

/// C-ABI verified-rules configuration populated dynamically from Python's
/// `official_credit.allowed(...)` / `verified_interactions.json`.
///
/// Default has `enabled_mask = 0` (ZERO unverified/hardcoded credit inside Rust!).
#[repr(C)]
#[derive(Copy, Clone, Debug, PartialEq)]
pub struct VerifiedRulesConfig {
    /// Bitmask of enabled `RULE_*` flags (`0` = all disabled).
    pub enabled_mask: u64,
    /// Cautious rate for `doedre_toads` (`verified_interactions.json` `validation.rate`, default `1.35`).
    pub doedre_toads_rate: f64,
    /// Cautious rate for `doom_blast_on_recast` (`0.70`; set `0.0` if `doom_blast_on_recast` is gated off).
    pub doom_blast_rate: f64,
    /// Cautious refill pause seconds for `greentusk_pair_refill` (default `0.90`).
    pub greentusk_refill_pause_s: f64,
    /// Cautious volley share for `herald_of_chayula_decay_any_attack` on `Ethereal Knives` (default `0.25`).
    pub ek_decay_volley_share: f64,
    /// Bounded Pinnacle arena radius in meters for `spark_repeat_hits` (default `13.0`).
    pub spark_arena_radius_m: f64,
}

impl Default for VerifiedRulesConfig {
    fn default() -> Self {
        Self {
            enabled_mask: 0,
            doedre_toads_rate: DEFAULT_DOEDRE_TOADS_RATE,
            doom_blast_rate: DEFAULT_DOOM_BLAST_RATE,
            greentusk_refill_pause_s: DEFAULT_GREENTUSK_REFILL_PAUSE_S,
            ek_decay_volley_share: DEFAULT_EK_DECAY_VOLLEY_SHARE,
            spark_arena_radius_m: SPARK_PINNACLE_ARENA_RADIUS_M,
        }
    }
}

impl VerifiedRulesConfig {
    #[inline(always)]
    pub const fn has_rule(&self, flag: u64) -> bool {
        (self.enabled_mask & flag) != 0
    }
}

/// C-ABI skill/trigger/duration/projectile metadata carried on `EvalStats` so Tier A and Tier B
/// score multi-skill archetypes honestly on realized DPS + Mana while obeying `VerifiedRulesConfig`.
#[repr(C)]
#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct VerifiedSkillMeta {
    /// Archetype code (`ARCHETYPE_*`).
    pub archetype: u8,
    pub _pad0: [u8; 3],
    /// Prerequisite bitflags (`PREREQ_*`).
    pub prereq_flags: u32,
    /// Ignite DoT DPS portion of `stats.dps` (unchanged by Spark repeat hits).
    pub ignite_dps: f64,
    /// Total DoT DPS portion of `stats.dps` (for periodic DoT 2nd-driver budgeting).
    pub total_dot_dps: f64,
    /// Skill duration in seconds (`Spark` / `Doedre's Undoing` / periodic DoT).
    pub skill_duration_s: f64,
    /// Projectile speed multiplier (`1.0` = base; `<= 0` treated as `1.0`).
    pub proj_speed_mod: f64,
    /// Effective projectile count (`Spark` / `Ethereal Knives`).
    pub proj_count: f64,
    /// Energy-triggered spell trigger rate (triggers/sec from CoEA/CoC).
    pub trigger_rate: f64,
    /// Energy-triggered spell average hit damage.
    pub trigger_avg_dmg: f64,
    /// Energy-triggered spell Mana cost per trigger.
    pub trigger_mana_cost: f64,
    /// Energy-triggered spell cooldown in seconds (`0` = none).
    pub trigger_cooldown_s: f64,
    /// Optional 2nd driver action rate (casts/attacks per sec).
    pub driver_action_rate: f64,
    /// Optional 2nd driver cooldown in seconds (`0` = none).
    pub driver_cooldown_s: f64,
    /// Optional 2nd driver Mana cost per use.
    pub driver_mana_cost: f64,
    /// Toads: cursed area count; Greentusk: required Frenzy charges per use.
    pub aux_a: f64,
    /// Toads: curse cast rate; Greentusk: charges gained per refill hit; EK Decay: `decay_on_hit`.
    pub aux_b: f64,
    /// Toads: activation delay s (`<= 0` = Windscream); Greentusk: refill speed; EK Decay: payoff cast rate.
    pub aux_c: f64,
    /// Toads: Doom Blast hit dmg; Greentusk: refill hit chance (`0..100`); EK Decay: blast dmg per 1.0 Decay.
    pub aux_d: f64,
    /// Toads: curse area limit (`0 < limit <= 2.0`); Greentusk: weapon swap s; EK Decay: volley overlap count.
    pub aux_e: f64,
    /// Toads: curse Mana cost per cast; Greentusk: refill Mana cost per attempt.
    pub aux_f: f64,
    /// Greentusk: single-charge damage gain multiplier (e.g., Glacial Lance charged / plain).
    pub aux_g: f64,
}

/// Cautious expected effective boss hits per Spark cast in a bounded `R=13m` Pinnacle arena.
/// Exact `#![no_std]` port of `src/poe2_engine/spark_hits.py::boss_hit_multiplier`.
pub fn spark_boss_hit_multiplier(
    duration_s: f64,
    proj_speed_mod: f64,
    proj_count: f64,
    arena_r: f64,
) -> f64 {
    if !duration_s.is_finite()
        || !proj_speed_mod.is_finite()
        || !proj_count.is_finite()
        || !arena_r.is_finite()
    {
        return 1.0;
    }
    if duration_s <= SPARK_LOCKOUT_S + 0.05
        || proj_speed_mod <= 0.0
        || proj_count < 1.0
        || arena_r <= 0.0
    {
        return 1.0;
    }
    let v = SPARK_BASE_SPEED_MPS * proj_speed_mod;
    let t0 = f64_min(0.5, 3.5 / f64_max(0.1, v));
    if duration_s - t0 <= SPARK_LOCKOUT_S {
        return 1.0;
    }
    let n_surv = f64_max(0.0, proj_count - 2.5);
    let bounce_gate = f64_clamp(
        (v * duration_s - 1.6 * arena_r) / (1.4 * arena_r),
        0.0,
        1.0,
    );
    let area = PI * arena_r * arena_r;
    let lam_eff = 0.72 * n_surv * (SPARK_BOSS_CONTACT_WIDTH_M * v) / area * bounce_gate;
    if lam_eff <= 1e-6 {
        return 1.0;
    }
    let mut hits = 1.0;
    let mut t_cur = t0 + SPARK_LOCKOUT_S;
    while t_cur < duration_s && hits < 6.0 {
        let w = duration_s - t_cur;
        let em = f64_exp(-lam_eff * w);
        let p_hit = 1.0 - em;
        hits += p_hit;
        let ew = (1.0 / lam_eff) - w * em / f64_max(1e-9, p_hit);
        t_cur += ew + SPARK_LOCKOUT_S;
    }
    let ceiling = f64_ceil_nostd(f64_max(1.0, duration_s - t0));
    f64_max(1.0, f64_min(6.0, f64_min(ceiling, hits)))
}

#[inline]
fn mana_resource_factor(stats: &EvalStats, mana_ps: f64) -> f64 {
    if mana_ps <= 1e-6 {
        return 1.0;
    }
    let avail = f64_max(0.0, stats.mana_regen)
        + f64_max(0.0, stats.mana) / SUSTAINED_BOSS_HORIZON_SECONDS;
    if avail <= 0.0 {
        return 0.0;
    }
    f64_min(1.0, avail / mana_ps)
}

/// Apply registry-gated verified engine-layer multipliers to `stats`, returning adjusted
/// `EvalStats` with realized DPS, speed, and Mana cost.
///
/// Guarantees:
/// - When `cfg.enabled_mask == 0`, returns `*stats` unchanged (zero unverified credit!).
/// - Every rule enforces its exact registry prerequisites before granting any credit.
/// - `RULE_HERALD_CHAYULA_DECAY_EK` applies strictly to `ARCHETYPE_ETHEREAL_KNIVES`
///   and grants `0` credit to `ARCHETYPE_OTHER_ATTACK` (e.g., Whirling Blades).
pub fn apply_verified_rules(stats: &EvalStats, cfg: &VerifiedRulesConfig) -> EvalStats {
    let mut out = *stats;
    let meta = stats.verified_meta;
    // `doedre_toads` is a HARD ceiling/zeroing rule: when a Curse holds `Doedre's Undoing`,
    // PoB2 lists 4 explosions/s per area without checking Windscream (activation delay == 0),
    // cast-rate bounds, or whether `doedre_toads` is open. Unpaid/closed toads MUST zero `out.dps`
    // (matching Python `toads.py::price`), even when `cfg.enabled_mask == 0`!
    if meta.archetype == ARCHETYPE_DOEDRE_TOADS
        && (meta.prereq_flags & PREREQ_DOEDRE_UNDOING) != 0
    {
        let areas = f64_min(DOEDRE_MOST_AREAS, meta.aux_a);
        let casts = meta.aux_b;
        let delay = meta.aux_c;
        let listed = out.speed;
        let paid = cfg.has_rule(RULE_DOEDRE_TOADS)
            && listed > 0.0
            && areas > 0.0
            && casts > 0.0
            && casts <= DOEDRE_MOST_CASTS
            && delay <= 0.0
            && cfg.doedre_toads_rate > 0.0;
        if paid {
            let rate = f64_min(areas * cfg.doedre_toads_rate, 4.0 * casts);
            let share = rate / listed;
            let per_hit = casts / rate;
            let doom_prereqs = PREREQ_IMMINENT_DOOM | PREREQ_SPELL_CASCADE | PREREQ_NO_OTHER_CURSES;
            let doom_eligible = cfg.doom_blast_rate > 0.0
                && (meta.prereq_flags & doom_prereqs) == doom_prereqs
                && meta.aux_d > 0.0
                && meta.aux_e > 0.0
                && meta.aux_e <= DOEDRE_MOST_AREAS;
            let doom_dps = if doom_eligible {
                f64_min(casts, DOOM_MAX_CASTS) * cfg.doom_blast_rate * meta.aux_d
            } else {
                0.0
            };
            out.dps = out.dps * share + doom_dps;
            out.speed = rate;
            if meta.aux_f > 0.0 {
                out.mana_cost = meta.aux_f * per_hit;
            } else {
                out.mana_cost *= per_hit;
            }
        } else {
            out.dps = 0.0;
            if casts > 0.0 {
                out.speed = casts;
            }
            if meta.aux_f > 0.0 {
                out.mana_cost = meta.aux_f;
            }
        }
        return out;
    }
    if cfg.enabled_mask == 0 {
        return out;
    }
    let arena_r = if cfg.spark_arena_radius_m > 0.0 {
        cfg.spark_arena_radius_m
    } else {
        SPARK_PINNACLE_ARENA_RADIUS_M
    };

    // 1. `spark_repeat_hits` (bounded R=13m repeat boss hits on Spark's own hit DPS; Ignite & secondary skills unchanged)
    let mut spark_mult_for_driver = 1.0;
    if cfg.has_rule(RULE_SPARK_REPEAT_HITS)
        && meta.archetype == ARCHETYPE_SPARK
        && (meta.prereq_flags & PREREQ_SPARK_INELIGIBLE) == 0
        && out.dps > 0.0
        && out.speed > 0.0
    {
        let ps = if meta.proj_speed_mod > 0.0 {
            meta.proj_speed_mod
        } else {
            1.0
        };
        let pc = if meta.proj_count > 1.0 {
            meta.proj_count
        } else {
            1.0
        };
        let mult = spark_boss_hit_multiplier(meta.skill_duration_s, ps, pc, arena_r);
        if mult > 1.0 + 1e-6 {
            spark_mult_for_driver = mult;
            // Bound scaling strictly to Spark's own DPS when `aux_a` provides `main.own_dps`.
            let own_cap = if meta.aux_a > 0.0 {
                f64_min(out.dps, meta.aux_a)
            } else {
                out.dps
            };
            let other_dps = f64_max(0.0, out.dps - own_cap);
            let ignite = f64_clamp(meta.ignite_dps, 0.0, own_cap);
            let hit_dps = f64_max(0.0, own_cap - ignite);
            out.dps = hit_dps * mult + ignite + other_dps;
        }
    }

    // 2. `energy_triggered_spell` (main driver `one_hit_per_use` + separately gated `second_skill_budgeted`)
    let is_second_driver = (meta.prereq_flags & PREREQ_ENERGY_SECOND_DRIVER) != 0;
    let energy_allowed = if is_second_driver {
        cfg.has_rule(RULE_ENERGY_SECOND_DRIVER)
    } else {
        cfg.has_rule(RULE_ENERGY_TRIGGERED_SPELL)
    };
    if energy_allowed
        && meta.trigger_rate > 0.0
        && meta.trigger_avg_dmg > 0.0
        && out.speed > 0.0
    {
        if !is_second_driver {
            let mut rate = meta.trigger_rate * spark_mult_for_driver;
            if meta.trigger_cooldown_s > 0.0 {
                rate = f64_min(rate, 1.0 / meta.trigger_cooldown_s);
            }
            if rate > 0.0 && rate.is_finite() {
                let added_dps = rate * meta.trigger_avg_dmg;
                let extra_mana_per_use = (rate * f64_max(0.0, meta.trigger_mana_cost)) / out.speed;
                if added_dps.is_finite() && extra_mana_per_use.is_finite() {
                    out.dps += added_dps;
                    out.mana_cost += extra_mana_per_use;
                }
            }
        } else if meta.driver_action_rate > 0.0 && meta.driver_action_rate.is_finite() {
            let base_dps = out.dps;
            let base_mana_ps = f64_max(0.0, out.mana_cost) * out.speed;
            let base_sust = base_dps * mana_resource_factor(&out, base_mana_ps);

            let u_max = if meta.driver_cooldown_s > 0.0 {
                f64_min(1.0, (1.0 / meta.driver_action_rate) / meta.driver_cooldown_s)
            } else {
                1.0
            };
            let max_src_rate = if meta.driver_cooldown_s > 0.0 {
                f64_min(meta.driver_action_rate, 1.0 / meta.driver_cooldown_s)
            } else {
                meta.driver_action_rate
            };
            let dot_share = if base_dps > 0.0 {
                f64_clamp(meta.total_dot_dps / f64_max(1.0, base_dps), 0.0, 1.0)
            } else {
                0.0
            };
            let is_periodic_dot = (meta.prereq_flags & PREREQ_PERIODIC_DOT_MAIN) != 0
                || (meta.skill_duration_s > 0.0 && dot_share >= 0.65);
            let refresh_share = if is_periodic_dot && meta.skill_duration_s > 0.0 {
                f64_min(
                    1.0,
                    (1.0 / f64_max(0.05, out.speed)) / f64_max(0.5, meta.skill_duration_s),
                )
            } else {
                1.0
            };

            let mut grid = [0.0f64; 7];
            let mut n_grid = 6usize;
            for i in 0..6 {
                grid[i] = f64_clamp(SECOND_DRIVER_GRID[i] * u_max, 0.0, 1.0);
            }
            if is_periodic_dot && refresh_share < 1.0 {
                let sweet = f64_clamp(1.0 - refresh_share, 0.0, u_max);
                if sweet > 0.0 {
                    grid[6] = sweet;
                    n_grid = 7;
                }
            }

            let mut best_sust = base_sust * (1.0 + 1e-9);
            let mut best_dps = base_dps;
            let mut best_mana_cost = out.mana_cost;
            let mut improved = false;

            if u_max > 0.0 {
                for &u in &grid[..n_grid] {
                    if u <= 0.0 {
                        continue;
                    }
                    let alpha = u / u_max;
                    let mut rate_trig = alpha * meta.trigger_rate;
                    if meta.trigger_cooldown_s > 0.0 {
                        rate_trig = f64_min(rate_trig, 1.0 / meta.trigger_cooldown_s);
                    }
                    let rate_src = alpha * max_src_rate;
                    let rem = f64_max(0.0, 1.0 - u);
                    let (main_dps_u, main_cost_share) = if is_periodic_dot {
                        let dot_uptime = if rem >= refresh_share {
                            1.0
                        } else {
                            rem / f64_max(1e-6, refresh_share)
                        };
                        (
                            base_dps * (dot_share * dot_uptime + (1.0 - dot_share) * rem),
                            f64_max(refresh_share, rem),
                        )
                    } else {
                        (rem * base_dps, rem)
                    };
                    let dps_u = main_dps_u + rate_trig * meta.trigger_avg_dmg;
                    if !dps_u.is_finite() || dps_u <= 0.0 {
                        continue;
                    }
                    let mana_ps = main_cost_share * base_mana_ps
                        + rate_src * f64_max(0.0, meta.driver_mana_cost)
                        + rate_trig * f64_max(0.0, meta.trigger_mana_cost);
                    let sust_u = dps_u * mana_resource_factor(&out, mana_ps);
                    if sust_u > best_sust {
                        best_sust = sust_u;
                        best_dps = dps_u;
                        best_mana_cost = mana_ps / out.speed;
                        improved = true;
                    }
                }
            }
            if improved {
                out.dps = best_dps;
                out.mana_cost = best_mana_cost;
            }
        }
    }

    // 3. `doedre_toads` + `doom_blast_on_recast` handled above (always zeros unpaid toads).

    // 4. `greentusk_pair_refill` (`charge_cycle.py`)
    if cfg.has_rule(RULE_GREENTUSK_PAIR_REFILL)
        && meta.archetype == ARCHETYPE_GREENTUSK_SPENDER
        && (meta.prereq_flags & PREREQ_GREENTUSK_PARRY_SOURCE) != 0
    {
        let required = meta.aux_a;
        let per = meta.aux_b;
        let refill_speed = meta.aux_c;
        let refill_hit_pct = meta.aux_d;
        let swap_s = f64_max(0.0, meta.aux_e);
        let refill_mana = f64_max(0.0, meta.aux_f);
        let charged_gain = f64_max(1.0, meta.aux_g);
        if required > 0.0
            && per > 0.0
            && refill_speed > 0.0
            && refill_hit_pct > 0.0
            && out.speed > 0.0
        {
            let hit_p = f64_clamp(refill_hit_pct * 0.01, 1e-4, 1.0);
            let pause = if cfg.greentusk_refill_pause_s >= 0.0 {
                cfg.greentusk_refill_pause_s
            } else {
                DEFAULT_GREENTUSK_REFILL_PAUSE_S
            };
            let swap = 2.0 * swap_s + pause;
            let is_single_charge = (meta.prereq_flags & PREREQ_GREENTUSK_SINGLE_CHARGE) != 0;
            if is_single_charge {
                // Single-charge spender (e.g. Glacial Lance): 1 Engage generates `n = per` charges (e.g. 3 @ L16+),
                // funding `n` charged attacks per refill cycle (matching `charge_cycle.py::single_cycle`).
                let n = f64_max(1.0, per);
                let attempts = 1.0 / hit_p;
                let setup = attempts / refill_speed;
                let attack = n / out.speed;
                let period = attack + setup + swap;
                if period > 0.0 && period.is_finite() {
                    let uptime = f64_clamp(attack / period, 0.0, 1.0);
                    let net_mult = charged_gain * uptime;
                    if net_mult > 1.0 {
                        out.dps *= net_mult;
                        out.mana_cost += (attempts * refill_mana) / n;
                        out.speed = n / period;
                    }
                }
            } else {
                let uses = f64_ceil_nostd(required / per);
                let attempts = uses / hit_p;
                let setup = attempts / refill_speed;
                let attack = 1.0 / out.speed;
                let period = attack + setup + swap;
                if period > 0.0 && period.is_finite() {
                    let uptime = f64_clamp(attack / period, 0.0, 1.0);
                    out.dps *= uptime;
                    out.mana_cost += attempts * refill_mana;
                    out.speed = 1.0 / period;
                }
            }
        }
    }

    // 5. `herald_of_chayula_decay_any_attack` — STRICTLY `Ethereal Knives` cautious `0.25` volley share!
    //    Any other attack (`ARCHETYPE_OTHER_ATTACK`, e.g. Whirling Blades) earns 0 credit!
    if cfg.has_rule(RULE_HERALD_CHAYULA_DECAY_EK)
        && meta.archetype == ARCHETYPE_ETHEREAL_KNIVES
        && (meta.prereq_flags & PREREQ_HERALD_OF_CHAYULA) != 0
    {
        let decay_on_hit = meta.aux_b;
        let payoff_rate = meta.aux_c;
        let blast_dmg_per_decay = meta.aux_d;
        let volley = f64_max(1.0, meta.aux_e);
        let proj_count = f64_max(1.0, meta.proj_count);
        let share = f64_clamp(cfg.ek_decay_volley_share, 0.0, 1.0);
        if decay_on_hit > 0.0
            && payoff_rate > 0.0
            && blast_dmg_per_decay > 0.0
            && share > 0.0
            && out.speed > 0.0
            && out.hit_chance > 0.0
        {
            let fed = f64_min(volley, f64_max(1.0, share * proj_count));
            let build_s = DECAY_BUILD_SECONDS;
            let cycle = build_s + 1.0 / payoff_rate;
            let landed = 1.0 - f64_min(build_s, CONSUMED_IMMUNITY_SECONDS) / build_s;
            let hit_p = f64_clamp(out.hit_chance * 0.01, 0.0, 1.0);
            let weapon_hits = build_s * out.speed * volley;
            let amount = decay_on_hit * hit_p * weapon_hits * (fed / volley) * landed;
            let direct = out.dps * build_s;
            let blast_dmg = amount * blast_dmg_per_decay;
            let new_dps = (direct + blast_dmg) / cycle;
            if new_dps.is_finite() && new_dps > out.dps {
                out.dps = new_dps;
            }
        }
    }

    out
}
