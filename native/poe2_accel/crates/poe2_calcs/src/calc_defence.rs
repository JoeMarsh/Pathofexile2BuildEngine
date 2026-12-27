//! Mirror of PoB2 Preview `src/Modules/CalcDefence.lua` — FULL from-scratch math!
//!
//! ZERO reads from `BuildSnapshot::baseline`. Computes every defence directly
//! from `player_db`, `enemy_db`, `EvalContext`, and `RawEnvInputs`:
//! - Resource conversion (`Armour`, `Evasion`, `EnergyShield`, `Ward`, `Life`, `Mana`)
//! - `Armour`, `Evasion` (+ Melee/Proj/Spell/SpellProj), `EnergyShield`, `Ward`
//! - `EvadeChance`, `DeflectionRating`, `DeflectChance`, `DeflectEffect`
//! - `BlockChance`, `BlockChanceMax`, `SpellBlockChance`, `SpellBlockChanceMax`
//! - `Fire/Cold/Lightning/Chaos` `ResistTotal`, `ResistMax`, `Resist`, `ResistOverCap`
//! - `damageShiftTable[5][5]` (`*DamageTakenAs*` / `*DamageFromHitsTakenAs*`)
//! - `totalHitPool[5]` (2x Chaos ES damage + MoM Mana split + ES bypass)
//! - `MaximumHitTaken[5]` (exact PoB2 quadratic armour solver + 8-pass smoothing!)
//! - `TotalEHP` (exact PoB2 weighted `numberOfHitsToDie` simulation!)
//! - `LifeRegenRecovery`, `ManaRegenRecovery`, `EnergyShieldRegenRecovery`

use poe2_moddb::math_nostd::{
    f64_abs, f64_clamp, f64_floor, f64_max, f64_min, f64_sqrt, f64_trunc, pob_round,
};
use poe2_moddb::{DamageType, ModType, QueryView, WellKnownStats, STAT_UNSET};

use crate::calc_setup::{CalcEnv, DamageCategory, ExtraStats, RawEnvInputs, SlotDefenceMod};
use crate::calc_tools::{calc_mod, calc_mods, round_to};

pub const ARMOUR_RATIO: f64 = 10.0;
pub const RESIST_FLOOR: f64 = -200.0;
pub const MAX_RESIST_CAP: f64 = 90.0;
pub const DEFAULT_RESIST_MAX: f64 = 75.0;
pub const EVADE_CHANCE_CAP: f64 = 95.0;
pub const DEFLECTION_CHANCE_CAP: f64 = 95.0;
pub const DEFAULT_DEFLECT_EFFECT: f64 = 40.0;
pub const BLOCK_CHANCE_CAP: f64 = 90.0;
pub const DEFAULT_BLOCK_MAX: f64 = 50.0;
pub const AVOID_CHANCE_CAP: f64 = 75.0;
pub const SUPPRESSION_CHANCE_CAP: f64 = 100.0;
pub const DEFAULT_SUPPRESSION_EFFECT: f64 = 50.0;
pub const EHP_MAX_DAMAGE: f64 = 1_000_000_000.0;
pub const EHP_MAX_ITERATIONS: u32 = 1000;
pub const EHP_SPEEDUP: f64 = 100.0;
pub const MAX_HIT_SMOOTHING_PASSES: usize = 8;
const DEF_SLOTS: [&str; 6] = [
    "Helmet",
    "Gloves",
    "Boots",
    "Body Armour",
    "Weapon 2",
    "Weapon 3",
];

#[inline]
fn apply_luck_view(
    pv: &QueryView<'_>,
    mut chance: f64,
    is_lucky: u16,
    is_unlucky: u16,
    worst_of: u32,
) -> f64 {
    let mut luck: f64 = 1.0;
    if is_lucky != STAT_UNSET && pv.flag(is_lucky) {
        luck *= 2.0;
    }
    if is_unlucky != STAT_UNSET && pv.flag(is_unlucky) {
        luck /= 2.0;
    }
    if worst_of > 1 {
        luck /= worst_of as f64;
    }
    while (luck - 1.0).abs() > 1e-9 && luck > 0.0 {
        if luck > 1.0 {
            luck *= 0.5;
            let p = 1.0 - chance * 0.01;
            chance = (1.0 - p * p) * 100.0;
        } else {
            luck *= 2.0;
            chance = chance * chance * 0.01;
        }
    }
    chance
}

/// Exact PoE2 Preview `calcs.armourReductionF(armour, raw)` (`CalcDefence.lua:57`).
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

/// Exact PoE2 Preview `calcs.monsterHitChance(evasion, accuracy)` (`CalcDefence.lua:41`).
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

/// Exact PoE2 Preview `calcs.deflectChance(deflection, accuracy)` (`CalcDefence.lua:49`).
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

/// Output of `compute_pools` (Life/Mana/Spirit + resource conversions).
#[derive(Copy, Clone, Debug, Default)]
pub struct PoolOutputs {
    pub life: f64,
    pub life_before_ci: f64,
    pub mana: f64,
    pub spirit: f64,
    pub energy_shield: f64,
    pub max_energy_shield: f64,
    pub es_recovery_cap: f64,
    pub ward: f64,
    pub shield_block_chance: f64,
    pub armour: f64,
    pub evasion: f64,
    pub melee_evasion: f64,
    pub projectile_evasion: f64,
    pub spell_evasion: f64,
    pub spell_projectile_evasion: f64,
    pub armour_defense: f64,
    pub chaos_inoculation: bool,
    pub blood_magic: bool,
    pub cannot_have_es: bool,
    pub iron_reflexes: bool,
    pub chaos_not_double_es: bool,
    pub mom_fraction: f64,
}

/// Complete from-scratch `CalcDefence` output.
#[derive(Copy, Clone, Debug)]
pub struct DefenceOutputs {
    pub pools: PoolOutputs,
    pub evade_chance: f64,
    pub melee_evade_chance: f64,
    pub projectile_evade_chance: f64,
    pub spell_evade_chance: f64,
    pub spell_projectile_evade_chance: f64,
    pub deflection_rating: f64,
    pub deflect_chance: f64,
    pub deflect_effect: f64,
    pub block_chance: f64,
    pub block_chance_max: f64,
    pub spell_block_chance: f64,
    pub spell_block_chance_max: f64,
    pub effective_block_chance: f64,
    pub effective_spell_block_chance: f64,
    /// Indexed by `DamageType`: 0=Phys(unused), 1=Light, 2=Cold, 3=Fire, 4=Chaos.
    pub resist: [f64; 5],
    pub resist_total: [f64; 5],
    pub resist_overcap: [f64; 5],
    pub resist_max: [f64; 5],
    /// `[src][dst]` percentage 0..100.
    pub damage_shift: [[f64; 5]; 5],
    pub effective_applied_armour: [f64; 5],
    pub flat_phys_dr: f64,
    pub resist_taken_hit_multi: [f64; 5],
    pub after_reduction_taken_multi: [f64; 5],
    pub taken_hit: [f64; 5],
    pub total_enemy_damage_in: f64,
    pub total_hit_pool: [f64; 5],
    pub total_pool: [f64; 5],
    pub configured_not_hit_chance: f64,
    pub configured_damage_chance: f64,
    pub number_of_damaging_hits: f64,
    pub number_of_mitigated_hits: f64,
    pub total_number_of_hits: f64,
    pub max_hit: [f64; 5],
    pub second_min_max_hit: f64,
    pub total_ehp: f64,
    pub life_regen_recovery: f64,
    pub mana_regen_recovery: f64,
    pub es_regen_recovery: f64,
    /// Delayed-damage stagger percent (e.g. Phased Form 30.0% hit stagger or Progenesis DoT stagger).
    pub stagger_delay_pct: f64,
    pub stagger_is_dot: bool,
    /// Post-hit shares (BeenHitRecently / DeflectedRecently flipped true, matching Lua `afterAHit`).
    pub evasion_after_hit: f64,
    pub damage_taken_after_hit: f64,
    /// Post-hit DeflectChance (0..100), or `-1.0` when unchanged.
    pub deflect_after_hit: f64,
}

impl Default for DefenceOutputs {
    fn default() -> Self {
        let mut shift = [[0.0; 5]; 5];
        for i in 0..5 {
            shift[i][i] = 100.0;
        }
        Self {
            pools: PoolOutputs::default(),
            evade_chance: 0.0,
            melee_evade_chance: 0.0,
            projectile_evade_chance: 0.0,
            spell_evade_chance: 0.0,
            spell_projectile_evade_chance: 0.0,
            deflection_rating: 0.0,
            deflect_chance: 0.0,
            deflect_effect: DEFAULT_DEFLECT_EFFECT,
            block_chance: 0.0,
            block_chance_max: DEFAULT_BLOCK_MAX,
            spell_block_chance: 0.0,
            spell_block_chance_max: DEFAULT_BLOCK_MAX,
            effective_block_chance: 0.0,
            effective_spell_block_chance: 0.0,
            resist: [0.0; 5],
            resist_total: [0.0; 5],
            resist_overcap: [0.0; 5],
            resist_max: [0.0, 75.0, 75.0, 75.0, 75.0],
            damage_shift: shift,
            effective_applied_armour: [0.0; 5],
            flat_phys_dr: 0.0,
            resist_taken_hit_multi: [1.0; 5],
            after_reduction_taken_multi: [1.0; 5],
            taken_hit: [0.0; 5],
            total_enemy_damage_in: 0.0,
            total_hit_pool: [0.0; 5],
            total_pool: [0.0; 5],
            configured_not_hit_chance: 0.0,
            configured_damage_chance: 100.0,
            number_of_damaging_hits: 0.0,
            number_of_mitigated_hits: 0.0,
            total_number_of_hits: 0.0,
            max_hit: [0.0; 5],
            second_min_max_hit: 0.0,
            total_ehp: 0.0,
            life_regen_recovery: 0.0,
            mana_regen_recovery: 0.0,
            es_regen_recovery: 0.0,
            stagger_delay_pct: 0.0,
            stagger_is_dot: false,
            evasion_after_hit: 1.0,
            damage_taken_after_hit: 1.0,
            deflect_after_hit: -1.0,
        }
    }
}

