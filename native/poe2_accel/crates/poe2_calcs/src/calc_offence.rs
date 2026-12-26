//! Mirror of PoB2 Preview `src/Modules/CalcOffence.lua` — FULL from-scratch math!
//!
//! ZERO reads from `BuildSnapshot::baseline`. Computes every offence stat directly
//! from `player_db`, `skill_db`, `enemy_db`, `ActiveSkillConfig`, and `RawEnvInputs`:
//! - Base + added flat damage -> PoE2 conversion (`Phys->Light->Cold->Fire->Chaos`) + gain-as-extra
//! - Non-inheriting `INC` / `MORE` (`Damage`, `<Type>Damage`, `ElementalDamage`)
//! - `Accuracy` (`base + Dex*6`, inc/more) -> PoE2 `HitChance` (`clamp(round(acc*1.25/(acc+eva*0.3)*100), 5, 100)`)
//! - `CritChance` (permyriad rounding, cap, confirmed by `AccuracyHitChance/100`, Lucky, Bifurcate)
//! - `CritMultiplier` (`1 + max(0, base/100 * inc * more)`, enemy `SelfCritMultiplier`, `NoCritMultiplier`)
//! - `Speed` (`1 / (base_time / round2(inc*more) + add_time) * action_speed_mod`, cooldown & tick cap)
//! - Enemy effective multiplier per type (`resist`, `pen`, `DamageTaken` INC/MORE)
//! - `AverageHit`, `AverageDamage`, `TotalDPS`
//! - PoE2 Ailments from `Misc.lua` (`Ignite` 20%/s 5s, `Bleed` 30%/s 8s, `Poison` 20%/s 4s)
//! - `CombinedDPS` + multi-group `FullDpsAccumulator`!

use poe2_moddb::math_nostd::{f64_clamp, f64_max, f64_min, pob_round, pob_round2};
use poe2_moddb::{DamageType, ModType, STAT_UNSET};

use crate::calc_active_skill::{
    apply_conversion_and_gain_matrix, build_conversion_table, resolve_base_damage,
};
use crate::calc_setup::CalcEnv;
use crate::calc_tools::{calc_mod, calc_mods, damage_stats_for_types, pow_f};
use crate::calc_triggers::{calc_skill_cooldown, CooldownResult, CooldownStatIds, SERVER_TICK_RATE};

pub const ACCURACY_PER_DEX_BASE: f64 = 6.0;

// Exact PoE2 Preview `Data.lua:283-288` & `Misc.lua:90-101` constants:
pub const BLEED_PERCENT_BASE: f64 = 1800.0 / 60.0 / 100.0; // 0.30
pub const BLEED_DURATION_BASE: f64 = 8.0;
pub const POISON_PERCENT_BASE: f64 = 1200.0 / 60.0 / 100.0; // 0.20
pub const POISON_DURATION_BASE: f64 = 4.0;
pub const IGNITE_PERCENT_BASE: f64 = 1200.0 / 60.0 / 100.0; // 0.20
pub const IGNITE_DURATION_BASE: f64 = 5.0;
pub const DOT_DPS_CAP: f64 = 35_791_394.0;

/// Exact PoE2 Preview `calcs.hitChance(evasion, accuracy)` (`CalcDefence.lua:33`).
#[inline]
pub fn player_hit_chance(evasion: f64, accuracy: f64) -> f64 {
    if accuracy < 0.0 {
        return 5.0;
    }
    let denom = accuracy + evasion * 0.3;
    if denom <= 0.0 {
        return 100.0;
    }
    let raw = (accuracy * 1.25) / denom * 100.0;
    f64_clamp(pob_round(raw), 5.0, 100.0)
}

#[derive(Copy, Clone, Debug, Default)]
pub struct AilmentOutputs {
    pub ignite_chance_pct: f64,
    pub ignite_duration: f64,
    pub ignite_dps: f64,
    pub bleed_chance_pct: f64,
    pub bleed_duration: f64,
    pub bleed_dps: f64,
    pub poison_chance_pct: f64,
    pub poison_duration: f64,
    pub poison_dps: f64,
    pub poison_max_stacks: f64,
    pub total_dot_dps: f64,
}

