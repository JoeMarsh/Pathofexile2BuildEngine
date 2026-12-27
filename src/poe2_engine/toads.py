"""A Curse with Doedre's Undoing as the main skill, rule `doedre_toads`.

The support turns the Curse into a cursed area that spawns Witchtoads. They leap at enemies and explode (Dark
Consequences). That explosion is the damage of the build, the casts of the Curse are its price. Path of Building lists
four explosions a second for each area, for free. The engine pays the lower rate counted on film, charges every cast,
and pays nothing where the footage does not reach: a Curse that still has its activation delay.

Imminent Doom adds Doom Blast, rule `doom_blast_on_recast`. It goes off when the Curse is removed from an enemy. With
Spell Cascade one cast makes three areas where two may stand, so an area goes at every cast and takes its Curse along.
The casts are the ones the toads already pay for.
"""

from __future__ import annotations

from collections.abc import Sequence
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
DOOM_RULE, DOOM_PART = "doom_blast_on_recast", "blasts_on_a_boss"
DOOM_LINKS = ("Imminent Doom", "Spell Cascade")  # neither does anything for the toads without the other
DOOM_CASTS = 2.7  # a second, the fastest filmed. More casts earn no more blasts.
CURSE_NAMES: frozenset[str] = frozenset({
    "despair",
    "elemental weakness",
    "enfeeble",
    "temporal chains",
    "vulnerability",
    "flammability",
    "hypothermia",
    "conductivity",
})


def carries(gem: GemInfo | None) -> bool:
    """A Curse that may be the main skill because the toads of this support deal its damage."""
    return (gem is not None and not gem.is_support and gem.gem_type == "Spell" and gem.tier > 0 and "curse" in gem.tags
            and not {"mark", "meta", "trigger"} & set(gem.tags) and allowed(RULE, "bursts_on_a_boss", actor=gem.name))


def in_budget(tier: BudgetTier) -> bool:
    """The support is a lineage gem and the boots are a unique, so self-found and early budgets have neither."""
    return tier.allow_uniques and not tier.is_ssf and is_lineage_allowed_for_tier(tier.name, tier.character_level)


def doom_links_legal(gd: GameData, gem: GemInfo | None) -> bool:
    """True when `doom_blast_on_recast` is open and both `Imminent Doom` and `Spell Cascade` legally support `gem`."""
    if gem is None or not doom_open(gem):
        return False
    for name in DOOM_LINKS:
        sup = gd.support_gems_by_name.get(name)
        if sup is None or not gd.can_support_gem(gem, sup):
            return False
    return True


def with_support(gd: GameData, gem: GemInfo, supports: list[GemInfo], slots: int) -> list[GemInfo]:
    """The links of a main skill. A Curse always holds the support that gives it damage, and it comes first.

    When `doom_blast_on_recast` is open and slots allow, `Imminent Doom` + `Spell Cascade` are paired atomically
    (and `Overabundance`, which raises `areaLimit` above `MOST_AREAS` and disables Doom Blast, is excluded).
    When slots or rules do not allow the pair, a lone `Imminent Doom` is never left orphaned.
    """
    if not carries(gem):
        return supports
    pair_doom = slots > len(DOOM_LINKS) and doom_links_legal(gd, gem)
    needed = [SUPPORT, *(DOOM_LINKS if pair_doom else ())]
    needed_set = set(needed)
    rest = []
    for s in supports:
        if s.name in needed_set:
            continue
        if not pair_doom and s.name == DOOM_LINKS[0]:
            continue
        if pair_doom and "overabundance" in s.name.lower():
            continue
        rest.append(s)
    return [*(gd.support_gems_by_name[n] for n in needed), *rest][:max(1, slots)]


def doom_open(gem: GemInfo) -> bool:
    return carries(gem) and allowed(DOOM_RULE, DOOM_PART, actor=gem.name)


def forbids_other_curses(gem: GemInfo | None, supports: Sequence[Any] | None = None) -> bool:
    """True when a second curse utility would disable verified `doom_blast_on_recast` (`otherCurses > 0`)."""
    if gem is None or not doom_open(gem):
        return False
    if supports is None:
        return True
    names = {getattr(s, "name", str(s)) for s in supports}
    return SUPPORT in names and (set(DOOM_LINKS) <= names or DOOM_LINKS[0] in names)


