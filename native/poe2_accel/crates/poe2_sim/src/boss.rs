//! Kernel B: Bit-exact port of `_sim_kernel.c::boss_trial_loop_c`.

use alloc::vec;
use alloc::vec::Vec;

use crate::mt19937::MTState;
use crate::types::{
    apply_hit_damage, corrupted_blood, fresh_boss, mitigate_hit, recover_life, BossScriptC,
    BossTrialParams, BossTrialResult, ScriptActionC, ScriptBarrageC, ScriptMoveC,
    MAX_CLIP_RELOADS_INTERNAL, MAX_LANDING_INTERNAL, MAX_SCRIPT_ACTIONS, MAX_SCRIPT_GROUPS,
    MAX_STAGGER_ITEMS_INTERNAL,
};

#[derive(Clone, Copy, Default)]
struct LandingItem {
    land_t: f64,
    mv: ScriptMoveC,
}

#[derive(Clone, Copy, Default)]
struct StaggerItem {
    t: f64,
    val: f64,
}

#[derive(Clone, Copy, Default)]
struct ClipReloadItem {
    at: f64,
    n: f64,
}

struct ClipClockState<'a> {
    size: f64,
    ammo: f64,
    rate: f64,
    reload_t: f64,
    steady: f64,
    firing_share: f64,
    consume_factor: f64,
    max_window: f64,
    n_parts: usize,
    part_window: &'a [f64],
    part_percent: &'a [f64],
    time: f64,
    reloading: f64,
    n_reloads: usize,
    reloads: [ClipReloadItem; MAX_CLIP_RELOADS_INTERNAL],
}

impl<'a> ClipClockState<'a> {
    fn new(p: &'a BossTrialParams) -> Self {
        let mut s = Self {
            size: 0.0,
            ammo: 0.0,
            rate: 0.0,
            reload_t: 0.0,
            steady: 0.0,
            firing_share: 0.0,
            consume_factor: 1.0,
            max_window: 8.0,
            n_parts: 0,
            part_window: &p.clip_part_window,
            part_percent: &p.clip_part_percent,
            time: 0.0,
            reloading: 0.0,
            n_reloads: 0,
            reloads: [ClipReloadItem::default(); MAX_CLIP_RELOADS_INTERNAL],
        };
        s.reset(p);
        s
    }

    #[inline]
    fn prune(&mut self) {
        let mut w = 0usize;
        for i in 0..self.n_reloads {
            if self.time - self.reloads[i].at < self.max_window {
                self.reloads[w] = self.reloads[i];
                w += 1;
            }
        }
        self.n_reloads = w;
    }

    #[inline]
    fn reset(&mut self, p: &'a BossTrialParams) {
        self.size = p.clip_size;
        self.ammo = p.clip_size;
        self.rate = p.clip_rate;
        self.reload_t = p.clip_reload;
        self.steady = p.clip_steady;
        self.firing_share = p.clip_firing_share;
        self.consume_factor = if p.clip_consume_factor > 0.0 {
            p.clip_consume_factor
        } else {
            1.0
        };
        self.n_parts = p.clip_n_parts.max(0) as usize;
        self.part_window = &p.clip_part_window;
        self.part_percent = &p.clip_part_percent;
        let mut mw = 0.0;
        for i in 0..self.n_parts {
            if self.part_window[i] > mw {
                mw = self.part_window[i];
            }
        }
        self.max_window = if mw > 0.0 { mw } else { 8.0 };
        self.time = 0.0;
        self.reloading = 0.0;
        if p.clip_head_start != 0 {
            self.n_reloads = 1;
            self.reloads[0].at = -1.0;
            self.reloads[0].n = self.size;
        } else {
            self.n_reloads = 0;
        }
    }

    fn advance(&mut self, dt: f64, firing: f64) -> f64 {
        let mut total = 0.0;
        let step_dt = dt / 4.0;
        let ammo_drain = if firing > 0.0 {
            self.rate * step_dt * firing * self.consume_factor
        } else {
            0.0
        };
        for _ in 0..4 {
            self.time += step_dt;
            if self.reloading > 0.0 {
                self.reloading -= step_dt;
                if self.reloading <= 0.0 {
                    if self.n_reloads >= MAX_CLIP_RELOADS_INTERNAL {
                        self.prune();
                        if self.n_reloads >= MAX_CLIP_RELOADS_INTERNAL {
                            for j in 0..(MAX_CLIP_RELOADS_INTERNAL - 1) {
                                self.reloads[j] = self.reloads[j + 1];
                            }
                            self.n_reloads = MAX_CLIP_RELOADS_INTERNAL - 1;
                        }
                    }
                    self.reloads[self.n_reloads].at = self.time;
                    self.reloads[self.n_reloads].n = self.size - self.ammo;
                    self.n_reloads += 1;
                    self.ammo = self.size;
                }
                continue;
            }
            if firing <= 0.0 {
                if self.ammo < 0.5 * self.size {
                    self.reloading = self.reload_t;
                }
                continue;
            }
            let mut more = 1.0;
            for pi in 0..self.n_parts {
                let win = self.part_window[pi];
                let pct = self.part_percent[pi];
                let mut sum_n = crate::kernel_a::PyFloatSum::new();
                for ri in 0..self.n_reloads {
                    if self.time - self.reloads[ri].at < win {
                        sum_n.add(self.reloads[ri].n);
                    }
                }
                more *= 1.0 + pct / 100.0 * sum_n.result();
            }
            total += more / self.steady / self.firing_share / 4.0;
            self.ammo -= ammo_drain;
            if self.ammo <= 0.0 {
                self.ammo = 0.0;
                self.reloading = self.reload_t;
            }
        }
        if self.n_reloads > 0 {
            self.prune();
        }
        total
    }
}

#[derive(Clone, Copy, Default)]
struct UseRecentPair {
    new_c: i32,
    crit_c: i32,
}

struct UseClockState {
    rate: f64,
    crit: f64,
    bonus: f64,
    lost: f64,
    dt: f64,
    ailments: bool,
    chance: f64,
    ordinary: f64,
    rolls: f64,
    many: f64,
    limit: i32,
    steps: usize,
    each: i32,

    part: f64,
    total: i32,
    critical: i32,
    now: f64,
    head: usize,
}

impl UseClockState {
    #[inline]
    fn reset(&mut self, recent: &mut [UseRecentPair]) {
        self.part = 0.0;
        self.total = 0;
        self.critical = 0;
        self.now = 0.0;
        self.head = 0;
        if self.ailments {
            for slot in recent[..self.steps].iter_mut() {
                *slot = UseRecentPair::default();
            }
        }
    }

    #[inline]
    fn strength(&self, burning: f64, critical: f64) -> f64 {
        let mut more = 1.0;
        if self.rolls != 0.0 && burning > 1.0 {
            more = 1.0 + self.rolls * (1.0 - 1.0 / burning) / (1.0 - 1.0 / self.many);
        }
        let b_lim = if (self.limit as f64) < burning {
            self.limit as f64
        } else {
            burning
        };
        let c_lim = if (self.limit as f64) < critical {
            self.limit as f64
        } else {
            critical
        };
        self.ordinary * more * (b_lim + self.bonus * c_lim)
    }

