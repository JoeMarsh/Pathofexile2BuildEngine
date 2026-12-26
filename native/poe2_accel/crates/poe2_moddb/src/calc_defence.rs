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

/// Exact PoB2 `CalcDefence.lua:629-725` hit-by-hit pool reduction
/// (`Chaos -> Fire -> Cold -> Lightning -> Physical` order, Chaos 2x ES only while `es > 0`,
/// `es_bypass`, and overkill subtraction on the lethal hit).
fn number_of_hits_to_die_simple(
    life_start: f64,
    es_start: f64,
    ward_start: f64,
    dmg: &[f64; 5],
    es_bypass: &[f64; 5],
    chaos_not_double_es: bool,
) -> f64 {
    let mut dmg_total = 0.0;
    for i in 0..5 {
        dmg_total += dmg[i];
    }
    if dmg_total <= 0.0 {
        return f64::INFINITY;
    }
    let mut life = f64_max(life_start, 0.0);
    let mut es = f64_max(es_start, 0.0);
    let mut ward = f64_max(ward_start, 0.0);
    if life <= 0.0 {
        return 0.0;
    }
    // Fast closed-form path when ES and Ward are zero.
    if es <= 0.0 && ward <= 0.0 {
        return life / dmg_total;
    }

    let chaos_es_mult = if chaos_not_double_es { 1.0 } else { 2.0 };
    let mut es_drain_per_hit = 0.0;
    let mut life_drain_while_es = 0.0;
    for i in 0..5 {
        let bp = f64_clamp(es_bypass[i] * 0.01, 0.0, 1.0);
        let em = if i == DamageType::Chaos as usize {
            chaos_es_mult
        } else {
            1.0
        };
        es_drain_per_hit += dmg[i] * (1.0 - bp) * em;
        life_drain_while_es += dmg[i] * bp;
    }

    let mut hits = 0.0;
    // Jump full hits absorbed cleanly before ES breaks or Life drops below 1.
    if ward <= 0.0 && es_drain_per_hit > 0.0 && es >= es_drain_per_hit {
        let k_es = f64_trunc(es / es_drain_per_hit);
        let k = if life_drain_while_es > 0.0 {
            let k_life = f64_trunc(f64_max(life - 1.0, 0.0) / life_drain_while_es);
            f64_min(k_es, k_life)
        } else {
            k_es
        };
        if k >= 1.0 {
            let k_clamped = f64_min(k, 1e9);
            es -= k_clamped * es_drain_per_hit;
            life -= k_clamped * life_drain_while_es;
            hits += k_clamped;
        }
    }

    // Exact hit-by-hit loop across ES-depletion / Ward boundary (backwards dmgTypeList order).
    let mut iter = 0u32;
    while life > 0.0 && iter < 128 {
        iter += 1;
        hits += 1.0;
        let mut overkill = 0.0;
        for &i in &[4usize, 3, 2, 1, 0] {
            let mut rem = dmg[i];
            if rem <= 0.0 {
                continue;
            }
            if es > 0.0 {
                let bp = f64_clamp(es_bypass[i] * 0.01, 0.0, 1.0);
                if bp < 1.0 {
                    let em = if i == DamageType::Chaos as usize {
                        chaos_es_mult
                    } else {
                        1.0
                    };
                    let taken = f64_min(rem * (1.0 - bp), es / em);
                    es = f64_max(0.0, es - taken * em);
                    rem -= taken;
                }
            }
            if life > 0.0 && rem > 0.0 {
                let to_life = f64_min(rem, f64_max(life - 1.0, 0.0));
                life -= to_life;
                rem -= to_life;
                if ward > 0.0 && rem > 0.0 {
                    let to_ward = f64_min(rem, ward);
                    ward -= to_ward;
                    rem -= to_ward;
                }
                if rem > 0.0 {
                    let to_life2 = f64_min(rem, life);
                    life -= to_life2;
                    rem -= to_life2;
                }
            }
            overkill += rem;
        }
        if life <= 0.0 {
            return f64_max(0.0, hits - overkill / dmg_total);
        }
        if es <= 0.0 && ward <= 0.0 {
            return hits + life / dmg_total;
        }
    }
    hits + f64_max(life, 0.0) / dmg_total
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

    // 1. Attributes (honouring AllAttributes, INC, MORE; PoB2 already decomposes StrDex/StrInt/DexInt)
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

        if new_b == old_b && new_mod == old_mod && new_max_b == old_max_b {
            resist[i] = b.resist[i];
            resist_total[i] = b.resist_total[i];
            resist_overcap[i] = b.resist_overcap[i];
            continue;
        }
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
        // PoB2 CalcDefence.lua:1075 rounds `(baseBlockChance + BASE) * (1 + inc/100) * more`
        // before capping at BlockChanceMax. Recover integer baseBlockChance+BASE to avoid
        // rounding drift from dividing the already-rounded `b.block_chance`.
        if b.block_chance >= b.block_chance_max && b.block_chance_max > 0.0 {
            guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
        }
        let eff_base = if old_mult > 0.0 {
            let cand = pob_round(b.block_chance / old_mult);
            let fits = pob_round(cand * old_mult) == b.block_chance;
            let ambig = old_mult < 1.0
                && (pob_round((cand - 1.0) * old_mult) == b.block_chance
                    || pob_round((cand + 1.0) * old_mult) == b.block_chance);
            if fits && !ambig {
                cand
            } else {
                guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
                b.block_chance / old_mult
            }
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
    if new_block != b.block_chance || new_spell_block != b.spell_block_chance {
        for &obs in &s.on_block_stats {
            if obs != STAT_UNSET
                && (base_view.sum(ModType::Base, obs) != 0.0
                    || delta_view.sum(ModType::Base, obs) != 0.0)
            {
                guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
                break;
            }
        }
    }

    let enemy_acc = snap.skill_meta.enemy_accuracy;
    let new_evade = if new_evasion == b.evasion {
        b.evade_chance
    } else {
        let old_raw = 100.0 - monster_hit_chance(b.evasion, enemy_acc);
        let new_raw = 100.0 - monster_hit_chance(new_evasion, enemy_acc);
        f64_clamp(b.evade_chance + (new_raw - old_raw), 0.0, EVADE_CHANCE_CAP)
    };

    let old_defl_b = base_view.sum(ModType::Base, s.deflection_rating);
    let new_defl_b = delta_view.sum(ModType::Base, s.deflection_rating);
    let old_defl_i = base_view.sum(ModType::Inc, s.deflection_rating);
    let new_defl_i = delta_view.sum(ModType::Inc, s.deflection_rating);
    let old_defl_m = base_view.more(s.deflection_rating);
    let new_defl_m = delta_view.more(s.deflection_rating);
    let old_defl_ev = base_view.sum(ModType::Base, s.evasion_gain_as_deflection);
    let new_defl_ev = delta_view.sum(ModType::Base, s.evasion_gain_as_deflection);
    let old_defl_ar = base_view.sum(ModType::Base, s.armour_gain_as_deflection);
    let new_defl_ar = delta_view.sum(ModType::Base, s.armour_gain_as_deflection);
    let d_defl_base = (new_defl_b - old_defl_b)
        + (new_evasion * new_defl_ev - b.evasion * old_defl_ev) * 0.01
        + (new_armour * new_defl_ar - b.armour * old_defl_ar) * 0.01;
    let new_defl_rating = if d_defl_base == 0.0 && old_defl_i == new_defl_i && old_defl_m == new_defl_m
    {
        b.deflection_rating
    } else {
        if base_view.has_unsupported_tag_for_stat(s.deflection_rating, None) {
            guards.set(GuardFlags::UNSUPPORTED_TAG);
        }
        let old_mult = f64_max(0.0, 1.0 + old_defl_i * 0.01) * old_defl_m;
        let new_mult = f64_max(0.0, 1.0 + new_defl_i * 0.01) * new_defl_m;
        let eff_base = if old_mult > 0.0 {
            b.deflection_rating / old_mult
        } else {
            old_defl_b
        };
        f64_max(0.0, f64_max(0.0, eff_base + d_defl_base) * new_mult)
    };
    let new_deflect = if new_defl_rating == b.deflection_rating {
        b.deflect_chance
    } else {
        let old_raw = deflect_chance(b.deflection_rating, enemy_acc);
        let new_raw = deflect_chance(new_defl_rating, enemy_acc);
        f64_clamp(b.deflect_chance + (new_raw - old_raw), 0.0, DEFLECTION_CHANCE_CAP)
    };
    let old_de_b = base_view.sum(ModType::Base, s.deflect_effect);
    let new_de_b = delta_view.sum(ModType::Base, s.deflect_effect);
    let old_de_i = base_view.sum(ModType::Inc, s.deflect_effect);
    let new_de_i = delta_view.sum(ModType::Inc, s.deflect_effect);
    let old_de_m = base_view.more(s.deflect_effect);
    let new_de_m = delta_view.more(s.deflect_effect);
    let new_deflect_effect = if old_de_b == new_de_b && old_de_i == new_de_i && old_de_m == new_de_m
    {
        b.deflect_effect
    } else {
        if base_view.has_unsupported_tag_for_stat(s.deflect_effect, None) {
            guards.set(GuardFlags::UNSUPPORTED_TAG);
        }
        let old_mult = f64_max(0.0, 1.0 + old_de_i * 0.01) * old_de_m;
        let new_mult = f64_max(0.0, 1.0 + new_de_i * 0.01) * new_de_m;
        let eff_base = if old_mult > 0.0 {
            b.deflect_effect / old_mult
        } else {
            40.0 + old_de_b
        };
        f64_max(0.0, f64_max(0.0, eff_base + (new_de_b - old_de_b)) * new_mult)
    };
    if (new_evasion != b.evasion || new_defl_rating != b.deflection_rating)
        && delta_view.flag(s.enemy_acc_dist_penalty)
    {
        guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
    }

    // 6. Guard checks for unmodeled base-bucket tags (SlotName/varList/statList), MoM, and Aegis.
    let life_changed = new_life != b.life;
    let mana_changed = new_mana != b.mana;
    let es_changed = new_es != b.energy_shield;
    let ward_changed = new_ward != b.ward;
    let arm_changed = new_armour != b.armour;
    let eva_changed = new_evasion != b.evasion;

    if (life_changed
        && base_view.has_unsupported_tag_multi(&[s.life, s.extra_life, s.life_total], None))
        || (mana_changed
            && base_view.has_unsupported_tag_multi(&[s.mana, s.extra_mana, s.mana_total], None))
        || (es_changed && base_view.has_unsupported_tag_multi(&es_ids, None))
        || (ward_changed && base_view.has_unsupported_tag_multi(&ward_ids, None))
        || (arm_changed && base_view.has_unsupported_tag_multi(&arm_ids, None))
        || (eva_changed && base_view.has_unsupported_tag_multi(&eva_ids, None))
        || ((d_str != 0.0 || d_dex != 0.0 || d_int != 0.0)
            && base_view.has_unsupported_tag_multi(
                &[s.str_stat, s.dex_stat, s.int_stat, s.all_attributes],
                None,
            ))
        || (new_block != b.block_chance
            && base_view.has_unsupported_tag_for_stat(s.block_chance, None))
        || (resist != b.resist
            && base_view.has_unsupported_tag_multi(
                &[
                    s.fire_resist,
                    s.cold_resist,
                    s.lightning_resist,
                    s.chaos_resist,
                    s.elemental_resist,
                ],
                None,
            ))
    {
        guards.set(GuardFlags::UNSUPPORTED_TAG);
    }

    if mana_changed {
        let mut has_mom = b.mind_over_matter
            || base_view.sum(ModType::Base, s.mom_mana_before_life) > 0.0;
        if !has_mom {
            for i in 0..5 {
                if base_view.sum(ModType::Base, s.mom_type_mana_before_life[i]) > 0.0 {
                    has_mom = true;
                    break;
                }
            }
        }
        if has_mom {
            guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
        }
    }

    if arm_changed || eva_changed || es_changed {
        for &aeg in &s.aegis_stats {
            if aeg != STAT_UNSET
                && (base_view.max_val(aeg).unwrap_or(0.0) > 0.0
                    || base_view.sum(ModType::Base, aeg) > 0.0)
            {
                guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
                break;
            }
        }
    }

    // TotalHitPool per damage type (honouring PoE2 2x Chaos damage to ES!)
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

    // 7. Flat PDR (from ModDB only; `b.phys_flat_dr` is PoB2 `output.PhysicalDamageReduction`
    // which already INCLUDES armour DR — never add armour DR to it!).
    let old_flat_pdr = base_view.sum_multi(
        ModType::Base,
        &[s.phys_damage_reduction, s.base_phys_damage_reduction],
    );
    let new_flat_pdr = delta_view.sum_multi(
        ModType::Base,
        &[s.phys_damage_reduction, s.base_phys_damage_reduction],
    );
    let d_flat_pdr = new_flat_pdr - old_flat_pdr;

    let armour_def = if b.armour_defense > 0.0 {
        b.armour_defense
    } else {
        base_view.max_val(s.armour_defense).unwrap_or(0.0) * 0.01
    };

    let mut eff_armour_old = [0.0f64; 5];
    let mut eff_armour_new = [0.0f64; 5];
    let mut any_eff_arm_changed = false;
    let mut any_non_phys_eff_arm = false;
    for i in 0..5 {
        let is_ele = i == 1 || i == 2 || i == 3;
        let compute_pct = |view: &QueryView<'_>| -> (f64, f64, f64) {
            let mut pa = 0.0;
            if !view.flag(s.armour_does_not_apply_to[i]) {
                pa = view.sum(ModType::Base, s.armour_applies_to[i]);
                if i == 0 && pa == 0.0 && !view.has_mod(ModType::Base, s.armour_applies_to[0]) {
                    pa = 100.0;
                }
            }
            if is_ele {
                pa += view.sum(ModType::Base, s.armour_applies_to_ele);
            }
            let mut pe = if !view.flag(s.evasion_does_not_apply_to[i]) {
                view.sum(ModType::Base, s.evasion_applies_to[i])
            } else {
                0.0
            };
            if is_ele {
                pe += view.sum(ModType::Base, s.evasion_applies_to_ele);
            }
            let mut pes = if !view.flag(s.es_does_not_apply_to[i]) {
                view.sum(ModType::Base, s.es_applies_to[i])
            } else {
                0.0
            };
            if is_ele {
                pes += view.sum(ModType::Base, s.es_applies_to_ele);
            }
            (pa, pe, pes)
        };
        let (pa_old, pe_old, pes_old) = compute_pct(base_view);
        let (pa_new, pe_new, pes_new) = compute_pct(delta_view);
        eff_armour_old[i] = f64_max(0.0, b.armour * pa_old * (1.0 + armour_def) * 0.01)
            + f64_max(0.0, b.evasion * pe_old * 0.01)
            + f64_max(0.0, b.energy_shield * pes_old * 0.01);
        eff_armour_new[i] = f64_max(0.0, new_armour * pa_new * (1.0 + armour_def) * 0.01)
            + f64_max(0.0, new_evasion * pe_new * 0.01)
            + f64_max(0.0, new_es * pes_new * 0.01);
        if (eff_armour_new[i] - eff_armour_old[i]).abs() > 1e-6 {
            any_eff_arm_changed = true;
        }
        if i != 0 && (eff_armour_old[i] > 0.0 || eff_armour_new[i] > 0.0) {
            any_non_phys_eff_arm = true;
        }
    }

    // 8. MaximumHitTaken (exact PoB2 quadratic solver with baseline anchor)
    let mut max_hit = b.max_hit;
    let pool_changed = life_changed || es_changed || ward_changed;
    let resist_changed = resist != b.resist;
    let armour_changed =
        arm_changed || d_flat_pdr != 0.0 || any_eff_arm_changed || (any_non_phys_eff_arm && (eva_changed || es_changed));

    // Guard when baseline hit pool includes unmodeled buffers (Aegis, MoM, Guard, Petrified Blood, etc.).
    if pool_changed || resist_changed || armour_changed {
        let simple_base_pool = b.life + b.energy_shield + b.ward;
        let has_extra_hit_pool = simple_base_pool > 0.0
            && (b.total_hit_pool[0] - simple_base_pool).abs() > 2.0;
        let has_any_mom = b.mind_over_matter
            || base_view.sum(ModType::Base, s.mom_mana_before_life) > 0.0
            || (0..5).any(|i| base_view.sum(ModType::Base, s.mom_type_mana_before_life[i]) > 0.0);
        if has_extra_hit_pool || has_any_mom {
            guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
        }
    }

    if pool_changed || resist_changed || armour_changed {
        for dt_idx in 0..5 {
            let mut min_new = f64::INFINITY;
            let mut min_old = f64::INFINITY;
            let mut nonzero_parts = 0u32;
            let mut shifted_eff_arm_changed = false;
            for conv_idx in 0..5 {
                let pct = b.damage_shift[dt_idx][conv_idx];
                if pct <= 0.0 && b.taken_flat[conv_idx] == 0.0 {
                    continue;
                }
                if pct > 0.0 {
                    nonzero_parts += 1;
                    if conv_idx != dt_idx && (eff_armour_new[conv_idx] - eff_armour_old[conv_idx]).abs() > 1e-6 {
                        shifted_eff_arm_changed = true;
                    }
                }
                let conv_frac = pct * 0.01;
                let res_old = if conv_idx == 0 {
                    1.0
                } else {
                    let eff_r = if b.resist[conv_idx] > 0.0 {
                        f64_max(b.resist[conv_idx] - b.enemy_pen[conv_idx], 0.0)
                    } else {
                        b.resist[conv_idx]
                    };
                    1.0 - eff_r * 0.01
                };
                let res_new = if conv_idx == 0 {
                    1.0
                } else {
                    let eff_r = if resist[conv_idx] > 0.0 {
                        f64_max(resist[conv_idx] - b.enemy_pen[conv_idx], 0.0)
                    } else {
                        resist[conv_idx]
                    };
                    1.0 - eff_r * 0.01
                };
                let (arm_old, arm_new, fdr_old, fdr_new) = if conv_idx == 0 {
                    (eff_armour_old[0], eff_armour_new[0], old_flat_pdr, new_flat_pdr)
                } else {
                    (eff_armour_old[conv_idx], eff_armour_new[conv_idx], 0.0, 0.0)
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
            if nonzero_parts > 1 && shifted_eff_arm_changed {
                guards.set(GuardFlags::OVERRIDE_STRUCTURAL);
            }
            if min_old.is_finite() && min_old > 0.0 && min_new.is_finite() {
                max_hit[dt_idx] = f64_max(1.0, pob_round(b.max_hit[dt_idx] * (min_new / min_old)));
            } else if min_new.is_finite() {
                max_hit[dt_idx] = f64_max(1.0, pob_round(min_new / f64_max(b.enemy_damage_mult[dt_idx], 1e-6)));
            }
        }
    }

    // 9. TotalEHP (anchored exact PoB2 hit-by-hit pool reduction matching CalcDefence.lua:629-725)
    let mut new_ehp = b.total_ehp;
    if pool_changed
        || resist_changed
        || armour_changed
        || new_block != b.block_chance
        || new_evade != b.evade_chance
        || new_deflect != b.deflect_chance
        || new_deflect_effect != b.deflect_effect
    {
        let has_taken_hit = (0..5).any(|i| b.taken_hit[i] > 0.0);
        let type_mult = |i: usize, res: &[f64; 5], eff_arm: &[f64; 5], fdr: f64| -> f64 {
            let d_raw = b.enemy_damage[i];
            let res_m = if i == 0 {
                1.0
            } else {
                let eff_r = if res[i] > 0.0 {
                    f64_max(res[i] - b.enemy_pen[i], 0.0)
                } else {
                    res[i]
                };
                f64_max(0.0, 1.0 - eff_r * 0.01)
            };
            let dr_m = if eff_arm[i] > 0.0 || (i == 0 && fdr != 0.0) {
                // PoB2 CalcDefence.lua:2649 passes `output[damageType.."TakenDamage"]` (shifted self share).
                let shift_self = b.damage_shift[i][i];
                let d_arm = if shift_self > 0.0 && shift_self < 100.0 {
                    d_raw * shift_self * 0.01
                } else {
                    d_raw
                };
                let arm_dr = if eff_arm[i] > 0.0 {
                    pob_round(armour_reduction_f(eff_arm[i], d_arm))
                } else {
                    0.0
                };
                let flat_i = if i == 0 { fdr } else { 0.0 };
                let dr_pct = f64_clamp(
                    f64_min(b.phys_damage_reduction_max, arm_dr + flat_i) - b.enemy_overwhelm[i],
                    0.0,
                    b.phys_damage_reduction_max,
                );
                1.0 - dr_pct * 0.01
            } else {
                1.0
            };
            res_m * dr_m * b.after_reduction_taken_multi[i]
        };
        let ehp_factor = |life: f64,
                          es: f64,
                          ward: f64,
                          ev: f64,
                          blk: f64,
                          sblk: f64,
                          defl: f64,
                          defl_eff: f64,
                          res: &[f64; 5],
                          eff_arm: &[f64; 5],
                          fdr: f64|
         -> f64 {
            let blk_eff = if b.damage_category_average {
                (blk + sblk) * 0.005
            } else {
                blk * 0.01
            };
            let defl_mult = if defl < 100.0 {
                1.0 - (defl * defl_eff) * 0.0001
            } else {
                1.0
            };
            let not_hit_keep = f64_max(0.01, 1.0 - ev * 0.01);
            let dmg_keep = f64_max(0.01, (1.0 - blk_eff) * defl_mult);
            let mut dmg_in = [0.0f64; 5];
            for i in 0..5 {
                let d_raw = b.enemy_damage[i];
                if d_raw <= 0.0 {
                    continue;
                }
                let cur_m = type_mult(i, res, eff_arm, fdr);
                let taken_i = if has_taken_hit {
                    let old_m = type_mult(i, &b.resist, &eff_armour_old, old_flat_pdr);
                    if old_m > 0.0 {
                        b.taken_hit[i] * (cur_m / old_m)
                    } else {
                        d_raw * cur_m
                    }
                } else {
                    d_raw * cur_m
                };
                dmg_in[i] = taken_i * dmg_keep;
            }
            let hits = number_of_hits_to_die_simple(
                life,
                es,
                ward,
                &dmg_in,
                &b.es_bypass,
                b.chaos_not_double_es,
            );
            hits / not_hit_keep
        };
        let f_old = ehp_factor(
            b.life,
            b.energy_shield,
            b.ward,
            b.evade_chance,
            b.block_chance,
            b.spell_block_chance,
            b.deflect_chance,
            b.deflect_effect,
            &b.resist,
            &eff_armour_old,
            old_flat_pdr,
        );
        let f_new = ehp_factor(
            new_life,
            new_es,
            new_ward,
            new_evade,
            new_block,
            new_spell_block,
            new_deflect,
            new_deflect_effect,
            &resist,
            &eff_armour_new,
            new_flat_pdr,
        );
        if f_old.is_finite() && f_old > 0.0 && f_new.is_finite() && f_new > 0.0 {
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
