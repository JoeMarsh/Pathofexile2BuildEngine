"""Melee setup candidates derived from the active gems in the loaded PoB data."""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from poe2_engine.data_extractor import GameData, GemInfo
    from poe2_engine.pob_runtime import GroupWitness


def melee_blueprints(gd: GameData, main_gem: GemInfo) -> list[dict]:
    """Offer alternative starting points, leaving the remaining sockets to the optimizer."""
    seeds = []

    def add(label, supports, *, offense="hit_crit", **extra):
        legal = [name for name in supports if (gem := gd.support_gems_by_name.get(name))
                 and gd.can_support_gem(main_gem, gem)]
        if legal:
            seeds.append(dict(label=label, offense_profile=offense, defense_profile="life_armour",
                              locked_supports=legal, **extra))

    if gd.gem_has_skill_type(main_gem, "ReadiedSkill") and "melee" in main_gem.tags:
        add("Readied physical hits", ("Brutality II", "Close Combat II", "Rapid Attacks II"),
            dual_wield=True)
        if "bleeding" in (main_gem.description or "").lower():
            add("Readied bleed", ("Deep Cuts II", "Swift Affliction II", "Brutality II"),
                offense="bleed", dual_wield=False, locked_spirit_gems=["Herald of Blood"])
        elif gd.gem_has_skill_type(main_gem, "Channel"):
            add("Channelling in motion", ("Momentum", "Rapid Attacks II", "Close Combat II"),
                dual_wield=False)
    if gd.gem_has_skill_type(main_gem, "ConsumesFullyBrokenArmour") and "slam" in main_gem.tags:
        add("Armour break and physical slams", ("Fist of War II", "Brutality II", "Heft"),
            locked_partner_supports=["Rapid Attacks II", "Armour Demolisher II"])
        add("Armour break and aftershocks", ("Fist of War II", "Aftershock II", "Rapid Attacks II"),
            giants_blood_shield=True)
    return seeds


def melee_partners(gd: GameData, main: GemInfo, *, weapons: set[str], opener: GemInfo | None,
                   gem_level: int, has_warcry: bool):
    """Choose complementary clear skills. Kills during clear never grant boss charges."""
    ready = gd.gem_has_skill_type(opener, "EntersReadiedStance")
    shatter = has_warcry and gd.gem_has_skill_type(main, "CreatesFissure") and (
        gd.gem_has_skill_type(main, "ConsumesFullyBrokenArmour"))
    if not (ready or shatter):
        return
    pool = [
        g for g in gd.active_gems if g.name != main.name and not g.from_item and not g.is_spirit
        and 0 < g.tier <= gem_level and any(w.lower() in weapons for w in g.weapon_types)
        and not gd.gem_has_skill_type(g, "DualWieldOnly")
    ]
    if ready and gd.gem_has_skill_type(opener, "SkillConsumesFrenzyChargesOnUse"):
        for g in pool:
            if ("travel" in g.tags and gd.gem_has_skill_type(g, "GeneratesCharges")
                    and "frenzy charge" in (g.description or "").lower()):
                yield "Clear", g, ("Rapid Attacks II", "Magnified Area II")
                break
    if shatter:
        # A pillar is an alternative pack opener. Never count its explosion as permanent boss DPS.
        pillars = [g for g in pool if gd.gem_has_skill_type(g, "CreatesFissure")
                   and gd.gem_has_skill_type(g, "Limit") and "warcr" in (g.description or "").lower()
                   and "shatter" in (g.description or "").lower()]
        if pillars:
            yield "Clear", min(pillars, key=lambda g: g.cooldown or 0), (
                "Fist of War II", "Aftershock II", "Rapid Attacks II")


def witnessed_stance(gd: GameData | None, main: GemInfo, witnesses: list[GroupWitness]) -> GroupWitness | None:
    """Require a usable, timed setup. Ready alone does not grant Blood or Sand."""
    if not gd or not gd.gem_has_skill_type(main, "ReadiedSkill"):
        return None
    return max((
        w for w in witnesses if w.index != 1 and w.speed > 0 and not w.is_reservation
        and not w.is_meta and not w.is_minion and not w.label.lower().startswith(("clear", "set-2 clear"))
        and gd.gem_has_skill_type(gd.gems_by_name.get(w.gem_name), "EntersReadiedStance")
    ), key=lambda w: w.speed, default=None)


def applies_sundered_armour(gem: GemInfo) -> bool:
    return "applies sundered armour" in (gem.description or "").lower()


def armour_opener(main: GemInfo, witnesses: list[GroupWitness]) -> tuple[GroupWitness, int] | None:
    """Choose the quickest measured way to fully break the target's starting armour."""
    if not applies_sundered_armour(main):
        return None
    options = [
        # Native break is per landed hit. Budget whole attempts including misses.
        (w, math.ceil(math.ceil(w.enemy_base_armour / w.armour_break_per_hit) * 100 / w.hit_chance))
        for w in witnesses if w.index != 1 and w.speed > 0 and w.armour_break_per_hit > 0
        and w.hit_chance > 0 and w.armour_break_duration > 0
        and w.enemy_base_armour > 0 and not (w.is_minion or w.is_reservation or w.is_meta)
        and not w.label.lower().startswith(("clear", "set-2 clear"))
    ]
    return min(options, key=lambda pair: pair[1] / pair[0].speed, default=None)
