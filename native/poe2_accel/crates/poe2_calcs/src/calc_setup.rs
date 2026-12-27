//! Mirror of PoB2 Preview `src/Modules/CalcSetup.lua`.
//!
//! Provides `ExtraStats` (extended stat IDs beyond `poe2_moddb::WellKnownStats`),
//! `RawEnvInputs` (strictly non-derived raw inputs — gear base defences, enemy base
//! incoming hit damage, shield block base, etc.), `CalcEnv` (reusable zero-GC arena),
//! requirement checking, and Spirit reservation bookkeeping.

use alloc::string::String;
use alloc::vec::Vec;
use poe2_moddb::{
    BuildSnapshot, EvalContext, ModDB, QueryView, WellKnownStats, STAT_UNSET,
};

use crate::calc_active_skill::{ActiveSkillConfig, SkillFlags};

const DMG_NAMES: [&str; 5] = ["Physical", "Lightning", "Cold", "Fire", "Chaos"];

fn find_stat(names: &[String], target: &str) -> u16 {
    for (i, s) in names.iter().enumerate() {
        if i >= u16::MAX as usize {
            break;
        }
        if s == target {
            return i as u16;
        }
    }
    STAT_UNSET
}

fn find_concat2(names: &[String], a: &str, b: &str) -> u16 {
    for (i, s) in names.iter().enumerate() {
        if i >= u16::MAX as usize {
            break;
        }
        if s.len() == a.len() + b.len() && s.starts_with(a) && s.ends_with(b) {
            return i as u16;
        }
    }
    STAT_UNSET
}

fn find_concat3(names: &[String], a: &str, b: &str, c: &str) -> u16 {
    for (i, s) in names.iter().enumerate() {
        if i >= u16::MAX as usize {
            break;
        }
        if s.len() == a.len() + b.len() + c.len()
            && s.starts_with(a)
            && s.ends_with(c)
            && &s[a.len()..a.len() + b.len()] == b
        {
            return i as u16;
        }
    }
    STAT_UNSET
}

/// Extended PoB2 stat IDs resolved once from `stat_names` (zero string hashing on hot path).
#[derive(Clone, Debug)]
pub struct ExtraStats {
    // Resource conversions & flags
    pub resource_names: [u16; 6], // Armour, Evasion, ES, Ward, Life, Mana
    pub res_convert_to: [[u16; 6]; 6],
    pub res_gain_as: [[u16; 6]; 6],
    pub res_cannot_convert: [u16; 6],
    pub armour_total: u16,
    pub evasion_total: u16,
    pub armour_defense: u16,
    pub spirit_reserved: u16,
    pub blood_magic: u16,
    pub eldritch_battery: u16,
    pub eternal_youth: u16,
    pub eternal_life: u16,
    pub mana_first_hit: u16,
    pub zealots_oath: u16,
    pub aegis_value: u16,
    pub ele_aegis_value: u16,
    pub ailment_threshold: u16,
    pub enemy_ignite_chance: u16,
    pub self_ignite_chance: u16,
    pub cannot_ignite: u16,
    pub cannot_bleed: u16,
    pub cannot_poison: u16,
    pub fire_cannot_ignite: u16,
    pub all_dmg_contributes_to_ele_ailments: u16,
    pub phys_cannot_bleed: u16,
    pub chaos_cannot_poison: u16,
    pub never_crit: u16,
    pub block_chance_stat: u16,
    pub spell_block_chance_stat: u16,
    pub deal_no_type: [u16; 5],
    pub pen_min_type: [u16; 5],
    pub ele_pen: u16,
    pub ele_pen_min: u16,
    pub double_body_armour_defence: u16,
    pub unbreakable: u16,
    pub convert_body_armour_to_ward: u16,
    pub body_armour_to_ward_pct: u16,
    pub convert_armour_es_to_life: u16,
    pub energy_shield_to_ward: u16,
    pub armour_es_recovery_cap: u16,
    pub evasion_es_recovery_cap: u16,
    pub cannot_block_attacks: u16,
    pub cannot_block_spells: u16,
    pub cannot_be_blocked: u16,
    pub block_effect: u16,
    pub block_is_lucky: u16,
    pub block_is_unlucky: u16,
    pub spell_block_is_lucky: u16,
    pub spell_block_is_unlucky: u16,
    pub reduce_enemy_block: u16,
    pub life_loss_prevented: u16,
    pub life_loss_below_half_prevented: u16,
    pub delayed_hit: u16,
    pub evade_chance_max: u16,
    pub enemy_hit_chance: u16,
    pub enemy_cannot_be_evaded: u16,
    pub enemy_accuracy_distance_penalty: u16,
    pub mult_enemy_distance: u16,
    pub enemy_crit_chance_inc: u16,
    pub enemy_crit_chance_ov: u16,
    pub enemy_never_crit: u16,
    pub enemy_always_crit: u16,
    pub enemy_unlucky_crit: u16,
    pub crit_extra_dr: u16,
    pub life_on_block: u16,
    pub mana_on_block: u16,
    pub es_on_block: u16,
    pub es_on_spell_block: u16,
    pub ward_on_block: u16,
    pub life_on_suppress: u16,
    pub es_on_suppress: u16,
    pub blocked_damage_doesnt_bypass_es: u16,
    pub avoid_all_from_hits: u16,
    pub avoid_projectiles: u16,
    pub avoid_type_dmg: [u16; 5],
    pub attack_dodge: u16,
    pub spell_dodge: u16,
    pub cannot_be_suppressed: u16,
    pub suppress_is_lucky: u16,
    pub suppress_is_unlucky: u16,
    pub recoup_type_life: [u16; 5],
    pub recoup_all_life: u16,
    pub recoup_all_mana: u16,
    pub recoup_all_es: u16,
    // Damage taken as [src][dst] (Phys, Light, Cold, Fire, Chaos)
    pub taken_as: [[u16; 5]; 5],
    pub hit_taken_as: [[u16; 5]; 5],
    pub ele_taken_as: [u16; 5],
    pub ele_hit_taken_as: [u16; 5],
    // Taken multipliers / bypass / armour-applies-to (exact PoB2 Preview names!)
    pub dmg_taken: u16,
    pub dmg_taken_type: [u16; 5],
    pub ele_dmg_taken: u16,
    pub hit_dmg_taken: u16,
    pub dot_dmg_taken: u16,
    pub dot_dmg_taken_type: [u16; 5],
    pub armour_applies_to: [u16; 5],
    pub armour_applies_to_ele_all: u16,
    pub armour_does_not_apply_to: [u16; 5],
    pub armour_does_not_apply_to_ele: u16,
    pub evasion_applies_to: [u16; 5],
    pub evasion_does_not_apply_to: [u16; 5],
    pub es_applies_to: [u16; 5],
    pub es_does_not_apply_to: [u16; 5],
    pub es_bypass: [u16; 5],
    pub enemy_pen: [u16; 5],
    pub enemy_overwhelm: [u16; 5],
    pub resist_over_time_unused: u16,
    // Regen / degen / recovery
    pub life_regen_pct: u16,
    pub mana_regen_pct: u16,
    pub es_regen_pct: u16,
    pub life_recovery_rate: u16,
    pub es_recovery_rate: u16,
    pub life_degen: u16,
    pub life_degen_pct: u16,
    pub mana_degen: u16,
    pub mana_degen_pct: u16,
    pub es_degen: u16,
    pub es_degen_pct: u16,
    pub life_recovery: u16,
    pub mana_recovery: u16,
    pub es_recovery: u16,
    pub overflow_life_recovery: u16,
    pub overflow_mana_recovery: u16,
    pub overflow_es_recovery: u16,
    pub no_life_regen: u16,
    pub no_mana_regen: u16,
    pub no_es_regen: u16,
    pub cannot_gain_life: u16,
    pub cannot_gain_mana: u16,
    pub cannot_gain_es: u16,
    pub unaffected_life_regen: u16,
    pub unaffected_mana_regen: u16,
    pub unaffected_es_regen: u16,
    // Offence extras
    pub min_type_more: [u16; 5],
    pub max_type_more: [u16; 5],
    pub enemy_resist: [u16; 5],
    pub enemy_ele_resist: u16,
    pub self_crit_chance: u16,
    pub self_crit_multiplier: u16,
    pub self_block_chance: u16,
    pub aftershock_chance: u16,
    pub aftershock_damage: u16,
    pub dps_stat: u16,
    pub deal_no_damage: u16,
    pub spell_suppression_chance: u16,
    pub spell_suppression_effect: u16,
    // Cooldown / triggers
    pub cooldown_stat: u16,
    pub cooldown_recovery: u16,
    pub minion_cooldown_recovery: u16,
    pub detonation_time: u16,
    pub active_earthquake_limit: u16,
    pub cooldown_temporalis: u16,
    pub cooldown_no_consume: u16,
    pub additional_cooldown_uses: u16,
    pub trigger_chance: u16,
    pub energy_generated: u16,
    // Ailments (0=Ignite, 1=Bleed, 2=Poison)
    pub ailment_chance: u16,
    pub ignite_chance: u16,
    pub bleed_chance: u16,
    pub poison_chance: u16,
    pub ailment_magnitude: u16,
    pub ailment_effect: u16,
    pub enemy_ailment_duration: u16,
    pub ignite_duration: u16,
    pub bleed_duration: u16,
    pub poison_duration: u16,
    pub ignite_faster: u16,
    pub bleed_faster: u16,
    pub poison_faster: u16,
    pub ignite_slower: u16,
    pub bleed_slower: u16,
    pub poison_slower: u16,
    pub poison_stacks: u16,
    pub bleed_stacks: u16,
    pub poison_can_stack: u16,
    pub bleed_can_stack: u16,
    // Mana cost & skill-specific speed / crossbow / totem
    pub mana_cost_more: u16,
    pub dexterity_acc_override: u16,
    pub chance_to_not_consume_ammo: u16,
    pub instant_reload_chance: u16,
    pub reload_speed: u16,
    pub totem_action_speed: u16,
    pub active_totem_limit: u16,
    pub active_ballista_limit: u16,
    pub totems_summoned: u16,
    pub skill_attack_time: u16,
    // Minion offence, limits, life & reservation stats
    pub minion_damage: u16,
    pub minion_damage_legacy: u16,
    pub minion_type_damage: [u16; 5],
    pub minion_ele_damage: u16,
    pub minion_min_damage: [u16; 5],
    pub minion_max_damage: [u16; 5],
    pub minion_min_type_more: [u16; 5],
    pub minion_max_type_more: [u16; 5],
    pub minion_speed: u16,
    pub minion_speed_legacy: u16,
    pub minion_attack_speed: u16,
    pub minion_cast_speed: u16,
    pub minion_action_speed: u16,
    pub minion_crit_chance: u16,
    pub minion_crit_chance_legacy: u16,
    pub minion_crit_multiplier: u16,
    pub minion_crit_multiplier_legacy: u16,
    pub minion_accuracy: u16,
    pub minion_hit_chance: u16,
    pub minion_accuracy_equals_accuracy: u16,
    pub minion_life: u16,
    pub minion_life_legacy: u16,
    pub minion_pen: [u16; 5],
    pub minion_ele_pen: u16,
    pub minion_deal_no_type: [u16; 5],
    pub minion_convert_to: [[u16; 5]; 5],
    pub minion_skill_convert_to: [[u16; 5]; 5],
    pub minion_gain_as: [[u16; 5]; 5],
    pub minion_global_gain_as: [u16; 5],
    pub minion_ele_gain_as: [u16; 5],
    pub minion_non_chaos_gain_as: [u16; 5],
    pub minion_ignite_chance: u16,
    pub minion_bleed_chance: u16,
    pub minion_poison_chance: u16,
    pub minion_ailment_magnitude: u16,
    pub active_minion_limit: u16,
    pub active_skeleton_limit: u16,
    pub active_raging_spirit_limit: u16,
    pub active_zombie_limit: u16,
    pub active_wolf_limit: u16,
    pub active_living_lightning_limit: u16,
    pub active_infernal_hound_limit: u16,
    pub active_unearth_limit: u16,
    pub ravenous_swarm_limit: u16,
    pub unique_beast_limit: u16,
    pub minion_reservation_eff: u16,
    pub minion_spirit_res_eff: u16,
    pub spirit_reservation_eff: u16,
    pub reservation_eff: u16,
}

