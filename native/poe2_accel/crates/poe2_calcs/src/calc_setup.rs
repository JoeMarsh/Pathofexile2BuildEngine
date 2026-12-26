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
    pub zealots_oath: u16,
    pub double_body_armour_defence: u16,
    pub unbreakable: u16,
    pub cannot_block_attacks: u16,
    pub cannot_block_spells: u16,
    pub cannot_be_blocked: u16,
    pub block_effect: u16,
    pub reduce_enemy_block: u16,
    pub life_loss_prevented: u16,
    pub evade_chance_max: u16,
    pub enemy_hit_chance: u16,
    pub enemy_cannot_be_evaded: u16,
    // Damage taken as [src][dst] (Phys, Light, Cold, Fire, Chaos)
    pub taken_as: [[u16; 5]; 5],
    pub hit_taken_as: [[u16; 5]; 5],
    pub ele_taken_as: [u16; 5],
    pub ele_hit_taken_as: [u16; 5],
    // Taken multipliers / bypass / armour-applies-to-ele
    pub dmg_taken: u16,
    pub dmg_taken_type: [u16; 5],
    pub ele_dmg_taken: u16,
    pub hit_dmg_taken: u16,
    pub dot_dmg_taken: u16,
    pub dot_dmg_taken_type: [u16; 5],
    pub armour_applies_to_ele: [u16; 5],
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
    pub spell_suppression_chance: u16,
    pub spell_suppression_effect: u16,
    // Cooldown / triggers
    pub cooldown_recovery: u16,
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
    // Mana cost
    pub mana_cost_more: u16,
    pub dexterity_acc_override: u16,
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
        let mut armour_applies_to_ele = [STAT_UNSET; 5];
        let mut es_bypass = [STAT_UNSET; 5];
        let mut enemy_pen = [STAT_UNSET; 5];
        let mut enemy_overwhelm = [STAT_UNSET; 5];
        let mut min_type_more = [STAT_UNSET; 5];
        let mut max_type_more = [STAT_UNSET; 5];
        let mut enemy_resist = [STAT_UNSET; 5];

        for i in 0..5 {
            let dt = DMG_NAMES[i];
            ele_taken_as[i] = find_concat2(names, "ElementalDamageTakenAs", dt);
            ele_hit_taken_as[i] = find_concat2(names, "ElementalDamageFromHitsTakenAs", dt);
            dmg_taken_type[i] = find_concat2(names, dt, "DamageTaken");
            dot_dmg_taken_type[i] = find_concat2(names, dt, "DamageTakenOverTime");
            armour_applies_to_ele[i] = find_concat2(names, "ArmourAppliesTo", dt);
            es_bypass[i] = find_concat2(names, dt, "EnergyShieldBypass");
            enemy_pen[i] = find_concat2(names, dt, "Penetration");
            enemy_overwhelm[i] = find_concat2(names, dt, "DamageReductionOverwhelm");
            min_type_more[i] = find_concat3(names, "Min", dt, "Damage");
            max_type_more[i] = find_concat3(names, "Max", dt, "Damage");
            enemy_resist[i] = find_concat2(names, dt, "Resist");
            for j in 0..5 {
                if i != j {
                    let dst = DMG_NAMES[j];
                    taken_as[i][j] = find_concat3(names, dt, "DamageTakenAs", dst);
                    hit_taken_as[i][j] = find_concat3(names, dt, "DamageFromHitsTakenAs", dst);
                }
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
            zealots_oath: find_stat(names, "ZealotsOath"),
            double_body_armour_defence: find_stat(names, "DoubleBodyArmourDefence"),
            unbreakable: find_stat(names, "Unbreakable"),
            cannot_block_attacks: find_stat(names, "CannotBlockAttacks"),
            cannot_block_spells: find_stat(names, "CannotBlockSpells"),
            cannot_be_blocked: find_stat(names, "CannotBeBlocked"),
            block_effect: find_stat(names, "BlockEffect"),
            reduce_enemy_block: find_stat(names, "reduceEnemyBlock"),
            life_loss_prevented: find_stat(names, "LifeLossPrevented"),
            evade_chance_max: find_stat(names, "EvadeChanceMax"),
            enemy_hit_chance: find_stat(names, "HitChance"),
            enemy_cannot_be_evaded: find_stat(names, "CannotBeEvaded"),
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
            armour_applies_to_ele,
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
            spell_suppression_chance: find_stat(names, "SpellSuppressionChance"),
            spell_suppression_effect: find_stat(names, "SpellSuppressionEffect"),
            cooldown_recovery: find_stat(names, "CooldownRecovery"),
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
    pub shield_block_chance: f64,
    pub req_str: f64,
    pub req_dex: f64,
    pub req_int: f64,
    pub spirit_reserved: f64,
    pub life_reserved: f64,
    pub enemy_level: f64,
    pub enemy_accuracy: f64,
    pub enemy_evasion: f64,
    pub enemy_block_chance: f64,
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
    pub damage_category_average: bool,
    pub ehp_unlucky_worst_of: u32,
    pub enemy_crit_chance: f64,
    pub enemy_crit_effect: f64,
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
            shield_block_chance: 0.0,
            req_str: 0.0,
            req_dex: 0.0,
            req_int: 0.0,
            spirit_reserved: 0.0,
            life_reserved: 0.0,
            enemy_level: 82.0,
            enemy_accuracy: 100.0,
            enemy_evasion: 0.0,
            enemy_block_chance: 0.0,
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
            damage_category_average: true,
            ehp_unlucky_worst_of: 1,
            enemy_crit_chance: 0.0,
            enemy_crit_effect: 1.0,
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
            shield_block_chance: overrides.shield_block_chance.unwrap_or(0.0),
            req_str: b.req_str,
            req_dex: b.req_dex,
            req_int: b.req_int,
            spirit_reserved: overrides.spirit_reserved.unwrap_or(0.0),
            life_reserved: overrides.life_reserved.unwrap_or(0.0),
            enemy_level: sm.enemy_level,
            enemy_accuracy: sm.enemy_accuracy,
            enemy_evasion: sm.enemy_evasion,
            enemy_block_chance: sm.enemy_block_chance,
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
            damage_category_average: b.damage_category_average,
            ehp_unlucky_worst_of: 1,
            enemy_crit_chance: 0.0,
            enemy_crit_effect: 1.0,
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

/// Reusable zero-GC calculation environment (mirrors `env` from `CalcSetup.lua`).
#[derive(Clone, Debug)]
pub struct CalcEnv {
    pub player_db: ModDB,
    pub skill_db: ModDB,
    pub enemy_db: ModDB,
    /// Scratch `EvalContext` updated in-place during `perform` (attributes, pools, conditions).
    pub ctx: EvalContext,
    pub stats: WellKnownStats,
    pub extra: ExtraStats,
    pub skill: ActiveSkillConfig,
    pub raw: RawEnvInputs,
    pub keystones: Vec<String>,
    pub has_self_cast_flag: bool,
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
        Self {
            player_db,
            skill_db,
            enemy_db,
            ctx: out_ctx,
            stats,
            extra,
            skill,
            raw,
            keystones,
            has_self_cast_flag: true,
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
            source_min: [0.0; 5],
            source_max: [0.0; 5],
            has_source_damage: false,
            base_multiplier: sm.base_multiplier,
            damage_effectiveness: sm.damage_effectiveness,
            base_crit: sm.base_crit,
            crit_chance_cap: sm.crit_chance_cap,
            base_time: sm.base_time,
            action_speed_mod_override: overrides.action_speed_mod_override,
            cooldown_base: overrides.cooldown_base.unwrap_or(0.0),
            stored_uses: 1,
            repeats: overrides.repeats.unwrap_or(1.0),
            trap_batch_size: overrides.trap_batch_size.unwrap_or(1.0),
            mana_cost_base: overrides.mana_cost_base.unwrap_or(0.0),
            dps_multiplier: sm.dps_multiplier,
            quantity_multiplier: sm.quantity_multiplier,
            cull_multiplier: sm.cull_multiplier,
            reservation_dps_multiplier: sm.reservation_dps_multiplier,
            pre_built_conversion: Some(sm.conversion.clone()),
            skill_damage_base_added_min: [0.0; 5],
            skill_damage_base_added_max: [0.0; 5],
            energy_per_cast_time_ms: 0.0,
            trigger_max_energy: 0.0,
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
        Self {
            player_db: snap.player_db.clone(),
            skill_db: snap.skill_db.clone(),
            enemy_db: snap.enemy_db.clone(),
            ctx,
            stats: snap.stats.clone(),
            extra: ExtraStats::resolve(&snap.stat_names),
            skill,
            raw,
            keystones: snap.keystones.clone(),
            has_self_cast_flag: true,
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

    /// Enemy `enemy_db` view (with `flags = 0, kw_flags = 0`).
    #[inline(always)]
    pub fn enemy_view(&self) -> QueryView<'_> {
        self.enemy_db.query(&self.ctx).with_flags(0, 0)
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
