//! Exact PoE2 Preview `CalcOffence` incremental recomputation.
//!
//! Verified directly against `build/preview101/preview/src/Modules/CalcOffence.lua`:
//! - Conversion order: Physical (0) -> Lightning (1) -> Cold (2) -> Fire (3) -> Chaos (4)
//! - PoE2 conversion rule (`CalcOffence.lua:4917`): `calcDamage(..., typeFlags = 0)` —
//!   each destination type uses `Damage`, `<Target>Damage`, and `ElementalDamage` (if elemental).
//! - Gain-as-extra (`calcGainedDamage`): applies to `base * conv.mult + converted`.
//! - `CritChance`: `round(((baseCrit + base) * (1 + inc/100) * more + enemyCrit) * 100) / 100`,
//!   capped at `CritChanceCap` (default 100), confirmed by `AccuracyHitChance / 100`.
//! - `CritMultiplier`: `1 + max(0, (base/100) * (1 + inc/100) * more)`.
//! - `Speed`: `1 / (baseTime / round2((1 + inc/100) * more) + totalAddTime) * actionSpeedMod`.
//! - Baseline-anchored exact ratio so unmodeled static multipliers cancel cleanly!

use crate::calc_defence::player_hit_chance;
use crate::math_nostd::{f64_clamp, f64_max, f64_min, pob_round, pob_round2};
use crate::mod_db::{ModType, QueryView, STAT_UNSET};
use crate::snapshot::{BuildSnapshot, ConversionMatrix, DamageType, GuardFlags};

/// Apply exact PoB2 `CalcOffence.lua` lines 199-231 & 4851-4858 conversion + gain-as-extra.
/// Input arrays are indexed in PoE2 order: `[Physical, Lightning, Cold, Fire, Chaos]`.
pub fn apply_conversion_and_gain(
    base_min: &[f64; 5],
    base_max: &[f64; 5],
    conv: &ConversionMatrix,
) -> ([f64; 5], [f64; 5]) {
    let mut converted_min = [0.0f64; 5];
    let mut converted_max = [0.0f64; 5];

    for dst in 0..5 {
        for src in 0..5 {
            let mult = conv.convert[src][dst];
            if mult > 0.0 {
                converted_min[dst] += base_min[src] * mult;
                converted_max[dst] += base_max[src] * mult;
            }
        }
    }

    let mut gained_min = [0.0f64; 5];
    let mut gained_max = [0.0f64; 5];
    for dst in 0..5 {
        for src in 0..5 {
            let gain = conv.gain[src][dst];
            if gain > 0.0 {
                let src_min = base_min[src] * conv.remain[src] + converted_min[src];
                let src_max = base_max[src] * conv.remain[src] + converted_max[src];
                gained_min[dst] += src_min * gain;
                gained_max[dst] += src_max * gain;
            }
        }
    }

    let mut out_min = [0.0f64; 5];
    let mut out_max = [0.0f64; 5];
    for i in 0..5 {
        out_min[i] = base_min[i] * conv.remain[i] + converted_min[i] + gained_min[i];
        out_max[i] = base_max[i] * conv.remain[i] + converted_max[i] + gained_max[i];
    }
    (out_min, out_max)
}

/// Compute scaled hit damage range for a single damage type using PoE2's `damageStatsForTypes`.
#[inline]
pub fn calc_hit_damage_range(
    view: &QueryView<'_>,
    snap: &BuildSnapshot,
    dt: DamageType,
    summed_min: f64,
    summed_max: f64,
) -> (f64, f64) {
    if summed_min == 0.0 && summed_max == 0.0 {
        return (0.0, 0.0);
    }
    let s = &snap.stats;
    let ele = if dt.is_elemental() {
        s.elemental_damage
    } else {
        STAT_UNSET
    };
    let ids = [s.damage, s.damage_type_stat(dt as usize), ele];
    let inc = 1.0 + view.sum_multi(ModType::Inc, &ids) * 0.01;
    let more = view.more_multi(&ids);
    let m = f64_max(0.0, inc) * more;
    (pob_round(summed_min * m), pob_round(summed_max * m))
}

