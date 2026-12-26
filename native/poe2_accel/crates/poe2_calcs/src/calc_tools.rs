//! Mirror of PoB2 Preview `src/Modules/CalcTools.lua`.
//!
//! Pure `#![no_std]` math, rounding, modifier evaluation, conversion capping,
//! PoE2 non-inheriting damage stat lists, and gem stat requirement helpers.

use poe2_moddb::math_nostd::{
    f64_abs, f64_ceil, f64_clamp, f64_floor, f64_ln, f64_max, f64_min, f64_sqrt, f64_trunc,
    pob_round, pob_round2,
};
use poe2_moddb::{DamageType, ModType, QueryView, WellKnownStats, STAT_UNSET};

/// PoB2 `round(x)` — half away from zero.
#[inline(always)]
pub fn round(x: f64) -> f64 {
    pob_round(x)
}

/// PoB2 `round(x, 2)`.
#[inline(always)]
pub fn round2(x: f64) -> f64 {
    pob_round2(x)
}

/// PoB2 `round(x, decimals)` for `0 <= decimals <= 6`.
#[inline]
pub fn round_to(x: f64, decimals: u32) -> f64 {
    match decimals {
        0 => pob_round(x),
        1 => pob_round(x * 10.0) * 0.1,
        2 => pob_round2(x),
        3 => pob_round(x * 1_000.0) * 1e-3,
        4 => pob_round(x * 10_000.0) * 1e-4,
        _ => {
            let mut s = 1.0;
            for _ in 0..decimals.min(12) {
                s *= 10.0;
            }
            pob_round(x * s) / s
        }
    }
}

#[inline(always)]
pub fn trunc(x: f64) -> f64 {
    f64_trunc(x)
}

#[inline(always)]
pub fn floor(x: f64) -> f64 {
    f64_floor(x)
}

#[inline(always)]
pub fn ceil(x: f64) -> f64 {
    f64_ceil(x)
}

#[inline(always)]
pub fn clamp(x: f64, lo: f64, hi: f64) -> f64 {
    f64_clamp(x, lo, hi)
}

#[inline(always)]
pub fn min_f(a: f64, b: f64) -> f64 {
    f64_min(a, b)
}

#[inline(always)]
pub fn max_f(a: f64, b: f64) -> f64 {
    f64_max(a, b)
}

#[inline(always)]
pub fn abs_f(x: f64) -> f64 {
    f64_abs(x)
}

#[inline(always)]
pub fn sqrt_f(x: f64) -> f64 {
    f64_sqrt(x)
}

/// Pure `#![no_std]` `exp(x)` (range-reduced degree-9 Taylor, accurate to ~1e-14).
#[inline]
pub fn exp_f(x: f64) -> f64 {
    if !x.is_finite() {
        return if x > 0.0 { f64::INFINITY } else { 0.0 };
    }
    if x < -708.0 {
        return 0.0;
    }
    if x > 709.0 {
        return f64::INFINITY;
    }
    const LN2: f64 = 0.693_147_180_559_945_3;
    let k = f64_floor(x / LN2 + 0.5);
    let r = x - k * LN2;
    let mut p = 1.0 + r / 11.0;
    for d in (1..=10).rev() {
        p = 1.0 + r * p / (d as f64);
    }
    let ki = k as i64;
    if ki >= -1022 && ki <= 1023 {
        let pow2 = f64::from_bits(((ki + 1023) as u64) << 52);
        p * pow2
    } else {
        // Split exponent for subnormal safety
        let half = ki / 2;
        let rem = ki - half;
        let p1 = f64::from_bits(((half + 1023) as u64) << 52);
        let p2 = f64::from_bits(((rem + 1023) as u64) << 52);
        p * p1 * p2
    }
}

