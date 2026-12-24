"""Ancestral Warrior Totems as the main skill, rule `conditional_totem_placement_budget`.

Placing one costs three Endurance Charges. The keystone Ancestral Bond waives them and reserves Spirit for every
standing totem. Only that payment is proven. Preview lists the damage of all totems for the whole fight, without the
pause that a totem makes after every slam, and the Mana of one. The engine pays the share of their full damage that
filmed totems dealt to bosses, counts the pause and charges the Mana of every slam of every totem, also of the misses. A closed part funds no totem at all, see
`rotation_optimizer.charge_totem_capacity`. Spell Totem has its own part, because nobody has filmed it.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .official_credit import allowed, cautious_rate

if TYPE_CHECKING:
    from .data_extractor import GemInfo
    from .pob_runtime import BuildStats

RULE = "conditional_totem_placement_budget"
PARTS = {"Ancestral Warrior Totem": "reserved_spirit", "Spell Totem": "spell_totem"}
SKILL, KEYSTONE = "Ancestral Warrior Totem", "Ancestral Bond"
MOST = 10  # non_modifiable_totem_limit of the client
PAUSE = 0.5  # of the attack time, after every slam. ancestral_warrior_totem_total_use_time_%_as_idle_after_animation

DAMAGE = ("effective_dps", "total_dps", "combined_dps", "full_dps", "physical_dps", "fire_dps", "cold_dps",
          "lightning_dps", "chaos_dps", "total_dot_dps", "ignite_dps", "poison_dps", "bleed_dps", "impale_dps",
          "ailment_dps", "life_leech_rate", "mana_leech_rate", "es_leech_rate", "life_on_hit_rate", "mana_on_hit_rate")
COSTS = ("mana_cost", "life_cost", "es_cost", "life_percent_cost")


def paid(gem: GemInfo | None) -> bool:
    """Reserved Spirit pays for this totem. The search then has to take the keystone, no other supply is proven."""
    return gem is not None and gem.name in PARTS and allowed(RULE, PARTS[gem.name], actor=gem.name)


def price(stats: BuildStats, placed: dict[str, Any]) -> BuildStats:
    """Damage for the slams of the totems while they stand, and the cost of every slam."""
    if placed["name"] != SKILL or not allowed(RULE, PARTS[SKILL], actor=SKILL):
        return stats
    count, duration, placement = int(placed["count"]), float(placed["duration"]), float(placed["placement"])
    # Every totem is placed again once in its duration. Without the time for that, fewer of them stand.
    busy = count * placement / duration if duration > 0 else float("inf")
    standing = min(1.0, 1 / busy) if busy > 0 else 0.0
    share = min(cautious_rate(RULE), standing)
    slower = 1 / (1 + PAUSE)
    return replace(
        stats, **{k: getattr(stats, k) * share * slower for k in DAMAGE}, speed=stats.speed * slower,
        **{k: getattr(stats, k) * count * standing for k in COSTS},  # `speed` counts the slams of one standing totem
        running_leech={k: (leech * share * slower, seconds) for k, (leech, seconds) in stats.running_leech.items()},
        placement_share=min(1.0, busy))