/// Compute `Armour`, `Evasion`, `EnergyShield`, `Ward`, `Life`, `Mana`, `Spirit`
/// from scratch with PoB2 resource conversion (`CalcDefence.lua:74-137` & `1400-1525`).
pub fn compute_pools_and_defences(
    pv: &QueryView<'_>,
    s: &WellKnownStats,
    ex: &ExtraStats,
    raw: &RawEnvInputs,
    str_val: f64,
    int_val: f64,
) -> PoolOutputs {
    let ci = s.chaos_inoculation != STAT_UNSET && pv.flag(s.chaos_inoculation);
    let bm = ex.blood_magic != STAT_UNSET && pv.flag(ex.blood_magic);
    let cannot_es = s.cannot_have_es != STAT_UNSET && pv.flag(s.cannot_have_es);
    let ir = s.iron_reflexes != STAT_UNSET && pv.flag(s.iron_reflexes);
    let chaos_not_double =
        s.chaos_not_double_es != STAT_UNSET && pv.flag(s.chaos_not_double_es);

    // Inherent PoE2 attribute bonuses (CalcPerform.lua:752-767)
    let str_life_mult = if s.no_str_bonus_life != STAT_UNSET && pv.flag(s.no_str_bonus_life) {
        0.0
    } else if s.halves_life_from_str != STAT_UNSET && pv.flag(s.halves_life_from_str) {
        1.0
    } else {
        2.0
    };
    let int_mana_mult = if s.no_int_bonus_mana != STAT_UNSET && pv.flag(s.no_int_bonus_mana) {
        0.0
    } else {
        2.0
    };
    let life_from_str = str_val * str_life_mult;
    let mana_from_int = int_val * int_mana_mult;

    // Resource indices: 0=Armour, 1=Evasion, 2=ES, 3=Ward, 4=Life, 5=Mana
    let double_body = ex.double_body_armour_defence != STAT_UNSET && pv.flag(ex.double_body_armour_defence);
    let unbreakable = ex.unbreakable != STAT_UNSET && pv.flag(ex.unbreakable);
    let conv_body_ward = ex.convert_body_armour_to_ward != STAT_UNSET && pv.flag(ex.convert_body_armour_to_ward);
    let body_ward_pct = if ex.body_armour_to_ward_pct != STAT_UNSET {
        pv.sum(ModType::Base, ex.body_armour_to_ward_pct)
    } else {
        0.0
    };
    let conv_armour_es_life = ex.convert_armour_es_to_life != STAT_UNSET && pv.flag(ex.convert_armour_es_to_life);
    let es_to_ward = ex.energy_shield_to_ward != STAT_UNSET && pv.flag(ex.energy_shield_to_ward);
    let armour_es_cap = ex.armour_es_recovery_cap != STAT_UNSET && pv.flag(ex.armour_es_recovery_cap);
    let evasion_es_cap = ex.evasion_es_recovery_cap != STAT_UNSET && pv.flag(ex.evasion_es_recovery_cap);

    let use_per_slot = !raw.slot_defences.is_empty();
    // [slot][resource 0..4]: 0=Armour, 1=Evasion, 2=ES, 3=Ward
    let mut slot_base = [[0.0f64; 4]; 6];
    let mut shield_block_from_slots = 0.0;
    let mut gear_base = [raw.gear_armour, raw.gear_evasion, raw.gear_es, raw.gear_ward, 0.0, 0.0];
    if use_per_slot {
        gear_base = [0.0; 6];
        for (si, &slot_name) in DEF_SLOTS.iter().enumerate() {
            if let Some(sd) = raw.slot_defences.iter().find(|d| d.slot == slot_name) {
                let mut a = sd.armour;
                let mut e = sd.evasion;
                let mut es = sd.energy_shield;
                let mut w = sd.ward;
                if slot_name == "Body Armour" {
                    if double_body {
                        a *= 2.0;
                        e *= 2.0;
                        es *= 2.0;
                        w *= 2.0;
                    }
                    if unbreakable {
                        a *= 2.0;
                        if ir {
                            e *= 2.0;
                        }
                    }
                    if conv_body_ward {
                        let keep = 1.0 - body_ward_pct * 0.01;
                        a *= keep;
                        e *= keep;
                    }
                }
                if conv_armour_es_life && !es_to_ward {
                    es = 0.0;
                }
                slot_base[si] = [a, e, es, w];
                gear_base[0] += a;
                gear_base[1] += e;
                gear_base[2] += es;
                gear_base[3] += w;
                if slot_name == "Weapon 2" || slot_name == "Weapon 3" {
                    shield_block_from_slots += sd.block_chance;
                }
            }
        }
    }
    let shield_block_chance = if use_per_slot {
        shield_block_from_slots
    } else {
        raw.shield_block_chance
    };

    let global_mod_base = [
        pv.sum_multi(ModType::Base, &[s.armour, s.armour_and_evasion]),
        pv.sum_multi(ModType::Base, &[s.evasion, s.armour_and_evasion]),
        pv.sum(ModType::Base, s.energy_shield),
        pv.sum(ModType::Base, s.ward),
        pv.sum(ModType::Base, s.life) + life_from_str,
        pv.sum(ModType::Base, s.mana) + mana_from_int,
    ];
    let total_mod_base = [
        pv.sum(ModType::Base, ex.armour_total),
        pv.sum(ModType::Base, ex.evasion_total),
        pv.sum(ModType::Base, s.energy_shield_total),
        pv.sum(ModType::Base, s.ward_total),
        pv.sum(ModType::Base, s.life_total),
        pv.sum(ModType::Base, s.mana_total),
    ];

    // Collect conversion rates (capped at 100% per source) and gain rates.
    let mut conv_rate = [[0.0f64; 6]; 6];
    let mut total_conv = [0.0f64; 6];
    for src in 0..6 {
        let blocked =
            ex.res_cannot_convert[src] != STAT_UNSET && pv.flag(ex.res_cannot_convert[src]);
        if blocked {
            continue;
        }
        let mut sum_c = 0.0;
        for dst in 0..6 {
            if dst == src {
                continue;
            }
            let mut r = f64_min(pv.sum(ModType::Base, ex.res_convert_to[src][dst]), 100.0);
            if src == 1 && dst == 0 && ir && r < 100.0 {
                r = 100.0;
            }
            conv_rate[src][dst] = f64_max(0.0, r);
            sum_c += conv_rate[src][dst];
        }
        if sum_c > 100.0 {
            let scale = 100.0 / sum_c;
            for dst in 0..6 {
                conv_rate[src][dst] *= scale;
            }
            sum_c = 100.0;
        }
        total_conv[src] = sum_c;
    }

    // Apply conversion & gain-as across the 6 resources (mirrors CalcDefence.lua:1428-1495).
    let mut extra_gear = [0.0f64; 6];
    let mut extra_global = [0.0f64; 6];
    let mut extra_total = [0.0f64; 6];
    let mut rem_gear = gear_base;
    let mut rem_global = global_mod_base;
    let mut rem_total = total_mod_base;
    let mut slot_converted = [[0.0f64; 4]; 6];
    if use_per_slot {
        slot_converted = slot_base;
    }

    for src in 0..6 {
        let is_defence = src < 4;
        let g_src = if src == 4 && ci {
            1.0
        } else if src == 4 || src == 5 {
            global_mod_base[src]
        } else {
            pv.override_val(ex.resource_names[src])
                .unwrap_or(global_mod_base[src])
        };
        for dst in 0..6 {
            if dst == src {
                continue;
            }
            let gain = pv.sum(ModType::Base, ex.res_gain_as[src][dst]);
            let rate = conv_rate[src][dst] + gain;
            if rate > 0.0 {
                if is_defence {
                    let frac = rate * 0.01;
                    if use_per_slot {
                        for si in 0..6 {
                            let sb = slot_converted[si][src];
                            if sb > 0.0 {
                                let tb = sb * frac;
                                if dst < 4 {
                                    slot_converted[si][dst] += tb;
                                } else {
                                    extra_global[dst] += tb;
                                }
                                slot_converted[si][src] *= (100.0 - total_conv[src]) * 0.01;
                            }
                        }
                    } else {
                        if dst < 4 {
                            extra_gear[dst] += gear_base[src] * frac;
                        } else {
                            extra_global[dst] += gear_base[src] * frac;
                        }
                    }
                    extra_global[dst] += g_src * frac;
                    extra_total[dst] += total_mod_base[src] * frac;
                } else {
                    extra_global[dst] += pob_round(g_src * rate * 0.01);
                    extra_total[dst] += pob_round(total_mod_base[src] * rate * 0.01);
                }
            }
        }
        if is_defence {
            let keep = (100.0 - total_conv[src]) * 0.01;
            rem_gear[src] = gear_base[src] * keep;
            rem_global[src] = g_src * keep;
            rem_total[src] = total_mod_base[src] * keep;
        }
    }

    // Helper: accumulate slot-scoped INC/MORE mods matching `slot_name` & any stat in `stats`.
    let slot_mod_delta = |slot_mods: &[SlotDefenceMod], slot_name: &str, stats: &[u16]| -> (f64, f64) {
        let mut inc = 0.0;
        let mut more = 1.0;
        for sm in slot_mods {
            if !sm.cond_active || sm.slot != slot_name {
                continue;
            }
            if !stats.iter().any(|&id| id != STAT_UNSET && id == sm.stat_id) {
                continue;
            }
            match sm.mod_type {
                ModType::Inc => inc += sm.value,
                ModType::More => more *= 1.0 + sm.value * 0.01,
                _ => {}
            }
        }
        (inc, more)
    };

    // Life (idx 4) & Mana (idx 5) per CalcDefence.lua:88-136
    let life_conv_frac = total_conv[4] * 0.01;
    let life_base_raw = global_mod_base[4] * (1.0 - life_conv_frac) + extra_global[4] + pv.sum(ModType::Base, s.extra_life);
    let (life_inc, life_more) = calc_mods(pv, &[s.life]);
    let life_before_ci = match pv.override_val(s.life) {
        Some(ov) if !ci => ov,
        _ => f64_max(
            pob_round(life_base_raw * f64_max(0.0, life_inc) * life_more + rem_total[4] + extra_total[4]),
            1.0,
        ),
    };
    let life = if ci { 1.0 } else { life_before_ci };

    let mana_conv_frac = total_conv[5] * 0.01;
    let mana_base_raw = global_mod_base[5] * (1.0 - mana_conv_frac) + extra_global[5] + pv.sum(ModType::Base, s.extra_mana);
    let (mana_inc, mana_more) = calc_mods(pv, &[s.mana]);
    let mana = if bm {
        0.0
    } else {
        match pv.override_val(s.mana) {
            Some(ov) => ov,
            None => f64_max(
                pob_round(mana_base_raw * f64_max(0.0, mana_inc) * mana_more + rem_total[5] + extra_total[5]),
                1.0,
            ),
        }
    };

    // Spirit (CalcPerform.lua:1745: m_floor(calcLib.val(modDB, nil, "Spirit")))
    let spirit_base = pv.sum(ModType::Base, s.spirit);
    let spirit_total_add = pv.sum(ModType::Base, s.spirit_total);
    let spirit = match pv.override_val(s.spirit) {
        Some(ov) => ov,
        None => f64_max(
            f64_floor(spirit_base * calc_mod(pv, &[s.spirit]) + spirit_total_add),
            0.0,
        ),
    };

    // Defences (0=Armour, 1=Evasion, 2=ES, 3=Ward) with exact per-slot SlotName evaluation!
    let eval_defence = |res_idx: usize, stats: &[u16], extra_inc_stat: u16| -> f64 {
        let (g_inc, g_more) = calc_mods(pv, stats);
        let g_extra_inc = if extra_inc_stat != STAT_UNSET {
            pv.sum(ModType::Inc, extra_inc_stat) * 0.01
        } else {
            0.0
        };
        if use_per_slot {
            let mut sum = 0.0;
            for (si, &slot_name) in DEF_SLOTS.iter().enumerate() {
                let b = slot_converted[si][res_idx];
                if b != 0.0 {
                    let (s_inc, s_more) = slot_mod_delta(&raw.slot_defence_mods, slot_name, stats);
                    let s_extra_inc = if extra_inc_stat != STAT_UNSET {
                        slot_mod_delta(&raw.slot_defence_mods, slot_name, &[extra_inc_stat]).0 * 0.01
                    } else {
                        0.0
                    };
                    sum += b * (g_inc + g_extra_inc + s_inc * 0.01 + s_extra_inc) * (g_more * s_more);
                }
            }
            sum += (rem_global[res_idx] + extra_global[res_idx]) * (g_inc + g_extra_inc) * g_more
                + rem_total[res_idx]
                + extra_total[res_idx];
            f64_max(pob_round(sum), 0.0)
        } else {
            let m = (g_inc + g_extra_inc) * g_more;
            f64_max(
                pob_round(
                    (rem_gear[res_idx] + extra_gear[res_idx] + rem_global[res_idx] + extra_global[res_idx]) * m
                        + rem_total[res_idx]
                        + extra_total[res_idx],
                ),
                0.0,
            )
        }
    };

    let armour = eval_defence(0, &[s.armour, s.armour_and_evasion, s.defences], STAT_UNSET);
    let evasion = eval_defence(1, &[s.evasion, s.armour_and_evasion, s.defences], STAT_UNSET);
    let max_energy_shield = match pv.override_val(s.energy_shield) {
        Some(ov) => ov,
        None => eval_defence(2, &[s.energy_shield, s.defences], STAT_UNSET),
    };
    let energy_shield = if cannot_es { 0.0 } else { max_energy_shield };
    let ward_extra_inc = if es_to_ward { s.energy_shield } else { STAT_UNSET };
    let ward = eval_defence(3, &[s.ward, s.defences], ward_extra_inc);
    let es_recovery_cap = if armour_es_cap && evasion_es_cap {
        f64_min(f64_min(armour, evasion), energy_shield)
    } else if armour_es_cap {
        f64_min(armour, energy_shield)
    } else if evasion_es_cap {
        f64_min(evasion, energy_shield)
    } else {
        energy_shield
    };

    let melee_evasion = f64_max(pob_round(evasion * calc_mod(pv, &[s.melee_evasion])), 0.0);
    let projectile_evasion =
        f64_max(pob_round(evasion * calc_mod(pv, &[s.projectile_evasion])), 0.0);
    let spell_evasion = f64_max(pob_round(evasion * calc_mod(pv, &[s.spell_evasion])), 0.0);
    let spell_projectile_evasion = f64_max(
        pob_round(evasion * calc_mod(pv, &[s.spell_projectile_evasion])),
        0.0,
    );

    let armour_defense = if ex.armour_defense != STAT_UNSET {
        pv.max_val(ex.armour_defense).unwrap_or(raw.armour_defense_override * 100.0) * 0.01
    } else {
        raw.armour_defense_override
    };

    let mom_pct = if s.mom_mana_before_life != STAT_UNSET {
        pv.sum(ModType::Base, s.mom_mana_before_life)
    } else {
        0.0
    };
    let mom_fraction = f64_clamp(mom_pct * 0.01, 0.0, 1.0);

    PoolOutputs {
        life,
        life_before_ci,
        mana,
        spirit,
        energy_shield,
        max_energy_shield,
        es_recovery_cap,
        ward,
        shield_block_chance,
        armour,
        evasion,
        melee_evasion,
        projectile_evasion,
        spell_evasion,
        spell_projectile_evasion,
        armour_defense,
        chaos_inoculation: ci,
        blood_magic: bm,
        cannot_have_es: cannot_es,
        iron_reflexes: ir,
        chaos_not_double_es: chaos_not_double,
        mom_fraction,
    }
}

