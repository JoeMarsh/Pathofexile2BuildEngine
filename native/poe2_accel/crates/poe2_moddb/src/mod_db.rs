//! Compact `#![no_std]` + `alloc` PoB2 `ModDB` with 32-byte `Mod` entries,
//! dense `u16` stat buckets, `u64` presence bitset, exact `ModFlag`/`KeywordFlag`
//! bit masks from PoB2 Preview `src/Data/Global.lua`, and zero-clone `QueryView` overlays.

use alloc::string::String;
use alloc::vec;
use alloc::vec::Vec;
use core::mem::size_of;

use crate::math_nostd::{f64_clamp, f64_floor, f64_max, f64_min, pob_round2};

pub const STAT_UNSET: u16 = u16::MAX;
pub const VAR_UNSET: u32 = u32::MAX;

/// Exact `ModFlag` constants copied from PoB2 Preview `src/Data/Global.lua`.
#[allow(non_snake_case, non_upper_case_globals)]
pub mod ModFlag {
    pub const Attack: u64 = 0x0000_0000_0000_0001;
    pub const Spell: u64 = 0x0000_0000_0000_0002;
    pub const Hit: u64 = 0x0000_0000_0000_0004;
    pub const Dot: u64 = 0x0000_0000_0000_0008;
    pub const Cast: u64 = 0x0000_0000_0000_0010;
    pub const Thorns: u64 = 0x0000_0000_0000_0020;

    pub const Melee: u64 = 0x0000_0000_0000_0100;
    pub const Area: u64 = 0x0000_0000_0000_0200;
    pub const Projectile: u64 = 0x0000_0000_0000_0400;
    pub const SourceMask: u64 = 0x0000_0000_0000_0600;
    pub const Ailment: u64 = 0x0000_0000_0000_0800;
    pub const MeleeHit: u64 = 0x0000_0000_0000_1000;
    pub const Weapon: u64 = 0x0000_0000_0000_2000;

    pub const Axe: u64 = 0x0000_0000_0001_0000;
    pub const Bow: u64 = 0x0000_0000_0002_0000;
    pub const Claw: u64 = 0x0000_0000_0004_0000;
    pub const Dagger: u64 = 0x0000_0000_0008_0000;
    pub const Mace: u64 = 0x0000_0000_0010_0000;
    pub const Staff: u64 = 0x0000_0000_0020_0000;
    pub const Sword: u64 = 0x0000_0000_0040_0000;
    pub const Wand: u64 = 0x0000_0000_0080_0000;
    pub const Unarmed: u64 = 0x0000_0000_0100_0000;
    pub const Fishing: u64 = 0x0000_0000_0200_0000;
    pub const Crossbow: u64 = 0x0000_0000_0400_0000;
    pub const Flail: u64 = 0x0000_0000_0800_0000;
    pub const Spear: u64 = 0x0000_0000_1000_0000;
    pub const Quarterstaff: u64 = 0x0000_0000_2000_0000;
    pub const Talisman: u64 = 0x0000_0000_4000_0000;
    pub const Trap: u64 = 0x0000_0000_8000_0000;
    pub const WeaponMelee: u64 = 0x0000_0001_0000_0000;
    pub const WeaponRanged: u64 = 0x0000_0002_0000_0000;
    pub const Weapon1H: u64 = 0x0000_0004_0000_0000;
    pub const Weapon2H: u64 = 0x0000_0008_0000_0000;
    pub const WeaponMask: u64 = 0x0000_000F_DFFF_0000;
}

/// Exact `KeywordFlag` constants copied from PoB2 Preview `src/Data/Global.lua`.
/// Highest bit is `MatchAll = 0x4000_0000` (bit 30), fitting losslessly in `u32`.
#[allow(non_snake_case, non_upper_case_globals)]
pub mod KeywordFlag {
    pub const Aura: u32 = 0x0000_0001;
    pub const Curse: u32 = 0x0000_0002;
    pub const Warcry: u32 = 0x0000_0004;
    pub const Movement: u32 = 0x0000_0008;
    pub const Physical: u32 = 0x0000_0010;
    pub const Fire: u32 = 0x0000_0020;
    pub const Cold: u32 = 0x0000_0040;
    pub const Lightning: u32 = 0x0000_0080;
    pub const Chaos: u32 = 0x0000_0100;
    pub const Vaal: u32 = 0x0000_0200;
    pub const Bow: u32 = 0x0000_0400;
    pub const Arrow: u32 = 0x0000_0800;

    pub const Trap: u32 = 0x0000_1000;
    pub const Mine: u32 = 0x0000_2000;
    pub const Totem: u32 = 0x0000_4000;
    pub const Minion: u32 = 0x0000_8000;
    pub const Attack: u32 = 0x0001_0000;
    pub const Spell: u32 = 0x0002_0000;
    pub const Hit: u32 = 0x0004_0000;
    pub const Ailment: u32 = 0x0008_0000;
    pub const Brand: u32 = 0x0010_0000;

    pub const Poison: u32 = 0x0020_0000;
    pub const Bleed: u32 = 0x0040_0000;
    pub const Ignite: u32 = 0x0080_0000;

    pub const PhysicalDot: u32 = 0x0100_0000;
    pub const LightningDot: u32 = 0x0200_0000;
    pub const ColdDot: u32 = 0x0400_0000;
    pub const FireDot: u32 = 0x0800_0000;
    pub const ChaosDot: u32 = 0x1000_0000;

    pub const MatchAll: u32 = 0x4000_0000;
}

