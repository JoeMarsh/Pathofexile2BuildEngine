//! Microsecond zero-Lua build assembly + `poe2_calcs` + direct GPU combat struct packing (`#![no_std]` + `alloc`).

use alloc::string::String;
use alloc::vec;
use alloc::vec::Vec;

use poe2_calcs::{
    run_full_calc, ActiveSkillConfig, CalcEnv, DamageCategory, ExtraFullDpsGroup, FullCalcOutput,
    MinionConfig, RawEnvInputs, SkillFlags, SlotDefence, SlotDefenceMod,
};
use poe2_moddb::math_nostd::{f64_clamp, f64_floor, f64_max, f64_min, pob_round, pob_round2};
use poe2_moddb::{
    BaselineOutputs, BuildSnapshot, ConversionMatrix, DamageType, EvalContext, KeywordFlag, Mod,
    ModDB, ModFlag, ModTag, ModType, SkillMeta, StatBucket, STAT_UNSET,
};

use crate::format::{
    PatchClass, PatchDataError, RawModTag, SkillLevelBonus, GEM_FLAG_AREA, GEM_FLAG_ATTACK,
    GEM_FLAG_BLEED, GEM_FLAG_CHANNEL, GEM_FLAG_CROSSBOW, GEM_FLAG_DOT, GEM_FLAG_HIT,
    GEM_FLAG_IGNITE, GEM_FLAG_MELEE, GEM_FLAG_MINION, GEM_FLAG_POISON, GEM_FLAG_PROJECTILE,
    GEM_FLAG_SHIELD_ATTACK, GEM_FLAG_SPELL, GEM_FLAG_TOTEM, GEM_FLAG_TRAP, GEM_FLAG_TRIGGERED,
    GEM_FLAG_WARCRY, GLVL_FLAG_CAST_TIME_OVERRIDES_ATK, GLVL_FLAG_CHANNEL_RELEASE,
    GLVL_FLAG_COMBINES_HITS_DW, GLVL_FLAG_DOUBLE_HITS_DW, GLVL_FLAG_FIXED_ATK_SPEED,
    GLVL_FLAG_SHOW_AVERAGE, GMNI_FLAG_FAKE_HIT, GMNI_FLAG_GAS_CLOUD, GMNI_FLAG_SPECTRE_OR_BEAST, ITEM_FLAG_BOW,
    ITEM_FLAG_CROSSBOW, ITEM_FLAG_SHIELD, ITEM_KIND_ARMOUR, ITEM_KIND_WEAPON, MINION_FLAG_AREA,
    MINION_FLAG_MELEE, MINION_FLAG_PROJECTILE, RAW_TAG_SLOT_NAME,
};
use crate::reader::PatchData;

/// Equipment slot codes matching `lua/dump_patch_data.lua`.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum EquipSlot {
    Unknown = 0,
    Weapon1 = 1,
    Weapon2 = 2,
    Helmet = 3,
    BodyArmour = 4,
    Gloves = 5,
    Boots = 6,
    Amulet = 7,
    Ring1 = 8,
    Ring2 = 9,
    Ring3 = 10,
    Belt = 11,
    Jewel = 12,
}

impl EquipSlot {
    #[inline]
    pub fn from_u8(v: u8) -> Self {
        match v {
            1 => Self::Weapon1,
            2 => Self::Weapon2,
            3 => Self::Helmet,
            4 => Self::BodyArmour,
            5 => Self::Gloves,
            6 => Self::Boots,
            7 => Self::Amulet,
            8 => Self::Ring1,
            9 => Self::Ring2,
            10 => Self::Ring3,
            11 => Self::Belt,
            12 => Self::Jewel,
            _ => Self::Unknown,
        }
    }

    #[inline]
    pub fn pob_slot_name(self) -> &'static str {
        match self {
            Self::Weapon1 => "Weapon 1",
            Self::Weapon2 => "Weapon 2",
            Self::Helmet => "Helmet",
            Self::BodyArmour => "Body Armour",
            Self::Gloves => "Gloves",
            Self::Boots => "Boots",
            Self::Amulet => "Amulet",
            Self::Ring1 => "Ring 1",
            Self::Ring2 => "Ring 2",
            Self::Ring3 => "Ring 3",
            Self::Belt => "Belt",
            Self::Jewel => "Jewel",
            Self::Unknown => "",
        }
    }

    #[inline]
    pub fn is_defence_slot(self) -> bool {
        matches!(
            self,
            Self::Helmet | Self::BodyArmour | Self::Gloves | Self::Boots | Self::Weapon2
        )
    }
}

/// Rare/crafted affix instance referencing `PatchData::affixes[affix_idx]`.
#[derive(Copy, Clone, Debug, Default)]
pub struct AffixInstance {
    pub affix_idx: u32,
    /// `0` = use dumped midpoint values; `1` = scale by `val0 / mid_val0`; `2` = substitute `val0`, `val1`.
    pub has_values: u8,
    pub val0: f64,
    pub val1: f64,
}

/// One equipped item (unique OR crafted rare/magic/normal with affixes + socketed runes).
#[derive(Clone, Debug, Default)]
pub struct BuildItemSpec {
    pub slot: u8,
    pub quality: u8,
    /// `u32::MAX` when not a unique.
    pub unique_idx: u32,
    /// `u32::MAX` when not using a base item.
    pub base_idx: u32,
    pub affixes: Vec<AffixInstance>,
    pub runes: Vec<u32>,
    pub extra_slvl_bonuses: Vec<SkillLevelBonus>,
}

/// Additional `includeInFullDPS` active skill group in a multi-group `FullDPS` build.
#[derive(Clone, Debug)]
pub struct ExtraSkillGroupReq {
    pub gem_idx: u32,
    pub gem_level: u8,
    pub gem_quality: u8,
    pub support_gem_idxs: Vec<u32>,
    /// Explicit minion index into `PatchData::minions` (`u32::MAX` = use gem default; `u32::MAX - 1` = unresolved exotic).
    pub minion_idx: u32,
    /// Explicit active skill/minion count (`0` = auto).
    pub active_count: u32,
    /// True if this group hits an unmodeled exotic mechanic requiring PoB2 oracle fallback.
    pub unsupported_exotic: bool,
}

impl Default for ExtraSkillGroupReq {
    fn default() -> Self {
        Self {
            gem_idx: 0,
            gem_level: 20,
            gem_quality: 20,
            support_gem_idxs: Vec::new(),
            minion_idx: u32::MAX,
            active_count: 0,
            unsupported_exotic: false,
        }
    }
}

/// Complete zero-Lua build assembly request.
#[derive(Clone, Debug)]
pub struct BuildAssemblyRequest {
    pub class_id: u32,
    pub character_level: u32,
    pub allocated_nodes: Vec<u32>,
    pub attribute_choices: Vec<(u32, u8)>,
    pub items: Vec<BuildItemSpec>,
    pub main_gem_idx: u32,
    pub main_gem_level: u8,
    pub main_gem_quality: u8,
    pub support_gem_idxs: Vec<u32>,
    /// Optional explicit minion index (`u32::MAX` = use gem default; `u32::MAX - 1` = unresolved exotic spectre).
    pub main_minion_idx: u32,
    /// Optional explicit active skill / minion count (`0` = auto).
    pub main_active_count: u32,
    /// Additional `includeInFullDPS` skill groups (enables multi-group `FullDPS` when non-empty).
    pub extra_full_dps_groups: Vec<ExtraSkillGroupReq>,
    pub enemy_level: u32,
    pub enemy_is_pinnacle: bool,
    pub resistance_penalty: f64,
    pub include_default_quests: bool,
    pub active_conditions: Vec<u32>,
    pub active_enemy_conditions: Vec<u32>,
    pub active_multipliers: Vec<(u32, f64)>,
}

impl Default for BuildAssemblyRequest {
    fn default() -> Self {
        Self {
            class_id: 9,
            character_level: 95,
            allocated_nodes: Vec::new(),
            attribute_choices: Vec::new(),
            items: Vec::new(),
            main_gem_idx: 0,
            main_gem_level: 20,
            main_gem_quality: 20,
            support_gem_idxs: Vec::new(),
            main_minion_idx: u32::MAX,
            main_active_count: 0,
            extra_full_dps_groups: Vec::new(),
            enemy_level: 82,
            enemy_is_pinnacle: true,
            resistance_penalty: -60.0,
            include_default_quests: true,
            active_conditions: Vec::new(),
            active_enemy_conditions: Vec::new(),
            active_multipliers: Vec::new(),
        }
    }
}

/// Boss encounter parameters matching `gpu_megabatch.py::build_params_from_stats`.
#[derive(Copy, Clone, Debug)]
pub struct GpuBossProfile {
    pub boss_hp: f32,
    pub timeout_s: f32,
    pub dt: f32,
    pub boss_hit_interval: f32,
    pub boss_slam_interval: f32,
    pub hit_phys: f32,
    pub hit_ele: f32,
    pub hit_chaos: f32,
    pub slam_phys: f32,
    pub slam_ele: f32,
    pub slam_chaos: f32,
    pub slam_dodge_p: f32,
}

impl Default for GpuBossProfile {
    fn default() -> Self {
        Self {
            boss_hp: 900_000.0,
            timeout_s: 35.0,
            dt: 0.05,
            boss_hit_interval: 1.15,
            boss_slam_interval: 4.5,
            hit_phys: 1150.0,
            hit_ele: 950.0,
            hit_chaos: 450.0,
            slam_phys: 3200.0,
            slam_ele: 2800.0,
            slam_chaos: 900.0,
            slam_dodge_p: 0.60,
        }
    }
}

/// Reusable scratch buffers for zero-allocation batch build assembly (~2-10 us/build!).
#[derive(Clone, Debug, Default)]
pub struct AssemblyScratch {
    p_mods: Vec<Mod>,
    p_tags: Vec<ModTag>,
    p_vlst: Vec<u32>,
    p_ramp: Vec<(f64, f64)>,

    s_mods: Vec<Mod>,
    s_tags: Vec<ModTag>,
    s_vlst: Vec<u32>,
    s_ramp: Vec<(f64, f64)>,

    e_mods: Vec<Mod>,
    e_tags: Vec<ModTag>,
    e_vlst: Vec<u32>,
    e_ramp: Vec<(f64, f64)>,

    m_mods: Vec<Mod>,
    m_tags: Vec<ModTag>,
    m_vlst: Vec<u32>,
    m_ramp: Vec<(f64, f64)>,

    counts: Vec<u32>,
    cursors: Vec<u32>,
    slvl_bonuses: Vec<SkillLevelBonus>,
    item_tmp_mods: Vec<Mod>,
}

impl AssemblyScratch {
    pub fn with_capacity(num_stats: usize) -> Self {
        Self {
            p_mods: Vec::with_capacity(512),
            p_tags: Vec::with_capacity(128),
            p_vlst: Vec::with_capacity(32),
            p_ramp: Vec::with_capacity(16),
            s_mods: Vec::with_capacity(128),
            s_tags: Vec::with_capacity(64),
            s_vlst: Vec::with_capacity(16),
            s_ramp: Vec::with_capacity(16),
            e_mods: Vec::with_capacity(64),
            e_tags: Vec::with_capacity(32),
            e_vlst: Vec::with_capacity(8),
            e_ramp: Vec::with_capacity(8),
            m_mods: Vec::with_capacity(64),
            m_tags: Vec::with_capacity(32),
            m_vlst: Vec::with_capacity(8),
            m_ramp: Vec::with_capacity(8),
            counts: vec![0u32; num_stats],
            cursors: vec![0u32; num_stats],
            slvl_bonuses: Vec::with_capacity(16),
            item_tmp_mods: Vec::with_capacity(32),
        }
    }

    #[inline]
    fn clear(&mut self) {
        self.p_mods.clear();
        self.p_tags.clear();
        self.p_vlst.clear();
        self.p_ramp.clear();
        self.s_mods.clear();
        self.s_tags.clear();
        self.s_vlst.clear();
        self.s_ramp.clear();
        self.e_mods.clear();
        self.e_tags.clear();
        self.e_vlst.clear();
        self.e_ramp.clear();
        self.m_mods.clear();
        self.m_tags.clear();
        self.m_vlst.clear();
        self.m_ramp.clear();
        self.slvl_bonuses.clear();
        self.item_tmp_mods.clear();
    }
}

#[derive(Copy, Clone, Debug, Default)]
struct ResolvedWeapon {
    present: bool,
    is_bow: bool,
    is_crossbow: bool,
    mod_flags: u64,
    dmg_min: [f64; 5],
    dmg_max: [f64; 5],
    attack_rate: f64,
    crit_chance: f64,
    reload_time: f64,
}

