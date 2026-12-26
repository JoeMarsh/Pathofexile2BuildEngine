//! Main entry points: `eval_delta` and `eval_deltas_batch` (reusing `DeltaScratch`).
//!
//! Structural guard checks trap every unsupported / keystone / jewel / conversion /
//! LIST / exotic-stat delta cleanly to `EvalStatus::NeedsOracle` with exact bitflags,
//! guaranteeing zero silent mis-scoring on PoE2 builds.

use crate::calc_defence::recompute_defence;
use crate::calc_offence::recompute_offence;
use crate::math_nostd::{f64_max, f64_min, safe_log_ratio};
use crate::mod_db::{EvalContext, ModDB, ModTag, ModType, STAT_UNSET};
use crate::snapshot::{
    BuildSnapshot, CandidateDelta, DeltaEvalResult, DeltaScratch, EvalStatus, GuardFlags,
};

fn db_has_nonzero_stat(db: &ModDB, stats: &[u16]) -> bool {
    for &sid in stats {
        if sid != STAT_UNSET && db.has_bucket(sid) {
            let (_, sl) = db.bucket_slice(sid);
            for m in sl {
                if m.value != 0.0 {
                    return true;
                }
            }
        }
    }
    false
}

fn db_has_tag_stat_dep(db: &ModDB, target_stats: &[u16]) -> bool {
    for tag in &db.tags {
        let sid = match *tag {
            ModTag::PerStat { stat_id, .. }
            | ModTag::PercentStat { stat_id, .. }
            | ModTag::StatThreshold { stat_id, .. } => stat_id,
            _ => continue,
        };
        if target_stats.contains(&sid) {
            return true;
        }
    }
    false
}

fn update_attr_stats(ctx: &mut EvalContext, snap: &BuildSnapshot, new_str: f64, new_dex: f64, new_int: f64) {
    let s = &snap.stats;
    let set_val = |v: &mut alloc::vec::Vec<f64>, sid: u16, val: f64| {
        if sid == STAT_UNSET {
            return;
        }
        let idx = sid as usize;
        if idx >= v.len() {
            v.resize(idx + 1, 0.0);
        }
        v[idx] = val;
    };
    set_val(&mut ctx.player_stats, s.str_stat, new_str);
    set_val(&mut ctx.player_stats, s.dex_stat, new_dex);
    set_val(&mut ctx.player_stats, s.int_stat, new_int);
    set_val(
        &mut ctx.player_stats,
        s.lowest_attribute,
        f64_min(f64_min(new_str, new_dex), new_int),
    );
    set_val(
        &mut ctx.player_stats,
        s.highest_attribute,
        f64_max(f64_max(new_str, new_dex), new_int),
    );
}

fn is_conditional_inert(snap: &BuildSnapshot, sid: u16) -> bool {
    let s = &snap.stats;
    if sid != STAT_UNSET && sid == s.light_radius {
        return !db_has_nonzero_stat(&snap.player_db, &s.light_radius_applies_any)
            && !db_has_nonzero_stat(&snap.skill_db, &s.light_radius_applies_any);
    }
    if sid != STAT_UNSET && sid == s.projectile_speed {
        return !db_has_nonzero_stat(&snap.player_db, &s.proj_speed_applies_any)
            && !db_has_nonzero_stat(&snap.skill_db, &s.proj_speed_applies_any);
    }
    false
}