#[derive(Clone, Debug)]
pub struct OffenceResult {
    pub crit_chance: f64,
    pub crit_multiplier: f64,
    pub accuracy: f64,
    pub hit_chance: f64,
    pub speed: f64,
    pub average_hit: f64,
    pub average_damage: f64,
    pub total_dps: f64,
    pub primary_dps: f64,
}

/// Incremental `CalcOffence` recompute using immutable `base_view` vs overlay `delta_view`.
pub fn recompute_offence(
    snap: &BuildSnapshot,
    base_view: &QueryView<'_>,
    delta_view: &QueryView<'_>,
    d_accuracy_from_dex: f64,
    guards: &mut GuardFlags,
) -> OffenceResult {
    let b = &snap.baseline;
    let sm = &snap.skill_meta;
    let s = &snap.stats;

    // 1. Accuracy & HitChance
    let cannot_be_evaded = delta_view.flag(s.cannot_be_evaded) || !sm.is_attack;
    let old_acc_b = base_view.sum(ModType::Base, s.accuracy);
    let new_acc_b = delta_view.sum(ModType::Base, s.accuracy);
    let old_acc_m = base_view.calc_mod(&[s.accuracy]);
    let new_acc_m = delta_view.calc_mod(&[s.accuracy]);
    let new_accuracy = if old_acc_b == new_acc_b && old_acc_m == new_acc_m && d_accuracy_from_dex == 0.0 {
        b.accuracy
    } else {
        if base_view.has_unsupported_tag_for_stat(s.accuracy, None) {
            guards.set(GuardFlags::UNSUPPORTED_TAG);
        }
        if b.accuracy == 0.0 && !cannot_be_evaded {
            guards.set(GuardFlags::UNSUPPORTED_MOD);
        }
        let eff_base = if old_acc_m > 0.0 {
            b.accuracy / old_acc_m
        } else {
            old_acc_b
        };
        f64_max(
            0.0,
            pob_round((eff_base + (new_acc_b - old_acc_b) + d_accuracy_from_dex) * new_acc_m),
        )
    };

    let old_hc_mod = base_view.calc_mod(&[s.hit_chance]);
    let new_hc_mod = delta_view.calc_mod(&[s.hit_chance]);
    let new_acc_hit_chance = if cannot_be_evaded || (new_accuracy == b.accuracy && new_hc_mod == old_hc_mod) {
        b.accuracy_hit_chance
    } else {
        let old_raw = player_hit_chance(sm.enemy_evasion, b.accuracy) * old_hc_mod;
        let new_raw = player_hit_chance(sm.enemy_evasion, new_accuracy) * new_hc_mod;
        f64_clamp(b.accuracy_hit_chance + (new_raw - old_raw), 5.0, 100.0)
    };
    let new_hit_chance = if new_acc_hit_chance == b.accuracy_hit_chance {
        b.hit_chance
    } else {
        new_acc_hit_chance * (1.0 - sm.enemy_block_chance * 0.01)
    };

    // 2. Crit chance & multiplier
    let old_cc_b = base_view.sum(ModType::Base, s.crit_chance);
    let new_cc_b = delta_view.sum(ModType::Base, s.crit_chance);
    let old_cc_i = base_view.sum(ModType::Inc, s.crit_chance);
    let new_cc_i = delta_view.sum(ModType::Inc, s.crit_chance);
    let old_cc_m = base_view.more(s.crit_chance);
    let new_cc_m = delta_view.more(s.crit_chance);
    let new_crit_chance = if old_cc_b == new_cc_b
        && old_cc_i == new_cc_i
        && old_cc_m == new_cc_m
        && new_acc_hit_chance == b.accuracy_hit_chance
    {
        b.crit_chance
    } else {
        if (old_cc_b != new_cc_b || old_cc_i != new_cc_i || old_cc_m != new_cc_m)
            && base_view.has_unsupported_tag_for_stat(s.crit_chance, None)
        {
            guards.set(GuardFlags::UNSUPPORTED_TAG);
        }
        let old_pre = pob_round(
            ((sm.base_crit + old_cc_b) * f64_max(0.0, 1.0 + old_cc_i * 0.01) * old_cc_m) * 100.0,
        ) * 0.01;
        let new_pre = pob_round(
            ((sm.base_crit + new_cc_b) * f64_max(0.0, 1.0 + new_cc_i * 0.01) * new_cc_m) * 100.0,
        ) * 0.01;
        let pre_cap_old = f64_clamp(old_pre, 0.0, sm.crit_chance_cap);
        let pre_cap_new = f64_clamp(new_pre, 0.0, sm.crit_chance_cap);
        let d_pre = pre_cap_new - pre_cap_old;
        let base_pre = if b.accuracy_hit_chance > 0.0 {
            b.crit_chance / (b.accuracy_hit_chance * 0.01)
        } else {
            b.crit_chance
        };
        if (old_cc_b != new_cc_b || old_cc_i != new_cc_i || old_cc_m != new_cc_m)
            && base_pre > 0.0
            && (pre_cap_old - base_pre).abs() > f64_max(0.5, base_pre * 0.05)
        {
            guards.set(GuardFlags::UNSUPPORTED_MOD);
        }
        let eff_pre = f64_clamp(base_pre + d_pre, 0.0, sm.crit_chance_cap);
        let mut eff = eff_pre * (new_acc_hit_chance * 0.01);
        if delta_view.flag(s.crit_chance_lucky) {
            let p = eff * 0.01;
            eff = (1.0 - (1.0 - p) * (1.0 - p)) * 100.0;
        }
        f64_clamp(eff, 0.0, 100.0)
    };

    let old_cm_b = base_view.sum(ModType::Base, s.crit_multiplier);
    let new_cm_b = delta_view.sum(ModType::Base, s.crit_multiplier);
    let old_cm_i = base_view.sum(ModType::Inc, s.crit_multiplier);
    let new_cm_i = delta_view.sum(ModType::Inc, s.crit_multiplier);
    let old_cm_m = base_view.more(s.crit_multiplier);
    let new_cm_m = delta_view.more(s.crit_multiplier);
    let new_crit_mult = if delta_view.flag(s.no_crit_multiplier) {
        1.0
    } else if old_cm_b == new_cm_b && old_cm_i == new_cm_i && old_cm_m == new_cm_m {
        b.crit_multiplier
    } else {
        if base_view.has_unsupported_tag_for_stat(s.crit_multiplier, None) {
            guards.set(GuardFlags::UNSUPPORTED_TAG);
        }
        let old_extra = (old_cm_b * 0.01) * f64_max(0.0, 1.0 + old_cm_i * 0.01) * old_cm_m;
        let new_extra = (new_cm_b * 0.01) * f64_max(0.0, 1.0 + new_cm_i * 0.01) * new_cm_m;
        if (1.0 + old_extra - b.crit_multiplier).abs() > 0.05 {
            guards.set(GuardFlags::UNSUPPORTED_MOD);
        }
        1.0 + f64_max(0.0, (b.crit_multiplier - 1.0) + (new_extra - old_extra))
    };

    // 3. Speed (attack / cast rate)
    let old_sp_i = base_view.sum(ModType::Inc, s.speed);
    let new_sp_i = delta_view.sum(ModType::Inc, s.speed);
    let old_sp_m = base_view.more(s.speed);
    let new_sp_m = delta_view.more(s.speed);
    let old_add_t = base_view.sum_multi(ModType::Base, &[s.total_attack_time, s.total_cast_time]);
    let new_add_t = delta_view.sum_multi(ModType::Base, &[s.total_attack_time, s.total_cast_time]);
    let old_as = base_view.calc_mod(&[s.action_speed]);
    let new_as = delta_view.calc_mod(&[s.action_speed]);
    let new_speed = if old_sp_i == new_sp_i
        && old_sp_m == new_sp_m
        && old_add_t == new_add_t
        && old_as == new_as
    {
        b.speed
    } else {
        if base_view.has_unsupported_tag_multi(&[s.speed, s.total_attack_time, s.total_cast_time, s.action_speed], None) {
            guards.set(GuardFlags::UNSUPPORTED_TAG);
        }
        let old_rate_m = f64_max(0.01, pob_round2(f64_max(0.0, 1.0 + old_sp_i * 0.01) * old_sp_m));
        let new_rate_m = f64_max(0.01, pob_round2(f64_max(0.0, 1.0 + new_sp_i * 0.01) * new_sp_m));
        // Detect fixed-attack-time / dual-wield / unmodeled speed multiplier mismatch:
        // baseline Speed disagrees with reconstructed `rate_m * action_speed / base_time` by > 5%.
        if (old_sp_i != new_sp_i || old_sp_m != new_sp_m)
            && sm.base_time > 0.0
            && old_add_t == 0.0
            && b.speed > 0.0
        {
            let recon_speed = old_rate_m * old_as / sm.base_time;
            if ((recon_speed - b.speed).abs() / b.speed) > 0.05 {
                guards.set(GuardFlags::DUAL_WIELD);
            }
        }
        let old_t = sm.base_time / old_rate_m + old_add_t;
        let new_t = sm.base_time / new_rate_m + new_add_t;
        let as_ratio = if old_as > 0.0 { new_as / old_as } else { 1.0 };
        let res_spd = if new_t > 0.0 && old_t > 0.0 {
            b.speed * (old_t / new_t) * as_ratio
        } else {
            b.speed * as_ratio
        };
        // Exerted attack uptime depends on player attack rate vs warcry cooldown.
        if res_spd != b.speed
            && (base_view.sum(ModType::Base, s.exert_warcry_count) > 0.0
                || base_view.sum(ModType::Base, s.num_infernal_empowers) > 0.0)
        {
            guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
        }
        res_spd
    };

    // 4. Flat added damage -> conversion/gain -> INC/MORE per type
    let mut old_base_min = sm.base_min;
    let mut old_base_max = sm.base_max;
    let mut new_base_min = sm.base_min;
    let mut new_base_max = sm.base_max;
    let mut flat_changed = false;
    let old_added_g = base_view.calc_mod(&[s.added_damage]);
    let new_added_g = delta_view.calc_mod(&[s.added_damage]);
    for i in 0..5 {
        let old_min_add = base_view.sum(ModType::Base, s.min_damage[i]);
        let new_min_add = delta_view.sum(ModType::Base, s.min_damage[i]);
        let old_max_add = base_view.sum(ModType::Base, s.max_damage[i]);
        let new_max_add = delta_view.sum(ModType::Base, s.max_damage[i]);
        let old_t_m = base_view.calc_mod(&[s.added_type_damage[i]]) * old_added_g;
        let new_t_m = delta_view.calc_mod(&[s.added_type_damage[i]]) * new_added_g;
        let d_min = (new_min_add * new_t_m - old_min_add * old_t_m) * sm.base_multiplier;
        let d_max = (new_max_add * new_t_m - old_max_add * old_t_m) * sm.base_multiplier;
        if d_min != 0.0 || d_max != 0.0 {
            flat_changed = true;
            new_base_min[i] = f64_max(0.0, old_base_min[i] + d_min);
            new_base_max[i] = f64_max(0.0, old_base_max[i] + d_max);
        }
        let _ = (&mut old_base_min, &mut old_base_max);
    }

    let (old_sum_min, old_sum_max, new_sum_min, new_sum_max) = if flat_changed {
        let (omin, omax) = apply_conversion_and_gain(&old_base_min, &old_base_max, &sm.conversion);
        let (nmin, nmax) = apply_conversion_and_gain(&new_base_min, &new_base_max, &sm.conversion);
        (omin, omax, nmin, nmax)
    } else {
        (sm.summed_min, sm.summed_max, sm.summed_min, sm.summed_max)
    };

    let mut total_hit_old = 0.0;
    let mut total_hit_new = 0.0;
    let mut scaled_sum_old = 0.0;
    let mut scaled_sum_new = 0.0;
    let mut any_dmg_mod_changed = flat_changed;

    for dt in DamageType::ALL {
        let i = dt as usize;
        let ele = if dt.is_elemental() {
            s.elemental_damage
        } else {
            STAT_UNSET
        };
        let ids = [s.damage, s.damage_type_stat(i), ele];
        let old_inc = base_view.sum_multi(ModType::Inc, &ids);
        let new_inc = delta_view.sum_multi(ModType::Inc, &ids);
        let old_more = base_view.more_multi(&ids);
        let new_more = delta_view.more_multi(&ids);
        let old_m = f64_max(0.0, 1.0 + old_inc * 0.01) * old_more;
        let new_m = f64_max(0.0, 1.0 + new_inc * 0.01) * new_more;

        let base_type_avg = sm.hit_avg[i];
        let sum_old_avg = 0.5 * (old_sum_min[i] + old_sum_max[i]);
        let sum_new_avg = 0.5 * (new_sum_min[i] + new_sum_max[i]);
        let calc_old = sum_old_avg * old_m;
        let calc_new = sum_new_avg * new_m;
        if old_inc != new_inc || old_more != new_more {
            any_dmg_mod_changed = true;
            if base_view.has_unsupported_tag_multi(&ids, None) {
                guards.set(GuardFlags::UNSUPPORTED_TAG);
            }
        }
        total_hit_old += base_type_avg;
        if base_type_avg > 0.0 && calc_old > 0.0 {
            total_hit_new += base_type_avg * (calc_new / calc_old);
        } else if calc_new > 0.0 && calc_old == 0.0 {
            if delta_view.flag(s.deal_no[i]) {
                // PoB2 DealNo<Type> zeroes direct hit damage of this type (e.g. Brutality).
                let has_conv_or_gain = (0..5).any(|dst| {
                    dst != i
                        && !delta_view.flag(s.deal_no[dst])
                        && (sm.conversion.convert[i][dst] > 0.0 || sm.conversion.gain[i][dst] > 0.0)
                });
                if has_conv_or_gain {
                    guards.set(GuardFlags::UNSUPPORTED_MOD);
                }
            } else {
                // Zero baseline hit_avg cannot anchor enemy resist / damage taken / ElementalConflux.
                guards.set(GuardFlags::UNSUPPORTED_MOD);
            }
        } else {
            total_hit_new += base_type_avg;
        }
        scaled_sum_old += calc_old;
        scaled_sum_new += calc_new;
    }

    // Fallback global DPS mod delta (`DPS` stat)
    let old_dps_m = base_view.more(s.dps);
    let new_dps_m = delta_view.more(s.dps);
    let dps_stat_ratio = if old_dps_m > 0.0 {
        new_dps_m / old_dps_m
    } else {
        1.0
    };

    // If snapshot had zero per-type hit averages (e.g. synthetic unit test or exotic skill),
    // fall back to summed damage ratio or global Damage inc/more ratio cleanly.
    let dmg_ratio = if any_dmg_mod_changed || dps_stat_ratio != 1.0 {
        if total_hit_old > 0.0 {
            (total_hit_new / total_hit_old) * dps_stat_ratio
        } else if scaled_sum_old > 0.0 {
            (scaled_sum_new / scaled_sum_old) * dps_stat_ratio
        } else {
            let old_g = base_view.calc_mod(&[s.damage]);
            let new_g = delta_view.calc_mod(&[s.damage]);
            let g_ratio = if old_g > 0.0 { new_g / old_g } else { 1.0 };
            g_ratio * dps_stat_ratio
        }
    } else {
        1.0
    };

    let crit_effect_old = 1.0 + (b.crit_chance * 0.01) * (b.crit_multiplier - 1.0);
    let crit_effect_new = 1.0 + (new_crit_chance * 0.01) * (new_crit_mult - 1.0);
    let crit_ratio = if crit_effect_old > 0.0 {
        crit_effect_new / crit_effect_old
    } else {
        1.0
    };
    let speed_ratio = if b.speed > 0.0 {
        new_speed / b.speed
    } else {
        1.0
    };
    let hit_ratio = if b.hit_chance > 0.0 {
        new_hit_chance / b.hit_chance
    } else {
        1.0
    };

    let new_avg_hit = b.average_hit * dmg_ratio * crit_ratio;
    let new_avg_dmg = b.average_damage * dmg_ratio * crit_ratio * hit_ratio;
    let new_total_dps = b.total_dps * dmg_ratio * crit_ratio * hit_ratio * speed_ratio;

    let base_primary = b.primary_dps(sm.use_full_dps);
    let total_ratio = dmg_ratio * crit_ratio * hit_ratio * speed_ratio;
    let offence_mod_changed = any_dmg_mod_changed
        || dps_stat_ratio != 1.0
        || old_acc_b != new_acc_b
        || old_acc_m != new_acc_m
        || old_cc_b != new_cc_b
        || old_cc_i != new_cc_i
        || old_cc_m != new_cc_m
        || old_cm_b != new_cm_b
        || old_cm_i != new_cm_i
        || old_cm_m != new_cm_m
        || old_sp_i != new_sp_i
        || old_sp_m != new_sp_m
        || old_add_t != new_add_t
        || old_as != new_as;
    let new_primary_dps = if sm.use_full_dps
        && b.full_dps > b.combined_dps * 1.01
        && (total_ratio != 1.0 || offence_mod_changed)
    {
        // Multi-group FullDPS: single-skill snapshot lacks secondary groups' modDBs.
        guards.set(GuardFlags::UNSUPPORTED_MOD);
        base_primary
    } else if total_ratio == 1.0 {
        base_primary
    } else if sm.use_full_dps && b.full_dps > 0.0 && b.combined_dps > 0.0 {
        let main_share = f64_min(b.combined_dps / b.full_dps, 1.0);
        f64_max(1.0, b.full_dps * (1.0 - main_share + main_share * total_ratio))
    } else if b.total_dot_dps > 0.0 && b.total_dps > 0.0 {
        // Ignite/Bleed/Poison DoTs scale non-trivially with hit damage & crit multiplier.
        if b.total_dot_dps > b.total_dps * 0.01 && (dmg_ratio != 1.0 || crit_ratio != 1.0) {
            guards.set(GuardFlags::AILMENT_DOMINANT);
        }
        // Preserve ReservationDPS multiplier (`CombinedDPS = (TotalDPS + TotalDotDPS) * res_mult`).
        let sum_base = b.total_dps + b.total_dot_dps;
        let res_mult = if base_primary > sum_base {
            base_primary / sum_base
        } else {
            1.0
        };
        let hit_part = b.total_dps * total_ratio;
        f64_max(1.0, (hit_part + b.total_dot_dps) * res_mult)
    } else {
        let sum_base = b.total_dps;
        let res_mult = if sum_base > 0.0 && base_primary > sum_base {
            base_primary / sum_base
        } else {
            1.0
        };
        f64_max(1.0, (base_primary / res_mult) * total_ratio * res_mult)
    };

    OffenceResult {
        crit_chance: new_crit_chance,
        crit_multiplier: new_crit_mult,
        accuracy: new_accuracy,
        hit_chance: new_hit_chance,
        speed: new_speed,
        average_hit: new_avg_hit,
        average_damage: new_avg_dmg,
        total_dps: new_total_dps,
        primary_dps: new_primary_dps,
    }
}
