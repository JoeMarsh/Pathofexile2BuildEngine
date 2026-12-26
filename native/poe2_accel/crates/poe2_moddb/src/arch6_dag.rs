//! Partial-evaluation straight-line Expression DAG (`CompiledBuildDag`) specialized
//! from a `BuildSnapshot`, with runtime CPUID-dispatched:
//! - AVX-512F 8-wide `f64` (`#[target_feature(enable = "avx512f")]`)
//! - AVX2+FMA 4-wide `f64` (`#[target_feature(enable = "avx2,fma")]`)
//! - Portable `#![no_std]` scalar fallback (including `wasm32-unknown-unknown`)
//!
//! Runtime detection checks OSXSAVE and `XCR0` via `_xgetbv(0)` before enabling
//! AVX2 (bits 1..=2) or AVX-512F (bits 1..=2, 5..=7).

use alloc::vec;
use alloc::vec::Vec;

use crate::math_nostd::{f64_clamp, f64_ln, f64_max, f64_min, f64_sqrt};
use crate::snapshot::BuildSnapshot;

pub const DAG_PARAM_COUNT: usize = 16;
pub const DAG_OUT_COUNT: usize = 6;

/// Canonical parameter indices for `CompiledBuildDag::specialize`.
#[allow(non_snake_case)]
pub mod DagParams {
    pub const D_LIFE_FLAT: usize = 0;
    pub const D_LIFE_INC_PCT: usize = 1;
    pub const D_ES_FLAT: usize = 2;
    pub const D_ES_INC_PCT: usize = 3;
    pub const D_ARMOUR_FLAT: usize = 4;
    pub const D_ARMOUR_INC_PCT: usize = 5;
    pub const D_EVASION_FLAT: usize = 6;
    pub const D_EVASION_INC_PCT: usize = 7;
    pub const D_DMG_INC_PCT: usize = 8;
    pub const D_DMG_MORE_FACTOR: usize = 9; // multiplicative delta, default 1.0
    pub const D_CRIT_INC_PCT: usize = 10;
    pub const D_CRIT_MULT_ADD: usize = 11; // e.g. +0.30 for +30% crit dmg bonus
    pub const D_SPEED_INC_PCT: usize = 12;
    pub const D_ALL_RES: usize = 13;
    pub const D_SPIRIT_FLAT: usize = 14;
    pub const D_MANA_REGEN_INC_PCT: usize = 15;
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum SimdTier {
    Scalar = 0,
    Avx2Fma = 1,
    Avx512F = 2,
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum DagOp {
    Const = 0,
    Param = 1,
    Add = 2,
    Sub = 3,
    Mul = 4,
    Div = 5,
    Max = 6,
    Min = 7,
    Sqrt = 8,
    Ln = 9,
}

#[derive(Copy, Clone, Debug)]
pub struct DagNode {
    pub op: DagOp,
    pub a: u16,
    pub b: u16,
    pub imm: f64,
}

/// Straight-line compiled DAG producing `[d_log_dps, d_log_ehp, d_log_phys, d_log_ele, d_spirit, d_mana_regen]`.
#[derive(Clone, Debug)]
pub struct CompiledBuildDag {
    pub nodes: Vec<DagNode>,
    pub outputs: [u16; DAG_OUT_COUNT],
}

/// Detect fastest safe SIMD tier using CPUID + OSXSAVE + XCR0 checks.
#[inline]
pub fn detect_simd_tier() -> SimdTier {
    #[cfg(target_arch = "x86_64")]
    {
        // SAFETY: CPUID is always available on x86_64. `_xgetbv(0)` is only called after
        // verifying CPUID.1:ECX.OSXSAVE (bit 27).
        unsafe {
            use core::arch::x86_64::{__cpuid_count, _xgetbv};
            let max_leaf = __cpuid_count(0, 0).eax;
            if max_leaf < 7 {
                return SimdTier::Scalar;
            }
            let leaf1 = __cpuid_count(1, 0);
            let osxsave = (leaf1.ecx & (1 << 27)) != 0;
            let fma = (leaf1.ecx & (1 << 12)) != 0;
            let avx = (leaf1.ecx & (1 << 28)) != 0;
            if !osxsave || !avx {
                return SimdTier::Scalar;
            }
            let xcr0 = _xgetbv(0);
            let xmm_ymm = (xcr0 & 0x6) == 0x6;
            if !xmm_ymm {
                return SimdTier::Scalar;
            }
            let leaf7 = __cpuid_count(7, 0);
            let avx2 = (leaf7.ebx & (1 << 5)) != 0;
            let avx512f = (leaf7.ebx & (1 << 16)) != 0;
            let zmm_ok = (xcr0 & 0xE6) == 0xE6;
            if avx512f && zmm_ok {
                return SimdTier::Avx512F;
            }
            if avx2 && fma {
                return SimdTier::Avx2Fma;
            }
            SimdTier::Scalar
        }
    }
    #[cfg(not(target_arch = "x86_64"))]
    {
        SimdTier::Scalar
    }
}

struct DagBuilder {
    nodes: Vec<DagNode>,
}

impl DagBuilder {
    fn new() -> Self {
        Self {
            nodes: Vec::with_capacity(96),
        }
    }
    fn c(&mut self, imm: f64) -> u16 {
        let id = self.nodes.len() as u16;
        self.nodes.push(DagNode {
            op: DagOp::Const,
            a: 0,
            b: 0,
            imm,
        });
        id
    }
    fn p(&mut self, idx: usize) -> u16 {
        let id = self.nodes.len() as u16;
        self.nodes.push(DagNode {
            op: DagOp::Param,
            a: idx as u16,
            b: 0,
            imm: 0.0,
        });
        id
    }
    fn bin(&mut self, op: DagOp, a: u16, b: u16) -> u16 {
        let id = self.nodes.len() as u16;
        self.nodes.push(DagNode {
            op,
            a,
            b,
            imm: 0.0,
        });
        id
    }
    fn un(&mut self, op: DagOp, a: u16) -> u16 {
        let id = self.nodes.len() as u16;
        self.nodes.push(DagNode {
            op,
            a,
            b: 0,
            imm: 0.0,
        });
        id
    }
}

impl CompiledBuildDag {
    /// Specialize a straight-line build expression DAG from `BuildSnapshot`.
    pub fn specialize(snap: &BuildSnapshot) -> Self {
        let b = &snap.baseline;
        let sm = &snap.skill_meta;
        let mut g = DagBuilder::new();

        let one = g.c(1.0);
        let zero = g.c(0.0);
        let hundred_inv = g.c(0.01);
        let min_floor = g.c(1.0);

        // Offence: dmg_ratio * crit_ratio * speed_ratio
        let d_dmg_inc = g.p(DagParams::D_DMG_INC_PCT);
        let d_dmg_more = g.p(DagParams::D_DMG_MORE_FACTOR);
        let dmg_inc_term = g.bin(DagOp::Mul, d_dmg_inc, hundred_inv);
        let dmg_inc_raw = g.bin(DagOp::Add, one, dmg_inc_term);
        let dmg_inc_pos = g.bin(DagOp::Max, dmg_inc_raw, zero);
        let dmg_ratio = g.bin(DagOp::Mul, dmg_inc_pos, d_dmg_more);

        let base_crit_frac = f64_clamp(b.crit_chance * 0.01, 0.0, 1.0);
        let base_crit_mult_extra = f64_max(0.0, b.crit_multiplier - 1.0);
        let base_crit_eff = f64_max(1e-6, 1.0 + base_crit_frac * base_crit_mult_extra);

        let d_crit_inc = g.p(DagParams::D_CRIT_INC_PCT);
        let d_crit_mult = g.p(DagParams::D_CRIT_MULT_ADD);
        let base_crit_c = g.c(sm.base_crit * 0.01 * (b.accuracy_hit_chance * 0.01));
        let base_cc_f = g.c(base_crit_frac);
        let cc_delta_term = g.bin(DagOp::Mul, d_crit_inc, hundred_inv);
        let cc_delta = g.bin(DagOp::Mul, base_crit_c, cc_delta_term);
        let cc_new_raw = g.bin(DagOp::Add, base_cc_f, cc_delta);
        let cc_clamped_lo = g.bin(DagOp::Max, cc_new_raw, zero);
        let cc_new = g.bin(DagOp::Min, cc_clamped_lo, one);

        let base_cm_extra_c = g.c(base_crit_mult_extra);
        let cm_new_raw = g.bin(DagOp::Add, base_cm_extra_c, d_crit_mult);
        let cm_new = g.bin(DagOp::Max, cm_new_raw, zero);
        let crit_prod = g.bin(DagOp::Mul, cc_new, cm_new);
        let crit_eff_new = g.bin(DagOp::Add, one, crit_prod);
        let base_crit_eff_c = g.c(base_crit_eff);
        let crit_ratio = g.bin(DagOp::Div, crit_eff_new, base_crit_eff_c);

        let d_speed_inc = g.p(DagParams::D_SPEED_INC_PCT);
        let sp_term = g.bin(DagOp::Mul, d_speed_inc, hundred_inv);
        let sp_ratio_raw = g.bin(DagOp::Add, one, sp_term);
        let sp_floor = g.c(0.01);
        let sp_ratio = g.bin(DagOp::Max, sp_ratio_raw, sp_floor);

        let dc = g.bin(DagOp::Mul, dmg_ratio, crit_ratio);
        let dps_ratio = g.bin(DagOp::Mul, dc, sp_ratio);
        let eps = g.c(1e-9);
        let dps_safe = g.bin(DagOp::Max, dps_ratio, eps);
        let d_log_dps = g.un(DagOp::Ln, dps_safe);

        // Pools: Life + ES (+ Ward constant)
        let base_life_c = g.c(b.life);
        let d_life_f = g.p(DagParams::D_LIFE_FLAT);
        let d_life_i = g.p(DagParams::D_LIFE_INC_PCT);
        let life_i_t = g.bin(DagOp::Mul, d_life_i, hundred_inv);
        let life_m_raw = g.bin(DagOp::Add, one, life_i_t);
        let life_m = g.bin(DagOp::Max, life_m_raw, sp_floor);
        let life_new = if b.chaos_inoculation {
            g.c(1.0)
        } else {
            let l_sum = g.bin(DagOp::Add, base_life_c, d_life_f);
            let l_scaled = g.bin(DagOp::Mul, l_sum, life_m);
            g.bin(DagOp::Max, l_scaled, min_floor)
        };

        let base_es_c = g.c(b.energy_shield);
        let d_es_f = g.p(DagParams::D_ES_FLAT);
        let d_es_i = g.p(DagParams::D_ES_INC_PCT);
        let es_i_t = g.bin(DagOp::Mul, d_es_i, hundred_inv);
        let es_m_raw = g.bin(DagOp::Add, one, es_i_t);
        let es_m = g.bin(DagOp::Max, es_m_raw, zero);
        let es_new = if b.cannot_have_es {
            zero
        } else {
            let e_sum = g.bin(DagOp::Add, base_es_c, d_es_f);
            let e_scaled = g.bin(DagOp::Mul, e_sum, es_m);
            g.bin(DagOp::Max, e_scaled, zero)
        };
        let ward_c = g.c(b.ward);
        let life_es = g.bin(DagOp::Add, life_new, es_new);
        let pool_new = g.bin(DagOp::Add, life_es, ward_c);
        let base_pool_c = g.c(f64_max(1.0, b.life + b.energy_shield + b.ward));
        let pool_ratio = g.bin(DagOp::Div, pool_new, base_pool_c);

        // Armour & physical mitigation ratio
        let base_arm_c = g.c(b.armour);
        let d_arm_f = g.p(DagParams::D_ARMOUR_FLAT);
        let d_arm_i = g.p(DagParams::D_ARMOUR_INC_PCT);
        let arm_i_t = g.bin(DagOp::Mul, d_arm_i, hundred_inv);
        let arm_m_raw = g.bin(DagOp::Add, one, arm_i_t);
        let arm_m = g.bin(DagOp::Max, arm_m_raw, zero);
        let arm_sum = g.bin(DagOp::Add, base_arm_c, d_arm_f);
        let arm_scaled = g.bin(DagOp::Mul, arm_sum, arm_m);
        let arm_new = g.bin(DagOp::Max, arm_scaled, zero);

        let ref_phys = f64_max(100.0, b.enemy_damage[0]);
        let phys_denom_c = g.c(ref_phys * 10.0);
        let base_arm_dr = b.armour / (b.armour + ref_phys * 10.0);
        let base_phys_keep_c = g.c(f64_max(0.1, 1.0 - f64_min(0.9, base_arm_dr + b.phys_flat_dr * 0.01)));
        let arm_new_denom = g.bin(DagOp::Add, arm_new, phys_denom_c);
        let arm_new_dr = g.bin(DagOp::Div, arm_new, arm_new_denom);
        let dr_cap_c = g.c(0.9);
        let dr_keep_floor_c = g.c(0.1);
        let arm_new_dr_cap = g.bin(DagOp::Min, arm_new_dr, dr_cap_c);
        let phys_keep_raw = g.bin(DagOp::Sub, one, arm_new_dr_cap);
        let phys_keep_new = g.bin(DagOp::Max, phys_keep_raw, dr_keep_floor_c);
        let phys_mit_ratio = g.bin(DagOp::Div, base_phys_keep_c, phys_keep_new);

        // Elemental resist ratio (min resist across F/C/L)
        let base_ele_r = f64_min(b.resist[3], f64_min(b.resist[2], b.resist[1]));
        let base_ele_cap = f64_min(b.resist_max[3], f64_min(b.resist_max[2], b.resist_max[1]));
        let base_ele_r_c = g.c(base_ele_r);
        let base_ele_cap_c = g.c(base_ele_cap);
        let res_floor_c = g.c(-200.0);
        let ele_keep_floor_c = g.c(0.05);
        let d_all_res = g.p(DagParams::D_ALL_RES);
        let ele_r_raw = g.bin(DagOp::Add, base_ele_r_c, d_all_res);
        let ele_r_cap = g.bin(DagOp::Min, ele_r_raw, base_ele_cap_c);
        let ele_r_floor = g.bin(DagOp::Max, ele_r_cap, res_floor_c);
        let ele_r_frac = g.bin(DagOp::Mul, ele_r_floor, hundred_inv);
        let ele_keep_raw = g.bin(DagOp::Sub, one, ele_r_frac);
        let ele_keep_new = g.bin(DagOp::Max, ele_keep_raw, ele_keep_floor_c);
        let base_ele_keep_c = g.c(f64_max(0.05, 1.0 - base_ele_r * 0.01));
        let ele_mit_ratio = g.bin(DagOp::Div, base_ele_keep_c, ele_keep_new);

        // Evasion avoidance ratio
        let base_eva_c = g.c(b.evasion);
        let d_eva_f = g.p(DagParams::D_EVASION_FLAT);
        let d_eva_i = g.p(DagParams::D_EVASION_INC_PCT);
        let eva_i_t = g.bin(DagOp::Mul, d_eva_i, hundred_inv);
        let eva_m_raw = g.bin(DagOp::Add, one, eva_i_t);
        let eva_m = g.bin(DagOp::Max, eva_m_raw, zero);
        let eva_sum = g.bin(DagOp::Add, base_eva_c, d_eva_f);
        let eva_scaled = g.bin(DagOp::Mul, eva_sum, eva_m);
        let eva_new = g.bin(DagOp::Max, eva_scaled, zero);
        let e_acc = f64_max(10.0, sm.enemy_accuracy);
        let base_hit_m_c = g.c(f64_clamp(1.0 - (0.95 * b.evasion) / (b.evasion + 4.0 * e_acc), 0.05, 1.0));
        let four_acc_c = g.c(4.0 * e_acc);
        let eva_k_c = g.c(0.95);
        let eva_denom = g.bin(DagOp::Add, eva_new, four_acc_c);
        let eva_num = g.bin(DagOp::Mul, eva_new, eva_k_c);
        let eva_frac = g.bin(DagOp::Div, eva_num, eva_denom);
        let eva_hit_raw = g.bin(DagOp::Sub, one, eva_frac);
        let eva_hit_new = g.bin(DagOp::Max, eva_hit_raw, ele_keep_floor_c);
        let evade_ratio = g.bin(DagOp::Div, base_hit_m_c, eva_hit_new);

        // Combine EHP, PhysMaxHit, EleMaxHit
        let phys_max_ratio = g.bin(DagOp::Mul, pool_ratio, phys_mit_ratio);
        let ele_max_ratio = g.bin(DagOp::Mul, pool_ratio, ele_mit_ratio);
        let mit_prod = g.bin(DagOp::Mul, phys_mit_ratio, ele_mit_ratio);
        let mit_geom = g.un(DagOp::Sqrt, mit_prod);
        let avg_mit = g.bin(DagOp::Mul, mit_geom, evade_ratio);
        let ehp_ratio = g.bin(DagOp::Mul, pool_ratio, avg_mit);

        let ehp_safe = g.bin(DagOp::Max, ehp_ratio, eps);
        let phys_safe = g.bin(DagOp::Max, phys_max_ratio, eps);
        let ele_safe = g.bin(DagOp::Max, ele_max_ratio, eps);
        let d_log_ehp = g.un(DagOp::Ln, ehp_safe);
        let d_log_phys = g.un(DagOp::Ln, phys_safe);
        let d_log_ele = g.un(DagOp::Ln, ele_safe);

        // Spirit & Mana regen linear deltas
        let d_spirit = g.p(DagParams::D_SPIRIT_FLAT);
        let d_mr_inc = g.p(DagParams::D_MANA_REGEN_INC_PCT);
        let base_mr_c = g.c(b.mana_regen_recovery);
        let d_mr_frac = g.bin(DagOp::Mul, d_mr_inc, hundred_inv);
        let d_mana_regen = g.bin(DagOp::Mul, base_mr_c, d_mr_frac);

        Self {
            nodes: g.nodes,
            outputs: [
                d_log_dps,
                d_log_ehp,
                d_log_phys,
                d_log_ele,
                d_spirit,
                d_mana_regen,
            ],
        }
    }

    /// Evaluate batch using runtime CPUID-dispatched fastest safe SIMD tier.
    pub fn eval_batch(&self, params: &[[f64; DAG_PARAM_COUNT]], out: &mut [[f64; DAG_OUT_COUNT]]) {
        match detect_simd_tier() {
            SimdTier::Avx512F => {
                #[cfg(target_arch = "x86_64")]
                // SAFETY: `detect_simd_tier()` confirmed CPUID + OSXSAVE + XCR0 AVX-512F support.
                unsafe {
                    self.eval_batch_avx512(params, out);
                }
                #[cfg(not(target_arch = "x86_64"))]
                self.eval_batch_scalar(params, out);
            }
            SimdTier::Avx2Fma => {
                #[cfg(target_arch = "x86_64")]
                // SAFETY: `detect_simd_tier()` confirmed CPUID + OSXSAVE + XCR0 AVX2+FMA support.
                unsafe {
                    self.eval_batch_avx2(params, out);
                }
                #[cfg(not(target_arch = "x86_64"))]
                self.eval_batch_scalar(params, out);
            }
            SimdTier::Scalar => self.eval_batch_scalar(params, out),
        }
    }

    /// Portable `#![no_std]` scalar evaluator.
    pub fn eval_batch_scalar(
        &self,
        params: &[[f64; DAG_PARAM_COUNT]],
        out: &mut [[f64; DAG_OUT_COUNT]],
    ) {
        let count = params.len().min(out.len());
        let mut regs = vec![0.0f64; self.nodes.len()];
        for i in 0..count {
            let p = &params[i];
            for (ni, node) in self.nodes.iter().enumerate() {
                regs[ni] = match node.op {
                    DagOp::Const => node.imm,
                    DagOp::Param => p[node.a as usize],
                    DagOp::Add => regs[node.a as usize] + regs[node.b as usize],
                    DagOp::Sub => regs[node.a as usize] - regs[node.b as usize],
                    DagOp::Mul => regs[node.a as usize] * regs[node.b as usize],
                    DagOp::Div => regs[node.a as usize] / regs[node.b as usize],
                    DagOp::Max => f64_max(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Min => f64_min(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Sqrt => f64_sqrt(regs[node.a as usize]),
                    DagOp::Ln => f64_ln(regs[node.a as usize]),
                };
            }
            for o in 0..DAG_OUT_COUNT {
                out[i][o] = regs[self.outputs[o] as usize];
            }
        }
    }

    /// AVX2+FMA 4-wide `f64` batch evaluator (handles any batch length via scalar tail).
    ///
    /// # Safety
    /// Caller must verify AVX2 + FMA + OSXSAVE + XCR0 XMM/YMM support first.
    #[cfg(target_arch = "x86_64")]
    #[target_feature(enable = "avx2,fma")]
    pub unsafe fn eval_batch_avx2(
        &self,
        params: &[[f64; DAG_PARAM_COUNT]],
        out: &mut [[f64; DAG_OUT_COUNT]],
    ) {
        use core::arch::x86_64::{
            _mm256_add_pd, _mm256_div_pd, _mm256_max_pd, _mm256_min_pd, _mm256_mul_pd,
            _mm256_set1_pd, _mm256_set_pd, _mm256_sqrt_pd, _mm256_storeu_pd, _mm256_sub_pd,
            __m256d,
        };

        let count = params.len().min(out.len());
        let mut regs = vec![_mm256_set1_pd(0.0); self.nodes.len()];
        let mut lane_buf = [0.0f64; 4];

        let mut i = 0usize;
        while i + 4 <= count {
            for (ni, node) in self.nodes.iter().enumerate() {
                regs[ni] = match node.op {
                    DagOp::Const => _mm256_set1_pd(node.imm),
                    DagOp::Param => {
                        let k = node.a as usize;
                        _mm256_set_pd(
                            params[i + 3][k],
                            params[i + 2][k],
                            params[i + 1][k],
                            params[i][k],
                        )
                    }
                    DagOp::Add => _mm256_add_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Sub => _mm256_sub_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Mul => _mm256_mul_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Div => _mm256_div_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Max => _mm256_max_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Min => _mm256_min_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Sqrt => _mm256_sqrt_pd(regs[node.a as usize]),
                    DagOp::Ln => {
                        let v: __m256d = regs[node.a as usize];
                        _mm256_storeu_pd(lane_buf.as_mut_ptr(), v);
                        _mm256_set_pd(
                            f64_ln(lane_buf[3]),
                            f64_ln(lane_buf[2]),
                            f64_ln(lane_buf[1]),
                            f64_ln(lane_buf[0]),
                        )
                    }
                };
            }
            for o in 0..DAG_OUT_COUNT {
                _mm256_storeu_pd(lane_buf.as_mut_ptr(), regs[self.outputs[o] as usize]);
                for lane in 0..4 {
                    out[i + lane][o] = lane_buf[lane];
                }
            }
            i += 4;
        }
        if i < count {
            self.eval_batch_scalar(&params[i..count], &mut out[i..count]);
        }
    }

    /// AVX-512F 8-wide `f64` batch evaluator (handles any batch length via AVX2/scalar tail).
    ///
    /// # Safety
    /// Caller must verify AVX-512F + OSXSAVE + XCR0 ZMM support first.
    #[cfg(target_arch = "x86_64")]
    #[target_feature(enable = "avx512f")]
    pub unsafe fn eval_batch_avx512(
        &self,
        params: &[[f64; DAG_PARAM_COUNT]],
        out: &mut [[f64; DAG_OUT_COUNT]],
    ) {
        use core::arch::x86_64::{
            _mm512_add_pd, _mm512_div_pd, _mm512_max_pd, _mm512_min_pd, _mm512_mul_pd,
            _mm512_set1_pd, _mm512_set_pd, _mm512_sqrt_pd, _mm512_storeu_pd, _mm512_sub_pd,
        };

        let count = params.len().min(out.len());
        let mut regs = vec![_mm512_set1_pd(0.0); self.nodes.len()];
        let mut lane_buf = [0.0f64; 8];

        let mut i = 0usize;
        while i + 8 <= count {
            for (ni, node) in self.nodes.iter().enumerate() {
                regs[ni] = match node.op {
                    DagOp::Const => _mm512_set1_pd(node.imm),
                    DagOp::Param => {
                        let k = node.a as usize;
                        _mm512_set_pd(
                            params[i + 7][k],
                            params[i + 6][k],
                            params[i + 5][k],
                            params[i + 4][k],
                            params[i + 3][k],
                            params[i + 2][k],
                            params[i + 1][k],
                            params[i][k],
                        )
                    }
                    DagOp::Add => _mm512_add_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Sub => _mm512_sub_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Mul => _mm512_mul_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Div => _mm512_div_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Max => _mm512_max_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Min => _mm512_min_pd(regs[node.a as usize], regs[node.b as usize]),
                    DagOp::Sqrt => _mm512_sqrt_pd(regs[node.a as usize]),
                    DagOp::Ln => {
                        _mm512_storeu_pd(lane_buf.as_mut_ptr(), regs[node.a as usize]);
                        _mm512_set_pd(
                            f64_ln(lane_buf[7]),
                            f64_ln(lane_buf[6]),
                            f64_ln(lane_buf[5]),
                            f64_ln(lane_buf[4]),
                            f64_ln(lane_buf[3]),
                            f64_ln(lane_buf[2]),
                            f64_ln(lane_buf[1]),
                            f64_ln(lane_buf[0]),
                        )
                    }
                };
            }
            for o in 0..DAG_OUT_COUNT {
                _mm512_storeu_pd(lane_buf.as_mut_ptr(), regs[self.outputs[o] as usize]);
                for lane in 0..8 {
                    out[i + lane][o] = lane_buf[lane];
                }
            }
            i += 8;
        }
        if i < count {
            self.eval_batch_scalar(&params[i..count], &mut out[i..count]);
        }
    }
}
