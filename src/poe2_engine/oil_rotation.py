"""Pay for the Oil Grenades that make the Ignite of the main skill larger. Bosses only."""
from __future__ import annotations

from dataclasses import dataclass, replace
from math import floor

from .data_extractor import GameData, GemInfo
from .pob_runtime import BuildStats, GroupWitness

RULE, PART = "oil_ground_ignite", "boss_ignite"


@dataclass(frozen=True)
class OilPlan:
    grenade: GroupWitness
    burn: float  # extra burn per second, averaged over the period
    period: float  # seconds from one grenade to the next
    work: float  # share of the period that is left for the main skill


def oil_partner(gd: GameData, main: GemInfo) -> GemInfo | None:
    """The grenade that a crossbow skill with Fire damage can light, if the rule that pays for it is open."""
    from .official_credit import allowed

    oil = gd.active_gems_by_name.get("Oil Grenade")
    tags = set(main.tags)
    if (not oil or main.name == oil.name or not {"fire", "attack"} <= tags or not tags & {"ammunition", "grenade"}
            or "totem" in tags or not set(main.weapon_types) & set(oil.weapon_types)):
        return None
    return oil if allowed(RULE, PART, actor=oil.name, action=main.name, source="search") else None


def oil_ground_plan(gem: GemInfo, stats: BuildStats, witnesses: list[GroupWitness] | None,
                    overlap: float = 1.0, one_button: bool = False) -> OilPlan | None:
    """Throw a grenade, light its Oil Ground with the next Ignite and throw again when that Ignite ends.

    The client adds the damage to the damage of the Hit, so the magnitude and speed of the Ignite apply to it. Every
    fragment that sizes the Ignite brings it once more, as `overlap_single_ignite` counts them. The oil burns up when
    it is lit and Ignites do not add up, so one grenade makes one Ignite larger. `validation.rate` of the rule is the
    share of this formula that the weakest film shows over a whole boss phase. No credit for the Exposure or the extra
    Flammability of the oil, for a critical hit, or for oil against packs.
    """
    from .official_credit import allowed, cautious_rate
    from .rotation_optimizer import CROSSBOW_AMMO_SWITCH_SECONDS, WEAPON_OR_SKILL_SWAP_SECONDS, ignite_growth

    main = next((w for w in witnesses or () if w.index == 1), None)
    if one_button or not main or min(
            stats.speed, stats.ignite_dps, stats.ignite_per_damage, stats.ignite_duration, stats.ignite_chance) <= 0:
        return None
    grenades = [w for w in witnesses if w.index != 1 and w.oil_ignite_damage > 0 and max(w.speed, w.action_rate) > 0
                and not (w.is_meta or w.is_minion or w.is_reservation or w.trigger_rate)
                and not w.label.lower().startswith(("clear", "set-2 clear", "travel ("))]
    if not grenades:
        return None
    grenade = max(grenades, key=lambda w: w.oil_ignite_damage)
    action = 1.0 / max(0.35, grenade.speed, grenade.action_rate)
    if stats.skill_flags.get("crossbow") or stats.reload_time > 0:
        action += 2 * CROSSBOW_AMMO_SWITCH_SECONDS
    if grenade.weapon_set and main.weapon_set and grenade.weapon_set != main.weapon_set:
        action += 2 * WEAPON_OR_SKILL_SWAP_SECONDS
    period = max(grenade.cooldown, stats.ignite_duration, action + 1.0 / stats.speed)
    if grenade.oil_seconds and grenade.oil_seconds < 1.0 / stats.speed:
        return None  # the oil dries up before the next use lands
    if not allowed(RULE, PART, actor=grenade.gem_name, action=gem.name, source="oil_rotation"):
        return None
    rolls = max(1, floor((period - action) * stats.speed + 1e-9)) * max(1.0, overlap)
    lit = 1.0 - (1.0 - min(1.0, stats.ignite_chance / 100.0)) ** rolls
    burn = (grenade.oil_ignite_damage * ignite_growth(stats, overlap) * stats.ignite_per_damage
            * lit * min(1.0, stats.ignite_duration / period) * cautious_rate(RULE))
    return OilPlan(grenade, burn, period, 1.0 - action / period)


def oil_boss_stats(stats: BuildStats, cycle) -> BuildStats:
    """Stats for a boss fight, which multiplies an Ignite by `ignite_growth` and all of it by the main skill's duty."""
    from .rotation_optimizer import ignite_growth

    extra = cycle.oil_burn_dps / max(0.02, cycle.duty_cycle_mult) / ignite_growth(stats, cycle.shotgun_overlap)
    return replace(stats, **{name: getattr(stats, name) + extra for name in (
        "effective_dps", "ignite_dps", "total_dot_dps", "ailment_dps", "first_ailment_dps")})
