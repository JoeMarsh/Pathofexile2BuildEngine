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

use crate::calc_setup::{CalcEnv, ExtraStats, RawEnvInputs};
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
pub const MAX_HIT_SMOOTHING_PASSES: usize = 8;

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
    pub ward: f64,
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
    let gear_base = [raw.gear_armour, raw.gear_evasion, raw.gear_es, raw.gear_ward, 0.0, 0.0];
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

    for src in 0..6 {
        let is_defence = src < 4;
        let g_src = if src == 4 || src == 5 {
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
                    if dst < 4 {
                        extra_gear[dst] += gear_base[src] * frac;
                    } else {
                        extra_global[dst] += gear_base[src] * frac;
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

    // Defences (0=Armour, 1=Evasion, 2=ES, 3=Ward)
    let arm_mult = calc_mod(pv, &[s.armour, s.armour_and_evasion, s.defences]);
    let armour = f64_max(
        pob_round(
            (rem_gear[0] + extra_gear[0] + rem_global[0] + extra_global[0]) * arm_mult
                + rem_total[0]
                + extra_total[0],
        ),
        0.0,
    );

    let eva_mult = calc_mod(pv, &[s.evasion, s.armour_and_evasion, s.defences]);
    let evasion = f64_max(
        pob_round(
            (rem_gear[1] + extra_gear[1] + rem_global[1] + extra_global[1]) * eva_mult
                + rem_total[1]
                + extra_total[1],
        ),
        0.0,
    );

    let es_mult = calc_mod(pv, &[s.energy_shield, s.defences]);
    let max_energy_shield = match pv.override_val(s.energy_shield) {
        Some(ov) => ov,
        None => f64_max(
            pob_round(
                (rem_gear[2] + extra_gear[2] + rem_global[2] + extra_global[2]) * es_mult
                    + rem_total[2]
                    + extra_total[2],
            ),
            0.0,
        ),
    };
    let energy_shield = if cannot_es { 0.0 } else { max_energy_shield };

    let ward_mult = calc_mod(pv, &[s.ward, s.defences]);
    let ward = f64_max(
        pob_round(
            (rem_gear[3] + extra_gear[3] + rem_global[3] + extra_global[3]) * ward_mult
                + rem_total[3]
                + extra_total[3],
        ),
        0.0,
    );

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
        ward,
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

/// Fast analytical + exact pool-simulation `numberOfHitsToDie` matching `CalcDefence.lua:2116`.
fn number_of_hits_to_die(
    life: f64,
    mana: f64,
    es: f64,
    ward: f64,
    damage_in: &[f64; 5],
    es_bypass: &[f64; 5],
    mom_frac: f64,
    chaos_double_es: bool,
) -> f64 {
    let total_in: f64 = damage_in.iter().sum();
    if total_in <= 0.0 {
        return f64::INFINITY;
    }
    // Single-hit effective consumption without ward for exact large-hit-count fast path:
    // Simulate up to 64 hits directly, otherwise compute exact fractional residual.
    let mut pools = [life, mana, es, ward];
    let mut hits = 0.0;
    // Fast-forward ES & MoM depletion when hit count is huge (e.g. high armour / tiny incoming dmg)
    let min_pool_est = life + es * 0.5 + mana * mom_frac;
    if total_in > 0.0 && min_pool_est / total_in > 100.0 && ward == 0.0 {
        // Compute exact continuous drain rate per hit for ES, then Mana+Life
        let mut es_cost_per_hit = 0.0;
        let mut bypass_per_hit = 0.0;
        for i in 0..5 {
            let bp = f64_clamp(es_bypass[i] * 0.01, 0.0, 1.0);
            let cm = if i == DamageType::Chaos as usize && chaos_double_es {
                2.0
            } else {
                1.0
            };
            es_cost_per_hit += damage_in[i] * (1.0 - bp) * cm;
            bypass_per_hit += damage_in[i] * bp;
        }
        if es > 0.0 && es_cost_per_hit > 0.0 {
            let es_hits = es / es_cost_per_hit;
            // Bypass damage suffered during ES phase drains Mana/Life first
            let bp_total = bypass_per_hit * es_hits;
            if bp_total > 0.0 {
                let to_mana = f64_min(pools[1], bp_total * mom_frac);
                pools[1] -= to_mana;
                pools[0] -= bp_total - to_mana;
                if pools[0] <= 0.0 {
                    // Died purely to bypass before ES ran out
                    let eff_life_rate = if mom_frac > 0.0 && mana > 0.0 {
                        let m_drain = bypass_per_hit * mom_frac;
                        if mana / m_drain >= life / (bypass_per_hit * (1.0 - mom_frac)) {
                            bypass_per_hit * (1.0 - mom_frac)
                        } else {
                            bypass_per_hit
                        }
                    } else {
                        bypass_per_hit
                    };
                    return f64_max(0.0, life / f64_max(eff_life_rate, 1e-9));
                }
            }
            pools[2] = 0.0;
            hits += es_hits;
        }
        let rem_life_rate = if mom_frac > 0.0 && pools[1] > 0.0 {
            let m_drain = total_in * mom_frac;
            let l_drain = total_in * (1.0 - mom_frac);
            let h_m = pools[1] / m_drain;
            let h_l = pools[0] / l_drain;
            if h_m >= h_l {
                hits += h_l;
                return hits;
            }
            pools[0] -= l_drain * h_m;
            hits += h_m;
            total_in
        } else {
            total_in
        };
        let _ = rem_life_rate;
        hits += pools[0] / total_in;
        return hits;
    }

    for _ in 0..256 {
        let prev = pools;
        let (overkill, _rem) =
            reduce_pools_once(&mut pools, damage_in, es_bypass, mom_frac, chaos_double_es);
        if overkill > 0.0 || pools[0] <= 0.0 {
            let prev_total = prev[0] + prev[1] + prev[2] + prev[3];
            let cur_total = pools[0] + pools[1] + pools[2] + pools[3];
            let taken = prev_total - cur_total;
            let frac = if taken + overkill > 0.0 {
                prev[0].max(0.0) / (prev[0].max(0.0) + overkill)
            } else {
                1.0
            };
            // Match CalcDefence.lua continuous fractional final hit
            return hits + f64_clamp(frac, 0.0, 1.0);
        }
        hits += 1.0;
    }
    hits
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
    let total_blk = pob_round((raw.shield_block_chance + pv.sum(ModType::Base, s.block_chance)) * blk_mult);
    let mut block_chance = f64_clamp(total_blk, 0.0, blk_max);

    let sblk_max = f64_min(
        pv.override_val(s.spell_block_chance_max).unwrap_or(blk_max),
        BLOCK_CHANCE_CAP,
    );
    let mut spell_block_chance = if s.spell_block_is_block != STAT_UNSET && pv.flag(s.spell_block_is_block) {
        block_chance
    } else {
        let total_sblk = pob_round(block_chance + pv.sum(ModType::Base, s.spell_block_chance) * blk_mult);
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
    let eff_block_chance = f64_max(block_chance - reduce_enemy_blk, 0.0);
    let eff_spell_block_chance = f64_max(spell_block_chance - reduce_enemy_blk, 0.0);

    // 3. Evade / Deflect (CalcDefence.lua:1530-1635)
    let enemy_acc = if raw.enemy_accuracy > 0.0 {
        raw.enemy_accuracy
    } else {
        pob_round(ev.sum(ModType::Base, s.accuracy) * calc_mod(&ev, &[s.accuracy]))
    };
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

    // 5. Effective applied armour & taken multipliers
    let mut effective_applied_armour = [0.0f64; 5];
    if let Some(ov) = raw.armour_applies_to_type_override {
        for i in 0..5 {
            effective_applied_armour[i] = pools.armour * (1.0 + pools.armour_defense) * ov[i];
        }
    } else {
        effective_applied_armour[0] = pools.armour * (1.0 + pools.armour_defense);
        for i in 1..5 {
            let pct = if ex.armour_applies_to_ele[i] != STAT_UNSET {
                pv.sum(ModType::Base, ex.armour_applies_to_ele[i])
            } else {
                0.0
            };
            effective_applied_armour[i] =
                pools.armour * (1.0 + pools.armour_defense) * f64_max(0.0, pct * 0.01);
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

    // Enemy damage after shift (Chaos Inoculation makes incoming Chaos damage 0!)
    let mut post_shift_dmg = [0.0f64; 5];
    for src in 0..5 {
        let ed = raw.enemy_damage[src];
        total_enemy_damage_in += ed;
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
    let life_loss_prev = if ex.life_loss_prevented != STAT_UNSET {
        f64_clamp(pv.sum(ModType::Base, ex.life_loss_prevented) * 0.01, 0.0, 0.99)
    } else {
        0.0
    };
    let eff_life_pool = life_recoverable / (1.0 - life_loss_prev);
    for i in 0..5 {
        let es_bp = f64_clamp(raw.es_bypass[i] * 0.01, 0.0, 1.0);
        let chaos_es_mult = if i == DamageType::Chaos as usize && !pools.chaos_not_double_es {
            2.0
        } else {
            1.0
        };
        let mom_eff_life = if mom_f > 0.0 && pools.mana > 0.0 {
            let max_mana_used = eff_life_pool * mom_f / f64_max(1.0 - mom_f, 1e-6);
            eff_life_pool + f64_min(pools.mana, max_mana_used)
        } else {
            eff_life_pool
        };
        let mut hp = mom_eff_life;
        if es_bp < 1.0 {
            if es_bp > 0.0 {
                let pool_prot = pools.energy_shield / (1.0 - es_bp) * es_bp / chaos_es_mult;
                hp = f64_max(hp - pool_prot, 0.0) + f64_min(hp, pool_prot) / es_bp;
            } else {
                hp += pools.energy_shield / chaos_es_mult;
            }
        }
        total_hit_pool[i] = hp;
        total_pool[i] = hp + pools.ward;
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

    // 8. TotalEHP (CalcDefence.lua:3365-3545)
    let blk_for_ehp = if raw.damage_category_average {
        (eff_block_chance + eff_spell_block_chance) * 0.005
    } else {
        eff_block_chance * 0.01
    };
    let blk_effect = 1.0 - blk_for_ehp * (raw.block_effect_pct * 0.01);
    let eff_defl_multi = if defl_chance < 100.0 {
        1.0 - defl_chance * deflect_effect / 10_000.0
    } else {
        1.0
    };
    let cfg_dmg_chance = 100.0 * blk_effect * eff_defl_multi;
    let not_hit_pct = if raw.damage_category_average {
        // SpellNotHitChance in PoE2 uses SpellEvasion (default 0 unless flag/evasion)
        (melee_evade + proj_evade + spell_evade + spell_proj_evade) * 0.25
    } else {
        evade_chance
    };
    let not_hit_pct = f64_clamp(not_hit_pct, 0.0, 99.0);

    let chaos_double = !pools.chaos_not_double_es;
    let n_dmg_hits = number_of_hits_to_die(
        eff_life_pool,
        pools.mana,
        pools.energy_shield,
        pools.ward,
        &taken_hit,
        &raw.es_bypass,
        mom_f,
        chaos_double,
    );
    let mut mit_taken = [0.0f64; 5];
    let dmg_keep = f64_max(1e-6, blk_effect * eff_defl_multi);
    for i in 0..5 {
        mit_taken[i] = taken_hit[i] * dmg_keep;
    }
    let n_mit_hits = if (dmg_keep - 1.0).abs() > 1e-9 {
        number_of_hits_to_die(
            eff_life_pool,
            pools.mana,
            pools.energy_shield,
            pools.ward,
            &mit_taken,
            &raw.es_bypass,
            mom_f,
            chaos_double,
        )
    } else {
        n_dmg_hits
    };
    let total_num_hits = n_mit_hits / f64_max(0.01, 1.0 - not_hit_pct * 0.01);
    let total_ehp = total_num_hits * total_enemy_damage_in;

    // 9. Update scratch player_stats so PercentStat tags (like Base 4% ManaRegen!) see fresh pools!
    let life_id = env.stats.life;
    let mana_id = env.stats.mana;
    let es_id = env.stats.energy_shield;
    let ward_id = env.stats.ward;
    let spirit_id = env.stats.spirit;
    let armour_id = env.stats.armour;
    let evasion_id = env.stats.evasion;
    env.set_player_stat(life_id, pools.life);
    env.set_player_stat(mana_id, pools.mana);
    env.set_player_stat(es_id, pools.energy_shield);
    env.set_player_stat(ward_id, pools.ward);
    env.set_player_stat(spirit_id, pools.spirit);
    env.set_player_stat(armour_id, pools.armour);
    env.set_player_stat(evasion_id, pools.evasion);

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
    }
}
