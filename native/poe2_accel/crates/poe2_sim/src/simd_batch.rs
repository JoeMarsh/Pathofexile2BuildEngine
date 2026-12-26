//! Runtime CPUID-dispatched `x86_64` SIMD kernels (WASM-safe, no `-C target-cpu=native`).
//!
//! All `f64` mitigation kernels avoid FMA contraction so AVX-512F, AVX2, and scalar produce
//! bit-exact identical IEEE-754 results (`to_bits()` equality).

use crate::philox::fill_philox_f32;
#[cfg(target_arch = "x86_64")]
use crate::philox::{u32_to_uniform_f32, PHILOX_M0, PHILOX_M1, PHILOX_W0, PHILOX_W1};
use crate::types::{mitigate_hit, MitigationCurve};

pub const CPU_SSE41: u32 = 1 << 0;
pub const CPU_AVX2: u32 = 1 << 1;
pub const CPU_FMA: u32 = 1 << 2;
pub const CPU_AVX512F: u32 = 1 << 3;
pub const CPU_AVX512DQ: u32 = 1 << 4;
pub const CPU_AVX512BW: u32 = 1 << 5;
pub const CPU_AVX512VL: u32 = 1 << 6;

/// Safe `#![no_std]` runtime CPU feature detection checking OSXSAVE and XCR0 state
/// before advertising AVX2 or AVX-512 flags (prevents SIGILL on VMs/older OSes).
#[cfg(any(target_arch = "x86", target_arch = "x86_64"))]
pub fn detect_cpu_features() -> u32 {
    #[cfg(target_arch = "x86")]
    use core::arch::x86::{__cpuid, __cpuid_count, _xgetbv};
    #[cfg(target_arch = "x86_64")]
    use core::arch::x86_64::{__cpuid, __cpuid_count, _xgetbv};

    let mut features = 0u32;
    let max_leaf = __cpuid(0).eax;
    if max_leaf < 1 {
        return 0;
    }
    let leaf1 = __cpuid(1);
    if (leaf1.ecx & (1 << 19)) != 0 {
        features |= CPU_SSE41;
    }
    let osxsave = (leaf1.ecx & (1 << 27)) != 0;
    let avx_hw = (leaf1.ecx & (1 << 28)) != 0;
    let fma_hw = (leaf1.ecx & (1 << 12)) != 0;

    if osxsave && avx_hw {
        // Safety: OSXSAVE (CPUID.1:ECX.27) was just verified.
        let xcr0 = unsafe { _xgetbv(0) };
        let avx_os = (xcr0 & 0x6) == 0x6; // XMM + YMM enabled by OS
        let avx512_os = (xcr0 & 0xE6) == 0xE6; // XMM + YMM + opmask + ZMM0..31 enabled by OS

        if avx_os && fma_hw {
            features |= CPU_FMA;
        }
        if max_leaf >= 7 {
            let leaf7 = __cpuid_count(7, 0);
            if avx_os && (leaf7.ebx & (1 << 5)) != 0 {
                features |= CPU_AVX2;
            }
            if avx512_os {
                if (leaf7.ebx & (1 << 16)) != 0 {
                    features |= CPU_AVX512F;
                }
                if (leaf7.ebx & (1 << 17)) != 0 {
                    features |= CPU_AVX512DQ;
                }
                if (leaf7.ebx & (1 << 30)) != 0 {
                    features |= CPU_AVX512BW;
                }
                if (leaf7.ebx & (1 << 31)) != 0 {
                    features |= CPU_AVX512VL;
                }
            }
        }
    }
    features
}

#[cfg(not(any(target_arch = "x86", target_arch = "x86_64")))]
pub fn detect_cpu_features() -> u32 {
    0
}

/// Scalar reference mitigation evaluator matching `types::mitigate_hit` bit-for-bit.
pub fn batch_mitigation_eval_scalar(hits: &[f64], curve: &MitigationCurve, out: &mut [f64]) {
    let n = hits.len().min(out.len());
    for i in 0..n {
        out[i] = mitigate_hit(curve, hits[i]);
    }
}

/// Runtime-dispatched mitigation evaluator using AVX-512F -> AVX2 -> scalar fallback.
///
/// Always checks both `features` and live CPUID/OS state on `x86_64` to stay sound even if
/// callers pass a forged `features` bitmask.
pub fn batch_mitigation_eval_dispatch(
    hits: &[f64],
    curve: &MitigationCurve,
    out: &mut [f64],
    features: u32,
) {
    let n = hits.len().min(out.len());
    if n == 0 {
        return;
    }
    #[cfg(target_arch = "x86_64")]
    {
        let avail = features & detect_cpu_features();
        if (avail & CPU_AVX512F) != 0 {
            unsafe {
                batch_mitigation_eval_avx512f(&hits[..n], curve, &mut out[..n]);
            }
            return;
        }
        if (avail & CPU_AVX2) != 0 {
            unsafe {
                batch_mitigation_eval_avx2(&hits[..n], curve, &mut out[..n]);
            }
            return;
        }
    }
    let _ = features;
    batch_mitigation_eval_scalar(&hits[..n], curve, &mut out[..n]);
}