/// Zero-allocation O(N + M) counting-sort `ModDB` rebuild in place!
fn rebuild_moddb_in_place(
    db: &mut ModDB,
    num_stats: usize,
    src_mods: &[Mod],
    src_tags: &[ModTag],
    src_vlst: &[u32],
    src_ramp: &[(f64, f64)],
    counts: &mut Vec<u32>,
    cursors: &mut Vec<u32>,
) {
    let words = (num_stats + 63) / 64;
    if db.buckets.len() < num_stats {
        db.buckets.resize(num_stats, StatBucket::default());
    }
    if db.present_words.len() < words {
        db.present_words.resize(words, 0);
    }
    // Clear only previously set buckets using the bitset (fast sparse reset!)
    for (wi, w) in db.present_words.iter_mut().enumerate() {
        let mut bits = *w;
        if bits == 0 {
            continue;
        }
        *w = 0;
        let base = wi << 6;
        while bits != 0 {
            let tz = bits.trailing_zeros() as usize;
            let sid = base + tz;
            if sid < db.buckets.len() {
                db.buckets[sid] = StatBucket::default();
            }
            bits &= bits - 1;
        }
    }

    if counts.len() < num_stats {
        counts.resize(num_stats, 0);
    }
    if cursors.len() < num_stats {
        cursors.resize(num_stats, 0);
    }

    // Pass 1: count mods per valid stat_id and mark presence bitset
    let mut valid_total = 0usize;
    for m in src_mods {
        let sid = m.stat_id as usize;
        if sid < num_stats {
            counts[sid] += 1;
            db.present_words[sid >> 6] |= 1u64 << (sid & 63);
            valid_total += 1;
        }
    }

    // Pass 2: prefix sums ONLY across active bits in present_words!
    let mut running = 0u32;
    for (wi, &w) in db.present_words.iter().enumerate() {
        let mut bits = w;
        if bits == 0 {
            continue;
        }
        let base = wi << 6;
        while bits != 0 {
            let tz = bits.trailing_zeros() as usize;
            let sid = base + tz;
            let c = counts[sid];
            db.buckets[sid] = StatBucket {
                offset: running,
                len: c,
            };
            cursors[sid] = running;
            running += c;
            counts[sid] = 0;
            bits &= bits - 1;
        }
    }

    // Pass 3: scatter mods into exact contiguous bucket positions
    db.mods.clear();
    if valid_total > 0 {
        db.mods.resize(
            valid_total,
            Mod {
                value: 0.0,
                flags: 0,
                kw_flags: 0,
                tag_off: 0,
                source_id: 0,
                stat_id: STAT_UNSET,
                mod_type: 0,
                tag_len: 0,
            },
        );
        for m in src_mods {
            let sid = m.stat_id as usize;
            if sid < num_stats {
                let dst = cursors[sid] as usize;
                db.mods[dst] = *m;
                cursors[sid] += 1;
            }
        }
    }

    db.tags.clear();
    db.tags.extend_from_slice(src_tags);
    db.var_lists.clear();
    db.var_lists.extend_from_slice(src_vlst);
    db.ramps.clear();
    db.ramps.extend_from_slice(src_ramp);
}

impl PatchData {
    /// Push a slice of `PatchData` mods into target scratch buffers, remapping tag/vlst/ramp
    /// offsets and routing `SlotName` defence mods into `slot_defence_mods`.
    #[inline]
    fn emit_mods(
        &self,
        mods: &[Mod],
        dst_mods: &mut Vec<Mod>,
        dst_tags: &mut Vec<ModTag>,
        dst_vlst: &mut Vec<u32>,
        dst_ramp: &mut Vec<(f64, f64)>,
        slot_defence_mods: Option<&mut Vec<SlotDefenceMod>>,
        value_scale: f64,
    ) {
        let mut slot_mods = slot_defence_mods;
        for m in mods {
            let mut out_m = *m;
            if value_scale != 1.0 && matches!(out_m.kind(), ModType::Base | ModType::Inc | ModType::More) {
                out_m.value *= value_scale;
            }
            if out_m.tag_len == 0 {
                out_m.tag_off = 0;
                dst_mods.push(out_m);
                continue;
            }
            let ts = out_m.tag_off as usize;
            let te = ts.saturating_add(out_m.tag_len as usize);
            if te > self.tags.len() {
                continue;
            }
            let raw_tags = &self.tags[ts..te];

            // Check for SlotName tag (e.g. "80% increased Armour from Equipped Body Armour")
            let mut slot_name_str: Option<&str> = None;
            for rt in raw_tags {
                if rt.kind == RAW_TAG_SLOT_NAME && rt.neg == 0 {
                    slot_name_str = Some(self.str_by_id(rt.var));
                    break;
                }
            }
            if let Some(sname) = slot_name_str {
                if let Some(ref mut sdm) = slot_mods {
                    if !sname.is_empty() {
                        sdm.push(SlotDefenceMod {
                            slot: String::from(sname),
                            stat_id: out_m.stat_id,
                            mod_type: out_m.kind(),
                            value: out_m.value,
                            cond_active: true,
                        });
                    }
                }
                continue;
            }

            let local_tag_off = dst_tags.len() as u32;
            for rt in raw_tags {
                let mt = self.decode_raw_tag(rt, dst_vlst, dst_ramp);
                dst_tags.push(mt);
            }
            out_m.tag_off = local_tag_off;
            dst_mods.push(out_m);
        }
    }

    #[inline]
    fn decode_raw_tag(
        &self,
        rt: &RawModTag,
        dst_vlst: &mut Vec<u32>,
        dst_ramp: &mut Vec<(f64, f64)>,
    ) -> ModTag {
        let mut vlst_start = 0u32;
        let mut ramp_start = 0u32;
        if rt.kind == 14 {
            // ConditionAny
            vlst_start = dst_vlst.len() as u32;
            let s = rt.var as usize;
            let e = s.saturating_add(rt.aux_u16 as usize).min(self.var_lists.len());
            if s < e {
                dst_vlst.extend_from_slice(&self.var_lists[s..e]);
            }
        } else if rt.kind == 13 {
            // DistanceRamp
            ramp_start = dst_ramp.len() as u32;
            let s = rt.var as usize;
            let e = s.saturating_add(rt.aux_u16 as usize).min(self.ramps.len());
            if s < e {
                dst_ramp.extend_from_slice(&self.ramps[s..e]);
            }
        }
        rt.to_mod_tag(vlst_start, ramp_start)
    }

    /// Create a reusable `CalcEnv` pre-seeded with `WellKnownStats` and `ExtraStats`
    /// (zero string scanning during hot-loop batch evaluations!).
    pub fn new_calc_env(&self) -> CalcEnv {
        let ctx = EvalContext {
            flags: 0,
            kw_flags: 0,
            skill_dist: Some(10.0),
            player_conditions: vec![false; self.cond_names.len()],
            enemy_conditions: vec![false; self.cond_names.len()],
            skill_flags: vec![false; self.sflg_names.len()],
            skill_types: vec![false; 256],
            player_multipliers: vec![0.0; self.mult_names.len()],
            enemy_multipliers: vec![0.0; self.mult_names.len()],
            player_stats: vec![0.0; self.stat_names.len()],
            enemy_stats: vec![0.0; self.stat_names.len()],
        };
        let mut env = CalcEnv::new(
            &self.stat_names,
            ModDB::default(),
            ModDB::default(),
            ModDB::default(),
            ctx,
            ActiveSkillConfig::default(),
            RawEnvInputs::default(),
            Vec::new(),
        );
        // Copy pre-resolved tables (avoid redundant work)
        env.stats = self.well_known_stats.clone();
        env.extra = self.extra_stats.clone();
        env
    }