/// Pure `#![no_std]` `base^exp` for `base >= 0`.
#[inline]
pub fn pow_f(base: f64, exp: f64) -> f64 {
    if exp == 0.0 {
        return 1.0;
    }
    if base <= 0.0 {
        return 0.0;
    }
    if exp == 1.0 {
        return base;
    }
    if exp == 2.0 {
        return base * base;
    }
    exp_f(exp * f64_ln(base))
}

/// Combine `BASE`, `INC` (percent), and `MORE` (multiplier) values.
#[inline(always)]
pub fn inc_more(base: f64, inc_pct: f64, more_mult: f64) -> f64 {
    base * f64_max(0.0, 1.0 + inc_pct * 0.01) * more_mult
}

/// Mirror of `calcLib.mods(modStore, cfg, ...)` -> `(inc_mult, more_mult)`.
#[inline(always)]
pub fn calc_mods(view: &QueryView<'_>, stat_ids: &[u16]) -> (f64, f64) {
    let inc = 1.0 + view.sum_multi(ModType::Inc, stat_ids) * 0.01;
    let more = view.more_multi(stat_ids);
    (inc, more)
}

/// Mirror of `calcLib.mod(modStore, cfg, ...)` -> `max(0, inc_mult) * more_mult`.
#[inline(always)]
pub fn calc_mod(view: &QueryView<'_>, stat_ids: &[u16]) -> f64 {
    let (inc, more) = calc_mods(view, stat_ids);
    f64_max(0.0, inc) * more
}

/// Mirror of `calcLib.val(modStore, name, cfg)` -> `base * calc_mod`.
#[inline(always)]
pub fn calc_val(view: &QueryView<'_>, stat_id: u16) -> f64 {
    let base = view.sum(ModType::Base, stat_id);
    if base != 0.0 {
        base * calc_mod(view, &[stat_id])
    } else {
        0.0
    }
}

/// Mirror of `calcLib.val` across multiple stat IDs sharing a modifier set.
#[inline(always)]
pub fn calc_val_multi(view: &QueryView<'_>, stat_ids: &[u16]) -> f64 {
    let base = view.sum_multi(ModType::Base, stat_ids);
    if base != 0.0 {
        base * calc_mod(view, stat_ids)
    } else {
        0.0
    }
}

/// Helper matching PoB2 `modStore:Sum("BASE", ...)`, `Override`, `Flag`, `Max`, `Min`.
pub mod mod_store_helpers {
    use poe2_moddb::{ModType, QueryView, STAT_UNSET};

    #[inline(always)]
    pub fn sum_base(view: &QueryView<'_>, stat: u16) -> f64 {
        if stat == STAT_UNSET {
            0.0
        } else {
            view.sum(ModType::Base, stat)
        }
    }

    #[inline(always)]
    pub fn sum_inc(view: &QueryView<'_>, stat: u16) -> f64 {
        if stat == STAT_UNSET {
            0.0
        } else {
            view.sum(ModType::Inc, stat)
        }
    }

    #[inline(always)]
    pub fn more_stat(view: &QueryView<'_>, stat: u16) -> f64 {
        if stat == STAT_UNSET {
            1.0
        } else {
            view.more(stat)
        }
    }

    #[inline(always)]
    pub fn override_or(view: &QueryView<'_>, stat: u16, fallback: f64) -> f64 {
        if stat == STAT_UNSET {
            fallback
        } else {
            view.override_val(stat).unwrap_or(fallback)
        }
    }

    #[inline(always)]
    pub fn flag_or_false(view: &QueryView<'_>, stat: u16) -> bool {
        if stat == STAT_UNSET {
            false
        } else {
            view.flag(stat)
        }
    }

    #[inline(always)]
    pub fn max_or(view: &QueryView<'_>, stat: u16, fallback: f64) -> f64 {
        if stat == STAT_UNSET {
            fallback
        } else {
            view.max_val(stat).unwrap_or(fallback)
        }
    }

    #[inline(always)]
    pub fn min_or(view: &QueryView<'_>, stat: u16, fallback: f64) -> f64 {
        if stat == STAT_UNSET {
            fallback
        } else {
            view.min_val(stat).unwrap_or(fallback)
        }
    }
}