/// Quadratic single-part max-hit solver matching `CalcDefence.lua:3844-3884`.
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
    let one_minus_flat_plus_ow = 1.0 - flat_dr_pct * 0.01 + overwhelm_pct * 0.01;
    let hp_term =
        (total_hit_pool / total_taken_multi - taken_flat) / (convert_frac * total_resist_mult);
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
    f64_floor(f64_clamp(raw, no_dr_max, max_dr_max))
}

/// Apply incoming damage of each type against `Life`, `Mana` (MoM), `EnergyShield` (2x Chaos), and `Ward`.
/// Mirrors `calcs.reducePoolsByDamage` (`CalcDefence.lua:512-650`).
fn reduce_pools_once(
    pools: &mut [f64; 4], // [life, mana, es, ward]
    damage: &[f64; 5],
    es_bypass: &[f64; 5],
    mom_frac: f64,
    chaos_double_es: bool,
) -> (f64, f64) {
    // Ward absorbs hits first if present
    let mut rem_dmg = *damage;
    if pools[3] > 0.0 {
        let total_hit: f64 = rem_dmg.iter().sum();
        if total_hit > 0.0 {
            let absorbed = f64_min(pools[3], total_hit);
            pools[3] -= absorbed;
            let keep = (total_hit - absorbed) / total_hit;
            for d in &mut rem_dmg {
                *d *= keep;
            }
        }
    }

    let mut overkill = 0.0;
    for i in 0..5 {
        let mut d = rem_dmg[i];
        if d <= 0.0 {
            continue;
        }
        let bypass = f64_clamp(es_bypass[i] * 0.01, 0.0, 1.0);
        let to_es = d * (1.0 - bypass);
        let bypassed = d * bypass;
        let chaos_mult = if i == DamageType::Chaos as usize && chaos_double_es {
            2.0
        } else {
            1.0
        };
        let mut life_mana_dmg = bypassed;
        if to_es > 0.0 {
            let es_cost = to_es * chaos_mult;
            if pools[2] >= es_cost {
                pools[2] -= es_cost;
            } else {
                let left_after_es = (es_cost - pools[2]) / chaos_mult;
                pools[2] = 0.0;
                life_mana_dmg += left_after_es;
            }
        }
        d = life_mana_dmg;
        if d <= 0.0 {
            continue;
        }
        let mut to_life = d;
        if mom_frac > 0.0 && pools[1] > 0.0 {
            let to_mana = d * mom_frac;
            if pools[1] >= to_mana {
                pools[1] -= to_mana;
                to_life = d - to_mana;
            } else {
                to_life = d - pools[1];
                pools[1] = 0.0;
            }
        }
        if pools[0] >= to_life {
            pools[0] -= to_life;
        } else {
            overkill += to_life - pools[0];
            pools[0] = 0.0;
        }
    }
    let remaining = pools[0] + f64_min(pools[2], f64::MAX);
    (overkill, remaining)
}

/// Parameters for exact PoB2 Preview `numberOfHitsToDie` (`CalcDefence.lua:2116-2295`).
#[derive(Copy, Clone, Debug)]
struct EhpSimParams {
    life_max: f64,
    life_recoverable: f64,
    mana_unreserved: f64,
    es_cap: f64,
    ward_max: f64,
    aegis_max: f64,
    ele_aegis_max: f64,
    eternal_life: bool,
    mana_first_hit: bool,
    es_bypass: [f64; 5],
    mom_frac: f64,
    chaos_double_es: bool,
    life_loss_prevented_pct: f64,
    life_loss_below_half_pct: f64,
    gain_when_hit: bool,
    life_when_hit: f64,
    mana_when_hit: f64,
    es_when_hit: f64,
    ward_when_hit: f64,
    limit_speedup: bool,
}

/// Apply one batched hit against Ward, ES (with 2x Chaos & bypass), MoM Mana, and Life
/// (with `LifeLossPrevented` / `LifeLossBelowHalfPrevented`) matching `CalcDefence.lua:512-690`.
fn reduce_pools_pob(
    life: &mut f64,
    mana: &mut f64,
    es: &mut f64,
    ward: &mut f64,
    aegis: &mut f64,
    ele_aegis: &mut f64,
    damage: &[f64; 5],
    p: &EhpSimParams,
    apply_ward: bool,
) -> f64 {
    let mut rem_dmg = *damage;
    // Shared Elemental Aegis & Shared Aegis absorb before ES/Life (`CalcDefence.lua:595-615`).
    if *ele_aegis > 0.0 {
        for i in 1..=3 {
            if rem_dmg[i] > 0.0 && *ele_aegis > 0.0 {
                let take = f64_min(rem_dmg[i], *ele_aegis);
                *ele_aegis -= take;
                rem_dmg[i] -= take;
            }
        }
    }
    if *aegis > 0.0 {
        for i in 0..5 {
            if rem_dmg[i] > 0.0 && *aegis > 0.0 {
                let take = f64_min(rem_dmg[i], *aegis);
                *aegis -= take;
                rem_dmg[i] -= take;
            }
        }
    }
    if apply_ward && *ward > 0.0 {
        let total_hit: f64 = rem_dmg.iter().sum();
        if total_hit > 0.0 {
            let absorbed = f64_min(*ward, total_hit);
            *ward -= absorbed;
            let keep = (total_hit - absorbed) / total_hit;
            for d in &mut rem_dmg {
                *d *= keep;
            }
        }
    }

    let prevent_pct = f64_clamp(p.life_loss_prevented_pct * 0.01, 0.0, 0.99);
    let below_half_pct = f64_clamp(p.life_loss_below_half_pct * 0.01, 0.0, 0.99);
    let total_prev = prevent_pct + below_half_pct;
    let half_life = p.life_max * 0.5;
    let mut overkill = 0.0;

    for i in (0..5).rev() {
        let mut d = rem_dmg[i];
        if d <= 0.0 {
            continue;
        }
        let es_mult = if i == DamageType::Chaos as usize && p.chaos_double_es {
            2.0
        } else {
            1.0
        };
        let bypass = f64_clamp(p.es_bypass[i] * 0.01, 0.0, 1.0);
        let life_hit_pool = if total_prev > 0.0 {
            let over_half = f64_max(*life - half_life, 0.0) / (1.0 - prevent_pct);
            let under_half =
                f64_max(f64_min(*life, half_life), 0.0) / (1.0 - below_half_pct) / (1.0 - prevent_pct);
            over_half + under_half
        } else {
            *life
        };
        let mom_eff = if p.mana_first_hit && *mana > *life {
            1.0
        } else {
            f64_clamp(p.mom_frac, 0.0, 1.0)
        };
        let mom_pool = if mom_eff < 1.0 {
            f64_min(life_hit_pool / (1.0 - mom_eff) - life_hit_pool, *mana)
        } else {
            *mana
        };
        if *es > 0.0 && p.eternal_life {
            let temp = f64_min(d, *es / f64_max(1.0 - bypass, 1e-6) / es_mult);
            *es -= temp * (1.0 - bypass) * es_mult;
            d -= temp;
        } else if *es > 0.0 && bypass < 1.0 {
            let mom_eb_pool = if bypass > 0.0 {
                f64_min((mom_pool + life_hit_pool) / bypass * es_mult - (mom_pool + life_hit_pool), *es)
            } else {
                *es
            };
            let temp = f64_min(d * (1.0 - bypass), mom_eb_pool / es_mult);
            *es -= temp * es_mult;
            d -= temp;
        }
        if mom_eff > 0.0 && *mana > 0.0 {
            let temp = f64_min(d * mom_eff, mom_pool);
            *mana -= temp;
            d -= temp;
        }
        if total_prev > 0.0 {
            let over_half_life = f64_max(*life - half_life, 0.0);
            let pool_above = over_half_life / (1.0 - prevent_pct);
            let can_take =
                pool_above + f64_max(f64_min(*life, half_life), 0.0) / (1.0 - below_half_pct) / (1.0 - prevent_pct);
            if can_take < d {
                overkill += d - can_take;
                d = can_take;
            }
            let split = f64_min(d, pool_above);
            let lost_above = split * (1.0 - prevent_pct);
            d -= split;
            *life -= lost_above;
            if *life <= half_life && d > 0.0 {
                let d_after_gen = d * (1.0 - prevent_pct);
                let lost_below = d_after_gen * (1.0 - below_half_pct);
                *life -= lost_below;
                if *life < 0.0 {
                    *life = 0.0;
                }
            }
        } else if *life >= d {
            *life -= d;
        } else {
            overkill += d - *life;
            *life = 0.0;
        }
    }
    overkill
}

