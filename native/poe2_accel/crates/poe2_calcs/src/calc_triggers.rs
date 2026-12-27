//! Mirror of PoB2 Preview `src/Modules/CalcTriggers.lua`.
//!
//! Verified exact constants from `build/preview101/preview/src/Modules/Data.lua:252-253`:
//! - `SERVER_TICK_TIME = 0.033`
//! - `SERVER_TICK_RATE = 1.0 / 0.033` (~30.3030 Hz)
//!
//! Implements:
//! - Cooldown recovery + server-tick quantization (`calcSkillCooldown`)
//! - Cooldown alignment impact (`calcCooldownAlignmentImpact`)
//! - Meta gem energy cost (`calcSocketedSkillEnergy`)
//! - Energy-based meta trigger rate (`Cast on Crit`, `Cast on Elemental Ailment`,
//!   `Cast on Freeze/Shock/Ignite`, `Cast on Block`, Invocations) including
//!   `roundEnergy`, `keepExcessEnergy`, refund/consume-half expectation, cooldown cap,
//!   and optional mana sustainability cap!

use poe2_moddb::math_nostd::{f64_ceil, f64_clamp, f64_floor, f64_max, f64_min};
use poe2_moddb::{ModType, QueryView, STAT_UNSET};

use crate::calc_tools::{calc_mod, effective_cooldown_math};

/// Exact PoB2 Preview `data.misc.ServerTickTime` (`Data.lua:252`).
pub const SERVER_TICK_TIME: f64 = 0.033;
/// Exact PoB2 Preview `data.misc.ServerTickRate` (`Data.lua:253`).
pub const SERVER_TICK_RATE: f64 = 1.0 / SERVER_TICK_TIME;

#[derive(Copy, Clone, Debug, PartialEq)]
pub struct CooldownResult {
    pub cooldown: f64,
    pub unrounded_cooldown: f64,
    pub rounded_to_tick: bool,
    pub rate_cap: f64,
    pub no_consume_chance: f64,
}

impl Default for CooldownResult {
    fn default() -> Self {
        Self {
            cooldown: 0.0,
            unrounded_cooldown: 0.0,
            rounded_to_tick: false,
            rate_cap: f64::INFINITY,
            no_consume_chance: 0.0,
        }
    }
}

/// Stat IDs used by `calc_skill_cooldown`.
#[derive(Copy, Clone, Debug)]
pub struct CooldownStatIds {
    pub cooldown_recovery: u16,
    pub cooldown_temporalis: u16,
    pub cooldown_no_consume: u16,
    pub additional_uses: u16,
}

impl Default for CooldownStatIds {
    fn default() -> Self {
        Self {
            cooldown_recovery: STAT_UNSET,
            cooldown_temporalis: STAT_UNSET,
            cooldown_no_consume: STAT_UNSET,
            additional_uses: STAT_UNSET,
        }
    }
}

/// Mirror of `calcSkillCooldown` (`CalcOffence.lua:473-497`).
pub fn calc_skill_cooldown(
    view: &QueryView<'_>,
    ids: CooldownStatIds,
    base_cooldown: f64,
    stored_uses: u32,
) -> CooldownResult {
    let cd_override = if ids.cooldown_recovery != STAT_UNSET {
        view.override_val(ids.cooldown_recovery)
    } else {
        None
    };
    let added = if ids.cooldown_recovery != STAT_UNSET {
        view.sum(ModType::Base, ids.cooldown_recovery)
    } else {
        0.0
    };
    let temporalis = if ids.cooldown_temporalis != STAT_UNSET {
        view.sum(ModType::Base, ids.cooldown_temporalis)
    } else {
        0.0
    };
    let no_consume = if ids.cooldown_no_consume != STAT_UNSET {
        f64_clamp(view.sum(ModType::Base, ids.cooldown_no_consume), 0.0, 1.0)
    } else {
        0.0
    };
    let additional_uses = if ids.additional_uses != STAT_UNSET {
        view.sum(ModType::Base, ids.additional_uses)
    } else {
        0.0
    };
    let icdr_mult = if ids.cooldown_recovery != STAT_UNSET {
        calc_mod(view, &[ids.cooldown_recovery])
    } else {
        1.0
    };

    let (cooldown, rounded, unrounded) = effective_cooldown_math(
        base_cooldown,
        added,
        temporalis,
        cd_override,
        icdr_mult,
        stored_uses,
        additional_uses,
        SERVER_TICK_RATE,
    );
    let rate_cap = if cooldown > 0.0 {
        1.0 / (cooldown * f64_max(1e-6, 1.0 - no_consume))
    } else {
        f64::INFINITY
    };

    CooldownResult {
        cooldown,
        unrounded_cooldown: unrounded,
        rounded_to_tick: rounded,
        rate_cap,
        no_consume_chance: no_consume,
    }
}

