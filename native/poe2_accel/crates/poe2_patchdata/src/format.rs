//! Binary format definitions (`POE2PD01`) and zero-dependency little-endian parser primitives.

use alloc::string::String;
use core::fmt;

use poe2_moddb::{ActorKind, Mod, ModTag, ModType};

pub const MAGIC: [u8; 8] = *b"POE2PD01";
pub const FORMAT_VERSION: u32 = 1;
pub const HEADER_SIZE: usize = 96;
pub const SECTION_DIR_STRIDE: usize = 24;

// Node flags
pub const NODE_FLAG_KEYSTONE: u16 = 1 << 0;
pub const NODE_FLAG_NOTABLE: u16 = 1 << 1;
pub const NODE_FLAG_JEWEL_SOCKET: u16 = 1 << 2;
pub const NODE_FLAG_ASCENDANCY: u16 = 1 << 3;
pub const NODE_FLAG_ATTRIBUTE: u16 = 1 << 4;
pub const NODE_FLAG_QUEST_REWARD: u16 = 1 << 5;
pub const NODE_FLAG_DEFAULT_QUEST: u16 = 1 << 6;
pub const NODE_FLAG_CLASS_START: u16 = 1 << 7;
pub const NODE_FLAG_ASCENDANCY_START: u16 = 1 << 8;
pub const NODE_FLAG_MULTIPLE_CHOICE_OPT: u16 = 1 << 9;

// Gem flags
pub const GEM_FLAG_SUPPORT: u32 = 1 << 0;
pub const GEM_FLAG_ATTACK: u32 = 1 << 1;
pub const GEM_FLAG_SPELL: u32 = 1 << 2;
pub const GEM_FLAG_MELEE: u32 = 1 << 3;
pub const GEM_FLAG_PROJECTILE: u32 = 1 << 4;
pub const GEM_FLAG_AREA: u32 = 1 << 5;
pub const GEM_FLAG_DOT: u32 = 1 << 6;
pub const GEM_FLAG_HIT: u32 = 1 << 7;
pub const GEM_FLAG_MINION: u32 = 1 << 8;
pub const GEM_FLAG_TOTEM: u32 = 1 << 9;
pub const GEM_FLAG_TRAP: u32 = 1 << 10;
pub const GEM_FLAG_WARCRY: u32 = 1 << 11;
pub const GEM_FLAG_CHANNEL: u32 = 1 << 12;
pub const GEM_FLAG_TRIGGERED: u32 = 1 << 13;
pub const GEM_FLAG_CROSSBOW: u32 = 1 << 14;
pub const GEM_FLAG_SHIELD_ATTACK: u32 = 1 << 15;
pub const GEM_FLAG_PERSISTENT: u32 = 1 << 16;
pub const GEM_FLAG_IGNITE: u32 = 1 << 17;
pub const GEM_FLAG_BLEED: u32 = 1 << 18;
pub const GEM_FLAG_POISON: u32 = 1 << 19;

// Gem level extra flags
pub const GLVL_FLAG_FIXED_ATK_SPEED: u16 = 1 << 0;
pub const GLVL_FLAG_SHOW_AVERAGE: u16 = 1 << 1;
pub const GLVL_FLAG_DOUBLE_HITS_DW: u16 = 1 << 2;
pub const GLVL_FLAG_COMBINES_HITS_DW: u16 = 1 << 3;
pub const GLVL_FLAG_CAST_TIME_OVERRIDES_ATK: u16 = 1 << 4;
pub const GLVL_FLAG_CHANNEL_RELEASE: u16 = 1 << 5;

// Base/Unique flags
pub const ITEM_FLAG_TWO_HANDED: u8 = 1 << 0;
pub const ITEM_FLAG_SHIELD: u8 = 1 << 1;
pub const ITEM_FLAG_QUIVER: u8 = 1 << 2;
pub const ITEM_FLAG_FOCUS: u8 = 1 << 3;
pub const ITEM_FLAG_CASTER_WEAPON: u8 = 1 << 4;
pub const ITEM_FLAG_BOW: u8 = 1 << 5;
pub const ITEM_FLAG_CROSSBOW: u8 = 1 << 6;

// Item kind codes
pub const ITEM_KIND_OTHER: u8 = 0;
pub const ITEM_KIND_WEAPON: u8 = 1;
pub const ITEM_KIND_ARMOUR: u8 = 2;
pub const ITEM_KIND_JEWEL: u8 = 3;
pub const ITEM_KIND_FLASK: u8 = 4;
pub const ITEM_KIND_CHARM: u8 = 5;

