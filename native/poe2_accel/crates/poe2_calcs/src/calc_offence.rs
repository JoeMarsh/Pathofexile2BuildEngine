//! Mirror of PoB2 Preview `src/Modules/CalcOffence.lua` — FULL from-scratch math!
//!
//! ZERO reads from `BuildSnapshot::baseline`. Computes every offence stat directly
//! from `player_db`, `skill_db`, `enemy_db`, `ActiveSkillConfig`, and `RawEnvInputs`:
//! - Base + added flat damage -> PoE2 conversion (`Phys->Light->Cold->Fire->Chaos`) + gain-as-extra
//! - Non-inheriting `INC` / `MORE` (`Damage`, `<Type>Damage`, `ElementalDamage`)
//! - `Accuracy` (`base + Dex*6`, inc/more) -> PoE2 `HitChance` (`clamp(round(acc*1.25/(acc+eva*0.3)*100), 5, 100)`)
//! - `CritChance` (permyriad rounding, cap, confirmed by `AccuracyHitChance/100`, Lucky, Bifurcate)
//! - `CritMultiplier` (`1 + max(0, base/100 * inc * more)`, enemy `SelfCritMultiplier`, `NoCritMultiplier`)
//! - `Speed` (`1 / (base_time / round2(inc*more) + add_time) * action_speed_mod`, cooldown & tick cap)
//! - Enemy effective multiplier per type (`resist`, `pen`, `DamageTaken` INC/MORE)
//! - `AverageHit`, `AverageDamage`, `TotalDPS`
//! - PoE2 Ailments from `Misc.lua` (`Ignite` 20%/s 5s, `Bleed` 30%/s 8s, `Poison` 20%/s 4s)
//! - `CombinedDPS` + multi-group `FullDpsAccumulator`!

use poe2_moddb::math_nostd::{f64_clamp, f64_floor, f64_max, f64_min, pob_round, pob_round2};
use poe2_moddb::{ConversionMatrix, DamageType, ModType, STAT_UNSET};

use crate::calc_active_skill::{
    apply_conversion_and_gain_matrix, build_conversion_table, resolve_base_damage, MinionConfig,
};
use crate::calc_setup::CalcEnv;
use crate::calc_tools::{calc_mod, calc_mods, damage_stats_for_types, pow_f};
use crate::calc_triggers::{calc_skill_cooldown, CooldownResult, CooldownStatIds, SERVER_TICK_RATE};

pub const ACCURACY_PER_DEX_BASE: f64 = 6.0;

// Exact PoE2 Preview `Data.lua:283-288` & `Misc.lua:90-101` constants:
pub const BLEED_PERCENT_BASE: f64 = 1800.0 / 60.0 / 100.0; // 0.30
pub const BLEED_DURATION_BASE: f64 = 8.0;
pub const POISON_PERCENT_BASE: f64 = 1200.0 / 60.0 / 100.0; // 0.20
pub const POISON_DURATION_BASE: f64 = 4.0;
pub const IGNITE_PERCENT_BASE: f64 = 1200.0 / 60.0 / 100.0; // 0.20
pub const IGNITE_DURATION_BASE: f64 = 5.0;
pub const IGNITE_CHANCE_MULTIPLIER: f64 = 20.0;
pub const BASE_FLAMMABILITY_DURATION: f64 = 8.0;
pub const DOT_DPS_CAP: f64 = 35_791_394.0;
const MOD_FLAG_DOT: u64 = 0x0000_0000_0000_0008;
const MOD_FLAG_AILMENT: u64 = 0x0000_0000_0000_0800;
const MOD_FLAG_MELEE: u64 = 0x0000_0000_0000_0100;
const MOD_FLAG_MELEE_HIT: u64 = 0x0000_0000_0000_1000;
const MOD_FLAG_WEAPON_MASK: u64 = 0x0000_000F_DFFF_0000;
const KW_FLAG_HIT: u32 = 0x0004_0000;
const KW_FLAG_AILMENT: u32 = 0x0008_0000;
const KW_FLAG_POISON: u32 = 0x0020_0000;
const KW_FLAG_BLEED: u32 = 0x0040_0000;
const KW_FLAG_IGNITE: u32 = 0x0080_0000;
const KW_FLAG_PHYS_DOT: u32 = 0x0100_0000;
const KW_FLAG_FIRE_DOT: u32 = 0x0800_0000;
const KW_FLAG_CHAOS_DOT: u32 = 0x1000_0000;

/// Mean total of the strongest `limit` out of `attempts` ailment applications.
/// Mirrors `strongestAilments` in `lua/engine_bridge.lua` (exact order-statistic
/// integral of `E[min(limit, #above x)]` over `x` via 128-panel Simpson's rule).
pub fn strongest_ailments(
    spans: &[f64],
    mut low: f64,
    crit_mult: f64,
    crit_chance: f64,
    chance_hit: f64,
    chance_crit: f64,
    attempts: f64,
    limit: usize,
) -> f64 {
    if limit == 0 || attempts <= 0.0 || !attempts.is_finite() {
        return 0.0;
    }
    let mut big = 0.0f64;
    for &w in spans {
        if w > big {
            big = w;
        }
    }
    let mut keep = [0.0f64; 5];
    let mut n = 0usize;
    let mut prod = 1.0f64;
    let mut fact = 1.0f64;
    let mut high = low;
    for &w in spans {
        if w <= 0.0 {
            continue;
        }
        if w > 0.02 * big && n < keep.len() {
            keep[n] = w;
            n += 1;
            prod *= w;
            fact *= n as f64;
            high += w;
        } else {
            low += w * 0.5;
            high += w * 0.5;
        }
    }
    let above = |x: f64| -> f64 {
        if x <= low {
            1.0
        } else if x >= high || n == 0 {
            0.0
        } else {
            let mut total = 0.0f64;
            let subsets = 1usize << n;
            for set in 0..subsets {
                let mut rest = x - low;
                let mut sign = 1.0f64;
                for (i, &kw) in keep[..n].iter().enumerate() {
                    if (set & (1usize << i)) != 0 {
                        rest -= kw;
                        sign = -sign;
                    }
                }
                if rest > 0.0 {
                    let mut p = 1.0f64;
                    for _ in 0..n {
                        p *= rest;
                    }
                    total += sign * p;
                }
            }
            1.0 - total / fact / prod
        }
    };
    let cm = if crit_mult > 0.0 { crit_mult } else { 1.0 };
    let lim_f = limit as f64;
    let counted = |count: f64, x: f64| -> f64 {
        let s = (1.0 - crit_chance) * chance_hit * above(x)
            + crit_chance * chance_crit * above(x / cm);
        if s <= 0.0 {
            return 0.0;
        }
        if s >= 1.0 - 1e-15 {
            return f64_min(lim_f, count);
        }
        let max_j = if (limit - 1) as f64 <= count {
            limit - 1
        } else {
            count as usize
        };
        let mut p = pow_f(1.0 - s, count);
        let mut missing = 0.0f64;
        for j in 0..=max_j {
            missing += (lim_f - j as f64) * p;
            p = p * (count - j as f64) / ((j + 1) as f64) * s / (1.0 - s);
        }
        lim_f - missing
    };
    let top = if crit_chance > 0.0 { high * cm } else { high };
    let total = |count: f64| -> f64 {
        if count <= 0.0 {
            return 0.0;
        }
        const STEPS: usize = 128;
        let h = (top - low) / (STEPS as f64);
        let mut sum = 0.0f64;
        for i in 0..=STEPS {
            let weight = if i == 0 || i == STEPS {
                1.0
            } else if i % 2 == 1 {
                4.0
            } else {
                2.0
            };
            sum += counted(count, low + (i as f64) * h) * weight;
        }
        low * counted(count, 0.0) + sum * h / 3.0
    };
    let whole = f64_floor(attempts);
    let rest = attempts - whole;
    total(whole) * (1.0 - rest) + if rest > 0.0 { total(whole + 1.0) * rest } else { 0.0 }
}

/// Exact PoE2 Preview `calcs.hitChance(evasion, accuracy)` (`CalcDefence.lua:33`).
#[inline]
pub fn player_hit_chance(evasion: f64, accuracy: f64) -> f64 {
    if accuracy < 0.0 {
        return 5.0;
    }
    let denom = accuracy + evasion * 0.3;
    if denom <= 0.0 {
        return 100.0;
    }
    let raw = (accuracy * 1.25) / denom * 100.0;
    f64_clamp(pob_round(raw), 5.0, 100.0)
}

#[derive(Copy, Clone, Debug, Default)]
pub struct AilmentOutputs {
    pub ignite_chance_pct: f64,
    pub ignite_duration: f64,
    pub ignite_dps: f64,
    pub bleed_chance_pct: f64,
    pub bleed_duration: f64,
    pub bleed_dps: f64,
    pub poison_chance_pct: f64,
    pub poison_duration: f64,
    pub poison_dps: f64,
    pub poison_max_stacks: f64,
    pub total_dot_dps: f64,
}

#[derive(Copy, Clone, Debug)]
pub struct OffenceOutputs {
    pub base_min: [f64; 5],
    pub base_max: [f64; 5],
    pub summed_min: [f64; 5],
    pub summed_max: [f64; 5],
    pub hit_min: [f64; 5],
    pub hit_max: [f64; 5],
    pub hit_avg: [f64; 5],
    pub crit_avg: [f64; 5],
    pub enemy_eff_mult: [f64; 5],
    pub accuracy: f64,
    pub accuracy_hit_chance: f64,
    pub hit_chance: f64,
    pub pre_effective_crit_chance: f64,
    pub crit_chance: f64,
    pub crit_multiplier: f64,
    pub action_speed_mod: f64,
    pub speed: f64,
    pub hit_speed: f64,
    pub hit_time: f64,
    pub channel_time: f64,
    pub channel_speed: f64,
    pub firing_rate: f64,
    pub effective_reload_time: f64,
    pub cooldown: CooldownResult,
    pub average_hit: f64,
    pub average_damage: f64,
    pub total_dps: f64,
    pub ailments: AilmentOutputs,
    pub combined_dps: f64,
    pub mana_cost: f64,
    pub minion_per_dps: f64,
    pub minion_active_count: u32,
    pub minion_life: f64,
    pub minion_total_dps: f64,
}