const RES_NAMES: [&str; 6] = ["Armour", "Evasion", "EnergyShield", "Ward", "Life", "Mana"];

impl ExtraStats {
    pub fn resolve(names: &[String]) -> Self {
        let mut res_convert_to = [[STAT_UNSET; 6]; 6];
        let mut res_gain_as = [[STAT_UNSET; 6]; 6];
        let mut res_cannot_convert = [STAT_UNSET; 6];
        let mut resource_names = [STAT_UNSET; 6];
        for i in 0..6 {
            resource_names[i] = find_stat(names, RES_NAMES[i]);
            res_cannot_convert[i] = find_concat2(names, RES_NAMES[i], "CannotBeConverted");
            for j in 0..6 {
                if i != j {
                    res_convert_to[i][j] =
                        find_concat3(names, RES_NAMES[i], "ConvertTo", RES_NAMES[j]);
                    res_gain_as[i][j] = find_concat3(names, RES_NAMES[i], "GainAs", RES_NAMES[j]);
                }
            }
        }

        let mut taken_as = [[STAT_UNSET; 5]; 5];
        let mut hit_taken_as = [[STAT_UNSET; 5]; 5];
        let mut ele_taken_as = [STAT_UNSET; 5];
        let mut ele_hit_taken_as = [STAT_UNSET; 5];
        let mut dmg_taken_type = [STAT_UNSET; 5];
        let mut dot_dmg_taken_type = [STAT_UNSET; 5];
        let mut armour_applies_to = [STAT_UNSET; 5];
        let mut armour_does_not_apply_to = [STAT_UNSET; 5];
        let mut evasion_applies_to = [STAT_UNSET; 5];
        let mut evasion_does_not_apply_to = [STAT_UNSET; 5];
        let mut es_applies_to = [STAT_UNSET; 5];
        let mut es_does_not_apply_to = [STAT_UNSET; 5];
        let mut avoid_type_dmg = [STAT_UNSET; 5];
        let mut recoup_type_life = [STAT_UNSET; 5];
        let mut es_bypass = [STAT_UNSET; 5];
        let mut enemy_pen = [STAT_UNSET; 5];
        let mut deal_no_type = [STAT_UNSET; 5];
        let mut pen_min_type = [STAT_UNSET; 5];
        let mut enemy_overwhelm = [STAT_UNSET; 5];
        let mut min_type_more = [STAT_UNSET; 5];
        let mut max_type_more = [STAT_UNSET; 5];
        let mut enemy_resist = [STAT_UNSET; 5];
        let mut minion_type_damage = [STAT_UNSET; 5];
        let mut minion_min_damage = [STAT_UNSET; 5];
        let mut minion_max_damage = [STAT_UNSET; 5];
        let mut minion_min_type_more = [STAT_UNSET; 5];
        let mut minion_max_type_more = [STAT_UNSET; 5];
        let mut minion_pen = [STAT_UNSET; 5];
        let mut minion_deal_no_type = [STAT_UNSET; 5];
        let mut minion_convert_to = [[STAT_UNSET; 5]; 5];
        let mut minion_skill_convert_to = [[STAT_UNSET; 5]; 5];
        let mut minion_gain_as = [[STAT_UNSET; 5]; 5];
        let mut minion_global_gain_as = [STAT_UNSET; 5];
        let mut minion_ele_gain_as = [STAT_UNSET; 5];
        let mut minion_non_chaos_gain_as = [STAT_UNSET; 5];

        for i in 0..5 {
            let dt = DMG_NAMES[i];
            ele_taken_as[i] = find_concat2(names, "ElementalDamageTakenAs", dt);
            ele_hit_taken_as[i] = find_concat2(names, "ElementalDamageFromHitsTakenAs", dt);
            dmg_taken_type[i] = find_concat2(names, dt, "DamageTaken");
            dot_dmg_taken_type[i] = find_concat2(names, dt, "DamageTakenOverTime");
            armour_applies_to[i] = find_concat3(names, "ArmourAppliesTo", dt, "DamageTaken");
            armour_does_not_apply_to[i] = find_concat3(names, "ArmourDoesNotApplyTo", dt, "DamageTaken");
            evasion_applies_to[i] = find_concat3(names, "EvasionAppliesTo", dt, "DamageTaken");
            evasion_does_not_apply_to[i] = find_concat3(names, "EvasionDoesNotApplyTo", dt, "DamageTaken");
            es_applies_to[i] = find_concat3(names, "EnergyShieldAppliesTo", dt, "DamageTaken");
            es_does_not_apply_to[i] = find_concat3(names, "EnergyShieldDoesNotApplyTo", dt, "DamageTaken");
            avoid_type_dmg[i] = find_concat3(names, "Avoid", dt, "DamageChance");
            recoup_type_life[i] = find_concat2(names, dt, "LifeRecoup");
            es_bypass[i] = find_concat2(names, dt, "EnergyShieldBypass");
            enemy_pen[i] = find_concat2(names, dt, "Penetration");
            deal_no_type[i] = find_concat2(names, "DealNo", dt);
            pen_min_type[i] = find_concat2(names, dt, "PenetrationMinimum");
            enemy_overwhelm[i] = find_concat2(names, dt, "DamageReductionOverwhelm");
            min_type_more[i] = find_concat3(names, "Min", dt, "Damage");
            max_type_more[i] = find_concat3(names, "Max", dt, "Damage");
            enemy_resist[i] = find_concat2(names, dt, "Resist");
            minion_type_damage[i] = find_concat3(names, "Minion:", dt, "Damage");
            minion_min_damage[i] = find_concat3(names, "Minion:", dt, "Min");
            minion_max_damage[i] = find_concat3(names, "Minion:", dt, "Max");
            minion_min_type_more[i] = find_concat3(names, "Minion:Min", dt, "Damage");
            minion_max_type_more[i] = find_concat3(names, "Minion:Max", dt, "Damage");
            minion_pen[i] = find_concat3(names, "Minion:", dt, "Penetration");
            minion_deal_no_type[i] = find_concat2(names, "Minion:DealNo", dt);
            minion_global_gain_as[i] = find_concat2(names, "Minion:DamageGainAs", dt);
            minion_ele_gain_as[i] = find_concat2(names, "Minion:ElementalDamageGainAs", dt);
            minion_non_chaos_gain_as[i] = find_concat2(names, "Minion:NonChaosDamageGainAs", dt);
            for j in 0..5 {
                let dst = DMG_NAMES[j];
                if i != j {
                    taken_as[i][j] = find_concat3(names, dt, "DamageTakenAs", dst);
                    hit_taken_as[i][j] = find_concat3(names, dt, "DamageFromHitsTakenAs", dst);
                    let mut conv_name = String::with_capacity(32);
                    conv_name.push_str("Minion:");
                    conv_name.push_str(dt);
                    conv_name.push_str("DamageConvertTo");
                    conv_name.push_str(dst);
                    minion_convert_to[i][j] = find_stat(names, &conv_name);
                    let mut sconv_name = String::with_capacity(40);
                    sconv_name.push_str("Minion:Skill");
                    sconv_name.push_str(dt);
                    sconv_name.push_str("DamageConvertTo");
                    sconv_name.push_str(dst);
                    minion_skill_convert_to[i][j] = find_stat(names, &sconv_name);
                }
                let mut gain_name = String::with_capacity(32);
                gain_name.push_str("Minion:");
                gain_name.push_str(dt);
                gain_name.push_str("DamageGainAs");
                gain_name.push_str(dst);
                minion_gain_as[i][j] = find_stat(names, &gain_name);
            }
        }

        Self {
            resource_names,
            res_convert_to,
            res_gain_as,
            res_cannot_convert,
            armour_total: find_stat(names, "ArmourTotal"),
            evasion_total: find_stat(names, "EvasionTotal"),
            armour_defense: find_stat(names, "ArmourDefense"),
            spirit_reserved: find_stat(names, "SpiritReserved"),
            blood_magic: find_stat(names, "BloodMagic"),
            eldritch_battery: find_stat(names, "EldritchBattery"),
            eternal_youth: find_stat(names, "EternalYouth"),
            eternal_life: find_stat(names, "EternalLife"),
            mana_first_hit: find_stat(names, "ManaFirstHit"),
            zealots_oath: find_stat(names, "ZealotsOath"),
            aegis_value: find_stat(names, "AegisValue"),
            ele_aegis_value: find_stat(names, "ElementalAegisValue"),
            ailment_threshold: find_stat(names, "AilmentThreshold"),
            enemy_ignite_chance: find_stat(names, "EnemyIgniteChance"),
            self_ignite_chance: find_stat(names, "SelfIgniteChance"),
            cannot_ignite: find_stat(names, "CannotIgnite"),
            cannot_bleed: find_stat(names, "CannotBleed"),
            cannot_poison: find_stat(names, "CannotPoison"),
            fire_cannot_ignite: find_stat(names, "FireCannotIgnite"),
            all_dmg_contributes_to_ele_ailments: find_stat(names, "AllDamageContributesToElementalAilments"),
            phys_cannot_bleed: find_stat(names, "PhysicalCannotBleed"),
            chaos_cannot_poison: find_stat(names, "ChaosCannotPoison"),
            never_crit: find_stat(names, "NeverCrit"),
            block_chance_stat: find_stat(names, "BlockChance"),
            spell_block_chance_stat: find_stat(names, "SpellBlockChance"),
            deal_no_type,
            pen_min_type,
            ele_pen: find_stat(names, "ElementalPenetration"),
            ele_pen_min: find_stat(names, "ElementalPenetrationMinimum"),
            double_body_armour_defence: find_stat(names, "DoubleBodyArmourDefence"),
            unbreakable: find_stat(names, "Unbreakable"),
            convert_body_armour_to_ward: find_stat(names, "ConvertBodyArmourArmourEvasionToWard"),
            body_armour_to_ward_pct: find_stat(names, "BodyArmourArmourEvasionToWardPercent"),
            convert_armour_es_to_life: find_stat(names, "ConvertArmourESToLife"),
            energy_shield_to_ward: find_stat(names, "EnergyShieldToWard"),
            armour_es_recovery_cap: find_stat(names, "ArmourESRecoveryCap"),
            evasion_es_recovery_cap: find_stat(names, "EvasionESRecoveryCap"),
            cannot_block_attacks: find_stat(names, "CannotBlockAttacks"),
            cannot_block_spells: find_stat(names, "CannotBlockSpells"),
            cannot_be_blocked: find_stat(names, "CannotBeBlocked"),
            block_effect: find_stat(names, "BlockEffect"),
            block_is_lucky: find_stat(names, "BlockChanceIsLucky"),
            block_is_unlucky: find_stat(names, "BlockChanceIsUnlucky"),
            spell_block_is_lucky: find_stat(names, "SpellBlockChanceIsLucky"),
            spell_block_is_unlucky: find_stat(names, "SpellBlockChanceIsUnlucky"),
            reduce_enemy_block: find_stat(names, "reduceEnemyBlock"),
            life_loss_prevented: find_stat(names, "LifeLossPrevented"),
            life_loss_below_half_prevented: find_stat(names, "LifeLossBelowHalfPrevented"),
            delayed_hit: find_stat(names, "DelayedHit"),
            evade_chance_max: find_stat(names, "EvadeChanceMax"),
            enemy_hit_chance: find_stat(names, "HitChance"),
            enemy_cannot_be_evaded: find_stat(names, "CannotBeEvaded"),
            enemy_accuracy_distance_penalty: find_stat(names, "EnemyAccuracyDistancePenalty"),
            mult_enemy_distance: find_stat(names, "Multiplier:enemyDistance"),
            enemy_crit_chance_inc: find_stat(names, "EnemyCritChance"),
            enemy_crit_chance_ov: find_stat(names, "enemyCritChance"),
            enemy_never_crit: find_stat(names, "NeverCrit"),
            enemy_always_crit: find_stat(names, "AlwaysCrit"),
            enemy_unlucky_crit: find_stat(names, "EnemyUnluckyCrit"),
            crit_extra_dr: find_stat(names, "CritExtraDamageReduction"),
            life_on_block: find_stat(names, "LifeOnBlock"),
            mana_on_block: find_stat(names, "ManaOnBlock"),
            es_on_block: find_stat(names, "EnergyShieldOnBlock"),
            es_on_spell_block: find_stat(names, "EnergyShieldOnSpellBlock"),
            ward_on_block: find_stat(names, "WardOnBlock"),
            life_on_suppress: find_stat(names, "LifeOnSuppress"),
            es_on_suppress: find_stat(names, "EnergyShieldOnSuppress"),
            blocked_damage_doesnt_bypass_es: find_stat(names, "BlockedDamageDoesntBypassES"),
            avoid_all_from_hits: find_stat(names, "AvoidAllDamageFromHitsChance"),
            avoid_projectiles: find_stat(names, "AvoidProjectilesChance"),
            avoid_type_dmg,
            attack_dodge: find_stat(names, "AttackDodgeChance"),
            spell_dodge: find_stat(names, "SpellDodgeChance"),
            cannot_be_suppressed: find_stat(names, "CannotBeSuppressed"),
            suppress_is_lucky: find_stat(names, "SpellSuppressionIsLucky"),
            suppress_is_unlucky: find_stat(names, "SpellSuppressionIsUnlucky"),
            recoup_type_life,
            recoup_all_life: find_stat(names, "LifeRecoup"),
            recoup_all_mana: find_stat(names, "ManaRecoup"),
            recoup_all_es: find_stat(names, "EnergyShieldRecoup"),
            taken_as,
            hit_taken_as,
            ele_taken_as,
            ele_hit_taken_as,
            dmg_taken: find_stat(names, "DamageTaken"),
            dmg_taken_type,
            ele_dmg_taken: find_stat(names, "ElementalDamageTaken"),
            hit_dmg_taken: find_stat(names, "DamageTakenWhenHit"),
            dot_dmg_taken: find_stat(names, "DamageTakenOverTime"),
            dot_dmg_taken_type,
            armour_applies_to,
            armour_applies_to_ele_all: find_stat(names, "ArmourAppliesToElementalDamageTaken"),
            armour_does_not_apply_to,
            armour_does_not_apply_to_ele: find_stat(names, "ArmourDoesNotApplyToElementalDamageTaken"),
            evasion_applies_to,
            evasion_does_not_apply_to,
            es_applies_to,
            es_does_not_apply_to,
            es_bypass,
            enemy_pen,
            enemy_overwhelm,
            resist_over_time_unused: STAT_UNSET,
            life_regen_pct: find_stat(names, "LifeRegenPercent"),
            mana_regen_pct: find_stat(names, "ManaRegenPercent"),
            es_regen_pct: find_stat(names, "EnergyShieldRegenPercent"),
            life_recovery_rate: find_stat(names, "LifeRecoveryRate"),
            es_recovery_rate: find_stat(names, "EnergyShieldRecoveryRate"),
            life_degen: find_stat(names, "LifeDegen"),
            life_degen_pct: find_stat(names, "LifeDegenPercent"),
            mana_degen: find_stat(names, "ManaDegen"),
            mana_degen_pct: find_stat(names, "ManaDegenPercent"),
            es_degen: find_stat(names, "EnergyShieldDegen"),
            es_degen_pct: find_stat(names, "EnergyShieldDegenPercent"),
            life_recovery: find_stat(names, "LifeRecovery"),
            mana_recovery: find_stat(names, "ManaRecovery"),
            es_recovery: find_stat(names, "EnergyShieldRecovery"),
            overflow_life_recovery: find_stat(names, "OverflowLifeRecovery"),
            overflow_mana_recovery: find_stat(names, "OverflowManaRecovery"),
            overflow_es_recovery: find_stat(names, "OverflowEnergyShieldRecovery"),
            no_life_regen: find_stat(names, "NoLifeRegen"),
            no_mana_regen: find_stat(names, "NoManaRegen"),
            no_es_regen: find_stat(names, "NoEnergyShieldRegen"),
            cannot_gain_life: find_stat(names, "CannotGainLife"),
            cannot_gain_mana: find_stat(names, "CannotGainMana"),
            cannot_gain_es: find_stat(names, "CannotGainEnergyShield"),
            unaffected_life_regen: find_stat(names, "UnaffectedByLifeRegen"),
            unaffected_mana_regen: find_stat(names, "UnaffectedByManaRegen"),
            unaffected_es_regen: find_stat(names, "UnaffectedByEnergyShieldRegen"),
            min_type_more,
            max_type_more,
            enemy_resist,
            enemy_ele_resist: find_stat(names, "ElementalResist"),
            self_crit_chance: find_stat(names, "SelfCritChance"),
            self_crit_multiplier: find_stat(names, "SelfCritMultiplier"),
            self_block_chance: find_stat(names, "BlockChance"),
            aftershock_chance: find_stat(names, "AftershockChance"),
            aftershock_damage: find_stat(names, "AftershockDamage"),
            dps_stat: find_stat(names, "DPS"),
            deal_no_damage: find_stat(names, "DealNoDamage"),
            spell_suppression_chance: find_stat(names, "SpellSuppressionChance"),
            spell_suppression_effect: find_stat(names, "SpellSuppressionEffect"),
            cooldown_stat: find_stat(names, "Cooldown"),
            cooldown_recovery: find_stat(names, "CooldownRecovery"),
            minion_cooldown_recovery: find_stat(names, "Minion:CooldownRecovery"),
            detonation_time: find_stat(names, "DetonationTime"),
            active_earthquake_limit: find_stat(names, "ActiveEarthquakeLimit"),
            cooldown_temporalis: find_stat(names, "CooldownRecoveryFromTemporalis"),
            cooldown_no_consume: find_stat(names, "CooldownChanceNotConsume"),
            additional_cooldown_uses: find_stat(names, "AdditionalCooldownUses"),
            trigger_chance: find_stat(names, "TriggerChance"),
            energy_generated: find_stat(names, "EnergyGenerated"),
            ailment_chance: find_stat(names, "AilmentChance"),
            ignite_chance: find_stat(names, "IgniteChance"),
            bleed_chance: find_stat(names, "BleedChance"),
            poison_chance: find_stat(names, "PoisonChance"),
            ailment_magnitude: find_stat(names, "AilmentMagnitude"),
            ailment_effect: find_stat(names, "AilmentEffect"),
            enemy_ailment_duration: find_stat(names, "EnemyAilmentDuration"),
            ignite_duration: find_stat(names, "EnemyIgniteDuration"),
            bleed_duration: find_stat(names, "EnemyBleedDuration"),
            poison_duration: find_stat(names, "EnemyPoisonDuration"),
            ignite_faster: find_stat(names, "IgniteFaster"),
            bleed_faster: find_stat(names, "BleedFaster"),
            poison_faster: find_stat(names, "PoisonFaster"),
            ignite_slower: find_stat(names, "IgniteSlower"),
            bleed_slower: find_stat(names, "BleedSlower"),
            poison_slower: find_stat(names, "PoisonSlower"),
            poison_stacks: find_stat(names, "PoisonStacks"),
            bleed_stacks: find_stat(names, "BleedStacks"),
            poison_can_stack: find_stat(names, "PoisonCanStack"),
            bleed_can_stack: find_stat(names, "BleedCanStack"),
            mana_cost_more: find_stat(names, "ManaCost"),
            dexterity_acc_override: find_stat(names, "DexAccBonusOverride"),
            chance_to_not_consume_ammo: find_stat(names, "ChanceToNotConsumeAmmo"),
            instant_reload_chance: find_stat(names, "InstantReloadChance"),
            reload_speed: find_stat(names, "ReloadSpeed"),
            totem_action_speed: find_stat(names, "TotemActionSpeed"),
            active_totem_limit: find_stat(names, "ActiveTotemLimit"),
            active_ballista_limit: find_stat(names, "ActiveBallistaLimit"),
            totems_summoned: find_stat(names, "TotemsSummoned"),
            skill_attack_time: find_stat(names, "SkillAttackTime"),
            minion_damage: find_stat(names, "Minion:Damage"),
            minion_damage_legacy: find_stat(names, "MinionDamage"),
            minion_type_damage,
            minion_ele_damage: find_stat(names, "Minion:ElementalDamage"),
            minion_min_damage,
            minion_max_damage,
            minion_min_type_more,
            minion_max_type_more,
            minion_speed: find_stat(names, "Minion:Speed"),
            minion_speed_legacy: find_stat(names, "MinionSpeed"),
            minion_attack_speed: find_stat(names, "MinionAttackSpeed"),
            minion_cast_speed: find_stat(names, "MinionCastSpeed"),
            minion_action_speed: find_stat(names, "Minion:ActionSpeed"),
            minion_crit_chance: find_stat(names, "Minion:CritChance"),
            minion_crit_chance_legacy: find_stat(names, "MinionCritChance"),
            minion_crit_multiplier: find_stat(names, "Minion:CritMultiplier"),
            minion_crit_multiplier_legacy: find_stat(names, "MinionCritMultiplier"),
            minion_accuracy: find_stat(names, "Minion:Accuracy"),
            minion_hit_chance: find_stat(names, "Minion:HitChance"),
            minion_accuracy_equals_accuracy: find_stat(names, "MinionAccuracyEqualsAccuracy"),
            minion_life: find_stat(names, "Minion:Life"),
            minion_life_legacy: find_stat(names, "MinionLife"),
            minion_pen,
            minion_ele_pen: find_stat(names, "Minion:ElementalPenetration"),
            minion_deal_no_type,
            minion_convert_to,
            minion_skill_convert_to,
            minion_gain_as,
            minion_global_gain_as,
            minion_ele_gain_as,
            minion_non_chaos_gain_as,
            minion_ignite_chance: find_stat(names, "Minion:IgniteChance"),
            minion_bleed_chance: find_stat(names, "Minion:BleedChance"),
            minion_poison_chance: find_stat(names, "Minion:PoisonChance"),
            minion_ailment_magnitude: find_stat(names, "Minion:AilmentMagnitude"),
            active_minion_limit: find_stat(names, "ActiveMinionLimit"),
            active_skeleton_limit: find_stat(names, "ActiveSkeletonLimit"),
            active_raging_spirit_limit: find_stat(names, "ActiveRagingSpiritLimit"),
            active_zombie_limit: find_stat(names, "ActiveZombieLimit"),
            active_wolf_limit: find_stat(names, "ActiveWolfLimit"),
            active_living_lightning_limit: find_stat(names, "ActiveLivingLightningLimit"),
            active_infernal_hound_limit: find_stat(names, "ActiveInfernalHoundLimit"),
            active_unearth_limit: find_stat(names, "ActiveUnearthBoneConstructLimit"),
            ravenous_swarm_limit: find_stat(names, "RavenousSwarmLimit"),
            unique_beast_limit: find_stat(names, "UniqueBeastLimit"),
            minion_reservation_eff: find_stat(names, "MinionReservationEfficiency"),
            minion_spirit_res_eff: find_stat(names, "Minion:SpiritReservationEfficiency"),
            spirit_reservation_eff: find_stat(names, "SpiritReservationEfficiency"),
            reservation_eff: find_stat(names, "ReservationEfficiency"),
        }
    }
}

