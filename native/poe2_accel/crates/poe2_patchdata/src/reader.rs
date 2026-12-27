//! `PatchData` flat-slice binary reader and O(log N) lookup indices (`#![no_std]` + `alloc`).

use alloc::string::String;
use alloc::vec::Vec;
use core::str;

use poe2_calcs::ExtraStats;
use poe2_moddb::{Mod, WellKnownStats, STAT_UNSET};

use crate::format::{
    LeReader, PatchAffix, PatchAttrOption, PatchBaseItem, PatchClass, PatchConstants,
    PatchDataError, PatchDataInfo, PatchGem, PatchGemLevel, PatchGemMinionInfo, PatchMinion,
    PatchMinionLevel, PatchMinionTables, PatchPassiveNode, PatchRune, PatchUnique, RawModTag,
    SkillLevelBonus, AFFIX_FLAG_LOCAL_ARMOUR, AFFIX_FLAG_LOCAL_WEAPON, FORMAT_VERSION, HEADER_SIZE,
    MAGIC, SECTION_DIR_STRIDE,
};

#[derive(Copy, Clone, Debug)]
struct SectionEntry {
    tag: [u8; 4],
    count: u32,
    offset: usize,
    byte_len: usize,
}

/// Pre-resolved stat IDs for exact `Item.lua` local weapon/armour/shield/spirit extraction.
#[derive(Copy, Clone, Debug)]
pub struct LocalItemStatIds {
    pub speed: u16,
    pub phys_dmg: u16,
    pub local_light_dmg: u16,
    pub local_cold_dmg: u16,
    pub local_fire_dmg: u16,
    pub local_ele_dmg: u16,
    pub dmg_min: [u16; 5],
    pub dmg_max: [u16; 5],
    pub crit_chance: u16,
    pub reload_speed: u16,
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
    pub movement_speed: u16,
    pub shield_armour: u16,
    pub shield_evasion: u16,
    pub shield_es: u16,
}

/// Pre-resolved common condition/multiplier indices for O(1) context population.
#[derive(Copy, Clone, Debug)]
pub struct CommonContextIds {
    pub cond_buffed: Option<u32>,
    pub cond_combat: Option<u32>,
    pub cond_effective: Option<u32>,
    pub cond_mh_attack: Option<u32>,
    pub cond_oh_attack: Option<u32>,
    pub cond_weapon_set1: Option<u32>,
    pub cond_using_shield: Option<u32>,
    pub cond_dual_wielding: Option<u32>,
    pub cond_unique: Option<u32>,
    pub cond_rare_or_unique: Option<u32>,
    pub cond_pinnacle_boss: Option<u32>,
    pub cond_been_hit_recently: Option<u32>,
    pub cond_deflected_recently: Option<u32>,
    pub cond_before_detonation: Option<u32>,
    pub stat_cond_before_detonation: u16,
    pub mult_level: Option<u32>,
    pub mult_allocated_notable: Option<u32>,
    pub mult_enemy_power: Option<u32>,
    pub mult_support_count: Option<u32>,
    pub mult_curr_life_pct: Option<u32>,
    pub mult_curr_mana_pct: Option<u32>,
    pub mult_curr_es_pct: Option<u32>,
}

/// Owned, flat-slice patch database parsed once from `poe2_patch_data.bin`.
#[derive(Clone, Debug)]
pub struct PatchData {
    pub version: u32,
    pub tree_hash: u64,
    pub pob_commit_hash: u64,
    pub tree_version: String,
    pub pob_version: String,

    pub strings: Vec<String>,
    pub stat_names: Vec<String>,
    pub cond_names: Vec<String>,
    pub mult_names: Vec<String>,
    pub sflg_names: Vec<String>,
    pub source_names: Vec<String>,

    pub mods: Vec<Mod>,
    pub tags: Vec<RawModTag>,
    pub var_lists: Vec<u32>,
    pub ramps: Vec<(f64, f64)>,
    pub skill_level_bonuses: Vec<SkillLevelBonus>,

    pub constants: PatchConstants,
    pub classes: Vec<PatchClass>,
    pub nodes: Vec<PatchPassiveNode>,
    pub attr_options: Vec<PatchAttrOption>,
    pub gems: Vec<PatchGem>,
    pub gem_levels: Vec<PatchGemLevel>,
    pub skill_types: Vec<u16>,
    pub bases: Vec<PatchBaseItem>,
    pub uniques: Vec<PatchUnique>,
    pub runes: Vec<PatchRune>,
    pub affixes: Vec<PatchAffix>,
    pub minion_tables: PatchMinionTables,
    pub minions: Vec<PatchMinion>,
    pub minion_levels: Vec<PatchMinionLevel>,
    pub gem_minion_info: Vec<PatchGemMinionInfo>,

    // Pre-resolved stat tables (resolved ONCE at load time -> 0 string scanning during assembly!)
    pub well_known_stats: WellKnownStats,
    pub extra_stats: ExtraStats,
    pub local_stats: LocalItemStatIds,
    pub ctx_ids: CommonContextIds,
    /// `(max_stages_stat_id, optional_stage_mult_id)` resolved from `Multiplier:<Stem>MaxStages` -> `<Stem>Stage`.
    pub stage_max_stats: Vec<(u16, Option<u32>)>,

    // Sorted lowercase lookup indices `(lowercase_key, index)` for zero-std O(log N) lookups
    stat_index: Vec<(String, u16)>,
    cond_index: Vec<(String, u32)>,
    mult_index: Vec<(String, u32)>,
    node_name_index: Vec<(String, u32)>,
    gem_id_index: Vec<(String, u32)>,
    gem_granted_index: Vec<(String, u32)>,
    gem_name_index: Vec<(String, u32)>,
    unique_name_index: Vec<(String, u32)>,
    unique_title_index: Vec<(String, u32)>,
    base_id_index: Vec<(String, u32)>,
    base_name_index: Vec<(String, u32)>,
    rune_index: Vec<(String, u32)>, // "name\0slot_cat"
    affix_id_index: Vec<(String, u32)>,
    affix_tmpl_index: Vec<(String, u32)>, // multiple entries allowed; sorted by (tmpl, idx)
    minion_key_index: Vec<(String, u32)>,
    minion_name_index: Vec<(String, u32)>,
}

#[inline]
fn to_ascii_lower(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        out.push(b.to_ascii_lowercase() as char);
    }
    out
}