/// Exact PoB2 `MatchKeywordFlags(keywordFlags, modKeywordFlags)` from `Global.lua`.
#[inline(always)]
pub fn match_keyword_flags(keyword_flags: u32, mod_keyword_flags: u32) -> bool {
    let match_all = (mod_keyword_flags & KeywordFlag::MatchAll) != 0;
    let mask = !KeywordFlag::MatchAll;
    let mod_masked = mod_keyword_flags & mask;
    let kw_masked = keyword_flags & mask;
    if match_all {
        (kw_masked & mod_masked) == mod_masked
    } else {
        mod_masked == 0 || (kw_masked & mod_masked) != 0
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum ModType {
    Base = 0,
    Inc = 1,
    More = 2,
    Override = 3,
    Flag = 4,
    Max = 5,
    Min = 6,
    List = 7,
    Unsupported = 255,
}

impl ModType {
    #[inline(always)]
    pub fn from_u8(v: u8) -> Self {
        match v {
            0 => ModType::Base,
            1 => ModType::Inc,
            2 => ModType::More,
            3 => ModType::Override,
            4 => ModType::Flag,
            5 => ModType::Max,
            6 => ModType::Min,
            7 => ModType::List,
            _ => ModType::Unsupported,
        }
    }
}

/// Compact 32-byte L1-friendly modifier record (2 mods per 64-byte cache line).
/// Every PoB2 `KeywordFlag` fits losslessly in `u32` (highest bit is `MatchAll = 0x4000_0000`).
#[derive(Copy, Clone, Debug, PartialEq)]
#[repr(C)]
pub struct Mod {
    pub value: f64,
    pub flags: u64,
    pub kw_flags: u32,
    pub tag_off: u32,
    pub source_id: u32,
    pub stat_id: u16,
    pub mod_type: u8,
    pub tag_len: u8,
}

const _: () = assert!(size_of::<Mod>() == 32);

impl Mod {
    #[inline(always)]
    pub fn new(
        stat_id: u16,
        mod_type: ModType,
        value: f64,
        flags: u64,
        kw_flags: u64,
        source_id: u32,
    ) -> Self {
        let effective_type = if (kw_flags >> 32) != 0 {
            ModType::Unsupported
        } else {
            mod_type
        };
        Self {
            value,
            flags,
            kw_flags: kw_flags as u32,
            tag_off: 0,
            source_id,
            stat_id,
            mod_type: effective_type as u8,
            tag_len: 0,
        }
    }

    #[inline(always)]
    pub fn with_tags(mut self, tag_off: u32, tag_len: u8) -> Self {
        self.tag_off = tag_off;
        self.tag_len = tag_len;
        self
    }

    #[inline(always)]
    pub fn kind(&self) -> ModType {
        ModType::from_u8(self.mod_type)
    }

    #[inline(always)]
    pub fn kw_flags_u64(&self) -> u64 {
        self.kw_flags as u64
    }

    #[inline(always)]
    pub fn is_unsupported(&self) -> bool {
        matches!(self.kind(), ModType::Unsupported | ModType::List)
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum ActorKind {
    SelfActor = 0,
    Player = 1,
    Enemy = 2,
    Parent = 3,
    Unknown = 255,
}

#[derive(Clone, Debug, PartialEq)]
pub enum ModTag {
    Condition {
        var: u32,
        neg: bool,
    },
    NotCondition {
        var: u32,
    },
    ConditionAny {
        start: u32,
        len: u16,
        neg: bool,
    },
    ActorCondition {
        actor: ActorKind,
        var: u32,
        neg: bool,
    },
    Multiplier {
        var: u32,
        actor: ActorKind,
        div: f64,
        limit: f64,
        has_limit: bool,
        limit_total: bool,
        base: f64,
        invert: bool,
    },
    MultiplierThreshold {
        var: u32,
        actor: ActorKind,
        threshold: f64,
        upper: bool,
        equals: bool,
    },
    PerStat {
        stat_id: u16,
        actor: ActorKind,
        div: f64,
        limit: f64,
        has_limit: bool,
        limit_total: bool,
        base: f64,
    },
    PercentStat {
        stat_id: u16,
        actor: ActorKind,
        percent: f64,
        floor: bool,
        limit: f64,
        has_limit: bool,
        limit_total: bool,
        base: f64,
    },
    StatThreshold {
        stat_id: u16,
        threshold: f64,
        threshold_stat: u16,
        threshold_percent: f64,
        upper: bool,
    },
    SkillFlag {
        var: u32,
        neg: bool,
    },
    SkillType {
        skill_type: u16,
        neg: bool,
    },
    DistanceRamp {
        start: u32,
        len: u16,
    },
    ModFlagOr {
        mod_flags: u64,
    },
    KeywordFlagAnd {
        kw_flags: u32,
    },
    Limit {
        limit: f64,
        neg: bool,
    },
    Unsupported {
        raw_tag: u32,
    },
}

#[derive(Copy, Clone, Debug, Default, PartialEq, Eq)]
#[repr(C)]
pub struct StatBucket {
    pub offset: u32,
    pub len: u32,
}

/// Evaluation context carrying pre-interned dense arrays (zero hash maps on hot path).
#[derive(Clone, Debug, Default)]
pub struct EvalContext {
    pub flags: u64,
    pub kw_flags: u32,
    pub skill_dist: Option<f64>,
    pub player_conditions: Vec<bool>,
    pub enemy_conditions: Vec<bool>,
    pub skill_flags: Vec<bool>,
    pub skill_types: Vec<bool>,
    pub player_multipliers: Vec<f64>,
    pub enemy_multipliers: Vec<f64>,
    /// Optional per-stat current values indexed by `stat_id` (for `PerStat`, `PercentStat`, `StatThreshold`).
    pub player_stats: Vec<f64>,
    pub enemy_stats: Vec<f64>,
}

impl EvalContext {
    #[inline(always)]
    fn get_cond(&self, actor: ActorKind, var: u32) -> bool {
        let idx = var as usize;
        match actor {
            ActorKind::Enemy => self.enemy_conditions.get(idx).copied().unwrap_or(false),
            ActorKind::SelfActor | ActorKind::Player | ActorKind::Parent => {
                self.player_conditions.get(idx).copied().unwrap_or(false)
            }
            ActorKind::Unknown => false,
        }
    }

    #[inline(always)]
    fn get_mult(&self, actor: ActorKind, var: u32) -> f64 {
        let idx = var as usize;
        match actor {
            ActorKind::Enemy => self.enemy_multipliers.get(idx).copied().unwrap_or(0.0),
            ActorKind::SelfActor | ActorKind::Player | ActorKind::Parent => {
                self.player_multipliers.get(idx).copied().unwrap_or(0.0)
            }
            ActorKind::Unknown => 0.0,
        }
    }

    #[inline(always)]
    fn get_stat(&self, actor: ActorKind, stat_id: u16) -> f64 {
        if stat_id == STAT_UNSET {
            return 0.0;
        }
        let idx = stat_id as usize;
        match actor {
            ActorKind::Enemy => self.enemy_stats.get(idx).copied().unwrap_or(0.0),
            ActorKind::SelfActor | ActorKind::Player | ActorKind::Parent => {
                self.player_stats.get(idx).copied().unwrap_or(0.0)
            }
            ActorKind::Unknown => 0.0,
        }
    }

    /// Evaluate a mod's attached tag list following PoB2 `ModStore:EvalMod`.
    /// Returns `None` if gated out or encounters an `Unsupported` tag (caller traps separately).
    #[inline]
    pub fn eval_mod_tags(
        &self,
        initial_value: f64,
        tags: &[ModTag],
        var_lists: &[u32],
        ramps: &[(f64, f64)],
        saw_unsupported: &mut bool,
    ) -> Option<f64> {
        let mut val = initial_value;
        for tag in tags {
            match *tag {
                ModTag::Condition { var, neg } => {
                    let mut matched = self.get_cond(ActorKind::Player, var);
                    if neg {
                        matched = !matched;
                    }
                    if !matched {
                        return None;
                    }
                }
                ModTag::NotCondition { var } => {
                    if self.get_cond(ActorKind::Player, var) {
                        return None;
                    }
                }
                ModTag::ConditionAny { start, len, neg } => {
                    let s = start as usize;
                    let e = s.saturating_add(len as usize).min(var_lists.len());
                    let mut matched = false;
                    for &var in &var_lists[s..e] {
                        if self.get_cond(ActorKind::Player, var) {
                            matched = true;
                            break;
                        }
                    }
                    if neg {
                        matched = !matched;
                    }
                    if !matched {
                        return None;
                    }
                }
                ModTag::ActorCondition { actor, var, neg } => {
                    if actor == ActorKind::Unknown {
                        *saw_unsupported = true;
                        return None;
                    }
                    let mut matched = self.get_cond(actor, var);
                    if neg {
                        matched = !matched;
                    }
                    if !matched {
                        return None;
                    }
                }
                ModTag::Multiplier {
                    var,
                    actor,
                    div,
                    limit,
                    has_limit,
                    limit_total,
                    base,
                    invert,
                } => {
                    if actor == ActorKind::Unknown {
                        *saw_unsupported = true;
                        return None;
                    }
                    let raw = self.get_mult(actor, var);
                    let denom = if div == 0.0 { 1.0 } else { div };
                    let mut mult = f64_floor(raw / denom + 0.0001);
                    let mut lim_total = None;
                    if has_limit {
                        if limit_total {
                            lim_total = Some(limit);
                        } else {
                            mult = f64_min(mult, limit);
                        }
                    }
                    if invert && mult != 0.0 {
                        mult = 1.0 / mult;
                    }
                    val = val * mult + base;
                    if let Some(lt) = lim_total {
                        val = f64_min(val, lt);
                    }
                }
                ModTag::MultiplierThreshold {
                    var,
                    actor,
                    threshold,
                    upper,
                    equals,
                } => {
                    if actor == ActorKind::Unknown {
                        *saw_unsupported = true;
                        return None;
                    }
                    let mult = self.get_mult(actor, var);
                    if (upper && mult > threshold)
                        || (equals && mult != threshold)
                        || (!upper && !equals && mult < threshold)
                    {
                        return None;
                    }
                }
                ModTag::PerStat {
                    stat_id,
                    actor,
                    div,
                    limit,
                    has_limit,
                    limit_total,
                    base,
                } => {
                    if actor == ActorKind::Unknown || stat_id == STAT_UNSET {
                        *saw_unsupported = true;
                        return None;
                    }
                    let raw = self.get_stat(actor, stat_id);
                    let denom = if div == 0.0 { 1.0 } else { div };
                    let mut mult = f64_floor(raw / denom + 0.0001);
                    let mut lim_total = None;
                    if has_limit {
                        if limit_total {
                            lim_total = Some(limit);
                        } else {
                            mult = f64_min(mult, limit);
                        }
                    }
                    val = val * mult + base;
                    if let Some(lt) = lim_total {
                        val = f64_min(val, lt);
                    }
                }
                ModTag::PercentStat {
                    stat_id,
                    actor,
                    percent,
                    floor,
                    limit,
                    has_limit,
                    limit_total,
                    base,
                } => {
                    if actor == ActorKind::Unknown || stat_id == STAT_UNSET {
                        *saw_unsupported = true;
                        return None;
                    }
                    let raw = self.get_stat(actor, stat_id);
                    let mut mult = raw * (percent / 100.0);
                    if floor {
                        mult = f64_floor(mult);
                    }
                    let mut lim_total = None;
                    if has_limit {
                        if limit_total {
                            lim_total = Some(limit);
                        } else {
                            mult = f64_min(mult, limit);
                        }
                    }
                    // PoB2 ModStore.lua line 696: m_ceil(value * mult + base)
                    val = crate::math_nostd::f64_ceil(val * mult + base);
                    if let Some(lt) = lim_total {
                        val = f64_min(val, lt);
                    }
                }
                ModTag::StatThreshold {
                    stat_id,
                    threshold,
                    threshold_stat,
                    threshold_percent,
                    upper,
                } => {
                    if stat_id == STAT_UNSET {
                        *saw_unsupported = true;
                        return None;
                    }
                    let stat_val = self.get_stat(ActorKind::Player, stat_id);
                    let mut thresh = if threshold_stat != STAT_UNSET {
                        self.get_stat(ActorKind::Player, threshold_stat)
                    } else {
                        threshold
                    };
                    if threshold_percent != 0.0 {
                        thresh *= threshold_percent / 100.0;
                    }
                    if (upper && stat_val > thresh) || (!upper && stat_val < thresh) {
                        return None;
                    }
                }
                ModTag::SkillFlag { var, neg } => {
                    let mut matched = self.skill_flags.get(var as usize).copied().unwrap_or(false);
                    if neg {
                        matched = !matched;
                    }
                    if !matched {
                        return None;
                    }
                }
                ModTag::SkillType { skill_type, neg } => {
                    let mut matched = self
                        .skill_types
                        .get(skill_type as usize)
                        .copied()
                        .unwrap_or(false);
                    if neg {
                        matched = !matched;
                    }
                    if !matched {
                        return None;
                    }
                }
                ModTag::DistanceRamp { start, len } => {
                    let dist = match self.skill_dist {
                        Some(d) => d,
                        None => return None,
                    };
                    let s = start as usize;
                    let e = s.saturating_add(len as usize).min(ramps.len());
                    let pts = &ramps[s..e];
                    if pts.is_empty() {
                        return None;
                    }
                    if dist <= pts[0].0 {
                        val *= pts[0].1;
                    } else if dist >= pts[pts.len() - 1].0 {
                        val *= pts[pts.len() - 1].1;
                    } else {
                        for w in pts.windows(2) {
                            let (d0, m0) = w[0];
                            let (d1, m1) = w[1];
                            if dist <= d1 {
                                let t = if d1 > d0 { (dist - d0) / (d1 - d0) } else { 0.0 };
                                val *= m0 + (m1 - m0) * t;
                                break;
                            }
                        }
                    }
                }
                ModTag::ModFlagOr { mod_flags } => {
                    if (self.flags & mod_flags) == 0 {
                        return None;
                    }
                }
                ModTag::KeywordFlagAnd { kw_flags } => {
                    if (self.kw_flags & kw_flags) != kw_flags {
                        return None;
                    }
                }
                ModTag::Limit { limit, neg } => {
                    val = if neg {
                        f64_max(val, -limit)
                    } else {
                        f64_min(val, limit)
                    };
                }
                ModTag::Unsupported { .. } => {
                    *saw_unsupported = true;
                    return None;
                }
            }
        }
        Some(val)
    }
}

/// Flat bucketed modifier store with O(1) presence bitset check.
#[derive(Clone, Debug, Default)]
pub struct ModDB {
    pub mods: Vec<Mod>,
    pub tags: Vec<ModTag>,
    pub var_lists: Vec<u32>,
    pub ramps: Vec<(f64, f64)>,
    pub buckets: Vec<StatBucket>,
    pub present_words: Vec<u64>,
}

impl ModDB {
    /// Build a flat bucketed `ModDB` sorted by `stat_id` from unsorted mods.
    pub fn from_mods(
        num_stats: usize,
        mut mods: Vec<Mod>,
        tags: Vec<ModTag>,
        var_lists: Vec<u32>,
        ramps: Vec<(f64, f64)>,
    ) -> Self {
        let mut max_stat = num_stats;
        for m in &mods {
            let sid = m.stat_id as usize;
            if sid != STAT_UNSET as usize && sid + 1 > max_stat {
                max_stat = sid + 1;
            }
        }
        // Stable sort groups identical stat_id contiguously while keeping insertion order.
        mods.sort_by_key(|m| m.stat_id);
        let mut buckets = vec![StatBucket::default(); max_stat];
        let words = (max_stat + 63) / 64;
        let mut present_words = vec![0u64; words];

        let mut i = 0usize;
        while i < mods.len() {
            let sid = mods[i].stat_id;
            let start = i;
            while i < mods.len() && mods[i].stat_id == sid {
                i += 1;
            }
            if (sid as usize) < max_stat {
                buckets[sid as usize] = StatBucket {
                    offset: start as u32,
                    len: (i - start) as u32,
                };
                present_words[(sid as usize) >> 6] |= 1u64 << (sid & 63);
            }
        }

        Self {
            mods,
            tags,
            var_lists,
            ramps,
            buckets,
            present_words,
        }
    }

    #[inline(always)]
    pub fn has_bucket(&self, stat_id: u16) -> bool {
        if stat_id == STAT_UNSET {
            return false;
        }
        let idx = stat_id as usize;
        let w = idx >> 6;
        if w >= self.present_words.len() {
            return false;
        }
        (self.present_words[w] & (1u64 << (idx & 63))) != 0
    }

    #[inline(always)]
    pub fn bucket_slice(&self, stat_id: u16) -> (u32, &[Mod]) {
        if !self.has_bucket(stat_id) {
            return (0, &[]);
        }
        let b = self.buckets[stat_id as usize];
        let s = b.offset as usize;
        let e = s + b.len as usize;
        (b.offset, &self.mods[s..e])
    }

    #[inline(always)]
    pub fn bucket_count(&self) -> usize {
        self.present_words
            .iter()
            .map(|w| w.count_ones() as usize)
            .sum()
    }

    #[inline(always)]
    pub fn query<'a>(&'a self, ctx: &'a EvalContext) -> QueryView<'a> {
        QueryView {
            base: self,
            extra_layer: None,
            add_mods: &[],
            add_tags: &[],
            add_var_lists: &[],
            add_ramps: &[],
            skip_base_indices: &[],
            skip_source_ids: &[],
            ctx,
            flags: ctx.flags,
            kw_flags: ctx.kw_flags,
            high_precision_more: false,
        }
    }
}

/// Zero-clone overlay view over an immutable base `ModDB`, optional second layer
/// (e.g. `skillMods` layered above `playerMods`), plus candidate added mods and skip lists.
#[derive(Copy, Clone)]
pub struct QueryView<'a> {
    pub base: &'a ModDB,
    pub extra_layer: Option<&'a ModDB>,
    pub add_mods: &'a [Mod],
    pub add_tags: &'a [ModTag],
    pub add_var_lists: &'a [u32],
    pub add_ramps: &'a [(f64, f64)],
    pub skip_base_indices: &'a [u32],
    pub skip_source_ids: &'a [u32],
    pub ctx: &'a EvalContext,
    pub flags: u64,
    pub kw_flags: u32,
    pub high_precision_more: bool,
}

impl<'a> QueryView<'a> {
    #[inline(always)]
    pub fn with_flags(mut self, flags: u64, kw_flags: u32) -> Self {
        self.flags = flags;
        self.kw_flags = kw_flags;
        self
    }

    #[inline(always)]
    pub fn with_extra_layer(mut self, layer: &'a ModDB) -> Self {
        self.extra_layer = Some(layer);
        self
    }

    #[inline(always)]
    pub fn with_overlay(
        mut self,
        add_mods: &'a [Mod],
        add_tags: &'a [ModTag],
        add_var_lists: &'a [u32],
        add_ramps: &'a [(f64, f64)],
        skip_base_indices: &'a [u32],
        skip_source_ids: &'a [u32],
    ) -> Self {
        self.add_mods = add_mods;
        self.add_tags = add_tags;
        self.add_var_lists = add_var_lists;
        self.add_ramps = add_ramps;
        self.skip_base_indices = skip_base_indices;
        self.skip_source_ids = skip_source_ids;
        self
    }

    #[inline(always)]
    pub fn with_ctx(mut self, ctx: &'a EvalContext) -> Self {
        self.ctx = ctx;
        self
    }

    #[inline(always)]
    fn is_skipped(&self, abs_idx: u32, src_id: u32) -> bool {
        if !self.skip_base_indices.is_empty() && self.skip_base_indices.contains(&abs_idx) {
            return true;
        }
        if !self.skip_source_ids.is_empty() && self.skip_source_ids.contains(&src_id) {
            return true;
        }
        false
    }

    #[inline(always)]
    fn mod_matches_flags(&self, m: &Mod) -> bool {
        (self.flags & m.flags) == m.flags && match_keyword_flags(self.kw_flags, m.kw_flags)
    }

    #[inline]
    fn eval_single(
        &self,
        m: &Mod,
        tags_pool: &[ModTag],
        var_lists: &[u32],
        ramps: &[(f64, f64)],
        saw_unsupported: &mut bool,
    ) -> Option<f64> {
        if m.tag_len == 0 {
            return Some(m.value);
        }
        let s = m.tag_off as usize;
        let e = s.saturating_add(m.tag_len as usize);
        if e > tags_pool.len() {
            *saw_unsupported = true;
            return None;
        }
        self.ctx
            .eval_mod_tags(m.value, &tags_pool[s..e], var_lists, ramps, saw_unsupported)
    }

    #[inline]
    fn visit_stat<F: FnMut(ModType, f64)>(
        &self,
        stat_id: u16,
        want_type: Option<ModType>,
        mut f: F,
    ) {
        if stat_id == STAT_UNSET {
            return;
        }
        let mut saw_unsup = false;
        let (base_off, base_slice) = self.base.bucket_slice(stat_id);
        for (i, m) in base_slice.iter().enumerate() {
            let abs_idx = base_off + i as u32;
            if self.is_skipped(abs_idx, m.source_id) {
                continue;
            }
            let mt = m.kind();
            if let Some(wt) = want_type {
                if mt != wt {
                    continue;
                }
            }
            if !self.mod_matches_flags(m) {
                continue;
            }
            if let Some(v) = self.eval_single(
                m,
                &self.base.tags,
                &self.base.var_lists,
                &self.base.ramps,
                &mut saw_unsup,
            ) {
                f(mt, v);
            }
        }
        if let Some(layer) = self.extra_layer {
            let (_off, layer_slice) = layer.bucket_slice(stat_id);
            for m in layer_slice {
                if !self.skip_source_ids.is_empty() && self.skip_source_ids.contains(&m.source_id) {
                    continue;
                }
                let mt = m.kind();
                if let Some(wt) = want_type {
                    if mt != wt {
                        continue;
                    }
                }
                if !self.mod_matches_flags(m) {
                    continue;
                }
                if let Some(v) = self.eval_single(
                    m,
                    &layer.tags,
                    &layer.var_lists,
                    &layer.ramps,
                    &mut saw_unsup,
                ) {
                    f(mt, v);
                }
            }
        }
        for m in self.add_mods {
            if m.stat_id != stat_id {
                continue;
            }
            let mt = m.kind();
            if let Some(wt) = want_type {
                if mt != wt {
                    continue;
                }
            }
            if !self.mod_matches_flags(m) {
                continue;
            }
            if let Some(v) = self.eval_single(
                m,
                self.add_tags,
                self.add_var_lists,
                self.add_ramps,
                &mut saw_unsup,
            ) {
                f(mt, v);
            }
        }
    }

    pub fn sum(&self, mod_type: ModType, stat_id: u16) -> f64 {
        let mut total = 0.0;
        self.visit_stat(stat_id, Some(mod_type), |_, v| total += v);
        total
    }

    pub fn sum_multi(&self, mod_type: ModType, stat_ids: &[u16]) -> f64 {
        let mut total = 0.0;
        for &sid in stat_ids {
            total += self.sum(mod_type, sid);
        }
        total
    }

    /// Matches PoB2 `ModDB:MoreInternal`: multiplies `1 + v / 100` and rounds per bucket to 2 decimals
    /// unless `high_precision_more` is enabled.
    pub fn more(&self, stat_id: u16) -> f64 {
        let mut prod = 1.0;
        self.visit_stat(stat_id, Some(ModType::More), |_, v| {
            prod *= 1.0 + v * 0.01;
        });
        if self.high_precision_more {
            prod
        } else {
            pob_round2(prod)
        }
    }

    pub fn more_multi(&self, stat_ids: &[u16]) -> f64 {
        let mut total = 1.0;
        for &sid in stat_ids {
            total *= self.more(sid);
        }
        total
    }

    pub fn flag(&self, stat_id: u16) -> bool {
        let mut found = false;
        self.visit_stat(stat_id, Some(ModType::Flag), |_, v| {
            if v != 0.0 {
                found = true;
            }
        });
        found
    }

    pub fn override_val(&self, stat_id: u16) -> Option<f64> {
        let mut out = None;
        self.visit_stat(stat_id, Some(ModType::Override), |_, v| {
            if out.is_none() {
                out = Some(v);
            }
        });
        out
    }

    pub fn max_val(&self, stat_id: u16) -> Option<f64> {
        let mut out: Option<f64> = None;
        self.visit_stat(stat_id, Some(ModType::Max), |_, v| {
            out = Some(match out {
                Some(cur) => f64_max(cur, v),
                None => v,
            });
        });
        out
    }

    pub fn min_val(&self, stat_id: u16) -> Option<f64> {
        let mut out: Option<f64> = None;
        self.visit_stat(stat_id, Some(ModType::Min), |_, v| {
            out = Some(match out {
                Some(cur) => f64_min(cur, v),
                None => v,
            });
        });
        out
    }

    pub fn has_mod(&self, mod_type: ModType, stat_id: u16) -> bool {
        if stat_id == STAT_UNSET {
            return false;
        }
        let (base_off, base_slice) = self.base.bucket_slice(stat_id);
        for (i, m) in base_slice.iter().enumerate() {
            if !self.is_skipped(base_off + i as u32, m.source_id)
                && m.kind() == mod_type
                && self.mod_matches_flags(m)
            {
                return true;
            }
        }
        if let Some(layer) = self.extra_layer {
            let (_, layer_slice) = layer.bucket_slice(stat_id);
            for m in layer_slice {
                if !self.skip_source_ids.contains(&m.source_id)
                    && m.kind() == mod_type
                    && self.mod_matches_flags(m)
                {
                    return true;
                }
            }
        }
        for m in self.add_mods {
            if m.stat_id == stat_id && m.kind() == mod_type && self.mod_matches_flags(m) {
                return true;
            }
        }
        false
    }

    pub fn has_unsupported_tag_for_stat(&self, stat_id: u16, want_type: Option<ModType>) -> bool {
        if stat_id == STAT_UNSET {
            return false;
        }
        let check_slice = |slice: &[Mod], tags_pool: &[ModTag], base_off: u32, check_idx: bool| -> bool {
            for (i, m) in slice.iter().enumerate() {
                if check_idx && self.is_skipped(base_off + i as u32, m.source_id) {
                    continue;
                }
                if !check_idx && !self.skip_source_ids.is_empty() && self.skip_source_ids.contains(&m.source_id) {
                    continue;
                }
                if let Some(wt) = want_type {
                    if m.kind() != wt {
                        continue;
                    }
                }
                if !self.mod_matches_flags(m) {
                    continue;
                }
                if m.tag_len == 0 {
                    continue;
                }
                let s = m.tag_off as usize;
                let e = s.saturating_add(m.tag_len as usize);
                if e > tags_pool.len() {
                    return true;
                }
                for tag in &tags_pool[s..e] {
                    match *tag {
                        ModTag::Unsupported { .. }
                        | ModTag::PerStat {
                            stat_id: STAT_UNSET,
                            ..
                        }
                        | ModTag::PercentStat {
                            stat_id: STAT_UNSET,
                            ..
                        }
                        | ModTag::StatThreshold {
                            stat_id: STAT_UNSET,
                            ..
                        }
                        | ModTag::ActorCondition {
                            actor: ActorKind::Unknown,
                            ..
                        }
                        | ModTag::Multiplier {
                            actor: ActorKind::Unknown,
                            ..
                        }
                        | ModTag::MultiplierThreshold {
                            actor: ActorKind::Unknown,
                            ..
                        } => return true,
                        _ => {}
                    }
                }
            }
            false
        };
        let (base_off, base_slice) = self.base.bucket_slice(stat_id);
        if check_slice(base_slice, &self.base.tags, base_off, true) {
            return true;
        }
        if let Some(layer) = self.extra_layer {
            let (_, layer_slice) = layer.bucket_slice(stat_id);
            if check_slice(layer_slice, &layer.tags, 0, false) {
                return true;
            }
        }
        false
    }

    pub fn has_unsupported_tag_multi(&self, stat_ids: &[u16], want_type: Option<ModType>) -> bool {
        for &sid in stat_ids {
            if self.has_unsupported_tag_for_stat(sid, want_type) {
                return true;
            }
        }
        false
    }

    #[inline(always)]
    pub fn calc_mod(&self, stat_ids: &[u16]) -> f64 {
        let inc = self.sum_multi(ModType::Inc, stat_ids);
        let more = self.more_multi(stat_ids);
        f64_clamp(1.0 + inc * 0.01, 0.0, f64::INFINITY) * more
    }
}

/// Pre-resolved `u16` stat IDs for fast zero-string-lookup incremental evaluation.
#[derive(Clone, Debug)]
pub struct WellKnownStats {
    // Attributes
    pub str_stat: u16,
    pub dex_stat: u16,
    pub int_stat: u16,
    pub str_dex: u16,
    pub str_int: u16,
    pub dex_int: u16,
    pub all_attributes: u16,
    pub lowest_attribute: u16,
    pub highest_attribute: u16,
    // Pools
    pub life: u16,
    pub extra_life: u16,
    pub life_total: u16,
    pub mana: u16,
    pub extra_mana: u16,
    pub mana_total: u16,
    pub energy_shield: u16,
    pub energy_shield_total: u16,
    pub ward: u16,
    pub ward_total: u16,
    pub spirit: u16,
    pub spirit_total: u16,
    // Defences
    pub armour: u16,
    pub evasion: u16,
    pub armour_and_evasion: u16,
    pub defences: u16,
    pub melee_evasion: u16,
    pub projectile_evasion: u16,
    pub spell_evasion: u16,
    pub spell_projectile_evasion: u16,
    pub evasion_chance: u16,
    pub melee_evade_chance: u16,
    pub projectile_evade_chance: u16,
    pub spell_evade_chance: u16,
    pub spell_projectile_evade_chance: u16,
    pub evade_chance_max: u16,
    pub deflection_rating: u16,
    pub evasion_gain_as_deflection: u16,
    pub armour_gain_as_deflection: u16,
    pub deflect_effect: u16,
    pub block_chance: u16,
    pub block_chance_max: u16,
    pub base_block_chance_max: u16,
    pub spell_block_chance: u16,
    pub spell_block_chance_max: u16,
    pub phys_damage_reduction: u16,
    pub base_phys_damage_reduction: u16,
    pub damage_reduction_max: u16,
    pub armour_defense: u16,
    pub armour_applies_to: [u16; 5],
    pub armour_applies_to_ele: u16,
    pub armour_does_not_apply_to: [u16; 5],
    pub evasion_applies_to: [u16; 5],
    pub evasion_applies_to_ele: u16,
    pub evasion_does_not_apply_to: [u16; 5],
    pub es_applies_to: [u16; 5],
    pub es_applies_to_ele: u16,
    pub es_does_not_apply_to: [u16; 5],
    pub aegis_stats: [u16; 7], // shared, ele, Phys, Light, Cold, Fire, Chaos
    pub mom_type_mana_before_life: [u16; 5],
    pub on_block_stats: [u16; 6], // LifeOnBlock, ESOnBlock, ESSpellOnBlock, ManaOnBlock, WardOnBlock, DamageTakenOnBlock
    pub deal_no: [u16; 5],        // DealNoPhysical, Lightning, Cold, Fire, Chaos
    pub exert_warcry_count: u16,
    pub num_infernal_empowers: u16,
    pub light_radius: u16,
    pub projectile_speed: u16,
    pub proj_speed_applies_to_bow: u16,
    pub light_radius_applies_any: Vec<u16>,
    pub proj_speed_applies_any: Vec<u16>,
    // Resists
    pub fire_resist: u16,
    pub cold_resist: u16,
    pub lightning_resist: u16,
    pub chaos_resist: u16,
    pub elemental_resist: u16,
    pub fire_resist_max: u16,
    pub cold_resist_max: u16,
    pub lightning_resist_max: u16,
    pub chaos_resist_max: u16,
    pub elemental_resist_max: u16,
    // Offence
    pub damage: u16,
    pub physical_damage: u16,
    pub elemental_damage: u16,
    pub fire_damage: u16,
    pub cold_damage: u16,
    pub lightning_damage: u16,
    pub chaos_damage: u16,
    pub min_damage: [u16; 5], // Phys, Light, Cold, Fire, Chaos
    pub max_damage: [u16; 5],
    pub added_damage: u16,
    pub added_type_damage: [u16; 5],
    pub crit_chance: u16,
    pub crit_chance_cap: u16,
    pub crit_multiplier: u16,
    pub speed: u16,
    pub total_attack_time: u16,
    pub total_cast_time: u16,
    pub action_speed: u16,
    pub accuracy: u16,
    pub hit_chance: u16,
    pub dps: u16,
    // Recovery & cost
    pub mana_regen: u16,
    pub mana_regen_recovery: u16,
    pub mana_recovery_rate: u16,
    pub mana_regen_rate: u16,
    pub life_regen: u16,
    pub life_regen_recovery: u16,
    pub es_regen: u16,
    pub mana_cost: u16,
    // Structural / special flags
    pub chaos_inoculation: u16,
    pub iron_reflexes: u16,
    pub cannot_have_es: u16,
    pub chaos_not_double_es: u16,
    pub cannot_evade: u16,
    pub always_evade: u16,
    pub cannot_be_evaded: u16,
    pub no_str_bonus_life: u16,
    pub halves_life_from_str: u16,
    pub no_dex_bonus_accuracy: u16,
    pub no_int_bonus_mana: u16,
    pub crit_chance_lucky: u16,
    pub bifurcate_crit: u16,
    pub inevitable_crit: u16,
    pub no_crit_multiplier: u16,
    pub deflect_is_lucky: u16,
    pub always_deflect: u16,
    pub enemy_acc_dist_penalty: u16,
    pub spell_block_is_block: u16,
    pub mom_mana_before_life: u16,
    pub melding_ele_max: u16,
    pub unlucky_evade: u16,
    // Conversion & gain-as matrix [from][to] (Phys, Light, Cold, Fire, Chaos)
    pub convert_to: [[u16; 5]; 5],
    pub skill_convert_to: [[u16; 5]; 5],
    pub gain_as: [[u16; 5]; 5],
    pub dmg_as: [[u16; 5]; 5],
    pub skill_gain_as: [[u16; 5]; 5],
    pub ele_convert_to: [u16; 5],
    pub ele_gain_as: [u16; 5],
    pub non_chaos_convert_to: [u16; 5],
    pub non_chaos_gain_as: [u16; 5],
    pub global_gain_as: [u16; 5],
    // Flat stat name lookup for classification
    pub stat_names_count: usize,
    pub inert_stat_mask: Vec<bool>,
}

/// Strictly PoB2-verified inert secondary stats that never change
/// `[d_log_dps, d_log_ehp, d_log_phys, d_log_ele, d_spirit, d_mana_regen]`.
/// Verified against `build/preview101/preview/src/Modules/Calc*.lua` AND
/// live PoB2 Preview across 30+ archived builds + full passive tree audit.
/// NEVER includes ArmourAppliesTo*, EvasionAppliesTo*, EnergyShieldAppliesTo*,
/// DamageTaken*, ExtraSkill, MinionModifier, EnemyModifier, ExtraAura*,
/// Conversion, GainAs, Penetration, Aegis, AilmentMagnitude/Chance/Duration,
/// AreaOfEffect, ReloadSpeed, CanCull, CullPercent, AccuracyPenalty,
/// ActiveTotemLimit, ActiveMinionLimit, AncestralBoostDamage, MinimumWarcryPower,
/// CooldownRecovery, AdditionalCooldownUses, ReservationEfficiency, *OnBlock,
/// *OnSuppress, Duration, MovementSpeed, or ProjectileSpeedAppliesToBowDamage.
fn is_known_inert_name(name: &str) -> bool {
    matches!(
        name,
        // Stun / Freeze / Electrocute / Pin / Immobilise buildup & thresholds
        "EnemyHeavyStunBuildup"
            | "EnemyFreezeBuildup"
            | "EnemyElectrocuteBuildup"
            | "EnemyImmobilisationBuildup"
            | "EnemyPinBuildup"
            | "EnemyDazeBuildup"
            | "StunThreshold"
            | "StunThresholdFromEnergyShield"
            | "StunRecovery"
            | "StunImmune"
            | "FreezeThreshold"
            | "AilmentThreshold"
            | "AilmentThresholdFromEnergyShield"
            | "CanPin"
            // Non-DPS ailment control & self-debuffs/immunities
            | "EnemyFreezeDuration"
            | "EnemyChillDuration"
            | "EnemyChillMagnitude"
            | "SelfIgniteEffect"
            | "SelfChillEffect"
            | "SelfBleedEffect"
            | "SelfShockEffect"
            | "SelfPoisonEffect"
            | "SelfIgniteDuration"
            | "SelfChillDuration"
            | "SelfBleedDuration"
            | "SelfPoisonDuration"
            | "SelfDebuffExpirationRate"
            | "SlowEffectOnSelf"
            | "UnaffectedBySlows"
            | "PoisonImmune"
            | "BleedImmune"
            | "IgniteImmune"
            | "FreezeImmune"
            | "ChillImmune"
            | "ShockImmune"
            // Flasks, charms, remnants, on-kill, on-hit, leech, recoup, non-mana regen/recharge
            | "FlaskLifeRecovery"
            | "FlaskManaRecovery"
            | "FlaskChargesGenerated"
            | "FlaskChargesUsed"
            | "FlaskEffect"
            | "FlaskDuration"
            | "LifeFlaskChargesGenerated"
            | "ManaFlaskChargesGenerated"
            | "LifeFlaskChargesUsed"
            | "ManaFlaskChargesUsed"
            | "LifeFlaskChargesGained"
            | "ManaFlaskChargesGained"
            | "FlaskChargesGained"
            | "CharmChargesGenerated"
            | "CharmChargesGained"
            | "CharmEffect"
            | "CharmLimit"
            | "CharmMana"
            | "CharmDuration"
            | "RemnantDistance"
            | "RemnantEffect"
            | "LifeOnKill"
            | "ManaOnKill"
            | "LifeOnHit"
            | "ManaOnHit"
            | "LifeLeechAmount"
            | "DamageLifeLeech"
            | "LifeLeechBasedOnElementalDamage"
            | "LifeLeechSpeed"
            | "ManaLeechAmount"
            | "DamageManaLeech"
            | "EnergyShieldLeechAmount"
            | "EnergyShieldRechargeFaster"
            | "EnergyShieldRecharge"
            | "LifeRecoveryRate"
            | "EnergyShieldRecoveryRate"
            | "LifeRegenPercent"
            // Hybrid attribute summary metadata (PoB2 already decomposes into Str/Dex/Int mods)
            | "StrDex"
            | "StrInt"
            | "DexInt"
            // Utility / meta / cosmetic / tree metadata
            | "ItemRarity"
            | "ItemQuantity"
            | "ExperienceGain"
            | "GoldFound"
            | "WeaponSwapSpeed"
            | "SkillSlots"
            | "AdditionalRingSlot"
            | "NonUniqueTimeLostJewelRadius"
            | "SocketRunesOnCharacter"
            | "EnableProsperosCoins"
            | "HonourShrine"
            | "KillstreakGained"
            | "PassivePointsToWeaponSetPoints"
            | "FeathersPerDodge"
            | "OwlFeatherRate"
            | "ArcEvents"
            // Non-DPS totem/warcry/curse/proj/energy/concentration/glory/parry/movement-penalty stats
            | "TotemPlacementSpeed"
            | "MinionRevivalSpeed"
            | "WarcryCooldownRecovery"
            | "EnemyCurseLimit"
            | "CurseDuration"
            | "CurseAreaOfEffect"
            | "StrikeSplashRadius"
            | "PierceChance"
            | "PierceCount"
            | "ChainChance"
            | "TerrainChainChance"
            | "MaximumEnergy"
            | "EnergyGenerated"
            | "EnergyConsumeHalfChance"
            | "EnergyRefundChance"
            | "ConcentrationPercent"
            | "ConcentrationBreak"
            | "ConcentrationRecovery"
            | "GloryGeneration"
            | "GloryPerTick"
            | "ForgedGain"
            | "ParryDebuffDuration"
            | "ParryDebuffMagnitude"
            | "SurroundedArea"
            | "IceCrystalLife"
            | "AncestralBoostAreaOfEffect"
            | "MovementSpeedPenalty"
            | "EnduranceChargesDuration"
            | "PowerChargesDuration"
            | "FrenzyChargesDuration"
            | "InherentRageLoss"
            | "ExtraInfusions"
            | "ExtraFreezeUses"
            | "ExtraFrenzyChance"
            | "ThirdSlamAftershocks"
            | "MirageStrikes"
            | "ThrownCold"
            | "ThrownFire"
            | "ThrownLightning"
            | "Condition:StrategicEmbankments"
            | "Condition:CeremonialAblution"
            | "Command:ChilledGroundBurstWaterDjinn"
            | "Command:ChilledGroundOasisConvertWaterDjinn"
            | "Command:ESRechargeForceRestartWaterDjinn"
            | "Command:ExplosiveTeleportSandDjinn"
            | "Command:FireRuneFireDjinn"
            | "Command:HandSlamSandDjinn"
            | "Command:MassFusilladeFireDjinn"
            | "Command:MeteorFireDjinn"
    )
}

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

impl WellKnownStats {
    pub fn resolve(names: &[String]) -> Self {
        let mut min_damage = [STAT_UNSET; 5];
        let mut max_damage = [STAT_UNSET; 5];
        let mut added_type_damage = [STAT_UNSET; 5];
        let mut convert_to = [[STAT_UNSET; 5]; 5];
        let mut skill_convert_to = [[STAT_UNSET; 5]; 5];
        let mut gain_as = [[STAT_UNSET; 5]; 5];
        let mut dmg_as = [[STAT_UNSET; 5]; 5];
        let mut skill_gain_as = [[STAT_UNSET; 5]; 5];
        let mut ele_convert_to = [STAT_UNSET; 5];
        let mut ele_gain_as = [STAT_UNSET; 5];
        let mut non_chaos_convert_to = [STAT_UNSET; 5];
        let mut non_chaos_gain_as = [STAT_UNSET; 5];
        let mut global_gain_as = [STAT_UNSET; 5];

        for i in 0..5 {
            let dt = DMG_NAMES[i];
            min_damage[i] = find_concat2(names, dt, "Min");
            max_damage[i] = find_concat2(names, dt, "Max");
            added_type_damage[i] = find_concat3(names, "Added", dt, "Damage");
            ele_convert_to[i] = find_concat2(names, "ElementalDamageConvertTo", dt);
            ele_gain_as[i] = find_concat2(names, "ElementalDamageGainAs", dt);
            non_chaos_convert_to[i] = find_concat2(names, "NonChaosDamageConvertTo", dt);
            non_chaos_gain_as[i] = find_concat2(names, "NonChaosDamageGainAs", dt);
            global_gain_as[i] = find_concat2(names, "DamageGainAs", dt);
            for j in 0..5 {
                let dst = DMG_NAMES[j];
                convert_to[i][j] = find_concat3(names, dt, "DamageConvertTo", dst);
                skill_convert_to[i][j] = {
                    let mut p = String::from("Skill");
                    p.push_str(dt);
                    p.push_str("DamageConvertTo");
                    find_concat2(names, &p, dst)
                };
                gain_as[i][j] = find_concat3(names, dt, "DamageGainAs", dst);
                dmg_as[i][j] = find_concat3(names, dt, "DamageAs", dst);
                skill_gain_as[i][j] = {
                    let mut p = String::from("Skill");
                    p.push_str(dt);
                    p.push_str("DamageGainAs");
                    find_concat2(names, &p, dst)
                };
            }
        }

        let mut armour_applies_to = [STAT_UNSET; 5];
        let mut armour_does_not_apply_to = [STAT_UNSET; 5];
        let mut evasion_applies_to = [STAT_UNSET; 5];
        let mut evasion_does_not_apply_to = [STAT_UNSET; 5];
        let mut es_applies_to = [STAT_UNSET; 5];
        let mut es_does_not_apply_to = [STAT_UNSET; 5];
        let mut mom_type_mana_before_life = [STAT_UNSET; 5];
        for i in 0..5 {
            let dt = DMG_NAMES[i];
            armour_applies_to[i] = find_concat3(names, "ArmourAppliesTo", dt, "DamageTaken");
            armour_does_not_apply_to[i] =
                find_concat3(names, "ArmourDoesNotApplyTo", dt, "DamageTaken");
            evasion_applies_to[i] = find_concat3(names, "EvasionAppliesTo", dt, "DamageTaken");
            evasion_does_not_apply_to[i] =
                find_concat3(names, "EvasionDoesNotApplyTo", dt, "DamageTaken");
            es_applies_to[i] = find_concat3(names, "EnergyShieldAppliesTo", dt, "DamageTaken");
            es_does_not_apply_to[i] =
                find_concat3(names, "EnergyShieldDoesNotApplyTo", dt, "DamageTaken");
            mom_type_mana_before_life[i] =
                find_concat2(names, dt, "DamageTakenFromManaBeforeLife");
        }
        let aegis_stats = [
            find_stat(names, "AegisValue"),
            find_stat(names, "ElementalAegisValue"),
            find_stat(names, "PhysicalAegisValue"),
            find_stat(names, "LightningAegisValue"),
            find_stat(names, "ColdAegisValue"),
            find_stat(names, "FireAegisValue"),
            find_stat(names, "ChaosAegisValue"),
        ];
        let on_block_stats = [
            find_stat(names, "LifeOnBlock"),
            find_stat(names, "EnergyShieldOnBlock"),
            find_stat(names, "EnergyShieldOnSpellBlock"),
            find_stat(names, "ManaOnBlock"),
            find_stat(names, "WardOnBlock"),
            find_stat(names, "DamageTakenOnBlock"),
        ];
        let mut deal_no = [STAT_UNSET; 5];
        for i in 0..5 {
            deal_no[i] = find_concat2(names, "DealNo", DMG_NAMES[i]);
        }
        let mut light_radius_applies_any = Vec::new();
        let mut proj_speed_applies_any = Vec::new();
        let mut inert_stat_mask = vec![false; names.len()];
        for (i, n) in names.iter().enumerate() {
            if is_known_inert_name(n) {
                inert_stat_mask[i] = true;
            }
            if i < u16::MAX as usize {
                if n.contains("LightRadiusAppliesTo") || n.contains("PerLightRadius") {
                    light_radius_applies_any.push(i as u16);
                }
                if n.contains("ProjectileSpeedAppliesTo") {
                    proj_speed_applies_any.push(i as u16);
                }
            }
        }

        Self {
            str_stat: find_stat(names, "Str"),
            dex_stat: find_stat(names, "Dex"),
            int_stat: find_stat(names, "Int"),
            str_dex: find_stat(names, "StrDex"),
            str_int: find_stat(names, "StrInt"),
            dex_int: find_stat(names, "DexInt"),
            all_attributes: find_stat(names, "AllAttributes"),
            lowest_attribute: find_stat(names, "LowestAttribute"),
            highest_attribute: find_stat(names, "HighestAttribute"),
            life: find_stat(names, "Life"),
            extra_life: find_stat(names, "ExtraLife"),
            life_total: find_stat(names, "LifeTotal"),
            mana: find_stat(names, "Mana"),
            extra_mana: find_stat(names, "ExtraMana"),
            mana_total: find_stat(names, "ManaTotal"),
            energy_shield: find_stat(names, "EnergyShield"),
            energy_shield_total: find_stat(names, "EnergyShieldTotal"),
            ward: find_stat(names, "Ward"),
            ward_total: find_stat(names, "WardTotal"),
            spirit: find_stat(names, "Spirit"),
            spirit_total: find_stat(names, "SpiritTotal"),
            armour: find_stat(names, "Armour"),
            evasion: find_stat(names, "Evasion"),
            armour_and_evasion: find_stat(names, "ArmourAndEvasion"),
            defences: find_stat(names, "Defences"),
            melee_evasion: find_stat(names, "MeleeEvasion"),
            projectile_evasion: find_stat(names, "ProjectileEvasion"),
            spell_evasion: find_stat(names, "SpellEvasion"),
            spell_projectile_evasion: find_stat(names, "SpellProjectileEvasion"),
            evasion_chance: find_stat(names, "EvadeChance"),
            melee_evade_chance: find_stat(names, "MeleeEvadeChance"),
            projectile_evade_chance: find_stat(names, "ProjectileEvadeChance"),
            spell_evade_chance: find_stat(names, "SpellEvadeChance"),
            spell_projectile_evade_chance: find_stat(names, "SpellProjectileEvadeChance"),
            evade_chance_max: find_stat(names, "EvadeChanceMax"),
            deflection_rating: find_stat(names, "DeflectionRating"),
            evasion_gain_as_deflection: find_stat(names, "EvasionGainAsDeflection"),
            armour_gain_as_deflection: find_stat(names, "ArmourGainAsDeflection"),
            deflect_effect: find_stat(names, "DeflectEffect"),
            block_chance: find_stat(names, "BlockChance"),
            block_chance_max: find_stat(names, "BlockChanceMax"),
            base_block_chance_max: find_stat(names, "BaseBlockChanceMax"),
            spell_block_chance: find_stat(names, "SpellBlockChance"),
            spell_block_chance_max: find_stat(names, "SpellBlockChanceMax"),
            phys_damage_reduction: find_stat(names, "PhysicalDamageReduction"),
            base_phys_damage_reduction: find_stat(names, "BasePhysicalDamageReduction"),
            damage_reduction_max: find_stat(names, "DamageReductionMax"),
            armour_defense: find_stat(names, "ArmourDefense"),
            armour_applies_to,
            armour_applies_to_ele: find_stat(names, "ArmourAppliesToElementalDamageTaken"),
            armour_does_not_apply_to,
            evasion_applies_to,
            evasion_applies_to_ele: find_stat(names, "EvasionAppliesToElementalDamageTaken"),
            evasion_does_not_apply_to,
            es_applies_to,
            es_applies_to_ele: find_stat(names, "EnergyShieldAppliesToElementalDamageTaken"),
            es_does_not_apply_to,
            aegis_stats,
            mom_type_mana_before_life,
            on_block_stats,
            deal_no,
            exert_warcry_count: find_stat(names, "Multiplier:EmpoweringWarcryCount"),
            num_infernal_empowers: find_stat(names, "NumInfernalEmpowers"),
            light_radius: find_stat(names, "LightRadius"),
            projectile_speed: find_stat(names, "ProjectileSpeed"),
            proj_speed_applies_to_bow: find_stat(names, "ProjectileSpeedAppliesToBowDamage"),
            light_radius_applies_any,
            proj_speed_applies_any,
            fire_resist: find_stat(names, "FireResist"),
            cold_resist: find_stat(names, "ColdResist"),
            lightning_resist: find_stat(names, "LightningResist"),
            chaos_resist: find_stat(names, "ChaosResist"),
            elemental_resist: find_stat(names, "ElementalResist"),
            fire_resist_max: find_stat(names, "FireResistMax"),
            cold_resist_max: find_stat(names, "ColdResistMax"),
            lightning_resist_max: find_stat(names, "LightningResistMax"),
            chaos_resist_max: find_stat(names, "ChaosResistMax"),
            elemental_resist_max: find_stat(names, "ElementalResistMax"),
            damage: find_stat(names, "Damage"),
            physical_damage: find_stat(names, "PhysicalDamage"),
            elemental_damage: find_stat(names, "ElementalDamage"),
            fire_damage: find_stat(names, "FireDamage"),
            cold_damage: find_stat(names, "ColdDamage"),
            lightning_damage: find_stat(names, "LightningDamage"),
            chaos_damage: find_stat(names, "ChaosDamage"),
            min_damage,
            max_damage,
            added_damage: find_stat(names, "AddedDamage"),
            added_type_damage,
            crit_chance: find_stat(names, "CritChance"),
            crit_chance_cap: find_stat(names, "CritChanceCap"),
            crit_multiplier: find_stat(names, "CritMultiplier"),
            speed: find_stat(names, "Speed"),
            total_attack_time: find_stat(names, "TotalAttackTime"),
            total_cast_time: find_stat(names, "TotalCastTime"),
            action_speed: find_stat(names, "ActionSpeed"),
            accuracy: find_stat(names, "Accuracy"),
            hit_chance: find_stat(names, "HitChance"),
            dps: find_stat(names, "DPS"),
            mana_regen: find_stat(names, "ManaRegen"),
            mana_regen_recovery: find_stat(names, "ManaRegenRecovery"),
            mana_recovery_rate: find_stat(names, "ManaRecoveryRate"),
            mana_regen_rate: find_stat(names, "ManaRegenRate"),
            life_regen: find_stat(names, "LifeRegen"),
            life_regen_recovery: find_stat(names, "LifeRegenRecovery"),
            es_regen: find_stat(names, "EnergyShieldRegen"),
            mana_cost: find_stat(names, "ManaCost"),
            chaos_inoculation: find_stat(names, "ChaosInoculation"),
            iron_reflexes: find_stat(names, "IronReflexes"),
            cannot_have_es: find_stat(names, "CannotHaveES"),
            chaos_not_double_es: find_stat(names, "ChaosNotDoubleESDamage"),
            cannot_evade: find_stat(names, "CannotEvade"),
            always_evade: find_stat(names, "AlwaysEvade"),
            cannot_be_evaded: find_stat(names, "CannotBeEvaded"),
            no_str_bonus_life: find_stat(names, "NoStrBonusToLife"),
            halves_life_from_str: find_stat(names, "HalvesLifeFromStrength"),
            no_dex_bonus_accuracy: find_stat(names, "NoDexBonusToAccuracy"),
            no_int_bonus_mana: find_stat(names, "NoIntBonusToMana"),
            crit_chance_lucky: find_stat(names, "CritChanceLucky"),
            bifurcate_crit: find_stat(names, "BifurcateCrit"),
            inevitable_crit: find_stat(names, "InevitableCriticalHits"),
            no_crit_multiplier: find_stat(names, "NoCritMultiplier"),
            deflect_is_lucky: find_stat(names, "DeflectIsLucky"),
            always_deflect: find_stat(names, "AlwaysDeflect"),
            enemy_acc_dist_penalty: find_stat(names, "EnemyAccuracyDistancePenalty"),
            spell_block_is_block: find_stat(names, "SpellBlockChanceIsBlockChance"),
            mom_mana_before_life: find_stat(names, "DamageTakenFromManaBeforeLife"),
            melding_ele_max: find_stat(names, "ElementalResistMaxIsHighestResistMax"),
            unlucky_evade: find_stat(names, "UnluckyEvade"),
            convert_to,
            skill_convert_to,
            gain_as,
            dmg_as,
            skill_gain_as,
            ele_convert_to,
            ele_gain_as,
            non_chaos_convert_to,
            non_chaos_gain_as,
            global_gain_as,
            stat_names_count: names.len(),
            inert_stat_mask,
        }
    }

    #[inline(always)]
    pub fn is_inert_stat(&self, sid: u16) -> bool {
        if sid == STAT_UNSET {
            return false;
        }
        self.inert_stat_mask
            .get(sid as usize)
            .copied()
            .unwrap_or(false)
    }

    #[inline(always)]
    pub fn damage_type_stat(&self, dt: usize) -> u16 {
        match dt {
            0 => self.physical_damage,
            1 => self.lightning_damage,
            2 => self.cold_damage,
            3 => self.fire_damage,
            4 => self.chaos_damage,
            _ => STAT_UNSET,
        }
    }

    #[inline(always)]
    pub fn resist_stat(&self, dt: usize) -> u16 {
        // Indexed by DamageType: Phys=0 (none), Light=1, Cold=2, Fire=3, Chaos=4
        match dt {
            1 => self.lightning_resist,
            2 => self.cold_resist,
            3 => self.fire_resist,
            4 => self.chaos_resist,
            _ => STAT_UNSET,
        }
    }

    #[inline(always)]
    pub fn resist_max_stat(&self, dt: usize) -> u16 {
        match dt {
            1 => self.lightning_resist_max,
            2 => self.cold_resist_max,
            3 => self.fire_resist_max,
            4 => self.chaos_resist_max,
            _ => STAT_UNSET,
        }
    }

    /// True if `stat_id` is directly modeled by the incremental defence/offence engine.
    pub fn is_modeled_stat(&self, sid: u16) -> bool {
        if sid == STAT_UNSET {
            return false;
        }
        let eq = |x: u16| x != STAT_UNSET && x == sid;
        if eq(self.str_stat)
            || eq(self.dex_stat)
            || eq(self.int_stat)
            || eq(self.all_attributes)
            || eq(self.life)
            || eq(self.mana)
            || eq(self.energy_shield)
            || eq(self.ward)
            || eq(self.spirit)
            || eq(self.armour)
            || eq(self.evasion)
            || eq(self.armour_and_evasion)
            || eq(self.defences)
            || eq(self.melee_evasion)
            || eq(self.projectile_evasion)
            || eq(self.spell_evasion)
            || eq(self.spell_projectile_evasion)
            || eq(self.evasion_chance)
            || eq(self.deflection_rating)
            || eq(self.deflect_effect)
            || eq(self.block_chance)
            || eq(self.block_chance_max)
            || eq(self.spell_block_chance)
            || eq(self.spell_block_chance_max)
            || eq(self.phys_damage_reduction)
            || eq(self.fire_resist)
            || eq(self.cold_resist)
            || eq(self.lightning_resist)
            || eq(self.chaos_resist)
            || eq(self.elemental_resist)
            || eq(self.fire_resist_max)
            || eq(self.cold_resist_max)
            || eq(self.lightning_resist_max)
            || eq(self.chaos_resist_max)
            || eq(self.elemental_resist_max)
            || eq(self.damage)
            || eq(self.physical_damage)
            || eq(self.elemental_damage)
            || eq(self.fire_damage)
            || eq(self.cold_damage)
            || eq(self.lightning_damage)
            || eq(self.chaos_damage)
            || eq(self.added_damage)
            || eq(self.crit_chance)
            || eq(self.crit_multiplier)
            || eq(self.speed)
            || eq(self.total_attack_time)
            || eq(self.total_cast_time)
            || eq(self.action_speed)
            || eq(self.accuracy)
            || eq(self.hit_chance)
            || eq(self.dps)
            || eq(self.mana_regen)
            || eq(self.mana_recovery_rate)
            || eq(self.mana_regen_rate)
            || eq(self.life_regen)
            || eq(self.es_regen)
            || eq(self.mana_cost)
        {
            return true;
        }
        for i in 0..5 {
            if eq(self.min_damage[i])
                || eq(self.max_damage[i])
                || eq(self.added_type_damage[i])
                || eq(self.armour_applies_to[i])
                || eq(self.evasion_applies_to[i])
                || eq(self.es_applies_to[i])
            {
                return true;
            }
        }
        false
    }

    /// True if `stat_id` can alter offensive DPS of any socket group (used for multi-group FullDPS guard).
    pub fn is_offence_stat(&self, sid: u16) -> bool {
        if sid == STAT_UNSET {
            return false;
        }
        let eq = |x: u16| x != STAT_UNSET && x == sid;
        if eq(self.damage)
            || eq(self.physical_damage)
            || eq(self.elemental_damage)
            || eq(self.fire_damage)
            || eq(self.cold_damage)
            || eq(self.lightning_damage)
            || eq(self.chaos_damage)
            || eq(self.added_damage)
            || eq(self.crit_chance)
            || eq(self.crit_multiplier)
            || eq(self.speed)
            || eq(self.total_attack_time)
            || eq(self.total_cast_time)
            || eq(self.action_speed)
            || eq(self.accuracy)
            || eq(self.hit_chance)
            || eq(self.dps)
            || eq(self.str_stat)
            || eq(self.dex_stat)
            || eq(self.int_stat)
            || eq(self.all_attributes)
        {
            return true;
        }
        for i in 0..5 {
            if eq(self.min_damage[i])
                || eq(self.max_damage[i])
                || eq(self.added_type_damage[i])
            {
                return true;
            }
        }
        false
    }

    pub fn is_conversion_stat(&self, sid: u16) -> bool {
        if sid == STAT_UNSET {
            return false;
        }
        for i in 0..5 {
            if self.ele_convert_to[i] == sid
                || self.ele_gain_as[i] == sid
                || self.non_chaos_convert_to[i] == sid
                || self.non_chaos_gain_as[i] == sid
                || self.global_gain_as[i] == sid
            {
                return true;
            }
            for j in 0..5 {
                if self.convert_to[i][j] == sid
                    || self.skill_convert_to[i][j] == sid
                    || self.gain_as[i][j] == sid
                    || self.dmg_as[i][j] == sid
                    || self.skill_gain_as[i][j] == sid
                {
                    return true;
                }
            }
        }
        false
    }

    pub fn is_structural_flag_stat(&self, sid: u16) -> bool {
        if sid == STAT_UNSET {
            return false;
        }
        let eq = |x: u16| x != STAT_UNSET && x == sid;
        eq(self.chaos_inoculation)
            || eq(self.iron_reflexes)
            || eq(self.cannot_have_es)
            || eq(self.chaos_not_double_es)
            || eq(self.cannot_evade)
            || eq(self.always_evade)
            || eq(self.cannot_be_evaded)
            || eq(self.crit_chance_lucky)
            || eq(self.bifurcate_crit)
            || eq(self.inevitable_crit)
            || eq(self.no_crit_multiplier)
            || eq(self.deflect_is_lucky)
            || eq(self.always_deflect)
            || eq(self.spell_block_is_block)
            || eq(self.mom_mana_before_life)
            || eq(self.melding_ele_max)
            || eq(self.unlucky_evade)
    }
}