/// Raw per-slot armour/evasion/ES/ward/block gear base values (from item `armourData`).
#[derive(Clone, Debug, Default, PartialEq)]
pub struct SlotDefence {
    pub slot: String,
    pub armour: f64,
    pub evasion: f64,
    pub energy_shield: f64,
    pub ward: f64,
    pub block_chance: f64,
}

/// Slot-scoped defence modifier (e.g. `SlotName = "Body Armour"`, `80% increased Armour`).
#[derive(Clone, Debug, PartialEq)]
pub struct SlotDefenceMod {
    pub slot: String,
    pub stat_id: u16,
    pub mod_type: poe2_moddb::ModType,
    pub value: f64,
    /// Optional condition index into `ctx.player_conditions` (when `Some(true)` active).
    pub cond_active: bool,
}

/// Enemy damage category for EHP / defence estimations (`CalcDefence.lua`).
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum DamageCategory {
    Average,
    Melee,
    Projectile,
    Spell,
    SpellProjectile,
    Untyped,
    DamageOverTime,
}

impl DamageCategory {
    pub fn from_name(s: &str) -> Self {
        if s.eq_ignore_ascii_case("Melee") {
            Self::Melee
        } else if s.eq_ignore_ascii_case("Projectile") {
            Self::Projectile
        } else if s.eq_ignore_ascii_case("Spell") {
            Self::Spell
        } else if s.eq_ignore_ascii_case("SpellProjectile") {
            Self::SpellProjectile
        } else if s.eq_ignore_ascii_case("Untyped") {
            Self::Untyped
        } else if s.eq_ignore_ascii_case("DamageOverTime") {
            Self::DamageOverTime
        } else {
            Self::Average
        }
    }
}