fn find_section<'a>(
    bytes: &'a [u8],
    dirs: &[SectionEntry],
    tag: [u8; 4],
) -> Result<(u32, &'a [u8]), PatchDataError> {
    for d in dirs {
        if d.tag == tag {
            let end = d
                .offset
                .checked_add(d.byte_len)
                .ok_or(PatchDataError::InvalidSectionBounds(tag))?;
            if end > bytes.len() {
                return Err(PatchDataError::InvalidSectionBounds(tag));
            }
            return Ok((d.count, &bytes[d.offset..end]));
        }
    }
    Err(PatchDataError::MissingSection(tag))
}

fn read_str_id_table(
    bytes: &[u8],
    dirs: &[SectionEntry],
    tag: [u8; 4],
    strings: &[String],
) -> Result<Vec<String>, PatchDataError> {
    let (count, sec) = find_section(bytes, dirs, tag)?;
    let mut r = LeReader::new(sec);
    let mut out = Vec::with_capacity(count as usize);
    for _ in 0..count {
        let sid = r.read_u32()? as usize;
        let s = strings
            .get(sid)
            .ok_or(PatchDataError::InvalidIndex("string", sid as u32))?;
        out.push(s.clone());
    }
    Ok(out)
}

fn find_stat_in(names: &[String], target: &str) -> u16 {
    for (i, s) in names.iter().enumerate() {
        if i >= STAT_UNSET as usize {
            break;
        }
        if s == target {
            return i as u16;
        }
    }
    STAT_UNSET
}

fn lookup_ci_u32(index: &[(String, u32)], key: &str) -> Option<u32> {
    let lk = to_ascii_lower(key);
    index
        .binary_search_by(|(k, _)| k.as_str().cmp(lk.as_str()))
        .ok()
        .map(|pos| index[pos].1)
}

fn lookup_ci_u16(index: &[(String, u16)], key: &str) -> Option<u16> {
    let lk = to_ascii_lower(key);
    index
        .binary_search_by(|(k, _)| k.as_str().cmp(lk.as_str()))
        .ok()
        .map(|pos| index[pos].1)
}

