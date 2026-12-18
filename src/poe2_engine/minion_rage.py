"""Cold-start Rage for a persistent melee minion, independent of its owner."""
from math import floor

from .rage import RageAction, RageHit, RageResult, RageRules, simulate_rage


def minion_contact(gem, stats, *, seconds=10.0, active_window=0.0, gap=0.0) -> RageResult | None:
    """One surviving actor on one target. No pooling hits or multiplying by army size.

    Charge one summon interval before contact and require complete attacks.
    This is a fixed-cadence diagnostic. Cap speed can differ, so use only
    the sub-cap ramp for a representative search / export snapshot.
    """
    if not getattr(stats, "minion_rage_on_hit", 0) or not {"minion", "persistent"}.issubset(gem.tags):
        return None
    if (stats.minion_rage_cost or stats.minion_summon_duration or stats.spirit_unreserved < 0
            or stats.minion_hit_dps <= 0 or stats.minion_speed <= 0 or stats.minion_hit_chance <= 0
            or stats.minion_maximum_rage <= 0 or stats.minion_rage_loss_delay <= 0):
        return None
    if "duration" in gem.tags and not (stats.active_minion_limit > 0 and stats.skill_cooldown > 0):
        return None
    period = 1 / stats.minion_speed
    attacks = floor((seconds - stats.skill_cooldown) / period + 1e-8)
    if attacks < 1:
        return None
    rules = RageRules(maximum=stats.minion_maximum_rage, delay=stats.minion_rage_loss_delay,
                      loss=stats.minion_rage_loss)
    hit = RageHit(period, stats.minion_rage_on_hit, min(1, stats.minion_hit_chance / 100))
    return simulate_rage(rules, [RageAction(period, hits=(hit,))], seconds=attacks * period,
                         active_window=active_window, gap=gap)


def minion_ramp_stacks(gem, stats) -> int:
    """Mean pre-use stacks below cap during the opening ten seconds.

    Discard capped attacks entirely: a full-Rage use may lose a speed
    bonus. Never apply the uncapped attack rate to a full-Rage snapshot.
    """
    trace = minion_contact(gem, stats)
    if trace is None:
        return 0
    ramp = [(n, p) for n, p in trace.actions[0].probabilities if n < stats.minion_maximum_rage]
    mass = sum(p for _, p in ramp)
    return floor(sum(n * p for n, p in ramp) / mass + 1e-8) if mass else 0