/// Mirror of `calcCooldownAlignmentImpact` (`CalcTriggers.lua:657-661`).
#[inline]
pub fn calc_cooldown_alignment_impact(
    source_rate: f64,
    cooldown: f64,
    chance_pct: f64,
    no_consume_chance: f64,
) -> f64 {
    if source_rate <= 0.0 || chance_pct <= 0.0 {
        return 0.0;
    }
    if cooldown <= 0.0 {
        return source_rate * (chance_pct * 0.01);
    }
    let interval = 1.0 / source_rate;
    let events_per_cooldown = f64_max(f64_ceil(cooldown / interval - 1e-9), 1.0);
    let wait = (events_per_cooldown - 1.0) * interval * (1.0 - no_consume_chance)
        + interval / chance_pct * 100.0;
    if wait > 0.0 {
        1.0 / wait
    } else {
        0.0
    }
}

/// Mirror of `calcSocketedSkillEnergy` (`CalcTriggers.lua:56-61`):
/// modifiers to `TotalCastTime` count DOUBLE toward the Energy cost!
#[inline]
pub fn calc_socketed_skill_energy(
    base_cast_time: f64,
    added_cast_time: f64,
    energy_per_cast_time_ms: f64,
) -> f64 {
    if energy_per_cast_time_ms <= 0.0 {
        return 0.0;
    }
    let eps = 1000.0 / energy_per_cast_time_ms;
    base_cast_time * eps + added_cast_time * eps * 2.0
}

/// Mirror of `roundEnergy` (`CalcTriggers.lua:302-304`): rounds down to 0.01.
#[inline(always)]
pub fn round_energy(energy: f64, mult: f64) -> f64 {
    f64_floor(energy * mult * 100.0 + 1e-9) * 0.01
}

/// Kind of PoE2 Energy meta gem trigger.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum MetaTriggerKind {
    CastOnCrit,
    CastOnElementalAilment,
    CastOnFreeze,
    CastOnShock,
    CastOnIgnite,
    CastOnBlock,
    Invocation,
}

#[derive(Copy, Clone, Debug)]
pub struct MetaTriggerInput {
    pub kind: MetaTriggerKind,
    /// Energy cost required per trigger (e.g. `calc_socketed_skill_energy`).
    pub max_energy: f64,
    /// Stored energy capacity for Invocations (0 if non-invocation).
    pub invocation_capacity: f64,
    /// Invocation cooldown if `kind == MetaTriggerKind::Invocation`.
    pub invocation_cooldown: f64,
    /// Base energy generated per qualifying event.
    pub base_energy_per_event: f64,
    /// Qualifying events per second (e.g., `hit_speed * crit_chance/100` for CoC).
    pub event_rate: f64,
    /// Meta gem `EnergyGenerated` modifier (1.0 = unmodified).
    pub energy_mult: f64,
    /// Source skill `EnergyGeneratedFromSkill` multiplier (1.0 = unmodified).
    pub source_energy_mult: f64,
    /// True for Invocations (or explicit config overrides) where excess energy carries over.
    /// PoB2 Preview `CalcTriggers.lua:468` disables excess carryover for `Cast on Elemental Ailment` & `Cast on Critical`.
    pub keep_excess_energy: bool,
    /// Chance (0..100) to refund half Energy cost on trigger.
    pub refund_chance_pct: f64,
    /// Chance (0..100) to consume half Energy cost on trigger.
    pub consume_half_chance_pct: f64,
    /// Triggered skill's cooldown (already server-tick adjusted if applicable).
    pub skill_cooldown: f64,
    /// Optional sustained mana recovery per second (<=0 disables mana cap).
    pub mana_regen_per_sec: f64,
    /// Triggered skill mana cost (<=0 disables mana cap).
    pub skill_mana_cost: f64,
}

#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct MetaTriggerOutput {
    pub energy_per_event: f64,
    pub energy_per_second: f64,
    pub raw_trigger_rate: f64,
    pub cooldown_rate_cap: f64,
    pub mana_rate_cap: f64,
    pub effective_trigger_rate: f64,
    pub mana_limited: bool,
}

