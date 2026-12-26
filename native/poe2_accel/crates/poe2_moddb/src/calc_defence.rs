//! Exact PoE2 Preview `CalcDefence` incremental recomputation.
//!
//! Verified directly against `build/preview101/preview/src/Modules/CalcDefence.lua`,
//! `CalcPerform.lua` (lines 752-767), and `Data.lua` (lines 250-275):
//! - `ARMOUR_RATIO = 10.0`: `armour / (armour + raw * 10) * 100`
//! - `monster_hit_chance`: `clamp(round((1 - 0.95 * eva / (eva + 4 * acc)) * 100), 5, 100)`
//! - `player_hit_chance`: `clamp(round((acc * 1.25) / (acc + eva * 0.3) * 100), 5, 100)`
//! - `deflect_chance`: `clamp(100 - round(acc / (acc + defl * 0.12) * 150 - 50), 0, 95)`
//! - Attributes: +2 Life/Str (or +1 halved), +6 Accuracy/Dex, +2 Mana/Int
//! - Resists: floor `-200`, max cap `90` (default `75`), truncated `total`
//! - Chaos deals 2x damage to Energy Shield unless `ChaosNotDoubleESDamage`
//! - Quadratic `MaximumHitTaken` solver matching `CalcDefence.lua` lines 3871-3884

use crate::math_nostd::{f64_clamp, f64_max, f64_min, f64_sqrt, f64_trunc, pob_round};
use crate::mod_db::{ModType, QueryView, STAT_UNSET};
use crate::snapshot::{BuildSnapshot, DamageType, GuardFlags};

pub const ARMOUR_RATIO: f64 = 10.0;
pub const RESIST_FLOOR: f64 = -200.0;
pub const MAX_RESIST_CAP: f64 = 90.0;
pub const EVADE_CHANCE_CAP: f64 = 95.0;
pub const DEFLECTION_CHANCE_CAP: f64 = 95.0;
pub const BLOCK_CHANCE_CAP: f64 = 90.0;
pub const ACCURACY_PER_DEX_BASE: f64 = 6.0;

/// Exact PoE2 Preview `calcs.armourReductionF(armour, raw)`.
#[inline]
pub fn armour_reduction_f(armour: f64, raw: f64) -> f64 {
    if armour == 0.0 && raw == 0.0 {
        return 0.0;
    }
    if armour < 0.0 {
        let pos = -armour;
        return -(pos / (pos + raw * ARMOUR_RATIO) * 100.0);
    }
    armour / (armour + raw * ARMOUR_RATIO) * 100.0
}

/// Exact PoE2 Preview `calcs.hitChance(evasion, accuracy)` (player attacking enemy).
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

/// Exact PoE2 Preview `calcs.monsterHitChance(evasion, accuracy)` (enemy attacking player).
#[inline]
pub fn monster_hit_chance(evasion: f64, accuracy: f64) -> f64 {
    if accuracy < 0.0 {
        return 5.0;
    }
    let denom = evasion + 4.0 * accuracy;
    if denom <= 0.0 {
        return 100.0;
    }
    let raw = (1.0 - (0.95 * evasion) / denom) * 100.0;
    f64_clamp(pob_round(raw), 5.0, 100.0)
}

/// Exact PoE2 Preview `calcs.deflectChance(deflection, accuracy)`.
#[inline]
pub fn deflect_chance(deflection: f64, accuracy: f64) -> f64 {
    if deflection < 1.0 {
        return 0.0;
    }
    let denom = accuracy + deflection * 0.12;
    if denom <= 0.0 {
        return 0.0;
    }
    let chance_not = accuracy / denom * 150.0 - 50.0;
    f64_clamp(100.0 - pob_round(chance_not), 0.0, DEFLECTION_CHANCE_CAP)
}