/// Exact recursive accelerated PoB2 Preview `numberOfHitsToDie` (`CalcDefence.lua:2116-2295`).
fn number_of_hits_to_die_pob(
    p: &EhpSimParams,
    damage_in: &[f64; 5],
    cycles: f64,
    iterations: &mut u32,
) -> f64 {
    let dmg_sum: f64 = damage_in.iter().sum();
    if dmg_sum <= 0.0 {
        return f64::INFINITY;
    }
    let mut ward = if cycles > 1.0 { 0.0 } else { p.ward_max };
    let mut aegis = p.aegis_max;
    let mut ele_aegis = p.ele_aegis_max;
    let mut es = p.es_cap;
    let mut mana = p.mana_unreserved;
    let mut life = p.life_recoverable;
    let mut num_hits = 0.0;
    let mut cycles_ran = false;
    let mut overkill = 0.0;
    let mut iteration_mult = 1.0;

    while life > 0.0 && *iterations < EHP_MAX_ITERATIONS {
        *iterations += 1;
        let mut dmg = [0.0f64; 5];
        for i in 0..5 {
            dmg[i] = damage_in[i] * iteration_mult;
        }
        if p.gain_when_hit && (iteration_mult > 1.0 || cycles > 1.0) {
            let gm = iteration_mult * cycles;
            life = f64_min(life + p.life_when_hit * (gm - 1.0), gm * p.life_recoverable);
            mana = f64_min(mana + p.mana_when_hit * (gm - 1.0), gm * p.mana_unreserved);
            es = f64_min(es + p.es_when_hit * (gm - 1.0), gm * p.es_cap);
            ward = f64_min(ward + p.ward_when_hit * (gm - 1.0), gm * p.ward_max);
        }
        overkill = reduce_pools_pob(
            &mut life,
            &mut mana,
            &mut es,
            &mut ward,
            &mut aegis,
            &mut ele_aegis,
            &dmg,
            p,
            cycles == 1.0,
        );
        if life > 0.0 && dmg_sum >= EHP_MAX_DAMAGE {
            return f64::INFINITY;
        }
        if p.gain_when_hit && life > 0.0 {
            life = f64_min(life + p.life_when_hit, p.life_recoverable);
            mana = f64_min(mana + p.mana_when_hit, p.mana_unreserved);
            es = f64_min(es + p.es_when_hit, p.es_cap);
            ward = f64_min(ward + p.ward_when_hit, p.ward_max);
        }
        iteration_mult = 1.0;
        let speed_up = if p.limit_speedup { 4.0 } else { EHP_SPEEDUP };
        if !cycles_ran && life > 0.0 && *iterations < EHP_MAX_ITERATIONS {
            let mut next_dmg = [0.0f64; 5];
            for i in 0..5 {
                next_dmg[i] = damage_in[i] * speed_up;
            }
            let sub = number_of_hits_to_die_pob(p, &next_dmg, cycles * speed_up, iterations);
            if !sub.is_finite() {
                return f64::INFINITY;
            }
            iteration_mult = f64_max((sub - 1.0) * speed_up - 1.0, 1.0);
            cycles_ran = true;
        }
        num_hits += iteration_mult;
    }
    if life == 0.0 && cycles == 1.0 && dmg_sum > 0.0 {
        num_hits -= overkill / dmg_sum;
    }
    if life >= 0.0 && dmg_sum * num_hits >= EHP_MAX_DAMAGE {
        return f64::INFINITY;
    }
    if !num_hits.is_finite() {
        return f64::INFINITY;
    }
    f64_max(num_hits, 0.0)
}