// Rune flags
pub const RUNE_FLAG_LOCAL: u16 = 1 << 0;
pub const RUNE_FLAG_SOUL_CORE: u16 = 1 << 1;

// Affix flags
pub const AFFIX_FLAG_PREFIX: u16 = 1 << 0;
pub const AFFIX_FLAG_SUFFIX: u16 = 1 << 1;
pub const AFFIX_FLAG_LOCAL_WEAPON: u16 = 1 << 2;
pub const AFFIX_FLAG_LOCAL_ARMOUR: u16 = 1 << 3;
pub const AFFIX_FLAG_TWO_VALUE: u16 = 1 << 4;

// Gem tag bits (for `+X to Level of ... Skills`)
pub const GEM_TAG_ALL: u32 = 0x0000_0001;

// Tag kind code for SlotName (routed to CalcEnv::raw.slot_defence_mods)
pub const RAW_TAG_SLOT_NAME: u8 = 15;

// Minion flags (`MINI` section)
pub const MINION_FLAG_ATTACK: u32 = 1 << 0;
pub const MINION_FLAG_SPELL: u32 = 1 << 1;
pub const MINION_FLAG_MELEE: u32 = 1 << 2;
pub const MINION_FLAG_PROJECTILE: u32 = 1 << 3;
pub const MINION_FLAG_AREA: u32 = 1 << 4;
pub const MINION_FLAG_BASE_DMG_IGNORES_AS: u32 = 1 << 5;
pub const MINION_FLAG_MONSTER_DMG_TABLE: u32 = 1 << 6;
pub const MINION_FLAG_HOSTILE: u32 = 1 << 7;
pub const MINION_FLAG_UNIQUE_BOSS: u32 = 1 << 8;
pub const MINION_FLAG_HAS_SKILL_LEVELS: u32 = 1 << 9;

// Gem minion / extra metadata flags (`GMNI` section)
pub const GMNI_FLAG_FAKE_HIT: u16 = 1 << 0;
pub const GMNI_FLAG_GAS_CLOUD: u16 = 1 << 1;
pub const GMNI_FLAG_SPECTRE_OR_BEAST: u16 = 1 << 2;
pub const GMNI_FLAG_USES_BOW_QUIVER: u16 = 1 << 3;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PatchDataError {
    Truncated,
    InvalidMagic,
    UnsupportedVersion(u32),
    MissingSection([u8; 4]),
    InvalidSectionBounds([u8; 4]),
    InvalidUtf8,
    InvalidClass(u32),
    InvalidGem(u32),
    InvalidIndex(&'static str, u32),
}

impl fmt::Display for PatchDataError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Truncated => write!(f, "poe2_patch_data.bin is truncated"),
            Self::InvalidMagic => write!(f, "invalid magic (expected POE2PD01)"),
            Self::UnsupportedVersion(v) => write!(f, "unsupported patch data version: {v}"),
            Self::MissingSection(tag) => write!(
                f,
                "missing required section: {}{}{}{}",
                tag[0] as char, tag[1] as char, tag[2] as char, tag[3] as char
            ),
            Self::InvalidSectionBounds(tag) => write!(
                f,
                "invalid bounds for section: {}{}{}{}",
                tag[0] as char, tag[1] as char, tag[2] as char, tag[3] as char
            ),
            Self::InvalidUtf8 => write!(f, "invalid UTF-8 in string table"),
            Self::InvalidClass(cid) => write!(f, "unknown class_id: {cid}"),
            Self::InvalidGem(gid) => write!(f, "invalid gem index: {gid}"),
            Self::InvalidIndex(kind, idx) => write!(f, "invalid {kind} index: {idx}"),
        }
    }
}

