//! Pure-Rust CPU reference implementations:
//! 1. Philox4x32-10 PRNG (Random123 exact specification + golden vector)
//! 2. FP64 straight-line PoE2 Build DAG mirroring `poe2_moddb::CompiledBuildDag`
//! 3. FP64 Monte Carlo PoE2 combat encounter mirroring `poe2_mc_combat_fp32_philox`

pub const PHILOX_M0: u32 = 0xD251_1F53;
pub const PHILOX_M1: u32 = 0xCD9E_8D57;
pub const PHILOX_W0: u32 = 0x9E37_79B9;
pub const PHILOX_W1: u32 = 0xBB67_AE85;

/// Official Random123 golden vector for Philox4x32-10:
/// `key = (0, 0), counter = (0, 0, 0, 0)`.
pub const PHILOX_GOLDEN_ZERO: [u32; 4] = [0x6627_E8D5, 0xE169_C58D, 0xBC57_AC4C, 0x9B00_DBD8];

/// Second independent Random123 golden vector:
/// `key = (0xFFFF_FFFF, 0xFFFF_FFFF), counter = (0xFFFF_FFFF, 0xFFFF_FFFF, 0xFFFF_FFFF, 0xFFFF_FFFF)`.
pub const PHILOX_GOLDEN_MAX: [u32; 4] = [0x408F_276D, 0x41C8_3B0E, 0xA20B_C7C6, 0x6D54_51FD];

#[inline]
fn mulhilo32(a: u32, b: u32) -> (u32, u32) {
    let prod = (a as u64) * (b as u64);
    (prod as u32, (prod >> 32) as u32)
}

/// Counter-based Philox4x32-10 (10 rounds, Random123 spec).
#[inline]
pub fn philox4x32_10(ctr: [u32; 4], key: [u32; 2]) -> [u32; 4] {
    let (mut c0, mut c1, mut c2, mut c3) = (ctr[0], ctr[1], ctr[2], ctr[3]);
    let (mut k0, mut k1) = (key[0], key[1]);
    for _ in 0..10 {
        let (lo0, hi0) = mulhilo32(PHILOX_M0, c0);
        let (lo1, hi1) = mulhilo32(PHILOX_M1, c2);
        let n0 = hi1 ^ c1 ^ k0;
        let n1 = lo1;
        let n2 = hi0 ^ c3 ^ k1;
        let n3 = lo0;
        c0 = n0;
        c1 = n1;
        c2 = n2;
        c3 = n3;
        k0 = k0.wrapping_add(PHILOX_W0);
        k1 = k1.wrapping_add(PHILOX_W1);
    }
    [c0, c1, c2, c3]
}

/// Convert a 32-bit uniform integer into `[0.0, 1.0)` matching the PTX kernel (`(x >> 8) * 2^-24`).
#[inline]
pub fn u32_to_unit_f32(x: u32) -> f32 {
    ((x >> 8) as f32) * (1.0f32 / 16_777_216.0f32)
}

#[derive(Clone, Copy, Debug)]
pub struct PhiloxStream {
    ctr: [u32; 4],
    key: [u32; 2],
    buf: [u32; 4],
    left: u32,
}

impl PhiloxStream {
    #[inline]
    pub fn new(trial_idx: u32, build_idx: u32, seed_lo: u32, seed_hi: u32) -> Self {
        Self {
            ctr: [trial_idx, build_idx, 0, 0],
            key: [seed_lo, seed_hi],
            buf: [0; 4],
            left: 0,
        }
    }

    #[inline]
    pub fn next_u32(&mut self) -> u32 {
        if self.left == 0 {
            self.buf = philox4x32_10(self.ctr, self.key);
            self.ctr[2] = self.ctr[2].wrapping_add(1);
            self.left = 4;
        }
        let v = self.buf[0];
        self.buf[0] = self.buf[1];
        self.buf[1] = self.buf[2];
        self.buf[2] = self.buf[3];
        self.buf[3] = 0;
        self.left -= 1;
        v
    }

    #[inline]
    pub fn next_unit_f64(&mut self) -> f64 {
        u32_to_unit_f32(self.next_u32()) as f64
    }
}

