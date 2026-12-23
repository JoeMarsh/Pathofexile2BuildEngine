"""A Curse with Doedre's Undoing as the main skill, rule `doedre_toads`.

The support turns the Curse into a cursed area that spawns Witchtoads. They leap at enemies and explode (Dark
Consequences). That explosion is the damage of the build, the casts of the Curse are its price. Path of Building lists
four explosions a second for each area, for free. The engine pays the lower rate counted on film, charges every cast,
and pays nothing where the footage does not reach: a Curse that still has its activation delay.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .economy import is_lineage_allowed_for_tier
from .official_credit import allowed, cautious_rate

if TYPE_CHECKING:
    from .config import BudgetTier
    from .data_extractor import GameData, GemInfo
    from .pob_runtime import BuildStats

RULE = "doedre_toads"
SUPPORT = "Doedre's Undoing"
BURST = "Dark Consequences"
BOOTS = "Windscream"  # "Curses have no Activation Delay". The fights behind the rate wear them.
SEEDS = ("Despair", "Elemental Weakness")  # offered to the search, which skips them while the rule is closed
# Film: nothing bursts earlier than this after the first cast. The client agrees: the cast, 0.83 s to emerge, 0.27 to leap.
FIRST_BURST = 1.5
# Supports can raise the limit of areas, but no film shows a third one. A faster Curse could replace an area before its
# first toad appears.
MOST_AREAS, MOST_CASTS = 2.0, 4.0


def carries(gem: GemInfo | None) -> bool:
    """A Curse that may be the main skill because the toads of this support deal its damage."""
    return (gem is not None and not gem.is_support and gem.gem_type == "Spell" and gem.tier > 0 and "curse" in gem.tags
            and not {"mark", "meta", "trigger"} & set(gem.tags) and allowed(RULE, "bursts_on_a_boss", actor=gem.name))


def in_budget(tier: BudgetTier) -> bool:
    """The support is a lineage gem and the boots are a unique, so self-found and early budgets have neither."""
    return tier.allow_uniques and not tier.is_ssf and is_lineage_allowed_for_tier(tier.name, tier.character_level)


def with_support(gd: GameData, gem: GemInfo, supports: list[GemInfo], slots: int) -> list[GemInfo]:
    """The links of a main skill. A Curse always holds the support that gives it damage, and it comes first."""
    if not carries(gem):
        return supports
    return [gd.support_gems_by_name[SUPPORT], *(s for s in supports if s.name != SUPPORT)][:max(1, slots)]


def price(stats: BuildStats, toads: dict[str, Any]) -> BuildStats:
    """One use is one explosion. It carries its share of the casts that keep the areas up."""
    areas, casts, listed = min(MOST_AREAS, float(toads["areas"])), float(toads["castRate"]), stats.speed
    paid = (listed > 0 and areas > 0 and 0 < casts <= MOST_CASTS and float(toads["delay"]) <= 0
            and allowed(RULE, "bursts_on_a_boss", actor=str(toads["curse"])))
    # A new area spawns four toads at most until one of them bursts, so slow casts may not keep up with the filmed rate.
    rate = min(areas * cautious_rate(RULE), 4.0 * casts) if paid else 0.0
    share, dps = rate / listed if listed > 0 else 0.0, float(toads["dps"])
    per_hit = casts / rate if rate > 0 else 1.0
    slower = {k: getattr(stats, k) * share for k in (
        "physical_dps", "fire_dps", "cold_dps", "lightning_dps", "chaos_dps", "life_leech_rate", "mana_leech_rate",
        "es_leech_rate", "life_on_hit_rate", "mana_on_hit_rate")}
    return replace(
        stats, **slower, effective_dps=dps * share, total_dps=dps * share, combined_dps=dps * share,
        full_dps=dps * share, total_dot_dps=0.0, ignite_dps=0.0, poison_dps=0.0, bleed_dps=0.0, impale_dps=0.0,
        ailment_dps=0.0, first_ailment_dps=0.0, average_damage=stats.average_damage if paid else 0.0,
        speed=rate or casts, skill_trigger_rate=0.0, trigger_source="", skill_duration=float(toads["duration"]),
        mana_cost=float(toads["manaCost"]) * per_hit, life_cost=float(toads["lifeCost"]) * per_hit,
        es_cost=float(toads["esCost"]) * per_hit, es_lost_pct_on_use=stats.es_lost_pct_on_use * per_hit,
        life_percent_cost=(float(toads["lifePercentCost"]) + stats.es_lost_pct_on_use) * per_hit,
        es_sacrifice_pct_on_cast=stats.es_sacrifice_pct_on_cast * per_hit,
        running_leech={k: (leech * share, seconds) for k, (leech, seconds) in stats.running_leech.items()},
        skill_flags={**stats.skill_flags, "toads": True})
