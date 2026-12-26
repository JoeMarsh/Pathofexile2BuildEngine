//! Snapshot, skill metadata, baseline outputs, candidate deltas, and guard flags.

use alloc::string::String;
use alloc::vec::Vec;

use crate::mod_db::{EvalContext, Mod, ModDB, ModTag, WellKnownStats};

/// PoE2 damage type order matching `CalcOffence.lua`:
/// Physical -> Lightning -> Cold -> Fire -> Chaos.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(usize)]
pub enum DamageType {
    Physical = 0,
    Lightning = 1,
    Cold = 2,
    Fire = 3,
    Chaos = 4,
}

impl DamageType {
    pub const ALL: [DamageType; 5] = [
        DamageType::Physical,
        DamageType::Lightning,
        DamageType::Cold,
        DamageType::Fire,
        DamageType::Chaos,
    ];

    #[inline(always)]
    pub fn is_elemental(self) -> bool {
        matches!(
            self,
            DamageType::Lightning | DamageType::Cold | DamageType::Fire
        )
    }
}

/// Bitflags explaining why a candidate delta trapped to `EvalStatus::NeedsOracle`.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq)]
#[repr(transparent)]
pub struct GuardFlags(pub u32);

impl GuardFlags {
    pub const NONE: Self = Self(0);
    pub const KEYSTONE: u32 = 1 << 0;
    pub const JEWEL_SOCKET: u32 = 1 << 1;
    pub const UNSUPPORTED_MOD: u32 = 1 << 2;
    pub const UNSUPPORTED_TAG: u32 = 1 << 3;
    pub const CONVERSION: u32 = 1 << 4;
    pub const EXOTIC_STAT: u32 = 1 << 5;
    pub const WEAPON_CHANGE: u32 = 1 << 6;
    pub const SKILL_GRANT: u32 = 1 << 7;
    pub const TRIGGER_OR_MINION: u32 = 1 << 8;
    pub const ATTRIBUTE_SHORTFALL: u32 = 1 << 9;
    pub const LIST_MOD: u32 = 1 << 10;
    pub const OVERRIDE_STRUCTURAL: u32 = 1 << 11;
    pub const DUAL_WIELD: u32 = 1 << 12;
    pub const AILMENT_DOMINANT: u32 = 1 << 13;

    #[inline(always)]
    pub fn set(&mut self, flag: u32) {
        self.0 |= flag;
    }

    #[inline(always)]
    pub fn contains(&self, flag: u32) -> bool {
        (self.0 & flag) != 0
    }