    /// Assemble a complete `BuildAssemblyRequest` directly into a reusable `CalcEnv`
    /// with ZERO Lua calls and minimal/zero heap allocations!
    pub fn assemble_into_env(
        &self,
        req: &BuildAssemblyRequest,
        env: &mut CalcEnv,
        scratch: &mut AssemblyScratch,
    ) -> Result<(), PatchDataError> {
        scratch.clear();
        let num_stats = self.stat_names.len();
        let class = self
            .find_class(req.class_id)
            .ok_or(PatchDataError::InvalidClass(req.class_id))?;
        let main_gem = self
            .gems
            .get(req.main_gem_idx as usize)
            .ok_or(PatchDataError::InvalidGem(req.main_gem_idx))?;

        let char_level = req.character_level.clamp(1, 100);
        let enemy_level = req.enemy_level.clamp(1, 100);
        let c = &self.constants;
        let wk = &self.well_known_stats;
        let ls = &self.local_stats;

        // 1. Class base stats + character level scaling (CalcSetup.lua:990-1065)
        let push_simple = |dst: &mut Vec<Mod>, stat_id: u16, kind: ModType, val: f64| {
            if stat_id != STAT_UNSET {
                dst.push(Mod::new(stat_id, kind, val, 0, 0, 1));
            }
        };
        push_simple(&mut scratch.p_mods, wk.str_stat, ModType::Base, class.base_str);
        push_simple(&mut scratch.p_mods, wk.dex_stat, ModType::Base, class.base_dex);
        push_simple(&mut scratch.p_mods, wk.int_stat, ModType::Base, class.base_int);
        push_simple(
            &mut scratch.p_mods,
            wk.life,
            ModType::Base,
            c.life_base + c.life_per_level * (char_level as f64),
        );
        push_simple(
            &mut scratch.p_mods,
            wk.mana,
            ModType::Base,
            c.mana_base + c.mana_per_level * (char_level as f64),
        );
        push_simple(
            &mut scratch.p_mods,
            wk.accuracy,
            ModType::Base,
            c.accuracy_per_level * ((char_level.saturating_sub(1)) as f64),
        );
        push_simple(&mut scratch.p_mods, wk.spirit, ModType::Base, 0.0);
        push_simple(
            &mut scratch.p_mods,
            wk.fire_resist,
            ModType::Base,
            req.resistance_penalty,
        );
        push_simple(
            &mut scratch.p_mods,
            wk.cold_resist,
            ModType::Base,
            req.resistance_penalty,
        );
        push_simple(
            &mut scratch.p_mods,
            wk.lightning_resist,
            ModType::Base,
            req.resistance_penalty,
        );
        push_simple(
            &mut scratch.p_mods,
            wk.chaos_resist,
            ModType::Base,
            0.0,
        );

        // Base initModDB player/enemy mods + Pinnacle boss mods
        env.raw.slot_defence_mods.clear();
        env.raw.slot_defences.clear();
        env.keystones.clear();

        self.emit_mods(
            self.mod_slice_u32(c.base_player_mod_start, c.base_player_mod_len),
            &mut scratch.p_mods,
            &mut scratch.p_tags,
            &mut scratch.p_vlst,
            &mut scratch.p_ramp,
            Some(&mut env.raw.slot_defence_mods),
            1.0,
        );
        self.emit_mods(
            self.mod_slice_u32(c.base_enemy_mod_start, c.base_enemy_mod_len),
            &mut scratch.e_mods,
            &mut scratch.e_tags,
            &mut scratch.e_vlst,
            &mut scratch.e_ramp,
            None,
            1.0,
        );
        if req.enemy_is_pinnacle {
            self.emit_mods(
                self.mod_slice_u32(c.pinnacle_player_mod_start, c.pinnacle_player_mod_len),
                &mut scratch.p_mods,
                &mut scratch.p_tags,
                &mut scratch.p_vlst,
                &mut scratch.p_ramp,
                None,
                1.0,
            );
            let pin_e_start = scratch.e_mods.len();
            self.emit_mods(
                self.mod_slice_u32(c.pinnacle_enemy_mod_start, c.pinnacle_enemy_mod_len),
                &mut scratch.e_mods,
                &mut scratch.e_tags,
                &mut scratch.e_vlst,
                &mut scratch.e_ramp,
                None,
                1.0,
            );
            // Normalize legacy pre-v3.39 cached `poe2_patch_data.bin` Pinnacle 50/50/50 elemental resists
            // to the 5-boss PoE2 1.0 mean (24/0/12/0) matching lua/engine_bridge.lua LADDER_BOSS_RESISTS.
            let fire_sid = env.stats.fire_resist;
            let cold_sid = env.stats.cold_resist;
            let light_sid = env.stats.lightning_resist;
            let mut f_idx: Option<usize> = None;
            let mut c_idx: Option<usize> = None;
            let mut l_idx: Option<usize> = None;
            for idx in pin_e_start..scratch.e_mods.len() {
                let m = &scratch.e_mods[idx];
                if m.kind() == ModType::Base && (m.value - 50.0).abs() < 1e-6 {
                    if m.stat_id == fire_sid {
                        f_idx = Some(idx);
                    } else if m.stat_id == cold_sid {
                        c_idx = Some(idx);
                    } else if m.stat_id == light_sid {
                        l_idx = Some(idx);
                    }
                }
            }
            if let (Some(fi), Some(ci_r), Some(li)) = (f_idx, c_idx, l_idx) {
                scratch.e_mods[fi].value = 24.0;
                scratch.e_mods[ci_r].value = 0.0;
                scratch.e_mods[li].value = 12.0;
            }
        }

        // 2. Default campaign quest reward passives + allocated passive tree nodes + attribute choices
        let mut notable_count = 0u32;
        if req.include_default_quests {
            let qcnt = (c.default_quest_node_count as usize).min(c.default_quest_node_ids.len());
            for &qid in &c.default_quest_node_ids[..qcnt] {
                if let Some(qnode) = self.find_node(qid) {
                    self.emit_mods(
                        self.mod_slice(qnode.mod_start, qnode.mod_len),
                        &mut scratch.p_mods,
                        &mut scratch.p_tags,
                        &mut scratch.p_vlst,
                        &mut scratch.p_ramp,
                        Some(&mut env.raw.slot_defence_mods),
                        1.0,
                    );
                    scratch
                        .slvl_bonuses
                        .extend_from_slice(self.slvl_slice(qnode.slvl_start, qnode.slvl_len));
                }
            }
        }

        for &nid in &req.allocated_nodes {
            if let Some(node) = self.find_node(nid) {
                if node.is_notable() {
                    notable_count += 1;
                }
                if node.is_keystone() {
                    let kname = self.str_by_id(node.name_str_id);
                    if !kname.is_empty() {
                        env.keystones.push(String::from(kname));
                    }
                }
                if node.mod_len > 0 {
                    self.emit_mods(
                        self.mod_slice(node.mod_start, node.mod_len),
                        &mut scratch.p_mods,
                        &mut scratch.p_tags,
                        &mut scratch.p_vlst,
                        &mut scratch.p_ramp,
                        Some(&mut env.raw.slot_defence_mods),
                        1.0,
                    );
                }
                if node.slvl_len > 0 {
                    scratch
                        .slvl_bonuses
                        .extend_from_slice(self.slvl_slice(node.slvl_start, node.slvl_len));
                }
            }
        }

        // Attribute choice nodes (options 1..6: Str/Dex/Int/Damage/Defences/CostEfficiency)
        for &(nid, choice) in &req.attribute_choices {
            if choice == 0 {
                continue;
            }
            if let Some(node) = self.find_node(nid) {
                if node.attr_opt_len > 0 {
                    let os = node.attr_opt_start as usize;
                    let oe = os
                        .saturating_add(node.attr_opt_len as usize)
                        .min(self.attr_options.len());
                    if let Some(opt) = self.attr_options[os..oe]
                        .iter()
                        .find(|o| o.option_idx == choice as u32)
                    {
                        self.emit_mods(
                            self.mod_slice(opt.mod_start, opt.mod_len),
                            &mut scratch.p_mods,
                            &mut scratch.p_tags,
                            &mut scratch.p_vlst,
                            &mut scratch.p_ramp,
                            Some(&mut env.raw.slot_defence_mods),
                            1.0,
                        );
                    }
                } else {
                    // Fallback for standard attribute node IDs without explicit options
                    match choice {
                        1 => push_simple(&mut scratch.p_mods, wk.str_stat, ModType::Base, 5.0),
                        2 => push_simple(&mut scratch.p_mods, wk.dex_stat, ModType::Base, 5.0),
                        3 => push_simple(&mut scratch.p_mods, wk.int_stat, ModType::Base, 5.0),
                        _ => {}
                    }
                }
            }
        }

        // 3. Equipped items (Uniques + crafted Rares with exact Item.lua local scaling + Runes!)
        let mut weapon1 = ResolvedWeapon::default();
        let mut weapon2 = ResolvedWeapon::default();
        let mut has_shield = false;
        let mut gear_armour = 0.0f64;
        let mut gear_evasion = 0.0f64;
        let mut gear_es = 0.0f64;
        let mut gear_ward = 0.0f64;
        let mut shield_block_chance = 0.0f64;
        let mut req_str = 0.0f64;
        let mut req_dex = 0.0f64;
        let mut req_int = 0.0f64;

        for item in &req.items {
            let slot = EquipSlot::from_u8(item.slot);
            if !item.extra_slvl_bonuses.is_empty() {
                scratch.slvl_bonuses.extend_from_slice(&item.extra_slvl_bonuses);
            }

            // Case A: Unique item (pre-computed weaponData/armourData + global mods from PoB2 Item.lua!)
            if item.unique_idx != u32::MAX {
                let u = match self.uniques.get(item.unique_idx as usize) {
                    Some(u) => u,
                    None => continue,
                };
                req_str = f64_max(req_str, u.req_str as f64);
                req_dex = f64_max(req_dex, u.req_dex as f64);
                req_int = f64_max(req_int, u.req_int as f64);

                let mut w_dmg_min = [
                    u.dmg_min[0] as f64,
                    u.dmg_min[1] as f64,
                    u.dmg_min[2] as f64,
                    u.dmg_min[3] as f64,
                    u.dmg_min[4] as f64,
                ];
                let mut w_dmg_max = [
                    u.dmg_max[0] as f64,
                    u.dmg_max[1] as f64,
                    u.dmg_max[2] as f64,
                    u.dmg_max[3] as f64,
                    u.dmg_max[4] as f64,
                ];
                let mut w_atk_rate = u.attack_rate as f64;
                let w_crit = u.crit_chance as f64;
                let w_reload = u.reload_time as f64;

                let mut a_arm = u.armour as f64;
                let mut a_eva = u.evasion as f64;
                let mut a_es = u.energy_shield as f64;
                let a_ward = u.ward as f64;
                let a_blk = u.block_chance as f64;
                let a_spirit = u.spirit as f64;

                // Apply socketed runes on this unique (local runes scale weapon/armour; global runes emit to player_db)
                if !item.runes.is_empty() {
                    let mut loc_phys_inc = 0.0;
                    let mut loc_as_inc = 0.0;
                    let mut loc_def_inc = 0.0;
                    let mut loc_dmg_min = [0.0f64; 5];
                    let mut loc_dmg_max = [0.0f64; 5];
                    for &ridx in &item.runes {
                        if let Some(rune) = self.runes.get(ridx as usize) {
                            scratch
                                .slvl_bonuses
                                .extend_from_slice(self.slvl_slice(rune.slvl_start, rune.slvl_len));
                            for rm in self.mod_slice(rune.mod_start, rune.mod_len) {
                                let consumed = Self::try_consume_local_mod(
                                    rm,
                                    u.item_kind,
                                    ls,
                                    &mut loc_phys_inc,
                                    &mut loc_as_inc,
                                    &mut [0.0; 5],
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut loc_dmg_min,
                                    &mut loc_dmg_max,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut loc_def_inc,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    &mut 0.0,
                                    u.block_chance > 0.0,
                                    u.spirit > 0.0,
                                );
                                if !consumed {
                                    self.emit_mods(
                                        &[*rm],
                                        &mut scratch.p_mods,
                                        &mut scratch.p_tags,
                                        &mut scratch.p_vlst,
                                        &mut scratch.p_ramp,
                                        Some(&mut env.raw.slot_defence_mods),
                                        1.0,
                                    );
                                }
                            }
                        }
                    }
                    if u.item_kind == ITEM_KIND_WEAPON {
                        if loc_phys_inc != 0.0 {
                            w_dmg_min[0] = pob_round(w_dmg_min[0] * (1.0 + loc_phys_inc * 0.01));
                            w_dmg_max[0] = pob_round(w_dmg_max[0] * (1.0 + loc_phys_inc * 0.01));
                        }
                        for di in 0..5 {
                            w_dmg_min[di] += loc_dmg_min[di];
                            w_dmg_max[di] += loc_dmg_max[di];
                        }
                        if loc_as_inc != 0.0 {
                            w_atk_rate = pob_round2(w_atk_rate * (1.0 + loc_as_inc * 0.01));
                        }
                    } else if u.item_kind == ITEM_KIND_ARMOUR && loc_def_inc != 0.0 {
                        let s = 1.0 + loc_def_inc * 0.01;
                        a_arm = pob_round(a_arm * s);
                        a_eva = pob_round(a_eva * s);
                        a_es = pob_round(a_es * s);
                    }
                }

                if u.item_kind == ITEM_KIND_WEAPON {
                    let rw = ResolvedWeapon {
                        present: true,
                        is_bow: (u.flags & ITEM_FLAG_BOW) != 0,
                        is_crossbow: (u.flags & ITEM_FLAG_CROSSBOW) != 0,
                        mod_flags: u.weapon_mod_flags,
                        dmg_min: w_dmg_min,
                        dmg_max: w_dmg_max,
                        attack_rate: if w_atk_rate > 0.0 { w_atk_rate } else { 1.2 },
                        crit_chance: if w_crit > 0.0 { w_crit } else { 5.0 },
                        reload_time: w_reload,
                    };
                    if slot == EquipSlot::Weapon2 {
                        weapon2 = rw;
                    } else {
                        weapon1 = rw;
                    }
                } else if u.item_kind == ITEM_KIND_ARMOUR || slot.is_defence_slot() {
                    if a_arm > 0.0 || a_eva > 0.0 || a_es > 0.0 || a_ward > 0.0 || a_blk > 0.0 {
                        gear_armour += a_arm;
                        gear_evasion += a_eva;
                        gear_es += a_es;
                        gear_ward += a_ward;
                        if slot == EquipSlot::Weapon2 && ((u.flags & ITEM_FLAG_SHIELD) != 0 || a_blk > 0.0) {
                            has_shield = true;
                            shield_block_chance += a_blk;
                            if a_arm > 0.0 && ls.shield_armour != STAT_UNSET {
                                push_simple(&mut scratch.p_mods, ls.shield_armour, ModType::Base, a_arm);
                            }
                            if a_eva > 0.0 && ls.shield_evasion != STAT_UNSET {
                                push_simple(&mut scratch.p_mods, ls.shield_evasion, ModType::Base, a_eva);
                            }
                            if a_es > 0.0 && ls.shield_es != STAT_UNSET {
                                push_simple(&mut scratch.p_mods, ls.shield_es, ModType::Base, a_es);
                            }
                        }
                        if slot.is_defence_slot() {
                            env.raw.slot_defences.push(SlotDefence {
                                slot: String::from(slot.pob_slot_name()),
                                armour: a_arm,
                                evasion: a_eva,
                                energy_shield: a_es,
                                ward: a_ward,
                                block_chance: a_blk,
                            });
                        }
                    }
                }
                if a_spirit > 0.0 {
                    push_simple(&mut scratch.p_mods, wk.spirit, ModType::Base, a_spirit);
                }

                self.emit_mods(
                    self.mod_slice(u.mod_start, u.mod_len),
                    &mut scratch.p_mods,
                    &mut scratch.p_tags,
                    &mut scratch.p_vlst,
                    &mut scratch.p_ramp,
                    Some(&mut env.raw.slot_defence_mods),
                    1.0,
                );
                scratch
                    .slvl_bonuses
                    .extend_from_slice(self.slvl_slice(u.slvl_start, u.slvl_len));
                continue;
            }

            // Case B: Crafted Rare / Magic / Normal item from `BASE` + `affixes` + `runes`
            if item.base_idx == u32::MAX {
                continue;
            }
            let base = match self.bases.get(item.base_idx as usize) {
                Some(b) => b,
                None => continue,
            };
            req_str = f64_max(req_str, base.req_str as f64);
            req_dex = f64_max(req_dex, base.req_dex as f64);
            req_int = f64_max(req_int, base.req_int as f64);

            let quality = item.quality as f64;
            scratch.item_tmp_mods.clear();

            // Gather implicit mods
            for im in self.mod_slice(base.implicit_mod_start, base.implicit_mod_len) {
                scratch.item_tmp_mods.push(*im);
            }
            scratch
                .slvl_bonuses
                .extend_from_slice(self.slvl_slice(base.slvl_start, base.slvl_len));

            // Gather explicit affixes with exact rolled value scaling!
            for aff in &item.affixes {
                if let Some(a) = self.affixes.get(aff.affix_idx as usize) {
                    let amods = self.mod_slice(a.mod_start, a.mod_len);
                    let slvls = self.slvl_slice(a.slvl_start, a.slvl_len);
                    // Scale skill level bonus if rolled value was provided (e.g., +3 vs midpoint +2)
                    for sb in slvls {
                        let delta = if aff.has_values >= 1 && aff.val0 != 0.0 {
                            pob_round(aff.val0) as i16
                        } else {
                            sb.delta
                        };
                        scratch.slvl_bonuses.push(SkillLevelBonus {
                            tag_mask: sb.tag_mask,
                            delta,
                        });
                    }
                    let mid0 = a.mid_val0 as f64;
                    let mid1 = a.mid_val1 as f64;
                    for (mi, raw_m) in amods.iter().enumerate() {
                        let mut m = *raw_m;
                        if matches!(m.kind(), ModType::Base | ModType::Inc | ModType::More) {
                            if aff.has_values >= 2 && amods.len() == 2 {
                                // Two-value line like "Adds 9 to 181 Lightning Damage"
                                let ref_mid = if mi == 0 { mid0 } else { mid1 };
                                let rolled = if mi == 0 { aff.val0 } else { aff.val1 };
                                if ref_mid.abs() > 1e-6 {
                                    m.value *= rolled / ref_mid;
                                } else {
                                    m.value = rolled;
                                }
                            } else if aff.has_values >= 1 && mid0.abs() > 1e-6 {
                                m.value *= aff.val0 / mid0;
                            }
                        }
                        scratch.item_tmp_mods.push(m);
                    }
                }
            }

            // Gather socketed runes
            for &ridx in &item.runes {
                if let Some(rune) = self.runes.get(ridx as usize) {
                    for rm in self.mod_slice(rune.mod_start, rune.mod_len) {
                        scratch.item_tmp_mods.push(*rm);
                    }
                    scratch
                        .slvl_bonuses
                        .extend_from_slice(self.slvl_slice(rune.slvl_start, rune.slvl_len));
                }
            }

            // Partition local vs global mods using PoB2's exact Item.lua:2892-3040 calcLocal rules!
            let mut loc_phys_inc = 0.0;
            let mut loc_as_inc = 0.0;
            let mut loc_ele_inc = [0.0f64; 5];
            let mut loc_all_ele_inc = 0.0;
            let mut loc_crit_base = 0.0;
            let mut loc_crit_inc = 0.0;
            let mut loc_reload_inc = 0.0;
            let mut loc_dmg_min = [0.0f64; 5];
            let mut loc_dmg_max = [0.0f64; 5];

            let mut loc_arm_base = 0.0;
            let mut loc_eva_base = 0.0;
            let mut loc_es_base = 0.0;
            let mut loc_ward_base = 0.0;
            let mut loc_ae_base = 0.0;
            let mut loc_ees_base = 0.0;
            let mut loc_aes_base = 0.0;
            let mut loc_arm_inc = 0.0;
            let mut loc_eva_inc = 0.0;
            let mut loc_es_inc = 0.0;
            let mut loc_ward_inc = 0.0;
            let mut loc_ae_inc = 0.0;
            let mut loc_ees_inc = 0.0;
            let mut loc_aes_inc = 0.0;
            let mut loc_def_inc = 0.0;
            let mut loc_blk_base = 0.0;
            let mut loc_blk_inc = 0.0;
            let mut loc_spirit_base = 0.0;
            let mut loc_spirit_inc = 0.0;

            let has_base_block = base.block_chance > 0.0;
            let has_base_spirit = base.spirit > 0.0;
            let tmp_len = scratch.item_tmp_mods.len();
            for ti in 0..tmp_len {
                let m = scratch.item_tmp_mods[ti];
                let consumed = Self::try_consume_local_mod(
                    &m,
                    base.item_kind,
                    ls,
                    &mut loc_phys_inc,
                    &mut loc_as_inc,
                    &mut loc_ele_inc,
                    &mut loc_all_ele_inc,
                    &mut loc_crit_base,
                    &mut loc_crit_inc,
                    &mut loc_reload_inc,
                    &mut loc_dmg_min,
                    &mut loc_dmg_max,
                    &mut loc_arm_base,
                    &mut loc_eva_base,
                    &mut loc_es_base,
                    &mut loc_ward_base,
                    &mut loc_ae_base,
                    &mut loc_ees_base,
                    &mut loc_aes_base,
                    &mut loc_arm_inc,
                    &mut loc_eva_inc,
                    &mut loc_es_inc,
                    &mut loc_ward_inc,
                    &mut loc_ae_inc,
                    &mut loc_ees_inc,
                    &mut loc_aes_inc,
                    &mut loc_def_inc,
                    &mut loc_blk_base,
                    &mut loc_blk_inc,
                    &mut loc_spirit_base,
                    &mut loc_spirit_inc,
                    has_base_block,
                    has_base_spirit,
                );
                if !consumed {
                    self.emit_mods(
                        &[m],
                        &mut scratch.p_mods,
                        &mut scratch.p_tags,
                        &mut scratch.p_vlst,
                        &mut scratch.p_ramp,
                        Some(&mut env.raw.slot_defence_mods),
                        1.0,
                    );
                }
            }

            if has_base_spirit {
                let sp = pob_round((base.spirit as f64 + loc_spirit_base) * (1.0 + loc_spirit_inc * 0.01));
                if sp > 0.0 {
                    push_simple(&mut scratch.p_mods, wk.spirit, ModType::Base, sp);
                }
            }

            if base.item_kind == ITEM_KIND_WEAPON {
                let mut w_min = [0.0f64; 5];
                let mut w_max = [0.0f64; 5];
                for di in 0..5 {
                    let mut mn = base.dmg_min[di] as f64 + loc_dmg_min[di];
                    let mut mx = base.dmg_max[di] as f64 + loc_dmg_max[di];
                    if di == 0 {
                        let scale = (1.0 + loc_phys_inc * 0.01) * (1.0 + quality * 0.01);
                        mn = pob_round(mn * scale);
                        mx = pob_round(mx * scale);
                    } else if di != 4 {
                        let scale = 1.0 + (loc_ele_inc[di] + loc_all_ele_inc) * 0.01;
                        mn = pob_round(mn * scale);
                        mx = pob_round(mx * scale);
                    }
                    w_min[di] = mn;
                    w_max[di] = mx;
                }
                let atk_rate = pob_round2((base.attack_rate as f64) * (1.0 + loc_as_inc * 0.01));
                let crit_c = pob_round2(
                    ((base.crit_chance as f64) + loc_crit_base) * (1.0 + loc_crit_inc * 0.01),
                );
                let reload_t = if base.reload_time > 0.0 {
                    pob_round2((base.reload_time as f64) / f64_max(0.01, 1.0 + (loc_reload_inc + loc_as_inc) * 0.01))
                } else {
                    0.0
                };
                let rw = ResolvedWeapon {
                    present: true,
                    is_bow: (base.flags & ITEM_FLAG_BOW) != 0,
                    is_crossbow: (base.flags & ITEM_FLAG_CROSSBOW) != 0,
                    mod_flags: base.weapon_mod_flags,
                    dmg_min: w_min,
                    dmg_max: w_max,
                    attack_rate: if atk_rate > 0.0 { atk_rate } else { 1.2 },
                    crit_chance: if crit_c > 0.0 { crit_c } else { 5.0 },
                    reload_time: reload_t,
                };
                if slot == EquipSlot::Weapon2 {
                    weapon2 = rw;
                } else {
                    weapon1 = rw;
                }
            } else if base.item_kind == ITEM_KIND_ARMOUR || slot.is_defence_slot() {
                let q_mult = 1.0 + quality * 0.01;
                let a_arm = pob_round(
                    (base.armour as f64 + loc_arm_base + loc_ae_base + loc_aes_base)
                        * (1.0 + (loc_arm_inc + loc_ae_inc + loc_aes_inc + loc_def_inc) * 0.01)
                        * q_mult,
                );
                let a_eva = pob_round(
                    (base.evasion as f64 + loc_eva_base + loc_ae_base + loc_ees_base)
                        * (1.0 + (loc_eva_inc + loc_ae_inc + loc_ees_inc + loc_def_inc) * 0.01)
                        * q_mult,
                );
                let a_es = pob_round(
                    (base.energy_shield as f64 + loc_es_base + loc_ees_base + loc_aes_base)
                        * (1.0 + (loc_es_inc + loc_ees_inc + loc_aes_inc + loc_def_inc) * 0.01)
                        * q_mult,
                );
                let a_ward = pob_round(
                    (base.ward as f64 + loc_ward_base) * (1.0 + (loc_ward_inc + loc_def_inc) * 0.01) * q_mult,
                );
                let a_blk = if has_base_block {
                    f64_floor((base.block_chance as f64 + loc_blk_base) * (1.0 + loc_blk_inc * 0.01))
                } else {
                    0.0
                };
                gear_armour += a_arm;
                gear_evasion += a_eva;
                gear_es += a_es;
                gear_ward += a_ward;
                if slot == EquipSlot::Weapon2 && ((base.flags & ITEM_FLAG_SHIELD) != 0 || a_blk > 0.0) {
                    has_shield = true;
                    shield_block_chance += a_blk;
                    if a_arm > 0.0 && ls.shield_armour != STAT_UNSET {
                        push_simple(&mut scratch.p_mods, ls.shield_armour, ModType::Base, a_arm);
                    }
                    if a_eva > 0.0 && ls.shield_evasion != STAT_UNSET {
                        push_simple(&mut scratch.p_mods, ls.shield_evasion, ModType::Base, a_eva);
                    }
                    if a_es > 0.0 && ls.shield_es != STAT_UNSET {
                        push_simple(&mut scratch.p_mods, ls.shield_es, ModType::Base, a_es);
                    }
                }
                if slot.is_defence_slot() {
                    env.raw.slot_defences.push(SlotDefence {
                        slot: String::from(slot.pob_slot_name()),
                        armour: a_arm,
                        evasion: a_eva,
                        energy_shield: a_es,
                        ward: a_ward,
                        block_chance: a_blk,
                    });
                }
            }
        }

        // 4 & 5. Resolve Main Active Skill (+ MinionConfig & innate minion_db!) via shared helper
        let (mut main_skill_cfg, applied_supports, main_stage_mult_id) = self.assemble_skill_group_into(
            req.main_gem_idx,
            req.main_gem_level,
            req.main_gem_quality,
            &req.support_gem_idxs,
            req.main_minion_idx,
            req.main_active_count,
            class,
            &weapon1,
            &weapon2,
            &scratch.slvl_bonuses,
            &mut scratch.s_mods,
            &mut scratch.s_tags,
            &mut scratch.s_vlst,
            &mut scratch.s_ramp,
            &mut scratch.m_mods,
            &mut scratch.m_tags,
            &mut scratch.m_vlst,
            &mut scratch.m_ramp,
        )?;
        let is_attack = main_skill_cfg.flags.attack;
        let is_dual_wielding = main_skill_cfg.flags.dual_wielding;
        let mod_flags = main_skill_cfg.mod_flags;
        let kw_flags = main_skill_cfg.kw_flags;
        if !req.extra_full_dps_groups.is_empty() {
            main_skill_cfg.flags.use_full_dps = true;
            main_skill_cfg.full_dps_groups = 1 + req.extra_full_dps_groups.len() as u32;
        }
        env.skill = main_skill_cfg;

        // 5B. Assemble any additional `includeInFullDPS` groups for multi-group `FullDPS`
        env.extra_full_dps_groups.clear();
        let mut extra_stage_mults: Vec<(usize, u32, f64)> = Vec::new();
        if !req.extra_full_dps_groups.is_empty() {
            let mut g_s_mods = Vec::new();
            let mut g_s_tags = Vec::new();
            let mut g_s_vlst = Vec::new();
            let mut g_s_ramp = Vec::new();
            let mut g_m_mods = Vec::new();
            let mut g_m_tags = Vec::new();
            let mut g_m_vlst = Vec::new();
            let mut g_m_ramp = Vec::new();
            for grp_req in &req.extra_full_dps_groups {
                if grp_req.unsupported_exotic {
                    env.extra_full_dps_groups.push(ExtraFullDpsGroup {
                        unsupported_exotic: true,
                        ..ExtraFullDpsGroup::default()
                    });
                    continue;
                }
                g_s_mods.clear();
                g_s_tags.clear();
                g_s_vlst.clear();
                g_s_ramp.clear();
                g_m_mods.clear();
                g_m_tags.clear();
                g_m_vlst.clear();
                g_m_ramp.clear();
                let (grp_skill, _, grp_stage_mult_id) = self.assemble_skill_group_into(
                    grp_req.gem_idx,
                    grp_req.gem_level,
                    grp_req.gem_quality,
                    &grp_req.support_gem_idxs,
                    grp_req.minion_idx,
                    grp_req.active_count,
                    class,
                    &weapon1,
                    &weapon2,
                    &scratch.slvl_bonuses,
                    &mut g_s_mods,
                    &mut g_s_tags,
                    &mut g_s_vlst,
                    &mut g_s_ramp,
                    &mut g_m_mods,
                    &mut g_m_tags,
                    &mut g_m_vlst,
                    &mut g_m_ramp,
                )?;
                if let Some(mid) = grp_stage_mult_id {
                    if grp_skill.max_stages > 0.0 {
                        extra_stage_mults.push((env.extra_full_dps_groups.len(), mid, grp_skill.max_stages));
                    }
                }
                let mut grp_skill_db = ModDB::default();
                rebuild_moddb_in_place(
                    &mut grp_skill_db,
                    num_stats,
                    &g_s_mods,
                    &g_s_tags,
                    &g_s_vlst,
                    &g_s_ramp,
                    &mut scratch.counts,
                    &mut scratch.cursors,
                );
                let mut grp_minion_db = ModDB::default();
                if !g_m_mods.is_empty() {
                    rebuild_moddb_in_place(
                        &mut grp_minion_db,
                        num_stats,
                        &g_m_mods,
                        &g_m_tags,
                        &g_m_vlst,
                        &g_m_ramp,
                        &mut scratch.counts,
                        &mut scratch.cursors,
                    );
                }
                let mut grp_st_vec = Vec::new();
                if let Some(gg) = self.gems.get(grp_req.gem_idx as usize) {
                    let sts = gg.skill_type_start as usize;
                    let ste = sts
                        .saturating_add(gg.skill_type_len as usize)
                        .min(self.skill_types.len());
                    for &st in &self.skill_types[sts..ste] {
                        let idx = st as usize;
                        if idx >= grp_st_vec.len() {
                            grp_st_vec.resize(idx + 1, false);
                        }
                        grp_st_vec[idx] = true;
                    }
                }
                env.extra_full_dps_groups.push(ExtraFullDpsGroup {
                    skill: grp_skill,
                    skill_db: grp_skill_db,
                    minion_db: grp_minion_db,
                    active_count: grp_req.active_count.max(1),
                    skill_types: grp_st_vec,
                    unsupported_exotic: false,
                });
            }
        }

        // 6. Populate RawEnvInputs (Pinnacle / standard enemy damage, accuracy, evasion, armour, pen)
        let elvl_idx = (enemy_level as usize).saturating_sub(1).min(99);
        let monster_dmg = c.monster_damage_table[elvl_idx];
        let monster_acc = c.monster_accuracy_table[elvl_idx];
        let monster_eva = c.monster_evasion_table[elvl_idx];
        let monster_arm = c.monster_armour_table[elvl_idx];
        let (e_dmg, e_pen, e_eva, e_arm) = if req.enemy_is_pinnacle {
            let d = pob_round(monster_dmg * 1.5 * c.pinnacle_dps_mult);
            let cd = pob_round(d / 2.5);
            let ev = pob_round(monster_eva * (c.pinnacle_evasion_mean_pct * 0.01));
            let ar = pob_round(monster_arm * (c.pinnacle_armour_mean_pct * 0.01));
            (
                [d, d, d, d, cd],
                [0.0, c.pinnacle_pen, c.pinnacle_pen, c.pinnacle_pen, 0.0],
                ev,
                ar,
            )
        } else {
            let d = pob_round(monster_dmg * 1.5 * c.std_boss_dps_mult);
            ([d, d, d, d, pob_round(d / 2.5)], [0.0; 5], monster_eva, monster_arm)
        };

        env.raw.gear_armour = gear_armour;
        env.raw.gear_evasion = gear_evasion;
        env.raw.gear_es = gear_es;
        env.raw.gear_ward = gear_ward;
        env.raw.shield_block_chance = shield_block_chance;
        env.raw.req_str = req_str;
        env.raw.req_dex = req_dex;
        env.raw.req_int = req_int;
        env.raw.spirit_reserved = 0.0;
        env.raw.life_reserved = 0.0;
        env.raw.mana_reserved = 0.0;
        env.raw.enemy_level = enemy_level as f64;
        env.raw.enemy_accuracy = monster_acc;
        env.raw.enemy_evasion = e_eva;
        env.raw.enemy_armour = e_arm;
        env.raw.enemy_block_chance = 0.0;
        env.raw.enemy_damage = e_dmg;
        env.raw.enemy_damage_mult = [1.0; 5];
        env.raw.enemy_pen = e_pen;
        env.raw.enemy_overwhelm = [0.0; 5];
        env.raw.after_reduction_taken_multi = [1.0; 5];
        env.raw.taken_flat = [0.0; 5];
        env.raw.es_bypass = [0.0; 5];
        env.raw.armour_defense_override = 0.0;
        env.raw.phys_damage_reduction_max = c.phys_dr_cap;
        env.raw.damage_category = DamageCategory::Average;
        env.raw.damage_category_average = true;
        env.raw.skip_player_source_ids.clear();
        env.raw.damage_shift_override = None;
        env.raw.enemy_resist_override = None;

        // 7. Reset and populate EvalContext & enemy_ctx cleanly (zero allocations!)
        let set_cond = |v: &mut Vec<bool>, id: Option<u32>, val: bool| {
            if let Some(i) = id {
                if (i as usize) < v.len() {
                    v[i as usize] = val;
                }
            }
        };
        let set_mult = |v: &mut Vec<f64>, id: Option<u32>, val: f64| {
            if let Some(i) = id {
                if (i as usize) < v.len() {
                    v[i as usize] = val;
                }
            }
        };

        env.ctx.flags = mod_flags;
        env.ctx.kw_flags = kw_flags;
        env.ctx.skill_dist = Some(10.0);
        env.ctx.player_conditions.fill(false);
        env.ctx.enemy_conditions.fill(false);
        env.ctx.player_multipliers.fill(0.0);
        env.ctx.enemy_multipliers.fill(0.0);
        env.ctx.skill_types.fill(false);
        env.ctx.player_stats.fill(0.0);
        env.ctx.enemy_stats.fill(0.0);

        let ci = &self.ctx_ids;
        env.cond_been_hit_recently = ci.cond_been_hit_recently;
        env.cond_deflected_recently = ci.cond_deflected_recently;
        set_cond(&mut env.ctx.player_conditions, ci.cond_buffed, true);
        set_cond(&mut env.ctx.player_conditions, ci.cond_combat, true);
        set_cond(&mut env.ctx.player_conditions, ci.cond_effective, true);
        set_cond(&mut env.ctx.player_conditions, ci.cond_weapon_set1, true);
        set_cond(&mut env.ctx.player_conditions, ci.cond_mh_attack, is_attack);
        set_cond(&mut env.ctx.player_conditions, ci.cond_using_shield, has_shield);
        set_cond(&mut env.ctx.player_conditions, ci.cond_dual_wielding, is_dual_wielding);
        for &cid in &req.active_conditions {
            if (cid as usize) < env.ctx.player_conditions.len() {
                env.ctx.player_conditions[cid as usize] = true;
            }
        }
        // Propagate `Condition:BeforeDetonation` from skill baseMods (`long_fuse_detonation_only` parity).
        if ci.stat_cond_before_detonation != STAT_UNSET
            && env.skill_db.query(&env.ctx).flag(ci.stat_cond_before_detonation)
        {
            set_cond(&mut env.ctx.player_conditions, ci.cond_before_detonation, true);
        }

        set_cond(&mut env.ctx.enemy_conditions, ci.cond_buffed, true);
        set_cond(&mut env.ctx.enemy_conditions, ci.cond_combat, true);
        set_cond(&mut env.ctx.enemy_conditions, ci.cond_effective, true);
        if req.enemy_is_pinnacle {
            set_cond(&mut env.ctx.enemy_conditions, ci.cond_unique, true);
            set_cond(&mut env.ctx.enemy_conditions, ci.cond_rare_or_unique, true);
            set_cond(&mut env.ctx.enemy_conditions, ci.cond_pinnacle_boss, true);
        }
        for &cid in &req.active_enemy_conditions {
            if (cid as usize) < env.ctx.enemy_conditions.len() {
                env.ctx.enemy_conditions[cid as usize] = true;
            }
        }

        set_mult(&mut env.ctx.player_multipliers, ci.mult_level, char_level as f64);
        set_mult(
            &mut env.ctx.player_multipliers,
            ci.mult_allocated_notable,
            notable_count as f64,
        );
        set_mult(
            &mut env.ctx.player_multipliers,
            ci.mult_enemy_power,
            if req.enemy_is_pinnacle { 20.0 } else { 10.0 },
        );
        set_mult(
            &mut env.ctx.player_multipliers,
            ci.mult_support_count,
            applied_supports as f64,
        );
        set_mult(&mut env.ctx.player_multipliers, ci.mult_curr_life_pct, 100.0);
        set_mult(&mut env.ctx.player_multipliers, ci.mult_curr_mana_pct, 100.0);
        set_mult(&mut env.ctx.player_multipliers, ci.mult_curr_es_pct, 100.0);
        // Match PoB2 Preview `CalcActiveSkill.lua:1044`: unset `skillStageCount` defaults to 1 stage
        // for both main and secondary FullDPS groups; explicit `active_multipliers` overrides clamp to [1, max_stages].
        if let Some(mid) = main_stage_mult_id {
            if env.skill.max_stages > 0.0 {
                set_mult(&mut env.ctx.player_multipliers, Some(mid), 1.0);
            }
        }
        for &(_, mid, g_max) in &extra_stage_mults {
            if g_max > 0.0 {
                set_mult(&mut env.ctx.player_multipliers, Some(mid), 1.0);
            }
        }
        for &(mid, val) in &req.active_multipliers {
            if (mid as usize) < env.ctx.player_multipliers.len() {
                let mut stored = val;
                if main_stage_mult_id == Some(mid) && val > 0.0 {
                    let clamped = if env.skill.max_stages > 0.0 {
                        f64_min(f64_max(val, 1.0), env.skill.max_stages)
                    } else {
                        val
                    };
                    stored = clamped;
                    if env.skill.flags.channel_release {
                        env.skill.channel_time_multiplier = clamped;
                        env.skill.hit_time_multiplier = clamped;
                    }
                }
                for &(g_idx, g_mid, g_max) in &extra_stage_mults {
                    if g_mid == mid && val > 0.0 {
                        let clamped = if g_max > 0.0 {
                            f64_min(f64_max(val, 1.0), g_max)
                        } else {
                            val
                        };
                        stored = clamped;
                        if let Some(eg) = env.extra_full_dps_groups.get_mut(g_idx) {
                            if eg.skill.flags.channel_release {
                                eg.skill.channel_time_multiplier = clamped;
                                eg.skill.hit_time_multiplier = clamped;
                            }
                        }
                    }
                }
                env.ctx.player_multipliers[mid as usize] = stored;
            }
        }

        // Populate SkillTypes bit-vec for active skill
        let sts = main_gem.skill_type_start as usize;
        let ste = sts
            .saturating_add(main_gem.skill_type_len as usize)
            .min(self.skill_types.len());
        for &st in &self.skill_types[sts..ste] {
            let idx = st as usize;
            if idx >= env.ctx.skill_types.len() {
                env.ctx.skill_types.resize(idx + 1, false);
            }
            env.ctx.skill_types[idx] = true;
        }

        // Sync swapped enemy_ctx in-place
        env.enemy_ctx.skill_dist = env.ctx.skill_dist;
        env.enemy_ctx.player_conditions.copy_from_slice(&env.ctx.enemy_conditions);
        env.enemy_ctx.enemy_conditions.copy_from_slice(&env.ctx.player_conditions);
        env.enemy_ctx.player_multipliers.copy_from_slice(&env.ctx.enemy_multipliers);
        env.enemy_ctx.enemy_multipliers.copy_from_slice(&env.ctx.player_multipliers);
        if env.enemy_ctx.skill_types.len() < env.ctx.skill_types.len() {
            env.enemy_ctx.skill_types.resize(env.ctx.skill_types.len(), false);
        }
        env.enemy_ctx.skill_types[..env.ctx.skill_types.len()].copy_from_slice(&env.ctx.skill_types);

        // 8. Rebuild flat bucketed ModDBs in-place via O(N) counting sort!
        rebuild_moddb_in_place(
            &mut env.player_db,
            num_stats,
            &scratch.p_mods,
            &scratch.p_tags,
            &scratch.p_vlst,
            &scratch.p_ramp,
            &mut scratch.counts,
            &mut scratch.cursors,
        );
        rebuild_moddb_in_place(
            &mut env.skill_db,
            num_stats,
            &scratch.s_mods,
            &scratch.s_tags,
            &scratch.s_vlst,
            &scratch.s_ramp,
            &mut scratch.counts,
            &mut scratch.cursors,
        );
        rebuild_moddb_in_place(
            &mut env.enemy_db,
            num_stats,
            &scratch.e_mods,
            &scratch.e_tags,
            &scratch.e_vlst,
            &scratch.e_ramp,
            &mut scratch.counts,
            &mut scratch.cursors,
        );
        rebuild_moddb_in_place(
            &mut env.minion_db,
            num_stats,
            &scratch.m_mods,
            &scratch.m_tags,
            &scratch.m_vlst,
            &scratch.m_ramp,
            &mut scratch.counts,
            &mut scratch.cursors,
        );

        Ok(())
    }