/// Bounds-checked little-endian binary reader (`#![no_std]`, zero `unsafe`).
pub struct LeReader<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> LeReader<'a> {
    #[inline]
    pub fn new(buf: &'a [u8]) -> Self {
        Self { buf, pos: 0 }
    }

    #[inline]
    pub fn remaining(&self) -> usize {
        self.buf.len().saturating_sub(self.pos)
    }

    #[inline]
    pub fn skip(&mut self, n: usize) -> Result<(), PatchDataError> {
        let next = self.pos.checked_add(n).ok_or(PatchDataError::Truncated)?;
        if next > self.buf.len() {
            return Err(PatchDataError::Truncated);
        }
        self.pos = next;
        Ok(())
    }

    #[inline]
    pub fn read_bytes(&mut self, n: usize) -> Result<&'a [u8], PatchDataError> {
        let end = self.pos.checked_add(n).ok_or(PatchDataError::Truncated)?;
        if end > self.buf.len() {
            return Err(PatchDataError::Truncated);
        }
        let s = &self.buf[self.pos..end];
        self.pos = end;
        Ok(s)
    }

    #[inline]
    pub fn read_u8(&mut self) -> Result<u8, PatchDataError> {
        Ok(self.read_bytes(1)?[0])
    }

    #[inline]
    pub fn read_u16(&mut self) -> Result<u16, PatchDataError> {
        let b = self.read_bytes(2)?;
        Ok(u16::from_le_bytes([b[0], b[1]]))
    }

    #[inline]
    pub fn read_i16(&mut self) -> Result<i16, PatchDataError> {
        let b = self.read_bytes(2)?;
        Ok(i16::from_le_bytes([b[0], b[1]]))
    }

    #[inline]
    pub fn read_u32(&mut self) -> Result<u32, PatchDataError> {
        let b = self.read_bytes(4)?;
        Ok(u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    }

    #[inline]
    pub fn read_u64(&mut self) -> Result<u64, PatchDataError> {
        let b = self.read_bytes(8)?;
        Ok(u64::from_le_bytes([
            b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
        ]))
    }

    #[inline]
    pub fn read_f32(&mut self) -> Result<f32, PatchDataError> {
        Ok(f32::from_bits(self.read_u32()?))
    }

    #[inline]
    pub fn read_f64(&mut self) -> Result<f64, PatchDataError> {
        Ok(f64::from_bits(self.read_u64()?))
    }

    #[inline]
    pub fn read_mod(&mut self) -> Result<Mod, PatchDataError> {
        let value = self.read_f64()?;
        let flags = self.read_u64()?;
        let kw_flags = self.read_u32()?;
        let tag_off = self.read_u32()?;
        let source_id = self.read_u32()?;
        let stat_id = self.read_u16()?;
        let mod_type = self.read_u8()?;
        let tag_len = self.read_u8()?;
        Ok(Mod {
            value,
            flags,
            kw_flags,
            tag_off,
            source_id,
            stat_id,
            mod_type,
            tag_len,
        })
    }

    #[inline]
    pub fn read_raw_tag(&mut self) -> Result<RawModTag, PatchDataError> {
        let kind = self.read_u8()?;
        let actor = self.read_u8()?;
        let neg = self.read_u8()?;
        let flag_a = self.read_u8()?;
        let stat_id = self.read_u16()?;
        let aux_u16 = self.read_u16()?;
        let var = self.read_u32()?;
        let aux_u32 = self.read_u32()?;
        let p0 = self.read_f64()?;
        let p1 = self.read_f64()?;
        let p2 = self.read_f64()?;
        let flags_u64 = self.read_u64()?;
        Ok(RawModTag {
            kind,
            actor,
            neg,
            flag_a,
            stat_id,
            aux_u16,
            var,
            aux_u32,
            p0,
            p1,
            p2,
            flags_u64,
        })
    }
}

#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct RawModTag {
    pub kind: u8,
    pub actor: u8,
    pub neg: u8,
    pub flag_a: u8,
    pub stat_id: u16,
    pub aux_u16: u16,
    pub var: u32,
    pub aux_u32: u32,
    pub p0: f64,
    pub p1: f64,
    pub p2: f64,
    pub flags_u64: u64,
}

