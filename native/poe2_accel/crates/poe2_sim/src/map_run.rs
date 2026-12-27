//! Kernel C: Bit-exact port of `_sim_kernel.c::map_run_packs_and_rares_c`.

use crate::kernel_a::{hit_and_burn, whole_uses, PyFloatSum};
use crate::math::{ceil_f64, floor_f64, sqrt_f64};
use crate::mt19937::MTState;
use crate::types::{
    apply_hit_damage, burn_fresh_target, cold_clip, flask_fraction, mitigate_hit, recover_life,
    MapPlanPackC, MapRunParams, MapRunResult, MAX_FRESH_BURNS,
};

#[inline]
fn with_life_remnants(
    life: f64,
    maximum: f64,
    rate: f64,
    seconds: f64,
    kills: f64,
    recovery: f64,
) -> f64 {
    let a = rate * seconds;
    let b = 0.25 * kills;
    let picked = if a < b { a } else { b };
    let mut cap = 1.5 * maximum;
    if life > cap {
        cap = life;
    }
    let nl = life + 410.0 * recovery * picked;
    if cap < nl { cap } else { nl }
}

#[inline]
fn pools_run_low(es: f64, max_es: f64, life: f64, max_life: f64) -> bool {
    let pos_l = if life > 0.0 { life } else { 0.0 };
    let clamped_l = if max_life < pos_l { max_life } else { pos_l };
    es + clamped_l < 0.45 * (max_es + max_life)
}

#[inline]
fn pack_attacks(monsters: f64, melee_s: f64, ranged_s: f64) -> f64 {
    const MONSTER_ATTACKS: f64 = 0.8 / 1.56;
    const MELEE_SHARE: f64 = 0.64;
    sqrt_f64(8.0 * monsters) * MONSTER_ATTACKS * (MELEE_SHARE * melee_s + (1.0 - MELEE_SHARE) * ranged_s)
}

#[inline]
fn attackers_left(first_hit: f64, seconds: f64, reaches: f64) -> f64 {
    if reaches <= 1.0 || seconds <= first_hit {
        return 1.0;
    }
    1.0 - (0.5 - 0.5 / reaches) * (1.0 - first_hit / seconds)
}

struct MapLiveState {
    life: f64,
    es: f64,
    mana: f64,
    ghost_shrouds: i32,
    ghost_shroud_timer: f64,
    ghost_regen_timer: f64,
    conv_cd_map: f64,
    conv_active: f64,
    conv_cd_pause_map: f64,
    es_recharge_delay: f64,
    ton_timer_map: f64,
    life_flask_charges: f64,
    mana_flask_charges: f64,
    owed: f64,
    stagger_rem: [f64; 64],
    stagger_rate: [f64; 64],
    stagger_n: usize,
    recent_until: f64,
    hit_clock: f64,
    dead: bool,
    had_death: bool,
    map_portals_left: i32,
    portal_penalty_t: f64,
    first_failure_code: i32,
}

#[allow(clippy::too_many_arguments)]
fn map_apply_discrete_hit(
    p: &MapRunParams,
    st: &mut MapLiveState,
    rng: &mut MTState,
    raw_base: f64,
    is_phys: bool,
    is_ele: bool,
    is_chaos: bool,
    shock_mult: f64,
) {
    let es_before = st.es;
    let mana_before = st.mana;
    let life_before = st.life;

    let (evade_p, deflect_p, state_taken) = if st.hit_clock < st.recent_until {
        (p.hit_evade, p.hit_deflect, p.hit_taken)
    } else {
        (p.calm_evade, p.calm_deflect, p.calm_taken)
    };
    if rng.random() < evade_p {
        return;
    }
    st.recent_until = st.hit_clock + 4.0;
    let blk_p = if is_phys {
        p.block_p
    } else {
        p.spell_block_p
    };
    let blk_m = if blk_p > 0.0 && rng.random() < blk_p {
        p.dmg_taken_on_block
    } else {
        1.0
    };
    if blk_m <= 0.0 {
        return;
    }
    let mut raw_h = raw_base * shock_mult * blk_m;
    if p.has_device != 0 && rng.random() < p.crit_chance {
        raw_h *= p.crit_mult;
    }
    if p.has_device == 0 && is_chaos && p.chaos_immune != 0 {
        raw_h = 0.0;
    }
    if raw_h <= 0.0 {
        return;
    }
    if deflect_p > 0.0 && rng.random() < deflect_p {
        raw_h *= p.deflect_mult;
    }
    let mc = if is_phys {
        &p.phys_damage
    } else if is_ele {
        &p.ele_damage
    } else {
        &p.chaos_damage
    };
    let mut mit_h = mitigate_hit(mc, raw_h) * state_taken;
    if p.has_device != 0 {
        if is_phys && p.break_armour != 0.0 {
            mit_h *= 1.0 + p.break_armour / (p.stats_armour + 10.0 * raw_h);
        }
        if is_ele {
            mit_h *= p.ele_amp;
        }
        let base_chaos = if is_chaos && p.chaos_immune == 0 {
            mit_h
        } else {
            0.0
        };
        if is_chaos {
            mit_h = 0.0;
        }
        mit_h += raw_h * if is_phys { p.phys_extra } else { p.ele_extra };
        let chaos_part = base_chaos + raw_h * p.chaos_extra * p.chaos_res_mult;
        if chaos_part > 0.0 {
            st.es_recharge_delay = p.es_delay_cfg;
        }
        if chaos_part > 0.0 && p.life_only != 0 {
            st.life -= chaos_part;
        } else if chaos_part > 0.0 {
            apply_hit_damage(
                chaos_part,
                &mut st.es,
                &mut st.mana,
                &mut st.life,
                p.mom_frac,
                true,
                p.chaos_immune != 0,
                p.eternal_life != 0,
                p.normal_chaos_es != 0,
                p.chaos_es_mult,
            );
        }
    }
    if mit_h > 0.0 {
        if p.life_only != 0 {
            st.life -= mit_h;
            st.es_recharge_delay = p.es_delay_cfg;
        } else {
            st.es_recharge_delay = p.es_delay_cfg;
            apply_hit_damage(
                mit_h,
                &mut st.es,
                &mut st.mana,
                &mut st.life,
                p.mom_frac,
                is_chaos && p.has_device == 0,
                p.chaos_immune != 0,
                p.eternal_life != 0,
                p.normal_chaos_es != 0,
                p.chaos_es_mult,
            );
            if st.life > 0.0
                && p.has_ghost_dance != 0
                && st.ghost_shrouds > 0
                && p.max_es > 0.0
            {
                st.ghost_shrouds -= 1;
                st.ghost_regen_timer = 4.0;
            }
        }
    }

    if p.has_stagger != 0 {
        let mut lost = life_before - st.life;
        if p.stagger_is_dot == 0 {
            lost += (es_before - st.es) + (mana_before - st.mana);
        }
        if lost > 0.0 && st.life > 0.0 {
            let amt = lost * p.prevented_ratio;
            let rate = amt / p.stagger_seconds;
            if st.stagger_n < 64 {
                st.stagger_rem[st.stagger_n] = p.stagger_seconds;
                st.stagger_rate[st.stagger_n] = rate;
                st.stagger_n += 1;
            } else {
                st.stagger_rate[63] += amt / st.stagger_rem[63];
            }
            st.owed += amt;
        }
    }
}