#[derive(Copy, Clone, Debug)]
pub struct OffenceOutputs {
    pub base_min: [f64; 5],
    pub base_max: [f64; 5],
    pub summed_min: [f64; 5],
    pub summed_max: [f64; 5],
    pub hit_min: [f64; 5],
    pub hit_max: [f64; 5],
    pub hit_avg: [f64; 5],
    pub crit_avg: [f64; 5],
    pub enemy_eff_mult: [f64; 5],
    pub accuracy: f64,
    pub accuracy_hit_chance: f64,
    pub hit_chance: f64,
    pub pre_effective_crit_chance: f64,
    pub crit_chance: f64,
    pub crit_multiplier: f64,
    pub action_speed_mod: f64,
    pub speed: f64,
    pub cooldown: CooldownResult,
    pub average_hit: f64,
    pub average_damage: f64,
    pub total_dps: f64,
    pub ailments: AilmentOutputs,
    pub combined_dps: f64,
    pub mana_cost: f64,
}

impl Default for OffenceOutputs {
    fn default() -> Self {
        Self {
            base_min: [0.0; 5],
            base_max: [0.0; 5],
            summed_min: [0.0; 5],
            summed_max: [0.0; 5],
            hit_min: [0.0; 5],
            hit_max: [0.0; 5],
            hit_avg: [0.0; 5],
            crit_avg: [0.0; 5],
            enemy_eff_mult: [1.0; 5],
            accuracy: 0.0,
            accuracy_hit_chance: 100.0,
            hit_chance: 100.0,
            pre_effective_crit_chance: 0.0,
            crit_chance: 0.0,
            crit_multiplier: 1.0,
            action_speed_mod: 1.0,
            speed: 0.0,
            cooldown: CooldownResult::default(),
            average_hit: 0.0,
            average_damage: 0.0,
            total_dps: 0.0,
            ailments: AilmentOutputs::default(),
            combined_dps: 0.0,
            mana_cost: 0.0,
        }
    }
}

/// Multi-group `FullDPS` accumulator mirroring `Calcs.lua` / `BuildDisplayStats.lua`.
#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct FullDpsAccumulator {
    pub total_dps: f64,
    pub group_count: u32,
}

impl FullDpsAccumulator {
    #[inline]
    pub fn add_group(&mut self, group_dps: f64, skill_count: u32) {
        if group_dps > 0.0 && group_dps.is_finite() {
            let mult = if skill_count > 1 {
                skill_count as f64
            } else {
                1.0
            };
            self.total_dps += group_dps * mult;
            self.group_count += 1;
        }
    }
}

