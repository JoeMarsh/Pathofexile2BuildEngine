"""Discover granted skills by the events a main skill can produce.

Search can request a source. Spec generation independently checks the *actual*
gear and tree before socketing supports. Only a paid rotation can credit DPS.
"""
from __future__ import annotations

import re
from typing import Any, Iterator

from .data_extractor import GameData, GemInfo, _GRANTS_SKILL_RE, allocated_stats, support_family_keys
from .gas_rotation import has_direct_cloud, has_ignited_trail
from .gear import GearPlan


def _grants(gd: GameData, text: str) -> Iterator[GemInfo]:
    for match in _GRANTS_SKILL_RE.finditer(text):
        skill = gd.gems_by_name.get(match[1].strip())
        if skill and not skill.is_support:
            yield skill


# Skills of unique items that may be the main damage skill. Each needs its own check of parts, hits and cost first.
ITEM_MAIN_SKILLS = frozenset({"Tear Through Reality"})

# GrantedSkillSocketNumbers of the client, by skill level. "Item and Ascendancy Skill socket number only increases
# with item or player level", so a Jeweller's Orb does not help.
_GRANTED_SOCKETS = ((20, 5), (15, 4), (10, 3), (1, 2))


def is_item_main_skill(skill: GemInfo) -> bool:
    return skill.from_item and skill.name in ITEM_MAIN_SKILLS


def granted_support_sockets(level: int) -> int:
    return next((sockets for floor, sockets in _GRANTED_SOCKETS if level >= floor), 0)


def item_skill_source(gd: GameData, skill: GemInfo, economy: Any, max_divines: float) -> str | None:
    """Cheapest unique in the budget whose current version grants the skill. Without the rule there is no such build."""
    from .official_credit import allowed
    from .uniques import _active_unique_text

    if not allowed("item_granted_main_skill", "dash", actor=skill.name, source="search"):
        return None

    offers = [
        (float(economy.price_of_unique(unique["name"], default_divines=3.0)), unique["name"])
        for unique in gd.uniques
        if any(m[1].strip() == skill.name.lower()
               for m in _GRANTS_SKILL_RE.finditer(_active_unique_text(unique.get("raw") or "")))
    ]
    return min((offer for offer in offers if offer[0] <= max_divines), default=(0.0, None))[1]


def item_skill_grant(items: Any, skill: GemInfo, active_set: int = 1) -> tuple[str, int] | None:
    """Slot and level of the equipped item that grants the skill on the active weapon set."""
    from .offering import _weapon_set

    for item in items or ():
        if _weapon_set(item.get("slot") or "") not in (0, active_set) or not item.get("enabled", True):
            continue
        match = re.search(rf"Grants Skill: Level (\d+) {re.escape(skill.name)}\s*$", item.get("raw") or "", re.M)
        if match:
            return item["slot"], int(match[1])
    return None


def _copy_candidate(main: GemInfo) -> bool:
    # A projectile that leaves a detonatable payload can create multiple targets
    # for the same detonator. The presence of copies alone does not grant hits.
    return "projectile" in main.tags and "detonator" in main.description.lower()


# The share of one volley that adds Decay, for volleys whose hits were counted on film. Three volleys of Ethereal Knives
# showed at least 0.99, 0.79 and 0.43 of the largest volley possible. The low end of the 90% interval of their mean is
# 0.26. Every other attack still waits for its own count.
DECAY_VOLLEYS = {"Ethereal Knives": 0.25}


def feeds_decay_by_volley(main: GemInfo) -> bool:
    """May this volley earn the Decay explosion? Without the rule a build with the herald is written as before."""
    from .official_credit import allowed

    return main.name in DECAY_VOLLEYS and allowed(
        "herald_of_chayula_decay_any_attack", "decay", actor="Herald of Chayula", action=main.name, source="search")


def _role(main: GemInfo, grant: GemInfo) -> str:
    if main.id == grant.id or "attack" not in main.tags:
        return ""
    if grant.weapon_types and not set(grant.weapon_types).intersection(main.weapon_types):
        return ""
    desc = grant.description.lower()
    if "hazard" in main.tags and "triggered when your hazards" in desc:
        return "hazard trigger"
    if "herald" not in main.tags and "attack hits inflict decay" in desc and (
            "sustained" in main.tags or feeds_decay_by_volley(main)):
        return "decay"
    if _copy_candidate(main) and "attack" in grant.tags and "copied projectiles" in desc:
        return "projectile copy"
    return ""