    /// Assemble one active skill group (player skill or minion skill) into `ActiveSkillConfig`
    /// plus `skill_db` / `minion_db` scratch buffers.
    #[allow(clippy::too_many_arguments)]
    fn assemble_skill_group_into(
        &self,
        gem_idx: u32,
        gem_level: u8,
        gem_quality: u8,
        support_gem_idxs: &[u32],
        explicit_minion_idx: u32,
        explicit_active_count: u32,
        class: &PatchClass,
        weapon1: &ResolvedWeapon,
        weapon2: &ResolvedWeapon,
        item_slvl_bonuses: &[SkillLevelBonus],
        s_mods: &mut Vec<Mod>,
        s_tags: &mut Vec<ModTag>,
        s_vlst: &mut Vec<u32>,
        s_ramp: &mut Vec<(f64, f64)>,
        m_mods: &mut Vec<Mod>,
        m_tags: &mut Vec<ModTag>,
        m_vlst: &mut Vec<u32>,
        m_ramp: &mut Vec<(f64, f64)>,
    ) -> Result<(ActiveSkillConfig, u32, Option<u32>), PatchDataError> {
        let gem = self
            .gems
            .get(gem_idx as usize)
            .ok_or(PatchDataError::InvalidGem(gem_idx))?;
        let gmni = self.gem_minion_info.get(gem_idx as usize).copied();

        // 1. Apply `+X to Level of ... Skills` from items/tree AND linked supports (e.g., Minion Mastery!)
        let mut level_delta = 0i32;
        for sb in item_slvl_bonuses {
            if sb.tag_mask != 0 && (gem.tag_bits & sb.tag_mask) == sb.tag_mask {
                level_delta += sb.delta as i32;
            }
        }
        for &sup_idx in support_gem_idxs {
            if let Some(sg) = self.gem_minion_info.get(sup_idx as usize) {
                for sb in self.slvl_slice(sg.slvl_start, sg.slvl_len) {
                    if sb.tag_mask == 0 || (gem.tag_bits & sb.tag_mask) == sb.tag_mask {
                        level_delta += sb.delta as i32;
                    }
                }
            }
        }

        let max_lvl = gem.level_count.max(1) as i32;
        let base_lvl = if gem_level == 0 { 20 } else { gem_level as i32 };
        let eff_level = (base_lvl + level_delta).clamp(1, max_lvl) as usize;
        let glvl_idx = (gem.level_start as usize) + eff_level.saturating_sub(1);
        let glvl = self
            .gem_levels
            .get(glvl_idx)
            .ok_or(PatchDataError::InvalidIndex("gem_level", glvl_idx as u32))?;

        // Emit active skill level mods + quality mods into `s_mods`
        self.emit_mods(
            self.mod_slice(glvl.mod_start, glvl.mod_len),
            s_mods,
            s_tags,
            s_vlst,
            s_ramp,
            None,
            1.0,
        );
        if gem_quality > 0 && gem.qual20_mod_len > 0 {
            let q_scale = (gem_quality as f64) / 20.0;
            self.emit_mods(
                self.mod_slice(gem.qual20_mod_start, gem.qual20_mod_len),
                s_mods,
                s_tags,
                s_vlst,
                s_ramp,
                None,
                q_scale,
            );
        }

        // Emit linked support gem mods into `s_mods`
        let mut applied_supports = 0u32;
        let dmg_stat_id = self.well_known_stats.damage;
        for &sup_idx in support_gem_idxs {
            if let Some(sup) = self.gems.get(sup_idx as usize) {
                if sup.level_count > 0 {
                    if let Some(sgl) = self.gem_levels.get(sup.level_start as usize) {
                        let start_idx = s_mods.len();
                        self.emit_mods(
                            self.mod_slice(sgl.mod_start, sgl.mod_len),
                            s_mods,
                            s_tags,
                            s_vlst,
                            s_ramp,
                            None,
                            1.0,
                        );
                        // Parity guard with `engine_bridge.lua`: Controlled Destruction's MORE hit damage
                        // applies ONLY to Spells, never to Attack skills of Spectres/Companions.
                        if self.str_by_id(sup.granted_id_str_id) == "SupportControlledDestructionPlayer" {
                            for m in &mut s_mods[start_idx..] {
                                if m.stat_id == dmg_stat_id
                                    && m.kind() == ModType::More
                                    && (m.flags & ModFlag::Hit) != 0
                                    && (m.flags & ModFlag::Spell) == 0
                                {
                                    m.flags |= ModFlag::Spell;
                                }
                            }
                        }
                        applied_supports += 1;
                    }
                }
            }
        }

        // Resolve stage metadata (`Multiplier:*MaxStages` -> `max_stages`, `channel_time_multiplier`,
        // `hit_time_multiplier`, and stage multiplier ID) for staged channel-release skills such as Flameblast.
        let mut max_stages = 0.0f64;
        let mut stage_mult_id: Option<u32> = None;
        if !self.stage_max_stats.is_empty() {
            for &(st_id, mult_opt) in &self.stage_max_stats {
                let mut sum = 0.0f64;
                for m in s_mods.iter() {
                    if m.stat_id == st_id && m.kind() == ModType::Base {
                        sum += m.value;
                    }
                }
                if sum > max_stages {
                    max_stages = sum;
                    stage_mult_id = mult_opt;
                }
            }
        }
        let is_channel_release = (glvl.extra_flags & GLVL_FLAG_CHANNEL_RELEASE) != 0
            || (((gem.flags & GEM_FLAG_CHANNEL) != 0) && (glvl.min_channel_time > 0.0 || max_stages > 0.0));
        let stage_time_mult = if is_channel_release && max_stages > 0.0 {
            1.0
        } else {
            0.0
        };

        let is_attack = (gem.flags & GEM_FLAG_ATTACK) != 0;
        let is_spell = (gem.flags & GEM_FLAG_SPELL) != 0;
        let is_melee = (gem.flags & GEM_FLAG_MELEE) != 0;
        let is_proj = (gem.flags & GEM_FLAG_PROJECTILE) != 0;
        let is_area = (gem.flags & GEM_FLAG_AREA) != 0;
        let is_dot = (gem.flags & GEM_FLAG_DOT) != 0;
        let is_hit = (gem.flags & GEM_FLAG_HIT) != 0;
        let is_minion = (gem.flags & GEM_FLAG_MINION) != 0;
        let is_totem = (gem.flags & GEM_FLAG_TOTEM) != 0;
        let is_trap = (gem.flags & GEM_FLAG_TRAP) != 0;
        let is_warcry = (gem.flags & GEM_FLAG_WARCRY) != 0;
        let is_channel = (gem.flags & GEM_FLAG_CHANNEL) != 0;
        let is_triggered = (gem.flags & GEM_FLAG_TRIGGERED) != 0;
        let is_crossbow = (gem.flags & GEM_FLAG_CROSSBOW) != 0 || weapon1.is_crossbow;
        let is_shield_attack = (gem.flags & GEM_FLAG_SHIELD_ATTACK) != 0;
        let is_dual_wielding = weapon1.present && weapon2.present;

        let mut mod_flags = gem.mod_flags;
        let mut kw_flags = gem.kw_flags;
        if is_attack {
            if weapon1.present {
                mod_flags |= weapon1.mod_flags;
                if weapon1.is_bow {
                    kw_flags |= KeywordFlag::Bow;
                }
            } else {
                mod_flags |= ModFlag::Unarmed;
            }
            if is_melee && is_hit {
                mod_flags |= ModFlag::MeleeHit;
            }
        }

        // Resolve MinionConfig + innate minion_db when `is_minion`
        let minion_cfg: Option<MinionConfig> = if is_minion {
            // Sentinel `u32::MAX - 1` explicitly marks an unmodeled exotic spectre (keeps ORACLE_MINION_OFFENCE!)
            let resolved_m_idx = if explicit_minion_idx == u32::MAX - 1 {
                None
            } else if explicit_minion_idx != u32::MAX {
                Some(explicit_minion_idx)
            } else {
                gmni.and_then(|g| {
                    if g.default_minion_idx != u32::MAX {
                        Some(g.default_minion_idx)
                    } else {
                        None
                    }
                })
            };
            resolved_m_idx.and_then(|midx| {
                let md = self.minions.get(midx as usize)?;
                let mt = &self.minion_tables;
                let lvl_clamped = eff_level.clamp(1, 40);
                let m_level = (mt.minion_level_table[lvl_clamped - 1] as usize).clamp(1, 100);
                let base_life = f64_floor(mt.monster_ally_life_table[m_level - 1] * (md.life_mult as f64));

                // Emit innate minionData mods into `m_mods`
                self.emit_mods(
                    self.mod_slice(md.innate_mod_start, md.innate_mod_len),
                    m_mods,
                    m_tags,
                    m_vlst,
                    m_ramp,
                    None,
                    1.0,
                );

                // Resolve per-level minion skill row (MLVL) if present
                let mlvl_row = if md.mlvl_count > 0 {
                    let row_off = eff_level.saturating_sub(1).min(md.mlvl_count as usize - 1);
                    self.minion_levels.get((md.mlvl_start as usize) + row_off)
                } else {
                    None
                };
                if let Some(mr) = mlvl_row {
                    self.emit_mods(
                        self.mod_slice(mr.mod_start, mr.mod_len),
                        m_mods,
                        m_tags,
                        m_vlst,
                        m_ramp,
                        None,
                        1.0,
                    );
                }

                let is_spectre_or_beast = md.uses_monster_dmg_table()
                    || gmni.is_some_and(|g| (g.extra_gem_flags & GMNI_FLAG_SPECTRE_OR_BEAST) != 0);

                let (m_base_min, m_base_max, hidden_fixup, m_base_mult, m_base_crit, m_base_time) =
                    if md.is_spell() {
                        if let Some(mr) = mlvl_row {
                            (
                                [
                                    mr.base_min[0] as f64,
                                    mr.base_min[1] as f64,
                                    mr.base_min[2] as f64,
                                    mr.base_min[3] as f64,
                                    mr.base_min[4] as f64,
                                ],
                                [
                                    mr.base_max[0] as f64,
                                    mr.base_max[1] as f64,
                                    mr.base_max[2] as f64,
                                    mr.base_max[3] as f64,
                                    mr.base_max[4] as f64,
                                ],
                                0.0,
                                if mr.base_multiplier > 0.0 { mr.base_multiplier as f64 } else { 1.0 },
                                if mr.crit_chance > 0.0 { mr.crit_chance as f64 } else { md.crit_chance as f64 },
                                if md.cast_time > 0.0 { md.cast_time as f64 } else { 1.0 },
                            )
                        } else {
                            return None;
                        }
                    } else {
                        let dmg_tbl = if is_spectre_or_beast {
                            &self.constants.monster_damage_table
                        } else {
                            &mt.monster_ally_damage_table
                        };
                        let atk_t = if md.attack_time > 0.0 { md.attack_time as f64 } else { 1.5 };
                        let mut dmg = f64_floor(dmg_tbl[m_level - 1]) * (md.damage_mult as f64);
                        if !md.base_dmg_ignores_as() {
                            dmg *= atk_t;
                        }
                        let spread = f64_clamp(md.damage_spread as f64, 0.0, 0.99);
                        let pmin = f64_floor(dmg * (1.0 - spread));
                        let pmax = f64_floor(dmg * (1.0 + spread));
                        let fixup = if is_spectre_or_beast && self.constants.monster_damage_table[m_level - 1] > 0.0 {
                            pob_round2(
                                mt.monster_ally_damage_table[m_level - 1]
                                    / self.constants.monster_damage_table[m_level - 1]
                                    * mt.spectre_beast_damage_fixup,
                            ) - 1.0
                        } else {
                            0.0
                        };
                        let bm = mlvl_row
                            .map(|mr| if mr.base_multiplier > 0.0 { mr.base_multiplier as f64 } else { 1.0 })
                            .unwrap_or_else(|| if md.base_multiplier > 0.0 { md.base_multiplier as f64 } else { 1.0 });
                        let cc = mlvl_row
                            .map(|mr| if mr.crit_chance > 0.0 { mr.crit_chance as f64 } else { md.crit_chance as f64 })
                            .unwrap_or(md.crit_chance as f64);
                        (
                            [pmin, 0.0, 0.0, 0.0, 0.0],
                            [pmax, 0.0, 0.0, 0.0, 0.0],
                            fixup,
                            bm,
                            cc,
                            atk_t,
                        )
                    };

                let def_count = gmni.map_or(0, |g| g.default_active_count as u32);
                let act_count = if explicit_active_count > 0 {
                    explicit_active_count
                } else {
                    def_count
                };
                let limit_stat = gmni.map_or(STAT_UNSET, |g| g.limit_stat_id);
                let spirit_cost = gmni.map_or(0.0, |g| g.spirit_reservation_flat as f64);

                let m_key = self.str_by_id(md.key_str_id);
                let (fallback_cd, fallback_det_time, fallback_det_lim) = match m_key {
                    "SandDjinn" => (5.0, 0.0, 0.0),
                    "FireDjinn" => (0.0, 3.0, 3.0),
                    _ => (0.0, 0.0, 0.0),
                };

                Some(MinionConfig {
                    minion_name: String::from(self.str_by_id(md.name_str_id)),
                    resolved: true,
                    is_attack: md.is_attack(),
                    is_spell: md.is_spell(),
                    is_melee: (md.minion_flags & MINION_FLAG_MELEE) != 0,
                    is_projectile: (md.minion_flags & MINION_FLAG_PROJECTILE) != 0,
                    is_area: (md.minion_flags & MINION_FLAG_AREA) != 0,
                    is_dot: false,
                    is_hit: true,
                    mod_flags: md.skill_mod_flags,
                    kw_flags: md.skill_kw_flags,
                    base_min: m_base_min,
                    base_max: m_base_max,
                    base_multiplier: m_base_mult,
                    damage_effectiveness: if md.damage_effectiveness > 0.0 {
                        md.damage_effectiveness as f64
                    } else {
                        1.0
                    },
                    base_crit: m_base_crit,
                    base_crit_mult_bonus: mt.minion_base_crit_mult_bonus,
                    base_time: m_base_time,
                    attack_speed_final: md.attack_speed_final as f64,
                    base_accuracy: 1000.0,
                    cannot_be_evaded: true,
                    base_life: f64_max(1.0, base_life),
                    active_count: act_count,
                    spirit_cost_per_minion: spirit_cost,
                    limit_stat_id: limit_stat,
                    count_from_limit: limit_stat != STAT_UNSET && act_count == 0,
                    dps_multiplier: 1.0,
                    hidden_damage_fixup: hidden_fixup,
                    minion_level: m_level as u32,
                    cooldown: fallback_cd,
                    detonation_time: fallback_det_time,
                    detonation_limit: fallback_det_lim,
                })
            })
        } else {
            None
        };

        let (src_min, src_max, has_src, base_crit, base_time, oh_min, oh_max, oh_crit, has_oh) =
            if is_attack {
                let w1_min = if weapon1.present {
                    weapon1.dmg_min
                } else {
                    [class.unarmed_phys_min, 0.0, 0.0, 0.0, 0.0]
                };
                let w1_max = if weapon1.present {
                    weapon1.dmg_max
                } else {
                    [class.unarmed_phys_max, 0.0, 0.0, 0.0, 0.0]
                };
                let w1_rate = if weapon1.present {
                    weapon1.attack_rate
                } else {
                    class.unarmed_attack_rate
                };
                let w1_crit = if weapon1.present {
                    weapon1.crit_chance
                } else {
                    class.unarmed_crit_chance
                };
                let bt = if w1_rate > 0.0 { 1.0 / w1_rate } else { 0.8 };
                let (om, ox, oc, ho) = if is_dual_wielding {
                    let bm = f64_max(0.01, glvl.base_multiplier as f64);
                    (
                        [
                            weapon2.dmg_min[0] * bm,
                            weapon2.dmg_min[1] * bm,
                            weapon2.dmg_min[2] * bm,
                            weapon2.dmg_min[3] * bm,
                            weapon2.dmg_min[4] * bm,
                        ],
                        [
                            weapon2.dmg_max[0] * bm,
                            weapon2.dmg_max[1] * bm,
                            weapon2.dmg_max[2] * bm,
                            weapon2.dmg_max[3] * bm,
                            weapon2.dmg_max[4] * bm,
                        ],
                        weapon2.crit_chance,
                        true,
                    )
                } else {
                    ([0.0; 5], [0.0; 5], 0.0, false)
                };
                (w1_min, w1_max, true, w1_crit, bt, om, ox, oc, ho)
            } else {
                let smin = [
                    glvl.base_min[0] as f64,
                    glvl.base_min[1] as f64,
                    glvl.base_min[2] as f64,
                    glvl.base_min[3] as f64,
                    glvl.base_min[4] as f64,
                ];
                let smax = [
                    glvl.base_max[0] as f64,
                    glvl.base_max[1] as f64,
                    glvl.base_max[2] as f64,
                    glvl.base_max[3] as f64,
                    glvl.base_max[4] as f64,
                ];
                let ct = if glvl.cast_time > 0.0 {
                    glvl.cast_time as f64
                } else if gem.cast_time > 0.0 {
                    gem.cast_time as f64
                } else {
                    1.0
                };
                (
                    smin,
                    smax,
                    false,
                    glvl.crit_chance as f64,
                    ct,
                    [0.0; 5],
                    [0.0; 5],
                    0.0,
                    false,
                )
            };

        let shots_per_reload = if is_crossbow {
            let mut bolts = 0.0f64;
            if let Some(bolt_sid) = self.find_stat_id("CrossbowBoltCount") {
                for m in s_mods.iter() {
                    if m.stat_id == bolt_sid && m.kind() == ModType::Base {
                        bolts += m.value;
                    }
                }
                if bolts <= 0.0 {
                    // Older `patch_data.bin` stores `CrossbowBoltCount` on the sibling `<Name>AmmoPlayer` gem.
                    let ge_id = self.str_by_id(gem.granted_id_str_id);
                    if let Some(stem) = ge_id.strip_suffix("Player") {
                        let ammo_id = alloc::format!("{stem}AmmoPlayer");
                        if let Some(ammo_gem) = self
                            .gems
                            .iter()
                            .find(|g| self.str_by_id(g.granted_id_str_id) == ammo_id)
                        {
                            let a_max = ammo_gem.level_count.max(1) as usize;
                            let a_off = eff_level.saturating_sub(1).min(a_max - 1);
                            if let Some(ammo_lvl) =
                                self.gem_levels.get((ammo_gem.level_start as usize) + a_off)
                            {
                                for rm in self.mod_slice(ammo_lvl.mod_start, ammo_lvl.mod_len) {
                                    if rm.stat_id == bolt_sid && rm.mod_type == ModType::Base as u8 {
                                        bolts += rm.value as f64;
                                    }
                                }
                            }
                        }
                    }
                }
            }
            f64_max(1.0, bolts)
        } else {
            0.0
        };

        let cfg = ActiveSkillConfig {
            main_socket_group: 1,
            skill_name: String::from(self.str_by_id(gem.name_str_id)),
            flags: SkillFlags {
                attack: is_attack,
                spell: is_spell,
                melee: is_melee,
                projectile: is_proj,
                area: is_area,
                dot: is_dot,
                hit: is_hit,
                self_cast: !is_triggered && !is_totem && !is_trap,
                dual_wielding: is_dual_wielding,
                both_weapon_attack: is_attack && is_dual_wielding,
                warcry: is_warcry,
                totem: is_totem,
                trap: is_trap,
                mine: false,
                channel: is_channel,
                triggered: is_triggered,
                show_average: (glvl.extra_flags & GLVL_FLAG_SHOW_AVERAGE) != 0,
                use_full_dps: false,
                ignite: (gem.flags & GEM_FLAG_IGNITE) != 0,
                bleed: (gem.flags & GEM_FLAG_BLEED) != 0,
                poison: (gem.flags & GEM_FLAG_POISON) != 0,
                cannot_be_evaded: false,
                has_triggers_or_minions: is_minion || is_triggered,
                unscalable_damage: false,
                fake_hit: gmni.is_some_and(|g| (g.extra_gem_flags & GMNI_FLAG_FAKE_HIT) != 0),
                gas_cloud_poison: gmni.is_some_and(|g| (g.extra_gem_flags & GMNI_FLAG_GAS_CLOUD) != 0),
                crossbow: is_crossbow,
                shield_attack: is_shield_attack,
                weapon1_attack: is_attack && (weapon1.present || !is_shield_attack),
                weapon2_attack: is_attack && (is_dual_wielding || is_shield_attack),
                channel_release: is_channel_release,
                combines_hits_when_dw: (glvl.extra_flags & GLVL_FLAG_COMBINES_HITS_DW) != 0,
                double_hits_when_dw: (glvl.extra_flags & GLVL_FLAG_DOUBLE_HITS_DW) != 0,
                attack_speed_cannot_be_modified: (glvl.extra_flags & GLVL_FLAG_FIXED_ATK_SPEED) != 0,
                cast_time_overrides_attack_time: (glvl.extra_flags & GLVL_FLAG_CAST_TIME_OVERRIDES_ATK) != 0,
                is_minion,
            },
            mod_flags,
            kw_flags,
            full_dps_groups: 0,
            active_skill_count: explicit_active_count.max(1),
            base_min: [0.0; 5],
            base_max: [0.0; 5],
            offhand_base_min: oh_min,
            offhand_base_max: oh_max,
            has_offhand_base: has_oh,
            source_min: src_min,
            source_max: src_max,
            has_source_damage: has_src,
            base_multiplier: if glvl.base_multiplier > 0.0 {
                glvl.base_multiplier as f64
            } else {
                1.0
            },
            damage_effectiveness: if glvl.damage_effectiveness > 0.0 {
                glvl.damage_effectiveness as f64
            } else {
                1.0
            },
            base_crit,
            offhand_base_crit: oh_crit,
            crit_chance_cap: 100.0,
            base_time,
            action_speed_mod_override: None,
            cooldown_base: glvl.cooldown as f64,
            cooldown_override: 0.0,
            stored_uses: glvl.stored_uses.max(1) as u32,
            repeats: 1.0,
            trap_batch_size: 1.0,
            mana_cost_base: glvl.mana_cost as f64,
            dps_multiplier: 1.0,
            quantity_multiplier: 1.0,
            cull_multiplier: 1.0,
            reservation_dps_multiplier: 1.0,
            max_stages,
            channel_time_multiplier: stage_time_mult,
            hit_time_multiplier: stage_time_mult,
            min_channel_time: glvl.min_channel_time as f64,
            hit_time_override: glvl.hit_time_override as f64,
            max_hit_rate_per_enemy: 0.0,
            time_override: 0.0,
            reload_time: if is_crossbow { weapon1.reload_time } else { 0.0 },
            shots_per_reload,
            additional_attack_time: glvl.additional_attack_time as f64,
            attack_speed_multiplier: glvl.attack_speed_mult as f64,
            attack_speed_final: 0.0,
            skill_attack_time_more: 1.0,
            skill_data_attack_time_ms: glvl.attack_time_ms as f64,
            skill_data_cast_time: if glvl.cast_time > 0.0 {
                glvl.cast_time as f64
            } else {
                1.0
            },
            shield_wall_limit: 0.0,
            totem_limit: 0.0,
            mh_attack_cond: self.ctx_ids.cond_mh_attack,
            oh_attack_cond: self.ctx_ids.cond_oh_attack,
            crit_strike_cond: None,
            pre_built_conversion: None,
            skill_damage_base_added_min: [0.0; 5],
            skill_damage_base_added_max: [0.0; 5],
            energy_per_cast_time_ms: 0.0,
            trigger_max_energy: 0.0,
            minion: minion_cfg,
        };
        Ok((cfg, applied_supports, stage_mult_id))
    }

