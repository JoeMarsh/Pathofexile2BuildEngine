//! Kernel A: Binomial critical hits, `uses_to_kill`, `whole_uses`, and `hit_and_burn`.
//!
//! Bit-exact port of `_sim_kernel.c` Section 2 with compile-time exact `u64` table for
//! `n <= 67`, 16-word `UBig` exact integer Pascal triangle with IEEE-754 round-to-nearest-even
//! for `68 <= n <= 1024`, and Pascal `f64` fallback in `comb_f64` for `n > 1024`.

use alloc::vec;
use alloc::vec::Vec;

use crate::math::{ceil_f64, fabs, ldexp_f64, pow_unit_u32, rint_ties_even_f64};

pub const COMB_EXACT_MAX: usize = 67;
pub const COMB_BIG_MAX: usize = 1024;
const UBIG_WORDS: usize = 16;

const fn build_comb67() -> [[u64; COMB_EXACT_MAX + 1]; COMB_EXACT_MAX + 1] {
    let mut t = [[0u64; COMB_EXACT_MAX + 1]; COMB_EXACT_MAX + 1];
    let mut n = 0;
    while n <= COMB_EXACT_MAX {
        t[n][0] = 1;
        t[n][n] = 1;
        let mut k = 1;
        while k < n {
            t[n][k] = t[n - 1][k - 1] + t[n - 1][k];
            k += 1;
        }
        n += 1;
    }
    t
}

static COMB67: [[u64; COMB_EXACT_MAX + 1]; COMB_EXACT_MAX + 1] = build_comb67();

/// Exact binomial coefficient `C(n, k)` for `n <= 67`. Returns `None` if `n > 67`.
#[inline]
pub fn comb_u64(n: usize, k: usize) -> Option<u64> {
    if n > COMB_EXACT_MAX {
        return None;
    }
    if k > n {
        return Some(0);
    }
    Some(COMB67[n][k])
}

/// Binomial coefficient `C(n, k)` as `f64`:
/// - exact `u64` table for `n <= 67`
/// - exact 1024-bit `UBig` with IEEE-754 round-to-nearest-even for `68 <= n <= 1024`
/// - Pascal `f64` fallback for `n > 1024`.
pub fn comb_f64(n: usize, k: usize) -> f64 {
    if k > n {
        return 0.0;
    }
    let k = k.min(n - k);
    if k == 0 {
        return 1.0;
    }
    if n <= COMB_EXACT_MAX {
        return COMB67[n][k] as f64;
    }
    if n <= COMB_BIG_MAX {
        let mut ps = PascalState::new();
        if ps.advance_to(n) {
            return ps.row[k];
        }
    }
    // Pascal f64 fallback for n > 1024.
    let mut row = vec![0.0f64; k + 1];
    row[0] = 1.0;
    for m in 1..=n {
        let top = m.min(k);
        for j in (1..=top).rev() {
            row[j] += row[j - 1];
        }
    }
    row[k]
}

#[derive(Clone, Copy, Default)]
struct UBig {
    w: [u64; UBIG_WORDS],
}

#[inline]
fn ubig_add_inplace(a: &mut UBig, b: &UBig, nwords: usize) {
    let mut carry: u64 = 0;
    for i in 0..nwords {
        let (s1, c1) = a.w[i].overflowing_add(b.w[i]);
        let (s2, c2) = s1.overflowing_add(carry);
        a.w[i] = s2;
        carry = (c1 as u64) + (c2 as u64);
    }
}

#[inline]
fn ubig_bit_is_set(v: &UBig, bit_pos: usize) -> bool {
    ((v.w[bit_pos >> 6] >> (bit_pos & 63)) & 1) != 0
}

#[inline]
fn ubig_extract_top53(v: &UBig, shift: usize) -> u64 {
    let wi = shift >> 6;
    let bi = shift & 63;
    let mut lo = v.w[wi] >> bi;
    if bi > 11 && wi + 1 < UBIG_WORDS {
        lo |= v.w[wi + 1] << (64 - bi);
    }
    lo & ((1u64 << 53) - 1)
}

/// Exact IEEE-754 round-to-nearest-even matching CPython `PyLong_AsDouble`.
fn ubig_to_double_exact(v: &UBig, max_words: usize) -> f64 {
    let mut top = max_words - 1;
    while top > 0 && v.w[top] == 0 {
        top -= 1;
    }
    if top == 0 && v.w[0] < (1u64 << 53) {
        return v.w[0] as f64;
    }
    let tw = v.w[top];
    let mut msb: usize = 63;
    while msb > 0 && ((tw >> msb) & 1) == 0 {
        msb -= 1;
    }
    let bits = top * 64 + msb + 1;
    let shift = bits - 53;
    let mut mant = ubig_extract_top53(v, shift);
    let round_bit = ubig_bit_is_set(v, shift - 1);
    let mut sticky = false;
    let rem_bits = shift - 1;
    let full_words = rem_bits >> 6;
    let part_bits = rem_bits & 63;
    for i in 0..full_words {
        if v.w[i] != 0 {
            sticky = true;
            break;
        }
    }
    if !sticky && part_bits > 0 {
        if (v.w[full_words] & ((1u64 << part_bits) - 1)) != 0 {
            sticky = true;
        }
    }
    if round_bit && (sticky || (mant & 1) != 0) {
        mant += 1;
    }
    ldexp_f64(mant as f64, shift as i32)
}