/// Cap a row of conversion percentages at 100%, scaling proportionally if over 100%.
/// Returns `(fractions[5], unconverted_remain_fraction)` matching `processDamageConversion`.
#[inline]
pub fn validate_convert(raw_pct: &[f64; 5], self_idx: usize) -> ([f64; 5], f64) {
    let mut frac = [0.0f64; 5];
    let mut total = 0.0;
    for dst in 0..5 {
        if dst == self_idx {
            continue;
        }
        let v = f64_max(0.0, raw_pct[dst]);
        frac[dst] = v * 0.01;
        total += v;
    }
    if total > 100.0 {
        let scale = 100.0 / total;
        for dst in 0..5 {
            frac[dst] *= scale;
        }
        total = 100.0;
    }
    let remain = f64_clamp(1.0 - total * 0.01, 0.0, 1.0);
    (frac, remain)
}

/// PoE2 non-inheriting `damageStatsForTypes` (matches `CalcOffence.lua:58-68` & `4917`).
///
/// In PoE2, converted damage does NOT inherit modifiers from its source damage type:
/// each destination damage type queries only `Damage`, `<Target>Damage`, and
/// `ElementalDamage` (if the target is Lightning/Cold/Fire).
#[inline(always)]
pub fn damage_stats_for_types(stats: &WellKnownStats, dt: DamageType) -> [u16; 3] {
    let ele = if dt.is_elemental() {
        stats.elemental_damage
    } else {
        STAT_UNSET
    };
    [stats.damage, stats.damage_type_stat(dt as usize), ele]
}

/// Exact PoB2 Preview `calcLib.getGemStatRequirement(level, multi, isSupport)` (`CalcTools.lua:154`).
#[inline]
pub fn get_gem_stat_requirement(level: f64, multi: f64, is_support: bool) -> f64 {
    if multi == 0.0 || is_support {
        return 0.0;
    }
    let req = pob_round((5.0 + (level - 3.0) * 1.7) * pow_f(multi * 0.01, 0.9)) + 4.0;
    if req < 8.0 {
        0.0
    } else {
        req
    }
}

/// Exact `calcSkillCooldown` math shared by `calc_triggers` and `calc_offence`
/// (`CalcOffence.lua:473-497`).
///
/// Returns `(final_cooldown, rounded_to_tick, unrounded_cooldown)`.
pub fn effective_cooldown_math(
    base_cooldown: f64,
    added_cooldown: f64,
    temporalis_cooldown: f64,
    cooldown_override: Option<f64>,
    icdr_mult: f64,
    stored_uses: u32,
    additional_uses: f64,
    server_tick_rate: f64,
) -> (f64, bool, f64) {
    let has_innate = base_cooldown > 0.0;
    let mut cooldown_base = base_cooldown + added_cooldown;
    if has_innate {
        cooldown_base += temporalis_cooldown;
    }
    let mut cooldown = match cooldown_override {
        Some(ov) => ov,
        None => {
            let denom = f64_max(0.0, icdr_mult);
            if denom > 0.0 {
                cooldown_base / denom
            } else if cooldown_base > 0.0 {
                f64::INFINITY
            } else {
                0.0
            }
        }
    };
    if has_innate && temporalis_cooldown != 0.0 {
        cooldown = f64_max(cooldown, 0.1);
    }
    if cooldown <= 0.0 || !cooldown.is_finite() {
        return (f64_max(0.0, cooldown), false, f64_max(0.0, cooldown));
    }
    // Skills storing >1 use do not quantize cooldown up to server ticks.
    if stored_uses > 1 || additional_uses > 0.0 {
        (cooldown, false, cooldown)
    } else {
        let unrounded = cooldown;
        let quantized = f64_ceil(cooldown * server_tick_rate) / server_tick_rate;
        (quantized, true, unrounded)
    }
}