impl Default for OffenceOutputs {
    fn default() -> Self {
        Self {
            base_min: [0.0; 5],
            base_max: [0.0; 5],
            summed_min: [0.0; 5],
            summed_max: [0.0; 5],
            hit_min: [0.0; 5],
            hit_max: [0.0; 5],
            hit_avg: [0.0; 5],
            crit_avg: [0.0; 5],
            enemy_eff_mult: [1.0; 5],
            accuracy: 0.0,
            accuracy_hit_chance: 100.0,
            hit_chance: 100.0,
            pre_effective_crit_chance: 0.0,
            crit_chance: 0.0,
            crit_multiplier: 1.0,
            action_speed_mod: 1.0,
            speed: 0.0,
            hit_speed: 0.0,
            hit_time: 0.0,
            channel_time: 0.0,
            channel_speed: 0.0,
            firing_rate: 0.0,
            effective_reload_time: 0.0,
            cooldown: CooldownResult::default(),
            average_hit: 0.0,
            average_damage: 0.0,
            total_dps: 0.0,
            ailments: AilmentOutputs::default(),
            combined_dps: 0.0,
            mana_cost: 0.0,
            minion_per_dps: 0.0,
            minion_active_count: 0,
            minion_life: 0.0,
            minion_total_dps: 0.0,
        }
    }
}

/// Multi-group `FullDPS` accumulator mirroring PoB2 Preview `Calcs.lua:540-595`.
///
/// Direct hit DPS sums across active groups (`total_dps * active_count`), while
/// overlapping ailments (`Ignite`, `Bleed`, `Poison`, `Gas Cloud Poison`) take the
/// strongest contributor (`max`), capped at `DOT_DPS_CAP`, and the highest culling
/// multiplier applies across the combined sum.
#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct FullDpsAccumulator {
    pub hit_dps: f64,
    pub best_ignite_dps: f64,
    pub best_bleed_dps: f64,
    pub best_poison_dps: f64,
    pub best_gas_cloud_poison_dps: f64,
    pub total_dot_dps: f64,
    pub max_cull_mult: f64,
    pub total_dps: f64,
    pub group_count: u32,
}

impl FullDpsAccumulator {
    #[inline]
    pub fn add_group(&mut self, group_dps: f64, skill_count: u32) {
        if group_dps > 0.0 && group_dps.is_finite() {
            let mult = if skill_count > 1 {
                skill_count as f64
            } else {
                1.0
            };
            self.hit_dps += group_dps * mult;
            self.group_count += 1;
            self.finalize();
        }
    }

    /// Merge a full `OffenceOutputs` contribution with exact non-overlapping ailment rules.
    #[inline]
    pub fn add_offence(
        &mut self,
        off: &OffenceOutputs,
        skill_count: u32,
        is_gas_cloud_poison: bool,
        cull_mult: f64,
    ) {
        // Resolved minion `off.total_dps` already includes `minion_active_count`.
        let count = if off.minion_active_count > 0 {
            1.0
        } else {
            f64_max(1.0, skill_count as f64)
        };
        let mut contributed = false;
        if off.total_dps > 0.0 && off.total_dps.is_finite() {
            self.hit_dps += off.total_dps * count;
            contributed = true;
        }
        if off.ailments.ignite_dps > self.best_ignite_dps && off.ailments.ignite_dps.is_finite() {
            self.best_ignite_dps = off.ailments.ignite_dps;
            contributed = true;
        }
        if off.ailments.bleed_dps > self.best_bleed_dps && off.ailments.bleed_dps.is_finite() {
            self.best_bleed_dps = off.ailments.bleed_dps;
            contributed = true;
        }
        if is_gas_cloud_poison {
            if off.ailments.poison_dps > self.best_gas_cloud_poison_dps
                && off.ailments.poison_dps.is_finite()
            {
                self.best_gas_cloud_poison_dps = off.ailments.poison_dps;
                contributed = true;
            }
        } else if off.ailments.poison_dps > self.best_poison_dps
            && off.ailments.poison_dps.is_finite()
        {
            self.best_poison_dps = off.ailments.poison_dps;
            contributed = true;
        }
        if cull_mult > self.max_cull_mult && cull_mult.is_finite() {
            self.max_cull_mult = cull_mult;
        }
        if contributed {
            self.group_count += 1;
        }
        self.finalize();
    }

    #[inline]
    pub fn finalize(&mut self) -> f64 {
        self.total_dot_dps = f64_min(
            self.best_ignite_dps
                + self.best_bleed_dps
                + self.best_poison_dps
                + self.best_gas_cloud_poison_dps,
            DOT_DPS_CAP,
        );
        let cm = if self.max_cull_mult > 1.0 {
            self.max_cull_mult
        } else {
            1.0
        };
        self.total_dps = (self.hit_dps + self.total_dot_dps) * cm;
        self.total_dps
    }
}

/// Exact PoE2 Preview `physicalHitReduction` (`CalcOffence.lua:541-545`) for enemy Armour + flat PDR.
/// When `enemy_armour == 0.0`, returns `flat_pdr` unchanged (preserving snapshot compatibility).
#[inline]
fn enemy_phys_hit_reduction(raw_hit: f64, enemy_armour: f64, flat_pdr: f64) -> f64 {
    if enemy_armour == 0.0 {
        return flat_pdr;
    }
    let arm_dr = crate::calc_defence::armour_reduction_f(enemy_armour, f64_max(0.0, raw_hit));
    f64_clamp(flat_pdr + arm_dr, -100.0, 75.0)
}