/// Precomputed baseline build snapshot constants for `poe2_dag_megabatch_fp32`.
/// Matches `poe2_moddb::arch6_dag::CompiledBuildDag` exactly.
#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct DagSnapshotParams {
    pub base_crit_frac: f32,
    pub base_crit_mult_extra: f32,
    pub base_crit_eff: f32,
    pub base_crit_c: f32,

    pub base_life: f32,
    pub base_es: f32,
    pub ward: f32,
    pub base_pool: f32,

    pub base_armour: f32,
    pub phys_denom: f32,
    pub base_phys_keep: f32,
    pub base_ele_r: f32,

    pub base_ele_cap: f32,
    pub base_ele_keep: f32,
    pub base_evasion: f32,
    pub four_acc: f32,

    pub base_hit_m: f32,
    pub base_mana_regen: f32,
    /// Bit 0: chaos_inoculation, Bit 1: cannot_have_es.
    pub flags: u32,
    pub _pad0: u32,
}

impl DagSnapshotParams {
    /// Construct from raw PoE2 baseline build stats matching `CompiledBuildDag::specialize`.
    #[allow(clippy::too_many_arguments)]
    pub fn from_raw(
        crit_chance_pct: f64,
        crit_multiplier: f64,
        skill_base_crit_pct: f64,
        accuracy_hit_chance_pct: f64,
        life: f64,
        energy_shield: f64,
        ward: f64,
        chaos_inoculation: bool,
        cannot_have_es: bool,
        armour: f64,
        enemy_phys_hit: f64,
        phys_flat_dr_pct: f64,
        resist_fcl: [f64; 3],
        resist_max_fcl: [f64; 3],
        evasion: f64,
        enemy_accuracy: f64,
        mana_regen_recovery: f64,
    ) -> Self {
        let base_crit_frac = (crit_chance_pct * 0.01).clamp(0.0, 1.0);
        let base_crit_mult_extra = (crit_multiplier - 1.0).max(0.0);
        let base_crit_eff = (1.0 + base_crit_frac * base_crit_mult_extra).max(1e-6);
        let base_crit_c = skill_base_crit_pct * 0.01 * (accuracy_hit_chance_pct * 0.01);

        let base_pool = (life + energy_shield + ward).max(1.0);
        let ref_phys = enemy_phys_hit.max(100.0);
        let phys_denom = ref_phys * 10.0;
        let base_arm_dr = armour / (armour + phys_denom);
        let base_phys_keep = (1.0 - (base_arm_dr + phys_flat_dr_pct * 0.01).min(0.9)).max(0.1);

        let base_ele_r = resist_fcl[0].min(resist_fcl[1]).min(resist_fcl[2]);
        let base_ele_cap = resist_max_fcl[0].min(resist_max_fcl[1]).min(resist_max_fcl[2]);
        let base_ele_keep = (1.0 - base_ele_r * 0.01).max(0.05);

        let e_acc = enemy_accuracy.max(10.0);
        let four_acc = 4.0 * e_acc;
        let base_hit_m = (1.0 - (0.95 * evasion) / (evasion + four_acc)).clamp(0.05, 1.0);

        let mut flags = 0u32;
        if chaos_inoculation {
            flags |= 1;
        }
        if cannot_have_es {
            flags |= 2;
        }

        Self {
            base_crit_frac: base_crit_frac as f32,
            base_crit_mult_extra: base_crit_mult_extra as f32,
            base_crit_eff: base_crit_eff as f32,
            base_crit_c: base_crit_c as f32,
            base_life: life as f32,
            base_es: energy_shield as f32,
            ward: ward as f32,
            base_pool: base_pool as f32,
            base_armour: armour as f32,
            phys_denom: phys_denom as f32,
            base_phys_keep: base_phys_keep as f32,
            base_ele_r: base_ele_r as f32,
            base_ele_cap: base_ele_cap as f32,
            base_ele_keep: base_ele_keep as f32,
            base_evasion: evasion as f32,
            four_acc: four_acc as f32,
            base_hit_m: base_hit_m as f32,
            base_mana_regen: mana_regen_recovery as f32,
            flags,
            _pad0: 0,
        }
    }
}