impl PatchData {
    /// Parse a complete `poe2_patch_data.bin` (`POE2PD01`) payload into flat owned slices.
    pub fn from_bytes(bytes: &[u8]) -> Result<Self, PatchDataError> {
        if bytes.len() < HEADER_SIZE {
            return Err(PatchDataError::Truncated);
        }
        let mut hdr = LeReader::new(&bytes[..HEADER_SIZE]);
        let magic = hdr.read_bytes(8)?;
        if magic != MAGIC {
            return Err(PatchDataError::InvalidMagic);
        }
        let version = hdr.read_u32()?;
        if version != FORMAT_VERSION {
            return Err(PatchDataError::UnsupportedVersion(version));
        }
        let _flags = hdr.read_u32()?;
        let tree_hash = hdr.read_u64()?;
        let pob_commit_hash = hdr.read_u64()?;
        let tree_ver_str_id = hdr.read_u32()?;
        let pob_ver_str_id = hdr.read_u32()?;
        let section_count = hdr.read_u32()? as usize;
        let _reserved = hdr.read_u32()?;

        let dir_end = HEADER_SIZE
            .checked_add(
                section_count
                    .checked_mul(SECTION_DIR_STRIDE)
                    .ok_or(PatchDataError::Truncated)?,
            )
            .ok_or(PatchDataError::Truncated)?;
        if dir_end > bytes.len() {
            return Err(PatchDataError::Truncated);
        }

        let mut dir_reader = LeReader::new(&bytes[HEADER_SIZE..dir_end]);
        let mut dirs = Vec::with_capacity(section_count);
        for _ in 0..section_count {
            let tb = dir_reader.read_bytes(4)?;
            let tag = [tb[0], tb[1], tb[2], tb[3]];
            let count = dir_reader.read_u32()?;
            let offset = dir_reader.read_u64()? as usize;
            let byte_len = dir_reader.read_u64()? as usize;
            dirs.push(SectionEntry {
                tag,
                count,
                offset,
                byte_len,
            });
        }

        // 1. String table (`STRS` + `STAB`)
        let (_, strs_blob) = find_section(bytes, &dirs, *b"STRS")?;
        let (str_count, stab_bytes) = find_section(bytes, &dirs, *b"STAB")?;
        let mut sr = LeReader::new(stab_bytes);
        let mut strings = Vec::with_capacity(str_count as usize);
        for _ in 0..str_count {
            let off = sr.read_u32()? as usize;
            let len = sr.read_u32()? as usize;
            let end = off.checked_add(len).ok_or(PatchDataError::Truncated)?;
            if end > strs_blob.len() {
                return Err(PatchDataError::InvalidSectionBounds(*b"STRS"));
            }
            let s = str::from_utf8(&strs_blob[off..end]).map_err(|_| PatchDataError::InvalidUtf8)?;
            strings.push(String::from(s));
        }

        let tree_version = strings
            .get(tree_ver_str_id as usize)
            .cloned()
            .unwrap_or_default();
        let pob_version = strings
            .get(pob_ver_str_id as usize)
            .cloned()
            .unwrap_or_default();

        // 2. Interned symbol tables
        let stat_names = read_str_id_table(bytes, &dirs, *b"STAT", &strings)?;
        let cond_names = read_str_id_table(bytes, &dirs, *b"COND", &strings)?;
        let mult_names = read_str_id_table(bytes, &dirs, *b"MULT", &strings)?;
        let sflg_names = read_str_id_table(bytes, &dirs, *b"SFLG", &strings)?;
        let source_names = read_str_id_table(bytes, &dirs, *b"SRCS", &strings)?;

        // 3. Flat `MODS`, `TAGS`, `VLST`, `RAMP`, `SLVL`
        let (n_mods, mods_bytes) = find_section(bytes, &dirs, *b"MODS")?;
        let mut mr = LeReader::new(mods_bytes);
        let mut mods = Vec::with_capacity(n_mods as usize);
        for _ in 0..n_mods {
            mods.push(mr.read_mod()?);
        }

        let (n_tags, tags_bytes) = find_section(bytes, &dirs, *b"TAGS")?;
        let mut tr = LeReader::new(tags_bytes);
        let mut tags = Vec::with_capacity(n_tags as usize);
        for _ in 0..n_tags {
            tags.push(tr.read_raw_tag()?);
        }

        let (n_vlst, vlst_bytes) = find_section(bytes, &dirs, *b"VLST")?;
        let mut vr = LeReader::new(vlst_bytes);
        let mut var_lists = Vec::with_capacity(n_vlst as usize);
        for _ in 0..n_vlst {
            var_lists.push(vr.read_u32()?);
        }

        let (n_ramp, ramp_bytes) = find_section(bytes, &dirs, *b"RAMP")?;
        let mut rr = LeReader::new(ramp_bytes);
        let mut ramps = Vec::with_capacity(n_ramp as usize);
        for _ in 0..n_ramp {
            let d = rr.read_f64()?;
            let m = rr.read_f64()?;
            ramps.push((d, m));
        }

        let (n_slvl, slvl_bytes) = find_section(bytes, &dirs, *b"SLVL")?;
        let mut slr = LeReader::new(slvl_bytes);
        let mut skill_level_bonuses = Vec::with_capacity(n_slvl as usize);
        for _ in 0..n_slvl {
            let tag_mask = slr.read_u32()?;
            let delta = slr.read_i16()?;
            let _pad = slr.read_u16()?;
            skill_level_bonuses.push(SkillLevelBonus { tag_mask, delta });
        }

        // 4. `CONS` game constants
        let (_, cons_bytes) = find_section(bytes, &dirs, *b"CONS")?;
        let mut cr = LeReader::new(cons_bytes);
        let life_per_level = cr.read_f64()?;
        let life_base = cr.read_f64()?;
        let mana_per_level = cr.read_f64()?;
        let mana_base = cr.read_f64()?;
        let base_evasion = cr.read_f64()?;
        let accuracy_per_level = cr.read_f64()?;
        let base_crit_mult_bonus = cr.read_f64()?;
        let mana_regen_base = cr.read_f64()?;
        let base_resist_max = cr.read_f64()?;
        let base_block_max = cr.read_f64()?;
        let phys_dr_cap = cr.read_f64()?;
        let pinnacle_dps_mult = cr.read_f64()?;
        let pinnacle_pen = cr.read_f64()?;
        let pinnacle_armour_mean_pct = cr.read_f64()?;
        let pinnacle_evasion_mean_pct = cr.read_f64()?;
        let std_boss_dps_mult = cr.read_f64()?;
        let mut monster_damage_table = [0.0f64; 100];
        let mut monster_accuracy_table = [0.0f64; 100];
        let mut monster_evasion_table = [0.0f64; 100];
        let mut monster_armour_table = [0.0f64; 100];
        for v in &mut monster_damage_table {
            *v = cr.read_f64()?;
        }
        for v in &mut monster_accuracy_table {
            *v = cr.read_f64()?;
        }
        for v in &mut monster_evasion_table {
            *v = cr.read_f64()?;
        }
        for v in &mut monster_armour_table {
            *v = cr.read_f64()?;
        }
        let base_player_mod_start = cr.read_u32()?;
        let base_player_mod_len = cr.read_u32()?;
        let base_enemy_mod_start = cr.read_u32()?;
        let base_enemy_mod_len = cr.read_u32()?;
        let pinnacle_player_mod_start = cr.read_u32()?;
        let pinnacle_player_mod_len = cr.read_u32()?;
        let pinnacle_enemy_mod_start = cr.read_u32()?;
        let pinnacle_enemy_mod_len = cr.read_u32()?;
        let default_quest_node_count = cr.read_u32()?;
        let mut default_quest_node_ids = [0u32; 15];
        for v in &mut default_quest_node_ids {
            *v = cr.read_u32()?;
        }
        let constants = PatchConstants {
            life_per_level,
            life_base,
            mana_per_level,
            mana_base,
            base_evasion,
            accuracy_per_level,
            base_crit_mult_bonus,
            mana_regen_base,
            base_resist_max,
            base_block_max,
            phys_dr_cap,
            pinnacle_dps_mult,
            pinnacle_pen,
            pinnacle_armour_mean_pct,
            pinnacle_evasion_mean_pct,
            std_boss_dps_mult,
            monster_damage_table,
            monster_accuracy_table,
            monster_evasion_table,
            monster_armour_table,
            base_player_mod_start,
            base_player_mod_len,
            base_enemy_mod_start,
            base_enemy_mod_len,
            pinnacle_player_mod_start,
            pinnacle_player_mod_len,
            pinnacle_enemy_mod_start,
            pinnacle_enemy_mod_len,
            default_quest_node_count,
            default_quest_node_ids,
        };

        // 5. `CLSS`
        let (n_clss, clss_bytes) = find_section(bytes, &dirs, *b"CLSS")?;
        let mut clr = LeReader::new(clss_bytes);
        let mut classes = Vec::with_capacity(n_clss as usize);
        for _ in 0..n_clss {
            classes.push(PatchClass {
                class_id: clr.read_u32()?,
                name_str_id: clr.read_u32()?,
                base_str: clr.read_f64()?,
                base_dex: clr.read_f64()?,
                base_int: clr.read_f64()?,
                unarmed_phys_min: clr.read_f64()?,
                unarmed_phys_max: clr.read_f64()?,
                unarmed_attack_rate: clr.read_f64()?,
                unarmed_crit_chance: clr.read_f64()?,
            });
        }
        classes.sort_by_key(|c| c.class_id);

        // 6. `NODE` & `AOPT`
        let (n_nodes, node_bytes) = find_section(bytes, &dirs, *b"NODE")?;
        let mut nr = LeReader::new(node_bytes);
        let mut nodes = Vec::with_capacity(n_nodes as usize);
        for _ in 0..n_nodes {
            let node_id = nr.read_u32()?;
            let name_str_id = nr.read_u32()?;
            let asc_str_id = nr.read_u32()?;
            let mod_start = nr.read_u32()?;
            let mod_len = nr.read_u16()?;
            let flags = nr.read_u16()?;
            let attr_opt_start = nr.read_u16()?;
            let attr_opt_len = nr.read_u16()?;
            let slvl_start = nr.read_u32()?;
            let slvl_len = nr.read_u16()?;
            let _pad = nr.read_u16()?;
            nodes.push(PatchPassiveNode {
                node_id,
                name_str_id,
                asc_str_id,
                mod_start,
                mod_len,
                flags,
                attr_opt_start,
                attr_opt_len,
                slvl_start,
                slvl_len,
            });
        }
        nodes.sort_by_key(|n| n.node_id);

        let (n_aopt, aopt_bytes) = find_section(bytes, &dirs, *b"AOPT")?;
        let mut ar = LeReader::new(aopt_bytes);
        let mut attr_options = Vec::with_capacity(n_aopt as usize);
        for _ in 0..n_aopt {
            let option_idx = ar.read_u32()?;
            let mod_start = ar.read_u32()?;
            let mod_len = ar.read_u16()?;
            let _pad = ar.read_u16()?;
            attr_options.push(PatchAttrOption {
                option_idx,
                mod_start,
                mod_len,
            });
        }

        // 7. `GEMS`, `GLVL`, `SKTY`
        let (n_gems, gems_bytes) = find_section(bytes, &dirs, *b"GEMS")?;
        let mut gr = LeReader::new(gems_bytes);
        let mut gems = Vec::with_capacity(n_gems as usize);
        for _ in 0..n_gems {
            let mod_flags = gr.read_u64()?;
            let gem_id_str_id = gr.read_u32()?;
            let name_str_id = gr.read_u32()?;
            let granted_id_str_id = gr.read_u32()?;
            let flags = gr.read_u32()?;
            let kw_flags = gr.read_u32()?;
            let tag_bits = gr.read_u32()?;
            let weapon_type_mask = gr.read_u32()?;
            let qual20_mod_start = gr.read_u32()?;
            let skill_type_start = gr.read_u32()?;
            let level_start = gr.read_u32()?;
            let cast_time = gr.read_f32()?;
            let qual20_mod_len = gr.read_u16()?;
            let skill_type_len = gr.read_u16()?;
            let level_count = gr.read_u16()?;
            let req_str_mult = gr.read_u16()?;
            let req_dex_mult = gr.read_u16()?;
            let req_int_mult = gr.read_u16()?;
            let natural_max_level = gr.read_u8()?;
            let gem_color = gr.read_u8()?;
            gr.skip(6)?;
            gems.push(PatchGem {
                mod_flags,
                gem_id_str_id,
                name_str_id,
                granted_id_str_id,
                flags,
                kw_flags,
                tag_bits,
                weapon_type_mask,
                qual20_mod_start,
                skill_type_start,
                level_start,
                cast_time,
                qual20_mod_len,
                skill_type_len,
                level_count,
                req_str_mult,
                req_dex_mult,
                req_int_mult,
                natural_max_level,
                gem_color,
            });
        }

        let (n_glvl, glvl_bytes) = find_section(bytes, &dirs, *b"GLVL")?;
        let mut glr = LeReader::new(glvl_bytes);
        let mut gem_levels = Vec::with_capacity(n_glvl as usize);
        for _ in 0..n_glvl {
            let mut base_min = [0.0f32; 5];
            let mut base_max = [0.0f32; 5];
            for v in &mut base_min {
                *v = glr.read_f32()?;
            }
            for v in &mut base_max {
                *v = glr.read_f32()?;
            }
            gem_levels.push(PatchGemLevel {
                base_min,
                base_max,
                base_multiplier: glr.read_f32()?,
                damage_effectiveness: glr.read_f32()?,
                crit_chance: glr.read_f32()?,
                mana_cost: glr.read_f32()?,
                cast_time: glr.read_f32()?,
                attack_time_ms: glr.read_f32()?,
                attack_speed_mult: glr.read_f32()?,
                additional_attack_time: glr.read_f32()?,
                cooldown: glr.read_f32()?,
                min_channel_time: glr.read_f32()?,
                hit_time_override: glr.read_f32()?,
                mod_start: glr.read_u32()?,
                mod_len: glr.read_u16()?,
                req_level: glr.read_u16()?,
                level: glr.read_u8()?,
                stored_uses: glr.read_u8()?,
                extra_flags: glr.read_u16()?,
            });
        }

        let (n_skty, skty_bytes) = find_section(bytes, &dirs, *b"SKTY")?;
        let mut str_r = LeReader::new(skty_bytes);
        let mut skill_types = Vec::with_capacity(n_skty as usize);
        for _ in 0..n_skty {
            skill_types.push(str_r.read_u16()?);
        }

        // 8. `BASE`
        let (n_bases, base_bytes) = find_section(bytes, &dirs, *b"BASE")?;
        let mut br = LeReader::new(base_bytes);
        let mut bases = Vec::with_capacity(n_bases as usize);
        for _ in 0..n_bases {
            let weapon_mod_flags = br.read_u64()?;
            let base_id_str_id = br.read_u32()?;
            let name_str_id = br.read_u32()?;
            let item_type_str_id = br.read_u32()?;
            let implicit_mod_start = br.read_u32()?;
            let slvl_start = br.read_u32()?;
            let mut dmg_min = [0.0f32; 5];
            let mut dmg_max = [0.0f32; 5];
            for v in &mut dmg_min {
                *v = br.read_f32()?;
            }
            for v in &mut dmg_max {
                *v = br.read_f32()?;
            }
            let attack_rate = br.read_f32()?;
            let crit_chance = br.read_f32()?;
            let reload_time = br.read_f32()?;
            let armour = br.read_f32()?;
            let evasion = br.read_f32()?;
            let energy_shield = br.read_f32()?;
            let ward = br.read_f32()?;
            let block_chance = br.read_f32()?;
            let spirit = br.read_f32()?;
            let implicit_mod_len = br.read_u16()?;
            let slvl_len = br.read_u16()?;
            let req_level = br.read_u16()?;
            let req_str = br.read_u16()?;
            let req_dex = br.read_u16()?;
            let req_int = br.read_u16()?;
            let slot_code = br.read_u8()?;
            let item_kind = br.read_u8()?;
            let default_quality = br.read_u8()?;
            let socket_limit = br.read_u8()?;
            let flags = br.read_u8()?;
            br.skip(7)?;
            bases.push(PatchBaseItem {
                weapon_mod_flags,
                base_id_str_id,
                name_str_id,
                item_type_str_id,
                implicit_mod_start,
                slvl_start,
                dmg_min,
                dmg_max,
                attack_rate,
                crit_chance,
                reload_time,
                armour,
                evasion,
                energy_shield,
                ward,
                block_chance,
                spirit,
                implicit_mod_len,
                slvl_len,
                req_level,
                req_str,
                req_dex,
                req_int,
                slot_code,
                item_kind,
                default_quality,
                socket_limit,
                flags,
            });
        }

        // 9. `UNIQ`
        let (n_uniq, uniq_bytes) = find_section(bytes, &dirs, *b"UNIQ")?;
        let mut ur = LeReader::new(uniq_bytes);
        let mut uniques = Vec::with_capacity(n_uniq as usize);
        for _ in 0..n_uniq {
            let weapon_mod_flags = ur.read_u64()?;
            let name_str_id = ur.read_u32()?;
            let title_str_id = ur.read_u32()?;
            let base_idx = ur.read_u32()?;
            let mod_start = ur.read_u32()?;
            let slvl_start = ur.read_u32()?;
            let mut dmg_min = [0.0f32; 5];
            let mut dmg_max = [0.0f32; 5];
            for v in &mut dmg_min {
                *v = ur.read_f32()?;
            }
            for v in &mut dmg_max {
                *v = ur.read_f32()?;
            }
            let attack_rate = ur.read_f32()?;
            let crit_chance = ur.read_f32()?;
            let reload_time = ur.read_f32()?;
            let armour = ur.read_f32()?;
            let evasion = ur.read_f32()?;
            let energy_shield = ur.read_f32()?;
            let ward = ur.read_f32()?;
            let block_chance = ur.read_f32()?;
            let spirit = ur.read_f32()?;
            let mod_len = ur.read_u16()?;
            let slvl_len = ur.read_u16()?;
            let req_level = ur.read_u16()?;
            let req_str = ur.read_u16()?;
            let req_dex = ur.read_u16()?;
            let req_int = ur.read_u16()?;
            let slot_code = ur.read_u8()?;
            let item_kind = ur.read_u8()?;
            let flags = ur.read_u8()?;
            ur.skip(9)?;
            uniques.push(PatchUnique {
                weapon_mod_flags,
                name_str_id,
                title_str_id,
                base_idx,
                mod_start,
                slvl_start,
                dmg_min,
                dmg_max,
                attack_rate,
                crit_chance,
                reload_time,
                armour,
                evasion,
                energy_shield,
                ward,
                block_chance,
                spirit,
                mod_len,
                slvl_len,
                req_level,
                req_str,
                req_dex,
                req_int,
                slot_code,
                item_kind,
                flags,
            });
        }

        // 10. `RUNE`
        let (n_runes, rune_bytes) = find_section(bytes, &dirs, *b"RUNE")?;
        let mut rnr = LeReader::new(rune_bytes);
        let mut runes = Vec::with_capacity(n_runes as usize);
        for _ in 0..n_runes {
            runes.push(PatchRune {
                name_str_id: rnr.read_u32()?,
                slot_cat_str_id: rnr.read_u32()?,
                mod_start: rnr.read_u32()?,
                slvl_start: rnr.read_u32()?,
                mod_len: rnr.read_u16()?,
                slvl_len: rnr.read_u16()?,
                flags: rnr.read_u16()?,
                req_level: rnr.read_u16()?,
            });
        }

        // 11. `AFFX`
        let (n_affx, affx_bytes) = find_section(bytes, &dirs, *b"AFFX")?;
        let mut afr = LeReader::new(affx_bytes);
        let mut affixes = Vec::with_capacity(n_affx as usize);
        for _ in 0..n_affx {
            affixes.push(PatchAffix {
                affix_id_str_id: afr.read_u32()?,
                group_str_id: afr.read_u32()?,
                text_str_id: afr.read_u32()?,
                template_str_id: afr.read_u32()?,
                mod_start: afr.read_u32()?,
                slvl_start: afr.read_u32()?,
                mid_val0: afr.read_f32()?,
                mid_val1: afr.read_f32()?,
                min_val: afr.read_f32()?,
                max_val: afr.read_f32()?,
                mod_len: afr.read_u16()?,
                slvl_len: afr.read_u16()?,
                flags: afr.read_u16()?,
                req_level: afr.read_u16()?,
            });
        }

        // 12. Optional Minion & Gem-Minion Sections (`MNTB`, `MINI`, `MLVL`, `GMNI`)
        let minion_tables = if let Ok((_, mntb_bytes)) = find_section(bytes, &dirs, *b"MNTB") {
            let mut mtr = LeReader::new(mntb_bytes);
            let mut monster_ally_damage_table = [0.0f64; 100];
            let mut monster_ally_life_table = [0.0f64; 100];
            let mut minion_level_table = [0u16; 40];
            for v in &mut monster_ally_damage_table {
                *v = mtr.read_f64()?;
            }
            for v in &mut monster_ally_life_table {
                *v = mtr.read_f64()?;
            }
            for v in &mut minion_level_table {
                *v = mtr.read_u16()?;
            }
            let spectre_beast_damage_fixup = mtr.read_f64()?;
            let minion_base_crit_mult_bonus = mtr.read_f64()?;
            PatchMinionTables {
                monster_ally_damage_table,
                monster_ally_life_table,
                minion_level_table,
                spectre_beast_damage_fixup,
                minion_base_crit_mult_bonus,
            }
        } else {
            PatchMinionTables::default()
        };

        let mut minions = Vec::new();
        if let Ok((n_mini, mini_bytes)) = find_section(bytes, &dirs, *b"MINI") {
            let mut mir = LeReader::new(mini_bytes);
            minions.reserve(n_mini as usize);
            for _ in 0..n_mini {
                minions.push(PatchMinion {
                    skill_mod_flags: mir.read_u64()?,
                    key_str_id: mir.read_u32()?,
                    name_str_id: mir.read_u32()?,
                    skill_kw_flags: mir.read_u32()?,
                    minion_flags: mir.read_u32()?,
                    innate_mod_start: mir.read_u32()?,
                    mlvl_start: mir.read_u32()?,
                    life_mult: mir.read_f32()?,
                    damage_mult: mir.read_f32()?,
                    damage_spread: mir.read_f32()?,
                    attack_time: mir.read_f32()?,
                    crit_chance: mir.read_f32()?,
                    base_multiplier: mir.read_f32()?,
                    damage_effectiveness: mir.read_f32()?,
                    cast_time: mir.read_f32()?,
                    attack_speed_final: mir.read_f32()?,
                    innate_mod_len: mir.read_u16()?,
                    mlvl_count: mir.read_u16()?,
                });
            }
        }

        let mut minion_levels = Vec::new();
        if let Ok((n_mlvl, mlvl_bytes)) = find_section(bytes, &dirs, *b"MLVL") {
            let mut mlr = LeReader::new(mlvl_bytes);
            minion_levels.reserve(n_mlvl as usize);
            for _ in 0..n_mlvl {
                let mut base_min = [0.0f32; 5];
                let mut base_max = [0.0f32; 5];
                for v in &mut base_min {
                    *v = mlr.read_f32()?;
                }
                for v in &mut base_max {
                    *v = mlr.read_f32()?;
                }
                minion_levels.push(PatchMinionLevel {
                    base_min,
                    base_max,
                    base_multiplier: mlr.read_f32()?,
                    crit_chance: mlr.read_f32()?,
                    mod_start: mlr.read_u32()?,
                    mod_len: mlr.read_u16()?,
                    minion_level: mlr.read_u16()?,
                });
            }
        }

        let mut gem_minion_info = Vec::new();
        if let Ok((n_gmni, gmni_bytes)) = find_section(bytes, &dirs, *b"GMNI") {
            let mut gmr = LeReader::new(gmni_bytes);
            gem_minion_info.reserve(n_gmni as usize);
            for _ in 0..n_gmni {
                let default_minion_idx = gmr.read_u32()?;
                let spirit_reservation_flat = gmr.read_f32()?;
                let slvl_start = gmr.read_u32()?;
                let slvl_len = gmr.read_u16()?;
                let extra_gem_flags = gmr.read_u16()?;
                let limit_stat_id = gmr.read_u16()?;
                let default_active_count = gmr.read_u16()?;
                let _reserved = gmr.read_u32()?;
                gem_minion_info.push(PatchGemMinionInfo {
                    default_minion_idx,
                    spirit_reservation_flat,
                    slvl_start,
                    slvl_len,
                    extra_gem_flags,
                    limit_stat_id,
                    default_active_count,
                });
            }
        }

        // Pre-resolve WellKnownStats, ExtraStats, LocalItemStatIds, and O(log N) indices ONCE!
        let well_known_stats = WellKnownStats::resolve(&stat_names);
        let extra_stats = ExtraStats::resolve(&stat_names);
        let local_stats = LocalItemStatIds {
            speed: well_known_stats.speed,
            phys_dmg: well_known_stats.physical_damage,
            local_light_dmg: find_stat_in(&stat_names, "LocalLightningDamage"),
            local_cold_dmg: find_stat_in(&stat_names, "LocalColdDamage"),
            local_fire_dmg: find_stat_in(&stat_names, "LocalFireDamage"),
            local_ele_dmg: find_stat_in(&stat_names, "LocalElementalDamage"),
            dmg_min: well_known_stats.min_damage,
            dmg_max: well_known_stats.max_damage,
            crit_chance: well_known_stats.crit_chance,
            reload_speed: extra_stats.reload_speed,
            armour: well_known_stats.armour,
            evasion: well_known_stats.evasion,
            energy_shield: well_known_stats.energy_shield,
            ward: well_known_stats.ward,
            armour_and_evasion: well_known_stats.armour_and_evasion,
            evasion_and_es: find_stat_in(&stat_names, "EvasionAndEnergyShield"),
            armour_and_es: find_stat_in(&stat_names, "ArmourAndEnergyShield"),
            defences: find_stat_in(&stat_names, "Defences"),
            block_chance: well_known_stats.block_chance,
            spirit: well_known_stats.spirit,
            movement_speed: find_stat_in(&stat_names, "MovementSpeed"),
            shield_armour: find_stat_in(&stat_names, "ShieldArmour"),
            shield_evasion: find_stat_in(&stat_names, "ShieldEvasion"),
            shield_es: find_stat_in(&stat_names, "ShieldEnergyShield"),
        };

        let mut stat_index: Vec<(String, u16)> = stat_names
            .iter()
            .enumerate()
            .filter_map(|(i, s)| {
                if i < STAT_UNSET as usize {
                    Some((to_ascii_lower(s), i as u16))
                } else {
                    None
                }
            })
            .collect();
        stat_index.sort_by(|a, b| a.0.cmp(&b.0));

        let mut cond_index: Vec<(String, u32)> = cond_names
            .iter()
            .enumerate()
            .map(|(i, s)| (to_ascii_lower(s), i as u32))
            .collect();
        cond_index.sort_by(|a, b| a.0.cmp(&b.0));

        let mut mult_index: Vec<(String, u32)> = mult_names
            .iter()
            .enumerate()
            .map(|(i, s)| (to_ascii_lower(s), i as u32))
            .collect();
        mult_index.sort_by(|a, b| a.0.cmp(&b.0));

        let ctx_ids = CommonContextIds {
            cond_buffed: lookup_ci_u32(&cond_index, "Buffed"),
            cond_combat: lookup_ci_u32(&cond_index, "Combat"),
            cond_effective: lookup_ci_u32(&cond_index, "Effective"),
            cond_mh_attack: lookup_ci_u32(&cond_index, "MainHandAttack"),
            cond_oh_attack: lookup_ci_u32(&cond_index, "OffHandAttack"),
            cond_weapon_set1: lookup_ci_u32(&cond_index, "WeaponSet1"),
            cond_using_shield: lookup_ci_u32(&cond_index, "UsingShield"),
            cond_dual_wielding: lookup_ci_u32(&cond_index, "DualWielding"),
            cond_unique: lookup_ci_u32(&cond_index, "Unique"),
            cond_rare_or_unique: lookup_ci_u32(&cond_index, "RareOrUnique"),
            cond_pinnacle_boss: lookup_ci_u32(&cond_index, "PinnacleBoss"),
            cond_been_hit_recently: lookup_ci_u32(&cond_index, "BeenHitRecently"),
            cond_deflected_recently: lookup_ci_u32(&cond_index, "DeflectedRecently"),
            cond_before_detonation: lookup_ci_u32(&cond_index, "BeforeDetonation"),
            stat_cond_before_detonation: lookup_ci_u16(&stat_index, "Condition:BeforeDetonation")
                .unwrap_or(poe2_moddb::STAT_UNSET),
            mult_level: lookup_ci_u32(&mult_index, "Level"),
            mult_allocated_notable: lookup_ci_u32(&mult_index, "AllocatedNotable"),
            mult_enemy_power: lookup_ci_u32(&mult_index, "EnemyPower"),
            mult_support_count: lookup_ci_u32(&mult_index, "SupportCount"),
            mult_curr_life_pct: lookup_ci_u32(&mult_index, "CurrentLifePercentage"),
            mult_curr_mana_pct: lookup_ci_u32(&mult_index, "CurrentManaPercentage"),
            mult_curr_es_pct: lookup_ci_u32(&mult_index, "CurrentEnergyShield"),
        };

        let get_s = |id: u32| -> &str {
            strings
                .get(id as usize)
                .map(|s| s.as_str())
                .unwrap_or("")
        };

        let mut node_name_index: Vec<(String, u32)> = Vec::with_capacity(nodes.len());
        for n in &nodes {
            let nm = get_s(n.name_str_id);
            if !nm.is_empty() && (n.is_notable() || n.is_keystone()) {
                node_name_index.push((to_ascii_lower(nm), n.node_id));
            }
        }
        node_name_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));

        let mut gem_id_index: Vec<(String, u32)> = Vec::with_capacity(gems.len());
        let mut gem_granted_index: Vec<(String, u32)> = Vec::with_capacity(gems.len());
        let mut gem_name_index: Vec<(String, u32)> = Vec::with_capacity(gems.len());
        for (i, g) in gems.iter().enumerate() {
            let idx = i as u32;
            gem_id_index.push((to_ascii_lower(get_s(g.gem_id_str_id)), idx));
            gem_granted_index.push((to_ascii_lower(get_s(g.granted_id_str_id)), idx));
            gem_name_index.push((to_ascii_lower(get_s(g.name_str_id)), idx));
        }
        gem_id_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
        gem_granted_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
        gem_name_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));

        let mut unique_name_index: Vec<(String, u32)> = Vec::with_capacity(uniques.len());
        let mut unique_title_index: Vec<(String, u32)> = Vec::with_capacity(uniques.len());
        for (i, u) in uniques.iter().enumerate() {
            let idx = i as u32;
            unique_name_index.push((to_ascii_lower(get_s(u.name_str_id)), idx));
            unique_title_index.push((to_ascii_lower(get_s(u.title_str_id)), idx));
        }
        unique_name_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
        unique_title_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));

        let mut base_id_index: Vec<(String, u32)> = Vec::with_capacity(bases.len());
        let mut base_name_index: Vec<(String, u32)> = Vec::with_capacity(bases.len());
        for (i, b) in bases.iter().enumerate() {
            let idx = i as u32;
            base_id_index.push((to_ascii_lower(get_s(b.base_id_str_id)), idx));
            base_name_index.push((to_ascii_lower(get_s(b.name_str_id)), idx));
        }
        base_id_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
        base_name_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));

        let mut rune_index: Vec<(String, u32)> = Vec::with_capacity(runes.len());
        for (i, r) in runes.iter().enumerate() {
            let mut key = to_ascii_lower(get_s(r.name_str_id));
            key.push('\0');
            key.push_str(&to_ascii_lower(get_s(r.slot_cat_str_id)));
            rune_index.push((key, i as u32));
        }
        rune_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));

        let mut affix_id_index: Vec<(String, u32)> = Vec::with_capacity(affixes.len());
        let mut affix_tmpl_index: Vec<(String, u32)> = Vec::with_capacity(affixes.len());
        for (i, a) in affixes.iter().enumerate() {
            let idx = i as u32;
            affix_id_index.push((to_ascii_lower(get_s(a.affix_id_str_id)), idx));
            affix_tmpl_index.push((to_ascii_lower(get_s(a.template_str_id)), idx));
        }
        affix_id_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
        affix_tmpl_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));

        let mut minion_key_index: Vec<(String, u32)> = Vec::with_capacity(minions.len());
        let mut minion_name_index: Vec<(String, u32)> = Vec::with_capacity(minions.len());
        for (i, m) in minions.iter().enumerate() {
            let idx = i as u32;
            minion_key_index.push((to_ascii_lower(get_s(m.key_str_id)), idx));
            minion_name_index.push((to_ascii_lower(get_s(m.name_str_id)), idx));
        }
        minion_key_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
        minion_name_index.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));

        // Resolve `Multiplier:<Stem>MaxStages` stats -> `<Stem>Stage` multiplier IDs (e.g. FlameblastStage).
        let mut stage_max_stats: Vec<(u16, Option<u32>)> = Vec::new();
        for (sid, sname) in stat_names.iter().enumerate() {
            if let Some(rest) = sname.strip_prefix("Multiplier:") {
                if let Some(stem) = rest.strip_suffix("MaxStages") {
                    let mut stage_key = String::from(stem);
                    stage_key.push_str("Stage");
                    let mult_id = lookup_ci_u32(&mult_index, &stage_key);
                    stage_max_stats.push((sid as u16, mult_id));
                }
            }
        }

        Ok(Self {
            version,
            tree_hash,
            pob_commit_hash,
            tree_version,
            pob_version,
            strings,
            stat_names,
            cond_names,
            mult_names,
            sflg_names,
            source_names,
            mods,
            tags,
            var_lists,
            ramps,
            skill_level_bonuses,
            constants,
            classes,
            nodes,
            attr_options,
            gems,
            gem_levels,
            skill_types,
            bases,
            uniques,
            runes,
            affixes,
            minion_tables,
            minions,
            minion_levels,
            gem_minion_info,
            well_known_stats,
            extra_stats,
            local_stats,
            ctx_ids,
            stage_max_stats,
            stat_index,
            cond_index,
            mult_index,
            node_name_index,
            gem_id_index,
            gem_granted_index,
            gem_name_index,
            unique_name_index,
            unique_title_index,
            base_id_index,
            base_name_index,
            rune_index,
            affix_id_index,
            affix_tmpl_index,
            minion_key_index,
            minion_name_index,
        })
    }

    #[inline]
    pub fn info(&self) -> PatchDataInfo {
        PatchDataInfo {
            version: self.version,
            tree_hash: self.tree_hash,
            pob_commit_hash: self.pob_commit_hash,
            tree_version: self.tree_version.clone(),
            pob_version: self.pob_version.clone(),
            num_strings: self.strings.len() as u32,
            num_stats: self.stat_names.len() as u32,
            num_conds: self.cond_names.len() as u32,
            num_mults: self.mult_names.len() as u32,
            num_mods: self.mods.len() as u32,
            num_tags: self.tags.len() as u32,
            num_classes: self.classes.len() as u32,
            num_nodes: self.nodes.len() as u32,
            num_gems: self.gems.len() as u32,
            num_gem_levels: self.gem_levels.len() as u32,
            num_bases: self.bases.len() as u32,
            num_uniques: self.uniques.len() as u32,
            num_runes: self.runes.len() as u32,
            num_affixes: self.affixes.len() as u32,
            num_skill_level_bonuses: self.skill_level_bonuses.len() as u32,
            num_minions: self.minions.len() as u32,
        }
    }

    #[inline(always)]
    pub fn str_by_id(&self, id: u32) -> &str {
        self.strings
            .get(id as usize)
            .map(|s| s.as_str())
            .unwrap_or("")
    }

    #[inline(always)]
    pub fn mod_slice(&self, start: u32, len: u16) -> &[Mod] {
        let s = start as usize;
        let e = s.saturating_add(len as usize);
        if len == 0 || e > self.mods.len() {
            &[]
        } else {
            &self.mods[s..e]
        }
    }

    #[inline(always)]
    pub fn mod_slice_u32(&self, start: u32, len: u32) -> &[Mod] {
        let s = start as usize;
        let e = s.saturating_add(len as usize);
        if len == 0 || e > self.mods.len() {
            &[]
        } else {
            &self.mods[s..e]
        }
    }

    #[inline(always)]
    pub fn slvl_slice(&self, start: u32, len: u16) -> &[SkillLevelBonus] {
        let s = start as usize;
        let e = s.saturating_add(len as usize);
        if len == 0 || e > self.skill_level_bonuses.len() {
            &[]
        } else {
            &self.skill_level_bonuses[s..e]
        }
    }

    #[inline]
    pub fn find_class(&self, class_id: u32) -> Option<&PatchClass> {
        self.classes
            .binary_search_by_key(&class_id, |c| c.class_id)
            .ok()
            .map(|i| &self.classes[i])
    }

    #[inline]
    pub fn find_node(&self, node_id: u32) -> Option<&PatchPassiveNode> {
        self.nodes
            .binary_search_by_key(&node_id, |n| n.node_id)
            .ok()
            .map(|i| &self.nodes[i])
    }

    #[inline]
    pub fn find_node_id_by_name(&self, name: &str) -> Option<u32> {
        lookup_ci_u32(&self.node_name_index, name)
    }

    #[inline]
    pub fn find_stat_id(&self, name: &str) -> Option<u16> {
        lookup_ci_u16(&self.stat_index, name)
    }

    #[inline]
    pub fn find_cond_id(&self, name: &str) -> Option<u32> {
        lookup_ci_u32(&self.cond_index, name)
    }

    #[inline]
    pub fn find_mult_id(&self, name: &str) -> Option<u32> {
        lookup_ci_u32(&self.mult_index, name)
    }

    pub fn find_gem(&self, key: &str) -> Option<(u32, &PatchGem)> {
        let idx = lookup_ci_u32(&self.gem_id_index, key)
            .or_else(|| lookup_ci_u32(&self.gem_granted_index, key))
            .or_else(|| {
                // Prefer gems with gem_id starting with "Metadata/Items/Gems/" over granted duplicates
                let lk = to_ascii_lower(key);
                let pos = self.gem_name_index.partition_point(|(k, _)| k.as_str() < lk.as_str());
                let mut best: Option<u32> = None;
                for (k, gid) in &self.gem_name_index[pos..] {
                    if k != &lk {
                        break;
                    }
                    let id_s = self.str_by_id(self.gems[*gid as usize].gem_id_str_id);
                    if id_s.starts_with("Metadata/") {
                        return Some(*gid);
                    }
                    if best.is_none() {
                        best = Some(*gid);
                    }
                }
                best
            })?;
        Some((idx, &self.gems[idx as usize]))
    }

    pub fn find_unique(&self, name: &str) -> Option<(u32, &PatchUnique)> {
        let idx = lookup_ci_u32(&self.unique_name_index, name)
            .or_else(|| lookup_ci_u32(&self.unique_title_index, name))?;
        Some((idx, &self.uniques[idx as usize]))
    }

    pub fn find_base(&self, key: &str) -> Option<(u32, &PatchBaseItem)> {
        let idx = lookup_ci_u32(&self.base_id_index, key)
            .or_else(|| lookup_ci_u32(&self.base_name_index, key))?;
        Some((idx, &self.bases[idx as usize]))
    }

    pub fn find_rune(&self, name: &str, slot_cat: &str) -> Option<(u32, &PatchRune)> {
        let try_key = |cat: &str| -> Option<u32> {
            let mut k = to_ascii_lower(name);
            k.push('\0');
            k.push_str(&to_ascii_lower(cat));
            self.rune_index
                .binary_search_by(|(rk, _)| rk.as_str().cmp(k.as_str()))
                .ok()
                .map(|p| self.rune_index[p].1)
        };
        let idx = try_key(slot_cat)
            .or_else(|| {
                // Fallback from specific armour/weapon slot name to broad category
                let lc = to_ascii_lower(slot_cat);
                if matches!(
                    lc.as_str(),
                    "helmet" | "body armour" | "gloves" | "boots" | "shield" | "focus" | "buckler"
                ) {
                    try_key("armour")
                } else if matches!(lc.as_str(), "wand" | "staff" | "sceptre") {
                    try_key("caster").or_else(|| try_key("weapon"))
                } else {
                    try_key("weapon").or_else(|| try_key("armour"))
                }
            })?;
        Some((idx, &self.runes[idx as usize]))
    }

    pub fn find_affix_by_id(&self, id: &str) -> Option<(u32, &PatchAffix)> {
        let idx = lookup_ci_u32(&self.affix_id_index, id)?;
        Some((idx, &self.affixes[idx as usize]))
    }

    /// Look up a minion by exact key (e.g. `"RaisedSkeletonFrostMage"`, `"RavenousSwarm"`,
    /// `"Metadata/Monsters/..."`) or display name (e.g. `"Skeletal Frost Mage"`), case-insensitive.
    pub fn find_minion(&self, key: &str) -> Option<(u32, &PatchMinion)> {
        let idx = lookup_ci_u32(&self.minion_key_index, key)
            .or_else(|| lookup_ci_u32(&self.minion_name_index, key))?;
        Some((idx, &self.minions[idx as usize]))
    }

    /// Match a normalized `#`-template line against `AFFX`, preferring affixes matching
    /// `slot_hint` (`1=weapon`, `2=armour`, `0=any/global`).
    pub fn find_affix_by_template(&self, tmpl: &str, slot_hint: u8) -> Option<(u32, &PatchAffix)> {
        let lk = to_ascii_lower(tmpl);
        let start = self
            .affix_tmpl_index
            .partition_point(|(k, _)| k.as_str() < lk.as_str());
        let mut best: Option<(i32, u32)> = None;
        for (k, idx) in &self.affix_tmpl_index[start..] {
            if k != &lk {
                break;
            }
            let a = &self.affixes[*idx as usize];
            if a.mod_len == 0 && a.slvl_len == 0 {
                continue;
            }
            let mut score = 0i32;
            if a.mid_val0.abs() > 1e-6 {
                score += 4;
            }
            if slot_hint == 1 && (a.flags & AFFIX_FLAG_LOCAL_WEAPON) != 0 {
                score += 10;
            } else if slot_hint == 2 && (a.flags & AFFIX_FLAG_LOCAL_ARMOUR) != 0 {
                score += 10;
            } else if slot_hint == 0
                && (a.flags & (AFFIX_FLAG_LOCAL_WEAPON | AFFIX_FLAG_LOCAL_ARMOUR)) == 0
            {
                score += 5;
            }
            // Prefer higher tier (higher mid_val0) to reduce float scaling error
            score += (a.req_level as i32) / 20;
            if best.map_or(true, |(bs, _)| score > bs) {
                best = Some((score, *idx));
            }
        }
        best.map(|(_, i)| (i, &self.affixes[i as usize]))
    }
}
