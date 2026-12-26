//! Phase 6A C-ABI exports for `poe2_patchdata`:
//! - `poe2_patchdata_load` / `poe2_patchdata_free` / `poe2_patchdata_info`
//! - `poe2_patchdata_lookup_*` (O(log N) lookup of gems, uniques, bases, runes, affixes, conds, mults, stats)
//! - `poe2_patchdata_assemble_and_calc_batch` (multi-threaded zero-Lua assembly + `poe2_calcs` + direct 40-float GPU combat struct packing!)

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;
use std::sync::atomic::{AtomicUsize, Ordering};

use poe2_patchdata::{
    fill_gpu_combat_params, AffixInstance, AssemblyScratch, BuildAssemblyRequest, BuildItemSpec,
    ExtraSkillGroupReq, GpuBossProfile, PatchData, SkillLevelBonus,
};

use crate::resolve_threads;

pub struct PatchDataHandle {
    pub data: PatchData,
}

#[repr(C)]
#[derive(Copy, Clone, Debug)]
pub struct CPatchDataInfo {
    pub version: u32,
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
    pub _pad_info: u32,
    pub tree_hash: u64,
    pub pob_commit_hash: u64,
    pub tree_version: [u8; 32],
    pub pob_version: [u8; 64],
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CAffixInst {
    pub affix_idx: u32,
    pub has_values: u8,
    pub _pad: [u8; 3],
    pub val0: f64,
    pub val1: f64,
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CSkillLevelBonus {
    pub tag_mask: u32,
    pub delta: i16,
    pub _pad: u16,
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CBuildItem {
    pub slot: u8,
    pub quality: u8,
    pub _pad: u16,
    pub unique_idx: u32,
    pub base_idx: u32,
    pub affix_start: u32,
    pub affix_len: u32,
    pub rune_start: u32,
    pub rune_len: u32,
    pub slvl_start: u32,
    pub slvl_len: u32,
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CExtraSkillGroup {
    pub gem_idx: u32,
    pub gem_level: u8,
    pub gem_quality: u8,
    /// `bit0 = unsupported_exotic`
    pub flags: u16,
    pub minion_idx: u32,
    pub active_count: u32,
    pub support_start: u32,
    pub support_len: u32,
}

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CBuildReq {
    pub class_id: u32,
    pub character_level: u32,
    pub enemy_level: u32,
    /// `bit0 = enemy_is_pinnacle`, `bit1 = include_default_quests`
    pub flags: u32,
    pub resistance_penalty: f64,
    pub main_gem_idx: u32,
    pub main_gem_level: u8,
    pub main_gem_quality: u8,
    pub _pad: u16,
    pub node_start: u32,
    pub node_len: u32,
    pub attr_start: u32,
    pub attr_len: u32,
    pub item_start: u32,
    pub item_len: u32,
    pub support_start: u32,
    pub support_len: u32,
    pub cond_start: u32,
    pub cond_len: u32,
    pub enemy_cond_start: u32,
    pub enemy_cond_len: u32,
    pub mult_start: u32,
    pub mult_len: u32,
    /// Explicit minion index (`u32::MAX` = gem default, `u32::MAX - 1` = unresolved exotic spectre).
    pub main_minion_idx: u32,
    /// Explicit active skill / minion count (`0` = auto).
    pub main_active_count: u32,
    pub extra_group_start: u32,
    pub extra_group_len: u32,
}

#[repr(C)]
#[derive(Copy, Clone, Debug)]
pub struct CGpuBossProfile {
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

#[repr(C)]
#[derive(Copy, Clone, Debug, Default)]
pub struct CBuildCalcOut {
    pub ok: i32,
    pub oracle_reasons: u32,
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
    pub evade_chance: f64,
    pub deflect_chance: f64,
    pub block_chance: f64,
    pub spell_block_chance: f64,
    pub resist: [f64; 5],
    pub max_hit: [f64; 5],
    pub total_ehp: f64,
    pub speed: f64,
    pub hit_speed: f64,
    pub crit_chance: f64,
    pub crit_multiplier: f64,
    pub accuracy: f64,
    pub hit_chance: f64,
    pub average_hit: f64,
    pub average_damage: f64,
    pub total_dps: f64,
    pub total_dot_dps: f64,
    pub combined_dps: f64,
    pub full_dps: f64,
    pub effective_dps: f64,
    pub minion_life: f64,
    pub life_regen: f64,
    pub mana_regen: f64,
    pub es_regen: f64,
    pub mana_cost: f64,
    /// `bit0 = chaos_inoculation`, `bit1 = blood_magic`, `bit2 = iron_reflexes`, `bit3 = mom`, `bit4 = needs_oracle`
    pub bool_flags: u32,
    pub minion_active_count: u32,
}

fn copy_c_str_bytes(dst: &mut [u8], src: &str) {
    dst.fill(0);
    let n = src.len().min(dst.len().saturating_sub(1));
    dst[..n].copy_from_slice(&src.as_bytes()[..n]);
}

unsafe fn slice_utf8<'a>(ptr: *const u8, len: usize) -> Option<&'a str> {
    if ptr.is_null() {
        return None;
    }
    std::str::from_utf8(slice::from_raw_parts(ptr, len)).ok()
}

#[no_mangle]
pub extern "C" fn poe2_patchdata_struct_sizes(out7: *mut u32) -> i32 {
    if out7.is_null() {
        return -1;
    }
    unsafe {
        let s = slice::from_raw_parts_mut(out7, 7);
        s[0] = std::mem::size_of::<CPatchDataInfo>() as u32;
        s[1] = std::mem::size_of::<CAffixInst>() as u32;
        s[2] = std::mem::size_of::<CSkillLevelBonus>() as u32;
        s[3] = std::mem::size_of::<CBuildItem>() as u32;
        s[4] = std::mem::size_of::<CBuildReq>() as u32;
        s[5] = std::mem::size_of::<CGpuBossProfile>() as u32;
        s[6] = std::mem::size_of::<CBuildCalcOut>() as u32;
    }
    0
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_load(
    bytes: *const u8,
    len: usize,
) -> *mut PatchDataHandle {
    catch_unwind(AssertUnwindSafe(|| {
        if bytes.is_null() || len == 0 {
            return std::ptr::null_mut();
        }
        let raw = slice::from_raw_parts(bytes, len);
        match PatchData::from_bytes(raw) {
            Ok(data) => Box::into_raw(Box::new(PatchDataHandle { data })),
            Err(_) => std::ptr::null_mut(),
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_free(handle: *mut PatchDataHandle) {
    if !handle.is_null() {
        let _ = Box::from_raw(handle);
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_info(
    handle: *const PatchDataHandle,
    out_info: *mut CPatchDataInfo,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        if handle.is_null() || out_info.is_null() {
            return -1;
        }
        let info = (*handle).data.info();
        let mut tv = [0u8; 32];
        let mut pv = [0u8; 64];
        copy_c_str_bytes(&mut tv, &info.tree_version);
        copy_c_str_bytes(&mut pv, &info.pob_version);
        *out_info = CPatchDataInfo {
            version: info.version,
            num_strings: info.num_strings,
            num_stats: info.num_stats,
            num_conds: info.num_conds,
            num_mults: info.num_mults,
            num_mods: info.num_mods,
            num_tags: info.num_tags,
            num_classes: info.num_classes,
            num_nodes: info.num_nodes,
            num_gems: info.num_gems,
            num_gem_levels: info.num_gem_levels,
            num_bases: info.num_bases,
            num_uniques: info.num_uniques,
            num_runes: info.num_runes,
            num_affixes: info.num_affixes,
            num_skill_level_bonuses: info.num_skill_level_bonuses,
            num_minions: info.num_minions,
            _pad_info: 0,
            tree_hash: info.tree_hash,
            pob_commit_hash: info.pob_commit_hash,
            tree_version: tv,
            pob_version: pv,
        };
        0
    }))
    .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_gem(
    handle: *const PatchDataHandle,
    key_ptr: *const u8,
    key_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(key_ptr, key_len).and_then(|s| (*handle).data.find_gem(s)) {
        Some((idx, _)) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_unique(
    handle: *const PatchDataHandle,
    name_ptr: *const u8,
    name_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(name_ptr, name_len).and_then(|s| (*handle).data.find_unique(s)) {
        Some((idx, _)) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_base(
    handle: *const PatchDataHandle,
    name_ptr: *const u8,
    name_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(name_ptr, name_len).and_then(|s| (*handle).data.find_base(s)) {
        Some((idx, _)) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_rune(
    handle: *const PatchDataHandle,
    name_ptr: *const u8,
    name_len: usize,
    slot_ptr: *const u8,
    slot_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    let Some(name) = slice_utf8(name_ptr, name_len) else {
        return -1;
    };
    let slot = slice_utf8(slot_ptr, slot_len).unwrap_or("");
    match (*handle).data.find_rune(name, slot) {
        Some((idx, _)) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_affix_id(
    handle: *const PatchDataHandle,
    id_ptr: *const u8,
    id_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(id_ptr, id_len).and_then(|s| (*handle).data.find_affix_by_id(s)) {
        Some((idx, _)) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_affix_template(
    handle: *const PatchDataHandle,
    tmpl_ptr: *const u8,
    tmpl_len: usize,
    slot_hint: u8,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(tmpl_ptr, tmpl_len)
        .and_then(|s| (*handle).data.find_affix_by_template(s, slot_hint))
    {
        Some((idx, _)) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_cond(
    handle: *const PatchDataHandle,
    name_ptr: *const u8,
    name_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(name_ptr, name_len).and_then(|s| (*handle).data.find_cond_id(s)) {
        Some(idx) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_mult(
    handle: *const PatchDataHandle,
    name_ptr: *const u8,
    name_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(name_ptr, name_len).and_then(|s| (*handle).data.find_mult_id(s)) {
        Some(idx) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_stat(
    handle: *const PatchDataHandle,
    name_ptr: *const u8,
    name_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(name_ptr, name_len).and_then(|s| (*handle).data.find_stat_id(s)) {
        Some(idx) => idx as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_node_by_name(
    handle: *const PatchDataHandle,
    name_ptr: *const u8,
    name_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(name_ptr, name_len).and_then(|s| (*handle).data.find_node_id_by_name(s)) {
        Some(nid) => nid as i32,
        None => -1,
    }
}

#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_lookup_minion(
    handle: *const PatchDataHandle,
    key_ptr: *const u8,
    key_len: usize,
) -> i32 {
    if handle.is_null() {
        return -1;
    }
    match slice_utf8(key_ptr, key_len).and_then(|s| (*handle).data.find_minion(s)) {
        Some((idx, _)) => idx as i32,
        None => -1,
    }
}

/// Shared flat-slice decoder reused by both `poe2_patchdata_assemble_and_calc_batch` and `funnel_ffi`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn decode_c_build_req(
    cb: &CBuildReq,
    nodes: &[u32],
    attr_nids: &[u32],
    attr_ch: &[u8],
    items: &[CBuildItem],
    affixes: &[CAffixInst],
    runes: &[u32],
    slvls: &[CSkillLevelBonus],
    supports: &[u32],
    conds: &[u32],
    econds: &[u32],
    mult_ids: &[u32],
    mult_vals: &[f64],
    extra_groups: &[CExtraSkillGroup],
    req_buf: &mut BuildAssemblyRequest,
) {
    req_buf.class_id = cb.class_id;
    req_buf.character_level = cb.character_level;
    req_buf.enemy_level = cb.enemy_level;
    req_buf.enemy_is_pinnacle = (cb.flags & 1) != 0;
    req_buf.include_default_quests = (cb.flags & 2) != 0;
    req_buf.resistance_penalty = cb.resistance_penalty;
    req_buf.main_gem_idx = cb.main_gem_idx;
    req_buf.main_gem_level = cb.main_gem_level;
    req_buf.main_gem_quality = cb.main_gem_quality;
    req_buf.main_minion_idx = cb.main_minion_idx;
    req_buf.main_active_count = cb.main_active_count;

    req_buf.allocated_nodes.clear();
    let ns = cb.node_start as usize;
    let ne = ns.saturating_add(cb.node_len as usize).min(nodes.len());
    if ns < ne {
        req_buf.allocated_nodes.extend_from_slice(&nodes[ns..ne]);
    }

    req_buf.attribute_choices.clear();
    let as_ = cb.attr_start as usize;
    let ae = as_
        .saturating_add(cb.attr_len as usize)
        .min(attr_nids.len().min(attr_ch.len()));
    for idx in as_..ae {
        req_buf.attribute_choices.push((attr_nids[idx], attr_ch[idx]));
    }

    req_buf.items.clear();
    let is_ = cb.item_start as usize;
    let ie = is_.saturating_add(cb.item_len as usize).min(items.len());
    for ci in &items[is_..ie] {
        req_buf.items.push(decode_c_item(ci, affixes, runes, slvls));
    }

    req_buf.support_gem_idxs.clear();
    let ss = cb.support_start as usize;
    let se = ss.saturating_add(cb.support_len as usize).min(supports.len());
    if ss < se {
        req_buf.support_gem_idxs.extend_from_slice(&supports[ss..se]);
    }

    req_buf.active_conditions.clear();
    let cs = cb.cond_start as usize;
    let ce = cs.saturating_add(cb.cond_len as usize).min(conds.len());
    if cs < ce {
        req_buf.active_conditions.extend_from_slice(&conds[cs..ce]);
    }

    req_buf.active_enemy_conditions.clear();
    let ecs = cb.enemy_cond_start as usize;
    let ece = ecs
        .saturating_add(cb.enemy_cond_len as usize)
        .min(econds.len());
    if ecs < ece {
        req_buf
            .active_enemy_conditions
            .extend_from_slice(&econds[ecs..ece]);
    }

    req_buf.active_multipliers.clear();
    let ms = cb.mult_start as usize;
    let me = ms
        .saturating_add(cb.mult_len as usize)
        .min(mult_ids.len().min(mult_vals.len()));
    for idx in ms..me {
        req_buf
            .active_multipliers
            .push((mult_ids[idx], mult_vals[idx]));
    }

    req_buf.extra_full_dps_groups.clear();
    let egs = cb.extra_group_start as usize;
    let ege = egs
        .saturating_add(cb.extra_group_len as usize)
        .min(extra_groups.len());
    for cg in &extra_groups[egs..ege] {
        let gss = cg.support_start as usize;
        let gse = gss.saturating_add(cg.support_len as usize).min(supports.len());
        let gsups = if gss < gse {
            supports[gss..gse].to_vec()
        } else {
            Vec::new()
        };
        req_buf.extra_full_dps_groups.push(ExtraSkillGroupReq {
            gem_idx: cg.gem_idx,
            gem_level: cg.gem_level,
            gem_quality: cg.gem_quality,
            support_gem_idxs: gsups,
            minion_idx: cg.minion_idx,
            active_count: cg.active_count,
            unsupported_exotic: (cg.flags & 1) != 0,
        });
    }
}

pub(crate) fn decode_c_item(
    ci: &CBuildItem,
    affixes: &[CAffixInst],
    runes: &[u32],
    slvls: &[CSkillLevelBonus],
) -> BuildItemSpec {
    let afs = ci.affix_start as usize;
    let afe = afs.saturating_add(ci.affix_len as usize).min(affixes.len());
    let mut item_affs = Vec::with_capacity(afe.saturating_sub(afs));
    for ca in &affixes[afs..afe] {
        item_affs.push(AffixInstance {
            affix_idx: ca.affix_idx,
            has_values: ca.has_values,
            val0: ca.val0,
            val1: ca.val1,
        });
    }
    let rns = ci.rune_start as usize;
    let rne = rns.saturating_add(ci.rune_len as usize).min(runes.len());
    let item_runes = if rns < rne {
        runes[rns..rne].to_vec()
    } else {
        Vec::new()
    };
    let sls = ci.slvl_start as usize;
    let sle = sls.saturating_add(ci.slvl_len as usize).min(slvls.len());
    let mut item_slvls = Vec::with_capacity(sle.saturating_sub(sls));
    for cs in &slvls[sls..sle] {
        item_slvls.push(SkillLevelBonus {
            tag_mask: cs.tag_mask,
            delta: cs.delta,
        });
    }
    BuildItemSpec {
        slot: ci.slot,
        quality: ci.quality,
        unique_idx: ci.unique_idx,
        base_idx: ci.base_idx,
        affixes: item_affs,
        runes: item_runes,
        extra_slvl_bonuses: item_slvls,
    }
}

/// Batch-assemble and evaluate `n_builds` completely in Rust across worker threads
/// (ZERO Lua calls!). Each worker thread reuses ONE pre-seeded `CalcEnv` + `AssemblyScratch`.
///
/// When `out_gpu_params_f32` is non-null, writes `40 * n_builds` `f32`s directly matching
/// `poe2_gpu::GpuCombatBuildParams` (`160 bytes` per build) ready for a single CUDA launch!
#[allow(clippy::too_many_arguments)]
#[no_mangle]
pub unsafe extern "C" fn poe2_patchdata_assemble_and_calc_batch(
    handle: *const PatchDataHandle,
    builds_ptr: *const CBuildReq,
    n_builds: u32,
    nodes_flat: *const u32,
    n_nodes_flat: u32,
    attr_node_ids_flat: *const u32,
    attr_choices_flat: *const u8,
    n_attrs_flat: u32,
    items_flat: *const CBuildItem,
    n_items_flat: u32,
    affixes_flat: *const CAffixInst,
    n_affixes_flat: u32,
    runes_flat: *const u32,
    n_runes_flat: u32,
    slvls_flat: *const CSkillLevelBonus,
    n_slvls_flat: u32,
    supports_flat: *const u32,
    n_supports_flat: u32,
    conds_flat: *const u32,
    n_conds_flat: u32,
    enemy_conds_flat: *const u32,
    n_enemy_conds_flat: u32,
    mult_ids_flat: *const u32,
    mult_vals_flat: *const f64,
    n_mults_flat: u32,
    extra_groups_flat: *const CExtraSkillGroup,
    n_extra_groups_flat: u32,
    boss_profile_opt: *const CGpuBossProfile,
    n_threads: u32,
    out_results: *mut CBuildCalcOut,
    out_gpu_params_f32: *mut f32,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let nb = n_builds as usize;
        if handle.is_null() || out_results.is_null() {
            return -1;
        }
        if nb == 0 {
            return 0;
        }
        if builds_ptr.is_null() {
            return -1;
        }

        let pd = &(*handle).data;
        let builds = slice::from_raw_parts(builds_ptr, nb);
        let nodes = if n_nodes_flat > 0 && !nodes_flat.is_null() {
            slice::from_raw_parts(nodes_flat, n_nodes_flat as usize)
        } else {
            &[]
        };
        let attr_nids = if n_attrs_flat > 0 && !attr_node_ids_flat.is_null() {
            slice::from_raw_parts(attr_node_ids_flat, n_attrs_flat as usize)
        } else {
            &[]
        };
        let attr_ch = if n_attrs_flat > 0 && !attr_choices_flat.is_null() {
            slice::from_raw_parts(attr_choices_flat, n_attrs_flat as usize)
        } else {
            &[]
        };
        let items = if n_items_flat > 0 && !items_flat.is_null() {
            slice::from_raw_parts(items_flat, n_items_flat as usize)
        } else {
            &[]
        };
        let affixes = if n_affixes_flat > 0 && !affixes_flat.is_null() {
            slice::from_raw_parts(affixes_flat, n_affixes_flat as usize)
        } else {
            &[]
        };
        let runes = if n_runes_flat > 0 && !runes_flat.is_null() {
            slice::from_raw_parts(runes_flat, n_runes_flat as usize)
        } else {
            &[]
        };
        let slvls = if n_slvls_flat > 0 && !slvls_flat.is_null() {
            slice::from_raw_parts(slvls_flat, n_slvls_flat as usize)
        } else {
            &[]
        };
        let supports = if n_supports_flat > 0 && !supports_flat.is_null() {
            slice::from_raw_parts(supports_flat, n_supports_flat as usize)
        } else {
            &[]
        };
        let conds = if n_conds_flat > 0 && !conds_flat.is_null() {
            slice::from_raw_parts(conds_flat, n_conds_flat as usize)
        } else {
            &[]
        };
        let econds = if n_enemy_conds_flat > 0 && !enemy_conds_flat.is_null() {
            slice::from_raw_parts(enemy_conds_flat, n_enemy_conds_flat as usize)
        } else {
            &[]
        };
        let mult_ids = if n_mults_flat > 0 && !mult_ids_flat.is_null() {
            slice::from_raw_parts(mult_ids_flat, n_mults_flat as usize)
        } else {
            &[]
        };
        let mult_vals = if n_mults_flat > 0 && !mult_vals_flat.is_null() {
            slice::from_raw_parts(mult_vals_flat, n_mults_flat as usize)
        } else {
            &[]
        };
        let extra_groups = if n_extra_groups_flat > 0 && !extra_groups_flat.is_null() {
            slice::from_raw_parts(extra_groups_flat, n_extra_groups_flat as usize)
        } else {
            &[]
        };

        let boss = if boss_profile_opt.is_null() {
            GpuBossProfile::default()
        } else {
            let bp = &*boss_profile_opt;
            GpuBossProfile {
                boss_hp: bp.boss_hp,
                timeout_s: bp.timeout_s,
                dt: bp.dt,
                boss_hit_interval: bp.boss_hit_interval,
                boss_slam_interval: bp.boss_slam_interval,
                hit_phys: bp.hit_phys,
                hit_ele: bp.hit_ele,
                hit_chaos: bp.hit_chaos,
                slam_phys: bp.slam_phys,
                slam_ele: bp.slam_ele,
                slam_chaos: bp.slam_chaos,
                slam_dodge_p: bp.slam_dodge_p,
            }
        };

        let out_addr = out_results as usize;
        let gpu_addr = out_gpu_params_f32 as usize;
        let write_gpu = !out_gpu_params_f32.is_null();

        let eval_one = |i: usize,
                        env: &mut poe2_calcs::CalcEnv,
                        scratch: &mut AssemblyScratch,
                        req_buf: &mut BuildAssemblyRequest| {
            decode_c_build_req(
                &builds[i],
                nodes,
                attr_nids,
                attr_ch,
                items,
                affixes,
                runes,
                slvls,
                supports,
                conds,
                econds,
                mult_ids,
                mult_vals,
                extra_groups,
                req_buf,
            );

            let out_ptr = (out_addr as *mut CBuildCalcOut).add(i);
            match pd.assemble_and_calc(req_buf, env, scratch) {
                Ok(o) => {
                    let mut bf = 0u32;
                    if o.defence.pools.chaos_inoculation {
                        bf |= 1 << 0;
                    }
                    if o.defence.pools.blood_magic {
                        bf |= 1 << 1;
                    }
                    if o.defence.pools.iron_reflexes {
                        bf |= 1 << 2;
                    }
                    if o.defence.pools.mom_fraction > 0.0 {
                        bf |= 1 << 3;
                    }
                    if o.needs_oracle {
                        bf |= 1 << 4;
                    }
                    *out_ptr = CBuildCalcOut {
                        ok: 1,
                        oracle_reasons: o.oracle_reasons,
                        str_val: o.str_val,
                        dex_val: o.dex_val,
                        int_val: o.int_val,
                        req_str: o.req.req_str,
                        req_dex: o.req.req_dex,
                        req_int: o.req.req_int,
                        life: o.life,
                        mana: o.mana,
                        energy_shield: o.energy_shield,
                        ward: o.ward,
                        spirit: o.spirit,
                        spirit_unreserved: o.spirit_state.unreserved,
                        armour: o.armour,
                        evasion: o.evasion,
                        evade_chance: o.evade_chance,
                        deflect_chance: o.deflect_chance,
                        block_chance: o.block_chance,
                        spell_block_chance: o.spell_block_chance,
                        resist: o.resist,
                        max_hit: o.max_hit,
                        total_ehp: o.total_ehp,
                        speed: o.speed,
                        hit_speed: o.hit_speed,
                        crit_chance: o.crit_chance,
                        crit_multiplier: o.crit_multiplier,
                        accuracy: o.accuracy,
                        hit_chance: o.hit_chance,
                        average_hit: o.average_hit,
                        average_damage: o.average_damage,
                        total_dps: o.total_dps,
                        total_dot_dps: o.total_dot_dps,
                        combined_dps: o.combined_dps,
                        full_dps: o.full_dps,
                        effective_dps: o.effective_dps,
                        minion_life: o.minion_life,
                        life_regen: o.life_regen_recovery,
                        mana_regen: o.mana_regen_recovery,
                        es_regen: o.es_regen_recovery,
                        mana_cost: o.mana_cost,
                        bool_flags: bf,
                        minion_active_count: o.minion_active_count,
                    };
                    if write_gpu {
                        let gp = fill_gpu_combat_params(&o, &boss);
                        let gptr = (gpu_addr as *mut f32).add(i * 40);
                        slice::from_raw_parts_mut(gptr, 40).copy_from_slice(&gp);
                    }
                }
                Err(_) => {
                    *out_ptr = CBuildCalcOut::default();
                    if write_gpu {
                        let gptr = (gpu_addr as *mut f32).add(i * 40);
                        slice::from_raw_parts_mut(gptr, 40).fill(0.0);
                    }
                }
            }
        };

        // Single-threaded fast path for small batches (avoids thread-spawn overhead)
        let threads = resolve_threads(n_threads).min(nb);
        if threads <= 1 || nb < 16 {
            let mut env = pd.new_calc_env();
            let mut scratch = AssemblyScratch::with_capacity(pd.stat_names.len());
            let mut req_buf = BuildAssemblyRequest::default();
            for i in 0..nb {
                eval_one(i, &mut env, &mut scratch, &mut req_buf);
            }
            return nb as i32;
        }

        // Parallel chunked evaluation: each worker thread initializes ONE CalcEnv + Scratch!
        let next = AtomicUsize::new(0);
        let chunk = (nb / (threads * 4)).clamp(4, 32);
        std::thread::scope(|scope| {
            for _ in 0..threads {
                let next_ref = &next;
                let eval_ref = &eval_one;
                scope.spawn(move || {
                    let mut env = pd.new_calc_env();
                    let mut scratch = AssemblyScratch::with_capacity(pd.stat_names.len());
                    let mut req_buf = BuildAssemblyRequest::default();
                    loop {
                        let start = next_ref.fetch_add(chunk, Ordering::Relaxed);
                        if start >= nb {
                            break;
                        }
                        let end = (start + chunk).min(nb);
                        for i in start..end {
                            eval_ref(i, &mut env, &mut scratch, &mut req_buf);
                        }
                    }
                });
            }
        });

        nb as i32
    }))
    .unwrap_or(-1)
}