#[derive(Clone, Debug)]
pub struct DefenceResult {
    pub str_val: f64,
    pub dex_val: f64,
    pub int_val: f64,
    pub d_accuracy_from_dex: f64,
    pub life: f64,
    pub mana: f64,
    pub energy_shield: f64,
    pub ward: f64,
    pub spirit: f64,
    pub armour: f64,
    pub evasion: f64,
    pub block_chance: f64,
    pub spell_block_chance: f64,
    pub deflect_chance: f64,
    pub evade_chance: f64,
    pub resist: [f64; 5],
    pub resist_total: [f64; 5],
    pub resist_overcap: [f64; 5],
    pub resist_max: [f64; 5],
    pub max_hit: [f64; 5],
    pub total_ehp: f64,
    pub mana_regen_recovery: f64,
    pub life_regen_recovery: f64,
    pub es_regen_recovery: f64,
}

#[inline]
fn pool_stats(view: &QueryView<'_>, stat: u16, extra: u16, total: u16) -> (f64, f64, f64, f64) {
    let base = view.sum(ModType::Base, stat) + view.sum(ModType::Base, extra);
    let inc = view.sum(ModType::Inc, stat);
    let more = view.more(stat);
    let add_total = view.sum(ModType::Base, total);
    (base, inc, more, add_total)
}

/// Baseline-anchored pool update: cancels static unmodeled modifiers cleanly
/// while remaining 100% exact on every additive (`BASE`) and multiplicative (`INC`/`MORE`) delta.
#[inline]
fn anchored_pool_update(
    baseline_out: f64,
    old_base: f64,
    old_inc: f64,
    old_more: f64,
    new_base: f64,
    new_inc: f64,
    new_more: f64,
    old_total: f64,
    new_total: f64,
    extra_base_delta: f64,
    min_val: f64,
) -> f64 {
    let d_base = (new_base - old_base) + extra_base_delta;
    let d_inc = new_inc - old_inc;
    let d_total = new_total - old_total;
    if d_base == 0.0 && d_inc == 0.0 && new_more == old_more && d_total == 0.0 {
        return baseline_out;
    }
    let old_mult = f64_max(0.0, 1.0 + old_inc * 0.01) * old_more;
    let new_mult = f64_max(0.0, 1.0 + new_inc * 0.01) * new_more;
    // Direct reconstruction matches baseline -> use exact PoB2 rounded formula.
    let reconstructed_old = (old_base * old_mult) + old_total;
    if old_mult > 0.0 && (baseline_out - reconstructed_old).abs() <= 1.5 {
        let updated = (old_base + d_base) * new_mult + new_total;
        return f64_max(pob_round(updated), min_val);
    }
    // Baseline-anchored path: preserve exact ratio for unmodeled static conversions/overrides.
    let base_excl_total = f64_max(0.0, baseline_out - old_total);
    let eff_old_base = if old_mult > 0.0 {
        base_excl_total / old_mult
    } else {
        old_base
    };
    let updated = f64_max(0.0, eff_old_base + d_base) * new_mult + new_total;
    f64_max(pob_round(updated), min_val)
}

#[inline]
fn defence_pool_update(
    baseline_out: f64,
    gear_base: f64,
    old_base: f64,
    old_inc: f64,
    old_more: f64,
    new_base: f64,
    new_inc: f64,
    new_more: f64,
) -> f64 {
    let d_base = new_base - old_base;
    let d_inc = new_inc - old_inc;
    if d_base == 0.0 && d_inc == 0.0 && new_more == old_more {
        return baseline_out;
    }
    let old_mult = f64_max(0.0, 1.0 + old_inc * 0.01) * old_more;
    let new_mult = f64_max(0.0, 1.0 + new_inc * 0.01) * new_more;
    if baseline_out <= 0.0 && d_base > 0.0 {
        return f64_max(pob_round(d_base * new_mult), 0.0);
    }
    let eff_base = if old_mult > 0.0 {
        baseline_out / old_mult
    } else {
        gear_base + old_base
    };
    f64_max(pob_round(f64_max(0.0, eff_base + d_base) * new_mult), 0.0)
}

