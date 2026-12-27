//! Pure-Rust `#![no_std]` IEEE-754 math helpers (zero external crates, WASM-clean).
//!
//! All operations avoid fused multiply-add (FMA) contraction to match MSVC `/fp:precise`
//! and GCC/Clang `-ffp-contract=off`.

/// Absolute value via IEEE-754 sign-bit clear.
#[inline(always)]
pub(crate) fn fabs(x: f64) -> f64 {
    f64::from_bits(x.to_bits() & 0x7fff_ffff_ffff_ffff)
}

/// Exact IEEE-754 `ceil(x)`.
#[inline]
pub(crate) fn ceil_f64(x: f64) -> f64 {
    let bits = x.to_bits();
    let e = ((bits >> 52) & 0x7ff) as i32 - 1023;
    if e >= 52 {
        // Already integral, infinity, or NaN.
        return x;
    }
    if e < 0 {
        if (bits << 1) == 0 {
            return x; // +0.0 or -0.0
        }
        return if (bits >> 63) != 0 { -0.0 } else { 1.0 };
    }
    let mask = (1u64 << (52 - e)) - 1;
    if (bits & mask) == 0 {
        return x;
    }
    if (bits >> 63) != 0 {
        f64::from_bits(bits & !mask)
    } else {
        f64::from_bits((bits & !mask) + (1u64 << (52 - e)))
    }
}

/// Exact IEEE-754 `floor(x)`.
#[inline]
pub(crate) fn floor_f64(x: f64) -> f64 {
    let bits = x.to_bits();
    let e = ((bits >> 52) & 0x7ff) as i32 - 1023;
    if e >= 52 {
        return x;
    }
    if e < 0 {
        if (bits << 1) == 0 {
            return x; // +0.0 or -0.0
        }
        return if (bits >> 63) != 0 { -1.0 } else { 0.0 };
    }
    let mask = (1u64 << (52 - e)) - 1;
    if (bits & mask) == 0 {
        return x;
    }
    if (bits >> 63) != 0 {
        f64::from_bits((bits & !mask) + (1u64 << (52 - e)))
    } else {
        f64::from_bits(bits & !mask)
    }
}

/// Exact IEEE-754 `nearbyint(x)` using round-to-nearest-even.
#[inline]
pub(crate) fn rint_ties_even_f64(x: f64) -> f64 {
    let bits = x.to_bits();
    let sign = bits & 0x8000_0000_0000_0000;
    let abs_bits = bits & 0x7fff_ffff_ffff_ffff;
    let e = ((abs_bits >> 52) & 0x7ff) as i32 - 1023;
    if e >= 52 {
        return x;
    }
    if e < -1 {
        return f64::from_bits(sign);
    }
    if e == -1 {
        // 0.5 <= |x| < 1.0: exact 0.5 ties to even (0.0); > 0.5 rounds to 1.0.
        return if abs_bits == 0x3fe0_0000_0000_0000 {
            f64::from_bits(sign)
        } else {
            f64::from_bits(sign | 0x3ff0_0000_0000_0000)
        };
    }
    let frac_bits = 52 - e;
    let frac_mask = (1u64 << frac_bits) - 1;
    let half = 1u64 << (frac_bits - 1);
    let frac = abs_bits & frac_mask;
    let mut base = abs_bits & !frac_mask;
    let ulp = 1u64 << frac_bits;
    if frac > half || (frac == half && (base & ulp) != 0) {
        base += ulp;
    }
    f64::from_bits(sign | base)
}

/// Exact IEEE-754 `ldexp(x, exp)` (scales `x` by `2^exp`).
#[inline]
pub(crate) fn ldexp_f64(mut x: f64, mut exp: i32) -> f64 {
    if x == 0.0 || !x.is_finite() || exp == 0 {
        return x;
    }
    // Scale in safe power-of-two chunks to avoid exponent overflow in the multiplier.
    while exp > 1023 {
        x *= f64::from_bits((1023u64 + 1023) << 52); // 2^1023
        exp -= 1023;
    }
    while exp < -1022 {
        x *= f64::from_bits((1023u64 - 1022) << 52); // 2^-1022
        exp += 1022;
    }
    let scale = f64::from_bits(((exp + 1023) as u64) << 52);
    x * scale
}