    /// Assemble a standalone `poe2_moddb::BuildSnapshot` (`ModDbSnapshot`) ready to feed
    /// straight into `poe2_calcs::run_full_calc_from_snapshot` or `poe2_search`!
    pub fn assemble_build(&self, req: &BuildAssemblyRequest) -> Result<BuildSnapshot, PatchDataError> {
        let mut env = self.new_calc_env();
        let mut scratch = AssemblyScratch::with_capacity(self.stat_names.len());
        self.assemble_into_env(req, &mut env, &mut scratch)?;
        let out = run_full_calc(&mut env);

        let skill_meta = SkillMeta {
            main_socket_group: 1,
            skill_name: env.skill.skill_name.clone(),
            is_attack: env.skill.flags.attack,
            is_spell: env.skill.flags.spell,
            is_melee: env.skill.flags.melee,
            is_projectile: env.skill.flags.projectile,
            is_area: env.skill.flags.area,
            is_dot: env.skill.flags.dot,
            is_dual_wielding: env.skill.flags.dual_wielding,
            show_average: env.skill.flags.show_average,
            use_full_dps: false,
            full_dps_groups: 0,
            active_skill_count: 1,
            has_triggers_or_minions: env.skill.flags.has_triggers_or_minions,
            mod_flags: env.skill.mod_flags,
            kw_flags: env.skill.kw_flags,
            base_min: out.offence.base_min,
            base_max: out.offence.base_max,
            summed_min: out.offence.summed_min,
            summed_max: out.offence.summed_max,
            hit_avg: out.offence.hit_avg,
            base_multiplier: env.skill.base_multiplier,
            damage_effectiveness: env.skill.damage_effectiveness,
            base_crit: env.skill.base_crit,
            crit_chance_cap: env.skill.crit_chance_cap,
            base_time: env.skill.base_time,
            action_speed_mod: out.offence.action_speed_mod,
            dps_multiplier: env.skill.dps_multiplier,
            quantity_multiplier: env.skill.quantity_multiplier,
            cull_multiplier: env.skill.cull_multiplier,
            reservation_dps_multiplier: env.skill.reservation_dps_multiplier,
            enemy_evasion: env.raw.enemy_evasion,
            enemy_accuracy: env.raw.enemy_accuracy,
            enemy_block_chance: env.raw.enemy_block_chance,
            enemy_level: env.raw.enemy_level,
            conversion: ConversionMatrix::default(),
        };

        let mut baseline = BaselineOutputs::default();
        baseline.str_val = out.str_val;
        baseline.dex_val = out.dex_val;
        baseline.int_val = out.int_val;
        baseline.req_str = out.req.req_str;
        baseline.req_dex = out.req.req_dex;
        baseline.req_int = out.req.req_int;
        baseline.life = out.life;
        baseline.mana = out.mana;
        baseline.energy_shield = out.energy_shield;
        baseline.ward = out.ward;
        baseline.spirit = out.spirit;
        baseline.spirit_unreserved = out.spirit_state.unreserved;
        baseline.armour = out.armour;
        baseline.evasion = out.evasion;
        baseline.gear_armour = env.raw.gear_armour;
        baseline.gear_evasion = env.raw.gear_evasion;
        baseline.gear_es = env.raw.gear_es;
        baseline.gear_ward = env.raw.gear_ward;
        baseline.block_chance = out.block_chance;
        baseline.block_chance_max = out.defence.block_chance_max;
        baseline.spell_block_chance = out.spell_block_chance;
        baseline.spell_block_chance_max = out.defence.spell_block_chance_max;
        baseline.evade_chance = out.evade_chance;
        baseline.deflect_chance = out.deflect_chance;
        baseline.deflect_effect = out.defence.deflect_effect;
        baseline.resist = out.resist;
        baseline.resist_total = out.resist_total;
        baseline.resist_overcap = out.resist_overcap;
        baseline.resist_max = out.resist_max;
        baseline.total_ehp = out.total_ehp;
        baseline.max_hit = out.max_hit;
        baseline.enemy_damage = env.raw.enemy_damage;
        baseline.enemy_pen = env.raw.enemy_pen;
        baseline.speed = out.speed;
        baseline.hit_speed = out.hit_speed;
        baseline.crit_chance = out.crit_chance;
        baseline.crit_multiplier = out.crit_multiplier;
        baseline.accuracy = out.accuracy;
        baseline.hit_chance = out.hit_chance;
        baseline.average_hit = out.average_hit;
        baseline.average_damage = out.average_damage;
        baseline.total_dps = out.total_dps;
        baseline.total_dot_dps = out.total_dot_dps;
        baseline.combined_dps = out.combined_dps;
        baseline.life_regen_recovery = out.life_regen_recovery;
        baseline.mana_regen_recovery = out.mana_regen_recovery;
        baseline.es_regen_recovery = out.es_regen_recovery;
        baseline.mana_cost = out.mana_cost;
        baseline.chaos_inoculation = out.defence.pools.chaos_inoculation;
        baseline.chaos_not_double_es = out.defence.pools.chaos_not_double_es;
        baseline.cannot_have_es = out.defence.pools.cannot_have_es;
        baseline.iron_reflexes = out.defence.pools.iron_reflexes;
        baseline.mind_over_matter = out.defence.pools.mom_fraction > 0.0;

        Ok(BuildSnapshot {
            stat_names: self.stat_names.clone(),
            stats: self.well_known_stats.clone(),
            player_db: env.player_db,
            skill_db: env.skill_db,
            enemy_db: env.enemy_db,
            ctx: env.ctx,
            skill_meta,
            baseline,
            keystones: env.keystones,
        })
    }

