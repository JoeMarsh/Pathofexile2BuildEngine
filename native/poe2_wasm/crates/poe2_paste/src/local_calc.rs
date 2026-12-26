//! Exact PoB2 Preview `Item.lua` `calcLocal()` implementation for `weaponData` and `armourData`
//! from base stats + quality + local mods + socketed runes.

use alloc::vec::Vec;
use poe2_moddb::math_nostd::{f64_floor, pob_round, pob_round2};
use poe2_moddb::{Mod, ModFlag, ModType, STAT_UNSET};

use crate::binary::BaseItemDef;

#[derive(Clone, Debug, Default, PartialEq)]
pub struct WeaponData {
    pub phys_min: f64,
    pub phys_max: f64,
    pub fire_min: f64,
    pub fire_max: f64,
    pub cold_min: f64,
    pub cold_max: f64,
    pub light_min: f64,
    pub light_max: f64,
    pub chaos_min: f64,
    pub chaos_max: f64,
    pub attack_speed_inc: f64,
    pub attack_rate: f64,
    pub crit_chance: f64,
    pub range: f64,
    pub reload_time: f64,
    pub phys_dps: f64,
    pub ele_dps: f64,
    pub chaos_dps: f64,
    pub total_dps: f64,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct ArmourData {
    pub armour_base: f64,
    pub armour: f64,
    pub evasion_base: f64,
    pub evasion: f64,
    pub energy_shield_base: f64,
    pub energy_shield: f64,
    pub ward_base: f64,
    pub ward: f64,
    pub block_chance: f64,
    pub movement_penalty: f64,
}

/// Pre-resolved stat IDs needed for O(1) `calcLocal` extraction.
#[derive(Clone, Debug)]
pub struct LocalStatIds {
    pub speed: u16,
    pub physical_damage: u16,
    pub local_ele_damage: u16,
    pub local_fire_damage: u16,
    pub local_cold_damage: u16,
    pub local_light_damage: u16,
    pub phys_min: u16,
    pub phys_max: u16,
    pub fire_min: u16,
    pub fire_max: u16,
    pub cold_min: u16,
    pub cold_max: u16,
    pub light_min: u16,
    pub light_max: u16,
    pub chaos_min: u16,
    pub chaos_max: u16,
    pub crit_chance: u16,
    pub weapon_range: u16,
    pub weapon_range_metre: u16,
    pub reload_speed: u16,
    pub quality: u16,
    pub alt_quality_weapon: u16,
    pub alt_quality_armour: u16,
    pub alt_quality_as_per8: u16,
    pub alt_quality_crit_per4: u16,
    pub alt_quality_range_per10: u16,
    pub armour: u16,
    pub evasion: u16,
    pub energy_shield: u16,
    pub ward: u16,
    pub armour_and_evasion: u16,
    pub evasion_and_es: u16,
    pub armour_and_es: u16,
    pub defences: u16,
    pub block_chance: u16,
    pub spirit: u16,
    pub no_spirit: u16,
    pub charm_limit: u16,
}

impl LocalStatIds {
    pub fn resolve(names: &[alloc::string::String]) -> Self {
        let find = |target: &str| -> u16 {
            names
                .binary_search_by(|s| s.as_str().cmp(target))
                .map(|i| i as u16)
                .unwrap_or(STAT_UNSET)
        };
        Self {
            speed: find("Speed"),
            physical_damage: find("PhysicalDamage"),
            local_ele_damage: find("LocalElementalDamage"),
            local_fire_damage: find("LocalFireDamage"),
            local_cold_damage: find("LocalColdDamage"),
            local_light_damage: find("LocalLightningDamage"),
            phys_min: find("PhysicalMin"),
            phys_max: find("PhysicalMax"),
            fire_min: find("FireMin"),
            fire_max: find("FireMax"),
            cold_min: find("ColdMin"),
            cold_max: find("ColdMax"),
            light_min: find("LightningMin"),
            light_max: find("LightningMax"),
            chaos_min: find("ChaosMin"),
            chaos_max: find("ChaosMax"),
            crit_chance: find("CritChance"),
            weapon_range: find("WeaponRange"),
            weapon_range_metre: find("WeaponRangeMetre"),
            reload_speed: find("ReloadSpeed"),
            quality: find("Quality"),
            alt_quality_weapon: find("AlternateQualityWeapon"),
            alt_quality_armour: find("AlternateQualityArmour"),
            alt_quality_as_per8: find("AlternateQualityLocalAttackSpeedPer8Quality"),
            alt_quality_crit_per4: find("AlternateQualityLocalCritChancePer4Quality"),
            alt_quality_range_per10: find("AlternateQualityLocalWeaponRangePer10Quality"),
            armour: find("Armour"),
            evasion: find("Evasion"),
            energy_shield: find("EnergyShield"),
            ward: find("Ward"),
            armour_and_evasion: find("ArmourAndEvasion"),
            evasion_and_es: find("EvasionAndEnergyShield"),
            armour_and_es: find("ArmourAndEnergyShield"),
            defences: find("Defences"),
            block_chance: find("BlockChance"),
            spirit: find("Spirit"),
            no_spirit: find("NoSpirit"),
            charm_limit: find("CharmLimit"),
        }
    }
}

/// Candidate item mod entry carrying `has_global` so `calcLocal` mirrors PoB2's `{ type = "Global" }`.
#[derive(Clone, Debug)]
pub struct WorkingMod {
    pub mod_entry: Mod,
    pub has_global: bool,
    pub consumed_local: bool,
    pub line_idx: u16,
}

fn calc_local_sum(
    mods: &mut [WorkingMod],
    stat_id: u16,
    mod_type: ModType,
    flags: u64,
) -> f64 {
    if stat_id == STAT_UNSET {
        return 0.0;
    }
    let mt = mod_type as u8;
    let mut sum = 0.0;
    for wm in mods.iter_mut() {
        if wm.consumed_local || wm.has_global {
            continue;
        }
        let m = &wm.mod_entry;
        if m.stat_id == stat_id
            && m.mod_type == mt
            && m.flags == flags
            && m.kw_flags == 0
            && m.tag_len == 0
        {
            sum += m.value;
            wm.consumed_local = true;
        }
    }
    sum
}

fn calc_local_flag(mods: &mut [WorkingMod], stat_id: u16) -> bool {
    if stat_id == STAT_UNSET {
        return false;
    }
    let mt = ModType::Flag as u8;
    let mut found = false;
    for wm in mods.iter_mut() {
        if wm.consumed_local || wm.has_global {
            continue;
        }
        let m = &wm.mod_entry;
        if m.stat_id == stat_id
            && m.mod_type == mt
            && m.flags == 0
            && m.kw_flags == 0
            && m.tag_len == 0
        {
            if m.value != 0.0 {
                found = true;
            }
            wm.consumed_local = true;
        }
    }
    found
}

/// Compute `weaponData` and/or `armourData` from base + quality + local mods, marking consumed
/// local mods so they are NOT double-counted in global `ModDB` evaluation!
pub fn compute_local_data(
    base: &BaseItemDef,
    quality_in: i32,
    ids: &LocalStatIds,
    working_mods: &mut Vec<WorkingMod>,
) -> (i32, Option<WeaponData>, Option<ArmourData>, Option<i32>) {
    let crafted_qual = calc_local_sum(working_mods, ids.quality, ModType::Base, 0) as i32;
    let quality = quality_in + crafted_qual;

    let spirit_val = if base.spirit > 0 {
        if calc_local_flag(working_mods, ids.no_spirit) {
            None
        } else {
            let s_base = (base.spirit as f64)
                + calc_local_sum(working_mods, ids.spirit, ModType::Base, 0);
            let s_inc = calc_local_sum(working_mods, ids.spirit, ModType::Inc, 0);
            Some(pob_round(s_base * (1.0 + s_inc / 100.0)) as i32)
        }
    } else {
        None
    };

    if let Some(ref w) = base.weapon {
        let mut wd = WeaponData::default();
        let alt_as = calc_local_sum(working_mods, ids.alt_quality_as_per8, ModType::Inc, 0);
        wd.attack_speed_inc = calc_local_sum(working_mods, ids.speed, ModType::Inc, ModFlag::Attack)
            + f64_floor((quality as f64) / 8.0 * alt_as);
        wd.attack_rate = pob_round2(w.attack_rate_base * (1.0 + wd.attack_speed_inc / 100.0));

        let alt_range =
            calc_local_sum(working_mods, ids.alt_quality_range_per10, ModType::Base, 0);
        let range_bonus = calc_local_sum(working_mods, ids.weapon_range, ModType::Base, 0)
            + 10.0 * calc_local_sum(working_mods, ids.weapon_range_metre, ModType::Base, 0)
            + f64_floor((quality as f64) / 10.0 * alt_range);
        wd.range = w.range + range_bonus;

        if w.reload_time_base > 0.0 {
            let reload_inc =
                calc_local_sum(working_mods, ids.reload_speed, ModType::Inc, ModFlag::Attack)
                    + wd.attack_speed_inc;
            wd.reload_time = pob_round2(w.reload_time_base / (1.0 + reload_inc / 100.0));
        }

        let local_inc_ele = calc_local_sum(working_mods, ids.local_ele_damage, ModType::Inc, 0);

        // Physical
        let p_min_raw = w.phys_min + calc_local_sum(working_mods, ids.phys_min, ModType::Base, 0);
        let p_max_raw = w.phys_max + calc_local_sum(working_mods, ids.phys_max, ModType::Base, 0);
        let phys_inc = calc_local_sum(working_mods, ids.physical_damage, ModType::Inc, 0);
        let alt_qw = calc_local_sum(working_mods, ids.alt_quality_weapon, ModType::Base, 0);
        let q_scalar = if alt_qw > 0.0 { 0.0 } else { quality as f64 };
        let p_mult = (1.0 + phys_inc / 100.0) * (1.0 + q_scalar / 100.0);
        wd.phys_min = pob_round(p_min_raw * p_mult);
        wd.phys_max = pob_round(p_max_raw * p_mult);
        if wd.phys_min > 0.0 && wd.phys_max > 0.0 {
            wd.phys_dps = (wd.phys_min + wd.phys_max) * 0.5 * wd.attack_rate;
        }

        // Fire
        let f_min_raw = w.fire_min + calc_local_sum(working_mods, ids.fire_min, ModType::Base, 0);
        let f_max_raw = w.fire_max + calc_local_sum(working_mods, ids.fire_max, ModType::Base, 0);
        let f_inc = calc_local_sum(working_mods, ids.local_fire_damage, ModType::Inc, 0)
            + local_inc_ele;
        wd.fire_min = pob_round(f_min_raw * (1.0 + f_inc / 100.0));
        wd.fire_max = pob_round(f_max_raw * (1.0 + f_inc / 100.0));
        if wd.fire_min > 0.0 && wd.fire_max > 0.0 {
            wd.ele_dps += (wd.fire_min + wd.fire_max) * 0.5 * wd.attack_rate;
        }

        // Cold
        let c_min_raw = w.cold_min + calc_local_sum(working_mods, ids.cold_min, ModType::Base, 0);
        let c_max_raw = w.cold_max + calc_local_sum(working_mods, ids.cold_max, ModType::Base, 0);
        let c_inc = calc_local_sum(working_mods, ids.local_cold_damage, ModType::Inc, 0)
            + local_inc_ele;
        wd.cold_min = pob_round(c_min_raw * (1.0 + c_inc / 100.0));
        wd.cold_max = pob_round(c_max_raw * (1.0 + c_inc / 100.0));
        if wd.cold_min > 0.0 && wd.cold_max > 0.0 {
            wd.ele_dps += (wd.cold_min + wd.cold_max) * 0.5 * wd.attack_rate;
        }

        // Lightning
        let l_min_raw = w.light_min + calc_local_sum(working_mods, ids.light_min, ModType::Base, 0);
        let l_max_raw = w.light_max + calc_local_sum(working_mods, ids.light_max, ModType::Base, 0);
        let l_inc = calc_local_sum(working_mods, ids.local_light_damage, ModType::Inc, 0)
            + local_inc_ele;
        wd.light_min = pob_round(l_min_raw * (1.0 + l_inc / 100.0));
        wd.light_max = pob_round(l_max_raw * (1.0 + l_inc / 100.0));
        if wd.light_min > 0.0 && wd.light_max > 0.0 {
            wd.ele_dps += (wd.light_min + wd.light_max) * 0.5 * wd.attack_rate;
        }

        // Chaos
        let ch_min_raw =
            w.chaos_min + calc_local_sum(working_mods, ids.chaos_min, ModType::Base, 0);
        let ch_max_raw =
            w.chaos_max + calc_local_sum(working_mods, ids.chaos_max, ModType::Base, 0);
        wd.chaos_min = pob_round(ch_min_raw);
        wd.chaos_max = pob_round(ch_max_raw);
        if wd.chaos_min > 0.0 && wd.chaos_max > 0.0 {
            wd.chaos_dps = (wd.chaos_min + wd.chaos_max) * 0.5 * wd.attack_rate;
        }

        wd.total_dps = wd.phys_dps + wd.ele_dps + wd.chaos_dps;

        let crit_flat = calc_local_sum(working_mods, ids.crit_chance, ModType::Base, 0);
        let crit_inc = calc_local_sum(working_mods, ids.crit_chance, ModType::Inc, 0)
            + f64_floor(
                (quality as f64) / 4.0
                    * calc_local_sum(working_mods, ids.alt_quality_crit_per4, ModType::Inc, 0),
            );
        wd.crit_chance = pob_round2((w.crit_base + crit_flat) * (1.0 + crit_inc / 100.0));

        return (quality, Some(wd), None, spirit_val);
    }

    if let Some(ref a) = base.armour {
        let armour_base = calc_local_sum(working_mods, ids.armour, ModType::Base, 0) + a.armour;
        let ae_base = calc_local_sum(working_mods, ids.armour_and_evasion, ModType::Base, 0);
        let evasion_base = calc_local_sum(working_mods, ids.evasion, ModType::Base, 0) + a.evasion;
        let ee_base = calc_local_sum(working_mods, ids.evasion_and_es, ModType::Base, 0);
        let es_base =
            calc_local_sum(working_mods, ids.energy_shield, ModType::Base, 0) + a.energy_shield;
        let aes_base = calc_local_sum(working_mods, ids.armour_and_es, ModType::Base, 0);
        let ward_base = calc_local_sum(working_mods, ids.ward, ModType::Base, 0) + a.ward;

        let armour_inc = calc_local_sum(working_mods, ids.armour, ModType::Inc, 0);
        let ae_inc = calc_local_sum(working_mods, ids.armour_and_evasion, ModType::Inc, 0);
        let evasion_inc = calc_local_sum(working_mods, ids.evasion, ModType::Inc, 0);
        let ee_inc = calc_local_sum(working_mods, ids.evasion_and_es, ModType::Inc, 0);
        let es_inc = calc_local_sum(working_mods, ids.energy_shield, ModType::Inc, 0);
        let ward_inc = calc_local_sum(working_mods, ids.ward, ModType::Inc, 0);
        let aes_inc = calc_local_sum(working_mods, ids.armour_and_es, ModType::Inc, 0);
        let def_inc = calc_local_sum(working_mods, ids.defences, ModType::Inc, 0);

        let alt_qa = calc_local_sum(working_mods, ids.alt_quality_armour, ModType::Base, 0);
        let q_mult = 1.0 + (if alt_qa > 0.0 { 0.0 } else { quality as f64 }) / 100.0;

        let block = if a.block_chance > 0.0 {
            let b_base = a.block_chance
                + calc_local_sum(working_mods, ids.block_chance, ModType::Base, 0);
            let b_inc = calc_local_sum(working_mods, ids.block_chance, ModType::Inc, 0);
            f64_floor(b_base * (1.0 + b_inc / 100.0))
        } else {
            0.0
        };

        let ad = ArmourData {
            armour_base: a.armour,
            armour: pob_round(
                (armour_base + ae_base + aes_base)
                    * (1.0 + (armour_inc + ae_inc + aes_inc + def_inc) / 100.0)
                    * q_mult,
            ),
            evasion_base: a.evasion,
            evasion: pob_round(
                (evasion_base + ae_base + ee_base)
                    * (1.0 + (evasion_inc + ae_inc + ee_inc + def_inc) / 100.0)
                    * q_mult,
            ),
            energy_shield_base: a.energy_shield,
            energy_shield: pob_round(
                (es_base + ee_base + aes_base)
                    * (1.0 + (es_inc + aes_inc + ee_inc + def_inc) / 100.0)
                    * q_mult,
            ),
            ward_base: a.ward,
            ward: pob_round(ward_base * (1.0 + (ward_inc + def_inc) / 100.0) * q_mult),
            block_chance: block,
            movement_penalty: a.movement_penalty,
        };
        return (quality, None, Some(ad), spirit_val);
    }

    (quality, None, None, spirit_val)
}