/// Strictly non-derived raw inputs required by the full PoB2 calculation pipeline.
///
/// NOTE: None of PoB2's computed outputs (`Str/Dex/Int`, `Life/Mana/ES`, `Armour/Evasion`,
/// `Resist*`, `MaxHit*`, `TotalEHP`, `Speed`, `Crit*`, `HitChance`, `AverageDamage`,
/// `TotalDPS`, `ManaRegenRecovery`) are stored here or read from `snap.baseline`!
#[derive(Clone, Debug)]
pub struct RawEnvInputs {
    pub gear_armour: f64,
    pub gear_evasion: f64,
    pub gear_es: f64,
    pub gear_ward: f64,
    /// Per-slot raw gear base values (`Helmet`, `Gloves`, `Boots`, `Body Armour`, `Weapon 2`, `Weapon 3`).
    pub slot_defences: Vec<SlotDefence>,
    /// Slot-scoped (`SlotName` tag) defence mods evaluated per slot when summing gear defences.
    pub slot_defence_mods: Vec<SlotDefenceMod>,
    pub shield_block_chance: f64,
    pub req_str: f64,
    pub req_dex: f64,
    pub req_int: f64,
    pub spirit_reserved: f64,
    pub life_reserved: f64,
    pub mana_reserved: f64,
    pub enemy_level: f64,
    pub enemy_accuracy: f64,
    pub enemy_evasion: f64,
    pub enemy_armour: f64,
    pub enemy_block_chance: f64,
    pub enemy_ailment_threshold: f64,
    pub enemy_damage: [f64; 5],
    pub enemy_damage_mult: [f64; 5],
    pub enemy_pen: [f64; 5],
    pub enemy_overwhelm: [f64; 5],
    pub after_reduction_taken_multi: [f64; 5],
    pub taken_flat: [f64; 5],
    pub es_bypass: [f64; 5],
    pub armour_defense_override: f64,
    pub phys_damage_reduction_max: f64,
    pub vaal_arctic_armour_mitigation: f64,
    pub block_effect_pct: f64,
    pub disable_ehp_gain_on_block: bool,
    pub damage_category: DamageCategory,
    pub damage_category_average: bool,
    pub ehp_unlucky_worst_of: u32,
    pub enemy_crit_chance: f64,
    pub enemy_crit_effect: f64,
    pub enemy_crit_damage_pct: f64,
    pub mana_cost_base: f64,
    /// Optional explicit elemental armour application factors (Phys=1.0, others default 0.0).
    pub armour_applies_to_type_override: Option<[f64; 5]>,
    /// Optional override for flat `damageShiftTable` ONLY when snapshot lacked `*DamageTakenAs*` mods.
    pub damage_shift_override: Option<[[f64; 5]; 5]>,
    /// Pre-injected `player_db` source IDs to skip (e.g., `"Strength"`, `"Dexterity"`, `"Intelligence"`, `"Conversion"`).
    pub skip_player_source_ids: Vec<u32>,
    /// Optional overrides for raw non-ModDB stats carried in `rawOutputs` of a fixture.
    pub has_extra_raw_mods: bool,
    pub enemy_resist_override: Option<[f64; 5]>,
}

