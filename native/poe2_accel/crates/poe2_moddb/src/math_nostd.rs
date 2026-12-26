//! Pure `#![no_std]` IEEE-754 floating-point helpers (no `std`, no `libm`, WASM-clean).

#[inline(always)]
pub fn f64_abs(x: f64) -> f64 {
    f64::from_bits(x.to_bits() & 0x7fff_ffff_ffff_ffff)
}

#[inline(always)]
pub fn f64_min(a: f64, b: f64) -> f64 {
    if a < b {
        a
    } else {
        b
    }
}

#[inline(always)]
pub fn f64_max(a: f64, b: f64) -> f64 {
    if a > b {
        a
    } else {
        b
    }
}

#[inline(always)]
pub fn f64_clamp(x: f64, lo: f64, hi: f64) -> f64 {
    f64_min(f64_max(x, lo), hi)
}

/// Truncate toward zero (matches Lua `math.modf`). Exact for |x| < 2^52.
#[inline(always)]
pub fn f64_trunc(x: f64) -> f64 {
    let bits = x.to_bits();
    let exp = ((bits >> 52) & 0x7ff) as i32 - 1023;
    if exp < 0 {
        return if (bits >> 63) != 0 { -0.0 } else { 0.0 };
    }
    if exp >= 52 {
        return x;
    }
    let mask = !((1u64 << (52 - exp)) - 1);
    f64::from_bits(bits & mask)
}

/// Floor toward negative infinity (matches Lua `math.floor`).
#[inline(always)]
pub fn f64_floor(x: f64) -> f64 {
    let t = f64_trunc(x);
    if t > x {
        t - 1.0
    } else {
        t
    }
}

/// Ceil toward positive infinity (matches Lua `math.ceil`).
#[inline(always)]
pub fn f64_ceil(x: f64) -> f64 {
    let t = f64_trunc(x);
    if t < x {
        t + 1.0
    } else {
        t
    }
}

/// PoB2 `round(x, decimals)` — half away from zero (`floor(x + 0.5)` for `x >= 0`).
#[inline(always)]
pub fn pob_round(x: f64) -> f64 {
    if x >= 0.0 {
        f64_floor(x + 0.5)
    } else {
        -f64_floor(-x + 0.5)
    }
}

#[inline(always)]
pub fn pob_round2(x: f64) -> f64 {
    pob_round(x * 100.0) * 0.01
}

/// Full-precision IEEE-754 square root in pure `#![no_std]` (matches hardware sqrt to <= 1 ULP).
#[inline]
pub fn f64_sqrt(x: f64) -> f64 {
    if x <= 0.0 {
        return if x == 0.0 { x } else { f64::NAN };
    }
    if !x.is_finite() {
        return x;
    }
    #[cfg(target_arch = "x86_64")]
    {
        // SAFETY: SSE2 is architecturally guaranteed on x86_64.
        unsafe {
            use core::arch::x86_64::{_mm_cvtsd_f64, _mm_set_sd, _mm_sqrt_sd};
            let v = _mm_set_sd(x);
            return _mm_cvtsd_f64(_mm_sqrt_sd(v, v));
        }
    }
    #[cfg(not(target_arch = "x86_64"))]
    {
        // Fast bit-hack initial guess + 5 Newton-Raphson iterations -> full 53-bit precision.
        let mut bits = x.to_bits();
        bits = (bits >> 1) + 0x1ff8_0000_0000_0000;
        let mut y = f64::from_bits(bits);
        for _ in 0..5 {
            y = 0.5 * (y + x / y);
        }
        y
    }
}

/// Full-precision natural logarithm `ln(x)` in pure `#![no_std]` (<= 1e-15 relative error).
#[inline]
pub fn f64_ln(x: f64) -> f64 {
    if x <= 0.0 {
        return if x == 0.0 { f64::NEG_INFINITY } else { f64::NAN };
    }
    if x.is_infinite() {
        return f64::INFINITY;
    }
    if x.is_nan() {
        return f64::NAN;
    }
    const LN2_HI: f64 = 6.931_471_803_691_238e-1;
    const LN2_LO: f64 = 1.908_214_929_270_587_7e-10;
    const SQRT2_HALF: f64 = 0.707_106_781_186_547_6;

    // Extract exponent & mantissa in [1, 2)
    let mut bits = x.to_bits();
    let mut exp = ((bits >> 52) & 0x7ff) as i32 - 1023;
    // Handle subnormals
    if exp == -1023 {
        let scaled = x * f64::from_bits((1023u64 + 52) << 52);
        bits = scaled.to_bits();
        exp = ((bits >> 52) & 0x7ff) as i32 - 1023 - 52;
    }
    let mut m = f64::from_bits((bits & 0x000f_ffff_ffff_ffff) | 0x3ff0_0000_0000_0000);
    // Reduce m into [sqrt(0.5), sqrt(2)] so |t| <= 0.1716
    if m > SQRT2_HALF * 2.0 {
        m *= 0.5;
        exp += 1;
    }
    let t = (m - 1.0) / (m + 1.0);
    let t2 = t * t;
    // Degree-15 odd series: max truncation error <= 0.1716^17 / 17 < 1e-14 -> add one more term -> < 1e-15
    let poly = 1.0
        + t2 * (1.0 / 3.0
            + t2 * (1.0 / 5.0
                + t2 * (1.0 / 7.0
                    + t2 * (1.0 / 9.0
                        + t2 * (1.0 / 11.0
                            + t2 * (1.0 / 13.0
                                + t2 * (1.0 / 15.0 + t2 * (1.0 / 17.0))))))));
    let ln_m = 2.0 * t * poly;
    let e = exp as f64;
    e * LN2_HI + (ln_m + e * LN2_LO)
}

#[inline(always)]
pub fn safe_log_ratio(new_val: f64, base_val: f64) -> f64 {
    let n = f64_max(new_val, 1.0);
    let b = f64_max(base_val, 1.0);
    f64_ln(n / b)
}