#[inline]
fn binom_pmf_exact(hits: usize, k: usize, crit: f64, one_minus_crit: f64, comb_row: &[f64]) -> f64 {
    let c = if hits <= COMB_EXACT_MAX {
        COMB67[hits][k] as f64
    } else {
        comb_row[k]
    };
    c * pow_unit_u32(crit, k as u32) * pow_unit_u32(one_minus_crit, (hits - k) as u32)
}

struct PascalState {
    cur_n: isize,
    cur: Vec<UBig>,
    row: Vec<f64>,
}

impl PascalState {
    #[inline]
    fn new() -> Self {
        Self {
            cur_n: -1,
            cur: Vec::new(),
            row: Vec::new(),
        }
    }

    fn advance_to(&mut self, target_n: usize) -> bool {
        if target_n > COMB_BIG_MAX {
            return false;
        }
        if self.cur.is_empty() {
            self.cur.resize(COMB_BIG_MAX + 1, UBig::default());
            self.row.resize(COMB_BIG_MAX + 1, 0.0);
            for k in 0..=COMB_EXACT_MAX {
                self.cur[k].w[0] = COMB67[COMB_EXACT_MAX][k];
            }
            self.cur_n = COMB_EXACT_MAX as isize;
        }
        for m in (self.cur_n as usize + 1)..=target_n {
            let nwords = ((m >> 6) + 1).min(UBIG_WORDS);
            self.cur[m] = UBig::default();
            self.cur[m].w[0] = 1;
            for k in (1..m).rev() {
                let prev = self.cur[k - 1];
                ubig_add_inplace(&mut self.cur[k], &prev, nwords);
            }
        }
        self.cur_n = target_n as isize;
        let max_words = ((target_n >> 6) + 1).min(UBIG_WORDS);
        for k in 0..=target_n {
            self.row[k] = ubig_to_double_exact(&self.cur[k], max_words);
        }
        true
    }
}

/// Exact CPython 3.12 `builtins.sum()` Neumaier compensated summation.
#[derive(Clone, Copy, Default)]
pub(crate) struct PyFloatSum {
    hi: f64,
    lo: f64,
}

impl PyFloatSum {
    #[inline]
    pub(crate) fn new() -> Self {
        Self { hi: 0.0, lo: 0.0 }
    }

    #[inline]
    pub(crate) fn add(&mut self, x: f64) {
        let hi = self.hi;
        let t = hi + x;
        let c = if fabs(hi) >= fabs(x) {
            (hi - t) + x
        } else {
            (x - t) + hi
        };
        self.hi = t;
        self.lo += c;
    }

    #[inline]
    pub(crate) fn result(&self) -> f64 {
        self.hi + self.lo
    }
}

/// Expected uses to kill given normalized `life`, `crit` chance, crit `bonus`, and `rolls` per use.
pub fn uses_to_kill(life: f64, crit: f64, bonus: f64, rolls: i32) -> f64 {
    if crit <= 0.0 || bonus <= 0.0 || life > 25.0 {
        return ceil_f64(life - 1e-6);
    }
    let ordinary = 1.0 / (1.0 + crit * bonus) / (rolls as f64);
    let mut total = 1.0;
    let mut uses: i32 = 1;
    let one_minus_crit = 1.0 - crit;
    let mut ps = PascalState::new();
    while ((uses * rolls) as f64) * ordinary < life - 1e-6 {
        let hits = (uses * rolls) as usize;
        let fewer = ceil_f64(((life - 1e-6) / ordinary - (hits as f64)) / bonus) as i32;
        if fewer > 0 {
            let limit = (fewer as usize).min(hits + 1);
            if hits > COMB_EXACT_MAX && !ps.advance_to(hits) {
                return f64::NAN;
            }
            let mut fs = PyFloatSum::new();
            for k in 0..limit {
                fs.add(binom_pmf_exact(hits, k, crit, one_minus_crit, &ps.row));
            }
            total += fs.result();
        }
        uses += 1;
    }
    total
}

