//! Main entry points: `eval_delta` and `eval_deltas_batch` (reusing `DeltaScratch`).
//!
//! Structural guard checks trap every unsupported / keystone / jewel / conversion /
//! LIST / exotic-stat delta cleanly to `EvalStatus::NeedsOracle` with exact bitflags,
//! guaranteeing zero silent mis-scoring on PoE2 builds.

use crate::calc_defence::recompute_defence;
use crate::calc_offence::recompute_offence;
use crate::math_nostd::safe_log_ratio;
use crate::mod_db::{ModTag, ModType};
use crate::snapshot::{
    BuildSnapshot, CandidateDelta, DeltaEvalResult, DeltaScratch, EvalStatus, GuardFlags,
};

fn inspect_guards(snap: &BuildSnapshot, delta: &CandidateDelta) -> GuardFlags {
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
        } else if !snap.stats.is_modeled_stat(m.stat_id) {
            g.set(GuardFlags::EXOTIC_STAT);
        }
        if m.tag_len > 0 {
            let s = m.tag_off as usize;
            let e = s.saturating_add(m.tag_len as usize);
            if e > delta.add_tags.len() {
                g.set(GuardFlags::UNSUPPORTED_TAG);
            } else {
                for tag in &delta.add_tags[s..e] {
                    if matches!(tag, ModTag::Unsupported { .. }) {
                        g.set(GuardFlags::UNSUPPORTED_TAG);
                    }
                }
            }
        }
    }

    g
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

    let mut guards = inspect_guards(snap, delta);
    if !guards.is_empty() {
        return DeltaEvalResult::from_baseline(
            &snap.baseline,
            snap.skill_meta.use_full_dps,
            EvalStatus::NeedsOracle,
            guards,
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

    // Offence view: player_db + skill_db layer with active skill's exact flags & kw_flags.
    let off_base_view = snap
        .player_db
        .query(&snap.ctx)
        .with_extra_layer(&snap.skill_db);
    let off_delta_view = off_base_view.with_overlay(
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

    let b = &snap.baseline;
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