impl Default for RawEnvInputs {
    fn default() -> Self {
        Self {
            gear_armour: 0.0,
            gear_evasion: 0.0,
            gear_es: 0.0,
            gear_ward: 0.0,
            slot_defences: Vec::new(),
            slot_defence_mods: Vec::new(),
            shield_block_chance: 0.0,
            req_str: 0.0,
            req_dex: 0.0,
            req_int: 0.0,
            spirit_reserved: 0.0,
            life_reserved: 0.0,
            mana_reserved: 0.0,
            enemy_level: 82.0,
            enemy_accuracy: 100.0,
            enemy_evasion: 0.0,
            enemy_armour: 0.0,
            enemy_block_chance: 0.0,
            enemy_ailment_threshold: 0.0,
            enemy_damage: [100.0, 0.0, 0.0, 0.0, 0.0],
            enemy_damage_mult: [1.0; 5],
            enemy_pen: [0.0; 5],
            enemy_overwhelm: [0.0; 5],
            after_reduction_taken_multi: [1.0; 5],
            taken_flat: [0.0; 5],
            es_bypass: [0.0; 5],
            armour_defense_override: 0.0,
            phys_damage_reduction_max: 90.0,
            vaal_arctic_armour_mitigation: 0.0,
            block_effect_pct: 100.0,
            disable_ehp_gain_on_block: false,
            damage_category: DamageCategory::Average,
            damage_category_average: true,
            ehp_unlucky_worst_of: 1,
            enemy_crit_chance: 5.0,
            enemy_crit_effect: 1.0,
            enemy_crit_damage_pct: 30.0,
            mana_cost_base: 0.0,
            armour_applies_to_type_override: None,
            damage_shift_override: None,
            skip_player_source_ids: Vec::new(),
            has_extra_raw_mods: false,
            enemy_resist_override: None,
        }
    }
}