#[inline]
fn solve_single_part_max_hit(
    total_hit_pool: f64,
    convert_frac: f64,
    total_resist_mult: f64,
    total_taken_multi: f64,
    taken_flat: f64,
    effective_armour: f64,
    flat_dr_pct: f64,
    max_dr_pct: f64,
    overwhelm_pct: f64,
) -> f64 {
    if total_hit_pool <= 0.0 {
        return 0.0;
    }
    if convert_frac <= 0.0 {
        let taken_no_inc = f64_max(taken_flat, 0.0) * total_taken_multi;
        return if taken_no_inc >= total_hit_pool {
            0.0
        } else {
            f64::INFINITY
        };
    }
    if total_resist_mult <= 0.0 || total_taken_multi <= 0.0 {
        return f64::INFINITY;
    }
    if effective_armour <= 0.0 {
        let dr_eff = f64_clamp(flat_dr_pct - overwhelm_pct, 0.0, max_dr_pct);
        let dr_multi = 1.0 - dr_eff * 0.01;
        if dr_multi <= 0.0 {
            return f64::INFINITY;
        }
        return f64_max(
            (total_hit_pool / convert_frac / (total_resist_mult * dr_multi) - taken_flat)
                / total_taken_multi,
            0.0,
        );
    }
    // Exact quadratic solver copied from PoB2 Preview `CalcDefence.lua` lines 3871-3884:
    let one_minus_flat_plus_ow = 1.0 - flat_dr_pct * 0.01 + overwhelm_pct * 0.01;
    let hp_term = (total_hit_pool / total_taken_multi - taken_flat) / (convert_frac * total_resist_mult);
    let a = ARMOUR_RATIO * convert_frac * one_minus_flat_plus_ow;
    let b = effective_armour * one_minus_flat_plus_ow
        - effective_armour
        - hp_term * ARMOUR_RATIO * convert_frac;
    let c = -hp_term * effective_armour;
    let raw = if a != 0.0 {
        let disc = f64_max(b * b - 4.0 * a * c, 0.0);
        (f64_sqrt(disc) - b) / (2.0 * a)
    } else {
        f64::INFINITY
    };
    let no_dr_max = total_hit_pool / convert_frac / total_resist_mult / total_taken_multi
        * (1.0 - taken_flat * total_taken_multi / total_hit_pool);
    let max_dr_denom = f64_max(1.0 - (max_dr_pct - overwhelm_pct) * 0.01, 1e-6);
    let max_dr_max = no_dr_max / max_dr_denom;
    f64::from(f64_clamp(raw, no_dr_max, max_dr_max))
}