def strip_conflicting_curses(
    utility_groups: list[dict[str, Any]] | None,
    main_gem: GemInfo | None,
    supports: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """Remove secondary curse utility groups that would set `otherCurses > 0` and zero out `doom_blasts()`."""
    if not utility_groups or not forbids_other_curses(main_gem, supports):
        return list(utility_groups or [])
    cleaned: list[dict[str, Any]] = []
    for grp in utility_groups:
        gems = list(grp.get("gems") or ())
        if not gems:
            continue
        g0_low = str(gems[0].get("name", "")).strip().lower()
        if g0_low in CURSE_NAMES:
            continue
        if g0_low in ("blasphemy", "hand of chayula"):
            kept = [gems[0]]
            for ge in gems[1:]:
                if str(ge.get("name", "")).strip().lower() not in CURSE_NAMES:
                    kept.append(ge)
            has_payload = any(
                str(ge.get("name", "")).strip().lower().endswith(" mark")
                for ge in kept[1:]
            )
            if has_payload:
                new_grp = dict(grp)
                new_grp["gems"] = kept
                cleaned.append(new_grp)
            continue
        cleaned.append(grp)
    return cleaned


def doom_blasts(toads: dict[str, Any]) -> float:
    """Doom Blasts a second on a lone boss. The bridge reports no hit without Spell Cascade. With a raised limit the old
    areas stay and keep the Curse on the boss, and nobody filmed a second Curse. Neither earns anything."""
    casts = float(toads["castRate"])
    filmed = (float(toads.get("doomHit") or 0) > 0 and 0 < float(toads.get("areaLimit") or 0) <= MOST_AREAS
              and not toads.get("otherCurses"))
    if not filmed or not allowed(DOOM_RULE, DOOM_PART, actor=str(toads["curse"])):
        return 0.0
    return min(casts, DOOM_CASTS) * cautious_rate(DOOM_RULE)


def price(stats: BuildStats, toads: dict[str, Any]) -> BuildStats:
    """One use is one explosion. It carries its share of the casts that keep the areas up."""
    areas, casts, listed = min(MOST_AREAS, float(toads["areas"])), float(toads["castRate"]), stats.speed
    paid = (listed > 0 and areas > 0 and 0 < casts <= MOST_CASTS and float(toads["delay"]) <= 0
            and allowed(RULE, "bursts_on_a_boss", actor=str(toads["curse"])))
    # A new area spawns four toads at most until one of them bursts, so slow casts may not keep up with the filmed rate.
    rate = min(areas * cautious_rate(RULE), 4.0 * casts) if paid else 0.0
    share, dps = rate / listed if listed > 0 else 0.0, float(toads["dps"])
    per_hit = casts / rate if rate > 0 else 1.0
    doom = doom_blasts(toads) * float(toads.get("doomHit") or 0) if paid else 0.0
    more = 1 + doom / (dps * share) if doom > 0 and dps * share > 0 else 1.0  # both are Chaos hits at the Curse's level
    slower = {k: getattr(stats, k) * share for k in (
        "life_leech_rate", "mana_leech_rate", "es_leech_rate", "life_on_hit_rate", "mana_on_hit_rate")}
    slower |= {k: getattr(stats, k) * share * more for k in (
        "physical_dps", "fire_dps", "cold_dps", "lightning_dps", "chaos_dps")}
    dealt = dps * share * more
    return replace(
        stats, **slower, effective_dps=dealt, total_dps=dealt, combined_dps=dealt, full_dps=dealt,
        pack_share=1 / more,  # Doom Blast was filmed on lone bosses only
        total_dot_dps=0.0, ignite_dps=0.0, poison_dps=0.0, bleed_dps=0.0, impale_dps=0.0,
        ailment_dps=0.0, first_ailment_dps=0.0, average_damage=stats.average_damage * more if paid else 0.0,
        speed=rate or casts, skill_trigger_rate=0.0, trigger_source="", skill_duration=float(toads["duration"]),
        mana_cost=float(toads["manaCost"]) * per_hit, life_cost=float(toads["lifeCost"]) * per_hit,
        es_cost=float(toads["esCost"]) * per_hit, es_lost_pct_on_use=stats.es_lost_pct_on_use * per_hit,
        life_lost_pct_on_use=stats.life_lost_pct_on_use * per_hit,
        life_percent_cost=float(toads["lifePercentCost"]) * per_hit,
        es_sacrifice_pct_on_cast=stats.es_sacrifice_pct_on_cast * per_hit,
        running_leech={k: (leech * share, seconds) for k, (leech, seconds) in stats.running_leech.items()},
        skill_flags={**stats.skill_flags, "toads": True})