/// Optional extra raw fields supplied from a snapshot fixture (never derived outputs!).
#[derive(Clone, Debug, Default)]
pub struct RawEnvOverrides {
    pub shield_block_chance: Option<f64>,
    pub block_effect_pct: Option<f64>,
    pub vaal_arctic_armour_mitigation: Option<f64>,
    pub armour_applies_to_type: Option<[f64; 5]>,
    pub spirit_reserved: Option<f64>,
    pub life_reserved: Option<f64>,
    pub cooldown_base: Option<f64>,
    pub repeats: Option<f64>,
    pub trap_batch_size: Option<f64>,
    pub action_speed_mod_override: Option<f64>,
    pub mana_cost_base: Option<f64>,
    pub damage_shift_override: Option<[[f64; 5]; 5]>,
    pub enemy_resist_override: Option<[f64; 5]>,
}

impl RawEnvInputs {
    /// Extract ONLY raw non-derived inputs from `BuildSnapshot` (NEVER reads computed outputs!).
    pub fn from_snapshot_raw(
        snap: &BuildSnapshot,
        source_names: &[String],
        overrides: &RawEnvOverrides,
    ) -> Self {
        let b = &snap.baseline;
        let sm = &snap.skill_meta;
        let mut skip_ids = Vec::new();
        for (idx, name) in source_names.iter().enumerate() {
            if name == "Strength"
                || name == "Dexterity"
                || name == "Intelligence"
                || name == "Conversion"
            {
                skip_ids.push(idx as u32);
            }
        }
        Self {
            gear_armour: b.gear_armour,
            gear_evasion: b.gear_evasion,
            gear_es: b.gear_es,
            gear_ward: b.gear_ward,
            slot_defences: Vec::new(),
            slot_defence_mods: Vec::new(),
            shield_block_chance: overrides.shield_block_chance.unwrap_or(0.0),
            req_str: b.req_str,
            req_dex: b.req_dex,
            req_int: b.req_int,
            spirit_reserved: overrides.spirit_reserved.unwrap_or(0.0),
            life_reserved: overrides.life_reserved.unwrap_or(0.0),
            mana_reserved: 0.0,
            enemy_level: sm.enemy_level,
            enemy_accuracy: sm.enemy_accuracy,
            enemy_evasion: sm.enemy_evasion,
            enemy_armour: 0.0,
            enemy_block_chance: sm.enemy_block_chance,
            enemy_ailment_threshold: 0.0,
            enemy_damage: b.enemy_damage,
            enemy_damage_mult: b.enemy_damage_mult,
            enemy_pen: b.enemy_pen,
            enemy_overwhelm: b.enemy_overwhelm,
            after_reduction_taken_multi: b.after_reduction_taken_multi,
            taken_flat: b.taken_flat,
            es_bypass: b.es_bypass,
            armour_defense_override: b.armour_defense,
            phys_damage_reduction_max: if b.phys_damage_reduction_max > 0.0 {
                b.phys_damage_reduction_max
            } else {
                90.0
            },
            vaal_arctic_armour_mitigation: overrides.vaal_arctic_armour_mitigation.unwrap_or(0.0),
            block_effect_pct: overrides.block_effect_pct.unwrap_or(100.0),
            disable_ehp_gain_on_block: false,
            damage_category: if b.damage_category_average {
                DamageCategory::Average
            } else {
                DamageCategory::Melee
            },
            damage_category_average: b.damage_category_average,
            ehp_unlucky_worst_of: 1,
            enemy_crit_chance: 5.0,
            enemy_crit_effect: 1.0,
            enemy_crit_damage_pct: 30.0,
            mana_cost_base: overrides.mana_cost_base.unwrap_or(0.0),
            armour_applies_to_type_override: overrides.armour_applies_to_type,
            damage_shift_override: overrides.damage_shift_override,
            skip_player_source_ids: skip_ids,
            has_extra_raw_mods: false,
            enemy_resist_override: overrides.enemy_resist_override,
        }
    }
}

/// Attribute requirement satisfaction report.
#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct ReqCheck {
    pub req_str: f64,
    pub req_dex: f64,
    pub req_int: f64,
    pub meets_str: bool,
    pub meets_dex: bool,
    pub meets_int: bool,
}