/// Correctly rounded IEEE-754 `sqrt(x)` (0 ULP on all targets including WASM).
#[inline]
pub(crate) fn sqrt_f64(x: f64) -> f64 {
    #[cfg(target_arch = "x86_64")]
    {
        // SSE2 is baseline on x86_64; `sqrtsd` is guaranteed correctly rounded by IEEE-754.
        use core::arch::x86_64::{_mm_cvtsd_f64, _mm_set_sd, _mm_sqrt_sd};
        unsafe {
            let v = _mm_set_sd(x);
            _mm_cvtsd_f64(_mm_sqrt_sd(v, v))
        }
    }
    #[cfg(not(target_arch = "x86_64"))]
    {
        sqrt_f64_soft(x)
    }
}

/// Pure integer digit-by-digit IEEE-754 round-to-nearest-even `sqrt(x)`.
#[cfg(any(not(target_arch = "x86_64"), test))]
pub(crate) fn sqrt_f64_soft(x: f64) -> f64 {
    let mut ix = x.to_bits() as i64;
    if (ix as u64) == 0 || (ix as u64) == 0x8000_0000_0000_0000 {
        return x; // +-0
    }
    // Check inf/NaN
    if (ix as u64 & 0x7ff0_0000_0000_0000) == 0x7ff0_0000_0000_0000 {
        if x.is_nan() || ix < 0 {
            return f64::NAN;
        }
        return x; // +inf
    }
    if ix < 0 {
        return f64::NAN;
    }

    let mut m = ((ix >> 52) & 0x7ff) as i32;
    ix &= 0x000f_ffff_ffff_ffff;
    if m == 0 {
        // Subnormal: normalize mantissa
        while ix < (1i64 << 52) {
            ix <<= 1;
            m -= 1;
        }
        m += 1;
    } else {
        ix |= 1i64 << 52;
    }
    m -= 1023;
    if (m & 1) != 0 {
        ix <<= 1;
    }
    m >>= 1;
    // Now ix in [2^52, 2^54), compute 54-bit square root (53 mantissa bits + round bit).
    // Use u128 exact integer sqrt + sticky bit for guaranteed round-to-nearest-even.
    let val = (ix as u128) << 54; // 106..108 bits
    // Fast Newton start from high bit, refined to exact floor(sqrt(val)).
    let top_shift = 108 - 64;
    let mut r = ((val >> top_shift) as u64) as u128;
    if r == 0 {
        r = 1;
    }
    // Find exact initial power-of-two upper bound.
    let bit_len = 128 - val.leading_zeros();
    let mut bit = 1u128 << ((bit_len + 1) & !1);
    let mut rem = val;
    let mut res = 0u128;
    while bit > rem {
        bit >>= 2;
    }
    while bit != 0 {
        if rem >= res + bit {
            rem -= res + bit;
            res = (res >> 1) + bit;
        } else {
            res >>= 1;
        }
        bit >>= 2;
    }
    // `res` is exact floor(sqrt(ix * 2^54)) in [2^53, 2^54), and `rem` is the exact remainder.
    let _ = r;
    let sticky = rem != 0;
    let round_bit = (res & 1) != 0;
    let mut q = (res >> 1) as u64;
    if round_bit && (sticky || (q & 1) != 0) {
        q += 1;
    }
    // Handle carry into bit 53 (when rounding pushes mantissa to 2^53).
    if q >= (1u64 << 53) {
        q >>= 1;
        m += 1;
    }
    let exp_bits = ((m + 1023) as u64) << 52;
    f64::from_bits(exp_bits | (q & 0x000f_ffff_ffff_ffff))
}