/// Full from-scratch minion offence calculation (`CalcActiveSkill.lua` + `CalcPerform.lua` + `CalcOffence.lua`).
///
/// Aggregates:
/// - Player + support-gem `Minion:*` / `MinionDamage` / `MinionSpeed` / `MinionCrit*` / `MinionLife` / `Active*Limit`
///   modifiers via `env.minion_player_view(mc.mod_flags, mc.kw_flags)`
/// - Linked generic support gems (`Brutality`, `Heft`, `Heavy Swing`, `Rapid Attacks`, `Concentrated Area`,
///   `Elemental Focus`, `Cold Attunement`, `Rage`, etc.) and innate minion skill mods via
///   `env.minion_skill_view(mc.mod_flags, mc.kw_flags)` (strictly isolated from non-minion `player_db` stats!)
pub fn compute_minion_offence(env: &CalcEnv, mc: &MinionConfig, dex_val: f64) -> OffenceOutputs {
    let mpv = env.minion_player_view(mc.mod_flags, mc.kw_flags);
    let mpv0 = env.minion_player_view(0, 0);
    let msv = env.minion_skill_view(mc.mod_flags, mc.kw_flags);
    let msv0 = env.minion_skill_view(0, 0);
    let sv = env.skill_view();
    let pv = env.player_view();
    let ev = env.enemy_view();
    let ehv = env.enemy_db.query(&env.enemy_ctx).with_flags(mc.mod_flags, mc.kw_flags);
    let s = &env.stats;
    let ex = &env.extra;
    let sk = &env.skill;
    let raw = &env.raw;

    // 1. Resolve active minion count (explicit > limit-based > spirit-based > 1)
    let active_count: u32 = if mc.active_count > 0 {
        mc.active_count
    } else if sk.active_skill_count > 1 {
        sk.active_skill_count
    } else if mc.count_from_limit {
        let lim_ids = [mc.limit_stat_id, ex.active_minion_limit];
        let base_lim = mpv0.sum_multi(ModType::Base, &lim_ids)
            + env.minion_db.query(&env.ctx).with_flags(0, 0).sum(ModType::Base, mc.limit_stat_id);
        let lim_mod = calc_mod(&mpv0, &lim_ids);
        let lim = f64_floor(base_lim * lim_mod);
        if lim >= 1.0 { lim as u32 } else { 1 }
    } else if mc.spirit_cost_per_minion > 0.0 && env.last_unreserved_spirit > 0.0 {
        let res_ids = [
            ex.minion_reservation_eff,
            ex.minion_spirit_res_eff,
            ex.spirit_reservation_eff,
            ex.reservation_eff,
        ];
        let eff = f64_max(0.01, calc_mod(&mpv0, &res_ids));
        let per_cost = f64_max(1.0, f64_floor(mc.spirit_cost_per_minion / eff));
        let cnt = f64_floor(env.last_unreserved_spirit / per_cost);
        if cnt >= 1.0 { cnt as u32 } else { 1 }
    } else {
        1
    };

    // 2. Minion Life (`mc.base_life` + Minion:Life / MinionLife + minion/support Life)
    let life_m_ids = [ex.minion_life, ex.minion_life_legacy];
    let life_base = mc.base_life
        + mpv0.sum_multi(ModType::Base, &life_m_ids)
        + msv0.sum(ModType::Base, s.life);
    let life_inc = 1.0
        + (mpv0.sum_multi(ModType::Inc, &life_m_ids) + msv0.sum(ModType::Inc, s.life)) * 0.01;
    let life_more = mpv0.more_multi(&life_m_ids) * msv0.more(s.life);
    let minion_life = f64_max(1.0, pob_round(life_base * f64_max(0.0, life_inc) * life_more));

    // 3. Minion Accuracy & HitChance (PoE2 >= 0.3.0: minions cannot be evaded unless MinionAccuracyEqualsAccuracy)
    let acc_equals_player =
        ex.minion_accuracy_equals_accuracy != STAT_UNSET && pv.flag(ex.minion_accuracy_equals_accuracy);
    let accuracy = if acc_equals_player {
        let dex_acc_mult = if s.no_dex_bonus_accuracy != STAT_UNSET && pv.flag(s.no_dex_bonus_accuracy)
        {
            0.0
        } else {
            ACCURACY_PER_DEX_BASE
        };
        let acc_b = pv.sum(ModType::Base, s.accuracy) + dex_val * dex_acc_mult;
        f64_max(0.0, pob_round(acc_b * calc_mod(&pv, &[s.accuracy])))
    } else {
        let acc_b = mc.base_accuracy
            + mpv.sum(ModType::Base, ex.minion_accuracy)
            + msv.sum(ModType::Base, s.accuracy);
        let acc_inc = 1.0
            + (mpv.sum(ModType::Inc, ex.minion_accuracy) + msv.sum(ModType::Inc, s.accuracy)) * 0.01;
        let acc_more = mpv.more(ex.minion_accuracy) * msv.more(s.accuracy);
        f64_max(0.0, pob_round(acc_b * f64_max(0.0, acc_inc) * acc_more))
    };
    let cannot_be_evaded = !mc.is_attack
        || (mc.cannot_be_evaded && !acc_equals_player)
        || (s.cannot_be_evaded != STAT_UNSET && msv.flag(s.cannot_be_evaded));
    let accuracy_hit_chance = if cannot_be_evaded {
        100.0
    } else {
        let hc_inc = 1.0
            + (mpv.sum(ModType::Inc, ex.minion_hit_chance) + msv.sum(ModType::Inc, s.hit_chance))
                * 0.01;
        let hc_more = mpv.more(ex.minion_hit_chance) * msv.more(s.hit_chance);
        f64_clamp(
            player_hit_chance(raw.enemy_evasion, accuracy) * f64_max(0.0, hc_inc) * hc_more,
            5.0,
            100.0,
        )
    };
    let enemy_blk = if raw.enemy_block_chance > 0.0 {
        raw.enemy_block_chance
    } else if ex.self_block_chance != STAT_UNSET {
        ev.sum(ModType::Base, ex.self_block_chance)
    } else {
        0.0
    };
    let hit_chance = accuracy_hit_chance * (1.0 - f64_clamp(enemy_blk, 0.0, 100.0) * 0.01);

    // 4. Minion CritChance & CritMultiplier
    let cc_m_ids = [ex.minion_crit_chance, ex.minion_crit_chance_legacy];
    let cc_base = mpv.sum_multi(ModType::Base, &cc_m_ids) + msv.sum(ModType::Base, s.crit_chance);
    let enemy_cc = if ex.self_crit_chance != STAT_UNSET {
        ev.sum(ModType::Base, ex.self_crit_chance)
    } else {
        0.0
    };
    let cc_inc = mpv.sum_multi(ModType::Inc, &cc_m_ids)
        + msv.sum(ModType::Inc, s.crit_chance)
        + if ex.self_crit_chance != STAT_UNSET {
            ev.sum(ModType::Inc, ex.self_crit_chance)
        } else {
            0.0
        };
    let cc_more = mpv.more_multi(&cc_m_ids) * msv.more(s.crit_chance);
    let pre_crit = f64_clamp(
        pob_round(((mc.base_crit + cc_base) * f64_max(0.0, 1.0 + cc_inc * 0.01) * cc_more + enemy_cc) * 100.0)
            * 0.01,
        0.0,
        100.0,
    );
    let never_crit = ex.never_crit != STAT_UNSET && msv.flag(ex.never_crit);
    let crit_chance = if never_crit {
        0.0
    } else {
        f64_clamp(pre_crit * (accuracy_hit_chance * 0.01), 0.0, 100.0)
    };

    let cm_m_ids = [ex.minion_crit_multiplier, ex.minion_crit_multiplier_legacy];
    let crit_multiplier = if s.no_crit_multiplier != STAT_UNSET && msv.flag(s.no_crit_multiplier) {
        1.0
    } else {
        let cm_b = (mc.base_crit_mult_bonus
            + mpv.sum_multi(ModType::Base, &cm_m_ids)
            + msv.sum(ModType::Base, s.crit_multiplier))
            * 0.01;
        let cm_i = 1.0
            + (mpv.sum_multi(ModType::Inc, &cm_m_ids) + msv.sum(ModType::Inc, s.crit_multiplier))
                * 0.01;
        let cm_m = mpv.more_multi(&cm_m_ids) * msv.more(s.crit_multiplier);
        let mut extra = cm_b * f64_max(0.0, cm_i) * cm_m;
        if ex.self_crit_multiplier != STAT_UNSET {
            extra += ev.sum(ModType::Base, ex.self_crit_multiplier) * 0.01;
            let e_inc = 1.0 + ev.sum(ModType::Inc, ex.self_crit_multiplier) * 0.01;
            extra = pob_round2(extra * f64_max(0.0, e_inc));
        }
        1.0 + f64_max(0.0, extra)
    };

    // 5. Minion Speed (Attack Speed or Cast Speed + Minion:ActionSpeed)
    let base_time = f64_max(0.01, mc.base_time);
    let mut base_rate = 1.0 / base_time;
    if mc.is_attack && mc.attack_speed_final != 0.0 {
        base_rate *= 1.0 + mc.attack_speed_final * 0.01;
    }
    let sp_type_id = if mc.is_attack {
        ex.minion_attack_speed
    } else if mc.is_spell {
        ex.minion_cast_speed
    } else {
        STAT_UNSET
    };
    let sp_m_ids = [ex.minion_speed, ex.minion_speed_legacy, sp_type_id];
    let sp_inc = 1.0 + (mpv.sum_multi(ModType::Inc, &sp_m_ids) + msv.sum(ModType::Inc, s.speed)) * 0.01;
    let sp_more = mpv.more_multi(&sp_m_ids) * msv.more(s.speed);
    let rate_m = f64_max(0.01, pob_round2(f64_max(0.0, sp_inc) * sp_more));
    let action_speed_mod = f64_max(
        0.01,
        (1.0 + (mpv.sum(ModType::Inc, ex.minion_action_speed) + msv.sum(ModType::Inc, s.action_speed)) * 0.01)
            * mpv.more(ex.minion_action_speed)
            * msv.more(s.action_speed),
    );
    let add_time = msv.sum_multi(ModType::Base, &[s.total_attack_time, s.total_cast_time]);
    let raw_speed = if add_time != 0.0 {
        1.0 / f64_max(1e-6, (1.0 / base_rate) / rate_m + add_time)
    } else {
        base_rate * rate_m
    };
    let mut speed = f64_min(raw_speed * action_speed_mod, SERVER_TICK_RATE);
    // Minion skill cooldown cap (e.g. SandDjinn Kelari's Brutality 5.0s CD -> 0.20/s instead of 1/0.8s = 1.25/s!)
    let cd_from_mod = if ex.cooldown_stat != STAT_UNSET {
        msv.sum(ModType::Base, ex.cooldown_stat)
    } else {
        0.0
    };
    let base_cd = f64_max(mc.cooldown, cd_from_mod);
    if base_cd > 0.0 {
        let cdr_ids = [ex.cooldown_recovery, ex.minion_cooldown_recovery];
        let cdr_inc = 1.0 + (mpv.sum_multi(ModType::Inc, &cdr_ids) + msv.sum_multi(ModType::Inc, &cdr_ids)) * 0.01;
        let cdr_more = mpv.more_multi(&cdr_ids) * msv.more_multi(&cdr_ids);
        let cdr_mult = f64_max(0.01, f64_max(0.0, cdr_inc) * cdr_more);
        let eff_cd = base_cd / cdr_mult;
        if eff_cd > 0.0 {
            speed = f64_min(speed, 1.0 / eff_cd);
        }
    }
    // Minion detonation-limited hit rate cap (e.g. FireDjinn Ruzhan's Brand: 3 brands / 3.0s = 1.0/s,
    // clamping effective detonation time >= base in Official parity mode so Short Fuse never over-scales).
    let det_from_mod = if ex.detonation_time != STAT_UNSET {
        msv.sum(ModType::Base, ex.detonation_time)
    } else {
        0.0
    };
    let base_det_time = f64_max(mc.detonation_time, det_from_mod);
    let det_lim_mod = if ex.active_earthquake_limit != STAT_UNSET {
        msv.sum(ModType::Base, ex.active_earthquake_limit)
    } else {
        0.0
    };
    let det_limit = f64_max(mc.detonation_limit, det_lim_mod);
    if base_det_time > 0.0 && det_limit > 0.0 {
        let det_inc = if ex.detonation_time != STAT_UNSET {
            1.0 + (msv.sum(ModType::Inc, ex.detonation_time) + mpv.sum(ModType::Inc, ex.detonation_time)) * 0.01
        } else {
            1.0
        };
        let det_more = if ex.detonation_time != STAT_UNSET {
            msv.more(ex.detonation_time) * mpv.more(ex.detonation_time)
        } else {
            1.0
        };
        let eff_det = f64_max(base_det_time, base_det_time * f64_max(0.01, det_inc) * det_more);
        speed = f64_min(speed, det_limit / eff_det);
    }

    // 6. Minion Base + Added Damage -> Conversion & Gain
    let eff = if mc.damage_effectiveness > 0.0 {
        mc.damage_effectiveness
    } else if mc.base_multiplier > 0.0 {
        mc.base_multiplier
    } else {
        1.0
    };
    let base_mult = if mc.base_multiplier > 0.0 {
        mc.base_multiplier
    } else {
        1.0
    };
    let mut base_min = [0.0f64; 5];
    let mut base_max = [0.0f64; 5];
    for i in 0..5 {
        let flat_min = mpv.sum(ModType::Base, ex.minion_min_damage[i])
            + msv.sum(ModType::Base, s.min_damage[i]);
        let flat_max = mpv.sum(ModType::Base, ex.minion_max_damage[i])
            + msv.sum(ModType::Base, s.max_damage[i]);
        if mc.is_attack {
            base_min[i] = f64_max(0.0, (mc.base_min[i] + flat_min) * base_mult);
            base_max[i] = f64_max(0.0, (mc.base_max[i] + flat_max) * base_mult);
        } else {
            base_min[i] = f64_max(0.0, mc.base_min[i] + flat_min * eff);
            base_max[i] = f64_max(0.0, mc.base_max[i] + flat_max * eff);
        }
    }

    // Conversion / Gain from both `msv` (skill/minion innate) and `mpv` (`Minion:*` mods)
    let mut conv: ConversionMatrix = build_conversion_table(&msv, s, None);
    for src in 0..5 {
        let is_ele = src == 1 || src == 2 || src == 3;
        let is_non_chaos = src != 4;
        for dst in 0..5 {
            let mgain = mpv.sum_multi(
                ModType::Base,
                &[
                    ex.minion_gain_as[src][dst],
                    ex.minion_global_gain_as[dst],
                    if is_ele { ex.minion_ele_gain_as[dst] } else { STAT_UNSET },
                    if is_non_chaos { ex.minion_non_chaos_gain_as[dst] } else { STAT_UNSET },
                ],
            );
            if mgain > 0.0 {
                conv.gain[src][dst] += mgain * 0.01;
            }
            if dst != src {
                let sc_pct = if ex.minion_skill_convert_to[src][dst] != STAT_UNSET {
                    mpv.sum(ModType::Base, ex.minion_skill_convert_to[src][dst])
                } else {
                    0.0
                };
                let mc_pct = if ex.minion_convert_to[src][dst] != STAT_UNSET {
                    mpv.sum(ModType::Base, ex.minion_convert_to[src][dst])
                } else {
                    0.0
                };
                let tot_pct = sc_pct + mc_pct;
                if tot_pct > 0.0 {
                    let take = f64_min(conv.remain[src], tot_pct * 0.01);
                    conv.convert[src][dst] += take;
                    conv.remain[src] = f64_max(0.0, conv.remain[src] - take);
                }
            }
        }
    }
    let (summed_min, summed_max) = apply_conversion_and_gain_matrix(&base_min, &base_max, &conv);

    // 7. Enemy Resists + Minion Penetration + Enemy Taken + Non-Inheriting INC/MORE
    let fixup_mult = f64_max(0.0, 1.0 + mc.hidden_damage_fixup);
    let mut enemy_eff_mult = [1.0f64; 5];
    let mut hit_min = [0.0f64; 5];
    let mut hit_max = [0.0f64; 5];
    let mut hit_avg = [0.0f64; 5];
    let mut crit_avg = [0.0f64; 5];
    let mut total_hit_avg = 0.0;
    let mut total_crit_avg = 0.0;

    for dt in DamageType::ALL {
        let i = dt as usize;
        let is_ele = dt.is_elemental();
        let deal_no = (ex.deal_no_type[i] != STAT_UNSET && msv.flag(ex.deal_no_type[i]))
            || (ex.minion_deal_no_type[i] != STAT_UNSET && mpv.flag(ex.minion_deal_no_type[i]));

        let e_res = match raw.enemy_resist_override {
            Some(ov) => ov[i],
            None => {
                let ele_r = if is_ele { ex.enemy_ele_resist } else { STAT_UNSET };
                ev.sum_multi(ModType::Base, &[ex.enemy_resist[i], ele_r])
            }
        };
        let pen = if i == 0 {
            0.0
        } else {
            msv.sum_multi(
                ModType::Base,
                &[ex.enemy_pen[i], if is_ele { ex.ele_pen } else { STAT_UNSET }],
            ) + mpv.sum_multi(
                ModType::Base,
                &[ex.minion_pen[i], if is_ele { ex.minion_ele_pen } else { STAT_UNSET }],
            )
        };
        let eff_res = if i == 0 {
            ev.sum(ModType::Base, s.phys_damage_reduction)
        } else if e_res > 0.0 {
            f64_max(e_res - pen, 0.0)
        } else {
            e_res
        };
        let t_inc = ehv.sum_multi(
            ModType::Inc,
            &[
                ex.dmg_taken,
                ex.hit_dmg_taken,
                ex.dmg_taken_type[i],
                if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
            ],
        );
        let t_more = ehv.more_multi(&[
            ex.dmg_taken,
            ex.hit_dmg_taken,
            ex.dmg_taken_type[i],
            if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
        ]);
        let taken_mult = f64_max(0.0, 1.0 + t_inc * 0.01) * t_more;
        enemy_eff_mult[i] = f64_max(0.0, (1.0 - eff_res * 0.01) * taken_mult);

        let (l, r) = if deal_no || (summed_min[i] == 0.0 && summed_max[i] == 0.0) {
            (0.0, 0.0)
        } else {
            let s_ids = damage_stats_for_types(s, dt);
            let m_ids = [
                ex.minion_damage,
                ex.minion_damage_legacy,
                ex.minion_type_damage[i],
                if is_ele { ex.minion_ele_damage } else { STAT_UNSET },
            ];
            let inc = 1.0 + (mpv.sum_multi(ModType::Inc, &m_ids) + msv.sum_multi(ModType::Inc, &s_ids)) * 0.01;
            let more = mpv.more_multi(&m_ids) * msv.more_multi(&s_ids) * fixup_mult;
            let m = f64_max(0.0, inc) * more;
            let m_min = (if ex.min_type_more[i] != STAT_UNSET { msv.more(ex.min_type_more[i]) } else { 1.0 })
                * (if ex.minion_min_type_more[i] != STAT_UNSET { mpv.more(ex.minion_min_type_more[i]) } else { 1.0 });
            let m_max = (if ex.max_type_more[i] != STAT_UNSET { msv.more(ex.max_type_more[i]) } else { 1.0 })
                * (if ex.minion_max_type_more[i] != STAT_UNSET { mpv.more(ex.minion_max_type_more[i]) } else { 1.0 });
            (pob_round(summed_min[i] * m * m_min), pob_round(summed_max[i] * m * m_max))
        };
        hit_min[i] = l;
        hit_max[i] = r;
        let raw_avg = 0.5 * (l + r);
        let (avg, c_avg) = if i == 0 && raw.enemy_armour != 0.0 && raw_avg > 0.0 {
            let hit_res = enemy_phys_hit_reduction(raw_avg, raw.enemy_armour, eff_res);
            let crit_raw = raw_avg * crit_multiplier;
            let crit_res = enemy_phys_hit_reduction(crit_raw, raw.enemy_armour, eff_res);
            (
                raw_avg * f64_max(0.0, 1.0 - hit_res * 0.01) * taken_mult,
                crit_raw * f64_max(0.0, 1.0 - crit_res * 0.01) * taken_mult,
            )
        } else {
            let a = raw_avg * enemy_eff_mult[i];
            (a, a * crit_multiplier)
        };
        hit_avg[i] = avg;
        crit_avg[i] = c_avg;
        total_hit_avg += avg;
        total_crit_avg += c_avg;
    }

    let cc_frac = crit_chance * 0.01;
    let average_hit = total_hit_avg * (1.0 - cc_frac) + total_crit_avg * cc_frac;
    let average_damage = average_hit * (hit_chance * 0.01);
    let dps_mult = if mc.dps_multiplier > 0.0 {
        mc.dps_multiplier
    } else if sk.dps_multiplier > 0.0 {
        sk.dps_multiplier
    } else {
        1.0
    };
    let per_minion_dps = average_damage * speed * dps_mult;
    let total_dps = per_minion_dps * (active_count as f64);

    // 8. Minion Ailments (Ignite / Bleed / Poison across `active_count` minions)
    let ailment_mag = f64_max(
        0.0,
        (1.0 + (mpv.sum(ModType::Inc, ex.minion_ailment_magnitude)
            + msv.sum(ModType::Inc, ex.ailment_magnitude)) * 0.01)
            * mpv.more(ex.minion_ailment_magnitude)
            * msv.more(ex.ailment_magnitude),
    );
    let calc_m_ailment = |m_ch_stat: u16,
                          s_ch_stat: u16,
                          pct_base: f64,
                          dur_base: f64,
                          src_min: f64,
                          src_max: f64,
                          max_stacks: f64,
                          dot_dt_idx: usize|
     -> (f64, f64, f64) {
        if src_max <= 0.0 {
            return (0.0, dur_base, 0.0);
        }
        let ch_b = mpv.sum(ModType::Base, m_ch_stat)
            + msv.sum_multi(ModType::Base, &[s_ch_stat, ex.ailment_chance]);
        let ch_m = f64_max(
            0.0,
            (1.0 + (mpv.sum(ModType::Inc, m_ch_stat) + msv.sum(ModType::Inc, s_ch_stat)) * 0.01)
                * mpv.more(m_ch_stat)
                * msv.more(s_ch_stat),
        );
        let chance_pct = f64_clamp(ch_b * ch_m, 0.0, 100.0);
        if chance_pct <= 0.0 {
            return (0.0, dur_base, 0.0);
        }
        let stacks = (hit_chance * 0.01) * (chance_pct * 0.01) * speed * dur_base * (active_count as f64);
        let active_stacks = f64_min(stacks, max_stacks);
        let dmg_avg = 0.5 * (src_min + src_max) * (1.0 - cc_frac + cc_frac * crit_multiplier);
        let e_res = match raw.enemy_resist_override {
            Some(ov) => ov[dot_dt_idx],
            None => {
                let is_dot_ele = dot_dt_idx == 1 || dot_dt_idx == 2 || dot_dt_idx == 3;
                let ele_r = if is_dot_ele { ex.enemy_ele_resist } else { STAT_UNSET };
                ev.sum_multi(ModType::Base, &[ex.enemy_resist[dot_dt_idx], ele_r])
            }
        };
        let eff_m = f64_max(0.0, 1.0 - f64_clamp(e_res, -200.0, 90.0) * 0.01);
        let dps = f64_min(dmg_avg * pct_base * ailment_mag * active_stacks * eff_m, DOT_DPS_CAP);
        (chance_pct, dur_base, dps)
    };
    let fire_i = DamageType::Fire as usize;
    let phys_i = DamageType::Physical as usize;
    let chaos_i = DamageType::Chaos as usize;
    let (ig_ch, ig_dur, ig_dps) = calc_m_ailment(
        ex.minion_ignite_chance,
        ex.ignite_chance,
        IGNITE_PERCENT_BASE,
        IGNITE_DURATION_BASE,
        hit_min[fire_i],
        hit_max[fire_i],
        1.0,
        fire_i,
    );
    let (bl_ch, bl_dur, bl_dps) = calc_m_ailment(
        ex.minion_bleed_chance,
        ex.bleed_chance,
        BLEED_PERCENT_BASE,
        BLEED_DURATION_BASE,
        hit_min[phys_i],
        hit_max[phys_i],
        1.0,
        phys_i,
    );
    let poison_max_stacks = if ex.poison_can_stack != STAT_UNSET && msv.flag(ex.poison_can_stack) {
        (1.0 + msv.sum(ModType::Base, ex.poison_stacks)) * msv.more(ex.poison_stacks)
    } else {
        1.0
    };
    let (po_ch, po_dur, po_dps) = calc_m_ailment(
        ex.minion_poison_chance,
        ex.poison_chance,
        POISON_PERCENT_BASE,
        POISON_DURATION_BASE,
        hit_min[phys_i] + hit_min[chaos_i],
        hit_max[phys_i] + hit_max[chaos_i],
        poison_max_stacks,
        chaos_i,
    );
    let total_dot_dps = f64_min(ig_dps + bl_dps + po_dps, DOT_DPS_CAP);
    let cull_mult = if sk.cull_multiplier > 1.0 { sk.cull_multiplier } else { 1.0 };
    let combined_dps = (total_dps + total_dot_dps) * cull_mult;

    // 9. Summon skill mana cost on player
    let mana_cost = if sk.mana_cost_base > 0.0 || s.mana_cost != STAT_UNSET {
        let base_c = sk.mana_cost_base + sv.sum(ModType::Base, s.mana_cost);
        f64_max(0.0, pob_round(base_c * calc_mod(&sv, &[s.mana_cost])))
    } else {
        0.0
    };

    OffenceOutputs {
        base_min,
        base_max,
        summed_min,
        summed_max,
        hit_min,
        hit_max,
        hit_avg,
        crit_avg,
        enemy_eff_mult,
        accuracy,
        accuracy_hit_chance,
        hit_chance,
        pre_effective_crit_chance: pre_crit,
        crit_chance,
        crit_multiplier,
        action_speed_mod,
        speed,
        hit_speed: speed,
        hit_time: if speed > 0.0 { 1.0 / speed } else { 0.0 },
        channel_time: 0.0,
        channel_speed: 0.0,
        firing_rate: 0.0,
        effective_reload_time: 0.0,
        cooldown: CooldownResult::default(),
        average_hit,
        average_damage,
        total_dps,
        ailments: AilmentOutputs {
            ignite_chance_pct: ig_ch,
            ignite_duration: ig_dur,
            ignite_dps: ig_dps,
            bleed_chance_pct: bl_ch,
            bleed_duration: bl_dur,
            bleed_dps: bl_dps,
            poison_chance_pct: po_ch,
            poison_duration: po_dur,
            poison_dps: po_dps,
            poison_max_stacks,
            total_dot_dps,
        },
        combined_dps,
        mana_cost,
        minion_per_dps: per_minion_dps,
        minion_active_count: active_count,
        minion_life,
        minion_total_dps: combined_dps,
    }
}