/// Exact port of `_sim_kernel.c::whole_uses_impl`.
pub fn whole_uses(
    first: f64,
    use_s: f64,
    life: f64,
    hit: f64,
    reaches: f64,
    runs: bool,
    crit: f64,
    bonus: f64,
    rolls: i32,
) -> f64 {
    if life <= 0.0 {
        return first;
    }
    let uses = if runs {
        ceil_f64(life / hit - 1e-6)
    } else {
        let ratio = life / hit;
        let rounded = rint_ties_even_f64(ratio * 1000.0) / 1000.0;
        let u = uses_to_kill(rounded, crit, bonus, rolls);
        if u.is_nan() {
            return f64::NAN;
        }
        u
    };
    let r = if reaches > 1.0 { reaches } else { 1.0 };
    let base = first + (r * uses - 1.0) * use_s;
    if runs {
        base + (life / hit - uses + 1.0) * use_s
    } else {
        base
    }
}

/// Exact port of `_sim_kernel.c::hit_and_burn_impl`.
/// Returns `Some((best, attack))` or `None` on invalid inputs (`burns.is_empty()` or `hits > 1024`).
#[allow(clippy::too_many_arguments)]
pub fn hit_and_burn(
    first: f64,
    use_s: f64,
    life: f64,
    hit: f64,
    burns: &[f64],
    lasts: f64,
    reaches: f64,
    least: f64,
    crit_chance: f64,
    crit_bonus: f64,
    crit_rolls: i32,
) -> Option<(f64, f64)> {
    if life <= 0.0 {
        let v = if first > least { first } else { least };
        return Some((v, v));
    }
    if burns.is_empty() {
        return None;
    }
    let n_burns = burns.len();
    let mut best = f64::INFINITY;
    let mut attack = f64::INFINITY;
    let r = if reaches > 1.0 { reaches } else { 1.0 };
    let top = burns[n_burns - 1];
    let ordinary = hit / (1.0 + crit_chance * crit_bonus) / (crit_rolls as f64);
    let min_use_lasts = if use_s < lasts { use_s } else { lasts };

    let uses_raw = ceil_f64((life - top * (lasts - use_s)) / (hit + top * use_s) - 1e-6);
    let mut uses: usize = if uses_raw > 1.0 { uses_raw as usize } else { 1 };

    let mut burnt_fs = PyFloatSum::new();
    let pre_lim = (uses - 1).min(n_burns);
    for b in &burns[..pre_lim] {
        burnt_fs.add(*b);
    }
    let mut burnt = burnt_fs.result() * min_use_lasts;

    let one_minus_chance = 1.0 - crit_chance;
    let mut ps = PascalState::new();

    while uses <= n_burns {
        let busy = first + (r * (uses as f64) - 1.0) * use_s;
        if busy >= best {
            break;
        }
        let hits = uses * (crit_rolls as usize);
        if hits > COMB_EXACT_MAX && !ps.advance_to(hits) {
            return None;
        }
        let none = binom_pmf_exact(hits, 0, crit_chance, one_minus_chance, &ps.row);
        let weakest = burns[uses - 1] * (none + (1.0 - none) / (1.0 + crit_bonus));

        let rem0 = life - (hits as f64) * ordinary - burnt;
        let wait = if rem0 > 0.0 {
            if crit_chance > 0.0 {
                let mut some_sum = 0.0;
                for k in 1..=hits {
                    let rem =
                        life - ((hits as f64) + (k as f64) * crit_bonus) * ordinary - burnt;
                    if rem <= 0.0 {
                        break;
                    }
                    let share = binom_pmf_exact(hits, k, crit_chance, one_minus_chance, &ps.row);
                    some_sum += share * rem;
                }
                (none * rem0 + some_sum / (1.0 + crit_bonus)) / weakest
            } else {
                (none * rem0) / weakest
            }
        } else {
            0.0
        };
        if wait <= lasts {
            if busy + wait >= best {
                break;
            }
            best = busy + wait;
            attack = busy;
        }
        burnt += burns[uses - 1] * min_use_lasts;
        uses += 1;
    }

    if best.is_infinite() {
        let eff_hit = hit + top * use_s;
        let wu = whole_uses(
            first,
            use_s,
            life,
            eff_hit,
            r,
            false,
            crit_chance,
            crit_bonus * hit / eff_hit,
            crit_rolls,
        );
        if wu.is_nan() {
            return None;
        }
        best = wu;
        attack = wu;
    }
    if hit > 0.0 {
        let plain = whole_uses(
            first,
            use_s,
            life,
            hit,
            r,
            false,
            crit_chance,
            crit_bonus,
            crit_rolls,
        );
        if plain.is_nan() {
            return None;
        }
        if plain < best {
            best = plain;
            attack = plain;
        }
    }
    let final_best = if best > least { best } else { least };
    let mut final_attack = if attack > least { attack } else { least };
    if final_attack > final_best {
        final_attack = final_best;
    }
    Some((final_best, final_attack))
}