#[inline]
fn map_pay_prevented(p: &MapRunParams, st: &mut MapLiveState, seconds: f64) {
    let mut due = 0.0;
    let mut kept_n = 0usize;
    let mut rem_total = 0.0;
    for si in 0..st.stagger_n {
        let r = st.stagger_rem[si];
        let rt = st.stagger_rate[si];
        let take = if seconds < r { seconds } else { r };
        due += rt * take;
        let rem = r - take;
        if rem > 1e-9 {
            st.stagger_rem[kept_n] = rem;
            st.stagger_rate[kept_n] = rt;
            kept_n += 1;
            rem_total += rt * rem;
        }
    }
    st.stagger_n = kept_n;
    st.owed = if kept_n > 0 { rem_total } else { 0.0 };
    if p.stagger_is_dot != 0 && p.eternal_life != 0 && st.es > 0.0 {
        return;
    }
    let mut kept = if p.stagger_is_dot != 0 { 0.0 } else { st.es };
    let energy = if p.stagger_is_dot != 0 { st.es } else { 0.0 };
    apply_hit_damage(
        due,
        &mut kept,
        &mut st.mana,
        &mut st.life,
        p.mom_frac,
        false,
        false,
        p.eternal_life != 0,
        false,
        p.chaos_es_mult,
    );
    st.es = kept + energy;
}

#[inline]
fn map_needs_rest(p: &MapRunParams, st: &MapLiveState) -> bool {
    p.es_recharge_map_ps > 0.0
        && st.es < p.max_es
        && p.max_es >= p.max_life * 0.8
        && pools_run_low(st.es, p.max_es, st.life, p.max_life)
}

#[inline]
fn map_handle_death(p: &MapRunParams, st: &mut MapLiveState, cause_code: i32) -> bool {
    if !st.had_death {
        st.first_failure_code = cause_code;
    }
    st.had_death = true;
    st.owed = 0.0;
    st.stagger_n = 0;
    if st.map_portals_left > 0 {
        st.map_portals_left -= 1;
        st.portal_penalty_t += 12.0;
        st.life = p.max_life;
        st.es = p.max_es;
        st.mana = p.max_mana;
        st.life_flask_charges = if p.no_life_flask_recovery != 0 {
            0.0
        } else {
            p.lf_capacity
        };
        st.mana_flask_charges = p.mf_capacity;
        st.es_recharge_delay = 0.0;
        st.ghost_shrouds = p.init_ghost_shrouds;
        st.ghost_shroud_timer = 0.0;
        st.ghost_regen_timer = 0.0;
        st.conv_active = 0.0;
        st.conv_cd_pause_map = 0.0;
        return true;
    }
    st.dead = true;
    false
}

#[inline]
fn running_leech_after_pack(
    runs: i32,
    rate: f64,
    left: f64,
    step_travel: f64,
    use_setup_s: f64,
    uses: i32,
) -> f64 {
    if runs == 0 || left <= 0.0 {
        return 0.0;
    }
    if use_setup_s == 0.0 {
        let g = if left < step_travel { left } else { step_travel };
        return rate * g;
    }
    let mut fs = PyFloatSum::new();
    let g0 = step_travel + use_setup_s;
    fs.add(if left < g0 { left } else { g0 });
    let m = if left < use_setup_s { left } else { use_setup_s };
    for _ in 0..(uses - 1) {
        fs.add(m);
    }
    rate * fs.result()
}

#[inline]
fn running_leech_after_one(runs: i32, rate: f64, left: f64, gap: f64) -> f64 {
    if runs == 0 || left <= 0.0 {
        return 0.0;
    }
    let g = if left < gap { left } else { gap };
    rate * g
}

#[allow(clippy::too_many_arguments)]
fn map_advance_rare(
    p: &MapRunParams,
    st: &mut MapLiveState,
    until: f64,
    elapsed: &mut f64,
    pause_until: f64,
    attack_fraction: f64,
    extra_life_ps: f64,
    net_mana: f64,
    flask_left: &mut f64,
) {
    let dt = until - *elapsed;
    let mut rem_pause = pause_until - *elapsed;
    if rem_pause < 0.0 {
        rem_pause = 0.0;
    }
    let resting = if dt < rem_pause { dt } else { rem_pause };
    let attacking = dt - resting;
    *elapsed = until;

    if p.rare_es_drain > 0.0 && attacking > 0.0 && p.max_es > 0.0 {
        st.es -= p.rare_es_drain * attacking * attack_fraction;
        if st.es < 0.0 {
            st.es = 0.0;
        }
        if p.rare_pays_es != 0 && p.es_delay_cfg > st.es_recharge_delay {
            st.es_recharge_delay = p.es_delay_cfg;
        }
    }
    let mut recharge_s = dt - st.es_recharge_delay;
    if recharge_s < 0.0 {
        recharge_s = 0.0;
    }
    st.es_recharge_delay -= dt;
    if st.es_recharge_delay < 0.0 {
        st.es_recharge_delay = 0.0;
    }

    let cd_step = dt - st.conv_cd_pause_map;
    if cd_step > 0.0 {
        st.conv_cd_map -= cd_step;
        if st.conv_cd_map < 0.0 {
            st.conv_cd_map = 0.0;
        }
    }
    st.conv_cd_pause_map -= dt;
    if st.conv_cd_pause_map < 0.0 {
        st.conv_cd_pause_map = 0.0;
    }
    st.conv_active -= dt;
    if st.conv_active < 0.0 {
        st.conv_active = 0.0;
    }

    if p.has_ghost_dance != 0 {
        let gd_int = if p.ghost_shroud_interval > 0.0 {
            p.ghost_shroud_interval
        } else {
            10.1
        };
        let gd_cap = if p.ghost_shroud_cap > 0 {
            p.ghost_shroud_cap
        } else {
            3
        };
        if st.ghost_shrouds < gd_cap {
            st.ghost_shroud_timer += dt;
            while st.ghost_shroud_timer >= gd_int {
                st.ghost_shroud_timer -= gd_int;
                if st.ghost_shrouds < gd_cap {
                    st.ghost_shrouds += 1;
                    if st.ghost_shrouds >= gd_cap && p.ghost_timer_runs_at_cap == 0 {
                        st.ghost_shroud_timer = 0.0;
                        break;
                    }
                }
            }
        } else if p.ghost_timer_runs_at_cap != 0 {
            st.ghost_shroud_timer += dt;
            while st.ghost_shroud_timer >= gd_int {
                st.ghost_shroud_timer -= gd_int;
            }
        }
    }

    if p.chaos_immune == 0 {
        let mut life_gain = p.rare_life_income * attacking * attack_fraction;
        life_gain += p.life_recharge_map_ps * recharge_s;
        let mut inst_gain = 0.0;
        if p.no_life_flask_recovery == 0 {
            life_gain += p.passive_life_regen * dt;
            if p.has_time_of_need != 0 {
                st.ton_timer_map += dt;
                while st.ton_timer_map >= 8.1 {
                    st.ton_timer_map -= 8.1;
                    life_gain += 628.0;
                }
            }
            if st.life < p.max_life * 0.65
                && st.life_flask_charges >= p.lf_cost
                && *flask_left <= 0.0
            {
                st.life_flask_charges -= p.lf_cost;
                *flask_left = p.lf_duration;
                inst_gain += p.life_flask_total * p.lf_instant;
            }
            let fstep = if dt < *flask_left { dt } else { *flask_left };
            life_gain += p.life_flask_total * (1.0 - p.lf_instant) * fstep / p.lf_duration;
            *flask_left -= dt;
            if *flask_left < 0.0 {
                *flask_left = 0.0;
            }
        }
        let nl = recover_life(
            st.life,
            p.max_life,
            inst_gain + life_gain * p.sc_rec - extra_life_ps * attacking,
            p.rare_life_leech_rate * attacking * attack_fraction * p.sc_rec,
            p.rare_ll_overflow != 0,
            p.rare_has_paid_ov != 0,
            p.rare_paid_ov,
            p.rare_ll_full_factor,
        );
        st.life = if nl > 1.0 { nl } else { 1.0 };
        if st.life >= p.max_life && p.lf_lasts == 0 {
            *flask_left = 0.0;
        }
    }

    if p.max_es > 0.0 {
        let mut es_gain = p.es_regen * dt + p.rare_es_leech * attacking * attack_fraction;
        let gstep = if dt < st.ghost_regen_timer {
            dt
        } else {
            st.ghost_regen_timer
        };
        es_gain += p.stats_evasion * 0.02 * gstep;
        st.ghost_regen_timer -= dt;
        if st.ghost_regen_timer < 0.0 {
            st.ghost_regen_timer = 0.0;
        }
        let ne = st.es + (es_gain + p.es_recharge_map_ps * recharge_s) * p.sc_rec;
        st.es = if p.es_cap < ne { p.es_cap } else { ne };
        if st.es >= p.es_cap {
            st.conv_active = 0.0;
            if p.conv_early_end_resumes_cd != 0 {
                st.conv_cd_pause_map = 0.0;
            }
        }
    }

    if p.max_mana > 0.0 {
        let mut nm = st.mana + net_mana * attacking + p.rare_mana_regen * resting;
        if nm < 0.0 {
            nm = 0.0;
        }
        st.mana = if p.max_mana < nm { p.max_mana } else { nm };
    }

    if st.owed > 0.0 {
        map_pay_prevented(p, st, dt);
    }
}