/// Full from-scratch `CalcOffence` pipeline (`calcs.offence`).
pub fn compute_offence(env: &CalcEnv, dex_val: f64) -> OffenceOutputs {
    let sv = env.skill_view();
    let pv = env.player_view();
    let ev = env.enemy_view();
    let ehv = env.enemy_hit_view();
    let s = &env.stats;
    let ex = &env.extra;
    let sk = &env.skill;
    let raw = &env.raw;

    // 1. Accuracy & HitChance (CalcOffence.lua:3297-3310)
    let dex_acc_mult = if s.no_dex_bonus_accuracy != STAT_UNSET && pv.flag(s.no_dex_bonus_accuracy)
    {
        0.0
    } else if ex.dexterity_acc_override != STAT_UNSET {
        pv.override_val(ex.dexterity_acc_override)
            .unwrap_or(ACCURACY_PER_DEX_BASE)
    } else {
        ACCURACY_PER_DEX_BASE
    };
    let acc_base = pv.sum(ModType::Base, s.accuracy) + sv.sum(ModType::Base, s.accuracy) - pv.sum(ModType::Base, s.accuracy) + dex_val * dex_acc_mult;
    // Note: sv already layers skill_db over player_db, so sv.sum avoids double-counting player_db!
    let _ = acc_base;
    let accuracy_base = sv.sum(ModType::Base, s.accuracy) + dex_val * dex_acc_mult;
    let accuracy = f64_max(0.0, pob_round(accuracy_base * calc_mod(&sv, &[s.accuracy])));

    let cannot_be_evaded = sk.flags.cannot_be_evaded
        || !sk.flags.attack
        || (s.cannot_be_evaded != STAT_UNSET && sv.flag(s.cannot_be_evaded));
    let accuracy_hit_chance = if cannot_be_evaded {
        100.0
    } else {
        let hc_mod = calc_mod(&sv, &[s.hit_chance]);
        f64_clamp(player_hit_chance(raw.enemy_evasion, accuracy) * hc_mod, 5.0, 100.0)
    };
    let enemy_blk = if raw.enemy_block_chance > 0.0 {
        raw.enemy_block_chance
    } else if ex.self_block_chance != STAT_UNSET {
        ev.sum(ModType::Base, ex.self_block_chance)
    } else {
        0.0
    };
    let hit_chance = accuracy_hit_chance * (1.0 - f64_clamp(enemy_blk, 0.0, 100.0) * 0.01);

    // 2. CritChance & CritMultiplier (CalcOffence.lua:3306, 4520-4680)
    // Helper: evaluate a single hand's (pre_crit, crit_chance, crit_multiplier) with exact hand condition.
    let mut hand_ctx_buf = if sk.mh_attack_cond.is_some() || sk.oh_attack_cond.is_some() {
        Some(env.ctx.clone())
    } else {
        None
    };
    let set_hand_cond = |buf: &mut Option<poe2_moddb::EvalContext>, is_oh: bool| {
        if let Some(c) = buf.as_mut() {
            if let Some(mi) = sk.mh_attack_cond {
                let idx = mi as usize;
                if idx < c.player_conditions.len() {
                    c.player_conditions[idx] = !is_oh;
                }
            }
            if let Some(oi) = sk.oh_attack_cond {
                let idx = oi as usize;
                if idx < c.player_conditions.len() {
                    c.player_conditions[idx] = is_oh;
                }
            }
        }
    };
    let cc_cap = if s.crit_chance_cap != STAT_UNSET {
        sv.override_val(s.crit_chance_cap).unwrap_or_else(|| {
            let c = sv.sum(ModType::Base, s.crit_chance_cap);
            if c > 0.0 { c } else { sk.crit_chance_cap }
        })
    } else {
        sk.crit_chance_cap
    };
    let eval_crit_for_view = |base_c: f64, sv_h: &poe2_moddb::QueryView<'_>| -> (f64, f64, f64) {
        let cc_base = sv_h.sum(ModType::Base, s.crit_chance);
        let enemy_cc = if ex.self_crit_chance != STAT_UNSET {
            ev.sum(ModType::Base, ex.self_crit_chance)
        } else {
            0.0
        };
        let cc_inc = sv_h.sum(ModType::Inc, s.crit_chance)
            + if ex.self_crit_chance != STAT_UNSET {
                ev.sum(ModType::Inc, ex.self_crit_chance)
            } else {
                0.0
            };
        let cc_more = sv_h.more(s.crit_chance);
        let mut pc = pob_round(
            ((base_c + cc_base) * f64_max(0.0, 1.0 + cc_inc * 0.01) * cc_more + enemy_cc) * 100.0,
        ) * 0.01;
        pc = f64_min(pc, cc_cap);
        if base_c + cc_base > 0.0 {
            pc = f64_max(pc, 0.0);
        }
        let mut cc = if ex.never_crit != STAT_UNSET && sv_h.flag(ex.never_crit) {
            0.0
        } else {
            pc * (accuracy_hit_chance * 0.01)
        };
        if s.crit_chance_lucky != STAT_UNSET && sv_h.flag(s.crit_chance_lucky) {
            let p = cc * 0.01;
            cc = (1.0 - (1.0 - p) * (1.0 - p)) * 100.0;
        }
        if s.bifurcate_crit != STAT_UNSET && sv_h.flag(s.bifurcate_crit) {
            let p = cc * 0.01;
            cc = (1.0 - (1.0 - p) * (1.0 - p)) * 100.0;
        }
        cc = f64_clamp(cc, 0.0, 100.0);
        let cm = if s.no_crit_multiplier != STAT_UNSET && sv_h.flag(s.no_crit_multiplier) {
            1.0
        } else {
            let mut extra = match sv_h.override_val(s.crit_multiplier) {
                Some(ov) => ov * 0.01,
                None => {
                    let cm_b = sv_h.sum(ModType::Base, s.crit_multiplier) * 0.01;
                    let cm_i = 1.0 + sv_h.sum(ModType::Inc, s.crit_multiplier) * 0.01;
                    let cm_m = sv_h.more(s.crit_multiplier);
                    cm_b * f64_max(0.0, cm_i) * cm_m
                }
            };
            if ex.self_crit_multiplier != STAT_UNSET {
                extra += ev.sum(ModType::Base, ex.self_crit_multiplier) * 0.01;
                let e_inc = 1.0 + ev.sum(ModType::Inc, ex.self_crit_multiplier) * 0.01;
                extra = pob_round2(extra * f64_max(0.0, e_inc));
            }
            1.0 + f64_max(0.0, extra)
        };
        (pc, cc, cm)
    };
    let use_oh_preview = sk.flags.shield_attack
        || (!sk.flags.weapon1_attack && sk.flags.weapon2_attack && sk.has_offhand_base);
    let (mh_pre_crit, mh_crit_chance, mh_crit_mult) = {
        set_hand_cond(&mut hand_ctx_buf, use_oh_preview);
        let h_view = match hand_ctx_buf.as_ref() {
            Some(c) => sv.with_ctx(c),
            None => sv,
        };
        let bc = if use_oh_preview && sk.offhand_base_crit > 0.0 {
            sk.offhand_base_crit
        } else {
            sk.base_crit
        };
        eval_crit_for_view(bc, &h_view)
    };
    let (oh_pre_crit, oh_crit_chance, oh_crit_mult) = if sk.flags.both_weapon_attack && sk.has_offhand_base {
        set_hand_cond(&mut hand_ctx_buf, true);
        let h_view = match hand_ctx_buf.as_ref() {
            Some(c) => sv.with_ctx(c),
            None => sv,
        };
        let bc = if sk.offhand_base_crit > 0.0 {
            sk.offhand_base_crit
        } else {
            sk.base_crit
        };
        eval_crit_for_view(bc, &h_view)
    } else {
        (mh_pre_crit, mh_crit_chance, mh_crit_mult)
    };
    let (pre_crit, crit_chance, crit_multiplier) = if sk.flags.both_weapon_attack && sk.has_offhand_base && !use_oh_preview {
        (
            0.5 * (mh_pre_crit + oh_pre_crit),
            0.5 * (mh_crit_chance + oh_crit_chance),
            0.5 * (mh_crit_mult + oh_crit_mult),
        )
    } else {
        (mh_pre_crit, mh_crit_chance, mh_crit_mult)
    };
    let never_crit = ex.never_crit != STAT_UNSET && sv.flag(ex.never_crit);

    // Minion skill offence dispatch:
    // - When `sk.minion` is resolved (base stats + active count from PatchData/snapshot),
    //   compute full minion offence (`per_minion_dps * active_count` + ailments + life)!
    // - When unresolved (exotic/unknown spectre with zero base data), keep player 0-DPS short-circuit
    //   so `ORACLE_MINION_OFFENCE` remains tripped.
    if sk.flags.is_minion {
        if let Some(mc) = sk.minion.as_ref() {
            if mc.resolved {
                return compute_minion_offence(env, mc, dex_val);
            }
        }
        let mana_cost = if sk.mana_cost_base > 0.0 || s.mana_cost != STAT_UNSET {
            let base_c = sk.mana_cost_base + sv.sum(ModType::Base, s.mana_cost);
            f64_max(0.0, pob_round(base_c * calc_mod(&sv, &[s.mana_cost])))
        } else {
            0.0
        };
        let (sp_inc, sp_more) = calc_mods(&sv, &[s.speed]);
        let rate_m = f64_max(0.01, pob_round2(f64_max(0.0, sp_inc) * sp_more));
        let add_time = sv.sum_multi(ModType::Base, &[s.total_attack_time, s.total_cast_time]);
        let bt = f64_max(0.01, sk.base_time);
        let spd = if sk.skill_data_cast_time == 0.0 {
            0.0
        } else {
            1.0 / (bt / rate_m + add_time)
        };
        return OffenceOutputs {
            speed: spd,
            mana_cost,
            ..OffenceOutputs::default()
        };
    }

    // 3. ActionSpeed, Cooldown & Speed (CalcOffence.lua:3379-3605, 3775-3865)
    let action_speed_mod = sk
        .action_speed_mod_override
        .unwrap_or_else(|| f64_max(0.01, calc_mod(&pv, &[s.action_speed])));
    let mut cooldown = calc_skill_cooldown(
        &sv,
        CooldownStatIds {
            cooldown_recovery: ex.cooldown_recovery,
            cooldown_temporalis: ex.cooldown_temporalis,
            cooldown_no_consume: ex.cooldown_no_consume,
            additional_uses: ex.additional_cooldown_uses,
        },
        sk.cooldown_base,
        sk.stored_uses,
    );
    if cooldown.cooldown <= 0.0 && sk.cooldown_override > 0.0 {
        cooldown.cooldown = sk.cooldown_override;
        cooldown.unrounded_cooldown = sk.cooldown_override;
        cooldown.rate_cap = 1.0 / sk.cooldown_override;
    }

    let repeats = f64_max(1.0, sk.repeats);
    let mut speed: f64;
    let mut firing_rate = 0.0;
    let mut effective_reload_time = 0.0;
    let mut channel_time = 0.0;
    let mut channel_speed = 0.0;
    let mut hit_time = 0.0;
    let mut hit_speed = 0.0;
    let fixed_attack_time = sk.flags.attack
        && sk.flags.attack_speed_cannot_be_modified
        && sk.skill_data_attack_time_ms > 0.0;

    if sk.time_override > 0.0 {
        speed = 1.0 / sk.time_override;
    } else if !sk.flags.attack && sk.skill_data_cast_time == 0.0 && !sk.flags.triggered {
        speed = 0.0;
    } else {
        let base_time = if fixed_attack_time {
            sk.skill_data_attack_time_ms / 1000.0
        } else if sk.flags.attack {
            let mut atk_rate = if sk.base_time > 0.0 {
                1.0 / sk.base_time
            } else {
                1.0
            };
            let asm_total = sk.attack_speed_multiplier + sk.attack_speed_final;
            if asm_total != 0.0 {
                atk_rate *= 1.0 + asm_total * 0.01;
            }
            let add_at = sk.additional_attack_time / f64_max(1e-6, 1.0 + asm_total * 0.01);
            let speed_base_add = sv.sum(ModType::Base, s.speed);
            let sat_mod = if ex.skill_attack_time != STAT_UNSET {
                let m = calc_mod(&sv, &[ex.skill_attack_time]);
                if m > 0.0 && m != 1.0 { m } else { sk.skill_attack_time_more }
            } else {
                sk.skill_attack_time_more
            };
            let raw_bt = 1.0 / f64_max(1e-6, atk_rate) + add_at + speed_base_add;
            if sat_mod > 0.0 { raw_bt * sat_mod } else { raw_bt }
        } else {
            f64_max(0.01, sk.base_time) + sv.sum(ModType::Base, s.speed)
        };

        let (sp_inc, sp_more) = calc_mods(&sv, &[s.speed]);
        let rate_m = f64_max(0.01, pob_round2(f64_max(0.0, sp_inc) * sp_more));
        let add_time = sv.sum_multi(ModType::Base, &[s.total_attack_time, s.total_cast_time]);
        let denom_t = if fixed_attack_time {
            base_time
        } else {
            base_time / rate_m + add_time
        };
        speed = if denom_t > 0.0 { 1.0 / denom_t } else { 0.0 };
        if sk.flags.self_cast {
            speed *= action_speed_mod;
        }
        if sk.channel_time_multiplier > 0.0 {
            channel_time = f64_max(sk.channel_time_multiplier / f64_max(1e-6, speed), sk.min_channel_time);
            channel_speed = speed;
        }
        if sk.flags.totem {
            let tas = if ex.totem_action_speed != STAT_UNSET {
                1.0 + pv.sum(ModType::Inc, ex.totem_action_speed) * 0.01
            } else {
                1.0
            };
            speed *= tas;
        }
        if sk.trap_batch_size > 1.0 {
            speed *= sk.trap_batch_size;
        }
        if cooldown.cooldown > 0.0 && cooldown.cooldown.is_finite() {
            speed = f64_min(speed, repeats / cooldown.cooldown);
        }
        if !sk.flags.channel {
            speed = f64_min(speed, SERVER_TICK_RATE * repeats);
        }
        // Crossbow reload cycle (`CalcOffence.lua:3566-3585`)
        if sk.reload_time > 0.0 && sk.shots_per_reload > 0.0 {
            firing_rate = speed;
            let chance_no_ammo = if ex.chance_to_not_consume_ammo != STAT_UNSET {
                sv.sum(ModType::Base, ex.chance_to_not_consume_ammo)
            } else {
                0.0
            };
            let chance_instant = if ex.instant_reload_chance != STAT_UNSET {
                f64_min(sv.sum(ModType::Base, ex.instant_reload_chance), 100.0)
            } else {
                0.0
            };
            effective_reload_time = sk.reload_time * (1.0 - chance_instant * 0.01);
            if chance_no_ammo >= 100.0 {
                speed = firing_rate;
            } else {
                let eff_bolts = sk.shots_per_reload / f64_max(1e-6, 1.0 - chance_no_ammo * 0.01);
                let total_firing_time = eff_bolts / f64_max(1e-9, firing_rate);
                speed = 1.0 / ((total_firing_time + effective_reload_time) / eff_bolts);
            }
        }
        let eff_time = if speed > 0.0 { 1.0 / speed } else { 0.0 };
        if sk.hit_time_override > 0.0 {
            hit_time = f64_max(sk.hit_time_override, sk.max_hit_rate_per_enemy);
            hit_speed = 1.0 / hit_time;
        } else if sk.hit_time_multiplier > 0.0 && eff_time > 0.0 {
            hit_time = eff_time * sk.hit_time_multiplier;
            if sk.flags.channel_release && sk.min_channel_time > 0.0 {
                hit_time = f64_max(hit_time, sk.min_channel_time);
            }
            if cooldown.cooldown > 0.0 && cooldown.cooldown.is_finite() {
                if sk.flags.triggered {
                    hit_speed = 1.0 / f64_max(hit_time, cooldown.cooldown);
                } else {
                    hit_speed = 1.0 / (hit_time + cooldown.cooldown);
                }
            } else {
                hit_speed = f64_min(1.0 / hit_time, SERVER_TICK_RATE);
            }
        }
    }
    let active_hit_speed = if hit_speed > 0.0 { hit_speed } else { speed };
    let base_time = f64_max(0.01, sk.base_time);

    // 4. Flat damage -> Conversion / Gain -> Non-inheriting INC / MORE
    // Handles: Shield Attack (OffHand only), Dual-Wield (MainHand + OffHand combine), and single-hand!
    let (mh_base_min, mh_base_max) = resolve_base_damage(sk, &sv, s);
    let mh_any = mh_base_min.iter().chain(mh_base_max.iter()).any(|&v| v > 0.0);
    let use_oh_only = (sk.flags.shield_attack && sk.has_offhand_base)
        || (!sk.flags.weapon1_attack && sk.flags.weapon2_attack && sk.has_offhand_base)
        || (!mh_any && sk.has_offhand_base);
    let use_both = !use_oh_only && sk.flags.both_weapon_attack && sk.has_offhand_base;

    let conv = build_conversion_table(&sv, s, sk.pre_built_conversion.as_ref());

    let mut enemy_eff_mult = [1.0f64; 5];
    let mut enemy_taken_mult = [1.0f64; 5];
    let mut phys_flat_pdr = 0.0;
    let mut deal_no = [false; 5];
    for dt in DamageType::ALL {
        let i = dt as usize;
        if ex.deal_no_type[i] != STAT_UNSET && sv.flag(ex.deal_no_type[i]) {
            deal_no[i] = true;
        }
        let is_ele = dt.is_elemental();
        let e_res = match raw.enemy_resist_override {
            Some(ov) => ov[i],
            None => {
                let ele_r = if is_ele { ex.enemy_ele_resist } else { STAT_UNSET };
                ev.sum_multi(ModType::Base, &[ex.enemy_resist[i], ele_r])
            }
        };
        let pen = if i == 0 {
            0.0
        } else {
            sv.sum_multi(
                ModType::Base,
                &[ex.enemy_pen[i], if is_ele { ex.ele_pen } else { STAT_UNSET }],
            )
        };
        let min_pen = if i == 0 {
            0.0
        } else {
            sv.sum_multi(
                ModType::Base,
                &[ex.pen_min_type[i], if is_ele { ex.ele_pen_min } else { STAT_UNSET }],
            )
        };
        // PoE2 `calcPenResist` & `CalcOffence.lua:5044`: apply enemy `PhysicalDamageReduction` (e.g. Crushed -15%) for Phys,
        // and clamp enemy resistance penetration at `min_pen` (default 0%) for elemental/chaos.
        let eff_res = if i == 0 {
            let p = ev.sum(ModType::Base, s.phys_damage_reduction);
            phys_flat_pdr = p;
            p
        } else if e_res > min_pen {
            f64_max(e_res - pen, min_pen)
        } else {
            e_res
        };
        let t_inc = ehv.sum_multi(
            ModType::Inc,
            &[
                ex.dmg_taken,
                ex.hit_dmg_taken,
                ex.dmg_taken_type[i],
                if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
            ],
        );
        let t_more = ehv.more_multi(&[
            ex.dmg_taken,
            ex.hit_dmg_taken,
            ex.dmg_taken_type[i],
            if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
        ]);
        let tm = f64_max(0.0, 1.0 + t_inc * 0.01) * t_more;
        enemy_taken_mult[i] = tm;
        enemy_eff_mult[i] = f64_max(0.0, (1.0 - eff_res * 0.01) * tm);
    }

    let eval_hand = |bmin: &[f64; 5], bmax: &[f64; 5]| -> ([f64; 5], [f64; 5], [f64; 5], [f64; 5], [f64; 5], [f64; 5], f64, f64) {
        let (smin, smax) = apply_conversion_and_gain_matrix(bmin, bmax, &conv);
        let mut hmin = [0.0f64; 5];
        let mut hmax = [0.0f64; 5];
        let mut havg = [0.0f64; 5];
        let mut cavg = [0.0f64; 5];
        let mut th_avg = 0.0;
        let mut tc_avg = 0.0;
        for dt in DamageType::ALL {
            let i = dt as usize;
            let (l, r) = if deal_no[i] {
                (0.0, 0.0)
            } else if sk.flags.unscalable_damage {
                (smin[i], smax[i])
            } else if smin[i] == 0.0 && smax[i] == 0.0 {
                (0.0, 0.0)
            } else {
                let ids = damage_stats_for_types(s, dt);
                let m = f64_max(0.0, calc_mod(&sv, &ids));
                let m_min = if ex.min_type_more[i] != STAT_UNSET {
                    sv.more(ex.min_type_more[i])
                } else {
                    1.0
                };
                let m_max = if ex.max_type_more[i] != STAT_UNSET {
                    sv.more(ex.max_type_more[i])
                } else {
                    1.0
                };
                (pob_round(smin[i] * m * m_min), pob_round(smax[i] * m * m_max))
            };
            hmin[i] = l;
            hmax[i] = r;
            let raw_avg = 0.5 * (l + r);
            let (avg, c_avg) = if i == 0 && raw.enemy_armour != 0.0 && raw_avg > 0.0 {
                let hit_res = enemy_phys_hit_reduction(raw_avg, raw.enemy_armour, phys_flat_pdr);
                let crit_raw = raw_avg * crit_multiplier;
                let crit_res = enemy_phys_hit_reduction(crit_raw, raw.enemy_armour, phys_flat_pdr);
                (
                    raw_avg * f64_max(0.0, 1.0 - hit_res * 0.01) * enemy_taken_mult[0],
                    crit_raw * f64_max(0.0, 1.0 - crit_res * 0.01) * enemy_taken_mult[0],
                )
            } else {
                let a = raw_avg * enemy_eff_mult[i];
                (a, a * crit_multiplier)
            };
            havg[i] = avg;
            cavg[i] = c_avg;
            th_avg += avg;
            tc_avg += c_avg;
        }
        (smin, smax, hmin, hmax, havg, cavg, th_avg, tc_avg)
    };

    let (base_min, base_max) = if use_oh_only {
        (sk.offhand_base_min, sk.offhand_base_max)
    } else {
        (mh_base_min, mh_base_max)
    };
    let (summed_min, summed_max, hit_min, hit_max, hit_avg, crit_avg, total_hit_avg, total_crit_avg) =
        if use_both {
            let mh = eval_hand(&mh_base_min, &mh_base_max);
            let oh = eval_hand(&sk.offhand_base_min, &sk.offhand_base_max);
            let both_hit = sk.flags.combines_hits_when_dw || sk.flags.double_hits_when_dw;
            let combine = |a: &[f64; 5], b: &[f64; 5]| -> [f64; 5] {
                let mut o = [0.0f64; 5];
                for i in 0..5 {
                    o[i] = if both_hit {
                        a[i] + b[i]
                    } else {
                        0.5 * (a[i] + b[i])
                    };
                }
                o
            };
            let w = if both_hit { 1.0 } else { 0.5 };
            (
                combine(&mh.0, &oh.0),
                combine(&mh.1, &oh.1),
                combine(&mh.2, &oh.2),
                combine(&mh.3, &oh.3),
                combine(&mh.4, &oh.4),
                combine(&mh.5, &oh.5),
                (mh.6 + oh.6) * w,
                (mh.7 + oh.7) * w,
            )
        } else {
            eval_hand(&base_min, &base_max)
        };

    let deal_no_damage = ex.deal_no_damage != STAT_UNSET
        && (sv.flag(ex.deal_no_damage) || pv.flag(ex.deal_no_damage));
    let mod_dps_more = if ex.dps_stat != STAT_UNSET {
        sv.more(ex.dps_stat)
    } else {
        1.0
    };
    let cc_frac = crit_chance * 0.01;
    let average_hit = if sk.flags.fake_hit || deal_no_damage {
        0.0
    } else {
        total_hit_avg * (1.0 - cc_frac) + total_crit_avg * cc_frac
    };
    let average_damage = if deal_no_damage {
        0.0
    } else {
        average_hit * (hit_chance * 0.01)
    };
    let mut aftershock_effect = 1.0;
    if ex.aftershock_chance != STAT_UNSET {
        let as_chance = pv.sum(ModType::Base, ex.aftershock_chance);
        if as_chance > 0.0 {
            let as_dmg_more = if ex.aftershock_damage != STAT_UNSET {
                pv.more(ex.aftershock_damage)
            } else {
                1.0
            };
            aftershock_effect = 1.0 + (as_chance * 0.01) * as_dmg_more;
        }
    }
    let dps_mult = (if sk.dps_multiplier > 0.0 {
        sk.dps_multiplier
    } else {
        1.0
    }) * aftershock_effect
        * mod_dps_more;
    let qty_mult = if sk.quantity_multiplier > 0.0 {
        sk.quantity_multiplier
    } else {
        1.0
    };
    let cull_mult = if sk.cull_multiplier > 0.0 {
        sk.cull_multiplier
    } else {
        1.0
    };
    let res_dps_mult = if sk.reservation_dps_multiplier > 0.0 {
        sk.reservation_dps_multiplier
    } else {
        1.0
    };
    // Exact PoB2 Preview `CalcOffence.lua:5417` vs `7606`: cull & reservation mults apply to CombinedDPS, NOT TotalDPS!
    let total_dps = if deal_no_damage {
        0.0
    } else {
        average_damage * active_hit_speed * dps_mult * qty_mult
    };

    // 5. Ailments (Ignite, Bleed, Poison) matching CalcOffence.lua:6255-6500 & 6685-6720
    let eff_ailment_hit_speed = (if sk.flags.channel_release && channel_time > 0.0 {
        1.0 / channel_time
    } else {
        active_hit_speed
    }) * mod_dps_more;
    let active_totems = if sk.flags.totem {
        if let Some(ov) = if ex.totems_summoned != STAT_UNSET { pv.override_val(ex.totems_summoned) } else { None } {
            f64_max(1.0, ov)
        } else {
            let b = pv.sum_multi(ModType::Base, &[ex.active_totem_limit, ex.active_ballista_limit]);
            f64_max(1.0, b * calc_mod(&sv, &[ex.active_totem_limit]))
        }
    } else {
        1.0
    };
    // Enemy Ailment Threshold (for PoE2 Flammability -> Ignite chance!)
    let enemy_threshold = if raw.enemy_ailment_threshold > 0.0 {
        raw.enemy_ailment_threshold
    } else if ex.ailment_threshold != STAT_UNSET {
        let b = ev.sum(ModType::Base, ex.ailment_threshold);
        let m = calc_mod(&ev, &[ex.ailment_threshold]);
        f64_max(1.0, b * m)
    } else {
        0.0
    };
    let all_ele_ailments = ex.all_dmg_contributes_to_ele_ailments != STAT_UNSET
        && sv.flag(ex.all_dmg_contributes_to_ele_ailments);
    let fire_cannot_ignite = ex.fire_cannot_ignite != STAT_UNSET && sv.flag(ex.fire_cannot_ignite);
    let cannot_ignite = (ex.cannot_ignite != STAT_UNSET && sv.flag(ex.cannot_ignite))
        || (!all_ele_ailments && fire_cannot_ignite);
    let cannot_bleed = (ex.cannot_bleed != STAT_UNSET && sv.flag(ex.cannot_bleed))
        || (ex.phys_cannot_bleed != STAT_UNSET && sv.flag(ex.phys_cannot_bleed));
    let cannot_poison = (ex.cannot_poison != STAT_UNSET && sv.flag(ex.cannot_poison))
        || (ex.chaos_cannot_poison != STAT_UNSET && sv.flag(ex.chaos_cannot_poison));
    let ailment_cc_frac = if sk.flags.fake_hit || never_crit { 0.0 } else { cc_frac };

    let ailment_dot_ctx = sk.crit_strike_cond.map(|ci| {
        let mut c = env.ctx.clone();
        let idx = ci as usize;
        if idx < c.player_conditions.len() {
            c.player_conditions[idx] = true;
        }
        c
    });
    let calc_ailment = |chance_stat: u16,
                        dur_stat: u16,
                        faster_stat: u16,
                        slower_stat: u16,
                        pct_base: f64,
                        dur_base: f64,
                        src_min: f64,
                        src_max: f64,
                        spans: &[f64],
                        max_stacks: f64,
                        dot_dt_idx: usize,
                        is_gas_cloud: bool,
                        is_ignite: bool,
                        ailment_kw: u32,
                        dot_type_kw: u32|
     -> (f64, f64, f64) {
        if src_max <= 0.0 {
            return (0.0, dur_base, 0.0);
        }
        // Build exact PoB2 `dotCfg` (`CalcOffence.lua:6255`) so Deadly Poison / Swift Affliction match!
        let dot_mf = MOD_FLAG_DOT
            | MOD_FLAG_AILMENT
            | (sk.mod_flags & MOD_FLAG_WEAPON_MASK)
            | if (sk.mod_flags & MOD_FLAG_MELEE) != 0 { MOD_FLAG_MELEE_HIT } else { 0 };
        let dot_kf = (sk.kw_flags & !KW_FLAG_HIT) | KW_FLAG_AILMENT | ailment_kw | dot_type_kw;
        let av_base = env.ailment_view(dot_mf, dot_kf);
        let av = match ailment_dot_ctx.as_ref() {
            Some(c) => av_base.with_ctx(c),
            None => av_base,
        };
        let ailment_mag = if ex.ailment_magnitude != STAT_UNSET {
            calc_mod(&av, &[ex.ailment_magnitude])
        } else {
            1.0
        };
        let ailment_eff = if ex.ailment_effect != STAT_UNSET {
            calc_mod(&av, &[ex.ailment_effect])
        } else {
            1.0
        };

        let (chance_on_hit_pct, chance_on_crit_pct, chance_pct) = if is_gas_cloud {
            (100.0, 100.0, 100.0)
        } else if is_ignite && enemy_threshold > 0.0 {
            // Exact PoE2 Flammability Ignite chance (`CalcOffence.lua:6685-6710`)
            let ig_base = if ex.enemy_ignite_chance != STAT_UNSET {
                sv.sum_multi(ModType::Base, &[ex.enemy_ignite_chance, ex.ailment_chance])
            } else {
                sv.sum(ModType::Base, ex.ailment_chance)
            } + if ex.self_ignite_chance != STAT_UNSET {
                ev.sum(ModType::Base, ex.self_ignite_chance)
            } else {
                0.0
            };
            let ig_inc = if ex.enemy_ignite_chance != STAT_UNSET {
                sv.sum_multi(ModType::Inc, &[ex.enemy_ignite_chance, ex.ailment_chance])
            } else {
                sv.sum(ModType::Inc, ex.ailment_chance)
            } + if ex.self_ignite_chance != STAT_UNSET {
                ev.sum(ModType::Inc, ex.self_ignite_chance)
            } else {
                0.0
            };
            let ig_more = if ex.enemy_ignite_chance != STAT_UNSET {
                sv.more_multi(&[ex.enemy_ignite_chance, ex.ailment_chance])
            } else {
                sv.more(ex.ailment_chance)
            } * if ex.self_ignite_chance != STAT_UNSET {
                ev.more(ex.self_ignite_chance)
            } else {
                1.0
            };
            let hit_avg = 0.5 * (src_min + src_max);
            let crit_avg = hit_avg * crit_multiplier;
            let mult_m = f64_max(0.0, 1.0 + ig_inc * 0.01) * ig_more;
            let mut hit_flam = (hit_avg / enemy_threshold * IGNITE_CHANCE_MULTIPLIER + ig_base) * mult_m;
            let mut crit_flam = (crit_avg / enemy_threshold * IGNITE_CHANCE_MULTIPLIER + ig_base) * mult_m;
            let hr = (hit_chance * 0.01) * eff_ailment_hit_speed * dps_mult;
            let avg_flam = hit_flam * (1.0 - ailment_cc_frac) + crit_flam * ailment_cc_frac;
            let other_flam = avg_flam * f64_max(hr * BASE_FLAMMABILITY_DURATION - 1.0, 0.0);
            hit_flam = f64_clamp(hit_flam + other_flam, 0.0, 100.0);
            crit_flam = f64_clamp(crit_flam + other_flam, 0.0, 100.0);
            let combined = f64_clamp(
                hit_flam * (1.0 - ailment_cc_frac) + crit_flam * ailment_cc_frac,
                0.0,
                100.0,
            );
            (hit_flam, crit_flam, combined)
        } else {
            let ch_b = sv.sum_multi(ModType::Base, &[chance_stat, ex.ailment_chance]);
            let ch_m = calc_mod(&sv, &[chance_stat, ex.ailment_chance]);
            let mut c = f64_clamp(ch_b * ch_m, 0.0, 100.0);
            if c <= 0.0 && sk.flags.fake_hit && sk.flags.poison && chance_stat == ex.poison_chance {
                c = 100.0;
            }
            (c, c, c)
        };
        if chance_pct <= 0.0 {
            return (0.0, dur_base, 0.0);
        }
        let rate_mod = f64_max(
            0.01,
            calc_mod(&av, &[faster_stat]) / f64_max(0.01, calc_mod(&av, &[slower_stat])),
        );
        let dur_mod = f64_max(0.0, calc_mod(&av, &[dur_stat, ex.enemy_ailment_duration]));
        let duration = dur_base * dur_mod / rate_mod;

        let mut stacks = if is_gas_cloud {
            1.0
        } else {
            let mut st = (hit_chance * 0.01) * (chance_pct * 0.01) * dps_mult;
            if cooldown.cooldown > 0.0 && cooldown.cooldown.is_finite() {
                let hit_t = if eff_ailment_hit_speed > 0.0 { 1.0 / eff_ailment_hit_speed } else { base_time };
                st *= duration / f64_max(cooldown.cooldown, hit_t);
            } else if eff_ailment_hit_speed > 0.0 {
                st *= duration * eff_ailment_hit_speed;
            }
            st * active_totems
        };
        if !stacks.is_finite() {
            stacks = 1.0;
        }
        let active_stacks = f64_min(stacks, max_stacks);
        let dmg_avg = if !is_gas_cloud
            && max_stacks.is_finite()
            && max_stacks >= 1.0
            && max_stacks <= 1000.0
            && stacks > 0.0
            && hit_chance > 0.0
            && active_stacks > 0.0
        {
            // Exact order-statistic strongest-ailment expectation (`engine_bridge.lua:431-511`)
            let hit = hit_chance * 0.01;
            let attempts = stacks / (hit * (chance_pct * 0.01));
            let lim = pob_round(max_stacks) as usize;
            let sum = strongest_ailments(
                spans,
                src_min,
                if crit_multiplier > 0.0 { crit_multiplier } else { 1.0 },
                ailment_cc_frac,
                hit * (chance_on_hit_pct * 0.01),
                hit * (chance_on_crit_pct * 0.01),
                attempts,
                lim,
            );
            sum / active_stacks
        } else {
            let potential = stacks / f64_max(1.0, max_stacks);
            let roll_avg = if potential > 1.0 {
                (stacks - (max_stacks - 1.0) * 0.5) / (stacks + 1.0)
            } else {
                0.5
            };
            let a_hit_avg = src_min + (src_max - src_min) * roll_avg;
            let a_crit_avg = a_hit_avg * crit_multiplier;
            let a_crit_p = 1.0 - pow_f(1.0 - ailment_cc_frac, f64_max(potential, 1.0));
            a_hit_avg * (1.0 - a_crit_p) + a_crit_avg * a_crit_p
        };

        let e_res = match raw.enemy_resist_override {
            Some(ov) => ov[dot_dt_idx],
            None => {
                let is_dot_ele = dot_dt_idx == 1 || dot_dt_idx == 2 || dot_dt_idx == 3;
                let ele_r = if is_dot_ele { ex.enemy_ele_resist } else { STAT_UNSET };
                ev.sum_multi(ModType::Base, &[ex.enemy_resist[dot_dt_idx], ele_r])
            }
        };
        let edv = env.enemy_dot_view(dot_mf, dot_kf);
        let dot_taken_inc = edv.sum_multi(
            ModType::Inc,
            &[ex.dmg_taken, ex.dot_dmg_taken, ex.dmg_taken_type[dot_dt_idx], ex.dot_dmg_taken_type[dot_dt_idx]],
        );
        let dot_taken_more = edv.more_multi(&[
            ex.dmg_taken,
            ex.dot_dmg_taken,
            ex.dmg_taken_type[dot_dt_idx],
            ex.dot_dmg_taken_type[dot_dt_idx],
        ]);
        let eff_m = f64_max(
            0.0,
            (1.0 - f64_clamp(e_res, -200.0, 90.0) * 0.01)
                * f64_max(0.0, 1.0 + dot_taken_inc * 0.01)
                * dot_taken_more,
        );

        let dps = f64_min(
            dmg_avg * (pct_base * ailment_mag) * ailment_eff * rate_mod * active_stacks * eff_m,
            DOT_DPS_CAP,
        );
        (chance_pct, duration, dps)
    };

    // Default PoE2 scaling sources: Ignite <- Fire(3) (or all 5 types when AllDamageContributesToElementalAilments),
    // Bleed <- Phys(0), Poison <- Phys(0)+Chaos(4)
    let (ig_ch, ig_dur, ig_dps) = if cannot_ignite || sk.flags.fake_hit {
        (0.0, IGNITE_DURATION_BASE, 0.0)
    } else {
        let fire_i = DamageType::Fire as usize;
        let (ig_min, ig_max, ig_spans_vec, ig_span_len) = if all_ele_ailments {
            let mut smin = 0.0;
            let mut smax = 0.0;
            let mut sp = [0.0f64; 5];
            let mut n = 0usize;
            for d in 0..5 {
                if d == fire_i && fire_cannot_ignite {
                    continue;
                }
                smin += hit_min[d];
                smax += hit_max[d];
                sp[n] = hit_max[d] - hit_min[d];
                n += 1;
            }
            (smin, smax, sp, n)
        } else {
            let mut sp = [0.0f64; 5];
            sp[0] = hit_max[fire_i] - hit_min[fire_i];
            (hit_min[fire_i], hit_max[fire_i], sp, 1)
        };
        calc_ailment(
            ex.ignite_chance,
            ex.ignite_duration,
            ex.ignite_faster,
            ex.ignite_slower,
            IGNITE_PERCENT_BASE,
            IGNITE_DURATION_BASE,
            ig_min,
            ig_max,
            &ig_spans_vec[..ig_span_len],
            1.0,
            fire_i,
            false,
            true,
            KW_FLAG_IGNITE,
            KW_FLAG_FIRE_DOT,
        )
    };
    let bleed_max_stacks = if ex.bleed_can_stack != STAT_UNSET && sv.flag(ex.bleed_can_stack) {
        (1.0 + sv.sum(ModType::Base, ex.bleed_stacks)) * sv.more(ex.bleed_stacks)
    } else {
        1.0
    };
    let (bl_ch, bl_dur, bl_dps) = if cannot_bleed || sk.flags.fake_hit {
        (0.0, BLEED_DURATION_BASE, 0.0)
    } else {
        let phys_i = DamageType::Physical as usize;
        let bl_spans = [hit_max[phys_i] - hit_min[phys_i]];
        calc_ailment(
            ex.bleed_chance,
            ex.bleed_duration,
            ex.bleed_faster,
            ex.bleed_slower,
            BLEED_PERCENT_BASE,
            BLEED_DURATION_BASE,
            hit_min[phys_i],
            hit_max[phys_i],
            &bl_spans,
            bleed_max_stacks,
            phys_i,
            false,
            false,
            KW_FLAG_BLEED,
            KW_FLAG_PHYS_DOT,
        )
    };
    let poison_max_stacks = if ex.poison_can_stack != STAT_UNSET && sv.flag(ex.poison_can_stack) {
        (1.0 + sv.sum(ModType::Base, ex.poison_stacks)) * sv.more(ex.poison_stacks)
    } else {
        1.0
    };
    let fake_hit_can_poison = sk.flags.gas_cloud_poison || sk.flags.poison;
    let (po_ch, po_dur, po_dps) = if cannot_poison || (sk.flags.fake_hit && !fake_hit_can_poison) {
        (0.0, POISON_DURATION_BASE, 0.0)
    } else {
        let phys_i = DamageType::Physical as usize;
        let chaos_i = DamageType::Chaos as usize;
        let po_spans = [hit_max[phys_i] - hit_min[phys_i], hit_max[chaos_i] - hit_min[chaos_i]];
        calc_ailment(
            ex.poison_chance,
            ex.poison_duration,
            ex.poison_faster,
            ex.poison_slower,
            POISON_PERCENT_BASE,
            POISON_DURATION_BASE,
            hit_min[phys_i] + hit_min[chaos_i],
            hit_max[phys_i] + hit_max[chaos_i],
            &po_spans,
            poison_max_stacks,
            chaos_i,
            sk.flags.gas_cloud_poison,
            false,
            KW_FLAG_POISON,
            KW_FLAG_CHAOS_DOT,
        )
    };
    let (ig_dps, bl_dps, po_dps) = if deal_no_damage {
        (0.0, 0.0, 0.0)
    } else {
        (ig_dps, bl_dps, po_dps)
    };
    let total_dot_dps = f64_min(ig_dps + bl_dps + po_dps, DOT_DPS_CAP);
    let combined_dps = if deal_no_damage {
        0.0
    } else {
        (total_dps + total_dot_dps) * cull_mult * res_dps_mult
    };
    // PoB2 `CalcOffence.lua`: fake-hit skills (e.g. Gas Arrow cloud) report 0 display crit!
    let (disp_pre_crit, disp_crit_chance, disp_crit_mult) = if sk.flags.fake_hit || never_crit {
        (0.0, 0.0, if sk.flags.fake_hit { 0.0 } else { crit_multiplier })
    } else {
        (pre_crit, crit_chance, crit_multiplier)
    };

    // 6. Mana cost
    let mana_cost = if sk.mana_cost_base > 0.0 || s.mana_cost != STAT_UNSET {
        let base_c = sk.mana_cost_base + sv.sum(ModType::Base, s.mana_cost);
        f64_max(0.0, pob_round(base_c * calc_mod(&sv, &[s.mana_cost])))
    } else {
        0.0
    };

    OffenceOutputs {
        base_min,
        base_max,
        summed_min,
        summed_max,
        hit_min,
        hit_max,
        hit_avg,
        crit_avg,
        enemy_eff_mult,
        accuracy,
        accuracy_hit_chance,
        hit_chance,
        pre_effective_crit_chance: disp_pre_crit,
        crit_chance: disp_crit_chance,
        crit_multiplier: disp_crit_mult,
        action_speed_mod,
        speed,
        hit_speed,
        hit_time,
        channel_time,
        channel_speed,
        firing_rate,
        effective_reload_time,
        cooldown,
        average_hit,
        average_damage,
        total_dps,
        ailments: AilmentOutputs {
            ignite_chance_pct: ig_ch,
            ignite_duration: ig_dur,
            ignite_dps: ig_dps,
            bleed_chance_pct: bl_ch,
            bleed_duration: bl_dur,
            bleed_dps: bl_dps,
            poison_chance_pct: po_ch,
            poison_duration: po_dur,
            poison_dps: po_dps,
            poison_max_stacks,
            total_dot_dps,
        },
        combined_dps,
        mana_cost,
        minion_per_dps: 0.0,
        minion_active_count: 0,
        minion_life: 0.0,
        minion_total_dps: 0.0,
    }
}