    #[inline]
    fn advance(
        &mut self,
        recent: &mut [UseRecentPair],
        use_rng: &mut MTState,
        share: f64,
        target: bool,
    ) -> (f64, f64) {
        self.part += self.rate * share * self.dt;
        let landed = self.part as i32;
        self.part -= landed as f64;
        let mut hits = 0.0;
        let mut new_c = 0;
        let mut crit_c = 0;
        let n_iter = if target { landed } else { 0 };
        for _ in 0..n_iter {
            let is_crit = if use_rng.random() < self.crit { 1 } else { 0 };
            hits += 1.0 + self.bonus * (is_crit as f64);
            if self.ailments && (self.chance >= 1.0 || use_rng.random() < self.chance) {
                new_c += self.each;
                crit_c += is_crit * self.each;
            }
        }
        let mut burns = 0.0;
        if self.ailments {
            burns = self.now;
            let gone = recent[self.head];
            recent[self.head] = UseRecentPair { new_c, crit_c };
            self.head += 1;
            if self.head >= self.steps {
                self.head = 0;
            }
            if new_c != 0 || gone.new_c != 0 {
                self.total += new_c - gone.new_c;
                self.critical += crit_c - gone.crit_c;
                self.now = self.strength(self.total as f64, self.critical as f64);
            }
            burns = if target { 0.5 * (burns + self.now) } else { 0.0 };
        }
        (hits / (1.0 + self.crit * self.bonus) / (self.rate * self.dt), burns)
    }
}

struct ScriptRunState {
    is_later: bool,
    ready_at: [f64; MAX_SCRIPT_GROUPS],
    landing: [LandingItem; MAX_LANDING_INTERNAL],
    n_landing: usize,
    next_action: f64,
    arena_t: f64,
    corridor_at: f64,
    chain_at: f64,
    arena_hit_at: f64,
    away_at: f64,
    away_timer: f64,
    had_corridor: bool,
    barrage: ScriptBarrageC,
    cur_move: ScriptMoveC,
}

impl Default for ScriptRunState {
    fn default() -> Self {
        Self {
            is_later: false,
            ready_at: [0.0; MAX_SCRIPT_GROUPS],
            landing: [LandingItem::default(); MAX_LANDING_INTERNAL],
            n_landing: 0,
            next_action: 0.0,
            arena_t: 0.0,
            corridor_at: f64::INFINITY,
            chain_at: f64::INFINITY,
            arena_hit_at: f64::INFINITY,
            away_at: f64::INFINITY,
            away_timer: 0.0,
            had_corridor: false,
            barrage: ScriptBarrageC::default(),
            cur_move: ScriptMoveC::default(),
        }
    }
}

impl ScriptRunState {
    fn begin_action(
        &mut self,
        action: &ScriptActionC,
        active_t: f64,
        boss_interval_mult: f64,
        rng: &mut MTState,
    ) -> bool {
        let n_hits = action.n_hits.max(0) as usize;
        for i in 0..n_hits {
            if self.n_landing >= MAX_LANDING_INTERNAL {
                return false;
            }
            self.landing[self.n_landing] = LandingItem {
                land_t: active_t + action.hits[i].windup * boss_interval_mult,
                mv: action.hits[i],
            };
            self.n_landing += 1;
        }
        let walk = if rng.random() < 0.15 {
            rng.uniform(1.4, 2.2)
        } else {
            0.0
        };
        self.next_action = active_t + (action.busy + walk) * boss_interval_mult;
        true
    }

    #[allow(clippy::too_many_arguments)]
    fn opening(
        &mut self,
        sc: &BossScriptC,
        active_t: f64,
        boss_interval_mult: f64,
        rng: &mut MTState,
        next_hit: &mut f64,
        next_slam: &mut f64,
    ) -> bool {
        self.is_later = false;
        self.ready_at = [0.0; MAX_SCRIPT_GROUPS];
        self.n_landing = 0;
        self.next_action = active_t;
        if sc.beam_index >= 0 {
            let beam = &sc.opening[sc.beam_index as usize];
            self.ready_at[beam.group_id as usize] = active_t + beam.cooldown;
            if !self.begin_action(beam, active_t, boss_interval_mult, rng) {
                return false;
            }
        }
        *next_hit = f64::INFINITY;
        *next_slam = f64::INFINITY;
        self.arena_t = 0.0;
        self.chain_at = f64::INFINITY;
        self.arena_hit_at = f64::INFINITY;
        self.away_at = f64::INFINITY;
        self.away_timer = 0.0;
        self.had_corridor = sc.has_corridor != 0 && rng.random() < sc.corridor.chance;
        self.corridor_at = if self.had_corridor {
            sc.corridor_at
        } else {
            f64::INFINITY
        };
        true
    }

    #[inline]
    fn start_barrage(&mut self, which: &ScriptBarrageC, slam_dodge_p: f64, rng: &mut MTState) {
        self.barrage = *which;
        if rng.random() >= slam_dodge_p {
            let idx = rng.randbelow(which.count as u32);
            self.arena_hit_at = self.arena_t + which.windup + which.spacing * (idx as f64);
        }
    }

    fn choose_action<'a>(
        &mut self,
        sc: &'a BossScriptC,
        active_t: f64,
        rng: &mut MTState,
    ) -> Option<&'a ScriptActionC> {
        let acts = if self.is_later {
            &sc.later
        } else {
            &sc.opening
        };
        let n_acts = (if self.is_later {
            sc.n_later
        } else {
            sc.n_opening
        })
        .max(0) as usize;
        let mut ready_idx = [0usize; MAX_SCRIPT_ACTIONS];
        let mut n_ready = 0usize;
        for i in 0..n_acts {
            if self.ready_at[acts[i].group_id as usize] <= active_t {
                ready_idx[n_ready] = i;
                n_ready += 1;
            }
        }
        if n_ready == 0 {
            return None;
        }
        let pick = rng.randbelow(n_ready as u32) as usize;
        let chosen = &acts[ready_idx[pick]];
        self.ready_at[chosen.group_id as usize] = active_t + chosen.cooldown;
        Some(chosen)
    }
}