    #[inline(always)]
    pub fn is_empty(&self) -> bool {
        self.0 == 0
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum EvalStatus {
    Exact = 0,
    NeedsOracle = 1,
}

/// 5x5 conversion & gain-as-extra matrix in PoE2 damage order (Phys, Light, Cold, Fire, Chaos).
#[derive(Clone, Debug, PartialEq)]
pub struct ConversionMatrix {
    /// Fraction of `from` converted to `to` (`convert[from][to]`).
    pub convert: [[f64; 5]; 5],
    /// Unconverted remainder fraction of `from` (`1 - sum_to convert[from][to]`).
    pub remain: [f64; 5],
    /// Fraction of `from` gained as extra `to` (`gain[from][to]`).
    pub gain: [[f64; 5]; 5],
}

impl Default for ConversionMatrix {
    fn default() -> Self {
        Self {
            convert: [[0.0; 5]; 5],
            remain: [1.0; 5],
            gain: [[0.0; 5]; 5],
        }
    }
}

#[derive(Clone, Debug)]
pub struct SkillMeta {
    pub main_socket_group: u32,
    pub skill_name: String,
    pub is_attack: bool,
    pub is_spell: bool,
    pub is_melee: bool,
    pub is_projectile: bool,
    pub is_area: bool,
    pub is_dot: bool,
    pub is_dual_wielding: bool,
    pub show_average: bool,
    pub use_full_dps: bool,
    pub full_dps_groups: u32,
    pub active_skill_count: u32,
    pub has_triggers_or_minions: bool,
    pub mod_flags: u64,
    pub kw_flags: u32,
    /// Per-type base min/max damage before conversion/inc/more (after baseMultiplier & added dmg).
    pub base_min: [f64; 5],
    pub base_max: [f64; 5],
    /// Per-type summed base min/max after PoB2 conversion/gain-as-extra.
    pub summed_min: [f64; 5],
    pub summed_max: [f64; 5],
    /// Per-type final hit average reported by PoB2.
    pub hit_avg: [f64; 5],
    pub base_multiplier: f64,
    pub damage_effectiveness: f64,
    pub base_crit: f64,
    pub crit_chance_cap: f64,
    pub base_time: f64,
    pub action_speed_mod: f64,
    pub dps_multiplier: f64,
    pub quantity_multiplier: f64,
    pub cull_multiplier: f64,
    pub reservation_dps_multiplier: f64,
    pub enemy_evasion: f64,
    pub enemy_accuracy: f64,
    pub enemy_block_chance: f64,
    pub enemy_level: f64,
    pub conversion: ConversionMatrix,
}

impl Default for SkillMeta {
    fn default() -> Self {
        Self {
            main_socket_group: 1,
            skill_name: String::new(),
            is_attack: false,
            is_spell: true,
            is_melee: false,
            is_projectile: false,
            is_area: false,
            is_dot: false,
            is_dual_wielding: false,
            show_average: false,
            use_full_dps: false,
            full_dps_groups: 0,
            active_skill_count: 1,
            has_triggers_or_minions: false,
            mod_flags: 0,
            kw_flags: 0,
            base_min: [0.0; 5],
            base_max: [0.0; 5],
            summed_min: [0.0; 5],
            summed_max: [0.0; 5],
            hit_avg: [0.0; 5],
            base_multiplier: 1.0,
            damage_effectiveness: 1.0,
            base_crit: 5.0,
            crit_chance_cap: 100.0,
            base_time: 1.0,
            action_speed_mod: 1.0,
            dps_multiplier: 1.0,
            quantity_multiplier: 1.0,
            cull_multiplier: 1.0,
            reservation_dps_multiplier: 1.0,
            enemy_evasion: 0.0,
            enemy_accuracy: 100.0,
            enemy_block_chance: 0.0,
            enemy_level: 82.0,
            conversion: ConversionMatrix::default(),
        }
    }
}

/// Exact `player.output` snapshot anchored from PoB2 Preview.
#[derive(Clone, Debug)]
pub struct BaselineOutputs {
    pub str_val: f64,
    pub dex_val: f64,
    pub int_val: f64,
    pub req_str: f64,
    pub req_dex: f64,
    pub req_int: f64,

    pub life: f64,
    pub mana: f64,
    pub energy_shield: f64,
    pub ward: f64,
    pub spirit: f64,
    pub spirit_unreserved: f64,

    pub armour: f64,
    pub evasion: f64,
    pub gear_armour: f64,
    pub gear_evasion: f64,
    pub gear_es: f64,
    pub gear_ward: f64,

    pub block_chance: f64,
    pub block_chance_max: f64,
    pub spell_block_chance: f64,
    pub spell_block_chance_max: f64,
    pub evade_chance: f64,
    pub melee_evade_chance: f64,
    pub projectile_evade_chance: f64,
    pub spell_evade_chance: f64,
    pub spell_projectile_evade_chance: f64,
    pub deflection_rating: f64,
    pub deflect_chance: f64,
    pub deflect_effect: f64,

    /// Resists indexed by `DamageType` (index 0 Phys unused, 1=Light, 2=Cold, 3=Fire, 4=Chaos).
    pub resist: [f64; 5],
    pub resist_total: [f64; 5],
    pub resist_overcap: [f64; 5],
    pub resist_max: [f64; 5],

    pub total_ehp: f64,
    pub max_hit: [f64; 5], // Phys, Light, Cold, Fire, Chaos
    pub total_hit_pool: [f64; 5],
    pub taken_hit: [f64; 5],
    pub enemy_damage: [f64; 5],
    pub enemy_damage_mult: [f64; 5],
    pub enemy_pen: [f64; 5],
    pub enemy_overwhelm: [f64; 5],
    pub after_reduction_taken_multi: [f64; 5],
    pub taken_flat: [f64; 5],
    pub es_bypass: [f64; 5],
    pub phys_damage_reduction_max: f64,
    pub phys_flat_dr: f64,
    pub armour_defense: f64,
    pub damage_shift: [[f64; 5]; 5], // [src][dst] in percent 0..100
    pub total_enemy_damage_in: f64,
    pub configured_not_hit_chance: f64,
    pub configured_damage_chance: f64,
    pub number_of_damaging_hits: f64,
    pub damage_category_average: bool,

    pub speed: f64,
    pub hit_speed: f64,
    pub crit_chance: f64,
    pub crit_multiplier: f64,
    pub accuracy: f64,
    pub accuracy_hit_chance: f64,
    pub hit_chance: f64,
    pub average_hit: f64,
    pub average_damage: f64,
    pub total_dps: f64,
    pub total_dot_dps: f64,
    pub combined_dps: f64,
    pub full_dps: f64,
    pub minion_combined_dps: f64,

    pub mana_regen_recovery: f64,
    pub life_regen_recovery: f64,
    pub es_regen_recovery: f64,
    pub mana_cost: f64,

    pub chaos_inoculation: bool,
    pub chaos_not_double_es: bool,
    pub cannot_have_es: bool,
    pub iron_reflexes: bool,
    pub mind_over_matter: bool,
    pub any_taken_reflect: bool,
}

impl Default for BaselineOutputs {
    fn default() -> Self {
        let mut shift = [[0.0; 5]; 5];
        for i in 0..5 {
            shift[i][i] = 100.0;
        }
        Self {
            str_val: 20.0,
            dex_val: 20.0,
            int_val: 20.0,
            req_str: 0.0,
            req_dex: 0.0,
            req_int: 0.0,
            life: 100.0,
            mana: 100.0,
            energy_shield: 0.0,
            ward: 0.0,
            spirit: 100.0,
            spirit_unreserved: 100.0,
            armour: 0.0,
            evasion: 0.0,
            gear_armour: 0.0,
            gear_evasion: 0.0,
            gear_es: 0.0,
            gear_ward: 0.0,
            block_chance: 0.0,
            block_chance_max: 75.0,
            spell_block_chance: 0.0,
            spell_block_chance_max: 75.0,
            evade_chance: 0.0,
            melee_evade_chance: 0.0,
            projectile_evade_chance: 0.0,
            spell_evade_chance: 0.0,
            spell_projectile_evade_chance: 0.0,
            deflection_rating: 0.0,
            deflect_chance: 0.0,
            deflect_effect: 40.0,
            resist: [0.0; 5],
            resist_total: [0.0; 5],
            resist_overcap: [0.0; 5],
            resist_max: [0.0, 75.0, 75.0, 75.0, 75.0],
            total_ehp: 100.0,
            max_hit: [100.0; 5],
            total_hit_pool: [100.0; 5],
            taken_hit: [100.0; 5],
            enemy_damage: [100.0, 0.0, 0.0, 0.0, 0.0],
            enemy_damage_mult: [1.0; 5],
            enemy_pen: [0.0; 5],
            enemy_overwhelm: [0.0; 5],
            after_reduction_taken_multi: [1.0; 5],
            taken_flat: [0.0; 5],
            es_bypass: [0.0; 5],
            phys_damage_reduction_max: 90.0,
            phys_flat_dr: 0.0,
            armour_defense: 0.0,
            damage_shift: shift,
            total_enemy_damage_in: 100.0,
            configured_not_hit_chance: 0.0,
            configured_damage_chance: 100.0,
            number_of_damaging_hits: 1.0,
            damage_category_average: true,
            speed: 1.0,
            hit_speed: 1.0,
            crit_chance: 5.0,
            crit_multiplier: 2.0,
            accuracy: 100.0,
            accuracy_hit_chance: 100.0,
            hit_chance: 100.0,
            average_hit: 100.0,
            average_damage: 100.0,
            total_dps: 100.0,
            total_dot_dps: 0.0,
            combined_dps: 100.0,
            full_dps: 0.0,
            minion_combined_dps: 0.0,
            mana_regen_recovery: 4.0,
            life_regen_recovery: 0.0,
            es_regen_recovery: 0.0,
            mana_cost: 0.0,
            chaos_inoculation: false,
            chaos_not_double_es: false,
            cannot_have_es: false,
            iron_reflexes: false,
            mind_over_matter: false,
            any_taken_reflect: false,
        }
    }
}

impl BaselineOutputs {
    #[inline(always)]
    pub fn primary_dps(&self, use_full_dps: bool) -> f64 {
        let mut best = self.combined_dps;
        if self.total_dps > best {
            best = self.total_dps;
        }
        if use_full_dps && self.full_dps > 0.0 {
            best = self.full_dps;
        }
        if self.minion_combined_dps > best {
            best = self.minion_combined_dps;
        }
        if best > 1.0 {
            best
        } else {
            1.0
        }
    }

    #[inline(always)]
    pub fn ele_max_hit(&self) -> f64 {
        // min(Fire=3, Cold=2, Lightning=1)
        let mut m = self.max_hit[DamageType::Fire as usize];
        let c = self.max_hit[DamageType::Cold as usize];
        let l = self.max_hit[DamageType::Lightning as usize];
        if c < m {
            m = c;
        }
        if l < m {
            m = l;
        }
        m
    }
}

/// Complete immutable snapshot exported from PoB2 Preview via `ENGINE_EXPORT_MODDB_SNAPSHOT`.
#[derive(Clone, Debug)]
pub struct BuildSnapshot {
    pub stat_names: Vec<String>,
    pub stats: WellKnownStats,
    pub player_db: ModDB,
    pub skill_db: ModDB,
    pub enemy_db: ModDB,
    pub ctx: EvalContext,
    pub skill_meta: SkillMeta,
    pub baseline: BaselineOutputs,
    pub keystones: Vec<String>,
}

impl BuildSnapshot {
    pub fn new(
        stat_names: Vec<String>,
        player_db: ModDB,
        skill_db: ModDB,
        enemy_db: ModDB,
        ctx: EvalContext,
        skill_meta: SkillMeta,
        baseline: BaselineOutputs,
        keystones: Vec<String>,
    ) -> Self {
        let stats = WellKnownStats::resolve(&stat_names);
        Self {
            stat_names,
            stats,
            player_db,
            skill_db,
            enemy_db,
            ctx,
            skill_meta,
            baseline,
            keystones,
        }
    }
}

/// Lightweight candidate mutation (node toggle, item affix line, etc.).
#[derive(Clone, Debug, Default)]
pub struct CandidateDelta {
    pub add_mods: Vec<Mod>,
    pub add_tags: Vec<ModTag>,
    pub add_var_lists: Vec<u32>,
    pub add_ramps: Vec<(f64, f64)>,
    pub skip_base_indices: Vec<u32>,
    pub skip_source_ids: Vec<u32>,
    pub touches_keystone: bool,
    pub touches_jewel_socket: bool,
    pub touches_weapon: bool,
    pub touches_skill_grant: bool,
    pub has_unsupported_parse: bool,
}

impl CandidateDelta {
    #[inline(always)]
    pub fn is_empty(&self) -> bool {
        self.add_mods.is_empty()
            && self.skip_base_indices.is_empty()
            && self.skip_source_ids.is_empty()
            && !self.touches_keystone
            && !self.touches_jewel_socket
            && !self.touches_weapon
            && !self.touches_skill_grant
            && !self.has_unsupported_parse
    }
}

/// Reusable scratch space for zero-allocation batch delta evaluation.
#[derive(Clone, Debug, Default)]
pub struct DeltaScratch {
    pub touched_stats: Vec<u16>,
}

impl DeltaScratch {
    pub fn clear(&mut self) {
        self.touched_stats.clear();
    }
}

/// Incremental evaluation result matching `ENGINE_SCORE_NODES` 6-element metric tuple.
#[derive(Copy, Clone, Debug, PartialEq)]
pub struct DeltaEvalResult {
    pub status: EvalStatus,
    pub guard_reasons: GuardFlags,
    /// `[d_log_dps, d_log_ehp, d_log_phys, d_log_ele, d_spirit, d_mana_regen]`
    pub metrics: [f64; 6],
    pub new_dps: f64,
    pub new_ehp: f64,
    pub new_phys_max_hit: f64,
    pub new_ele_max_hit: f64,
    pub new_chaos_max_hit: f64,
    pub new_spirit: f64,
    pub new_mana_regen: f64,
    pub new_life: f64,
    pub new_mana: f64,
    pub new_es: f64,
    pub new_armour: f64,
    pub new_evasion: f64,
    pub new_crit_chance: f64,
    pub new_crit_multiplier: f64,
    pub new_speed: f64,
    pub new_hit_chance: f64,
    pub new_resists: [f64; 5],
}

impl DeltaEvalResult {
    pub fn from_baseline(b: &BaselineOutputs, use_full_dps: bool, status: EvalStatus, guard_reasons: GuardFlags) -> Self {
        Self {
            status,
            guard_reasons,
            metrics: [0.0; 6],
            new_dps: b.primary_dps(use_full_dps),
            new_ehp: b.total_ehp,
            new_phys_max_hit: b.max_hit[DamageType::Physical as usize],
            new_ele_max_hit: b.ele_max_hit(),
            new_chaos_max_hit: b.max_hit[DamageType::Chaos as usize],
            new_spirit: b.spirit,
            new_mana_regen: b.mana_regen_recovery,
            new_life: b.life,
            new_mana: b.mana,
            new_es: b.energy_shield,
            new_armour: b.armour,
            new_evasion: b.evasion,
            new_crit_chance: b.crit_chance,
            new_crit_multiplier: b.crit_multiplier,
            new_speed: b.speed,
            new_hit_chance: b.hit_chance,
            new_resists: b.resist,
        }
    }
}