def proven_notable(gd: GameData, asc_name: str, main: GemInfo) -> str:
    """The Ascendancy notable whose granted skill a verified rule pays with this main skill, or nothing."""
    from .official_credit import allowed
    from .pob_optimizer import _GRANT_RULES

    if main.name in DECAY_VOLLEYS:
        # The knives also do well without the herald. A saved build tuned with it ended at 49.4 points and at 50.1 without,
        # so `discovery_blueprints` offers it as one way among others.
        return ""
    for nid in sorted(gd.ascendancy_graphs.get(asc_name, ())):
        node = gd.nodes[nid]
        for grant in _grants(gd, "\n".join(node.get("stats") or ())):
            role = _role(main, grant)
            rule = _GRANT_RULES.get((main.name, role))
            if rule and allowed(rule, role, actor=main.name, action=grant.name, source="search"):
                return node["name"]
    return ""


def discovery_blueprints(gd: GameData, asc_name: str, main_gem: GemInfo) -> list[dict[str, Any]]:
    """Offer source-constrained search seeds alongside ordinary unlocked trials."""
    from .melee_discovery import melee_blueprints

    variants = melee_blueprints(gd, main_gem)
    if "attack" not in main_gem.tags:
        return variants
    eligible = {"hazard", "sustained"}.intersection(main_gem.tags) or feeds_decay_by_volley(main_gem)
    for nid in sorted(gd.ascendancy_graphs.get(asc_name, ())) if eligible else ():
        node = gd.nodes[nid]
        for grant in _grants(gd, "\n".join(node.get("stats") or ())):
            role = _role(main_gem, grant)
            if not role:
                continue
            elemental = bool({"fire", "lightning", "cold"}.intersection(main_gem.tags))
            seed = dict(
                label=grant.name,
                pieces=[main_gem.name, node["name"], grant.name],
                required_ascendancy_notable=node["name"],
                offense_profile="elemental_hit" if elemental else "hit_crit",
                defense_profile="ci_evasion_es",
            )
            if role == "decay" and "sustained" in main_gem.tags:
                seed["locked_supports"] = ["Rapid Attacks II", "Excision", "Durability II"]
            elif role == "hazard trigger":
                # PoE2 1.0.1 Multitrap adds `base_added_cooldown_count = -1`, bricking 1-stored-use traps
                # (Cluster Trap / Null Trap) if locked onto them!
                if main_gem.name.strip().lower() in ("cluster trap", "null trap"):
                    seed["locked_supports"] = ["Cooldown Recovery II"]
                else:
                    seed["locked_supports"] = ["Cooldown Recovery II", "Multitrap"]
            variants.append(seed)
    if _copy_candidate(main_gem):
        grants = [(u, g) for u in gd.uniques for g in _grants(gd, u.get("raw") or "") if g.from_item]
        trails = [(u, g) for u, g in grants if has_ignited_trail(gd, g)] if has_direct_cloud(gd, main_gem) else []
        copiers = [(u, g) for u, g in grants if _role(main_gem, g) == "projectile copy"]
        for unique, grant in copiers or trails:
            seed = dict(
                label=grant.name, locked_uniques=[unique["name"]],
                pieces=[main_gem.name, unique["name"], grant.name],
                offense_profile="elemental_hit", defense_profile="ci_evasion_es",
            )
            variants.append(seed)
            for item, trail in trails if copiers else ():
                if item.get("category") != unique.get("category"):
                    variants.append(dict(
                        seed, label=f"{grant.name} + {trail.name}",
                        locked_uniques=[unique["name"], item["name"]],
                        pieces=[*seed["pieces"], item["name"], trail.name],
                    ))
    for variant in variants:
        variant.update(
            id=f"mechanic:{asc_name}:{main_gem.name}:{variant['label']}",
            ascendancy_name=asc_name, main_skill=main_gem.name,
        )
    return variants


def _impale_setup(gd: GameData, main: GemInfo, level: int) -> GemInfo | None:
    """Find a compatible producer, excluding skills which only extract Impales."""
    candidates = (
        skill for skill in gd.gems_by_name.values()
        if skill.tier > 0 and not skill.is_support and not skill.from_item and skill.id != main.id
        and "attack" in skill.tags and skill.unlock_level <= level
        and ("hazard" in skill.tags) == ("hazard" in main.tags)
        and set(skill.weapon_types).intersection(main.weapon_types)
        and re.search(r"\b(?:impaling|impale enemies)\b", skill.description, re.I)
    )
    return max(candidates, key=lambda skill: ("same target" in skill.description.lower(), skill.tier), default=None)


# Damage of one throw in eight saved builds, best first. Preview priced every trap with the supports of the main skill.
_TRAPS_IN_TURN = ("Null Trap", "Fire Trap", "Electrocution Trap", "Concussive Trap", "Freezing Trap")