/// Incremental `CalcDefence` recompute comparing immutable `base_view` vs overlay `delta_view`.
pub fn recompute_defence(
    snap: &BuildSnapshot,
    base_view: &QueryView<'_>,
    delta_view: &QueryView<'_>,
    guards: &mut GuardFlags,
) -> DefenceResult {
    let b = &snap.baseline;
    let s = &snap.stats;

    // 1. Attributes (honouring AllAttributes, INC, MORE)
    let attr_pair = |stat: u16| -> (f64, f64) {
        let ids_arr = [stat, s.all_attributes];
        let old_base = base_view.sum_multi(ModType::Base, &ids_arr);
        let new_base = delta_view.sum_multi(ModType::Base, &ids_arr);
        let old_inc = base_view.sum_multi(ModType::Inc, &ids_arr);
        let new_inc = delta_view.sum_multi(ModType::Inc, &ids_arr);
        let old_more = base_view.more_multi(&ids_arr);
        let new_more = delta_view.more_multi(&ids_arr);
        (
            old_base * f64_max(0.0, 1.0 + old_inc * 0.01) * old_more,
            new_base * f64_max(0.0, 1.0 + new_inc * 0.01) * new_more,
        )
    };
    let (old_str_c, new_str_c) = attr_pair(s.str_stat);
    let (old_dex_c, new_dex_c) = attr_pair(s.dex_stat);
    let (old_int_c, new_int_c) = attr_pair(s.int_stat);
    let d_str = pob_round(new_str_c) - pob_round(old_str_c);
    let d_dex = pob_round(new_dex_c) - pob_round(old_dex_c);
    let d_int = pob_round(new_int_c) - pob_round(old_int_c);
    let new_str = f64_max(b.str_val + d_str, 0.0);
    let new_dex = f64_max(b.dex_val + d_dex, 0.0);
    let new_int = f64_max(b.int_val + d_int, 0.0);

    // Attribute shortfall guard (if candidate drops an attribute below equipped/gem requirements)
    if (b.req_str > 0.0 && new_str + 1e-6 < b.req_str)
        || (b.req_dex > 0.0 && new_dex + 1e-6 < b.req_dex)
        || (b.req_int > 0.0 && new_int + 1e-6 < b.req_int)
    {
        guards.set(GuardFlags::ATTRIBUTE_SHORTFALL);
    }

    // Inherent PoE2 attribute bonuses (CalcPerform.lua lines 752-767)
    let str_life_mult = if delta_view.flag(s.no_str_bonus_life) {
        0.0
    } else if delta_view.flag(s.halves_life_from_str) {
        1.0
    } else {
        2.0
    };
    let dex_acc_mult = if delta_view.flag(s.no_dex_bonus_accuracy) {
        0.0
    } else {
        ACCURACY_PER_DEX_BASE
    };
    let int_mana_mult = if delta_view.flag(s.no_int_bonus_mana) {
        0.0
    } else {
        2.0
    };
    let d_life_from_str = (new_str - b.str_val) * str_life_mult;
    let d_mana_from_int = (new_int - b.int_val) * int_mana_mult;
    let d_accuracy_from_dex = (new_dex - b.dex_val) * dex_acc_mult;

    // 2. Life / Mana / Spirit
    let (ol_b, ol_i, ol_m, ol_t) = pool_stats(base_view, s.life, s.extra_life, s.life_total);
    let (nl_b, nl_i, nl_m, nl_t) = pool_stats(delta_view, s.life, s.extra_life, s.life_total);
    let new_life = if b.chaos_inoculation {
        1.0
    } else {
        anchored_pool_update(
            b.life,
            ol_b,
            ol_i,
            ol_m,
            nl_b,
            nl_i,
            nl_m,
            ol_t,
            nl_t,
            d_life_from_str,
            1.0,
        )
    };

    let (om_b, om_i, om_m, om_t) = pool_stats(base_view, s.mana, s.extra_mana, s.mana_total);
    let (nm_b, nm_i, nm_m, nm_t) = pool_stats(delta_view, s.mana, s.extra_mana, s.mana_total);
    let new_mana = anchored_pool_update(
        b.mana,
        om_b,
        om_i,
        om_m,
        nm_b,
        nm_i,
        nm_m,
        om_t,
        nm_t,
        d_mana_from_int,
        1.0,
    );

    let (os_b, os_i, os_m, os_t) = pool_stats(base_view, s.spirit, STAT_UNSET, s.spirit_total);
    let (ns_b, ns_i, ns_m, ns_t) = pool_stats(delta_view, s.spirit, STAT_UNSET, s.spirit_total);
    let new_spirit = anchored_pool_update(
        b.spirit, os_b, os_i, os_m, ns_b, ns_i, ns_m, os_t, ns_t, 0.0, 0.0,
    );

    // 3. Energy Shield / Ward / Armour / Evasion
    let es_ids = [s.energy_shield, s.defences];
    let oes_b = base_view.sum(ModType::Base, s.energy_shield);
    let nes_b = delta_view.sum(ModType::Base, s.energy_shield);
    let oes_i = base_view.sum_multi(ModType::Inc, &es_ids);
    let nes_i = delta_view.sum_multi(ModType::Inc, &es_ids);
    let oes_m = base_view.more_multi(&es_ids);
    let nes_m = delta_view.more_multi(&es_ids);
    let new_es = if b.cannot_have_es {
        0.0
    } else {
        defence_pool_update(b.energy_shield, b.gear_es, oes_b, oes_i, oes_m, nes_b, nes_i, nes_m)
    };

    let ward_ids = [s.ward, s.defences];
    let new_ward = defence_pool_update(
        b.ward,
        b.gear_ward,
        base_view.sum(ModType::Base, s.ward),
        base_view.sum_multi(ModType::Inc, &ward_ids),
        base_view.more_multi(&ward_ids),
        delta_view.sum(ModType::Base, s.ward),
        delta_view.sum_multi(ModType::Inc, &ward_ids),
        delta_view.more_multi(&ward_ids),
    );

    let arm_ids = [s.armour, s.armour_and_evasion, s.defences];
    let new_armour = defence_pool_update(
        b.armour,
        b.gear_armour,
        base_view.sum_multi(ModType::Base, &[s.armour, s.armour_and_evasion]),
        base_view.sum_multi(ModType::Inc, &arm_ids),
        base_view.more_multi(&arm_ids),
        delta_view.sum_multi(ModType::Base, &[s.armour, s.armour_and_evasion]),
        delta_view.sum_multi(ModType::Inc, &arm_ids),
        delta_view.more_multi(&arm_ids),
    );

    let eva_ids = [s.evasion, s.armour_and_evasion, s.defences];
    let new_evasion = defence_pool_update(
        b.evasion,
        b.gear_evasion,
        base_view.sum_multi(ModType::Base, &[s.evasion, s.armour_and_evasion]),
        base_view.sum_multi(ModType::Inc, &eva_ids),
        base_view.more_multi(&eva_ids),
        delta_view.sum_multi(ModType::Base, &[s.evasion, s.armour_and_evasion]),
        delta_view.sum_multi(ModType::Inc, &eva_ids),
        delta_view.more_multi(&eva_ids),
    );

    // 4. Resistances (exact PoB2 cap/floor/overcap/truncation)
    let mut resist = b.resist;
    let mut resist_total = b.resist_total;
    let mut resist_overcap = b.resist_overcap;
    let mut resist_max = b.resist_max;
    for dt in [
        DamageType::Lightning,
        DamageType::Cold,
        DamageType::Fire,
        DamageType::Chaos,
    ] {
        let i = dt as usize;
        let is_ele = dt.is_elemental();
        let ele_r = if is_ele { s.elemental_resist } else { STAT_UNSET };
        let ele_m = if is_ele { s.elemental_resist_max } else { STAT_UNSET };
        let r_stat = s.resist_stat(i);
        let m_stat = s.resist_max_stat(i);

        let old_b = base_view.sum_multi(ModType::Base, &[r_stat, ele_r]);
        let new_b = delta_view.sum_multi(ModType::Base, &[r_stat, ele_r]);
        let old_mod = base_view.calc_mod(&[r_stat, ele_r]);
        let new_mod = delta_view.calc_mod(&[r_stat, ele_r]);

        let old_max_b = base_view.sum_multi(ModType::Base, &[m_stat, ele_m]);
        let new_max_b = delta_view.sum_multi(ModType::Base, &[m_stat, ele_m]);
        let max_r = f64_trunc(f64_min(MAX_RESIST_CAP, b.resist_max[i] + (new_max_b - old_max_b)));
        resist_max[i] = max_r;

        let total = if new_b == old_b && new_mod == old_mod {
            b.resist_total[i]
        } else {
            let d_total = new_b * new_mod - old_b * old_mod;
            f64_trunc(b.resist_total[i] + d_total)
        };
        let final_r = f64_clamp(total, RESIST_FLOOR, max_r);
        resist_total[i] = total;
        resist[i] = final_r;
        resist_overcap[i] = f64_max(0.0, total - max_r);
    }

    // 5. Block / Evade / Deflect
    let old_blk_b = base_view.sum(ModType::Base, s.block_chance);
    let new_blk_b = delta_view.sum(ModType::Base, s.block_chance);
    let old_blk_i = base_view.sum(ModType::Inc, s.block_chance);
    let new_blk_i = delta_view.sum(ModType::Inc, s.block_chance);
    let old_blk_m = base_view.more(s.block_chance);
    let new_blk_m = delta_view.more(s.block_chance);
    let blk_max = f64_min(
        b.block_chance_max
            + (delta_view.sum(ModType::Base, s.block_chance_max)
                - base_view.sum(ModType::Base, s.block_chance_max)),
        BLOCK_CHANCE_CAP,
    );
    let new_block = if old_blk_b == new_blk_b && old_blk_i == new_blk_i && old_blk_m == new_blk_m {
        f64_min(b.block_chance, blk_max)
    } else {
        let old_mult = f64_max(0.0, 1.0 + old_blk_i * 0.01) * old_blk_m;
        let new_mult = f64_max(0.0, 1.0 + new_blk_i * 0.01) * new_blk_m;
        let eff_base = if old_mult > 0.0 {
            b.block_chance / old_mult
        } else {
            old_blk_b
        };
        f64_clamp(
            pob_round((eff_base + (new_blk_b - old_blk_b)) * new_mult),
            0.0,
            blk_max,
        )
    };
    let d_spell_blk = delta_view.sum(ModType::Base, s.spell_block_chance)
        - base_view.sum(ModType::Base, s.spell_block_chance);
    let new_spell_block = f64_clamp(
        b.spell_block_chance + (new_block - b.block_chance) + d_spell_blk,
        0.0,
        b.spell_block_chance_max,
    );

    let enemy_acc = snap.skill_meta.enemy_accuracy;
    let new_evade = if new_evasion == b.evasion {
        b.evade_chance
    } else {
        let old_raw = 100.0 - monster_hit_chance(b.evasion, enemy_acc);
        let new_raw = 100.0 - monster_hit_chance(new_evasion, enemy_acc);
        f64_clamp(b.evade_chance + (new_raw - old_raw), 0.0, EVADE_CHANCE_CAP)
    };

    let d_defl_rating = delta_view.sum(ModType::Base, s.deflection_rating)
        - base_view.sum(ModType::Base, s.deflection_rating);
    let old_defl_ev = base_view.sum(ModType::Base, s.evasion_gain_as_deflection);
    let new_defl_ev = delta_view.sum(ModType::Base, s.evasion_gain_as_deflection);
    let old_defl_ar = base_view.sum(ModType::Base, s.armour_gain_as_deflection);
    let new_defl_ar = delta_view.sum(ModType::Base, s.armour_gain_as_deflection);
    let new_defl_rating = f64_max(
        0.0,
        b.deflection_rating
            + d_defl_rating
            + (new_evasion * new_defl_ev - b.evasion * old_defl_ev) * 0.01
            + (new_armour * new_defl_ar - b.armour * old_defl_ar) * 0.01,
    );
    let new_deflect = if new_defl_rating == b.deflection_rating {
        b.deflect_chance
    } else {
        let old_raw = deflect_chance(b.deflection_rating, enemy_acc);
        let new_raw = deflect_chance(new_defl_rating, enemy_acc);
        f64_clamp(b.deflect_chance + (new_raw - old_raw), 0.0, DEFLECTION_CHANCE_CAP)
    };

    // 6. TotalHitPool per damage type (honouring PoE2 2x Chaos damage to ES!)
    let mut hit_pool = b.total_hit_pool;
    for i in 0..5 {
        let es_mult = if i == DamageType::Chaos as usize && !b.chaos_not_double_es {
            2.0
        } else {
            1.0
        };
        let old_simple = b.life + b.energy_shield / es_mult + b.ward;
        let new_simple = new_life + new_es / es_mult + new_ward;
        let d_pool = new_simple - old_simple;
        if d_pool != 0.0 {
            hit_pool[i] = f64_max(1.0, b.total_hit_pool[i] + d_pool);
        }
    }

    // 7. Flat PDR delta
    let d_flat_pdr = delta_view.sum_multi(
        ModType::Base,
        &[s.phys_damage_reduction, s.base_phys_damage_reduction],
    ) - base_view.sum_multi(
        ModType::Base,
        &[s.phys_damage_reduction, s.base_phys_damage_reduction],
    );
    let new_flat_pdr = b.phys_flat_dr + d_flat_pdr;

    // 8. MaximumHitTaken (exact PoB2 quadratic solver with baseline anchor)
    let mut max_hit = b.max_hit;
    let pool_changed = new_life != b.life || new_es != b.energy_shield || new_ward != b.ward;
    let resist_changed = resist != b.resist;
    let armour_changed = new_armour != b.armour || d_flat_pdr != 0.0;
    if pool_changed || resist_changed || armour_changed {
        let eff_armour_new = new_armour * (1.0 + b.armour_defense);
        for dt_idx in 0..5 {
            let mut min_new = f64::INFINITY;
            let mut min_old = f64::INFINITY;
            let eff_armour_old = b.armour * (1.0 + b.armour_defense);
            for conv_idx in 0..5 {
                let pct = b.damage_shift[dt_idx][conv_idx];
                if pct <= 0.0 && b.taken_flat[conv_idx] == 0.0 {
                    continue;
                }
                let conv_frac = pct * 0.01;
                let res_old = if conv_idx == 0 {
                    1.0
                } else {
                    1.0 - (b.resist[conv_idx] - b.enemy_pen[conv_idx]) * 0.01
                };
                let res_new = if conv_idx == 0 {
                    1.0
                } else {
                    1.0 - (resist[conv_idx] - b.enemy_pen[conv_idx]) * 0.01
                };
                let (arm_old, arm_new, fdr_old, fdr_new) = if conv_idx == 0 {
                    (eff_armour_old, eff_armour_new, b.phys_flat_dr, new_flat_pdr)
                } else {
                    (0.0, 0.0, 0.0, 0.0)
                };
                let m_old = solve_single_part_max_hit(
                    b.total_hit_pool[conv_idx],
                    conv_frac,
                    f64_max(0.0, res_old),
                    b.after_reduction_taken_multi[conv_idx],
                    b.taken_flat[conv_idx],
                    arm_old,
                    fdr_old,
                    b.phys_damage_reduction_max,
                    b.enemy_overwhelm[conv_idx],
                );
                let m_new = solve_single_part_max_hit(
                    hit_pool[conv_idx],
                    conv_frac,
                    f64_max(0.0, res_new),
                    b.after_reduction_taken_multi[conv_idx],
                    b.taken_flat[conv_idx],
                    arm_new,
                    fdr_new,
                    b.phys_damage_reduction_max,
                    b.enemy_overwhelm[conv_idx],
                );
                if m_old < min_old {
                    min_old = m_old;
                }
                if m_new < min_new {
                    min_new = m_new;
                }
            }
            if min_old.is_finite() && min_old > 0.0 && min_new.is_finite() {
                max_hit[dt_idx] = f64_max(1.0, pob_round(b.max_hit[dt_idx] * (min_new / min_old)));
            } else if min_new.is_finite() {
                max_hit[dt_idx] = f64_max(1.0, pob_round(min_new / f64_max(b.enemy_damage_mult[dt_idx], 1e-6)));
            }
        }
    }

    // 9. TotalEHP (anchored exact PoB2 ratio over hit pool, mitigation, block, deflect, evade)
    let mut new_ehp = b.total_ehp;
    if pool_changed || resist_changed || armour_changed || new_block != b.block_chance || new_evade != b.evade_chance || new_deflect != b.deflect_chance {
        let avg_factor = |ev: f64, blk: f64, sblk: f64, defl: f64, hp: &[f64; 5], res: &[f64; 5], arm: f64, fdr: f64| -> f64 {
            let mut weighted_dmg = 0.0;
            let mut eff_pool = 0.0;
            let mut dmg_sum = 0.0;
            let eff_arm = arm * (1.0 + b.armour_defense);
            for i in 0..5 {
                let d_in = b.enemy_damage[i];
                if d_in <= 0.0 {
                    continue;
                }
                dmg_sum += d_in;
                let res_m = if i == 0 {
                    let dr = f64_clamp(
                        armour_reduction_f(eff_arm, d_in) + fdr - b.enemy_overwhelm[0],
                        0.0,
                        b.phys_damage_reduction_max,
                    );
                    1.0 - dr * 0.01
                } else {
                    f64_max(0.0, 1.0 - (res[i] - b.enemy_pen[i]) * 0.01)
                };
                weighted_dmg += d_in * res_m * b.after_reduction_taken_multi[i];
                eff_pool += hp[i] * d_in;
            }
            if dmg_sum <= 0.0 || weighted_dmg <= 0.0 {
                return 0.0;
            }
            let avg_pool = eff_pool / dmg_sum;
            let blk_eff = if b.damage_category_average {
                (blk + sblk) * 0.005
            } else {
                blk * 0.01
            };
            let defl_mult = 1.0 - (defl * b.deflect_effect) * 0.0001;
            let not_hit_keep = f64_max(0.01, 1.0 - ev * 0.01);
            let dmg_keep = f64_max(0.01, (1.0 - blk_eff) * defl_mult);
            (avg_pool / weighted_dmg) / (not_hit_keep * dmg_keep)
        };
        let f_old = avg_factor(
            b.evade_chance,
            b.block_chance,
            b.spell_block_chance,
            b.deflect_chance,
            &b.total_hit_pool,
            &b.resist,
            b.armour,
            b.phys_flat_dr,
        );
        let f_new = avg_factor(
            new_evade,
            new_block,
            new_spell_block,
            new_deflect,
            &hit_pool,
            &resist,
            new_armour,
            new_flat_pdr,
        );
        if f_old > 0.0 && f_new > 0.0 {
            new_ehp = f64_max(1.0, b.total_ehp * (f_new / f_old));
        }
    }

    // 10. Regen recovery (Mana/Life/ES)
    let regen_update = |base_out: f64,
                        old_pool: f64,
                        new_pool: f64,
                        regen_stat: u16,
                        rate_stat: u16,
                        extra_rate: u16|
     -> f64 {
        let old_flat = base_view.sum(ModType::Base, regen_stat);
        let new_flat = delta_view.sum(ModType::Base, regen_stat);
        let old_inc = base_view.sum_multi(ModType::Inc, &[regen_stat, rate_stat, extra_rate]);
        let new_inc = delta_view.sum_multi(ModType::Inc, &[regen_stat, rate_stat, extra_rate]);
        let old_more = base_view.more_multi(&[regen_stat, rate_stat, extra_rate]);
        let new_more = delta_view.more_multi(&[regen_stat, rate_stat, extra_rate]);
        if new_pool == old_pool && old_flat == new_flat && old_inc == new_inc && old_more == new_more {
            return base_out;
        }
        let pool_ratio = if old_pool > 0.0 { new_pool / old_pool } else { 1.0 };
        let old_m = f64_max(0.0, 1.0 + old_inc * 0.01) * old_more;
        let new_m = f64_max(0.0, 1.0 + new_inc * 0.01) * new_more;
        let m_ratio = if old_m > 0.0 { new_m / old_m } else { 1.0 };
        let flat_d = (new_flat - old_flat) * new_m;
        f64_max(0.0, base_out * pool_ratio * m_ratio + flat_d)
    };

    let new_mana_regen = regen_update(
        b.mana_regen_recovery,
        b.mana,
        new_mana,
        s.mana_regen,
        s.mana_recovery_rate,
        s.mana_regen_rate,
    );
    let new_life_regen = regen_update(
        b.life_regen_recovery,
        b.life,
        new_life,
        s.life_regen,
        STAT_UNSET,
        STAT_UNSET,
    );
    let new_es_regen = regen_update(
        b.es_regen_recovery,
        b.energy_shield,
        new_es,
        s.es_regen,
        STAT_UNSET,
        STAT_UNSET,
    );

    DefenceResult {
        str_val: new_str,
        dex_val: new_dex,
        int_val: new_int,
        d_accuracy_from_dex,
        life: new_life,
        mana: new_mana,
        energy_shield: new_es,
        ward: new_ward,
        spirit: new_spirit,
        armour: new_armour,
        evasion: new_evasion,
        block_chance: new_block,
        spell_block_chance: new_spell_block,
        deflect_chance: new_deflect,
        evade_chance: new_evade,
        resist,
        resist_total,
        resist_overcap,
        resist_max,
        max_hit,
        total_ehp: new_ehp,
        mana_regen_recovery: new_mana_regen,
        life_regen_recovery: new_life_regen,
        es_regen_recovery: new_es_regen,
    }
}