    /// Assemble + evaluate one build using reusable `env` & `scratch` (~5-20 us total!).
    #[inline]
    pub fn assemble_and_calc(
        &self,
        req: &BuildAssemblyRequest,
        env: &mut CalcEnv,
        scratch: &mut AssemblyScratch,
    ) -> Result<FullCalcOutput, PatchDataError> {
        self.assemble_into_env(req, env, scratch)?;
        Ok(run_full_calc(env))
    }

    /// Exact PoB2 `Item.lua:calcLocal` check (mirrors lines 2892-3040).
    #[allow(clippy::too_many_arguments)]
    #[inline]
    fn try_consume_local_mod(
        m: &Mod,
        item_kind: u8,
        ls: &crate::reader::LocalItemStatIds,
        loc_phys_inc: &mut f64,
        loc_as_inc: &mut f64,
        loc_ele_inc: &mut [f64; 5],
        loc_all_ele_inc: &mut f64,
        loc_crit_base: &mut f64,
        loc_crit_inc: &mut f64,
        loc_reload_inc: &mut f64,
        loc_dmg_min: &mut [f64; 5],
        loc_dmg_max: &mut [f64; 5],
        loc_arm_base: &mut f64,
        loc_eva_base: &mut f64,
        loc_es_base: &mut f64,
        loc_ward_base: &mut f64,
        loc_ae_base: &mut f64,
        loc_ees_base: &mut f64,
        loc_aes_base: &mut f64,
        loc_arm_inc: &mut f64,
        loc_eva_inc: &mut f64,
        loc_es_inc: &mut f64,
        loc_ward_inc: &mut f64,
        loc_ae_inc: &mut f64,
        loc_ees_inc: &mut f64,
        loc_aes_inc: &mut f64,
        loc_def_inc: &mut f64,
        loc_blk_base: &mut f64,
        loc_blk_inc: &mut f64,
        loc_spirit_base: &mut f64,
        loc_spirit_inc: &mut f64,
        has_base_block: bool,
        has_base_spirit: bool,
    ) -> bool {
        if m.tag_len != 0 || m.kw_flags != 0 {
            return false;
        }
        let sid = m.stat_id;
        let kind = m.kind();
        if has_base_spirit && m.flags == 0 && sid == ls.spirit {
            if kind == ModType::Base {
                *loc_spirit_base += m.value;
                return true;
            }
            if kind == ModType::Inc {
                *loc_spirit_inc += m.value;
                return true;
            }
        }
        if item_kind == ITEM_KIND_WEAPON {
            if kind == ModType::Inc && m.flags == ModFlag::Attack && sid == ls.speed {
                *loc_as_inc += m.value;
                return true;
            }
            if kind == ModType::Inc && m.flags == ModFlag::Attack && sid == ls.reload_speed {
                *loc_reload_inc += m.value;
                return true;
            }
            if m.flags == 0 {
                if kind == ModType::Inc {
                    if sid == ls.phys_dmg {
                        *loc_phys_inc += m.value;
                        return true;
                    }
                    if sid == ls.local_light_dmg {
                        loc_ele_inc[1] += m.value;
                        return true;
                    }
                    if sid == ls.local_cold_dmg {
                        loc_ele_inc[2] += m.value;
                        return true;
                    }
                    if sid == ls.local_fire_dmg {
                        loc_ele_inc[3] += m.value;
                        return true;
                    }
                    if sid == ls.local_ele_dmg {
                        *loc_all_ele_inc += m.value;
                        return true;
                    }
                    if sid == ls.crit_chance {
                        *loc_crit_inc += m.value;
                        return true;
                    }
                } else if kind == ModType::Base {
                    if sid == ls.crit_chance {
                        *loc_crit_base += m.value;
                        return true;
                    }
                    for di in 0..5 {
                        if sid == ls.dmg_min[di] {
                            loc_dmg_min[di] += m.value;
                            return true;
                        }
                        if sid == ls.dmg_max[di] {
                            loc_dmg_max[di] += m.value;
                            return true;
                        }
                    }
                }
            }
            return false;
        }
        if item_kind == ITEM_KIND_ARMOUR && m.flags == 0 {
            if kind == ModType::Base {
                if sid == ls.armour {
                    *loc_arm_base += m.value;
                    return true;
                }
                if sid == ls.evasion {
                    *loc_eva_base += m.value;
                    return true;
                }
                if sid == ls.energy_shield {
                    *loc_es_base += m.value;
                    return true;
                }
                if sid == ls.ward {
                    *loc_ward_base += m.value;
                    return true;
                }
                if sid == ls.armour_and_evasion {
                    *loc_ae_base += m.value;
                    return true;
                }
                if sid == ls.evasion_and_es {
                    *loc_ees_base += m.value;
                    return true;
                }
                if sid == ls.armour_and_es {
                    *loc_aes_base += m.value;
                    return true;
                }
                if has_base_block && sid == ls.block_chance {
                    *loc_blk_base += m.value;
                    return true;
                }
            } else if kind == ModType::Inc {
                if sid == ls.armour {
                    *loc_arm_inc += m.value;
                    return true;
                }
                if sid == ls.evasion {
                    *loc_eva_inc += m.value;
                    return true;
                }
                if sid == ls.energy_shield {
                    *loc_es_inc += m.value;
                    return true;
                }
                if sid == ls.ward {
                    *loc_ward_inc += m.value;
                    return true;
                }
                if sid == ls.armour_and_evasion {
                    *loc_ae_inc += m.value;
                    return true;
                }
                if sid == ls.evasion_and_es {
                    *loc_ees_inc += m.value;
                    return true;
                }
                if sid == ls.armour_and_es {
                    *loc_aes_inc += m.value;
                    return true;
                }
                if sid == ls.defences {
                    *loc_def_inc += m.value;
                    return true;
                }
                if has_base_block && sid == ls.block_chance {
                    *loc_blk_inc += m.value;
                    return true;
                }
            }
        }
        false
    }
}