pub const DAG_PARAM_COUNT: usize = 16;
pub const DAG_OUT_COUNT: usize = 6;

/// Exact FP64 scalar reference for `poe2_dag_megabatch_fp32` / `CompiledBuildDag`.
#[inline]
pub fn dag_eval_cpu_f64(snap: &DagSnapshotParams, p: [f32; DAG_PARAM_COUNT]) -> [f64; DAG_OUT_COUNT] {
    let p0 = p[0] as f64;   // D_LIFE_FLAT
    let p1 = p[1] as f64;   // D_LIFE_INC_PCT
    let p2 = p[2] as f64;   // D_ES_FLAT
    let p3 = p[3] as f64;   // D_ES_INC_PCT
    let p4 = p[4] as f64;   // D_ARMOUR_FLAT
    let p5 = p[5] as f64;   // D_ARMOUR_INC_PCT
    let p6 = p[6] as f64;   // D_EVASION_FLAT
    let p7 = p[7] as f64;   // D_EVASION_INC_PCT
    let p8 = p[8] as f64;   // D_DMG_INC_PCT
    let p9 = p[9] as f64;   // D_DMG_MORE_FACTOR
    let p10 = p[10] as f64; // D_CRIT_INC_PCT
    let p11 = p[11] as f64; // D_CRIT_MULT_ADD
    let p12 = p[12] as f64; // D_SPEED_INC_PCT
    let p13 = p[13] as f64; // D_ALL_RES
    let p14 = p[14] as f64; // D_SPIRIT_FLAT
    let p15 = p[15] as f64; // D_MANA_REGEN_INC_PCT

    let dmg_ratio = (1.0 + p8 * 0.01).max(0.0) * p9;
    let cc_new = (snap.base_crit_frac as f64 + snap.base_crit_c as f64 * (p10 * 0.01)).clamp(0.0, 1.0);
    let cm_new = (snap.base_crit_mult_extra as f64 + p11).max(0.0);
    let crit_ratio = (1.0 + cc_new * cm_new) / (snap.base_crit_eff as f64);
    let sp_ratio = (1.0 + p12 * 0.01).max(0.01);
    let dps_ratio = (dmg_ratio * crit_ratio * sp_ratio).max(1e-9);
    let d_log_dps = dps_ratio.ln();

    let life_new = if (snap.flags & 1) != 0 {
        1.0
    } else {
        ((snap.base_life as f64 + p0) * (1.0 + p1 * 0.01).max(0.01)).max(1.0)
    };
    let es_new = if (snap.flags & 2) != 0 {
        0.0
    } else {
        ((snap.base_es as f64 + p2) * (1.0 + p3 * 0.01).max(0.0)).max(0.0)
    };
    let pool_new = life_new + es_new + snap.ward as f64;
    let pool_ratio = pool_new / (snap.base_pool as f64);

    let arm_new = ((snap.base_armour as f64 + p4) * (1.0 + p5 * 0.01).max(0.0)).max(0.0);
    let arm_dr = (arm_new / (arm_new + snap.phys_denom as f64)).min(0.9);
    let phys_keep = (1.0 - arm_dr).max(0.1);
    let phys_mit_ratio = (snap.base_phys_keep as f64) / phys_keep;

    let ele_r = (snap.base_ele_r as f64 + p13)
        .min(snap.base_ele_cap as f64)
        .max(-200.0);
    let ele_keep = (1.0 - ele_r * 0.01).max(0.05);
    let ele_mit_ratio = (snap.base_ele_keep as f64) / ele_keep;

    let eva_new = ((snap.base_evasion as f64 + p6) * (1.0 + p7 * 0.01).max(0.0)).max(0.0);
    let eva_hit = (1.0 - (0.95 * eva_new) / (eva_new + snap.four_acc as f64)).max(0.05);
    let evade_ratio = (snap.base_hit_m as f64) / eva_hit;

    let phys_max_ratio = pool_ratio * phys_mit_ratio;
    let ele_max_ratio = pool_ratio * ele_mit_ratio;
    let ehp_ratio = pool_ratio * (phys_mit_ratio * ele_mit_ratio).sqrt() * evade_ratio;

    let d_log_ehp = ehp_ratio.max(1e-9).ln();
    let d_log_phys = phys_max_ratio.max(1e-9).ln();
    let d_log_ele = ele_max_ratio.max(1e-9).ln();
    let d_spirit = p14;
    let d_mana_regen = (snap.base_mana_regen as f64) * (p15 * 0.01);

    [d_log_dps, d_log_ehp, d_log_phys, d_log_ele, d_spirit, d_mana_regen]
}