/// Spirit pool and reservation summary.
#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct SpiritState {
    pub total: f64,
    pub reserved: f64,
    pub unreserved: f64,
}

/// Additional active skill group included in multi-group `FullDPS`.
#[derive(Clone, Debug)]
pub struct ExtraFullDpsGroup {
    pub skill: ActiveSkillConfig,
    pub skill_db: ModDB,
    pub minion_db: ModDB,
    pub active_count: u32,
    /// Optional per-group skill type bit-vec to swap into `ctx.skill_types` during evaluation.
    pub skill_types: Vec<bool>,
    /// True if this group hits an unmodeled exotic mechanic requiring PoB2 oracle fallback.
    pub unsupported_exotic: bool,
}

impl Default for ExtraFullDpsGroup {
    fn default() -> Self {
        Self {
            skill: ActiveSkillConfig::default(),
            skill_db: ModDB::default(),
            minion_db: ModDB::default(),
            active_count: 1,
            skill_types: Vec::new(),
            unsupported_exotic: false,
        }
    }
}

/// Reusable zero-GC calculation environment (mirrors `env` from `CalcSetup.lua`).
#[derive(Clone, Debug)]
pub struct CalcEnv {
    pub player_db: ModDB,
    pub skill_db: ModDB,
    pub enemy_db: ModDB,
    /// Innate minion skill / actor ModDB for the active minion skill (isolated from player non-minion mods).
    pub minion_db: ModDB,
    /// Additional `includeInFullDPS` skill groups for multi-group `FullDPS` evaluation.
    pub extra_full_dps_groups: Vec<ExtraFullDpsGroup>,
    /// Last computed unreserved Spirit (set in `perform` before `compute_offence` for reserving minion count).
    pub last_unreserved_spirit: f64,
    /// Scratch `EvalContext` updated in-place during `perform` (attributes, pools, conditions).
    pub ctx: EvalContext,
    /// Pre-swapped `EvalContext` for `enemy_db` queries (so `Condition` / `Multiplier` read `enemy_*`).
    pub enemy_ctx: EvalContext,
    pub stats: WellKnownStats,
    pub extra: ExtraStats,
    pub skill: ActiveSkillConfig,
    pub raw: RawEnvInputs,
    pub keystones: Vec<String>,
    pub has_self_cast_flag: bool,
    /// Optional condition IDs for post-hit defence evaluation (`BeenHitRecently`, `DeflectedRecently`).
    pub cond_been_hit_recently: Option<u32>,
    pub cond_deflected_recently: Option<u32>,
    /// Base context snapshot copied back when reusing `CalcEnv` across evaluations.
    base_player_stats: Vec<f64>,
}

impl CalcEnv {
    pub fn new(
        stat_names: &[String],
        player_db: ModDB,
        skill_db: ModDB,
        enemy_db: ModDB,
        ctx: EvalContext,
        skill: ActiveSkillConfig,
        raw: RawEnvInputs,
        keystones: Vec<String>,
    ) -> Self {
        let stats = WellKnownStats::resolve(stat_names);
        let extra = ExtraStats::resolve(stat_names);
        let base_player_stats = if ctx.player_stats.len() < stat_names.len() {
            let mut v = ctx.player_stats.clone();
            v.resize(stat_names.len(), 0.0);
            v
        } else {
            ctx.player_stats.clone()
        };
        let mut out_ctx = ctx;
        if out_ctx.player_stats.len() < stat_names.len() {
            out_ctx.player_stats.resize(stat_names.len(), 0.0);
        }
        let enemy_ctx = EvalContext {
            flags: 0,
            kw_flags: 0,
            skill_dist: out_ctx.skill_dist,
            player_conditions: out_ctx.enemy_conditions.clone(),
            enemy_conditions: out_ctx.player_conditions.clone(),
            skill_flags: out_ctx.skill_flags.clone(),
            skill_types: out_ctx.skill_types.clone(),
            player_multipliers: out_ctx.enemy_multipliers.clone(),
            enemy_multipliers: out_ctx.player_multipliers.clone(),
            player_stats: out_ctx.enemy_stats.clone(),
            enemy_stats: out_ctx.player_stats.clone(),
        };
        Self {
            player_db,
            skill_db,
            enemy_db,
            minion_db: ModDB::default(),
            extra_full_dps_groups: Vec::new(),
            last_unreserved_spirit: 0.0,
            ctx: out_ctx,
            enemy_ctx,
            stats,
            extra,
            skill,
            raw,
            keystones,
            has_self_cast_flag: true,
            cond_been_hit_recently: None,
            cond_deflected_recently: None,
            base_player_stats,
        }
    }

    /// Build a `CalcEnv` from a `BuildSnapshot`, intentionally ignoring ALL derived baseline fields!
    pub fn from_snapshot_raw(
        snap: &BuildSnapshot,
        source_names: &[String],
        overrides: &RawEnvOverrides,
    ) -> Self {
        let sm = &snap.skill_meta;
        let flags = SkillFlags {
            attack: sm.is_attack,
            spell: sm.is_spell,
            melee: sm.is_melee,
            projectile: sm.is_projectile,
            area: sm.is_area,
            dot: sm.is_dot,
            hit: !sm.is_dot || sm.is_attack || sm.is_spell,
            self_cast: !sm.has_triggers_or_minions,
            dual_wielding: sm.is_dual_wielding,
            both_weapon_attack: sm.is_dual_wielding,
            show_average: sm.show_average,
            use_full_dps: sm.use_full_dps,
            has_triggers_or_minions: sm.has_triggers_or_minions,
            ..SkillFlags::default()
        };
        let (mf, kf) = if sm.mod_flags != 0 || sm.kw_flags != 0 {
            (sm.mod_flags, sm.kw_flags)
        } else {
            flags.derive_mod_and_kw_flags()
        };
        let skill = ActiveSkillConfig {
            main_socket_group: sm.main_socket_group,
            skill_name: sm.skill_name.clone(),
            flags,
            mod_flags: mf,
            kw_flags: kf,
            full_dps_groups: sm.full_dps_groups,
            active_skill_count: sm.active_skill_count,
            base_min: sm.base_min,
            base_max: sm.base_max,
            offhand_base_min: [0.0; 5],
            offhand_base_max: [0.0; 5],
            has_offhand_base: false,
            source_min: [0.0; 5],
            source_max: [0.0; 5],
            has_source_damage: false,
            base_multiplier: sm.base_multiplier,
            damage_effectiveness: sm.damage_effectiveness,
            base_crit: sm.base_crit,
            offhand_base_crit: 0.0,
            crit_chance_cap: sm.crit_chance_cap,
            base_time: sm.base_time,
            action_speed_mod_override: overrides.action_speed_mod_override,
            cooldown_base: overrides.cooldown_base.unwrap_or(0.0),
            cooldown_override: 0.0,
            stored_uses: 1,
            repeats: overrides.repeats.unwrap_or(1.0),
            trap_batch_size: overrides.trap_batch_size.unwrap_or(1.0),
            mana_cost_base: overrides.mana_cost_base.unwrap_or(0.0),
            dps_multiplier: sm.dps_multiplier,
            quantity_multiplier: sm.quantity_multiplier,
            cull_multiplier: sm.cull_multiplier,
            reservation_dps_multiplier: sm.reservation_dps_multiplier,
            max_stages: 0.0,
            channel_time_multiplier: 0.0,
            hit_time_multiplier: 0.0,
            min_channel_time: 0.0,
            hit_time_override: 0.0,
            max_hit_rate_per_enemy: 0.0,
            time_override: 0.0,
            reload_time: 0.0,
            shots_per_reload: 0.0,
            additional_attack_time: 0.0,
            attack_speed_multiplier: 0.0,
            attack_speed_final: 0.0,
            skill_attack_time_more: 1.0,
            skill_data_attack_time_ms: 0.0,
            skill_data_cast_time: 1.0,
            shield_wall_limit: 0.0,
            totem_limit: 0.0,
            mh_attack_cond: None,
            oh_attack_cond: None,
            crit_strike_cond: None,
            pre_built_conversion: Some(sm.conversion.clone()),
            skill_damage_base_added_min: [0.0; 5],
            skill_damage_base_added_max: [0.0; 5],
            energy_per_cast_time_ms: 0.0,
            trigger_max_energy: 0.0,
            minion: None,
        };
        let raw = RawEnvInputs::from_snapshot_raw(snap, source_names, overrides);
        let mut ctx = snap.ctx.clone();
        ctx.flags = mf;
        ctx.kw_flags = kf;
        let len = snap.stat_names.len();
        if ctx.player_stats.len() < len {
            ctx.player_stats.resize(len, 0.0);
        }
        let base_player_stats = ctx.player_stats.clone();
        let enemy_ctx = EvalContext {
            flags: 0,
            kw_flags: 0,
            skill_dist: ctx.skill_dist,
            player_conditions: ctx.enemy_conditions.clone(),
            enemy_conditions: ctx.player_conditions.clone(),
            skill_flags: ctx.skill_flags.clone(),
            skill_types: ctx.skill_types.clone(),
            player_multipliers: ctx.enemy_multipliers.clone(),
            enemy_multipliers: ctx.player_multipliers.clone(),
            player_stats: ctx.enemy_stats.clone(),
            enemy_stats: ctx.player_stats.clone(),
        };
        Self {
            player_db: snap.player_db.clone(),
            skill_db: snap.skill_db.clone(),
            enemy_db: snap.enemy_db.clone(),
            minion_db: ModDB::default(),
            extra_full_dps_groups: Vec::new(),
            last_unreserved_spirit: 0.0,
            ctx,
            enemy_ctx,
            stats: snap.stats.clone(),
            extra: ExtraStats::resolve(&snap.stat_names),
            skill,
            raw,
            keystones: snap.keystones.clone(),
            has_self_cast_flag: true,
            cond_been_hit_recently: None,
            cond_deflected_recently: None,
            base_player_stats,
        }
    }