/// Runtime-dispatched `Philox4x32-10` batch `f32` generator using AVX-512F -> AVX2 -> scalar fallback.
pub fn batch_philox_f32_dispatch(seed: u64, counter_start: u64, out: &mut [f32], features: u32) {
    if out.is_empty() {
        return;
    }
    #[cfg(target_arch = "x86_64")]
    {
        let avail = features & detect_cpu_features();
        if (avail & CPU_AVX512F) != 0 {
            unsafe {
                batch_philox_f32_avx512f(seed, counter_start, out);
            }
            return;
        }
        if (avail & CPU_AVX2) != 0 {
            unsafe {
                batch_philox_f32_avx2(seed, counter_start, out);
            }
            return;
        }
    }
    let _ = features;
    fill_philox_f32(seed, counter_start, out);
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn batch_mitigation_eval_avx2(hits: &[f64], curve: &MitigationCurve, out: &mut [f64]) {
    use core::arch::x86_64::{
        _mm256_add_pd, _mm256_blendv_pd, _mm256_cmp_pd, _mm256_div_pd, _mm256_loadu_pd,
        _mm256_mul_pd, _mm256_set1_pd, _mm256_setzero_pd, _mm256_storeu_pd, _mm256_sub_pd,
        _CMP_LE_OQ, _CMP_LT_OQ,
    };

    let n = hits.len().min(out.len());
    let zero = _mm256_setzero_pd();
    let one = _mm256_set1_pd(1.0);
    let mode = curve.mode;
    let pool2 = _mm256_set1_pd(curve.pool * 2.0);
    let max_hit = _mm256_set1_pd(curve.max_hit);
    let pool = _mm256_set1_pd(curve.pool);
    let armour = _mm256_set1_pd(curve.armour);
    let armour_ratio = _mm256_set1_pd(curve.armour_ratio);
    let max_pdr = _mm256_set1_pd(curve.max_pdr);
    let res_mult = _mm256_set1_pd(curve.res_mult);
    let other_mult = _mm256_set1_pd(curve.other_mult);

    let mut i = 0;
    while i + 4 <= n {
        let raw = _mm256_loadu_pd(hits.as_ptr().add(i));
        let le_zero = _mm256_cmp_pd::<_CMP_LE_OQ>(raw, zero);
        let res = if mode == 0 {
            _mm256_blendv_pd(pool2, zero, le_zero)
        } else if mode == 1 {
            let v = _mm256_mul_pd(_mm256_div_pd(raw, max_hit), pool);
            _mm256_blendv_pd(v, zero, le_zero)
        } else {
            // Exact scalar op order:
            // pdr = armour / (armour + armour_ratio * raw * res_mult)
            // eff = if pdr < max_pdr { pdr } else { max_pdr }
            // raw * (1.0 - eff) * other_mult
            let denom_term = _mm256_mul_pd(_mm256_mul_pd(armour_ratio, raw), res_mult);
            let pdr = _mm256_div_pd(armour, _mm256_add_pd(armour, denom_term));
            let lt_mask = _mm256_cmp_pd::<_CMP_LT_OQ>(pdr, max_pdr);
            let eff = _mm256_blendv_pd(max_pdr, pdr, lt_mask);
            let v = _mm256_mul_pd(_mm256_mul_pd(raw, _mm256_sub_pd(one, eff)), other_mult);
            _mm256_blendv_pd(v, zero, le_zero)
        };
        _mm256_storeu_pd(out.as_mut_ptr().add(i), res);
        i += 4;
    }
    if i < n {
        batch_mitigation_eval_scalar(&hits[i..n], curve, &mut out[i..n]);
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx512f")]
unsafe fn batch_mitigation_eval_avx512f(hits: &[f64], curve: &MitigationCurve, out: &mut [f64]) {
    use core::arch::x86_64::{
        _mm512_add_pd, _mm512_cmp_pd_mask, _mm512_div_pd, _mm512_loadu_pd, _mm512_mask_blend_pd,
        _mm512_mul_pd, _mm512_set1_pd, _mm512_setzero_pd, _mm512_storeu_pd, _mm512_sub_pd,
        _CMP_LE_OQ, _CMP_LT_OQ,
    };

    let n = hits.len().min(out.len());
    let zero = _mm512_setzero_pd();
    let one = _mm512_set1_pd(1.0);
    let mode = curve.mode;
    let pool2 = _mm512_set1_pd(curve.pool * 2.0);
    let max_hit = _mm512_set1_pd(curve.max_hit);
    let pool = _mm512_set1_pd(curve.pool);
    let armour = _mm512_set1_pd(curve.armour);
    let armour_ratio = _mm512_set1_pd(curve.armour_ratio);
    let max_pdr = _mm512_set1_pd(curve.max_pdr);
    let res_mult = _mm512_set1_pd(curve.res_mult);
    let other_mult = _mm512_set1_pd(curve.other_mult);

    let mut i = 0;
    while i + 8 <= n {
        let raw = _mm512_loadu_pd(hits.as_ptr().add(i));
        let le_zero = _mm512_cmp_pd_mask::<_CMP_LE_OQ>(raw, zero);
        let res = if mode == 0 {
            _mm512_mask_blend_pd(le_zero, pool2, zero)
        } else if mode == 1 {
            let v = _mm512_mul_pd(_mm512_div_pd(raw, max_hit), pool);
            _mm512_mask_blend_pd(le_zero, v, zero)
        } else {
            let denom_term = _mm512_mul_pd(_mm512_mul_pd(armour_ratio, raw), res_mult);
            let pdr = _mm512_div_pd(armour, _mm512_add_pd(armour, denom_term));
            let lt_mask = _mm512_cmp_pd_mask::<_CMP_LT_OQ>(pdr, max_pdr);
            let eff = _mm512_mask_blend_pd(lt_mask, max_pdr, pdr);
            let v = _mm512_mul_pd(_mm512_mul_pd(raw, _mm512_sub_pd(one, eff)), other_mult);
            _mm512_mask_blend_pd(le_zero, v, zero)
        };
        _mm512_storeu_pd(out.as_mut_ptr().add(i), res);
        i += 8;
    }
    if i < n {
        batch_mitigation_eval_scalar(&hits[i..n], curve, &mut out[i..n]);
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn batch_philox_f32_avx2(seed: u64, counter_start: u64, out: &mut [f32]) {
    use core::arch::x86_64::{
        _mm256_add_epi32, _mm256_loadu_si256, _mm256_mul_epu32, _mm256_set1_epi64x,
        _mm256_srli_epi64, _mm256_storeu_si256, _mm256_xor_si256, __m256i,
    };

    let m0 = _mm256_set1_epi64x(PHILOX_M0 as i64);
    let m1 = _mm256_set1_epi64x(PHILOX_M1 as i64);
    let w0 = _mm256_set1_epi64x(PHILOX_W0 as i64);
    let w1 = _mm256_set1_epi64x(PHILOX_W1 as i64);
    let k0_init = _mm256_set1_epi64x((seed as u32) as i64);
    let k1_init = _mm256_set1_epi64x(((seed >> 32) as u32) as i64);
    let zero = _mm256_set1_epi64x(0);

    let mut ctr = counter_start;
    let mut i = 0;
    let mut buf0 = [0u64; 4];
    let mut buf1 = [0u64; 4];
    let mut buf2 = [0u64; 4];
    let mut buf3 = [0u64; 4];

    while i + 16 <= out.len() {
        let c0_arr = [
            (ctr.wrapping_add(0) as u32) as u64,
            (ctr.wrapping_add(1) as u32) as u64,
            (ctr.wrapping_add(2) as u32) as u64,
            (ctr.wrapping_add(3) as u32) as u64,
        ];
        let c1_arr = [
            ((ctr.wrapping_add(0) >> 32) as u32) as u64,
            ((ctr.wrapping_add(1) >> 32) as u32) as u64,
            ((ctr.wrapping_add(2) >> 32) as u32) as u64,
            ((ctr.wrapping_add(3) >> 32) as u32) as u64,
        ];
        let mut c0 = _mm256_loadu_si256(c0_arr.as_ptr() as *const __m256i);
        let mut c1 = _mm256_loadu_si256(c1_arr.as_ptr() as *const __m256i);
        let mut c2 = zero;
        let mut c3 = zero;
        let mut k0 = k0_init;
        let mut k1 = k1_init;

        for _ in 0..10 {
            let p0 = _mm256_mul_epu32(m0, c0);
            let p1 = _mm256_mul_epu32(m1, c2);
            let hi0 = _mm256_srli_epi64::<32>(p0);
            let hi1 = _mm256_srli_epi64::<32>(p1);
            let nc0 = _mm256_xor_si256(_mm256_xor_si256(hi1, c1), k0);
            let nc1 = p1;
            let nc2 = _mm256_xor_si256(_mm256_xor_si256(hi0, c3), k1);
            let nc3 = p0;
            c0 = nc0;
            c1 = nc1;
            c2 = nc2;
            c3 = nc3;
            k0 = _mm256_add_epi32(k0, w0);
            k1 = _mm256_add_epi32(k1, w1);
        }

        _mm256_storeu_si256(buf0.as_mut_ptr() as *mut __m256i, c0);
        _mm256_storeu_si256(buf1.as_mut_ptr() as *mut __m256i, c1);
        _mm256_storeu_si256(buf2.as_mut_ptr() as *mut __m256i, c2);
        _mm256_storeu_si256(buf3.as_mut_ptr() as *mut __m256i, c3);

        for lane in 0..4 {
            let base = i + lane * 4;
            out[base] = u32_to_uniform_f32(buf0[lane] as u32);
            out[base + 1] = u32_to_uniform_f32(buf1[lane] as u32);
            out[base + 2] = u32_to_uniform_f32(buf2[lane] as u32);
            out[base + 3] = u32_to_uniform_f32(buf3[lane] as u32);
        }
        ctr = ctr.wrapping_add(4);
        i += 16;
    }

    if i < out.len() {
        fill_philox_f32(seed, ctr, &mut out[i..]);
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx512f")]
unsafe fn batch_philox_f32_avx512f(seed: u64, counter_start: u64, out: &mut [f32]) {
    use core::arch::x86_64::{
        _mm512_add_epi32, _mm512_loadu_si512, _mm512_mul_epu32, _mm512_set1_epi64,
        _mm512_srli_epi64, _mm512_storeu_si512, _mm512_xor_si512,
    };

    let m0 = _mm512_set1_epi64(PHILOX_M0 as i64);
    let m1 = _mm512_set1_epi64(PHILOX_M1 as i64);
    let w0 = _mm512_set1_epi64(PHILOX_W0 as i64);
    let w1 = _mm512_set1_epi64(PHILOX_W1 as i64);
    let k0_init = _mm512_set1_epi64((seed as u32) as i64);
    let k1_init = _mm512_set1_epi64(((seed >> 32) as u32) as i64);
    let zero = _mm512_set1_epi64(0);

    let mut ctr = counter_start;
    let mut i = 0;
    let mut buf0 = [0u64; 8];
    let mut buf1 = [0u64; 8];
    let mut buf2 = [0u64; 8];
    let mut buf3 = [0u64; 8];

    while i + 32 <= out.len() {
        let mut c0_arr = [0u64; 8];
        let mut c1_arr = [0u64; 8];
        for lane in 0..8 {
            let v = ctr.wrapping_add(lane as u64);
            c0_arr[lane] = (v as u32) as u64;
            c1_arr[lane] = ((v >> 32) as u32) as u64;
        }
        let mut c0 = _mm512_loadu_si512(c0_arr.as_ptr() as *const _);
        let mut c1 = _mm512_loadu_si512(c1_arr.as_ptr() as *const _);
        let mut c2 = zero;
        let mut c3 = zero;
        let mut k0 = k0_init;
        let mut k1 = k1_init;

        for _ in 0..10 {
            let p0 = _mm512_mul_epu32(m0, c0);
            let p1 = _mm512_mul_epu32(m1, c2);
            let hi0 = _mm512_srli_epi64::<32>(p0);
            let hi1 = _mm512_srli_epi64::<32>(p1);
            let nc0 = _mm512_xor_si512(_mm512_xor_si512(hi1, c1), k0);
            let nc1 = p1;
            let nc2 = _mm512_xor_si512(_mm512_xor_si512(hi0, c3), k1);
            let nc3 = p0;
            c0 = nc0;
            c1 = nc1;
            c2 = nc2;
            c3 = nc3;
            k0 = _mm512_add_epi32(k0, w0);
            k1 = _mm512_add_epi32(k1, w1);
        }

        _mm512_storeu_si512(buf0.as_mut_ptr() as *mut _, c0);
        _mm512_storeu_si512(buf1.as_mut_ptr() as *mut _, c1);
        _mm512_storeu_si512(buf2.as_mut_ptr() as *mut _, c2);
        _mm512_storeu_si512(buf3.as_mut_ptr() as *mut _, c3);

        for lane in 0..8 {
            let base = i + lane * 4;
            out[base] = u32_to_uniform_f32(buf0[lane] as u32);
            out[base + 1] = u32_to_uniform_f32(buf1[lane] as u32);
            out[base + 2] = u32_to_uniform_f32(buf2[lane] as u32);
            out[base + 3] = u32_to_uniform_f32(buf3[lane] as u32);
        }
        ctr = ctr.wrapping_add(8);
        i += 32;
    }

    if i < out.len() {
        fill_philox_f32(seed, ctr, &mut out[i..]);
    }
}