/// Exact mirror of `metaGemTriggerHandler` (`CalcTriggers.lua:430-555`),
/// augmented with an explicit mana-sustainability cap report.
pub fn calc_meta_gem_trigger(inp: &MetaTriggerInput) -> MetaTriggerOutput {
    if inp.max_energy <= 0.0 || inp.event_rate <= 0.0 || inp.base_energy_per_event <= 0.0 {
        return MetaTriggerOutput::default();
    }
    let is_invocation = inp.kind == MetaTriggerKind::Invocation;
    if is_invocation && inp.invocation_capacity > 0.0 && inp.max_energy > inp.invocation_capacity {
        return MetaTriggerOutput::default();
    }

    // Match PoB2 Preview `CalcTriggers.lua:468, 529, 533`: only Invocations (or explicit keep_excess_energy) carry over excess Energy;
    // `Cast on Elemental Ailment` and `Cast on Critical` discard excess Energy via `ceil(events_to_max - 1e-9)`.
    let keep_excess = inp.keep_excess_energy || is_invocation;

    let energy_per_event = round_energy(inp.base_energy_per_event, inp.source_energy_mult * inp.energy_mult);
    let energy_per_second = energy_per_event * inp.event_rate;
    if energy_per_second <= 0.0 {
        return MetaTriggerOutput {
            energy_per_event,
            energy_per_second: 0.0,
            ..MetaTriggerOutput::default()
        };
    }

    // Single-socketed-skill exact refund / consume-half expectation (CalcTriggers.lua:488-508)
    let rc = f64_clamp(inp.refund_chance_pct, 0.0, 100.0) * 0.01;
    let chc = f64_clamp(inp.consume_half_chance_pct, 0.0, 100.0) * 0.01;
    let outcomes = [
        (0.0, (1.0 - chc) * (1.0 - rc)),
        (inp.max_energy * 0.5, chc * (1.0 - rc) + (1.0 - chc) * rc),
        (inp.max_energy * 0.75, chc * rc),
    ];
    let mut events = 0.0;
    let mut avg_cost = 0.0;
    for (refund, chance) in outcomes {
        if chance <= 0.0 {
            continue;
        }
        let cost = inp.max_energy - refund;
        let events_to_max = cost / energy_per_event;
        events += chance
            * if keep_excess {
                events_to_max
            } else {
                f64_ceil(events_to_max - 1e-9)
            };
        avg_cost += chance * cost;
    }

    let raw_rate = if events > 0.0 {
        inp.event_rate / events
    } else {
        0.0
    };

    let mut cd_cap = if inp.skill_cooldown > 0.0 {
        1.0 / inp.skill_cooldown
    } else {
        f64::INFINITY
    };
    if is_invocation && inp.invocation_cooldown > 0.0 && avg_cost > 0.0 && inp.invocation_capacity > 0.0 {
        let triggers_per_use = f64_floor(inp.invocation_capacity / avg_cost + 1e-9);
        let inv_cap = triggers_per_use / inp.invocation_cooldown;
        if inv_cap < cd_cap {
            cd_cap = inv_cap;
        }
    }

    let mana_cap = if inp.mana_regen_per_sec > 0.0 && inp.skill_mana_cost > 0.0 {
        inp.mana_regen_per_sec / inp.skill_mana_cost
    } else {
        f64::INFINITY
    };

    let bounded_cd = f64_min(raw_rate, cd_cap);
    let effective = f64_min(bounded_cd, mana_cap);
    MetaTriggerOutput {
        energy_per_event,
        energy_per_second,
        raw_trigger_rate: raw_rate,
        cooldown_rate_cap: cd_cap,
        mana_rate_cap: mana_cap,
        effective_trigger_rate: effective,
        mana_limited: mana_cap < bounded_cd,
    }
}

/// Non-meta trigger rate input (cooldown-aligned trigger skills).
#[derive(Copy, Clone, Debug)]
pub struct TriggerInput {
    pub source_rate: f64,
    pub trigger_chance_pct: f64,
    pub cooldown: CooldownResult,
    pub ignores_tick_rate: bool,
    pub rate_mult: f64,
}

#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct TriggerOutput {
    pub cooldown: CooldownResult,
    pub trigger_rate: f64,
}

/// Compute non-meta trigger rate matching `CalcTriggers.lua:defaultTriggerHandler`.
pub fn calc_trigger_rate(inp: &TriggerInput) -> TriggerOutput {
    if inp.source_rate <= 0.0 || inp.trigger_chance_pct <= 0.0 {
        return TriggerOutput {
            cooldown: inp.cooldown,
            trigger_rate: 0.0,
        };
    }
    let raw = if inp.ignores_tick_rate {
        f64_min(
            inp.cooldown.rate_cap,
            inp.source_rate * (inp.trigger_chance_pct * 0.01),
        )
    } else {
        calc_cooldown_alignment_impact(
            inp.source_rate,
            inp.cooldown.cooldown,
            inp.trigger_chance_pct,
            inp.cooldown.no_consume_chance,
        )
    };
    TriggerOutput {
        cooldown: inp.cooldown,
        trigger_rate: raw * f64_max(0.0, inp.rate_mult),
    }
}