def _traps_in_turn(gd: GameData, main: GemInfo, level: int, skills: list[dict[str, Any]]) -> list[GemInfo]:
    """The next best traps for the weapon of the main trap, up to three throws in turn. None while the rule is closed."""
    from .official_credit import allowed

    if not {"trap", "hazard"} <= set(main.tags) or not allowed(
            "several_traps_in_turn", "throws", actor=main.name, source="search"):
        return []
    named = {g.get("name") for group in skills for g in group.get("gems", ())} | {main.name}
    room = 2 - sum(n in named and n != main.name for n in _TRAPS_IN_TURN)
    offers = [gd.gems_by_name[n] for n in _TRAPS_IN_TURN if n in gd.gems_by_name and n not in named]
    return [g for g in offers if g.unlock_level <= level and set(g.weapon_types) & set(main.weapon_types)][:max(0, room)]


# Candidates are preferences only. PoB support eligibility and family checks
# still apply to each proposed combination.
_PREFERENCES = {
    "ignited trail": ("Magnified Area II",),
    "decay": ("Deadly Herald", "Magnified Area II", "Chaos Mastery", "Chaos Attunement"),
    "hazard trigger": ("Chain III", "Corrosion", "Cooldown Recovery II", "Execute III"),
    "projectile copy": ("Multishot II", "Cooldown Recovery II", "Durability II", "Concentrated Area"),
    "hazard setup": ("Rearm II", "Cooldown Recovery II", "Concentrated Area"),
    "impale setup": ("Rapid Attacks II", "Ricochet II", "Fork", "Chain II"),
    "trap in turn": ("Cooldown Recovery II", "Concentrated Area", "Elemental Armament II"),
}


def append_granted_groups(
    gd: GameData, main: GemInfo, gear: GearPlan, nodes: list[int], level: int,
    gem_level: int, quality: int, one_button: bool, skills: list[dict[str, Any]], active_weapon_set: int = 1,
    attribute_choices=None,
) -> None:
    if "attack" not in main.tags or not {"sustained", "hazard", "projectile"}.intersection(main.tags):
        return

    def add(skill: GemInfo, role: str, label: str, **source: Any) -> None:
        if any(g.get("name") == skill.name for group in skills for g in group.get("gems", ())):
            return
        active = dict(id=skill.id, name=skill.name, level=gem_level, quality=0 if source else quality)
        if role in ("decay", "projectile copy"):
            active["statSet"] = 2
        gems = [active]
        families: set[str] = set()
        for name in _PREFERENCES[role]:
            support = gd.support_gems_by_name.get(name)
            if not support or support.unlock_level > level or support.is_lineage:
                continue
            keys = support_family_keys(support)
            if not keys.intersection(families) and gd.can_support_gem(skill, support):
                gems.append(dict(id=support.id, name=support.name, level=1, quality=0))
                families.update(keys)
        skills.append(dict(label=f"{label} ({skill.name})", enabled=True,
                           includeInFullDPS=False, gems=gems, **source))
        if role == "decay" and gear.searched_payoff:
            skills[-1].update(includeInFullDPS=True, mainActiveSkill=2, searchedPayoff=list(gear.searched_payoff))

    if "sustained" in main.tags or "hazard" in main.tags or feeds_decay_by_volley(main):
        for nid in nodes:
            node = gd.nodes.get(nid, {})
            if not node.get("ascendancyName"):
                continue
            for grant in _grants(gd, "\n".join(allocated_stats(node, nid, attribute_choices))):
                role = _role(main, grant)
                if role:
                    add(grant, role, "Ascendancy", grantNode=nid)
    if has_direct_cloud(gd, main):
        for item in gear.items:
            slot = item.get("slot", "")
            if not slot or slot.startswith("Weapon"):
                continue
            for grant in _grants(gd, item.get("raw") or ""):
                if has_ignited_trail(gd, grant):
                    add(grant, "ignited trail", "Item", grantSlot=slot)
    if one_button:
        return
    if _copy_candidate(main):
        weapon_slot = {1: "Weapon 1", 2: "Weapon 1 Swap", 3: "Weapon 1 Set 3"}.get(active_weapon_set)
        for item in gear.items:
            if item.get("slot") != weapon_slot:
                continue
            for grant in _grants(gd, item.get("raw") or ""):
                if _role(main, grant) == "projectile copy":
                    # Replace the fallback with the equipped copier. Do not
                    # schedule two independent amplifiers for one rotation.
                    skills[:] = [
                        group for group in skills
                        if not (group.get("label", "").startswith("Amplifier (")
                                and group.get("gems")
                                and (active := gd.gems_by_name.get(group["gems"][0]["name"]))
                                and _role(main, active) == "projectile copy")
                    ]
                    add(grant, "projectile copy", "Item", grantSlot=item["slot"])
    if "impal" in main.description.lower() and ("hazard" in main.tags or "extract" in main.description.lower()):
        setup = _impale_setup(gd, main, level)
        if setup:
            add(setup, "hazard setup" if "hazard" in setup.tags else "impale setup", "Setup")
    for skill in _traps_in_turn(gd, main, level, skills):
        from .optimizer import has_free_skill_slot
        if has_free_skill_slot(dict(skills=skills, items=gear.items)):
            add(skill, "trap in turn", "Setup")