fn inspect_guards(snap: &BuildSnapshot, delta: &CandidateDelta) -> (GuardFlags, bool) {
    let mut g = GuardFlags::NONE;
    if delta.touches_keystone {
        g.set(GuardFlags::KEYSTONE);
    }
    if delta.touches_jewel_socket {
        g.set(GuardFlags::JEWEL_SOCKET);
    }
    if delta.touches_weapon {
        g.set(GuardFlags::WEAPON_CHANGE);
    }
    if delta.touches_skill_grant {
        g.set(GuardFlags::SKILL_GRANT);
    }
    if delta.has_unsupported_parse {
        g.set(GuardFlags::UNSUPPORTED_MOD);
    }
    if snap.skill_meta.has_triggers_or_minions {
        g.set(GuardFlags::TRIGGER_OR_MINION);
    }
    let b = &snap.baseline;
    if b.total_dot_dps > b.total_dps * 0.5 && b.total_dot_dps > 1.0 && !delta.add_mods.is_empty() {
        g.set(GuardFlags::AILMENT_DOMINANT);
    }

    let mut touches_modeled = false;
    for m in &delta.add_mods {
        match m.kind() {
            ModType::Unsupported => {
                g.set(GuardFlags::UNSUPPORTED_MOD);
            }
            ModType::List => {
                g.set(GuardFlags::LIST_MOD);
            }
            ModType::Override => {
                g.set(GuardFlags::OVERRIDE_STRUCTURAL);
            }
            _ => {}
        }
        if snap.stats.is_structural_flag_stat(m.stat_id) {
            g.set(GuardFlags::OVERRIDE_STRUCTURAL);
        } else if snap.stats.is_conversion_stat(m.stat_id) {
            g.set(GuardFlags::CONVERSION);
        } else if snap.stats.is_modeled_stat(m.stat_id) {
            touches_modeled = true;
            // Multi-group FullDPS: even a flag-mismatched offensive mod can change a secondary group.
            if snap.skill_meta.use_full_dps
                && b.full_dps > b.combined_dps * 1.01
                && snap.stats.is_offence_stat(m.stat_id)
            {
                g.set(GuardFlags::UNSUPPORTED_MOD);
            }
        } else if !snap.stats.is_inert_stat(m.stat_id) && !is_conditional_inert(snap, m.stat_id) {
            g.set(GuardFlags::EXOTIC_STAT);
        }
        if m.tag_len > 0 {
            let s = m.tag_off as usize;
            let e = s.saturating_add(m.tag_len as usize);
            if e > delta.add_tags.len() {
                g.set(GuardFlags::UNSUPPORTED_TAG);
            } else {
                for tag in &delta.add_tags[s..e] {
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
                            actor: crate::mod_db::ActorKind::Unknown,
                            ..
                        }
                        | ModTag::Multiplier {
                            actor: crate::mod_db::ActorKind::Unknown,
                            ..
                        }
                        | ModTag::MultiplierThreshold {
                            actor: crate::mod_db::ActorKind::Unknown,
                            ..
                        } => g.set(GuardFlags::UNSUPPORTED_TAG),
                        _ => {}
                    }
                }
            }
        }
    }

    (g, touches_modeled)
}