/// Full from-scratch `CalcDefence` pipeline (`calcs.defence` + `calcs.buildDefenceEstimations`).
pub fn compute_defence(env: &mut CalcEnv, str_val: f64, int_val: f64) -> DefenceOutputs {
    let pv = env.player_view();
    let ev = env.enemy_view();
    let s = &env.stats;
    let ex = &env.extra;
    let raw = &env.raw;

    let pools = compute_pools_and_defences(&pv, s, ex, raw, str_val, int_val);

    // 1. Resistances (CalcDefence.lua:954-1018)
    let mut resist = [0.0f64; 5];
    let mut resist_total = [0.0f64; 5];
    let mut resist_overcap = [0.0f64; 5];
    let mut resist_max = [0.0, DEFAULT_RESIST_MAX, DEFAULT_RESIST_MAX, DEFAULT_RESIST_MAX, DEFAULT_RESIST_MAX];

    let melding = s.melding_ele_max != STAT_UNSET && pv.flag(s.melding_ele_max);
    let mut highest_ele_max = 0.0;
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

        let total = match pv.override_val(r_stat) {
            Some(ov) => f64_trunc(ov),
            None => {
                let base = pv.sum_multi(ModType::Base, &[r_stat, ele_r]);
                let mult = f64_max(0.0, calc_mod(&pv, &[r_stat, ele_r]));
                f64_trunc(base * mult)
            }
        };
        let max_r = match pv.override_val(m_stat) {
            Some(ov) => f64_trunc(ov),
            None => {
                let raw_max = pv.sum_multi(ModType::Base, &[m_stat, ele_m]);
                let effective = if raw_max == 0.0 {
                    DEFAULT_RESIST_MAX
                } else {
                    raw_max
                };
                f64_trunc(f64_min(MAX_RESIST_CAP, effective))
            }
        };
        if is_ele && max_r > highest_ele_max {
            highest_ele_max = max_r;
        }
        resist_total[i] = total;
        resist_max[i] = max_r;
    }
    if melding && highest_ele_max > 0.0 {
        for i in 1..=3 {
            resist_max[i] = highest_ele_max;
        }
    }
    for i in 1..=4 {
        let final_r = f64_clamp(resist_total[i], RESIST_FLOOR, resist_max[i]);
        resist[i] = final_r;
        resist_overcap[i] = f64_max(0.0, resist_total[i] - resist_max[i]);
    }

    // 2. Block / Spell Block (CalcDefence.lua:1048-1135)
    let blk_max = match pv.override_val(s.block_chance_max) {
        Some(ov) => f64_min(ov, BLOCK_CHANCE_CAP),
        None => {
            let base_m = pv.sum(ModType::Base, s.base_block_chance_max);
            let add_m = pv.sum(ModType::Base, s.block_chance_max);
            let m = if base_m > 0.0 {
                base_m + add_m
            } else {
                DEFAULT_BLOCK_MAX + add_m
            };
            f64_min(m, BLOCK_CHANCE_CAP)
        }
    };
    let (blk_inc, blk_more) = calc_mods(&pv, &[s.block_chance]);
    let blk_mult = f64_max(0.0, blk_inc) * blk_more;
    let total_blk =
        pob_round((pools.shield_block_chance + pv.sum(ModType::Base, s.block_chance)) * blk_mult);
    let mut block_chance = f64_clamp(total_blk, 0.0, blk_max);

    let sblk_max = f64_min(
        pv.override_val(s.spell_block_chance_max).unwrap_or(blk_max),
        BLOCK_CHANCE_CAP,
    );
    let mut spell_block_chance =
        if s.spell_block_is_block != STAT_UNSET && pv.flag(s.spell_block_is_block) {
            block_chance
        } else {
            let total_sblk =
                pob_round(block_chance + pv.sum(ModType::Base, s.spell_block_chance) * blk_mult);
            f64_clamp(total_sblk, 0.0, sblk_max)
        };
    let cannot_blk_any = ex.cannot_be_blocked != STAT_UNSET && ev.flag(ex.cannot_be_blocked);
    if cannot_blk_any || (ex.cannot_block_attacks != STAT_UNSET && pv.flag(ex.cannot_block_attacks)) {
        block_chance = 0.0;
    }
    if cannot_blk_any || (ex.cannot_block_spells != STAT_UNSET && pv.flag(ex.cannot_block_spells)) {
        spell_block_chance = 0.0;
    }
    let reduce_enemy_blk = if ex.reduce_enemy_block != STAT_UNSET {
        ev.sum(ModType::Base, ex.reduce_enemy_block)
    } else {
        0.0
    };
    let eff_block_chance = apply_luck_view(
        &pv,
        f64_max(block_chance - reduce_enemy_blk, 0.0),
        ex.block_is_lucky,
        ex.block_is_unlucky,
        raw.ehp_unlucky_worst_of,
    );
    let eff_spell_block_chance = apply_luck_view(
        &pv,
        f64_max(spell_block_chance - reduce_enemy_blk, 0.0),
        ex.spell_block_is_lucky,
        ex.spell_block_is_unlucky,
        raw.ehp_unlucky_worst_of,
    );
    // Exact PoB2 Preview `CalcDefence.lua:1144`: `output.BlockEffect = 100 - modDB:Sum("BASE", nil, "BlockEffect")`
    let block_effect_pct = if ex.block_effect != STAT_UNSET {
        100.0 - pv.sum(ModType::Base, ex.block_effect)
    } else {
        raw.block_effect_pct
    };

    // 3. Evade / Deflect (CalcDefence.lua:1530-1635)
    let mut enemy_acc = if raw.enemy_accuracy > 0.0 {
        raw.enemy_accuracy
    } else {
        pob_round(ev.sum(ModType::Base, s.accuracy) * calc_mod(&ev, &[s.accuracy]))
    };
    if ex.enemy_accuracy_distance_penalty != STAT_UNSET
        && pv.flag(ex.enemy_accuracy_distance_penalty)
    {
        let raw_dist = if ex.mult_enemy_distance != STAT_UNSET {
            pv.sum(ModType::Base, ex.mult_enemy_distance)
        } else {
            20.0
        };
        let enemy_dist = f64_clamp(raw_dist, 20.0, 120.0);
        let penalty = 1.0 - ((enemy_dist - 20.0) / 100.0) * (1.0 - 0.1);
        enemy_acc = f64_floor(enemy_acc * penalty);
    }
    let cannot_evade = (s.cannot_evade != STAT_UNSET && pv.flag(s.cannot_evade))
        || (ex.enemy_cannot_be_evaded != STAT_UNSET && ev.flag(ex.enemy_cannot_be_evaded));
    let always_evade = s.always_evade != STAT_UNSET && pv.flag(s.always_evade);

    let (evade_chance, melee_evade, proj_evade, spell_evade, spell_proj_evade) = if cannot_evade {
        (0.0, 0.0, 0.0, 0.0, 0.0)
    } else if always_evade {
        (100.0, 100.0, 100.0, 100.0, 100.0)
    } else {
        let evade_flat = pv.sum(ModType::Base, s.evasion_chance);
        let enemy_hit_m = if ex.enemy_hit_chance != STAT_UNSET {
            calc_mod(&ev, &[ex.enemy_hit_chance])
        } else {
            1.0
        };
        let evade_max = if ex.evade_chance_max != STAT_UNSET {
            pv.max_val(ex.evade_chance_max).unwrap_or(EVADE_CHANCE_CAP)
        } else {
            EVADE_CHANCE_CAP
        };
        let calc_ev = |eva: f64, mods: &[u16]| -> f64 {
            let raw_e = 100.0 - (monster_hit_chance(eva, enemy_acc) - evade_flat) * enemy_hit_m;
            f64_clamp(raw_e * calc_mod(&pv, mods), 0.0, evade_max)
        };
        let mut m_e = calc_ev(pools.melee_evasion, &[s.evasion_chance, s.melee_evade_chance]);
        let mut p_e = calc_ev(pools.projectile_evasion, &[s.evasion_chance, s.projectile_evade_chance]);
        let mut s_e = calc_ev(pools.spell_evasion, &[s.evasion_chance, s.spell_evade_chance]);
        let mut sp_e = calc_ev(
            pools.spell_projectile_evasion,
            &[s.evasion_chance, s.projectile_evade_chance, s.spell_projectile_evade_chance],
        );
        let mut g_e = f64_min(
            f64_max(0.0, 100.0 - (monster_hit_chance(pools.evasion, enemy_acc) - evade_flat) * enemy_hit_m),
            evade_max,
        );
        if m_e == p_e && m_e == s_e && m_e == sp_e {
            g_e = m_e;
        }
        if s.unlucky_evade != STAT_UNSET && pv.flag(s.unlucky_evade) {
            g_e = g_e * g_e * 0.01;
            m_e = m_e * m_e * 0.01;
            p_e = p_e * p_e * 0.01;
            s_e = s_e * s_e * 0.01;
            sp_e = sp_e * sp_e * 0.01;
        }
        (g_e, m_e, p_e, s_e, sp_e)
    };

    let defl_mult = calc_mod(&pv, &[s.deflection_rating]);
    let deflection_rating = f64_max(
        0.0,
        pv.sum(ModType::Base, s.deflection_rating)
            + (pools.evasion * pv.sum(ModType::Base, s.evasion_gain_as_deflection) * 0.01
                + pools.armour * pv.sum(ModType::Base, s.armour_gain_as_deflection) * 0.01)
                * defl_mult,
    );
    let mut defl_chance = if s.always_deflect != STAT_UNSET && pv.flag(s.always_deflect) {
        100.0
    } else {
        deflect_chance(deflection_rating, enemy_acc)
    };
    if s.deflect_is_lucky != STAT_UNSET && pv.flag(s.deflect_is_lucky) {
        let not_d = 1.0 - defl_chance * 0.01;
        defl_chance = (1.0 - not_d * not_d) * 100.0;
    }
    let deflect_effect = f64_clamp(
        DEFAULT_DEFLECT_EFFECT + pv.sum(ModType::Base, s.deflect_effect),
        0.0,
        100.0,
    );

    // 4. Damage shift table (`CalcDefence.lua:2459-2479`)
    let mut damage_shift = [[0.0f64; 5]; 5];
    let mut any_shift_mod = false;
    for src in 0..5 {
        let is_ele = src == 1 || src == 2 || src == 3;
        let mut dest_total = 0.0;
        for dst in 0..5 {
            if src == dst {
                continue;
            }
            let pct = pv.sum_multi(
                ModType::Base,
                &[
                    ex.taken_as[src][dst],
                    ex.hit_taken_as[src][dst],
                    if is_ele { ex.ele_taken_as[dst] } else { STAT_UNSET },
                    if is_ele { ex.ele_hit_taken_as[dst] } else { STAT_UNSET },
                ],
            );
            if pct > 0.0 {
                any_shift_mod = true;
            }
            damage_shift[src][dst] = f64_max(0.0, pct);
            dest_total += damage_shift[src][dst];
        }
        damage_shift[src][src] = f64_max(100.0 - dest_total, 0.0);
    }
    if !any_shift_mod {
        if let Some(ov) = raw.damage_shift_override {
            damage_shift = ov;
        }
    }

    // 5. Effective applied armour & taken multipliers (exact PoB2 Preview `CalcDefence.lua:2624-2645`)
    let mut effective_applied_armour = [0.0f64; 5];
    if let Some(ov) = raw.armour_applies_to_type_override {
        for i in 0..5 {
            effective_applied_armour[i] = pools.armour * (1.0 + pools.armour_defense) * ov[i];
        }
    } else {
        let ele_blocked = ex.armour_does_not_apply_to_ele != STAT_UNSET
            && pv.flag(ex.armour_does_not_apply_to_ele);
        let ele_pct = if !ele_blocked && ex.armour_applies_to_ele_all != STAT_UNSET {
            pv.sum(ModType::Base, ex.armour_applies_to_ele_all)
        } else {
            0.0
        };
        for i in 0..5 {
            let is_ele = i == 1 || i == 2 || i == 3;
            let blocked = ex.armour_does_not_apply_to[i] != STAT_UNSET
                && pv.flag(ex.armour_does_not_apply_to[i]);
            let mut pct = 0.0;
            if !blocked {
                if ex.armour_applies_to[i] != STAT_UNSET {
                    pct = pv.sum(ModType::Base, ex.armour_applies_to[i]);
                } else if i == 0 {
                    pct = 100.0;
                }
            }
            if is_ele {
                pct += ele_pct;
            }
            let mut eff = (pools.armour * pct * 0.01) * (1.0 + pools.armour_defense);
            let eva_blk = ex.evasion_does_not_apply_to[i] != STAT_UNSET
                && pv.flag(ex.evasion_does_not_apply_to[i]);
            if !eva_blk && ex.evasion_applies_to[i] != STAT_UNSET {
                let ep = pv.sum(ModType::Base, ex.evasion_applies_to[i]);
                if ep > 0.0 {
                    eff += f64_max(pools.evasion * ep * 0.01, 0.0);
                }
            }
            let es_blk = ex.es_does_not_apply_to[i] != STAT_UNSET
                && pv.flag(ex.es_does_not_apply_to[i]);
            if !es_blk && ex.es_applies_to[i] != STAT_UNSET {
                let sp = pv.sum(ModType::Base, ex.es_applies_to[i]);
                if sp > 0.0 {
                    eff += f64_max(pools.energy_shield * sp * 0.01, 0.0);
                }
            }
            effective_applied_armour[i] = f64_max(0.0, eff);
        }
    }

    let flat_phys_dr = pv.sum_multi(
        ModType::Base,
        &[s.phys_damage_reduction, s.base_phys_damage_reduction],
    );
    let max_pdr = if s.damage_reduction_max != STAT_UNSET {
        f64_min(
            pv.override_val(s.damage_reduction_max)
                .unwrap_or(raw.phys_damage_reduction_max + pv.sum(ModType::Base, s.damage_reduction_max)),
            90.0,
        )
    } else {
        raw.phys_damage_reduction_max
    };

    let mut resist_taken_hit_multi = [1.0f64; 5];
    let mut after_reduction_taken_multi = [1.0f64; 5];
    let mut taken_hit = [0.0f64; 5];
    let mut total_enemy_damage_in = 0.0;

    // Pre-compute category not-hit chance & enemy crit effect (CalcDefence.lua:2300-2355)
    let cat = raw.damage_category;
    let attack_dodge = if ex.attack_dodge != STAT_UNSET {
        f64_clamp(pv.sum(ModType::Base, ex.attack_dodge), 0.0, 75.0)
    } else {
        0.0
    };
    let spell_dodge = if ex.spell_dodge != STAT_UNSET {
        f64_clamp(pv.sum(ModType::Base, ex.spell_dodge), 0.0, 75.0)
    } else {
        0.0
    };
    let avoid_all = if ex.avoid_all_from_hits != STAT_UNSET {
        f64_clamp(pv.sum(ModType::Base, ex.avoid_all_from_hits), 0.0, AVOID_CHANCE_CAP)
    } else {
        0.0
    };
    let avoid_proj = if ex.avoid_projectiles != STAT_UNSET {
        f64_clamp(pv.sum(ModType::Base, ex.avoid_projectiles), 0.0, AVOID_CHANCE_CAP)
    } else {
        0.0
    };
    let mut avoid_type = [0.0f64; 5];
    let mut specific_type_avoidance = false;
    for i in 0..5 {
        if ex.avoid_type_dmg[i] != STAT_UNSET {
            avoid_type[i] = f64_max(0.0, pv.sum(ModType::Base, ex.avoid_type_dmg[i]));
            if avoid_type[i] > 0.0 {
                specific_type_avoidance = true;
            }
        }
    }
    let proj_avoid_for_nothit = if specific_type_avoidance { 0.0 } else { avoid_proj };
    let melee_nh = 100.0 - (1.0 - melee_evade * 0.01) * (1.0 - attack_dodge * 0.01) * (1.0 - avoid_all * 0.01) * 100.0;
    let proj_nh = 100.0 - (1.0 - proj_evade * 0.01) * (1.0 - attack_dodge * 0.01) * (1.0 - avoid_all * 0.01) * (1.0 - proj_avoid_for_nothit * 0.01) * 100.0;
    let spell_nh = 100.0 - (1.0 - spell_evade * 0.01) * (1.0 - spell_dodge * 0.01) * (1.0 - avoid_all * 0.01) * 100.0;
    let spell_proj_nh = 100.0 - (1.0 - spell_proj_evade * 0.01) * (1.0 - spell_dodge * 0.01) * (1.0 - avoid_all * 0.01) * (1.0 - proj_avoid_for_nothit * 0.01) * 100.0;
    let mut cfg_not_hit = match cat {
        DamageCategory::Melee => melee_nh,
        DamageCategory::Projectile => proj_nh,
        DamageCategory::Spell => spell_nh,
        DamageCategory::SpellProjectile => spell_proj_nh,
        DamageCategory::Untyped => avoid_all,
        DamageCategory::Average => (melee_nh + proj_nh + spell_nh + spell_proj_nh) * 0.25,
        DamageCategory::DamageOverTime => 0.0,
    };
    let mut cfg_evade = match cat {
        DamageCategory::Melee => melee_evade,
        DamageCategory::Projectile => proj_evade,
        DamageCategory::Spell => spell_evade,
        DamageCategory::SpellProjectile => spell_proj_evade,
        DamageCategory::Average => (melee_evade + proj_evade + spell_nh + spell_proj_nh) * 0.25,
        DamageCategory::Untyped | DamageCategory::DamageOverTime => 0.0,
    };
    if raw.ehp_unlucky_worst_of > 1 {
        cfg_not_hit = cfg_not_hit * cfg_not_hit * 0.01;
        cfg_evade = cfg_evade * cfg_evade * 0.01;
        if raw.ehp_unlucky_worst_of == 4 {
            cfg_not_hit = cfg_not_hit * cfg_not_hit * 0.01;
            cfg_evade = cfg_evade * cfg_evade * 0.01;
        }
    }
    let not_hit_pct = f64_clamp(cfg_not_hit, 0.0, 99.9);

    // EnemyCritEffect (CalcDefence.lua:2345-2355) — used to recover pre-crit totalEnemyDamageIn!
    let mut enemy_cc = if ex.enemy_never_crit != STAT_UNSET && ev.flag(ex.enemy_never_crit) {
        0.0
    } else if ex.enemy_always_crit != STAT_UNSET && ev.flag(ex.enemy_always_crit) {
        100.0
    } else {
        let base_cc = if ex.enemy_crit_chance_ov != STAT_UNSET {
            pv.override_val(ex.enemy_crit_chance_ov).unwrap_or(raw.enemy_crit_chance)
        } else {
            raw.enemy_crit_chance
        };
        let cc_inc = (if ex.enemy_crit_chance_inc != STAT_UNSET {
            pv.sum(ModType::Inc, ex.enemy_crit_chance_inc)
        } else {
            0.0
        }) + ev.sum(ModType::Inc, s.crit_chance);
        f64_clamp(base_cc * (1.0 + cc_inc * 0.01) * (1.0 - cfg_evade * 0.01), 0.0, 100.0)
    };
    if ex.enemy_unlucky_crit != STAT_UNSET && pv.flag(ex.enemy_unlucky_crit) {
        enemy_cc = enemy_cc * enemy_cc * 0.01;
    }
    let crit_extra_dr = if ex.crit_extra_dr != STAT_UNSET {
        pv.sum(ModType::Base, ex.crit_extra_dr)
    } else {
        0.0
    };
    let enemy_crit_dmg = f64_max(
        (raw.enemy_crit_damage_pct + ev.sum(ModType::Base, s.crit_multiplier))
            * calc_mod(&ev, &[s.crit_multiplier]),
        0.0,
    );
    let enemy_crit_effect =
        1.0 + enemy_cc * 0.01 * (enemy_crit_dmg * 0.01) * (1.0 - crit_extra_dr * 0.01);

    // Enemy damage after shift (Chaos Inoculation makes incoming Chaos damage 0!)
    let mut post_shift_dmg = [0.0f64; 5];
    for src in 0..5 {
        let ed = raw.enemy_damage[src];
        let edm = f64_max(raw.enemy_damage_mult[src], 1e-6);
        // `raw.enemy_damage[i]` is PoB2's post-crit, post-mult `EnemyDamage`; recover raw input sum!
        total_enemy_damage_in += ed / (edm * f64_max(enemy_crit_effect, 1e-6));
        for dst in 0..5 {
            if dst == DamageType::Chaos as usize && pools.chaos_inoculation {
                continue;
            }
            post_shift_dmg[dst] += ed * damage_shift[src][dst] * 0.01;
        }
    }

    for i in 0..5 {
        if i == DamageType::Chaos as usize && pools.chaos_inoculation {
            resist_taken_hit_multi[i] = 0.0;
            after_reduction_taken_multi[i] = 0.0;
            taken_hit[i] = 0.0;
            continue;
        }
        let is_ele = i == 1 || i == 2 || i == 3;
        let res_m = if i == 0 {
            1.0
        } else {
            f64_max(0.0, 1.0 - (resist[i] - raw.enemy_pen[i]) * 0.01)
        };
        resist_taken_hit_multi[i] = res_m;

        // Compute taken multi directly from player_db if raw.after_reduction_taken_multi is default 1.0
        let t_inc = pv.sum_multi(
            ModType::Inc,
            &[
                ex.dmg_taken,
                ex.hit_dmg_taken,
                ex.dmg_taken_type[i],
                if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
            ],
        );
        let t_more = pv.more_multi(&[
            ex.dmg_taken,
            ex.hit_dmg_taken,
            ex.dmg_taken_type[i],
            if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
        ]);
        let computed_taken_m = f64_max(0.0, 1.0 + t_inc * 0.01) * t_more;
        let after_m = if (raw.after_reduction_taken_multi[i] - 1.0).abs() > 1e-9 {
            raw.after_reduction_taken_multi[i]
        } else {
            computed_taken_m
        };
        after_reduction_taken_multi[i] = after_m;

        let fdr = if i == 0 { flat_phys_dr } else { 0.0 };
        let arm_dr = armour_reduction_f(effective_applied_armour[i], post_shift_dmg[i]);
        let dr = f64_clamp(arm_dr + fdr - raw.enemy_overwhelm[i], 0.0, max_pdr);
        let dr_m = 1.0 - dr * 0.01;
        taken_hit[i] = f64_max(0.0, (post_shift_dmg[i] * dr_m * res_m + raw.taken_flat[i]) * after_m * (1.0 - raw.vaal_arctic_armour_mitigation));
    }

    // 6. TotalHitPool & TotalPool per type (CalcDefence.lua:3320-3345)
    let mut total_hit_pool = [0.0f64; 5];
    let mut total_pool = [0.0f64; 5];
    let mom_f = pools.mom_fraction;
    let life_recoverable = f64_max(1.0, pools.life - raw.life_reserved);
    let mana_unreserved = f64_max(0.0, pools.mana - raw.mana_reserved);
    let es_cap = pools.es_recovery_cap;
    let life_loss_prev_pct = if ex.life_loss_prevented != STAT_UNSET {
        f64_clamp(pv.sum(ModType::Base, ex.life_loss_prevented), 0.0, 99.0)
    } else {
        0.0
    };
    let life_loss_below_half_pct = if ex.life_loss_below_half_prevented != STAT_UNSET {
        f64_clamp(pv.sum(ModType::Base, ex.life_loss_below_half_prevented), 0.0, 99.0)
    } else {
        0.0
    };
    let life_loss_prev_total = life_loss_prev_pct + life_loss_below_half_pct;
    let eff_life_pool = if life_loss_prev_total > 0.0 {
        let half = pools.life * 0.5;
        let over = f64_max(life_recoverable - half, 0.0) / (1.0 - life_loss_prev_pct * 0.01);
        let under = f64_max(f64_min(life_recoverable, half), 0.0)
            / (1.0 - life_loss_below_half_pct * 0.01)
            / (1.0 - life_loss_prev_pct * 0.01);
        over + under
    } else {
        life_recoverable
    };
    // Update player_stats with freshly computed Armour/Evasion/ES/Ward before querying AegisValue/ElementalAegisValue!
    let life_id = env.stats.life;
    let mana_id = env.stats.mana;
    let es_id = env.stats.energy_shield;
    let ward_id = env.stats.ward;
    let spirit_id = env.stats.spirit;
    let armour_id = env.stats.armour;
    let evasion_id = env.stats.evasion;
    let block_id = env.extra.block_chance_stat;
    let spell_block_id = env.extra.spell_block_chance_stat;
    env.set_player_stat(life_id, pools.life);
    env.set_player_stat(mana_id, pools.mana);
    env.set_player_stat(es_id, pools.energy_shield);
    env.set_player_stat(ward_id, pools.ward);
    env.set_player_stat(spirit_id, pools.spirit);
    env.set_player_stat(armour_id, pools.armour);
    env.set_player_stat(evasion_id, pools.evasion);
    env.set_player_stat(block_id, block_chance);
    env.set_player_stat(spell_block_id, spell_block_chance);
    let pv = env.player_view();
    let ev = env.enemy_view();
    let _s = &env.stats;
    let ex = &env.extra;
    let raw = &env.raw;
    let eternal_life = ex.eternal_life != STAT_UNSET && pv.flag(ex.eternal_life);
    let mana_first_hit = ex.mana_first_hit != STAT_UNSET && pv.flag(ex.mana_first_hit);
    let harmony_within = mana_first_hit && mana_unreserved > life_recoverable;
    let shared_aegis = if ex.aegis_value != STAT_UNSET {
        f64_max(
            pv.sum(ModType::Base, ex.aegis_value),
            pv.max_val(ex.aegis_value).unwrap_or(0.0),
        )
    } else {
        0.0
    };
    let shared_ele_aegis = if ex.ele_aegis_value != STAT_UNSET {
        f64_max(
            pv.sum(ModType::Base, ex.ele_aegis_value),
            pv.max_val(ex.ele_aegis_value).unwrap_or(0.0),
        )
    } else {
        0.0
    };
    for i in 0..5 {
        let es_bp = f64_clamp(raw.es_bypass[i] * 0.01, 0.0, 1.0);
        let chaos_es_mult = if i == DamageType::Chaos as usize && !pools.chaos_not_double_es {
            2.0
        } else {
            1.0
        };
        let mom_eff_life = if harmony_within {
            eff_life_pool + mana_unreserved
        } else if mom_f > 0.0 && mana_unreserved > 0.0 {
            let max_mana_used = eff_life_pool * mom_f / f64_max(1.0 - mom_f, 1e-6);
            eff_life_pool + f64_min(mana_unreserved, max_mana_used)
        } else {
            eff_life_pool
        };
        let mut hp = mom_eff_life;
        if eternal_life {
            hp += es_cap / f64_max(1.0 - es_bp, 1e-6) / chaos_es_mult;
        } else if es_bp < 1.0 {
            if es_bp > 0.0 {
                let pool_prot = es_cap / (1.0 - es_bp) * es_bp / chaos_es_mult;
                hp = f64_max(hp - pool_prot, 0.0) + f64_min(hp, pool_prot) / es_bp;
            } else {
                hp += es_cap / chaos_es_mult;
            }
        }
        let is_ele = i == 1 || i == 2 || i == 3;
        let aegis_pool = shared_aegis + if is_ele { shared_ele_aegis } else { 0.0 };
        total_hit_pool[i] = hp + aegis_pool;
        total_pool[i] = hp + aegis_pool + pools.ward;
    }

    // 7. MaximumHitTaken (CalcDefence.lua:3827-3994)
    let mut max_hit = [0.0f64; 5];
    let va_keep = 1.0 - raw.vaal_arctic_armour_mitigation;
    for dt_idx in 0..5 {
        let mut part_min = f64::INFINITY;
        let mut use_smoothing = false;
        for conv_idx in 0..5 {
            let pct = damage_shift[dt_idx][conv_idx];
            let t_flat = raw.taken_flat[conv_idx];
            if pct <= 0.0 && t_flat == 0.0 {
                continue;
            }
            let fdr = if conv_idx == 0 { flat_phys_dr } else { 0.0 };
            let m_part = solve_single_part_max_hit(
                total_hit_pool[conv_idx],
                pct * 0.01,
                resist_taken_hit_multi[conv_idx],
                after_reduction_taken_multi[conv_idx] * va_keep,
                t_flat,
                effective_applied_armour[conv_idx],
                fdr,
                max_pdr,
                raw.enemy_overwhelm[conv_idx],
            );
            if m_part < part_min {
                part_min = m_part;
            }
            if pct > 0.0 && (pct - 100.0).abs() > 1e-6 {
                use_smoothing = true;
            }
        }
        let ed_mult = f64_max(raw.enemy_damage_mult[dt_idx], 1e-6);
        let final_mh = if !part_min.is_finite() {
            f64::INFINITY
        } else if use_smoothing {
            // Exact 8-pass conversion smoothing loop from CalcDefence.lua:3894-3925
            let mut pass_dmg = part_min;
            let mut prev_ok: Option<f64> = None;
            for n in 0..MAX_HIT_SMOOTHING_PASSES {
                let mut part_taken = [0.0f64; 5];
                for c_idx in 0..5 {
                    let pct = damage_shift[dt_idx][c_idx];
                    if pct <= 0.0 {
                        continue;
                    }
                    let inc = pass_dmg * pct * 0.01;
                    let fdr = if c_idx == 0 { flat_phys_dr } else { 0.0 };
                    let adr = armour_reduction_f(effective_applied_armour[c_idx], inc);
                    let dr = f64_clamp(adr + fdr - raw.enemy_overwhelm[c_idx], 0.0, max_pdr);
                    part_taken[c_idx] = f64_max(
                        0.0,
                        (inc * (1.0 - dr * 0.01) * resist_taken_hit_multi[c_idx] + raw.taken_flat[c_idx])
                            * after_reduction_taken_multi[c_idx]
                            * va_keep,
                    );
                }
                let mut p_state = [eff_life_pool, pools.mana, pools.energy_shield, pools.ward];
                let (overkill, rem) = reduce_pools_once(
                    &mut p_state,
                    &part_taken,
                    &raw.es_bypass,
                    mom_f,
                    !pools.chaos_not_double_es,
                );
                let pass_ok = overkill - rem;
                let mut pass_ratio = 0.0;
                for c_idx in 0..5 {
                    if part_taken[c_idx] > 0.0 && total_hit_pool[c_idx] > 0.0 {
                        let r = (pass_ok + total_hit_pool[c_idx]) / total_hit_pool[c_idx];
                        if r > pass_ratio {
                            pass_ratio = r;
                        }
                    }
                }
                if pass_ratio <= 0.0 {
                    pass_ratio = 1.0;
                }
                let mut step_size = 1.0;
                if n > 0 {
                    if let Some(prev) = prev_ok {
                        if prev != 0.0 && prev.is_finite() {
                            step_size = f64_min(f64_abs((pass_ok - prev) / prev), 2.0);
                        }
                    }
                }
                let step_adj = if step_size > 1.0 {
                    -pass_ok / step_size
                } else if n > 0 {
                    -pass_ok * step_size
                } else {
                    0.0
                };
                prev_ok = Some(pass_ok);
                pass_dmg = f64_max(0.0, (pass_dmg + step_adj) / f64_sqrt(pass_ratio));
                if pass_ok < 1.0 && pass_ok > -1.0 {
                    break;
                }
            }
            pob_round(pass_dmg / ed_mult)
        } else {
            pob_round(part_min / ed_mult)
        };
        max_hit[dt_idx] = final_mh;
    }

    let mut min_mh = f64::INFINITY;
    let mut second_min_mh = f64::INFINITY;
    for &mh in &max_hit {
        if mh < min_mh {
            second_min_mh = min_mh;
            min_mh = mh;
        } else if mh < second_min_mh {
            second_min_mh = mh;
        }
    }

    // 8. TotalEHP — exact PoB2 Preview `CalcDefence.lua:3365-3545`!
    let blk_for_ehp = match cat {
        DamageCategory::Average => (eff_block_chance + eff_spell_block_chance) * 0.005,
        DamageCategory::Spell | DamageCategory::SpellProjectile => eff_spell_block_chance * 0.01,
        _ => eff_block_chance * 0.01,
    };
    let blk_effect = 1.0 - blk_for_ehp * (block_effect_pct * 0.01);

    let suppress_base = if ex.cannot_be_suppressed != STAT_UNSET && ev.flag(ex.cannot_be_suppressed)
    {
        0.0
    } else if ex.spell_suppression_chance != STAT_UNSET {
        f64_min(
            pv.override_val(ex.spell_suppression_chance)
                .unwrap_or_else(|| pv.sum(ModType::Base, ex.spell_suppression_chance)),
            SUPPRESSION_CHANCE_CAP,
        )
    } else {
        0.0
    };
    let eff_suppress_pct = apply_luck_view(
        &pv,
        f64_max(suppress_base, 0.0),
        ex.suppress_is_lucky,
        ex.suppress_is_unlucky,
        raw.ehp_unlucky_worst_of,
    );
    let suppress_eff_pct = if ex.spell_suppression_effect != STAT_UNSET {
        f64_max(DEFAULT_SUPPRESSION_EFFECT + pv.sum(ModType::Base, ex.spell_suppression_effect), 0.0)
    } else {
        DEFAULT_SUPPRESSION_EFFECT
    };
    let mut suppress_ch = match cat {
        DamageCategory::Spell | DamageCategory::SpellProjectile | DamageCategory::Average => {
            eff_suppress_pct * 0.01
        }
        _ => 0.0,
    };
    let suppression_effect = if suppress_ch < 1.0 {
        if cat == DamageCategory::Average {
            suppress_ch *= 0.5;
        }
        1.0 - suppress_ch * (suppress_eff_pct * 0.01)
    } else {
        if cat == DamageCategory::Average {
            suppress_ch = 0.5;
        }
        1.0
    };
    let eff_defl_multi = if defl_chance < 100.0 {
        1.0 - defl_chance * deflect_effect / 10_000.0
    } else {
        1.0
    };

    // On-block & on-suppress recovery per hit
    let mut life_when_hit = 0.0;
    let mut mana_when_hit = 0.0;
    let mut es_when_hit = 0.0;
    let mut ward_when_hit = 0.0;
    if !raw.disable_ehp_gain_on_block {
        let can_gain_l = ex.cannot_gain_life == STAT_UNSET || !pv.flag(ex.cannot_gain_life);
        let lob = if can_gain_l && ex.life_on_block != STAT_UNSET {
            pv.sum(ModType::Base, ex.life_on_block)
        } else {
            0.0
        };
        let los = if can_gain_l && ex.life_on_suppress != STAT_UNSET {
            pv.sum(ModType::Base, ex.life_on_suppress)
        } else {
            0.0
        };
        let mob = if ex.mana_on_block != STAT_UNSET {
            pv.sum(ModType::Base, ex.mana_on_block)
        } else {
            0.0
        };
        let esob = if ex.es_on_block != STAT_UNSET {
            pv.sum(ModType::Base, ex.es_on_block)
        } else {
            0.0
        };
        let esosb = if ex.es_on_spell_block != STAT_UNSET {
            pv.sum(ModType::Base, ex.es_on_spell_block)
        } else {
            0.0
        };
        let esos = if ex.es_on_suppress != STAT_UNSET {
            pv.sum(ModType::Base, ex.es_on_suppress)
        } else {
            0.0
        };
        let wob = if ex.ward_on_block != STAT_UNSET {
            pv.sum(ModType::Base, ex.ward_on_block)
        } else {
            0.0
        };
        life_when_hit = lob * blk_for_ehp + los * suppress_ch;
        mana_when_hit = mob * blk_for_ehp;
        es_when_hit = esob * blk_for_ehp + esos * suppress_ch;
        if cat == DamageCategory::Spell || cat == DamageCategory::SpellProjectile {
            es_when_hit += esosb * blk_for_ehp;
        } else if cat == DamageCategory::Average {
            es_when_hit += esosb * 0.5 * blk_for_ehp;
        }
        ward_when_hit = wob * blk_for_ehp;
    }
    let gain_when_hit =
        life_when_hit != 0.0 || mana_when_hit != 0.0 || es_when_hit != 0.0 || ward_when_hit != 0.0;

    // Specific type avoidance + projectile avoidance
    let extra_avoid = match cat {
        DamageCategory::Projectile | DamageCategory::SpellProjectile => avoid_proj,
        DamageCategory::Average => avoid_proj * 0.5,
        _ => 0.0,
    };
    let mut mit_taken = [0.0f64; 5];
    let mut avg_avoid = 0.0;
    let mut mit_es_bypass = raw.es_bypass;
    let blocked_no_bypass = ex.blocked_damage_doesnt_bypass_es != STAT_UNSET
        && pv.flag(ex.blocked_damage_doesnt_bypass_es);
    for i in 0..5 {
        if blocked_no_bypass && raw.es_bypass[i] < 100.0 && i != DamageType::Chaos as usize {
            mit_es_bypass[i] = raw.es_bypass[i] * (1.0 - blk_for_ehp);
        }
        let mut av = 0.0;
        if specific_type_avoidance {
            av = f64_min(avoid_type[i] + extra_avoid, AVOID_CHANCE_CAP);
            if raw.ehp_unlucky_worst_of > 1 {
                av = av * av * 0.01;
                if raw.ehp_unlucky_worst_of == 4 {
                    av = av * av * 0.01;
                }
            }
            avg_avoid += av;
        }
        mit_taken[i] = taken_hit[i] * blk_effect * suppression_effect * eff_defl_multi * (1.0 - av * 0.01);
    }
    avg_avoid *= 0.2;
    let cfg_dmg_chance = 100.0 * blk_effect * suppression_effect * eff_defl_multi * (1.0 - avg_avoid * 0.01);

    let mut any_recoup = if ex.recoup_all_life != STAT_UNSET {
        pv.sum(ModType::Base, ex.recoup_all_life)
    } else {
        0.0
    };
    if ex.recoup_all_mana != STAT_UNSET {
        any_recoup += pv.sum(ModType::Base, ex.recoup_all_mana);
    }
    if ex.recoup_all_es != STAT_UNSET {
        any_recoup += pv.sum(ModType::Base, ex.recoup_all_es);
    }
    for i in 0..5 {
        if ex.recoup_type_life[i] != STAT_UNSET {
            any_recoup += pv.sum(ModType::Base, ex.recoup_type_life[i]);
        }
    }

    let chaos_double = !pools.chaos_not_double_es;
    let base_sim = EhpSimParams {
        life_max: pools.life,
        life_recoverable,
        mana_unreserved,
        es_cap,
        ward_max: pools.ward,
        aegis_max: shared_aegis,
        ele_aegis_max: shared_ele_aegis,
        eternal_life,
        mana_first_hit,
        es_bypass: raw.es_bypass,
        mom_frac: mom_f,
        chaos_double_es: chaos_double,
        life_loss_prevented_pct: life_loss_prev_pct,
        life_loss_below_half_pct: life_loss_below_half_pct,
        gain_when_hit: false,
        life_when_hit: 0.0,
        mana_when_hit: 0.0,
        es_when_hit: 0.0,
        ward_when_hit: 0.0,
        limit_speedup: life_loss_prev_total > 0.0,
    };
    let mut iters1 = 0u32;
    let n_dmg_hits = number_of_hits_to_die_pob(&base_sim, &taken_hit, 1.0, &mut iters1);
    let mit_sim = EhpSimParams {
        es_bypass: mit_es_bypass,
        gain_when_hit,
        life_when_hit,
        mana_when_hit,
        es_when_hit,
        ward_when_hit,
        limit_speedup: any_recoup > 0.0 || life_loss_prev_total > 0.0 || gain_when_hit,
        ..base_sim
    };
    let mut iters2 = 0u32;
    let n_mit_hits = if (cfg_dmg_chance - 100.0).abs() > 1e-9 || mit_sim.limit_speedup {
        number_of_hits_to_die_pob(&mit_sim, &mit_taken, 1.0, &mut iters2)
    } else {
        n_dmg_hits
    };
    let total_num_hits = n_mit_hits / f64_max(0.001, 1.0 - not_hit_pct * 0.01);
    let total_ehp = total_num_hits * total_enemy_damage_in;

    // 9. Update scratch player_stats so PercentStat tags (like Base 4% ManaRegen!) see fresh pools!
    let life_id = env.stats.life;
    let mana_id = env.stats.mana;
    let es_id = env.stats.energy_shield;
    let ward_id = env.stats.ward;
    let spirit_id = env.stats.spirit;
    let armour_id = env.stats.armour;
    let evasion_id = env.stats.evasion;
    let block_id = env.extra.block_chance_stat;
    let spell_block_id = env.extra.spell_block_chance_stat;
    env.set_player_stat(life_id, pools.life);
    env.set_player_stat(mana_id, pools.mana);
    env.set_player_stat(es_id, pools.energy_shield);
    env.set_player_stat(ward_id, pools.ward);
    env.set_player_stat(spirit_id, pools.spirit);
    env.set_player_stat(armour_id, pools.armour);
    env.set_player_stat(evasion_id, pools.evasion);
    env.set_player_stat(block_id, block_chance);
    env.set_player_stat(spell_block_id, spell_block_chance);

    // 10. Regen recovery (CalcDefence.lua:1750-1796)
    let pv2 = env.player_view();
    let s = &env.stats;
    let ex = &env.extra;
    let compute_regen = |pool: f64,
                         regen_stat: u16,
                         regen_pct_stat: u16,
                         rec_rate_a: u16,
                         rec_rate_b: u16,
                         degen_stat: u16,
                         degen_pct_stat: u16,
                         rec_stat: u16,
                         overflow_stat: u16,
                         no_regen: u16,
                         cannot_gain: u16,
                         unaffected: u16|
     -> (f64, f64) {
        let disabled = (no_regen != STAT_UNSET && pv2.flag(no_regen))
            || (cannot_gain != STAT_UNSET && pv2.flag(cannot_gain));
        let (inc, more) = calc_mods(&pv2, &[regen_stat, rec_rate_a, rec_rate_b]);
        let recovery_rate_mod = f64_max(0.0, calc_mod(&pv2, &[rec_rate_a, rec_rate_b]));
        let regen_rate = if disabled {
            0.0
        } else {
            let base_r = pv2.sum(ModType::Base, regen_stat)
                + pool * pv2.sum(ModType::Base, regen_pct_stat) * 0.01;
            round_to(base_r * f64_max(0.0, inc) * more, 1)
        };
        let base_d = pv2.sum(ModType::Base, degen_stat)
            + pool * pv2.sum(ModType::Base, degen_pct_stat) * 0.01;
        let degen_rate = if base_d > 0.0 {
            base_d * calc_mod(&pv2, &[degen_stat])
        } else {
            0.0
        };
        let recovery_rate = pv2.sum(ModType::Base, rec_stat) * recovery_rate_mod;
        let overflow = pv2.sum(ModType::Base, overflow_stat);
        let unaf = unaffected != STAT_UNSET && pv2.flag(unaffected);
        let total = (if unaf { 0.0 } else { regen_rate }) - degen_rate + recovery_rate + overflow;
        (total, recovery_rate)
    };

    let (mut life_regen_rec, life_rec_only) = compute_regen(
        pools.life,
        s.life_regen,
        ex.life_regen_pct,
        ex.life_recovery_rate,
        STAT_UNSET,
        ex.life_degen,
        ex.life_degen_pct,
        ex.life_recovery,
        ex.overflow_life_recovery,
        ex.no_life_regen,
        ex.cannot_gain_life,
        ex.unaffected_life_regen,
    );
    let mut zo_overflow_es = 0.0;
    if ex.zealots_oath != STAT_UNSET && pv2.flag(ex.zealots_oath) && life_regen_rec > 0.0 {
        zo_overflow_es = life_regen_rec - life_rec_only;
        life_regen_rec = 0.0;
    }
    let (mana_regen_rec, _) = compute_regen(
        pools.mana,
        s.mana_regen,
        ex.mana_regen_pct,
        s.mana_recovery_rate,
        s.mana_regen_rate,
        ex.mana_degen,
        ex.mana_degen_pct,
        ex.mana_recovery,
        ex.overflow_mana_recovery,
        ex.no_mana_regen,
        ex.cannot_gain_mana,
        ex.unaffected_mana_regen,
    );
    let (mut es_regen_rec, _) = compute_regen(
        pools.energy_shield,
        s.es_regen,
        ex.es_regen_pct,
        ex.es_recovery_rate,
        STAT_UNSET,
        ex.es_degen,
        ex.es_degen_pct,
        ex.es_recovery,
        ex.overflow_es_recovery,
        ex.no_es_regen,
        ex.cannot_gain_es,
        ex.unaffected_es_regen,
    );
    es_regen_rec += zo_overflow_es;

    // Delayed-hit stagger (e.g. Chronomancer Phased Form: `DelayedHit` BASE 0.3 with PriorHit tag)
    // and DoT stagger (`LifeLossPrevented`). Mirrors lua/engine_bridge.lua stagger detection.
    let mut delayed_hit_pct = 0.0;
    if ex.delayed_hit != STAT_UNSET {
        let (_, dmods) = env.player_db.bucket_slice(ex.delayed_hit);
        for m in dmods {
            if m.kind() == ModType::Base
                && !env.raw.skip_player_source_ids.contains(&m.source_id)
            {
                delayed_hit_pct += m.value * 100.0;
            }
        }
        delayed_hit_pct = f64_clamp(delayed_hit_pct, 0.0, 75.0);
    }
    let (stagger_delay_pct, stagger_is_dot) = if delayed_hit_pct > 0.0 && delayed_hit_pct >= life_loss_prev_total {
        (delayed_hit_pct, false)
    } else if life_loss_prev_total > 0.0 {
        (f64_clamp(life_loss_prev_total, 0.0, 75.0), true)
    } else {
        (0.0, false)
    };

    // Post-hit conditional state evaluation (mirrors lua/engine_bridge.lua `afterAHit`):
    // flips BeenHitRecently + DeflectedRecently so Hyrri's Ire, Careful Consideration,
    // Vow of Naoma, and Bait and Switch cannot keep permanent pre-hit stats in Rust search.
    let mut evasion_after_hit = 1.0;
    let mut damage_taken_after_hit = 1.0;
    let mut deflect_after_hit = -1.0;
    {
        let hit_id = env.cond_been_hit_recently.map(|i| i as usize);
        let defl_id = env.cond_deflected_recently.map(|i| i as usize);
        let has_hit_id = hit_id.is_some_and(|i| i < env.ctx.player_conditions.len());
        let has_defl_id = defl_id.is_some_and(|i| i < env.ctx.player_conditions.len());
        if has_hit_id || has_defl_id {
            let old_hit = hit_id
                .filter(|&i| i < env.ctx.player_conditions.len())
                .map(|i| env.ctx.player_conditions[i])
                .unwrap_or(true);
            let old_defl = defl_id
                .filter(|&i| i < env.ctx.player_conditions.len())
                .map(|i| env.ctx.player_conditions[i])
                .unwrap_or(true);
            if !old_hit || !old_defl {
                let (ev_before, taken_before, always_before, ev_to_defl, defl_mult_b, defl_lucky) = {
                    let pvb = env.player_view();
                    let sb = &env.stats;
                    let exb = &env.extra;
                    let ev_m = calc_mod(&pvb, &[sb.evasion, sb.armour_and_evasion, sb.defences]);
                    let tk_inc = pvb.sum_multi(ModType::Inc, &[exb.dmg_taken, exb.hit_dmg_taken]);
                    let tk_more = pvb.more_multi(&[exb.dmg_taken, exb.hit_dmg_taken]);
                    let tk_m = f64_max(0.0, 1.0 + tk_inc * 0.01) * tk_more;
                    let alw = sb.always_deflect != STAT_UNSET && pvb.flag(sb.always_deflect);
                    let e2d = pvb.sum(ModType::Base, sb.evasion_gain_as_deflection);
                    let dm = calc_mod(&pvb, &[sb.deflection_rating]);
                    let dl = sb.deflect_is_lucky != STAT_UNSET && pvb.flag(sb.deflect_is_lucky);
                    (ev_m, tk_m, alw, e2d, dm, dl)
                };
                if let Some(hi) = hit_id {
                    if hi < env.ctx.player_conditions.len() && !old_hit {
                        env.ctx.player_conditions[hi] = true;
                    }
                }
                if let Some(di) = defl_id {
                    if di < env.ctx.player_conditions.len() && !old_defl && (always_before || defl_chance > 0.0) {
                        env.ctx.player_conditions[di] = true;
                    }
                }
                let (ev_after, taken_after, always_after) = {
                    let pva = env.player_view();
                    let sa = &env.stats;
                    let exa = &env.extra;
                    let ev_m = calc_mod(&pva, &[sa.evasion, sa.armour_and_evasion, sa.defences]);
                    let tk_inc = pva.sum_multi(ModType::Inc, &[exa.dmg_taken, exa.hit_dmg_taken]);
                    let tk_more = pva.more_multi(&[exa.dmg_taken, exa.hit_dmg_taken]);
                    let tk_m = f64_max(0.0, 1.0 + tk_inc * 0.01) * tk_more;
                    let alw = sa.always_deflect != STAT_UNSET && pva.flag(sa.always_deflect);
                    (ev_m, tk_m, alw)
                };
                if let Some(hi) = hit_id {
                    if hi < env.ctx.player_conditions.len() {
                        env.ctx.player_conditions[hi] = old_hit;
                    }
                }
                if let Some(di) = defl_id {
                    if di < env.ctx.player_conditions.len() {
                        env.ctx.player_conditions[di] = old_defl;
                    }
                }
                if ev_before > 0.0 {
                    evasion_after_hit = ev_after / ev_before;
                }
                if taken_before > 0.0 {
                    damage_taken_after_hit = taken_after / taken_before;
                }
                let lost_defl = pools.evasion * (1.0 - evasion_after_hit) * ev_to_defl * 0.01;
                if always_before && !always_after && defl_chance >= 100.0 {
                    let baked_mult = f64_max(0.05, 1.0 - deflect_effect * 0.01);
                    damage_taken_after_hit /= baked_mult;
                    let rating_after = f64_max(0.0, deflection_rating - lost_defl * defl_mult_b);
                    let mut d_after = deflect_chance(rating_after, enemy_acc);
                    if defl_lucky {
                        let nd = 1.0 - d_after * 0.01;
                        d_after = (1.0 - nd * nd) * 100.0;
                    }
                    deflect_after_hit = d_after;
                } else if lost_defl.abs() > 1e-9 && defl_chance > 0.0 && defl_chance < 100.0 {
                    let rating_after = f64_max(0.0, deflection_rating - lost_defl * defl_mult_b);
                    let d_before = deflect_chance(deflection_rating, enemy_acc);
                    let d_after = deflect_chance(rating_after, enemy_acc);
                    deflect_after_hit = if d_before > 0.0 {
                        defl_chance * d_after / d_before
                    } else {
                        0.0
                    };
                }
            }
        }
    }

    DefenceOutputs {
        pools,
        evade_chance,
        melee_evade_chance: melee_evade,
        projectile_evade_chance: proj_evade,
        spell_evade_chance: spell_evade,
        spell_projectile_evade_chance: spell_proj_evade,
        deflection_rating,
        deflect_chance: defl_chance,
        deflect_effect,
        block_chance,
        block_chance_max: blk_max,
        spell_block_chance,
        spell_block_chance_max: sblk_max,
        effective_block_chance: eff_block_chance,
        effective_spell_block_chance: eff_spell_block_chance,
        resist,
        resist_total,
        resist_overcap,
        resist_max,
        damage_shift,
        effective_applied_armour,
        flat_phys_dr,
        resist_taken_hit_multi,
        after_reduction_taken_multi,
        taken_hit,
        total_enemy_damage_in,
        total_hit_pool,
        total_pool,
        configured_not_hit_chance: not_hit_pct,
        configured_damage_chance: cfg_dmg_chance,
        number_of_damaging_hits: n_dmg_hits,
        number_of_mitigated_hits: n_mit_hits,
        total_number_of_hits: total_num_hits,
        max_hit,
        second_min_max_hit: second_min_mh,
        total_ehp,
        life_regen_recovery: life_regen_rec,
        mana_regen_recovery: mana_regen_rec,
        es_regen_recovery: es_regen_rec,
        stagger_delay_pct,
        stagger_is_dot,
        evasion_after_hit,
        damage_taken_after_hit,
        deflect_after_hit,
    }
}