impl RawModTag {
    #[inline]
    pub fn to_mod_tag(&self, vlst_remapped_start: u32, ramp_remapped_start: u32) -> ModTag {
        let actor = match self.actor {
            0 => ActorKind::SelfActor,
            1 => ActorKind::Player,
            2 => ActorKind::Enemy,
            3 => ActorKind::Parent,
            _ => ActorKind::Unknown,
        };
        let neg = self.neg != 0;
        let upper_or_floor = (self.flag_a & 1) != 0;
        let has_limit = (self.flag_a & 2) != 0;
        let limit_total = (self.flag_a & 4) != 0;
        let invert = (self.flag_a & 8) != 0;
        let equals = (self.flag_a & 16) != 0;
        match self.kind {
            0 => ModTag::Condition { var: self.var, neg },
            1 => ModTag::NotCondition { var: self.var },
            2 => ModTag::ActorCondition {
                actor,
                var: self.var,
                neg,
            },
            3 => ModTag::Multiplier {
                var: self.var,
                actor,
                div: self.p0,
                limit: self.p1,
                has_limit,
                limit_total,
                base: self.p2,
                invert,
            },
            4 => ModTag::MultiplierThreshold {
                var: self.var,
                actor,
                threshold: self.p0,
                upper: upper_or_floor,
                equals,
            },
            5 => ModTag::PerStat {
                stat_id: self.stat_id,
                actor,
                div: self.p0,
                limit: self.p1,
                has_limit,
                limit_total,
                base: self.p2,
            },
            6 => ModTag::PercentStat {
                stat_id: self.stat_id,
                actor,
                percent: self.p0,
                floor: upper_or_floor,
                limit: self.p1,
                has_limit,
                limit_total,
                base: self.p2,
            },
            7 => ModTag::StatThreshold {
                stat_id: self.stat_id,
                threshold: self.p0,
                threshold_stat: self.aux_u16,
                threshold_percent: self.p1,
                upper: upper_or_floor,
            },
            8 => ModTag::SkillFlag { var: self.var, neg },
            9 => ModTag::SkillType {
                skill_type: self.aux_u16,
                neg,
            },
            10 => ModTag::ModFlagOr {
                mod_flags: self.flags_u64,
            },
            11 => ModTag::KeywordFlagAnd {
                kw_flags: self.aux_u32,
            },
            12 => ModTag::Limit {
                limit: self.p0,
                neg,
            },
            13 => ModTag::DistanceRamp {
                start: ramp_remapped_start,
                len: self.aux_u16,
            },
            14 => ModTag::ConditionAny {
                start: vlst_remapped_start,
                len: self.aux_u16,
                neg,
            },
            _ => ModTag::Unsupported {
                raw_tag: self.kind as u32,
            },
        }
    }
}

#[derive(Copy, Clone, Debug, Default, PartialEq, Eq)]
pub struct SkillLevelBonus {
    pub tag_mask: u32,
    pub delta: i16,
}