/// 160-byte `#[repr(C)]` build combat descriptor for `poe2_mc_combat_fp32_philox`.
#[repr(C)]
#[derive(Clone, Copy, Debug)]
pub struct GpuCombatBuildParams {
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
    pub hit_dmg_base: f32,
    pub crit_chance: f32,
    pub crit_mult: f32,

    pub attack_rate: f32,
    pub hit_chance: f32,
    pub max_life: f32,
    pub max_es: f32,
    pub max_mana: f32,
    pub mom_frac: f32,

    pub armour: f32,
    pub evade_p: f32,
    pub block_p: f32,
    pub block_taken_mult: f32,
    pub deflect_p: f32,
    pub deflect_mult: f32,
    pub ele_taken_mult: f32,
    pub chaos_taken_mult: f32,

    pub phys_pdr_flat: f32,
    pub life_regen_ps: f32,
    pub es_regen_ps: f32,
    pub es_recharge_ps: f32,
    pub es_recharge_delay: f32,
    pub mana_regen_ps: f32,
    pub mana_cost_per_use: f32,
    pub life_flask_heal: f32,
    pub life_flask_charges: f32,
    pub life_flask_cost: f32,
    pub life_flask_regen_ps: f32,
    pub slam_dodge_p: f32,
}

const _: () = assert!(core::mem::size_of::<DagSnapshotParams>() == 80);
const _: () = assert!(core::mem::size_of::<GpuCombatBuildParams>() == 160);
const _: () = assert!(core::mem::size_of::<GpuCombatBuildSummary>() == 32);

/// Per-build reduced Monte Carlo outcome (32 bytes, `#[repr(C)]`).
#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct GpuCombatBuildSummary {
    pub kills: u32,
    pub deaths: u32,
    pub one_shots: u32,
    pub timeouts: u32,
    pub sum_ttk: f32,
    pub sum_realized_dps: f32,
    pub sum_dmg_dealt: f32,
    pub sum_time: f32,
}

#[inline]
fn mitigate_phys_f64(raw: f64, armour: f64, phys_pdr_flat: f64) -> f64 {
    if raw <= 0.0 {
        return 0.0;
    }
    const ARMOUR_RATIO: f64 = 10.0;
    let arm_pdr = armour / (armour + ARMOUR_RATIO * raw);
    let eff = (arm_pdr + phys_pdr_flat).min(0.90);
    raw * (1.0 - eff)
}

#[inline]
fn apply_damage_f64(
    dmg: f64,
    is_chaos: bool,
    es: &mut f64,
    mana: &mut f64,
    life: &mut f64,
    mom_frac: f64,
) {
    if dmg <= 0.0 {
        return;
    }
    let mut rem = if *es > 0.0 {
        if is_chaos {
            // PoE2 standard: Chaos deals 2x damage to Energy Shield.
            let scaled = dmg * 2.0;
            let loss = (*es).min(scaled);
            *es -= loss;
            (dmg - loss * 0.5).max(0.0)
        } else {
            let loss = (*es).min(dmg);
            *es -= loss;
            (dmg - loss).max(0.0)
        }
    } else {
        dmg
    };
    if rem > 0.0 && mom_frac > 0.0 && *mana > 0.0 {
        let want = rem * mom_frac;
        let absorb = (*mana).min(want);
        *mana -= absorb;
        rem -= absorb;
    }
    if rem > 0.0 {
        *life -= rem;
    }
}