/// Convert a `FullCalcOutput` directly into the 40-float (`160-byte`) `GpuCombatBuildParams`
/// layout expected by `poe2_gpu::poe2_gpu_session_mc_combat_megabatch_fp32`!
pub fn fill_gpu_combat_params(out: &FullCalcOutput, boss: &GpuBossProfile) -> [f32; 40] {
    let crit_p = f64_clamp(out.crit_chance * 0.01, 0.0, 1.0);
    let crit_mult = f64_max(1.0, out.crit_multiplier);
    let hit_p = f64_clamp(out.hit_chance * 0.01, 0.05, 1.0);
    let attack_rate = f64_max(0.1, out.speed);
    let crit_eff = f64_max(1.0, 1.0 + crit_p * (crit_mult - 1.0));

    let hit_dmg_base = if out.average_damage > 0.0 {
        out.average_damage / crit_eff
    } else if out.effective_dps > 0.0 {
        (out.effective_dps / (attack_rate * hit_p)) / crit_eff
    } else {
        0.0
    };

    let min_ele_res = f64_min(
        out.resist[DamageType::Fire as usize],
        f64_min(
            out.resist[DamageType::Cold as usize],
            out.resist[DamageType::Lightning as usize],
        ),
    );
    let ele_taken = f64_max(0.05, 1.0 - min_ele_res * 0.01);
    let chaos_taken = if out.defence.pools.chaos_inoculation {
        0.0
    } else {
        f64_max(0.05, 1.0 - out.resist[DamageType::Chaos as usize] * 0.01)
    };
    let defl_eff = if out.defence.deflect_effect > 0.0 {
        out.defence.deflect_effect
    } else {
        40.0
    };
    let deflect_mult = f64_clamp(1.0 - defl_eff * 0.01, 0.0, 1.0);
    let max_life = f64_max(1.0, out.life);
    let max_es = f64_max(0.0, out.energy_shield);
    let max_mana = f64_max(0.0, out.mana);
    let mom_frac = f64_clamp(out.defence.pools.mom_fraction, 0.0, 1.0);
    let es_recharge_ps = max_es * 0.125;

    [
        boss.boss_hp,
        boss.timeout_s,
        boss.dt,
        boss.boss_hit_interval,
        boss.boss_slam_interval,
        boss.hit_phys,
        boss.hit_ele,
        boss.hit_chaos,
        boss.slam_phys,
        boss.slam_ele,
        boss.slam_chaos,
        hit_dmg_base as f32,
        crit_p as f32,
        crit_mult as f32,
        attack_rate as f32,
        hit_p as f32,
        max_life as f32,
        max_es as f32,
        max_mana as f32,
        mom_frac as f32,
        f64_max(0.0, out.armour) as f32,
        f64_clamp(out.evade_chance * 0.01, 0.0, 0.95) as f32,
        f64_clamp(out.block_chance * 0.01, 0.0, 0.90) as f32,
        0.0f32,
        f64_clamp(out.deflect_chance * 0.01, 0.0, 0.95) as f32,
        deflect_mult as f32,
        ele_taken as f32,
        chaos_taken as f32,
        f64_clamp(out.defence.flat_phys_dr * 0.01, 0.0, 0.90) as f32,
        f64_max(0.0, out.life_regen_recovery) as f32,
        f64_max(0.0, out.es_regen_recovery) as f32,
        es_recharge_ps as f32,
        4.0f32,
        f64_max(0.0, out.mana_regen_recovery) as f32,
        f64_max(0.0, out.mana_cost) as f32,
        if max_life > 10.0 { 1100.0 } else { 0.0 },
        60.0f32,
        20.0f32,
        1.0f32,
        boss.slam_dodge_p.clamp(0.0, 0.95),
    ]
}