/// Full from-scratch `CalcOffence` pipeline (`calcs.offence`).
pub fn compute_offence(env: &CalcEnv, dex_val: f64) -> OffenceOutputs {
    let sv = env.skill_view();
    let pv = env.player_view();
    let ev = env.enemy_view();
    let s = &env.stats;
    let ex = &env.extra;
    let sk = &env.skill;
    let raw = &env.raw;

    // 1. Accuracy & HitChance (CalcOffence.lua:3297-3310)
    let dex_acc_mult = if s.no_dex_bonus_accuracy != STAT_UNSET && pv.flag(s.no_dex_bonus_accuracy)
    {
        0.0
    } else if ex.dexterity_acc_override != STAT_UNSET {
        pv.override_val(ex.dexterity_acc_override)
            .unwrap_or(ACCURACY_PER_DEX_BASE)
    } else {
        ACCURACY_PER_DEX_BASE
    };
    let acc_base = pv.sum(ModType::Base, s.accuracy) + sv.sum(ModType::Base, s.accuracy) - pv.sum(ModType::Base, s.accuracy) + dex_val * dex_acc_mult;
    // Note: sv already layers skill_db over player_db, so sv.sum avoids double-counting player_db!
    let _ = acc_base;
    let accuracy_base = sv.sum(ModType::Base, s.accuracy) + dex_val * dex_acc_mult;
    let accuracy = f64_max(0.0, pob_round(accuracy_base * calc_mod(&sv, &[s.accuracy])));

    let cannot_be_evaded = sk.flags.cannot_be_evaded
        || !sk.flags.attack
        || (s.cannot_be_evaded != STAT_UNSET && sv.flag(s.cannot_be_evaded));
    let accuracy_hit_chance = if cannot_be_evaded {
        100.0
    } else {
        let hc_mod = calc_mod(&sv, &[s.hit_chance]);
        f64_clamp(player_hit_chance(raw.enemy_evasion, accuracy) * hc_mod, 5.0, 100.0)
    };
    let enemy_blk = if raw.enemy_block_chance > 0.0 {
        raw.enemy_block_chance
    } else if ex.self_block_chance != STAT_UNSET {
        ev.sum(ModType::Base, ex.self_block_chance)
    } else {
        0.0
    };
    let hit_chance = accuracy_hit_chance * (1.0 - f64_clamp(enemy_blk, 0.0, 100.0) * 0.01);

    // 2. CritChance & CritMultiplier (CalcOffence.lua:4520-4680)
    let base_crit = sk.base_crit;
    let cc_base = sv.sum(ModType::Base, s.crit_chance);
    let enemy_cc = if ex.self_crit_chance != STAT_UNSET {
        ev.sum(ModType::Base, ex.self_crit_chance)
    } else {
        0.0
    };
    let cc_inc = sv.sum(ModType::Inc, s.crit_chance)
        + if ex.self_crit_chance != STAT_UNSET {
            ev.sum(ModType::Inc, ex.self_crit_chance)
        } else {
            0.0
        };
    let cc_more = sv.more(s.crit_chance);
    let mut pre_crit =
        pob_round(((base_crit + cc_base) * f64_max(0.0, 1.0 + cc_inc * 0.01) * cc_more + enemy_cc) * 100.0)
            * 0.01;
    let cc_cap = if s.crit_chance_cap != STAT_UNSET {
        sv.override_val(s.crit_chance_cap)
            .unwrap_or_else(|| {
                let c = sv.sum(ModType::Base, s.crit_chance_cap);
                if c > 0.0 {
                    c
                } else {
                    sk.crit_chance_cap
                }
            })
    } else {
        sk.crit_chance_cap
    };
    pre_crit = f64_min(pre_crit, cc_cap);
    if base_crit + cc_base > 0.0 {
        pre_crit = f64_max(pre_crit, 0.0);
    }
    let mut crit_chance = pre_crit * (accuracy_hit_chance * 0.01);
    if s.crit_chance_lucky != STAT_UNSET && sv.flag(s.crit_chance_lucky) {
        let p = crit_chance * 0.01;
        crit_chance = (1.0 - (1.0 - p) * (1.0 - p)) * 100.0;
    }
    if s.bifurcate_crit != STAT_UNSET && sv.flag(s.bifurcate_crit) {
        let p = crit_chance * 0.01;
        crit_chance = (1.0 - (1.0 - p) * (1.0 - p)) * 100.0;
    }
    crit_chance = f64_clamp(crit_chance, 0.0, 100.0);

    let crit_multiplier = if s.no_crit_multiplier != STAT_UNSET && sv.flag(s.no_crit_multiplier) {
        1.0
    } else {
        let mut extra = match sv.override_val(s.crit_multiplier) {
            Some(ov) => ov * 0.01,
            None => {
                let cm_b = sv.sum(ModType::Base, s.crit_multiplier) * 0.01;
                let cm_i = 1.0 + sv.sum(ModType::Inc, s.crit_multiplier) * 0.01;
                let cm_m = sv.more(s.crit_multiplier);
                cm_b * f64_max(0.0, cm_i) * cm_m
            }
        };
        if ex.self_crit_multiplier != STAT_UNSET {
            extra += ev.sum(ModType::Base, ex.self_crit_multiplier) * 0.01;
            let e_inc = 1.0 + ev.sum(ModType::Inc, ex.self_crit_multiplier) * 0.01;
            extra = pob_round2(extra * f64_max(0.0, e_inc));
        }
        1.0 + f64_max(0.0, extra)
    };

    // 3. ActionSpeed, Cooldown & Speed (CalcOffence.lua:3520-3565)
    let action_speed_mod = sk
        .action_speed_mod_override
        .unwrap_or_else(|| f64_max(0.01, calc_mod(&pv, &[s.action_speed])));
    let cooldown = calc_skill_cooldown(
        &sv,
        CooldownStatIds {
            cooldown_recovery: ex.cooldown_recovery,
            cooldown_temporalis: ex.cooldown_temporalis,
            cooldown_no_consume: ex.cooldown_no_consume,
            additional_uses: ex.additional_cooldown_uses,
        },
        sk.cooldown_base,
        sk.stored_uses,
    );
    let (sp_inc, sp_more) = calc_mods(&sv, &[s.speed]);
    let rate_m = f64_max(0.01, pob_round2(f64_max(0.0, sp_inc) * sp_more));
    let add_time = sv.sum_multi(ModType::Base, &[s.total_attack_time, s.total_cast_time]);
    let base_time = f64_max(0.01, sk.base_time);
    let denom_t = base_time / rate_m + add_time;
    let mut speed = if denom_t > 0.0 { 1.0 / denom_t } else { 0.0 };
    if sk.flags.self_cast {
        speed *= action_speed_mod;
    }
    if sk.trap_batch_size > 1.0 {
        speed *= sk.trap_batch_size;
    }
    let repeats = f64_max(1.0, sk.repeats);
    if cooldown.cooldown > 0.0 && cooldown.cooldown.is_finite() {
        speed = f64_min(speed, repeats / cooldown.cooldown);
    }
    if !sk.flags.channel {
        speed = f64_min(speed, SERVER_TICK_RATE * repeats);
    }

    // 4. Flat damage -> Conversion / Gain -> Non-inheriting INC / MORE
    let (base_min, base_max) = resolve_base_damage(sk, &sv, s);
    let conv = build_conversion_table(&sv, s, sk.pre_built_conversion.as_ref());
    let (summed_min, summed_max) = apply_conversion_and_gain_matrix(&base_min, &base_max, &conv);

    let mut hit_min = [0.0f64; 5];
    let mut hit_max = [0.0f64; 5];
    let mut hit_avg = [0.0f64; 5];
    let mut crit_avg = [0.0f64; 5];
    let mut enemy_eff_mult = [1.0f64; 5];

    let mut total_hit_avg = 0.0;
    let mut total_crit_avg = 0.0;

    for dt in DamageType::ALL {
        let i = dt as usize;
        let is_ele = dt.is_elemental();
        let (h_min, h_max) = if sk.flags.unscalable_damage {
            (summed_min[i], summed_max[i])
        } else if summed_min[i] == 0.0 && summed_max[i] == 0.0 {
            (0.0, 0.0)
        } else {
            let ids = damage_stats_for_types(s, dt);
            let m = f64_max(0.0, calc_mod(&sv, &ids));
            let m_min = if ex.min_type_more[i] != STAT_UNSET {
                sv.more(ex.min_type_more[i])
            } else {
                1.0
            };
            let m_max = if ex.max_type_more[i] != STAT_UNSET {
                sv.more(ex.max_type_more[i])
            } else {
                1.0
            };
            (
                pob_round(summed_min[i] * m * m_min),
                pob_round(summed_max[i] * m * m_max),
            )
        };
        hit_min[i] = h_min;
        hit_max[i] = h_max;

        // Enemy effective multiplier (resist + ElementalResist - pen, DamageTaken INC/MORE)
        let e_res = match raw.enemy_resist_override {
            Some(ov) => ov[i],
            None => {
                let ele_r = if is_ele { ex.enemy_ele_resist } else { STAT_UNSET };
                ev.sum_multi(ModType::Base, &[ex.enemy_resist[i], ele_r])
            }
        };
        let pen = if i == 0 || ex.enemy_pen[i] == STAT_UNSET {
            0.0
        } else {
            sv.sum(ModType::Base, ex.enemy_pen[i])
        };
        let eff_res = if i == 0 {
            0.0
        } else {
            f64_clamp(e_res - pen, -200.0, 90.0)
        };
        let t_inc = ev.sum_multi(
            ModType::Inc,
            &[
                ex.dmg_taken,
                ex.hit_dmg_taken,
                ex.dmg_taken_type[i],
                if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
            ],
        );
        let t_more = ev.more_multi(&[
            ex.dmg_taken,
            ex.hit_dmg_taken,
            ex.dmg_taken_type[i],
            if is_ele { ex.ele_dmg_taken } else { STAT_UNSET },
        ]);
        let eff_m = f64_max(0.0, (1.0 - eff_res * 0.01) * f64_max(0.0, 1.0 + t_inc * 0.01) * t_more);
        enemy_eff_mult[i] = eff_m;

        let avg = 0.5 * (h_min + h_max) * eff_m;
        let c_avg = avg * crit_multiplier;
        hit_avg[i] = avg;
        crit_avg[i] = c_avg;
        total_hit_avg += avg;
        total_crit_avg += c_avg;
    }

    let cc_frac = crit_chance * 0.01;
    let average_hit = total_hit_avg * (1.0 - cc_frac) + total_crit_avg * cc_frac;
    let average_damage = average_hit * (hit_chance * 0.01);
    let dps_mult = if sk.dps_multiplier > 0.0 {
        sk.dps_multiplier
    } else {
        1.0
    };
    let qty_mult = if sk.quantity_multiplier > 0.0 {
        sk.quantity_multiplier
    } else {
        1.0
    };
    let cull_mult = if sk.cull_multiplier > 0.0 {
        sk.cull_multiplier
    } else {
        1.0
    };
    let res_dps_mult = if sk.reservation_dps_multiplier > 0.0 {
        sk.reservation_dps_multiplier
    } else {
        1.0
    };
    let total_dps = average_damage * speed * dps_mult * qty_mult * cull_mult * res_dps_mult;

    // 5. Ailments (Ignite, Bleed, Poison) matching CalcOffence.lua:6290-6500
    let ailment_mag = if ex.ailment_magnitude != STAT_UNSET {
        calc_mod(&sv, &[ex.ailment_magnitude])
    } else {
        1.0
    };
    let ailment_eff = if ex.ailment_effect != STAT_UNSET {
        calc_mod(&sv, &[ex.ailment_effect])
    } else {
        1.0
    };

    let calc_ailment = |chance_stat: u16,
                        dur_stat: u16,
                        faster_stat: u16,
                        slower_stat: u16,
                        pct_base: f64,
                        dur_base: f64,
                        src_min: f64,
                        src_max: f64,
                        max_stacks: f64,
                        dot_dt_idx: usize|
     -> (f64, f64, f64) {
        if src_max <= 0.0 {
            return (0.0, dur_base, 0.0);
        }
        let ch_b = sv.sum_multi(ModType::Base, &[chance_stat, ex.ailment_chance]);
        let ch_m = calc_mod(&sv, &[chance_stat, ex.ailment_chance]);
        let chance_pct = f64_clamp(ch_b * ch_m, 0.0, 100.0);
        if chance_pct <= 0.0 {
            return (0.0, dur_base, 0.0);
        }
        let rate_mod = f64_max(
            0.01,
            calc_mod(&sv, &[faster_stat]) / f64_max(0.01, calc_mod(&sv, &[slower_stat])),
        );
        let dur_mod = f64_max(0.0, calc_mod(&sv, &[dur_stat, ex.enemy_ailment_duration]));
        let duration = dur_base * dur_mod / rate_mod;

        let mut stacks = (hit_chance * 0.01) * (chance_pct * 0.01) * dps_mult;
        if cooldown.cooldown > 0.0 && cooldown.cooldown.is_finite() {
            let hit_t = if speed > 0.0 { 1.0 / speed } else { base_time };
            stacks *= duration / f64_max(cooldown.cooldown, hit_t);
        } else if speed > 0.0 {
            stacks *= duration * speed;
        }
        let potential = stacks / f64_max(1.0, max_stacks);
        let roll_avg = if potential > 1.0 {
            (stacks - (max_stacks - 1.0) * 0.5) / (stacks + 1.0)
        } else {
            0.5
        };
        let a_hit_avg = src_min + (src_max - src_min) * roll_avg;
        let a_crit_avg = a_hit_avg * crit_multiplier;
        let a_crit_p = 1.0 - pow_f(1.0 - cc_frac, f64_max(potential, 1.0));
        let dmg_avg = a_hit_avg * (1.0 - a_crit_p) + a_crit_avg * a_crit_p;

        let e_res = match raw.enemy_resist_override {
            Some(ov) => ov[dot_dt_idx],
            None => {
                let is_dot_ele = dot_dt_idx == 1 || dot_dt_idx == 2 || dot_dt_idx == 3;
                let ele_r = if is_dot_ele { ex.enemy_ele_resist } else { STAT_UNSET };
                ev.sum_multi(ModType::Base, &[ex.enemy_resist[dot_dt_idx], ele_r])
            }
        };
        let dot_taken_inc = ev.sum_multi(
            ModType::Inc,
            &[ex.dmg_taken, ex.dot_dmg_taken, ex.dmg_taken_type[dot_dt_idx], ex.dot_dmg_taken_type[dot_dt_idx]],
        );
        let dot_taken_more = ev.more_multi(&[
            ex.dmg_taken,
            ex.dot_dmg_taken,
            ex.dmg_taken_type[dot_dt_idx],
            ex.dot_dmg_taken_type[dot_dt_idx],
        ]);
        let eff_m = f64_max(
            0.0,
            (1.0 - f64_clamp(e_res, -200.0, 90.0) * 0.01)
                * f64_max(0.0, 1.0 + dot_taken_inc * 0.01)
                * dot_taken_more,
        );

        let active_stacks = f64_min(stacks, max_stacks);
        let dps = f64_min(
            dmg_avg * (pct_base * ailment_mag) * ailment_eff * rate_mod * active_stacks * eff_m,
            DOT_DPS_CAP,
        );
        (chance_pct, duration, dps)
    };

    // Default PoE2 scaling sources: Ignite <- Fire(3), Bleed <- Phys(0), Poison <- Phys(0)+Chaos(4)
    let (ig_ch, ig_dur, ig_dps) = calc_ailment(
        ex.ignite_chance,
        ex.ignite_duration,
        ex.ignite_faster,
        ex.ignite_slower,
        IGNITE_PERCENT_BASE,
        IGNITE_DURATION_BASE,
        hit_min[DamageType::Fire as usize],
        hit_max[DamageType::Fire as usize],
        1.0,
        DamageType::Fire as usize,
    );
    let bleed_max_stacks = if ex.bleed_can_stack != STAT_UNSET && sv.flag(ex.bleed_can_stack) {
        (1.0 + sv.sum(ModType::Base, ex.bleed_stacks)) * sv.more(ex.bleed_stacks)
    } else {
        1.0
    };
    let (bl_ch, bl_dur, bl_dps) = calc_ailment(
        ex.bleed_chance,
        ex.bleed_duration,
        ex.bleed_faster,
        ex.bleed_slower,
        BLEED_PERCENT_BASE,
        BLEED_DURATION_BASE,
        hit_min[DamageType::Physical as usize],
        hit_max[DamageType::Physical as usize],
        bleed_max_stacks,
        DamageType::Physical as usize,
    );
    let poison_max_stacks = if ex.poison_can_stack != STAT_UNSET && sv.flag(ex.poison_can_stack) {
        (1.0 + sv.sum(ModType::Base, ex.poison_stacks)) * sv.more(ex.poison_stacks)
    } else {
        1.0
    };
    let (po_ch, po_dur, po_dps) = calc_ailment(
        ex.poison_chance,
        ex.poison_duration,
        ex.poison_faster,
        ex.poison_slower,
        POISON_PERCENT_BASE,
        POISON_DURATION_BASE,
        hit_min[DamageType::Physical as usize] + hit_min[DamageType::Chaos as usize],
        hit_max[DamageType::Physical as usize] + hit_max[DamageType::Chaos as usize],
        poison_max_stacks,
        DamageType::Chaos as usize,
    );
    let total_dot_dps = ig_dps + bl_dps + po_dps;
    let combined_dps = total_dps + total_dot_dps * cull_mult * res_dps_mult;

    // 6. Mana cost
    let mana_cost = if sk.mana_cost_base > 0.0 || s.mana_cost != STAT_UNSET {
        let base_c = sk.mana_cost_base + sv.sum(ModType::Base, s.mana_cost);
        f64_max(0.0, pob_round(base_c * calc_mod(&sv, &[s.mana_cost])))
    } else {
        0.0
    };

    OffenceOutputs {
        base_min,
        base_max,
        summed_min,
        summed_max,
        hit_min,
        hit_max,
        hit_avg,
        crit_avg,
        enemy_eff_mult,
        accuracy,
        accuracy_hit_chance,
        hit_chance,
        pre_effective_crit_chance: pre_crit,
        crit_chance,
        crit_multiplier,
        action_speed_mod,
        speed,
        cooldown,
        average_hit,
        average_damage,
        total_dps,
        ailments: AilmentOutputs {
            ignite_chance_pct: ig_ch,
            ignite_duration: ig_dur,
            ignite_dps: ig_dps,
            bleed_chance_pct: bl_ch,
            bleed_duration: bl_dur,
            bleed_dps: bl_dps,
            poison_chance_pct: po_ch,
            poison_duration: po_dur,
            poison_dps: po_dps,
            poison_max_stacks,
            total_dot_dps,
        },
        combined_dps,
        mana_cost,
    }
}