/// Bit-exact port of `_sim_kernel.c::boss_trial_loop_c`.
/// Returns `0` on success, `-1` on capacity overflow (matching C error returns).
pub fn boss_trial_loop(
    p: &BossTrialParams,
    sc: Option<&BossScriptC>,
    rng: &mut MTState,
    mut use_rng: Option<&mut MTState>,
    out: &mut BossTrialResult,
) -> i32 {
    *out = BossTrialResult::default();
    let has_script = matches!(sc, Some(s) if s.has_script != 0);
    let dt = p.dt;
    let max_life = p.max_life;
    let max_es = p.max_es;
    let es_cap = p.es_cap;
    let max_mana = p.max_mana;
    let pool = p.pool;
    let mom_frac = p.mom_frac;
    let chaos_es_mult = p.chaos_es_mult;

    let mut uclock = UseClockState {
        rate: p.use_rate,
        crit: p.use_crit,
        bonus: p.use_bonus,
        lost: p.use_lost,
        dt,
        ailments: p.use_ailments != 0,
        chance: p.use_chance,
        ordinary: p.use_ordinary,
        rolls: p.use_rolls,
        many: p.use_many,
        limit: p.use_limit,
        steps: p.use_steps.max(0) as usize,
        each: p.use_each,
        part: 0.0,
        total: 0,
        critical: 0,
        now: 0.0,
        head: 0,
    };
    let mut stack_recent = [UseRecentPair::default(); 256];
    let mut heap_recent: Vec<UseRecentPair> = if p.has_uses != 0 && uclock.ailments && uclock.steps > 256 {
        vec![UseRecentPair::default(); uclock.steps]
    } else {
        Vec::new()
    };

    let mut cclock = ClipClockState::new(p);
    let mut delayed_hits = [StaggerItem::default(); MAX_STAGGER_ITEMS_INTERNAL];
    let mut stagger_dots = [StaggerItem::default(); MAX_STAGGER_ITEMS_INTERNAL];
    let mut sstate: ScriptRunState;
    let mut status: i32 = 0;

    for _run_i in 0..p.runs {
        let mut recent_until = f64::NEG_INFINITY;
        out.completed_runs += 1;

        let mut boss_hp = p.boss_hp;
        let mut life = p.init_life;
        let mut es = p.init_es;
        let mut mana = p.init_mana;
        let mut life_flask_charges = p.init_life_flask_charges;
        let mut mana_flask_charges = p.init_mana_flask_charges;
        let mut es_recharge_delay = p.init_es_recharge_delay;
        let mut ghost_shrouds = p.init_ghost_shrouds;
        let mut conv_cd = p.init_conv_cd;

        let mut infernal_flame = 0.0;
        let mut infernal_idle_timer = 0.0;
        let mut life_flask_timer = 0.0;
        let mut mana_flask_timer = 0.0;
        let mut corrupted = 0.0;
        let mut n_delayed: usize = 0;
        let mut n_sdots: usize = 0;

        let mut ghost_shroud_timer = p.init_ghost_shroud_timer;
        let mut ghost_regen_timer = p.init_ghost_regen_timer;
        let mut conv_uninterruptible = p.init_conv_uninterruptible;
        let mut conv_cd_pause = p.init_conv_uninterruptible;
        let mut conv_cast = 0.0;
        let mut ton_timer = p.init_ton_timer;
        let mut dodge_pause_timer = 0.0;
        let mut dodge_ready = 0.0;
        let mut es_rest = 0.0;

        let mut cc_buildup = 0.0;
        let mut cc_procs: i32 = 0;
        let mut cc_threshold = 1.0;
        let mut boss_cc_timer = 0.0;

        let mut t = 0.0;
        let mut active_t = 0.0;
        let mut next_hit = p.eff_boss_hit_interval * rng.uniform(0.85, 1.15);
        let mut next_slam = p.eff_boss_slam_interval * rng.uniform(0.90, 1.10);

        sstate = ScriptRunState::default();
        if let Some(script) = sc {
            if has_script {
                sstate.barrage = script.chain;
                if !sstate.opening(
                    script,
                    active_t,
                    p.boss_interval_mult,
                    rng,
                    &mut next_hit,
                    &mut next_slam,
                ) {
                    status = -1;
                    break;
                }
            }
        }

        let mut phase_idx: usize = 0;
        let mut phase_stall = 0.0;
        let mut pending_post_phase_scripted = false;

        let mut active_ticks: i32 = 0;
        let mut mana_ok_ticks: i32 = 0;
        let mut damage_dealt = 0.0;
        let mut attempt_from = 0.0;
        let mut best_attempt = 0.0;
        let mut met_at = 0.0;
        let mut dead = false;
        let mut had_death = false;
        let mut portals_left = p.extra_portals;

        if p.has_clips != 0 {
            cclock.reset(p);
        }
        if p.has_uses != 0 {
            let buf: &mut [UseRecentPair] = if uclock.ailments && uclock.steps > 256 {
                &mut heap_recent
            } else {
                &mut stack_recent
            };
            uclock.reset(buf);
        }

        macro_rules! portal_reset {
            () => {
                if portals_left > 0 {
                    portals_left -= 1;
                    let cur_attempt = damage_dealt - attempt_from;
                    if cur_attempt > best_attempt {
                        best_attempt = cur_attempt;
                    }
                    attempt_from = damage_dealt;
                    boss_hp = p.boss_hp;
                    phase_idx = 0;
                    phase_stall = 0.0;
                    boss_cc_timer = 0.0;
                    cc_buildup = 0.0;
                    pending_post_phase_scripted = false;
                    cc_procs = 0;
                    cc_threshold = 1.0;
                    if let Some(script) = sc {
                        if has_script {
                            if !sstate.opening(
                                script,
                                active_t,
                                p.boss_interval_mult,
                                rng,
                                &mut next_hit,
                                &mut next_slam,
                            ) {
                                status = -1;
                                dead = true;
                            }
                        }
                    }
                    if status == 0 {
                        if p.has_clips != 0 {
                            cclock.reset(p);
                        }
                        if p.has_uses != 0 {
                            let buf: &mut [UseRecentPair] =
                                if uclock.ailments && uclock.steps > 256 {
                                    &mut heap_recent
                                } else {
                                    &mut stack_recent
                                };
                            uclock.reset(buf);
                        }
                        t += 10.0;
                        met_at = t;
                        life = max_life;
                        es = max_es;
                        mana = max_mana;
                        infernal_flame = 0.0;
                        infernal_idle_timer = 0.0;
                        life_flask_charges = if p.no_life_flask_recovery != 0 {
                            0.0
                        } else {
                            p.lf_capacity
                        };
                        mana_flask_charges = p.mf_capacity;
                        life_flask_timer = 0.0;
                        mana_flask_timer = 0.0;
                        es_recharge_delay = 0.0;
                        ghost_shrouds = p.reset_ghost_shrouds;
                        ghost_shroud_timer = 0.0;
                        ghost_regen_timer = 0.0;
                        conv_cast = 0.0;
                        conv_uninterruptible = 0.0;
                        conv_cd_pause = 0.0;
                        es_rest = 0.0;
                        dodge_pause_timer = 0.0;
                        corrupted = 0.0;
                        n_delayed = 0;
                        n_sdots = 0;
                    }
                } else {
                    dead = true;
                }
            };
        }

        let n_phase_breaks = p.n_phase_breaks.max(0) as usize;

        while t < p.boss_timeout_seconds && boss_hp > 0.0 && !dead {
            t += dt;
            if conv_uninterruptible > 0.0 {
                conv_uninterruptible -= dt;
                if conv_uninterruptible < 0.0 {
                    conv_uninterruptible = 0.0;
                }
            }
            if conv_cd_pause > 0.0 {
                conv_cd_pause -= dt;
                if conv_cd_pause < 0.0 {
                    conv_cd_pause = 0.0;
                }
            } else if conv_cd > 0.0 {
                conv_cd -= dt;
                if conv_cd < 0.0 {
                    conv_cd = 0.0;
                }
            }

            if has_script && boss_cc_timer <= 0.0 {
                let script = sc.unwrap();
                sstate.arena_t += dt;
                if sstate.arena_t >= sstate.corridor_at {
                    sstate.chain_at = sstate.corridor_at + script.chain_after;
                    sstate.corridor_at = f64::INFINITY;
                    phase_stall += script.corridor.immune;
                    sstate.start_barrage(&script.corridor, p.slam_dodge_p, rng);
                } else if sstate.arena_t >= sstate.chain_at {
                    sstate.chain_at = f64::INFINITY;
                    if !sstate.is_later {
                        phase_stall += script.chain.immune;
                        sstate.start_barrage(&script.chain, p.slam_dodge_p, rng);
                    }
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
                if ghost_shrouds < gd_cap {
                    ghost_shroud_timer += dt;
                    if ghost_shroud_timer >= gd_int {
                        ghost_shroud_timer -= gd_int;
                        ghost_shrouds += 1;
                        if ghost_shrouds >= gd_cap && p.ghost_timer_runs_at_cap == 0 {
                            ghost_shroud_timer = 0.0;
                        }
                    }
                } else if p.ghost_timer_runs_at_cap != 0 {
                    ghost_shroud_timer += dt;
                    if ghost_shroud_timer >= gd_int {
                        ghost_shroud_timer -= gd_int;
                    }
                }
            }

            if p.has_time_of_need != 0 && p.no_life_flask_recovery == 0 {
                ton_timer += dt;
                if ton_timer >= 8.1 {
                    ton_timer -= 8.1;
                    let cap_l = if max_life > life { max_life } else { life };
                    let nl = life + 628.0 * p.rec_m;
                    life = if cap_l < nl { cap_l } else { nl };
                }
            }

            if p.lf_regen != 0.0 || p.mf_regen != 0.0 {
                if p.no_life_flask_recovery == 0 {
                    let nc = life_flask_charges + p.lf_regen * dt;
                    life_flask_charges = if p.lf_capacity < nc { p.lf_capacity } else { nc };
                }
                let nmc = mana_flask_charges + p.mf_regen * dt;
                mana_flask_charges = if p.mf_capacity < nmc { p.mf_capacity } else { nmc };
            }

            if life_flask_timer > 0.0 && p.no_life_flask_recovery == 0 {
                let step = if dt < life_flask_timer { dt } else { life_flask_timer };
                if life < max_life {
                    let nl = life + p.life_flask_rate * step;
                    life = if max_life < nl { max_life } else { nl };
                }
                if life < max_life || p.lf_lasts != 0 {
                    life_flask_timer -= dt;
                    if life_flask_timer < 0.0 {
                        life_flask_timer = 0.0;
                    }
                } else {
                    life_flask_timer = 0.0;
                }
            }
            if mana_flask_timer > 0.0 && p.blood_magic == 0 && p.has_infernal_flame == 0 {
                let step = if dt < mana_flask_timer { dt } else { mana_flask_timer };
                if mana < max_mana {
                    let nm = mana + p.mana_flask_rate * step;
                    mana = if max_mana < nm { max_mana } else { nm };
                }
                if mana < max_mana || p.mf_lasts != 0 {
                    mana_flask_timer -= dt;
                    if mana_flask_timer < 0.0 {
                        mana_flask_timer = 0.0;
                    }
                } else {
                    mana_flask_timer = 0.0;
                }
            }

            if p.arena_dot_eff_ps > 0.0 {
                if es <= 0.0 && mom_frac == 0.0 {
                    life -= p.arena_tick;
                } else {
                    apply_hit_damage(
                        p.arena_tick,
                        &mut es,
                        &mut mana,
                        &mut life,
                        mom_frac,
                        false,
                        false,
                        p.eternal_life != 0,
                        false,
                        chaos_es_mult,
                    );
                }
                if life <= 0.0 {
                    had_death = true;
                    out.attrition_deaths += 1;
                    portal_reset!();
                    if status != 0 {
                        break;
                    }
                    continue;
                }
            }

            if p.has_conv != 0
                && conv_cd <= 0.0
                && conv_cast <= 0.0
                && conv_uninterruptible <= 0.0
                && dodge_pause_timer <= 0.0
                && es < max_es * 0.45
                && p.es_recharge_ps > 0.0
                && mana >= p.conv_mana_cost
            {
                mana -= p.conv_mana_cost;
                conv_cast = 1.0 / p.conv_cast_rate;
            }

            if phase_stall > 0.0 {
                phase_stall -= dt;
                if phase_stall < 0.0 {
                    phase_stall = 0.0;
                }
                if p.has_clips != 0 {
                    cclock.advance(dt, 0.0);
                }
                if p.has_uses != 0 {
                    let buf: &mut [UseRecentPair] = if uclock.ailments && uclock.steps > 256 {
                        &mut heap_recent
                    } else {
                        &mut stack_recent
                    };
                    let u_rng = use_rng.as_deref_mut().expect("use_rng required when has_uses != 0");
                    let _ = uclock.advance(buf, u_rng, 0.0, false);
                }
                if p.has_infernal_flame != 0 {
                    infernal_idle_timer += dt;
                    if infernal_idle_timer >= 2.0 && infernal_flame > 0.0 {
                        infernal_flame -= p.max_infernal_flame * 0.25 * dt;
                        if infernal_flame < 0.0 {
                            infernal_flame = 0.0;
                        }
                    }
                }
                if phase_stall <= 0.0 && pending_post_phase_scripted {
                    pending_post_phase_scripted = false;
                    if !has_script {
                        let target_slam = active_t + 1.0;
                        if target_slam < next_slam {
                            next_slam = target_slam;
                        }
                    }
                }
            } else {
                active_ticks += 1;
                if boss_cc_timer <= 0.0 {
                    active_t += dt;
                }

                let mut dodge_dps_scale = 1.0;
                if dodge_pause_timer > 0.0 {
                    dodge_pause_timer -= dt;
                    if dodge_pause_timer < 0.0 {
                        dodge_pause_timer = 0.0;
                    }
                    dodge_dps_scale = if p.is_passive_dmg != 0 { 0.90 } else { 0.0 };
                }
                if conv_cast > 0.0 {
                    dodge_dps_scale = 0.0;
                }
                let mut away = false;
                if has_script {
                    let script = sc.unwrap();
                    sstate.away_at -= dt;
                    if sstate.away_at <= 0.0 {
                        sstate.away_at = f64::INFINITY;
                        sstate.away_timer = script.away;
                    }
                    if sstate.away_timer > 0.0 {
                        sstate.away_timer -= dt;
                        dodge_dps_scale = 0.0;
                        away = true;
                    }
                }

                if p.mana_gain < 0.0 {
                    mana += p.mana_gain;
                    if mana < 0.0 {
                        mana = 0.0;
                    }
                } else if mana < max_mana {
                    mana += p.mana_gain;
                    if mana >= max_mana {
                        mana = max_mana;
                    }
                }

                if p.life_remnant_gain != 0.0 && dodge_dps_scale > 0.0 {
                    let mut cap_l = max_life * 1.5;
                    if life > cap_l {
                        cap_l = life;
                    }
                    let nl = life + p.life_remnant_gain;
                    life = if cap_l < nl { cap_l } else { nl };
                }

                if p.blood_magic == 0
                    && p.has_infernal_flame == 0
                    && (p.mana_needed > 0.1 || p.upkeep > 0.0)
                    && mana < p.mana_flask_at
                    && mana_flask_timer <= 0.0
                    && mana_flask_charges >= p.mf_cost
                {
                    mana_flask_charges -= p.mf_cost;
                    mana_flask_timer = p.mf_duration;
                    let nm0 = mana + p.mf_instant * p.mana_flask_total;
                    mana = if max_mana < nm0 { max_mana } else { nm0 };
                    let step = if dt < mana_flask_timer {
                        dt
                    } else {
                        mana_flask_timer
                    };
                    let nm1 = mana + p.mana_flask_rate * step;
                    mana = if max_mana < nm1 { max_mana } else { nm1 };
                    if mana < max_mana || p.mf_lasts != 0 {
                        mana_flask_timer -= dt;
                        if mana_flask_timer < 0.0 {
                            mana_flask_timer = 0.0;
                        }
                    } else {
                        mana_flask_timer = 0.0;
                    }
                }

                let mut ramp = fresh_boss(t - met_at);
                let mut working_share = 0.0;
                let es_sac_paid = p.es_sacrifice_ps > 0.0
                    && es >= max_es * p.es_sacrifice_pct_on_cast / 100.0;
                if p.es_sacrifice_ps > 0.0 && !es_sac_paid {
                    ramp /= 1.0 + p.es_sacrifice_more / 100.0;
                }

                if p.has_clips != 0 {
                    let firing = if away {
                        0.0
                    } else {
                        p.base_uptime * dodge_dps_scale
                    };
                    ramp *= cclock.advance(dt, firing);
                }
                if p.pays_es != 0 {
                    if es_rest > 0.0 {
                        es_rest = if es < max_es { es_rest - dt } else { 0.0 };
                        dodge_dps_scale = 0.0;
                    } else if es < p.es_cost_drain_ps * dt {
                        es_rest = p.es_pause;
                        dodge_dps_scale = 0.0;
                    }
                }

                if dodge_dps_scale <= 0.0 {
                    mana_ok_ticks += 1;
                } else if mana >= p.mana_needed || p.mana_needed <= 0.1 {
                    if p.mana_needed > 0.0 {
                        mana -= p.mana_needed;
                        if mana < 0.0 {
                            mana = 0.0;
                        }
                    }
                    mana_ok_ticks += 1;
                    let uptime = p.base_uptime * dodge_dps_scale;
                    if p.life_spend_ps > 0.0 && p.eternal_life != 0 && es > 0.0 {
                        // cannot pay Life cost while Eternal Life locks Life above 0 ES
                    } else {
                        working_share = uptime;
                        let dmg =
                            p.flows * p.damage_tick * uptime * ramp * rng.uniform(0.92, 1.08);
                        boss_hp -= dmg;
                        damage_dealt += dmg;
                        if p.life_spend_ps > 0.0 {
                            life -= p.life_spend_ps * dt * uptime;
                        }
                    }
                    if es_sac_paid {
                        es -= p.es_sacrifice_ps * dt * uptime;
                        if es < 0.0 {
                            es = 0.0;
                        }
                    }
                    if p.es_loss_ps > 0.0 {
                        es -= p.es_loss_ps * dt * uptime;
                        if es < 0.0 {
                            es = 0.0;
                        }
                    }
                    if p.es_cost_drain_ps > 0.0 && es > 0.0 {
                        es -= p.es_cost_drain_ps * dt * uptime;
                        if es < 0.0 {
                            es = 0.0;
                        }
                        if p.pays_es != 0 {
                            es_recharge_delay = p.es_delay_cfg;
                        }
                    }
                    if p.self_ignite_dps > 0.0 {
                        apply_hit_damage(
                            p.self_ignite_dps * dt,
                            &mut es,
                            &mut mana,
                            &mut life,
                            mom_frac,
                            false,
                            false,
                            p.eternal_life != 0,
                            false,
                            chaos_es_mult,
                        );
                    }
                    if p.has_infernal_flame != 0 {
                        let flame_gain = p.raw_skill_cost * uptime;
                        if flame_gain > 0.0 {
                            infernal_flame += flame_gain;
                            infernal_idle_timer = 0.0;
                            if infernal_flame >= p.max_infernal_flame {
                                infernal_flame = 0.0;
                                apply_hit_damage(
                                    p.infernal_nuke,
                                    &mut es,
                                    &mut mana,
                                    &mut life,
                                    mom_frac,
                                    false,
                                    false,
                                    p.eternal_life != 0,
                                    false,
                                    chaos_es_mult,
                                );
                            }
                        } else {
                            infernal_idle_timer += dt;
                            if infernal_idle_timer >= 2.0 && infernal_flame > 0.0 {
                                infernal_flame -= p.max_infernal_flame * 0.25 * dt;
                                if infernal_flame < 0.0 {
                                    infernal_flame = 0.0;
                                }
                            }
                        }
                    }
                    if p.can_overleech != 0 {
                        life = recover_life(
                            life,
                            max_life,
                            p.life_gain_tick * uptime,
                            p.leech_tick * uptime,
                            p.life_leech_overflow != 0,
                            p.has_paid_overflow_fraction != 0,
                            p.paid_overflow_fraction,
                            p.life_leech_full_factor,
                        );
                    } else if life < max_life {
                        life += p.life_gain_tick * uptime;
                        if life > max_life {
                            life = max_life;
                        }
                    }
                    if max_es > 0.0 && p.es_leech_tick > 0.0 {
                        let ne = es + p.es_leech_tick * uptime;
                        es = if es_cap < ne { es_cap } else { ne };
                    }
                } else {
                    let denom_m = if p.mana_needed > 1e-6 {
                        p.mana_needed
                    } else {
                        1e-6
                    };
                    let ratio = mana / denom_m;
                    mana = 0.0;
                    let cap_up = if p.base_uptime < 0.65 {
                        p.base_uptime
                    } else {
                        0.65
                    };
                    let uptime = cap_up * ratio * dodge_dps_scale;
                    working_share = uptime;
                    let dmg = p.flows * p.damage_tick * uptime * ramp;
                    boss_hp -= dmg;
                    damage_dealt += dmg;
                    life = recover_life(
                        life,
                        max_life,
                        p.life_gain_tick * uptime,
                        p.leech_tick * uptime,
                        p.life_leech_overflow != 0,
                        p.has_paid_overflow_fraction != 0,
                        p.paid_overflow_fraction,
                        p.life_leech_full_factor,
                    );
                }

                if p.has_uses != 0 {
                    let buf: &mut [UseRecentPair] = if uclock.ailments && uclock.steps > 256 {
                        &mut heap_recent
                    } else {
                        &mut stack_recent
                    };
                    let u_rng = use_rng.as_deref_mut().expect("use_rng required when has_uses != 0");
                    let (uh, ub) = uclock.advance(buf, u_rng, working_share, !away);
                    let dmg = ((1.0 - p.flows) * p.damage_tick * uh + p.ailment_tick * ub) * ramp;
                    boss_hp -= dmg;
                    damage_dealt += dmg;
                }

                if p.cc_rate_per_s > 0.0
                    && boss_cc_timer <= 0.0
                    && boss_hp > 0.0
                    && working_share > 0.0
                {
                    cc_buildup += (p.cc_rate_per_s * dt) * working_share;
                    if cc_buildup >= cc_threshold {
                        cc_buildup = 0.0;
                        boss_cc_timer = p.cc_duration_s;
                        cc_procs += 1;
                        cc_threshold = 1.0 + 5.0 * (cc_procs as f64);
                    }
                } else if boss_cc_timer > 0.0 {
                    boss_cc_timer -= dt;
                    if boss_cc_timer < 0.0 {
                        boss_cc_timer = 0.0;
                    }
                }

                while phase_idx < n_phase_breaks && boss_hp <= p.phase_breaks[phase_idx] {
                    phase_idx += 1;
                    phase_stall = 2.5;
                    if has_script {
                        let script = sc.unwrap();
                        boss_hp = p.boss_hp;
                        phase_stall = script.downtime;
                        boss_cc_timer = 0.0;
                        sstate.is_later = true;
                        sstate.ready_at = [0.0; MAX_SCRIPT_GROUPS];
                        sstate.n_landing = 0;
                        sstate.next_action = active_t;
                        sstate.away_at = if script.away != 0.0 {
                            rng.uniform(0.0, script.away_within)
                        } else {
                            f64::INFINITY
                        };
                        if script.has_chain != 0
                            && !sstate.had_corridor
                            && rng.random() < script.chain.chance
                        {
                            sstate.start_barrage(&script.chain, p.slam_dodge_p, rng);
                        }
                    }
                    if p.scripted_post_phase_attack != 0 && phase_idx >= n_phase_breaks {
                        pending_post_phase_scripted = true;
                    }
                }
            }

            // Passive recovery
            if life < max_life {
                life += p.life_regen_tick;
                if life >= max_life {
                    life = max_life;
                }
            }
            if p.life_recharge_ps > 0.0 && es_recharge_delay <= 0.0 {
                let cap_l = if max_life > life { max_life } else { life };
                let nl = life + p.life_recharge_ps * dt;
                life = if cap_l < nl { cap_l } else { nl };
            }
            if max_es > 0.0 {
                if p.es_regen_tick > 0.0 {
                    let ne = es + p.es_regen_tick;
                    es = if es_cap < ne { es_cap } else { ne };
                }
                if ghost_regen_timer > 0.0 {
                    let step = if dt < ghost_regen_timer {
                        dt
                    } else {
                        ghost_regen_timer
                    };
                    let ne = es + (p.stats_evasion * 0.02) * p.rec_m * step;
                    es = if es_cap < ne { es_cap } else { ne };
                    ghost_regen_timer -= dt;
                    if ghost_regen_timer < 0.0 {
                        ghost_regen_timer = 0.0;
                    }
                }
                if es_recharge_delay > 0.0 && conv_uninterruptible <= 0.0 {
                    es_recharge_delay -= dt;
                } else if p.es_recharge_ps > 0.0 {
                    let ne = es + p.es_recharge_ps * dt;
                    es = if max_es < ne { max_es } else { ne };
                }
                if conv_cast > 0.0 {
                    conv_cast -= dt;
                    if conv_cast < 0.0 {
                        conv_cast = 0.0;
                    }
                    if conv_cast <= 0.0 && p.has_conv != 0 {
                        conv_cd = p.conv_cooldown;
                        conv_uninterruptible = p.conv_duration;
                        conv_cd_pause = p.conv_duration;
                        es_recharge_delay = 0.0;
                    }
                }
                if es >= max_es {
                    conv_uninterruptible = 0.0;
                    if p.conv_early_end_resumes_cd != 0 {
                        conv_cd_pause = 0.0;
                    }
                }
            } else if es_recharge_delay > 0.0 {
                es_recharge_delay -= dt;
            }

            // Resolve due delayed-damage stagger hits & DoTs
            if n_delayed > 0 {
                let mut kept = 0usize;
                for i in 0..n_delayed {
                    if t >= delayed_hits[i].t {
                        if conv_uninterruptible <= 0.0 {
                            es_recharge_delay = p.es_delay_cfg;
                        }
                        apply_hit_damage(
                            delayed_hits[i].val,
                            &mut es,
                            &mut mana,
                            &mut life,
                            mom_frac,
                            false,
                            false,
                            p.eternal_life != 0,
                            false,
                            chaos_es_mult,
                        );
                    } else {
                        delayed_hits[kept] = delayed_hits[i];
                        kept += 1;
                    }
                }
                n_delayed = kept;
            }
            if n_sdots > 0 {
                let mut kept = 0usize;
                let mut dot_tick = 0.0;
                for i in 0..n_sdots {
                    if t <= stagger_dots[i].t {
                        dot_tick += stagger_dots[i].val * dt;
                        stagger_dots[kept] = stagger_dots[i];
                        kept += 1;
                    }
                }
                n_sdots = kept;
                if dot_tick > 0.0 && !(p.eternal_life != 0 && es > 0.0) {
                    if mom_frac > 0.0 && mana > 0.0 {
                        let want = dot_tick * mom_frac;
                        let mana_abs = if mana < want { mana } else { want };
                        mana -= mana_abs;
                        dot_tick -= mana_abs;
                    }
                    life -= dot_tick;
                }
            }
            if life <= 0.0 {
                had_death = true;
                out.attrition_deaths += 1;
                portal_reset!();
                if status != 0 {
                    break;
                }
                continue;
            }

            // Emergency life flask
            if p.no_life_flask_recovery == 0
                && life < p.life_flask_at
                && life_flask_timer <= 0.0
                && life_flask_charges >= p.lf_cost
            {
                life_flask_charges -= p.lf_cost;
                life_flask_timer = p.lf_duration;
                let cap_l = if max_life > life { max_life } else { life };
                let nl = life + p.life_flask_instant_amt;
                life = if cap_l < nl { cap_l } else { nl };
            }

            // Incoming normal boss hit
            if has_script {
                let script = sc.unwrap();
                next_hit = f64::INFINITY;
                next_slam = f64::INFINITY;
                let able = boss_hp > 0.0 && phase_stall <= 0.0 && boss_cc_timer <= 0.0;
                if able && active_t >= sstate.next_action {
                    if let Some(act) = sstate.choose_action(script, active_t, rng) {
                        if !sstate.begin_action(act, active_t, p.boss_interval_mult, rng) {
                            status = -1;
                            break;
                        }
                    }
                }
                if able && sstate.n_landing > 0 {
                    let mut min_i = 0usize;
                    for li in 1..sstate.n_landing {
                        if sstate.landing[li].land_t < sstate.landing[min_i].land_t {
                            min_i = li;
                        }
                    }
                    if sstate.landing[min_i].land_t <= active_t {
                        sstate.cur_move = sstate.landing[min_i].mv;
                        for li in min_i..(sstate.n_landing - 1) {
                            sstate.landing[li] = sstate.landing[li + 1];
                        }
                        sstate.n_landing -= 1;
                        if sstate.cur_move.heavy != 0 {
                            next_slam = active_t;
                        } else {
                            next_hit = active_t;
                        }
                    }
                }
            }

            if active_t >= next_hit && boss_hp > 0.0 && phase_stall <= 0.0 && boss_cc_timer <= 0.0 {
                next_hit = active_t + p.eff_boss_hit_interval * rng.uniform(0.85, 1.15);
                let (evade_p, deflect_p, state_taken) = if active_t < recent_until {
                    (p.hit_evade, p.hit_deflect, p.hit_taken)
                } else {
                    (p.calm_evade, p.calm_deflect, p.calm_taken)
                };
                if rng.random() > p.kite_avoid_p && rng.random() > evade_p {
                    recent_until = active_t + 4.0;
                    let roll = if has_script {
                        if sstate.cur_move.phys != 0.0 {
                            0.0
                        } else {
                            0.5
                        }
                    } else {
                        rng.random()
                    };
                    let is_phys_hit = roll < 0.45;
                    let is_ele_hit = (0.45..0.85).contains(&roll);
                    let is_chaos_hit = roll >= 0.85;
                    let eff_block_p = if is_phys_hit {
                        p.block_p
                    } else {
                        p.spell_block_p
                    };
                    let mut block_mult = 1.0;
                    if eff_block_p > 0.0 && rng.random() < eff_block_p {
                        block_mult = p.dmg_taken_on_block;
                    }
                    if block_mult > 0.0 {
                        let mut raw_hit = if has_script {
                            (sstate.cur_move.phys + sstate.cur_move.ele)
                                * p.enfeeble_boss_dmg_mult
                                * rng.uniform(0.8, 1.2)
                                * block_mult
                        } else if is_phys_hit {
                            p.base_phys_hit
                                * p.enfeeble_boss_dmg_mult
                                * rng.uniform(0.8, 1.2)
                                * block_mult
                        } else if is_ele_hit {
                            p.base_ele_hit
                                * p.enfeeble_boss_dmg_mult
                                * rng.uniform(0.8, 1.2)
                                * block_mult
                        } else if p.chaos_immune != 0 {
                            0.0
                        } else {
                            p.base_chaos_hit
                                * p.enfeeble_boss_dmg_mult
                                * rng.uniform(0.8, 1.2)
                                * block_mult
                        };
                        if raw_hit > 0.0 && deflect_p > 0.0 && rng.random() < deflect_p {
                            raw_hit *= p.deflect_mult;
                        }
                        let mut hit_dmg = if raw_hit <= 0.0 {
                            0.0
                        } else if has_script
                            && sstate.cur_move.phys > 0.0
                            && sstate.cur_move.ele > 0.0
                        {
                            let scale = raw_hit / (sstate.cur_move.phys + sstate.cur_move.ele);
                            mitigate_hit(&p.phys_taken, sstate.cur_move.phys * scale)
                                + mitigate_hit(&p.ele_taken, sstate.cur_move.ele * scale)
                        } else if is_phys_hit {
                            mitigate_hit(&p.phys_taken, raw_hit)
                        } else if is_ele_hit {
                            mitigate_hit(&p.ele_taken, raw_hit)
                        } else {
                            mitigate_hit(&p.chaos_taken, raw_hit)
                        };
                        hit_dmg *= state_taken;
                        if hit_dmg > 0.0 {
                            if conv_uninterruptible <= 0.0 {
                                es_recharge_delay = p.es_delay_cfg;
                            }
                            let life_loss = apply_hit_damage(
                                hit_dmg,
                                &mut es,
                                &mut mana,
                                &mut life,
                                mom_frac,
                                is_chaos_hit,
                                p.chaos_immune != 0,
                                p.eternal_life != 0,
                                p.normal_chaos_es != 0,
                                chaos_es_mult,
                            );
                            if has_script {
                                corrupted_blood(
                                    &mut life,
                                    max_life,
                                    life_loss,
                                    &mut corrupted,
                                    sstate.cur_move.blood * hit_dmg,
                                );
                            }
                            if life > 0.0 && p.stagger_echo_ratio > 0.0 {
                                if p.stagger_is_dot != 0 && life_loss > 0.0 {
                                    if n_sdots >= MAX_STAGGER_ITEMS_INTERNAL {
                                        status = -1;
                                        break;
                                    }
                                    stagger_dots[n_sdots] = StaggerItem {
                                        t: t + p.stagger_delay_s,
                                        val: (life_loss * p.stagger_echo_ratio) / p.stagger_delay_s,
                                    };
                                    n_sdots += 1;
                                } else if p.stagger_is_dot == 0 {
                                    if n_delayed >= MAX_STAGGER_ITEMS_INTERNAL {
                                        status = -1;
                                        break;
                                    }
                                    delayed_hits[n_delayed] = StaggerItem {
                                        t: t + p.stagger_delay_s,
                                        val: hit_dmg * p.stagger_echo_ratio,
                                    };
                                    n_delayed += 1;
                                }
                            }
                            if life > 0.0
                                && p.has_ghost_dance != 0
                                && ghost_shrouds > 0
                                && max_es > 0.0
                            {
                                ghost_shrouds -= 1;
                                ghost_regen_timer = 4.0;
                            }
                        }
                        if life <= 0.0 {
                            had_death = true;
                            if hit_dmg >= pool * 0.85 {
                                out.one_shot_deaths += 1;
                            } else {
                                out.attrition_deaths += 1;
                            }
                            portal_reset!();
                            if status != 0 {
                                break;
                            }
                        }
                    }
                }
            }

            // Incoming telegraphed heavy slam
            let arena_due = boss_hp > 0.0 && sstate.arena_t >= sstate.arena_hit_at;
            if !dead
                && (arena_due
                    || (active_t >= next_slam
                        && boss_hp > 0.0
                        && phase_stall <= 0.0
                        && boss_cc_timer <= 0.0))
            {
                next_slam = active_t + p.eff_boss_slam_interval * rng.uniform(0.90, 1.15);
                if arena_due {
                    sstate.arena_hit_at = f64::INFINITY;
                    sstate.cur_move.phys = sstate.barrage.phys;
                    sstate.cur_move.ele = sstate.barrage.ele;
                    sstate.cur_move.blood = 0.0;
                    sstate.cur_move.sure = 0;
                    sstate.cur_move.heavy = 1;
                }
                let mut dodged = false;
                if !arena_due && active_t >= dodge_ready {
                    if rng.random() < p.slam_dodge_p && !(has_script && sstate.cur_move.sure != 0) {
                        dodged = true;
                    }
                }
                if dodged {
                    if p.has_blink != 0 {
                        dodge_ready = active_t + p.blink_cooldown;
                    }
                    if p.dodge_pause_s > dodge_pause_timer {
                        dodge_pause_timer = p.dodge_pause_s;
                    }
                    if p.has_uses != 0 {
                        uclock.part *= 1.0 - uclock.lost;
                    }
                } else {
                    let (deflect_p, state_taken) = if active_t < recent_until {
                        (p.hit_deflect, p.hit_taken)
                    } else {
                        (p.calm_deflect, p.calm_taken)
                    };
                    recent_until = active_t + 4.0;
                    let sroll = rng.random();
                    let is_phys_slam = sroll < 0.45;
                    let is_ele_slam = (0.45..0.85).contains(&sroll);
                    let mut is_chaos_slam = sroll >= 0.85;
                    let mut raw_slam = if has_script {
                        is_chaos_slam = false;
                        (sstate.cur_move.phys + sstate.cur_move.ele)
                            * p.enfeeble_boss_dmg_mult
                            * rng.uniform(0.8, 1.2)
                    } else if is_phys_slam {
                        p.slam_phys * p.enfeeble_boss_dmg_mult * rng.uniform(0.85, 1.15)
                    } else if is_ele_slam {
                        p.slam_ele * p.enfeeble_boss_dmg_mult * rng.uniform(0.85, 1.15)
                    } else if p.chaos_immune != 0 {
                        0.0
                    } else {
                        p.slam_chaos * p.enfeeble_boss_dmg_mult * rng.uniform(0.85, 1.15)
                    };
                    if raw_slam > 0.0 && deflect_p > 0.0 && rng.random() < deflect_p {
                        raw_slam *= p.deflect_mult;
                    }
                    let mut slam_dmg = if raw_slam <= 0.0 {
                        0.0
                    } else if has_script {
                        let scale = raw_slam / (sstate.cur_move.phys + sstate.cur_move.ele);
                        mitigate_hit(&p.phys_taken, sstate.cur_move.phys * scale)
                            + mitigate_hit(&p.ele_taken, sstate.cur_move.ele * scale)
                    } else if is_phys_slam {
                        mitigate_hit(&p.phys_taken, raw_slam)
                    } else if is_ele_slam {
                        mitigate_hit(&p.ele_taken, raw_slam)
                    } else {
                        mitigate_hit(&p.chaos_taken, raw_slam)
                    };
                    slam_dmg *= state_taken;
                    if slam_dmg > 0.0 {
                        if conv_uninterruptible <= 0.0 {
                            es_recharge_delay = p.es_delay_cfg;
                        }
                        let slam_life_loss = apply_hit_damage(
                            slam_dmg,
                            &mut es,
                            &mut mana,
                            &mut life,
                            mom_frac,
                            is_chaos_slam,
                            p.chaos_immune != 0,
                            p.eternal_life != 0,
                            p.normal_chaos_es != 0,
                            chaos_es_mult,
                        );
                        if has_script {
                            corrupted_blood(
                                &mut life,
                                max_life,
                                slam_life_loss,
                                &mut corrupted,
                                sstate.cur_move.blood * slam_dmg,
                            );
                        }
                        if life > 0.0 && p.stagger_echo_ratio > 0.0 {
                            if p.stagger_is_dot != 0 && slam_life_loss > 0.0 {
                                if n_sdots >= MAX_STAGGER_ITEMS_INTERNAL {
                                    status = -1;
                                    break;
                                }
                                stagger_dots[n_sdots] = StaggerItem {
                                    t: t + p.stagger_delay_s,
                                    val: (slam_life_loss * p.stagger_echo_ratio)
                                        / p.stagger_delay_s,
                                };
                                n_sdots += 1;
                            } else if p.stagger_is_dot == 0 {
                                if n_delayed >= MAX_STAGGER_ITEMS_INTERNAL {
                                    status = -1;
                                    break;
                                }
                                delayed_hits[n_delayed] = StaggerItem {
                                    t: t + p.stagger_delay_s,
                                    val: slam_dmg * p.stagger_echo_ratio,
                                };
                                n_delayed += 1;
                            }
                        }
                        if life > 0.0
                            && p.has_ghost_dance != 0
                            && ghost_shrouds > 0
                            && max_es > 0.0
                        {
                            ghost_shrouds -= 1;
                            ghost_regen_timer = 4.0;
                        }
                    }
                    if life <= 0.0 {
                        had_death = true;
                        if slam_dmg >= pool * 0.75 {
                            out.one_shot_deaths += 1;
                        } else {
                            out.attrition_deaths += 1;
                        }
                        portal_reset!();
                        if status != 0 {
                            break;
                        }
                    }
                }
            }
        }

        if status != 0 {
            break;
        }

        if !dead && !had_death {
            out.survivals += 1;
        }
        if boss_hp <= 0.0 && !dead {
            out.kills += 1;
            if !had_death {
                out.first_attempt_kills += 1;
            }
            out.total_kill_ttk += t;
            out.total_elapsed_all += t + 6.0;
        } else {
            let mt_t = if t > 25.0 { t } else { 25.0 };
            out.total_elapsed_all += mt_t + 15.0;
        }

        out.elapsed_combat += t;
        let denom_t = if dt > t { dt } else { t };
        out.total_realized_dps += damage_dealt / denom_t;
        let denom_ticks = if active_ticks > 1 { active_ticks } else { 1 };
        out.total_mana_uptime += (mana_ok_ticks as f64) / (denom_ticks as f64);
        let attempt_dmg = damage_dealt - attempt_from;
        let best_dmg = if best_attempt > attempt_dmg {
            best_attempt
        } else {
            attempt_dmg
        };
        let req = if p.damage_required > 1.0 {
            p.damage_required
        } else {
            1.0
        };
        let mut prog = best_dmg / req;
        if prog > 1.0 {
            prog = 1.0;
        }
        out.total_dmg_progress += prog;

        if p.stop_on_death != 0 && had_death {
            break;
        }
    }

    status
}