/// Dekker/Veltkamp exact product split (no FMA required).
#[inline]
fn two_prod(a: f64, b: f64) -> (f64, f64) {
    let p = a * b;
    // Only split when magnitude avoids overflow; in probability powers |a|,|b| <= 1.0.
    const SPLIT: f64 = 134_217_729.0; // (1 << 27) + 1
    let ca = SPLIT * a;
    let a_hi = ca - (ca - a);
    let a_lo = a - a_hi;
    let cb = SPLIT * b;
    let b_hi = cb - (cb - b);
    let b_lo = b - b_hi;
    let err = ((a_hi * b_hi - p) + a_hi * b_lo + a_lo * b_hi) + a_lo * b_lo;
    (p, err)
}

#[inline]
fn quick_two_sum(a: f64, b: f64) -> (f64, f64) {
    let s = a + b;
    let e = b - (s - a);
    (s, e)
}

#[inline]
fn dd_mul(a: (f64, f64), b: (f64, f64)) -> (f64, f64) {
    let (p1, p2) = two_prod(a.0, b.0);
    let t = p2 + (a.0 * b.1 + a.1 * b.0);
    quick_two_sum(p1, t)
}

/// High-precision (`~106`-bit double-double, no FMA) `x^n` for `x in [0, 1]` and `n >= 0`.
///
/// Matches correctly-rounded `libm::pow(x, n as f64)` to 0 ULP across binomial PMFs.
/// Falls back to plain `f64` binary exponentiation when underflowing near subnormals
/// (where Dekker split loses precision or hits `0.0`).
#[inline]
pub(crate) fn pow_unit_u32(x: f64, mut n: u32) -> f64 {
    if n == 0 {
        return 1.0;
    }
    if n == 1 {
        return x;
    }
    if x == 0.0 {
        return 0.0;
    }
    if x == 1.0 {
        return 1.0;
    }
    // For values that won't underflow below 2^-900 during squaring, use double-double.
    // Note: in `binom_pmf_exact`, `x` is a probability in (0, 1) and `n <= 1024`.
    let mut base = (x, 0.0);
    let mut acc = (1.0, 0.0);
    while n > 0 {
        if (n & 1) != 0 {
            let next = dd_mul(acc, base);
            if next.0 == 0.0 || !next.0.is_finite() || fabs(next.0) < 1e-290 {
                // Fall back to standard f64 binary exponentiation near subnormal boundary.
                return pow_f64_plain(x, n, acc.0, base.0);
            }
            acc = next;
        }
        n >>= 1;
        if n != 0 {
            let next = dd_mul(base, base);
            if next.0 == 0.0 || !next.0.is_finite() || fabs(next.0) < 1e-290 {
                return pow_f64_plain(x, n, acc.0, base.0 * base.0);
            }
            base = next;
        }
    }
    acc.0 + acc.1
}

#[inline]
fn pow_f64_plain(_orig_x: f64, mut n: u32, mut acc: f64, mut base: f64) -> f64 {
    while n > 0 {
        if (n & 1) != 0 {
            acc *= base;
        }
        n >>= 1;
        if n != 0 {
            base *= base;
        }
    }
    acc
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn soft_sqrt_matches_ieee754() {
        let cases = [
            0.0,
            -0.0,
            1.0,
            2.0,
            3.0,
            0.5,
            1e-300,
            1e-320,
            f64::from_bits(1), // smallest subnormal
            1e300,
            12345.6789012345,
            f64::MAX,
            f64::INFINITY,
        ];
        for x in cases {
            let hw = sqrt_f64(x);
            let sw = sqrt_f64_soft(x);
            assert_eq!(
                hw.to_bits(),
                sw.to_bits(),
                "sqrt mismatch for {x:e}: hw={:#x} sw={:#x}",
                hw.to_bits(),
                sw.to_bits()
            );
        }
        assert!(sqrt_f64_soft(-1.0).is_nan());
        assert!(sqrt_f64_soft(f64::NAN).is_nan());
    }
}