#[derive(Clone, Debug)]
pub struct PatchConstants {
    pub life_per_level: f64,
    pub life_base: f64,
    pub mana_per_level: f64,
    pub mana_base: f64,
    pub base_evasion: f64,
    pub accuracy_per_level: f64,
    pub base_crit_mult_bonus: f64,
    pub mana_regen_base: f64,
    pub base_resist_max: f64,
    pub base_block_max: f64,
    pub phys_dr_cap: f64,
    pub pinnacle_dps_mult: f64,
    pub pinnacle_pen: f64,
    pub pinnacle_armour_mean_pct: f64,
    pub pinnacle_evasion_mean_pct: f64,
    pub std_boss_dps_mult: f64,
    pub monster_damage_table: [f64; 100],
    pub monster_accuracy_table: [f64; 100],
    pub monster_evasion_table: [f64; 100],
    pub monster_armour_table: [f64; 100],
    pub base_player_mod_start: u32,
    pub base_player_mod_len: u32,
    pub base_enemy_mod_start: u32,
    pub base_enemy_mod_len: u32,
    pub pinnacle_player_mod_start: u32,
    pub pinnacle_player_mod_len: u32,
    pub pinnacle_enemy_mod_start: u32,
    pub pinnacle_enemy_mod_len: u32,
    pub default_quest_node_count: u32,
    pub default_quest_node_ids: [u32; 15],
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchClass {
    pub class_id: u32,
    pub name_str_id: u32,
    pub base_str: f64,
    pub base_dex: f64,
    pub base_int: f64,
    pub unarmed_phys_min: f64,
    pub unarmed_phys_max: f64,
    pub unarmed_attack_rate: f64,
    pub unarmed_crit_chance: f64,
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchPassiveNode {
    pub node_id: u32,
    pub name_str_id: u32,
    pub asc_str_id: u32,
    pub mod_start: u32,
    pub mod_len: u16,
    pub flags: u16,
    pub attr_opt_start: u16,
    pub attr_opt_len: u16,
    pub slvl_start: u32,
    pub slvl_len: u16,
}

impl PatchPassiveNode {
    #[inline(always)]
    pub fn is_keystone(&self) -> bool {
        (self.flags & NODE_FLAG_KEYSTONE) != 0
    }
    #[inline(always)]
    pub fn is_notable(&self) -> bool {
        (self.flags & NODE_FLAG_NOTABLE) != 0
    }
    #[inline(always)]
    pub fn is_jewel_socket(&self) -> bool {
        (self.flags & NODE_FLAG_JEWEL_SOCKET) != 0
    }
    #[inline(always)]
    pub fn is_ascendancy(&self) -> bool {
        (self.flags & NODE_FLAG_ASCENDANCY) != 0
    }
    #[inline(always)]
    pub fn is_attribute(&self) -> bool {
        (self.flags & NODE_FLAG_ATTRIBUTE) != 0
    }
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchAttrOption {
    pub option_idx: u32,
    pub mod_start: u32,
    pub mod_len: u16,
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchGem {
    pub mod_flags: u64,
    pub gem_id_str_id: u32,
    pub name_str_id: u32,
    pub granted_id_str_id: u32,
    pub flags: u32,
    pub kw_flags: u32,
    pub tag_bits: u32,
    pub weapon_type_mask: u32,
    pub qual20_mod_start: u32,
    pub skill_type_start: u32,
    pub level_start: u32,
    pub cast_time: f32,
    pub qual20_mod_len: u16,
    pub skill_type_len: u16,
    pub level_count: u16,
    pub req_str_mult: u16,
    pub req_dex_mult: u16,
    pub req_int_mult: u16,
    pub natural_max_level: u8,
    pub gem_color: u8,
}

impl PatchGem {
    #[inline(always)]
    pub fn is_support(&self) -> bool {
        (self.flags & GEM_FLAG_SUPPORT) != 0
    }
    #[inline(always)]
    pub fn is_attack(&self) -> bool {
        (self.flags & GEM_FLAG_ATTACK) != 0
    }
    #[inline(always)]
    pub fn is_spell(&self) -> bool {
        (self.flags & GEM_FLAG_SPELL) != 0
    }
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchGemLevel {
    pub base_min: [f32; 5],
    pub base_max: [f32; 5],
    pub base_multiplier: f32,
    pub damage_effectiveness: f32,
    pub crit_chance: f32,
    pub mana_cost: f32,
    pub cast_time: f32,
    pub attack_time_ms: f32,
    pub attack_speed_mult: f32,
    pub additional_attack_time: f32,
    pub cooldown: f32,
    pub min_channel_time: f32,
    pub hit_time_override: f32,
    pub mod_start: u32,
    pub mod_len: u16,
    pub req_level: u16,
    pub level: u8,
    pub stored_uses: u8,
    pub extra_flags: u16,
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchBaseItem {
    pub weapon_mod_flags: u64,
    pub base_id_str_id: u32,
    pub name_str_id: u32,
    pub item_type_str_id: u32,
    pub implicit_mod_start: u32,
    pub slvl_start: u32,
    pub dmg_min: [f32; 5],
    pub dmg_max: [f32; 5],
    pub attack_rate: f32,
    pub crit_chance: f32,
    pub reload_time: f32,
    pub armour: f32,
    pub evasion: f32,
    pub energy_shield: f32,
    pub ward: f32,
    pub block_chance: f32,
    pub spirit: f32,
    pub implicit_mod_len: u16,
    pub slvl_len: u16,
    pub req_level: u16,
    pub req_str: u16,
    pub req_dex: u16,
    pub req_int: u16,
    pub slot_code: u8,
    pub item_kind: u8,
    pub default_quality: u8,
    pub socket_limit: u8,
    pub flags: u8,
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchUnique {
    pub weapon_mod_flags: u64,
    pub name_str_id: u32,
    pub title_str_id: u32,
    pub base_idx: u32,
    pub mod_start: u32,
    pub slvl_start: u32,
    pub dmg_min: [f32; 5],
    pub dmg_max: [f32; 5],
    pub attack_rate: f32,
    pub crit_chance: f32,
    pub reload_time: f32,
    pub armour: f32,
    pub evasion: f32,
    pub energy_shield: f32,
    pub ward: f32,
    pub block_chance: f32,
    pub spirit: f32,
    pub mod_len: u16,
    pub slvl_len: u16,
    pub req_level: u16,
    pub req_str: u16,
    pub req_dex: u16,
    pub req_int: u16,
    pub slot_code: u8,
    pub item_kind: u8,
    pub flags: u8,
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchRune {
    pub name_str_id: u32,
    pub slot_cat_str_id: u32,
    pub mod_start: u32,
    pub slvl_start: u32,
    pub mod_len: u16,
    pub slvl_len: u16,
    pub flags: u16,
    pub req_level: u16,
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchAffix {
    pub affix_id_str_id: u32,
    pub group_str_id: u32,
    pub text_str_id: u32,
    pub template_str_id: u32,
    pub mod_start: u32,
    pub slvl_start: u32,
    pub mid_val0: f32,
    pub mid_val1: f32,
    pub min_val: f32,
    pub max_val: f32,
    pub mod_len: u16,
    pub slvl_len: u16,
    pub flags: u16,
    pub req_level: u16,
}

#[derive(Clone, Debug)]
pub struct PatchMinionTables {
    pub monster_ally_damage_table: [f64; 100],
    pub monster_ally_life_table: [f64; 100],
    pub minion_level_table: [u16; 40],
    pub spectre_beast_damage_fixup: f64,
    pub minion_base_crit_mult_bonus: f64,
}

impl Default for PatchMinionTables {
    fn default() -> Self {
        let mut minion_level_table = [0u16; 40];
        for i in 0..40 {
            minion_level_table[i] = ((i + 1) * 2) as u16;
        }
        Self {
            monster_ally_damage_table: [0.0; 100],
            monster_ally_life_table: [0.0; 100],
            minion_level_table,
            spectre_beast_damage_fixup: 1.25,
            minion_base_crit_mult_bonus: 100.0,
        }
    }
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchMinion {
    pub skill_mod_flags: u64,
    pub key_str_id: u32,
    pub name_str_id: u32,
    pub skill_kw_flags: u32,
    pub minion_flags: u32,
    pub innate_mod_start: u32,
    pub mlvl_start: u32,
    pub life_mult: f32,
    pub damage_mult: f32,
    pub damage_spread: f32,
    pub attack_time: f32,
    pub crit_chance: f32,
    pub base_multiplier: f32,
    pub damage_effectiveness: f32,
    pub cast_time: f32,
    pub attack_speed_final: f32,
    pub innate_mod_len: u16,
    pub mlvl_count: u16,
}

impl PatchMinion {
    #[inline(always)]
    pub fn is_attack(&self) -> bool {
        (self.minion_flags & MINION_FLAG_ATTACK) != 0
    }
    #[inline(always)]
    pub fn is_spell(&self) -> bool {
        (self.minion_flags & MINION_FLAG_SPELL) != 0
    }
    #[inline(always)]
    pub fn is_unique_boss(&self) -> bool {
        (self.minion_flags & MINION_FLAG_UNIQUE_BOSS) != 0
    }
    #[inline(always)]
    pub fn uses_monster_dmg_table(&self) -> bool {
        (self.minion_flags & MINION_FLAG_MONSTER_DMG_TABLE) != 0
    }
    #[inline(always)]
    pub fn base_dmg_ignores_as(&self) -> bool {
        (self.minion_flags & MINION_FLAG_BASE_DMG_IGNORES_AS) != 0
    }
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchMinionLevel {
    pub base_min: [f32; 5],
    pub base_max: [f32; 5],
    pub base_multiplier: f32,
    pub crit_chance: f32,
    pub mod_start: u32,
    pub mod_len: u16,
    pub minion_level: u16,
}

#[derive(Copy, Clone, Debug, Default)]
pub struct PatchGemMinionInfo {
    pub default_minion_idx: u32,
    pub spirit_reservation_flat: f32,
    pub slvl_start: u32,
    pub slvl_len: u16,
    pub extra_gem_flags: u16,
    pub limit_stat_id: u16,
    pub default_active_count: u16,
}

#[derive(Clone, Debug, Default)]
pub struct PatchDataInfo {
    pub version: u32,
    pub tree_hash: u64,
    pub pob_commit_hash: u64,
    pub tree_version: String,
    pub pob_version: String,
    pub num_strings: u32,
    pub num_stats: u32,
    pub num_conds: u32,
    pub num_mults: u32,
    pub num_mods: u32,
    pub num_tags: u32,
    pub num_classes: u32,
    pub num_nodes: u32,
    pub num_gems: u32,
    pub num_gem_levels: u32,
    pub num_bases: u32,
    pub num_uniques: u32,
    pub num_runes: u32,
    pub num_affixes: u32,
    pub num_skill_level_bonuses: u32,
    pub num_minions: u32,
}

#[inline(always)]
pub fn mod_type_is_valid(t: u8) -> bool {
    !matches!(ModType::from_u8(t), ModType::Unsupported | ModType::List)
}