    /// Reset scratch player stats before a fresh `perform` pass (zero allocations).
    #[inline]
    pub fn reset_scratch(&mut self) {
        let n = self.base_player_stats.len().min(self.ctx.player_stats.len());
        self.ctx.player_stats[..n].copy_from_slice(&self.base_player_stats[..n]);
    }

    #[inline(always)]
    pub fn set_player_stat(&mut self, stat_id: u16, value: f64) {
        if stat_id != STAT_UNSET {
            let idx = stat_id as usize;
            if idx < self.ctx.player_stats.len() {
                self.ctx.player_stats[idx] = value;
            }
            if idx < self.enemy_ctx.enemy_stats.len() {
                self.enemy_ctx.enemy_stats[idx] = value;
            }
        }
    }

    /// Player-only view (with `flags = 0, kw_flags = 0`, matching PoB2 `modDB:Sum(..., nil, ...)`).
    /// Skips pre-injected `"Strength"`/`"Dexterity"`/`"Intelligence"`/`"Conversion"` source IDs.
    #[inline(always)]
    pub fn player_view(&self) -> QueryView<'_> {
        self.player_db
            .query(&self.ctx)
            .with_flags(0, 0)
            .with_overlay(&[], &[], &[], &[], &[], &self.raw.skip_player_source_ids)
    }

    /// Merged `skill_db` layered over `player_db` view using active skill `ModFlag`/`KeywordFlag`.
    #[inline(always)]
    pub fn skill_view(&self) -> QueryView<'_> {
        self.player_db
            .query(&self.ctx)
            .with_flags(self.skill.mod_flags, self.skill.kw_flags)
            .with_extra_layer(&self.skill_db)
            .with_overlay(&[], &[], &[], &[], &[], &self.raw.skip_player_source_ids)
    }

    /// Enemy `enemy_db` view (with swapped `enemy_ctx` so `Condition`/`Multiplier` read `enemy_*`!).
    #[inline(always)]
    pub fn enemy_view(&self) -> QueryView<'_> {
        self.enemy_db.query(&self.enemy_ctx).with_flags(0, 0)
    }

    /// Enemy `enemy_db` view using active skill `ModFlag`/`KeywordFlag` (matches `CalcOffence.lua:5100`).
    #[inline(always)]
    pub fn enemy_hit_view(&self) -> QueryView<'_> {
        self.enemy_db
            .query(&self.enemy_ctx)
            .with_flags(self.skill.mod_flags, self.skill.kw_flags)
    }

    /// Enemy `enemy_db` view for DoT/ailment queries (`CalcOffence.lua:6430`).
    #[inline(always)]
    pub fn enemy_dot_view(&self, mod_flags: u64, kw_flags: u32) -> QueryView<'_> {
        self.enemy_db
            .query(&self.enemy_ctx)
            .with_flags(mod_flags, kw_flags)
    }

    /// Ailment-specific `skill_db` layered over `player_db` view matching `CalcOffence.lua:6255`.
    #[inline(always)]
    pub fn ailment_view(&self, mod_flags: u64, kw_flags: u32) -> QueryView<'_> {
        self.player_db
            .query(&self.ctx)
            .with_flags(mod_flags, kw_flags)
            .with_extra_layer(&self.skill_db)
            .with_overlay(&[], &[], &[], &[], &[], &self.raw.skip_player_source_ids)
    }

    /// Minion-specific `Minion:*` / `Active*Limit` view (`skill_db` layered over `player_db`).
    /// Used exclusively for `Minion:*`, `MinionDamage`, `MinionSpeed`, `ActiveMinionLimit`, etc.
    #[inline(always)]
    pub fn minion_player_view(&self, mod_flags: u64, kw_flags: u32) -> QueryView<'_> {
        self.player_db
            .query(&self.ctx)
            .with_flags(mod_flags, kw_flags)
            .with_extra_layer(&self.skill_db)
            .with_overlay(&[], &[], &[], &[], &[], &self.raw.skip_player_source_ids)
    }

    /// Minion actor + linked support gems view (`skill_db` layered over `minion_db`,
    /// intentionally EXCLUDING `player_db` so non-minion player mods never leak onto minions!).
    #[inline(always)]
    pub fn minion_skill_view(&self, mod_flags: u64, kw_flags: u32) -> QueryView<'_> {
        self.minion_db
            .query(&self.ctx)
            .with_flags(mod_flags, kw_flags)
            .with_extra_layer(&self.skill_db)
    }

    /// Check attribute requirements against computed `Str`/`Dex`/`Int`.
    #[inline]
    pub fn check_requirements(&self, str_val: f64, dex_val: f64, int_val: f64) -> ReqCheck {
        ReqCheck {
            req_str: self.raw.req_str,
            req_dex: self.raw.req_dex,
            req_int: self.raw.req_int,
            meets_str: self.raw.req_str <= 0.0 || str_val + 1e-6 >= self.raw.req_str,
            meets_dex: self.raw.req_dex <= 0.0 || dex_val + 1e-6 >= self.raw.req_dex,
            meets_int: self.raw.req_int <= 0.0 || int_val + 1e-6 >= self.raw.req_int,
        }
    }

    /// Compute Spirit total / reserved / unreserved bookkeeping.
    #[inline]
    pub fn compute_spirit(&self, total_spirit: f64) -> SpiritState {
        let pv = self.player_view();
        let db_res = if self.extra.spirit_reserved != STAT_UNSET {
            pv.sum(poe2_moddb::ModType::Base, self.extra.spirit_reserved)
        } else {
            0.0
        };
        let reserved = self.raw.spirit_reserved + db_res;
        SpiritState {
            total: total_spirit,
            reserved,
            unreserved: total_spirit - reserved,
        }
    }
}