/// Bit-exact port of `_sim_kernel.c::map_run_packs_and_rares_c`.
/// Returns `0` on success, `-1` on invalid input (missing plan pack or Kernel A error).
pub fn map_run_packs_and_rares(
    p: &MapRunParams,
    plan_packs: &[MapPlanPackC],
    rng: &mut MTState,
    out: &mut MapRunResult,
) -> i32 {
    const MAGIC_LIFE: f64 = 2.48;
    const PHYSICAL_SHARE: f64 = 0.85;
    const ELEMENTAL_SHARE: f64 = 0.13;
    const ELEMENTAL_HIT: f64 = 1.84;
    const FLASK_NORMAL: f64 = 0.5;
    const FLASK_MAGIC: f64 = 2.0;
    const FLASK_RARE: f64 = 10.0;

    let mut st = MapLiveState {
        life: p.max_life,
        es: p.max_es,
        mana: p.max_mana,
        ghost_shrouds: p.init_ghost_shrouds,
        ghost_shroud_timer: 0.0,
        ghost_regen_timer: 0.0,
        conv_cd_map: 0.0,
        conv_active: 0.0,
        conv_cd_pause_map: 0.0,
        es_recharge_delay: 0.0,
        ton_timer_map: 0.0,
        life_flask_charges: if p.no_life_flask_recovery != 0 {
            0.0
        } else {
            p.lf_capacity
        },
        mana_flask_charges: p.mf_capacity,
        owed: 0.0,
        stagger_rem: [0.0; 64],
        stagger_rate: [0.0; 64],
        stagger_n: 0,
        recent_until: f64::NEG_INFINITY,
        hit_clock: 0.0,
        dead: false,
        had_death: false,
        map_portals_left: p.init_portals_left,
        portal_penalty_t: 0.0,
        first_failure_code: 0,
    };

    let mut step_travel = p.eff_pack_dist / p.move_mps;
    let mut travel_t = 0.0;
    let mut pack_t = 0.0;
    let mut carry = 0.0;
    let mut mobs = p.mobs_per_pack;
    let mut pressure = 1.0;
    let mut flask_gain = p.flask_gain_default;
    let mut mana_starved: i32 = 0;

    // Section 2: Pack clearing
    for idx in 0..p.eff_num_packs {
        let mut quality = 1.0;
        let mut contact = 0.0;
        let mut q_opt: Option<&MapPlanPackC> = None;
        if p.has_map_plan != 0 {
            let uidx = idx as usize;
            if uidx >= plan_packs.len() {
                return -1;
            }
            let q = &plan_packs[uidx];
            q_opt = Some(q);
            mobs = q.count;
            step_travel = p.eff_pack_dist * q.gap / p.travel_scale;
            quality = if q.magic != 0 { MAGIC_LIFE } else { 1.0 };
            flask_gain = p.flask_mult * if q.magic != 0 { FLASK_MAGIC } else { FLASK_NORMAL };
            pressure = if q.magic != 0 { 1.25 } else { 1.0 };
            pressure *= p.pressure_mult;
            if q.has_next != 0 {
                contact = q.next_contact;
                let proximity = (7.0 - q.next_gap) / 7.0;
                let mval = if contact > proximity {
                    contact
                } else {
                    proximity
                };
                pressure += 0.5 * mval * (q.next_count as f64) / 8.0;
            }
        }
        travel_t += step_travel;
        let cov_eff = if (mobs as f64) < p.coverage {
            mobs as f64
        } else {
            p.coverage
        };
        let mut effective_pack_dps = p.pack_base_dps * cov_eff;
        if p.pack_sacrifice > 0.0 && st.es < p.max_es * p.stats_es_sacrifice_pct_on_cast / 100.0 {
            effective_pack_dps /= 1.0 + p.stats_es_sacrifice_more / 100.0;
        }
        let mut pack_hp = p.mob_hp * (mobs as f64) * quality * (0.85 + (1.15 - 0.85) * rng.random()) - carry;
        if pack_hp < 0.0 {
            pack_hp = 0.0;
        }
        carry = 0.0;

        let mut clear_s = cold_clip(
            pack_hp / effective_pack_dps,
            step_travel,
            p.stats_clip_bonus,
            p.stats_clip_window,
            p.stats_clip_cycle_s,
        );
        if p.has_pack_burn != 0 {
            clear_s = burn_fresh_target(clear_s, p.pack_burn_mean, p.pack_burn_channel);
        }
        let mut est_clear = if clear_s > p.pack_min_clear_s {
            clear_s
        } else {
            p.pack_min_clear_s
        };
        let mut has_attack_s = false;
        let mut attack_s = 0.0;
        if p.has_pack_fresh != 0 {
            let n_burns = p.n_pack_fresh_burns.max(0) as usize;
            let (best, atk) = match hit_and_burn(
                p.pack_min_clear_s,
                p.pack_use_s,
                pack_hp / (mobs as f64),
                p.pack_fresh_hit,
                &p.pack_fresh_burns[..n_burns],
                p.stats_ailment_seconds,
                (mobs as f64) / p.coverage,
                est_clear * p.pack_fresh_hit_share,
                p.pack_crit_chance,
                p.pack_crit_bonus,
                p.pack_crit_rolls,
            ) {
                Some(pair) => pair,
                None => return -1,
            };
            est_clear = best;
            attack_s = atk;
            has_attack_s = true;
        } else if p.pack_use_s != 0.0 {
            let whole = whole_uses(
                p.pack_min_clear_s,
                p.pack_use_s,
                pack_hp / (mobs as f64),
                p.pack_use_hit,
                (mobs as f64) / p.coverage,
                p.pack_runs != 0,
                p.pack_crit_chance,
                p.pack_crit_bonus,
                p.pack_crit_rolls,
            );
            if whole.is_nan() {
                return -1;
            }
            if whole > est_clear {
                est_clear = whole;
            }
        }
        if !has_attack_s {
            attack_s = est_clear;
        }
        let mut uses: i32 = 0;
        if p.use_setup_s != 0.0 {
            let strikes = (attack_s - p.pack_min_clear_s) * p.stats_speed + 1.0;
            uses = ceil_f64(strikes / p.stats_hits_per_use - 1e-6) as i32;
            if uses < 1 {
                uses = 1;
            }
            est_clear += (uses as f64) * p.use_setup_s;
        }

        let mut leeched = 1.0;
        if p.pack_leech_hit > 0.0 {
            let share = (pack_hp / (mobs as f64)) / p.pack_leech_hit;
            leeched = if share < 1.0 { share } else { 1.0 };
        }

        let mut t_clear = est_clear;
        if p.uses_mana != 0 {
            let mana_need = if p.use_setup_s != 0.0 {
                (uses as f64) * p.stats_mana_cost
            } else {
                p.mana_drain_ps_map * attack_s
            };
            let mut mana_avail =
                st.mana + (p.pack_mana_income - (1.0 - leeched) * p.stats_mana_leech_rate) * est_clear;
            if mana_need > mana_avail && st.mana_flask_charges >= p.mf_cost {
                st.mana_flask_charges -= p.mf_cost;
                mana_avail += p.mana_flask_total
                    * flask_fraction(p.mf_instant, p.mf_duration, est_clear + step_travel);
            }
            if mana_need > mana_avail + 1e-6 {
                mana_starved += 1;
                let denom_n = if mana_need > 1e-6 { mana_need } else { 1e-6 };
                let mut throttle = mana_avail / denom_n;
                if throttle < 0.28 {
                    throttle = 0.28;
                }
                t_clear = est_clear / throttle;
                st.mana = 0.0;
            } else {
                let mut rem_m = mana_avail - mana_need;
                if rem_m < 0.0 {
                    rem_m = 0.0;
                }
                st.mana = if p.max_mana < rem_m { p.max_mana } else { rem_m };
            }
        }

        if t_clear > p.boss_timeout_seconds {
            st.dead = true;
            if !st.had_death {
                st.first_failure_code = 4;
            }
            pack_t += p.boss_timeout_seconds;
            break;
        }

        if contact != 0.0 {
            if let Some(q) = q_opt {
                if q.has_next != 0 {
                    let nxt_hp_cap = p.mob_hp * if q.next_magic != 0 { MAGIC_LIFE * 0.85 } else { 0.85 };
                    let dealt_cap = attack_s * p.eff_dps * p.pack_curse_factor;
                    let mn = if nxt_hp_cap < dealt_cap {
                        nxt_hp_cap
                    } else {
                        dealt_cap
                    };
                    carry = contact * (q.next_count as f64) * mn;
                }
            }
        }

        if p.pack_upfront != 0.0 || st.life < 1.0 {
            let nl = st.life - p.pack_upfront;
            st.life = if nl > 1.0 { nl } else { 1.0 };
        }
        let mut extra_spend = 0.0;
        if p.pack_life_drain != 0.0 {
            extra_spend = p.pack_life_drain * attack_s - p.pack_upfront;
            if extra_spend < 0.0 {
                extra_spend = 0.0;
            }
        }
        if p.use_setup_s != 0.0 {
            extra_spend = ((uses - 1) as f64) * p.pack_upfront;
        }
        pack_t += t_clear;
        let shock_m = if p.sc_shock_p > 0.0 && rng.random() < p.sc_shock_p {
            1.20
        } else {
            1.0
        };

        let cc_active_p = if rng.random() < 0.14 {
            0.0
        } else {
            p.cc_pack_frac
        };
        let neutralize_s = p.first_hit_s + p.neutralize_rate * t_clear;
        let tail = if t_clear > neutralize_s {
            t_clear - neutralize_s
        } else {
            0.0
        };
        let melee_start = (if t_clear < neutralize_s {
            t_clear
        } else {
            neutralize_s
        }) - p.eff_range_buf;
        let mut ranged_start = neutralize_s * 0.75;
        if ranged_start > t_clear {
            ranged_start = t_clear;
        }
        let closing = if neutralize_s > p.eff_range_buf {
            neutralize_s
        } else {
            p.eff_range_buf
        };
        let melee_tail = if t_clear > closing {
            t_clear - closing
        } else {
            0.0
        };
        let melee_win = (if melee_start > 0.0 { melee_start } else { 0.0 })
            + melee_tail * (1.0 - cc_active_p);
        let ranged_win = (if ranged_start > 0.0 { ranged_start } else { 0.0 })
            + tail * (1.0 - cc_active_p * 0.85);

        let mut exp_hits = pack_attacks(mobs as f64, melee_win, ranged_win) * p.sc_mspd * pressure;
        if (mobs as f64) > p.coverage {
            exp_hits *= attackers_left(p.first_hit_s, t_clear, (mobs as f64) / p.coverage);
        }
        let mut n_hits = exp_hits as i32;
        if rng.random() < exp_hits - (n_hits as f64) {
            n_hits += 1;
        }
        if rng.random() < 0.055 {
            n_hits += 1;
        }
        if rng.random() < p.sc_ambush_p {
            n_hits += 1 + if rng.random() < 0.35 { 1 } else { 0 };
        }
        if n_hits > 9 {
            n_hits = 9;
        }

        let before = t_clear / ((n_hits + 1) as f64);
        if before > st.es_recharge_delay && p.pack_pays_es == 0 {
            let gain_s = (before - st.es_recharge_delay) * p.sc_rec;
            let ne = st.es + p.es_recharge_map_ps * gain_s;
            st.es = if p.es_cap < ne { p.es_cap } else { ne };
            if p.life_recharge_map_ps > 0.0 && p.chaos_immune == 0 {
                let nl = st.life + p.life_recharge_map_ps * gain_s;
                let capped = if p.max_life < nl { p.max_life } else { nl };
                if capped > st.life {
                    st.life = capped;
                }
            }
        }
        let waiting = if st.es_recharge_delay > before {
            st.es_recharge_delay - before
        } else {
            0.0
        };
        st.es_recharge_delay = -1.0;
        for h in 0..n_hits {
            st.hit_clock = travel_t + pack_t - t_clear + before * ((h + 1) as f64);
            let hroll = rng.random();
            let is_p = hroll < PHYSICAL_SHARE;
            let is_e = hroll >= PHYSICAL_SHARE && hroll < PHYSICAL_SHARE + ELEMENTAL_SHARE;
            let is_c = hroll >= PHYSICAL_SHARE + ELEMENTAL_SHARE;
            let raw_h = p.single_mob_raw
                * (if is_e { ELEMENTAL_HIT } else { 1.0 })
                * (0.75 + (1.30 - 0.75) * rng.random());
            map_apply_discrete_hit(p, &mut st, rng, raw_h, is_p, is_e, is_c, shock_m);
            if st.life <= 0.0 && !map_handle_death(p, &mut st, 1) {
                break;
            }
        }
        if st.dead {
            break;
        }

        let mut quiet = before;
        if st.es_recharge_delay < 0.0 {
            st.es_recharge_delay = waiting;
            quiet = t_clear - before;
        }

        if rng.random() < p.sc_ground_p {
            let g_raw = (p.pack_hit * 1.2)
                * p.sc_mdmg
                * shock_m
                * (0.65 * p.ele_res_mult + 0.35 * p.chaos_res_mult)
                * 1.35;
            if g_raw > 0.0 {
                st.es_recharge_delay = p.es_delay_cfg;
                quiet = 0.0;
                apply_hit_damage(
                    g_raw,
                    &mut st.es,
                    &mut st.mana,
                    &mut st.life,
                    p.mom_frac,
                    false,
                    p.chaos_immune != 0,
                    p.eternal_life != 0,
                    false,
                    p.chaos_es_mult,
                );
                if st.life <= 0.0 && !map_handle_death(p, &mut st, 2) {
                    break;
                }
            }
        }
        if st.dead {
            break;
        }

        if p.pack_es_drain > 0.0 && p.max_es > 0.0 {
            st.es -= p.pack_es_drain * attack_s;
            if st.es < 0.0 {
                st.es = 0.0;
            }
            if p.pack_pays_es != 0 {
                st.es_recharge_delay = p.es_delay_cfg;
                quiet = 0.0;
            }
        }

        let dt_step = t_clear + step_travel;
        if p.uses_mana != 0 {
            if st.mana_flask_charges < p.mf_capacity || p.mana_charge_loss != 0 {
                let mut m_inc = p.mf_gain * (mobs as f64) * flask_gain;
                if p.flask_carry_fractions == 0 {
                    m_inc = floor_f64(m_inc);
                }
                let nmc = st.mana_flask_charges + m_inc + p.mf_regen * dt_step;
                st.mana_flask_charges = if p.mf_capacity < nmc {
                    p.mf_capacity
                } else {
                    nmc
                };
            }
            if st.mana < p.max_mana {
                let mana_gain = p.mana_regen * step_travel
                    + p.mana_kill * (mobs as f64)
                    + leeched
                        * running_leech_after_pack(
                            p.pack_leech_runs,
                            p.pack_leech_rate_mana,
                            p.pack_leech_left_mana,
                            step_travel,
                            p.use_setup_s,
                            uses,
                        );
                let nm = st.mana + mana_gain;
                st.mana = if p.max_mana < nm { p.max_mana } else { nm };
            }
        }
        if p.has_ghost_dance != 0 {
            let gd_int = if p.ghost_shroud_interval > 0.0 {
                p.ghost_shroud_interval
            } else {
                10.1
            };
            let gd_cap = if p.ghost_shroud_cap > 0 {
                p.ghost_shroud_cap
            } else {
                3
            };
            if st.ghost_shrouds < gd_cap {
                st.ghost_shroud_timer += dt_step;
                while st.ghost_shroud_timer >= gd_int {
                    st.ghost_shroud_timer -= gd_int;
                    if st.ghost_shrouds < gd_cap {
                        st.ghost_shrouds += 1;
                        if st.ghost_shrouds >= gd_cap && p.ghost_timer_runs_at_cap == 0 {
                            st.ghost_shroud_timer = 0.0;
                            break;
                        }
                    }
                }
            } else if p.ghost_timer_runs_at_cap != 0 {
                st.ghost_shroud_timer += dt_step;
                while st.ghost_shroud_timer >= gd_int {
                    st.ghost_shroud_timer -= gd_int;
                }
            }
        }
        if p.has_time_of_need != 0 && p.no_life_flask_recovery == 0 {
            st.ton_timer_map += dt_step;
            while st.ton_timer_map >= 8.1 {
                st.ton_timer_map -= 8.1;
                let cap_l = if p.max_life > st.life {
                    p.max_life
                } else {
                    st.life
                };
                let nl = st.life + 628.0 * p.sc_rec;
                st.life = if cap_l < nl { cap_l } else { nl };
            }
        }
        let cd_w = dt_step - st.conv_cd_pause_map;
        if cd_w > 0.0 && st.conv_cd_map > 0.0 {
            st.conv_cd_map -= cd_w;
            if st.conv_cd_map < 0.0 {
                st.conv_cd_map = 0.0;
            }
        }
        if st.conv_cd_pause_map > 0.0 {
            st.conv_cd_pause_map -= dt_step;
            if st.conv_cd_pause_map < 0.0 {
                st.conv_cd_pause_map = 0.0;
            }
        }
        if st.conv_active > 0.0 {
            st.conv_active -= dt_step;
            if st.conv_active < 0.0 {
                st.conv_active = 0.0;
            }
        }

        let mut rech_win_step = quiet + step_travel - st.es_recharge_delay;
        if rech_win_step < 0.0 {
            rech_win_step = 0.0;
        }
        st.es_recharge_delay = st.es_recharge_delay - quiet - step_travel;
        if st.es_recharge_delay < 0.0 {
            st.es_recharge_delay = 0.0;
        }

        if p.chaos_immune == 0 {
            let life_leech = leeched
                * (p.stats_life_leech_rate * attack_s
                    + running_leech_after_pack(
                        p.pack_leech_runs,
                        p.pack_leech_rate_life,
                        p.pack_leech_left_life,
                        step_travel,
                        p.use_setup_s,
                        uses,
                    ));
            let life_gain = (p.passive_life_regen * (t_clear + step_travel * 0.65)
                + p.stats_life_on_hit_rate * attack_s
                + life_leech
                + p.life_kill * (mobs as f64)
                + p.life_recharge_map_ps * rech_win_step)
                * p.sc_rec;
            let nl = recover_life(
                st.life,
                p.max_life,
                life_gain - extra_spend,
                life_leech * p.sc_rec,
                p.pack_ll_overflow != 0,
                p.pack_has_paid_ov != 0,
                p.pack_paid_ov,
                p.pack_ll_full_factor,
            );
            st.life = if nl > 1.0 { nl } else { 1.0 };
            if p.remnants_ps != 0.0 {
                st.life = with_life_remnants(
                    st.life,
                    p.max_life,
                    p.remnants_ps,
                    dt_step,
                    mobs as f64,
                    p.sc_rec,
                );
            }
            if p.no_life_flask_recovery == 0 {
                if st.life_flask_charges < p.lf_capacity || p.life_charge_loss != 0 {
                    let mut l_inc = p.lf_gain * (mobs as f64) * flask_gain;
                    if p.flask_carry_fractions == 0 {
                        l_inc = floor_f64(l_inc);
                    }
                    let nlc = st.life_flask_charges + l_inc + p.lf_regen * dt_step;
                    st.life_flask_charges = if p.lf_capacity < nlc {
                        p.lf_capacity
                    } else {
                        nlc
                    };
                }
                if st.life < p.max_life * 0.65 && st.life_flask_charges >= p.lf_cost {
                    st.life_flask_charges -= p.lf_cost;
                    let cap_l = if p.max_life > st.life {
                        p.max_life
                    } else {
                        st.life
                    };
                    let grad_f = if dt_step < p.lf_duration {
                        dt_step / p.lf_duration
                    } else {
                        1.0
                    };
                    let lf_heal = p.life_flask_total * p.lf_instant
                        + p.life_flask_total * (1.0 - p.lf_instant) * grad_f * p.sc_rec;
                    let fheal = st.life + lf_heal;
                    st.life = if cap_l < fheal { cap_l } else { fheal };
                }
            }
            if st.life < p.max_life * 0.40 && p.life_recharge_map_ps > 0.0 {
                let stall_l = (if st.es_recharge_delay > 0.0 {
                    st.es_recharge_delay
                } else {
                    0.0
                }) + 1.0;
                travel_t += stall_l;
                st.es_recharge_delay = 0.0;
                let cap_l = if p.max_life > st.life {
                    p.max_life
                } else {
                    st.life
                };
                let rl = st.life + p.life_recharge_map_ps * p.sc_rec * 1.0;
                st.life = if cap_l < rl { cap_l } else { rl };
            }
        }

        if p.max_es > 0.0 {
            let gstep = if dt_step < st.ghost_regen_timer {
                dt_step
            } else {
                st.ghost_regen_timer
            };
            let es_gain = (p.stats_evasion * 0.02 * gstep
                + p.es_regen * dt_step
                + leeched
                    * (p.es_leech * attack_s
                        + running_leech_after_pack(
                            p.pack_leech_runs,
                            p.pack_leech_rate_es,
                            p.pack_leech_left_es,
                            step_travel,
                            p.use_setup_s,
                            uses,
                        ))
                + p.es_kill * (mobs as f64)
                + p.es_recharge_map_ps * rech_win_step)
                * p.sc_rec;
            let ne = st.es + es_gain;
            st.es = if p.es_cap < ne { p.es_cap } else { ne };
            st.ghost_regen_timer -= dt_step;
            if st.ghost_regen_timer < 0.0 {
                st.ghost_regen_timer = 0.0;
            }
            if map_needs_rest(p, &st) {
                let stall_es = (if st.es_recharge_delay > 0.0 {
                    st.es_recharge_delay
                } else {
                    0.0
                }) + 2.2;
                travel_t += stall_es;
                st.es_recharge_delay = 0.0;
                let ne2 = st.es + p.es_recharge_map_ps * p.sc_rec * 2.2;
                st.es = if p.es_cap < ne2 { p.es_cap } else { ne2 };
            }
        }

        if st.owed > 0.0 {
            map_pay_prevented(p, &mut st, dt_step);
            if st.life <= 0.0 && !map_handle_death(p, &mut st, 1) {
                break;
            }
        }
    }

    // Section 3: Rare monsters
    if !st.dead {
        let denom_packs = if p.eff_num_packs > 1 {
            p.eff_num_packs
        } else {
            1
        };
        for _r_idx in 0..p.num_rares {
            let r_hp = p.rare_hp * p.sc_rare_hp * rng.uniform(0.85, 1.25);
            let mut eff_rare_dps = p.rare_dps;
            if p.rare_sacrifice > 0.0 && p.rare_es_sac_div > 1.0 && st.es < p.rare_es_sac_thresh {
                eff_rare_dps /= p.rare_es_sac_div;
                if eff_rare_dps < 1.0 {
                    eff_rare_dps = 1.0;
                }
            }
            let mut est_rare = cold_clip(
                r_hp / eff_rare_dps,
                travel_t / (denom_packs as f64),
                p.rare_clip_bonus,
                p.rare_clip_window,
                p.rare_clip_cycle_s,
            );
            if p.has_rare_burn != 0 {
                est_rare = burn_fresh_target(est_rare, p.rare_burn_mean, p.rare_burn_channel);
            }
            if p.has_rare_fresh != 0 {
                let n_burns = p.n_rare_fresh_burns.max(0) as usize;
                let r_scale = if p.rare_dps > 0.0 {
                    eff_rare_dps / p.rare_dps
                } else {
                    1.0
                };
                let rf_hit = (p.rare_dps * p.rare_use_s * p.rare_fresh_hit_share) * r_scale;
                let mut scaled_burns = [0.0f64; MAX_FRESH_BURNS];
                let burns_slice: &[f64] = if r_scale != 1.0 {
                    for bi in 0..n_burns {
                        scaled_burns[bi] = p.rare_fresh_burns[bi] * r_scale;
                    }
                    &scaled_burns[..n_burns]
                } else {
                    &p.rare_fresh_burns[..n_burns]
                };
                let (hb_best, _hb_atk) = match hit_and_burn(
                    0.35,
                    p.rare_use_s,
                    r_hp,
                    rf_hit,
                    burns_slice,
                    p.rare_ailment_seconds,
                    1.0,
                    0.0,
                    p.rare_crit_chance,
                    p.rare_crit_bonus,
                    p.rare_crit_rolls,
                ) {
                    Some(pair) => pair,
                    None => return -1,
                };
                if hb_best > est_rare {
                    est_rare = hb_best;
                }
            }
            if est_rare < 0.35 {
                est_rare = 0.35;
            }
            let mut t_rare = est_rare;
            let mut mana_flask_used = 0.0;
            if p.max_mana > 0.0 && p.rare_drain > 0.1 {
                let need = p.rare_drain * est_rare;
                let mut available = st.mana + p.rare_income * est_rare;
                if need > available && st.mana_flask_charges >= p.mf_cost {
                    st.mana_flask_charges -= p.mf_cost;
                    mana_flask_used =
                        p.mana_flask_total * flask_fraction(p.mf_instant, p.mf_duration, est_rare);
                    available += mana_flask_used;
                }
                if need > available + 1e-6 {
                    mana_starved += 1;
                    let mut throttle = available / need;
                    if throttle < 0.28 {
                        throttle = 0.28;
                    }
                    t_rare = est_rare / throttle;
                }
            }
            if p.rare_pays_es != 0 && p.max_es > 0.0 && p.rare_es_drain > 0.1 {
                let es_need = p.rare_es_drain * est_rare;
                let es_avail = st.es + (p.es_regen + p.es_leech) * p.sc_rec * est_rare;
                if es_need > es_avail + 1e-6 {
                    let es_short = es_need - es_avail;
                    let es_rech_rate = p.es_recharge_map_ps * p.sc_rec;
                    let t_es = if es_rech_rate > 1.0 {
                        est_rare + p.es_delay_cfg + es_short / es_rech_rate
                    } else {
                        let mut ethr = es_avail / es_need;
                        if ethr < 0.28 {
                            ethr = 0.28;
                        }
                        est_rare / ethr
                    };
                    if t_es > t_rare {
                        t_rare = t_es;
                    }
                }
            }
            if t_rare > p.boss_timeout_seconds {
                st.dead = true;
                if !st.had_death {
                    st.first_failure_code = 4;
                }
                pack_t += p.boss_timeout_seconds;
                break;
            }

            let net_mana =
                (p.rare_income - p.rare_drain) * est_rare / t_rare + mana_flask_used / t_rare;
            let nl0 = st.life - p.rare_upfront;
            st.life = if nl0 > 1.0 { nl0 } else { 1.0 };
            let ex_raw = p.rare_life_drain * est_rare - p.rare_upfront;
            let extra_life_ps = (if ex_raw > 0.0 { ex_raw } else { 0.0 }) / t_rare;
            let attack_fraction = est_rare / t_rare;
            let mut pause_until = 0.0;
            let mut flask_left = 0.0;
            let mut elapsed = 0.0;

            let shock_r = if p.sc_shock_p > 0.0 && rng.random() < p.sc_shock_p {
                1.20
            } else {
                1.0
            };
            let cc_rare_eff = if rng.random() < 0.22 {
                0.0
            } else {
                p.cc_rare_frac
            };
            let first_atk_t = (rng.uniform(0.24, 1.28) + p.rare_range_buffer * 0.55) / p.sc_mspd;
            let mut atk_t = first_atk_t;
            let mut swing_idx: i32 = 0;

            while atk_t < t_rare && !st.dead {
                map_advance_rare(
                    p,
                    &mut st,
                    atk_t,
                    &mut elapsed,
                    pause_until,
                    attack_fraction,
                    extra_life_ps,
                    net_mana,
                    &mut flask_left,
                );
                if st.life <= 0.0 && !map_handle_death(p, &mut st, 3) {
                    break;
                }
                if atk_t > p.rare_first_hit && cc_rare_eff > 0.0 && rng.random() < cc_rare_eff {
                    atk_t += rng.uniform(1.20, 1.75) / p.sc_mspd;
                    swing_idx += 1;
                    continue;
                }
                let rroll = rng.random();
                let is_p = rroll < 0.45;
                let is_e = (0.45..0.85).contains(&rroll);
                let is_c = rroll >= 0.85;
                let is_heavy = rng.random() < if swing_idx == 0 { 0.28 } else { 0.50 };
                if swing_idx > 0
                    && is_heavy
                    && p.rare_dodge > 0.0
                    && atk_t >= pause_until
                    && rng.random() < p.rare_dodge
                {
                    pause_until = atk_t + p.rare_pause;
                    t_rare += p.rare_pause;
                    atk_t += rng.uniform(1.15, 1.75) / p.sc_mspd;
                    swing_idx += 1;
                    continue;
                }
                let hit_scale = (if is_heavy { 1.0 } else { 0.4 })
                    * if is_e {
                        1.20
                    } else if is_c {
                        0.68
                    } else {
                        1.0
                    };
                let raw_r = p.rare_burst_hit
                    * hit_scale
                    * p.rare_inc_dmg_mult
                    * p.sc_mdmg
                    * rng.uniform(0.82, 1.18);
                st.hit_clock = travel_t + pack_t + atk_t;
                map_apply_discrete_hit(p, &mut st, rng, raw_r, is_p, is_e, is_c, shock_r);
                if st.life <= 0.0 {
                    if !map_handle_death(p, &mut st, 3) {
                        break;
                    }
                } else if st.conv_active > 0.0 {
                    st.es_recharge_delay = 0.0;
                } else if p.has_conv != 0
                    && st.conv_cd_map <= 0.0
                    && st.es < p.max_es * 0.45
                    && p.es_recharge_map_ps > 0.0
                    && st.mana >= p.conv_mana_cost
                    && atk_t >= pause_until
                {
                    st.mana -= p.conv_mana_cost;
                    let cast_seconds = 1.0 / p.conv_cast_rate;
                    pause_until = atk_t + cast_seconds;
                    t_rare += cast_seconds;
                    map_advance_rare(
                        p,
                        &mut st,
                        pause_until,
                        &mut elapsed,
                        pause_until,
                        attack_fraction,
                        extra_life_ps,
                        net_mana,
                        &mut flask_left,
                    );
                    if st.life <= 0.0 {
                        if !map_handle_death(p, &mut st, 3) {
                            break;
                        }
                    } else {
                        st.conv_cd_map = p.conv_cooldown;
                        st.conv_active = if st.es < p.max_es {
                            p.conv_duration
                        } else {
                            0.0
                        };
                        st.conv_cd_pause_map =
                            if st.es < p.max_es || p.conv_early_end_resumes_cd == 0 {
                                p.conv_duration
                            } else {
                                0.0
                            };
                        st.es_recharge_delay = 0.0;
                    }
                }
                atk_t += rng.uniform(1.15, 1.75) / p.sc_mspd;
                swing_idx += 1;
            }
            if st.dead {
                pack_t += elapsed;
                break;
            }
            map_advance_rare(
                p,
                &mut st,
                t_rare,
                &mut elapsed,
                pause_until,
                attack_fraction,
                extra_life_ps,
                net_mana,
                &mut flask_left,
            );
            pack_t += t_rare;
            if st.life <= 0.0 && !map_handle_death(p, &mut st, 3) {
                break;
            }

            travel_t += step_travel;
            let mut rech_win_r = step_travel - st.es_recharge_delay;
            if rech_win_r < 0.0 {
                rech_win_r = 0.0;
            }
            st.es_recharge_delay -= step_travel;
            if st.es_recharge_delay < 0.0 {
                st.es_recharge_delay = 0.0;
            }

            let cd_step = step_travel - st.conv_cd_pause_map;
            if cd_step > 0.0 {
                st.conv_cd_map -= cd_step;
                if st.conv_cd_map < 0.0 {
                    st.conv_cd_map = 0.0;
                }
            }
            st.conv_cd_pause_map -= step_travel;
            if st.conv_cd_pause_map < 0.0 {
                st.conv_cd_pause_map = 0.0;
            }
            st.conv_active -= step_travel;
            if st.conv_active < 0.0 {
                st.conv_active = 0.0;
            }

            if p.has_ghost_dance != 0 {
                let gd_int = if p.ghost_shroud_interval > 0.0 {
                    p.ghost_shroud_interval
                } else {
                    10.1
                };
                let gd_cap = if p.ghost_shroud_cap > 0 {
                    p.ghost_shroud_cap
                } else {
                    3
                };
                if st.ghost_shrouds < gd_cap {
                    st.ghost_shroud_timer += step_travel;
                    while st.ghost_shroud_timer >= gd_int {
                        st.ghost_shroud_timer -= gd_int;
                        if st.ghost_shrouds < gd_cap {
                            st.ghost_shrouds += 1;
                            if st.ghost_shrouds >= gd_cap && p.ghost_timer_runs_at_cap == 0 {
                                st.ghost_shroud_timer = 0.0;
                                break;
                            }
                        }
                    }
                } else if p.ghost_timer_runs_at_cap != 0 {
                    st.ghost_shroud_timer += step_travel;
                    while st.ghost_shroud_timer >= gd_int {
                        st.ghost_shroud_timer -= gd_int;
                    }
                }
            }
            if p.chaos_immune == 0 {
                let mut life_gain = p.life_recharge_map_ps * rech_win_r
                    + running_leech_after_one(
                        p.rare_leech_runs,
                        p.rare_leech_rate_life,
                        p.rare_leech_left_life,
                        step_travel,
                    );
                let mut inst_r = 0.0;
                if p.no_life_flask_recovery == 0 {
                    life_gain += p.passive_life_regen * step_travel + p.rare_life_on_kill;
                    let mut rl_inc = p.lf_gain * FLASK_RARE * p.flask_mult;
                    if p.flask_carry_fractions == 0 {
                        rl_inc = floor_f64(rl_inc);
                    }
                    let nlc = st.life_flask_charges + rl_inc;
                    st.life_flask_charges = if p.lf_capacity < nlc {
                        p.lf_capacity
                    } else {
                        nlc
                    };
                    if st.life < p.max_life * 0.65
                        && st.life_flask_charges >= p.lf_cost
                        && flask_left <= 0.0
                    {
                        st.life_flask_charges -= p.lf_cost;
                        flask_left = p.lf_duration;
                        inst_r += p.life_flask_total * p.lf_instant;
                    }
                    let fstep = if step_travel < flask_left {
                        step_travel
                    } else {
                        flask_left
                    };
                    life_gain += p.life_flask_total * (1.0 - p.lf_instant) * fstep / p.lf_duration;
                }
                let cap_l = if p.max_life > st.life {
                    p.max_life
                } else {
                    st.life
                };
                let nl = st.life + inst_r + life_gain * p.sc_rec;
                st.life = if cap_l < nl { cap_l } else { nl };
            }
            if p.max_es > 0.0 {
                let gstep = if step_travel < st.ghost_regen_timer {
                    step_travel
                } else {
                    st.ghost_regen_timer
                };
                let mut es_gain = p.es_regen * step_travel
                    + p.rare_es_on_kill
                    + running_leech_after_one(
                        p.rare_leech_runs,
                        p.rare_leech_rate_es,
                        p.rare_leech_left_es,
                        step_travel,
                    );
                es_gain += p.stats_evasion * 0.02 * gstep;
                st.ghost_regen_timer -= step_travel;
                if st.ghost_regen_timer < 0.0 {
                    st.ghost_regen_timer = 0.0;
                }
                let ne = st.es + (es_gain + p.es_recharge_map_ps * rech_win_r) * p.sc_rec;
                st.es = if p.es_cap < ne { p.es_cap } else { ne };
                if st.es >= p.es_cap {
                    st.conv_active = 0.0;
                    if p.conv_early_end_resumes_cd != 0 {
                        st.conv_cd_pause_map = 0.0;
                    }
                }
                if map_needs_rest(p, &st) {
                    let stall_rare_es = (if st.es_recharge_delay > 0.0 {
                        st.es_recharge_delay
                    } else {
                        0.0
                    }) + 2.2;
                    travel_t += stall_rare_es;
                    st.es_recharge_delay = 0.0;
                    let ne2 = st.es + p.es_recharge_map_ps * p.sc_rec * 2.2;
                    st.es = if p.es_cap < ne2 { p.es_cap } else { ne2 };
                }
            }
            if st.owed > 0.0 {
                map_pay_prevented(p, &mut st, step_travel);
                if st.life <= 0.0 && !map_handle_death(p, &mut st, 3) {
                    break;
                }
            }
            if p.uses_mana != 0 {
                let mut rm_inc = p.mf_gain * FLASK_RARE * p.flask_mult;
                if p.flask_carry_fractions == 0 {
                    rm_inc = floor_f64(rm_inc);
                }
                let nmc = st.mana_flask_charges + rm_inc;
                st.mana_flask_charges = if p.mf_capacity < nmc {
                    p.mf_capacity
                } else {
                    nmc
                };
                let mana_gain = p.mana_regen * step_travel
                    + p.rare_mana_on_kill
                    + running_leech_after_one(
                        p.rare_leech_runs,
                        p.rare_leech_rate_mana,
                        p.rare_leech_left_mana,
                        step_travel,
                    );
                let nm = st.mana + mana_gain;
                st.mana = if p.max_mana < nm { p.max_mana } else { nm };
            }
        }
    }

    *out = MapRunResult {
        life: st.life,
        es: st.es,
        mana: st.mana,
        life_flask_charges: st.life_flask_charges,
        mana_flask_charges: st.mana_flask_charges,
        es_recharge_delay: st.es_recharge_delay,
        ghost_shrouds: st.ghost_shrouds,
        map_portals_left: st.map_portals_left,
        ghost_shroud_timer: st.ghost_shroud_timer,
        ghost_regen_timer: st.ghost_regen_timer,
        conv_cd_map: st.conv_cd_map,
        conv_active: st.conv_active,
        ton_timer_map: st.ton_timer_map,
        travel_t,
        pack_t,
        portal_penalty_t: st.portal_penalty_t,
        dead: if st.dead { 1 } else { 0 },
        had_death: if st.had_death { 1 } else { 0 },
        mana_starved_contacts: mana_starved,
        first_failure_code: st.first_failure_code,
    };
    0
}