/// Evaluate a single candidate delta against an immutable `BuildSnapshot`.
/// Zero clones of `player_db` / `skill_db` / `enemy_db`.
pub fn eval_delta(
    snap: &BuildSnapshot,
    delta: &CandidateDelta,
    scratch: &mut DeltaScratch,
) -> DeltaEvalResult {
    scratch.clear();

    // Fast path: empty no-op delta returns exact zeros (even on builds with triggers/minions).
    if delta.is_empty() {
        return DeltaEvalResult::from_baseline(
            &snap.baseline,
            snap.skill_meta.use_full_dps,
            EvalStatus::Exact,
            GuardFlags::NONE,
        );
    }

    let (mut guards, touches_modeled) = inspect_guards(snap, delta);
    if !guards.is_empty() {
        return DeltaEvalResult::from_baseline(
            &snap.baseline,
            snap.skill_meta.use_full_dps,
            EvalStatus::NeedsOracle,
            guards,
        );
    }

    // Fast path: all mods are verified strictly inert secondary stats -> exact zero delta.
    if !touches_modeled && delta.skip_base_indices.is_empty() && delta.skip_source_ids.is_empty() {
        return DeltaEvalResult::from_baseline(
            &snap.baseline,
            snap.skill_meta.use_full_dps,
            EvalStatus::Exact,
            GuardFlags::NONE,
        );
    }

    for m in &delta.add_mods {
        scratch.touched_stats.push(m.stat_id);
    }

    // Defence view: player_db only (unflagged global context, zero clone)
    let def_base_view = snap.player_db.query(&snap.ctx).with_flags(0, 0);
    let def_delta_view = def_base_view.with_overlay(
        &delta.add_mods,
        &delta.add_tags,
        &delta.add_var_lists,
        &delta.add_ramps,
        &delta.skip_base_indices,
        &delta.skip_source_ids,
    );

    let def = recompute_defence(snap, &def_base_view, &def_delta_view, &mut guards);
    if !guards.is_empty() {
        return DeltaEvalResult::from_baseline(
            &snap.baseline,
            snap.skill_meta.use_full_dps,
            EvalStatus::NeedsOracle,
            guards,
        );
    }

    // If attributes changed and base mods have PerStat/PercentStat/StatThreshold on attributes,
    // recompute offence using updated attribute values in a local EvalContext (fixes Martial Artistry!).
    let b = &snap.baseline;
    let attr_changed = def.str_val != b.str_val || def.dex_val != b.dex_val || def.int_val != b.int_val;
    if attr_changed
        && (db_has_tag_stat_dep(&snap.player_db, &[STAT_UNSET])
            || db_has_tag_stat_dep(&snap.skill_db, &[STAT_UNSET]))
    {
        // Unresolved PerStat/PercentStat/StatThreshold (e.g. `LowestAttribute` missing from statNames).
        guards.set(GuardFlags::UNSUPPORTED_TAG);
        return DeltaEvalResult::from_baseline(
            &snap.baseline,
            snap.skill_meta.use_full_dps,
            EvalStatus::NeedsOracle,
            guards,
        );
    }
    let attr_stats = [
        snap.stats.str_stat,
        snap.stats.dex_stat,
        snap.stats.int_stat,
        snap.stats.lowest_attribute,
        snap.stats.highest_attribute,
    ];
    let updated_ctx = if attr_changed
        && (db_has_tag_stat_dep(&snap.player_db, &attr_stats)
            || db_has_tag_stat_dep(&snap.skill_db, &attr_stats))
    {
        let mut c = snap.ctx.clone();
        update_attr_stats(&mut c, snap, def.str_val, def.dex_val, def.int_val);
        Some(c)
    } else {
        None
    };

    // Offence view: player_db + skill_db layer with active skill's exact flags & kw_flags.
    let off_base_view = snap
        .player_db
        .query(&snap.ctx)
        .with_extra_layer(&snap.skill_db);
    let off_delta_view = match updated_ctx.as_ref() {
        Some(c) => off_base_view.with_ctx(c),
        None => off_base_view,
    }
    .with_overlay(
        &delta.add_mods,
        &delta.add_tags,
        &delta.add_var_lists,
        &delta.add_ramps,
        &delta.skip_base_indices,
        &delta.skip_source_ids,
    );

    let off = recompute_offence(
        snap,
        &off_base_view,
        &off_delta_view,
        def.d_accuracy_from_dex,
        &mut guards,
    );
    if !guards.is_empty() {
        return DeltaEvalResult::from_baseline(
            &snap.baseline,
            snap.skill_meta.use_full_dps,
            EvalStatus::NeedsOracle,
            guards,
        );
    }

    let base_dps = b.primary_dps(snap.skill_meta.use_full_dps);
    let base_ehp = b.total_ehp;
    let base_phys = b.max_hit[0];
    let base_ele = b.ele_max_hit();
    let new_ele = def.max_hit[3].min(def.max_hit[2]).min(def.max_hit[1]);

    let metrics = [
        safe_log_ratio(off.primary_dps, base_dps),
        safe_log_ratio(def.total_ehp, base_ehp),
        safe_log_ratio(def.max_hit[0], base_phys),
        safe_log_ratio(new_ele, base_ele),
        def.spirit - b.spirit,
        def.mana_regen_recovery - b.mana_regen_recovery,
    ];

    DeltaEvalResult {
        status: EvalStatus::Exact,
        guard_reasons: GuardFlags::NONE,
        metrics,
        new_dps: off.primary_dps,
        new_ehp: def.total_ehp,
        new_phys_max_hit: def.max_hit[0],
        new_ele_max_hit: new_ele,
        new_chaos_max_hit: def.max_hit[4],
        new_spirit: def.spirit,
        new_mana_regen: def.mana_regen_recovery,
        new_life: def.life,
        new_mana: def.mana,
        new_es: def.energy_shield,
        new_armour: def.armour,
        new_evasion: def.evasion,
        new_crit_chance: off.crit_chance,
        new_crit_multiplier: off.crit_multiplier,
        new_speed: off.speed,
        new_hit_chance: off.hit_chance,
        new_resists: def.resist,
    }
}

/// Batch evaluator reusing a single `DeltaScratch` across all candidates.
pub fn eval_deltas_batch(
    snap: &BuildSnapshot,
    deltas: &[CandidateDelta],
    out: &mut [DeltaEvalResult],
    scratch: &mut DeltaScratch,
) {
    let n = deltas.len().min(out.len());
    for i in 0..n {
        out[i] = eval_delta(snap, &deltas[i], scratch);
    }
}