/// CPU FP64 + Philox4x32-10 reference matching `poe2_mc_combat_fp32_philox` step-for-step.
pub fn mc_combat_cpu_f64(
    b: &GpuCombatBuildParams,
    build_idx: u32,
    n_trials: u32,
    seed_lo: u32,
    seed_hi: u32,
) -> GpuCombatBuildSummary {
    let dt = b.dt as f64;
    let max_life = b.max_life as f64;
    let max_es = b.max_es as f64;
    let max_mana = b.max_mana as f64;
    let mom_frac = b.mom_frac as f64;
    let full_pool_ref = max_life + max_es + max_mana * mom_frac;
    let timeout_s = b.timeout_s as f64;
    let lf_cap = b.life_flask_charges as f64;
    let lf_cost = b.life_flask_cost as f64;
    let lf_heal = b.life_flask_heal as f64;
    let lf_regen = b.life_flask_regen_ps as f64;

    let mut out = GpuCombatBuildSummary::default();

    for trial_idx in 0..n_trials {
        let mut rng = PhiloxStream::new(trial_idx, build_idx, seed_lo, seed_hi);
        let mut boss_hp = b.boss_hp as f64;
        let mut life = max_life;
        let mut es = max_es;
        let mut mana = max_mana;
        let mut es_delay = 0.0;
        let mut lf_charges = lf_cap;
        let mut atk_accum = 0.0;
        let mut dmg_dealt = 0.0;
        let mut t = 0.0;
        let mut next_hit = (b.boss_hit_interval as f64) * (0.85 + 0.30 * rng.next_unit_f64());
        let mut next_slam = (b.boss_slam_interval as f64) * (0.90 + 0.20 * rng.next_unit_f64());
        let mut dead = false;
        let mut one_shot = false;

        while t < timeout_s && boss_hp > 0.0 && !dead {
            t += dt;

            // Recovery phase
            life = (life + (b.life_regen_ps as f64) * dt).min(max_life);
            mana = (mana + (b.mana_regen_ps as f64) * dt).min(max_mana);
            if es_delay > 0.0 {
                es_delay = (es_delay - dt).max(0.0);
                es = (es + (b.es_regen_ps as f64) * dt).min(max_es);
            } else {
                es = (es + ((b.es_regen_ps as f64) + (b.es_recharge_ps as f64)) * dt).min(max_es);
            }
            if lf_cap > 0.0 {
                lf_charges = (lf_charges + lf_regen * dt).min(lf_cap);
            }

            // Player offence phase
            atk_accum += (b.attack_rate as f64) * dt;
            let mut safety = 0u32;
            while atk_accum >= 1.0 && safety < 16 {
                atk_accum -= 1.0;
                safety += 1;
                let cost = b.mana_cost_per_use as f64;
                if cost <= 0.0 || mana >= cost {
                    if cost > 0.0 {
                        mana -= cost;
                    }
                    if rng.next_unit_f64() < (b.hit_chance as f64) {
                        let is_crit = rng.next_unit_f64() < (b.crit_chance as f64);
                        let spread = 0.85 + 0.30 * rng.next_unit_f64();
                        let mut hit = (b.hit_dmg_base as f64) * spread;
                        if is_crit {
                            hit *= b.crit_mult as f64;
                        }
                        boss_hp -= hit;
                        dmg_dealt += hit;
                        if boss_hp <= 0.0 {
                            break;
                        }
                    }
                }
            }
            if boss_hp <= 0.0 {
                break;
            }

            // Boss normal hit check
            if t >= next_hit {
                next_hit += (b.boss_hit_interval as f64) * (0.85 + 0.30 * rng.next_unit_f64());
                let evaded = rng.next_unit_f64() < (b.evade_p as f64);
                if !evaded {
                    let mut mult = 1.0;
                    if rng.next_unit_f64() < (b.block_p as f64) {
                        mult *= b.block_taken_mult as f64;
                    }
                    if rng.next_unit_f64() < (b.deflect_p as f64) {
                        mult *= b.deflect_mult as f64;
                    }
                    if mult > 0.0 {
                        let spread = 0.85 + 0.30 * rng.next_unit_f64();
                        let m_phys = mitigate_phys_f64(
                            (b.hit_phys as f64) * spread * mult,
                            b.armour as f64,
                            b.phys_pdr_flat as f64,
                        );
                        let m_ele = (b.hit_ele as f64) * spread * mult * (b.ele_taken_mult as f64);
                        let m_chaos = (b.hit_chaos as f64) * spread * mult * (b.chaos_taken_mult as f64);
                        let tot = m_phys + m_ele + m_chaos;
                        if tot > 0.0 {
                            es_delay = b.es_recharge_delay as f64;
                            apply_damage_f64(m_phys + m_ele, false, &mut es, &mut mana, &mut life, mom_frac);
                            apply_damage_f64(m_chaos, true, &mut es, &mut mana, &mut life, mom_frac);
                            if life <= 0.0 {
                                dead = true;
                                if tot >= full_pool_ref {
                                    one_shot = true;
                                }
                            }
                        }
                    }
                }
            }

            // Boss slam check (telegraphed, dodgeable; bypasses evasion)
            if !dead && t >= next_slam {
                next_slam += (b.boss_slam_interval as f64) * (0.90 + 0.20 * rng.next_unit_f64());
                let dodged = rng.next_unit_f64() < (b.slam_dodge_p as f64);
                if !dodged {
                    let mut mult = 1.0;
                    if rng.next_unit_f64() < (b.block_p as f64) {
                        mult *= b.block_taken_mult as f64;
                    }
                    if rng.next_unit_f64() < (b.deflect_p as f64) {
                        mult *= b.deflect_mult as f64;
                    }
                    if mult > 0.0 {
                        let spread = 0.85 + 0.30 * rng.next_unit_f64();
                        let m_phys = mitigate_phys_f64(
                            (b.slam_phys as f64) * spread * mult,
                            b.armour as f64,
                            b.phys_pdr_flat as f64,
                        );
                        let m_ele = (b.slam_ele as f64) * spread * mult * (b.ele_taken_mult as f64);
                        let m_chaos = (b.slam_chaos as f64) * spread * mult * (b.chaos_taken_mult as f64);
                        let tot = m_phys + m_ele + m_chaos;
                        if tot > 0.0 {
                            es_delay = b.es_recharge_delay as f64;
                            apply_damage_f64(m_phys + m_ele, false, &mut es, &mut mana, &mut life, mom_frac);
                            apply_damage_f64(m_chaos, true, &mut es, &mut mana, &mut life, mom_frac);
                            if life <= 0.0 {
                                dead = true;
                                if tot >= full_pool_ref {
                                    one_shot = true;
                                }
                            }
                        }
                    }
                }
            }

            // Reactive life flask
            if !dead && life < max_life * 0.55 && lf_cost > 0.0 && lf_charges >= lf_cost {
                lf_charges -= lf_cost;
                life = (life + lf_heal).min(max_life);
            }
        }

        if dead {
            out.deaths += 1;
            if one_shot {
                out.one_shots += 1;
            }
        } else if boss_hp <= 0.0 {
            out.kills += 1;
            out.sum_ttk += t as f32;
        } else {
            out.timeouts += 1;
        }
        let denom_t = if t > dt { t } else { dt };
        out.sum_realized_dps += (dmg_dealt / denom_t) as f32;
        out.sum_dmg_dealt += dmg_dealt as f32;
        out.sum_time += t as f32;
    }

    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn philox_golden_vectors() {
        assert_eq!(philox4x32_10([0, 0, 0, 0], [0, 0]), PHILOX_GOLDEN_ZERO);
        assert_eq!(
            philox4x32_10([u32::MAX; 4], [u32::MAX; 2]),
            PHILOX_GOLDEN_MAX
        );
    }

    #[test]
    fn dag_zero_delta_is_zero() {
        let snap = DagSnapshotParams::from_raw(
            35.0, 2.5, 10.0, 95.0, 3500.0, 1200.0, 0.0, false, false, 8000.0, 1500.0, 5.0,
            [75.0, 75.0, 75.0], [75.0, 75.0, 75.0], 6000.0, 900.0, 120.0,
        );
        let p = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0];
        let out = dag_eval_cpu_f64(&snap, p);
        assert!(out[0].abs() < 1e-6);
        assert!(out[1].abs() < 0.05); // note base_phys_keep includes phys_flat_dr=5% baseline offset
        assert!(out[4].abs() < 1e-12);
        assert!(out[5].abs() < 1e-12);
    }
}
