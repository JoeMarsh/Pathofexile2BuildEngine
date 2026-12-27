"""Connected passive skill tree & ascendancy graph optimizer backed by Headless PoB2."""

from __future__ import annotations

import copy
import math
import random
import re
from dataclasses import dataclass, field
from typing import Any

import networkx as nx

from poe2_engine import toads
from poe2_engine.config import BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.driver_payoff import PayoffContext, apply_joint_stats_to_eval
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.scoring import BuildScore, score_evaluation
from poe2_engine.synergy import required_ascendancy_node_for_skill


@dataclass
class TreeSolution:
    main_nodes: list[int]
    ascendancy_nodes: list[int]
    attribute_choices: dict[str, int]
    evaluation: EvaluationResult
    score: BuildScore
    weapon_set1_nodes: list[int] = field(default_factory=list)
    weapon_set2_nodes: list[int] = field(default_factory=list)
    ws2_evaluation: EvaluationResult | None = None
    ws1_label: str = ""
    ws2_label: str = ""
    ws2_skills: list[str] = field(default_factory=list)

    @property
    def all_nodes(self) -> list[int]:
        seen: set[int] = set()
        out: list[int] = []
        for nid in (*self.main_nodes, *self.weapon_set2_nodes, *self.ascendancy_nodes):
            if nid not in seen:
                seen.add(nid)
                out.append(nid)
        return out

    @property
    def weapon_sets_map(self) -> dict[str, int]:
        ws: dict[str, int] = {}
        for nid in self.weapon_set1_nodes:
            ws[str(nid)] = 1
        for nid in self.weapon_set2_nodes:
            ws[str(nid)] = 2
        return ws


def _keywords_for_skill(
    gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    offense_profile: str = "hit_crit",
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    stat_axis: str = "",
) -> list[tuple[str, float]]:
    """Build weighted stat keywords matching a skill's damage & defense scaling."""
    tags = {"spell", "area", "chaos", "curse"} if toads.carries(gem) else set(gem.tags)
    g_name_low = gem.name.strip().lower()
    is_minion = "minion" in tags or offense_profile == "minion_spirit"
    is_dot_only = offense_profile in ("chaos_dot", "bleed", "ignite", "poison")
    is_ci = defense_profile in ("ci_es", "ci_evasion_es")
    is_warcry_skill = "warcry" in tags or g_name_low in ("fortifying cry", "seismic cry")
    is_shield_warcry = g_name_low == "fortifying cry" or any(
        "shield" in str(ss.get("label", "")).lower()
        for ss in (getattr(gem, "stat_sets", None) or ())
    )
    is_shield_skill = (
        g_name_low in ("shield wall", "resonating shield", "shield charge")
        or "shield" in tags
        or is_shield_warcry
    )

    if is_ci:
        # Chaos Inoculation (1 Life, Immune to Chaos): ZERO Life / Chaos Resistance keyword weights!
        kws: list[tuple[str, float]] = [
            ("all elemental resistances", 3.2),
            ("movement speed", 2.2),
        ]
    else:
        kws = [
            ("maximum life", 4.2),
            ("all elemental resistances", 2.8),
            ("chaos resistance", 2.2),
            ("movement speed", 2.0),
        ]
    if not is_minion and not is_dot_only and (not is_shield_skill or is_shield_warcry):
        kws.extend([
            ("critical hit chance", 3.4),
            ("critical damage bonus", 3.4),
        ])

    if defense_profile == "ci_es":
        kws.extend([
            ("maximum energy shield", 8.5),
            ("energy shield", 5.5),
            ("energy shield recharge", 5.5),
            ("faster start of energy shield", 5.8),
            ("energy shield from equipped", 6.5),
            ("subterfuge mask", 6.0),
            ("spectral ward", 6.0),
            ("eternal youth", 1.5),
            ("mana regeneration", 3.5),
            ("to intelligence", 3.5),
        ])
    elif defense_profile == "ci_evasion_es":
        kws.extend([
            ("maximum energy shield", 7.8),
            ("energy shield", 5.2),
            ("evasion", 5.8),
            ("evasion rating", 5.5),
            ("deflection", 6.2),
            ("deflection rating", 6.0),
            ("deflected hits", 5.2),
            ("prevent +", 4.8),
            ("subterfuge mask", 14.0),
            ("spectral ward", 12.0),
            ("per 1 item energy shield on equipped helmet", 14.0),
            ("per 12 item evasion on equipped body armour", 12.0),
            ("energy shield recharge", 5.0),
            ("faster start of energy shield", 5.2),
            ("eternal youth", 1.5),
            ("mana leech", 3.0),
            ("mana regeneration", 2.5),
        ])
    elif defense_profile == "es_hybrid":
        kws.extend([
            ("maximum energy shield", 5.8),
            ("energy shield", 3.8),
            ("energy shield recharge", 3.5),
            ("faster start of energy shield", 3.8),
            ("armour also applies to elemental damage", 3.0),
            ("mana regeneration", 3.0),
            ("life regeneration", 1.8),
        ])
    elif defense_profile == "evasion_es":
        kws.extend([
            ("evasion", 4.8),
            ("evasion rating", 4.5),
            ("maximum energy shield", 5.2),
            ("energy shield", 3.6),
            ("deflection", 5.8),
            ("deflection rating", 5.5),
            ("deflected hits", 4.8),
            ("prevent +", 4.5),
            ("subterfuge mask", 12.0),
            ("spectral ward", 10.0),
            ("per 1 item energy shield on equipped helmet", 12.0),
            ("per 12 item evasion on equipped body armour", 10.0),
            ("energy shield recharge", 3.2),
            ("faster start of energy shield", 3.2),
            ("life leech", 2.6),
            ("mana leech", 2.6),
        ])
    elif defense_profile == "life_armour":
        kws.extend([
            ("maximum life", 4.8),
            ("armour", 4.2),
            ("armour also applies to elemental damage", 5.5),
            ("block chance", 4.2),
            ("maximum block chance", 5.0),
            ("life regeneration", 3.5),
            ("life leech", 3.5),
            ("mana leech", 2.6),
        ])
    else:
        kws.extend([
            ("maximum life", 4.8),
            ("evasion", 4.2),
            ("deflection", 5.0),
            ("deflection rating", 5.0),
            ("life leech", 3.5),
            ("mana leech", 2.6),
            ("life regeneration", 2.2),
        ])

    if is_shield_skill:
        kws.extend([
            ("armour", 6.5),
            ("from equipped shield", 11.0),
            ("defences from equipped shield", 10.0),
            ("equipped shield", 8.5),
            ("per 75 item armour and evasion on equipped shield", 10.0),
            ("block chance", 7.0),
            ("maximum block chance", 8.0),
            ("armour also applies to elemental damage", 6.8),
            ("physical damage", 5.5),
            ("area damage", 4.8),
        ])
        if g_name_low == "shield wall":
            # Barricade overlap is capped at 1.0 (AoE gives 0% boss DPS), and attack-slam partners use no Warcries;
            # prioritize true life/regen scaling instead of wasting points on AoE/Warcry/Empowered Attack nodes.
            kws.extend([
                ("life regeneration", 5.2),
                ("maximum life", 5.5),
            ])
        elif g_name_low in ("resonating shield", "shield charge") or offense_profile in ("bleed", "poison"):
            kws.extend([
                ("bleeding", 6.0),
                ("magnitude of bleeding", 6.5),
                ("poison", 4.5),
                ("magnitude of poison", 4.5),
            ])

    if is_warcry_skill:
        kws.extend([
            ("warcry", 6.8),
            ("warcry speed", 8.0),
            ("damage with warcries", 9.5),
            ("warcry skills", 6.5),
            ("warcry cooldown recovery", 5.5),
            ("empowered attacks", 6.5),
            ("warcries", 5.5),
            ("armour", 5.5),
            ("armour also applies to elemental damage", 6.5),
            ("physical damage", 5.5),
            ("area damage", 5.0),
            ("area of effect", 3.8),
        ])

    if giants_blood_shield:
        kws.extend([
            ("block chance", 6.5),
            ("maximum block chance", 8.0),
            ("armour", 5.2),
            ("armour also applies to elemental damage", 6.5),
            ("to strength", 4.5),
            ("strength", 3.5),
            ("maximum life", 5.5),
            ("life regeneration", 3.8),
            ("life leech", 3.8),
        ])
    if dual_wield:
        kws.extend([
            ("while dual wielding", 5.8),
            ("dual wielding", 5.0),
            ("attack speed", 3.2),
        ])
        if weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe"):
            kws.extend([
                ("armour", 5.0),
                ("armour also applies to elemental damage", 6.5),
                ("armour applies to chaos damage", 5.0),
                ("to strength", 5.0),
                ("strength", 4.0),
                ("maximum life", 5.5),
                ("life leech", 4.2),
                ("rage", 4.0),
            ])

    if "spell" in tags and "attack" not in tags:
        kws.extend([("spell damage", 5.0), ("cast speed", 4.2), ("elemental damage", 3.5), ("maximum mana", 2.6), ("mana cost efficiency", 3.0)])
    if "attack" in tags:
        kws.extend([("attack damage", 4.8), ("attack speed", 4.5), ("accuracy", 2.0)])
        if offense_profile != "elemental_hit":
            kws.append(("physical damage", 3.2))
        # High-mana-drain attack sustain (real PoE2 0.5 notables: Manifold Method, Suffusion, Siphon,
        # The Soul Meridian, Price of Freedom, Efficient Casting, Conservative Casting, Blood Rush)
        g_low_att = gem.name.strip().lower()
        is_heavy_mana_attack = (
            g_low_att in ("flicker strike", "eviscerate", "oil barrage", "falling thunder", "galvanic shards", "plasma blast", "ice shot", "shred", "maul", "snipe", "supercharged slam")
            or "channelling" in tags
            or "sustained" in tags
            or "strike" in tags
        )
        if is_heavy_mana_attack:
            m_mult = 1.45 if g_low_att in ("flicker strike", "eviscerate", "oil barrage") or "channelling" in tags or "sustained" in tags else 1.0
            kws.extend([
                ("mana cost efficiency", 4.5 * m_mult),
                ("cost efficiency of attacks", 5.5 * m_mult),
                ("amount of mana leeched", 4.2 * m_mult),
                ("mana regeneration rate", 3.2 * m_mult),
            ])
            if defense_profile not in ("es_hybrid", "ci_es", "ci_evasion_es"):
                kws.append(("mana costs converted to life costs", 3.5 * m_mult))
    if "projectile" in tags:
        kws.extend([("projectile damage", 4.8), ("projectile speed", 2.2), ("additional projectile", 5.5)])
    if "melee" in tags:
        kws.append(("melee damage", 4.8))
        if g_name_low != "shield wall":
            kws.append(("area of effect", 2.2))
    if "slam" in tags:
        kws.extend([("slam", 4.5), ("aftershock", 4.0), ("area damage", 3.8)])
    if is_minion:
        kws.extend([
            ("minions deal", 7.0),
            ("minions have", 5.5),
            ("minion", 5.0),
            ("allies in your presence", 4.8),
            ("maximum spirit", 8.5),
            ("increased spirit", 8.0),
            ("to spirit", 7.0),
            ("increased reservation efficiency of minion skills", 11.5),
            ("increased reservation efficiency", 6.5),
            ("minions have 40% increased critical hit chance", 12.0),
            ("minions have 20% increased critical hit chance", 10.0),
            ("minions have 40% increased critical damage bonus", 12.0),
            ("minions have 15% increased critical damage bonus", 8.5),
            ("allies in your presence have 25% increased critical hit chance", 9.5),
            ("minions have 8% increased attack and cast speed", 10.0),
            ("minions have 5% increased attack and cast speed", 7.5),
            ("minions have 3% increased attack and cast speed", 6.0),
            ("minions gain 20% of elemental damage as extra chaos damage", 10.0),
            ("necrotic touch", 8.0),
            ("grip of evil", 8.0),
            ("deadly swarm", 7.0),
            ("bonded precision", 7.0),
            ("relentless fallen", 7.5),
            ("lord of horrors", 8.5),
            ("self sacrificing", 9.5),
            ("crystalline phylactery", 14.0),
        ])
        g_low = gem.name.lower()
        if g_low == "summon infernal hound":
            kws.extend([("infernal hound", 7.0), ("hellhound", 7.0)])
        if any(k in g_low for k in ("frost mage", "storm mage", "arsonist", "sniper", "cleric")):
            kws.extend([
                ("minions have 20% increased area of effect", 6.5),
                ("minions have 15% increased area of effect", 5.0),
                ("growing swarm", 6.0),
                ("right hand of darkness", 7.0),
            ])
        if "kelari" in g_low:
            kws.extend([("kelari", 6.0), ("deception", 4.0), ("judgment", 4.0), ("command", 3.0)])
        elif "navira" in g_low:
            kws.extend([("navira", 6.0), ("fracturing", 4.0), ("command", 3.0)])
        elif "ruzhan" in g_low:
            kws.extend([("ruzhan", 6.0), ("reckoning", 4.0), ("fury", 4.0), ("command", 3.0)])
    if "lightning" in tags:
        kws.extend([("lightning damage", 5.2), ("shock", 2.8), ("elemental damage", 3.6)])
    if g_name_low == "spark" or ("lightning" in tags and "spell" in tags and "projectile" in tags):
        # Spark / Archmage mana regen + cost efficiency + arcane surge + cast speed + projectile scaling
        kws.extend([
            ("maximum mana", 5.2),
            ("mana regeneration", 7.8),
            ("mana regeneration rate", 8.2),
            ("mana cost efficiency", 8.5),
            ("cast speed", 6.5),
            ("projectile speed", 5.8),
            ("additional projectile", 6.5),
            ("pierce", 4.5),
            ("arcane surge", 7.5),
            ("archmage", 8.0),
        ])
    from poe2_engine.skill_profiles import get_skill_profile

    sk_prof = get_skill_profile(None, gem)
    eff_tags = sk_prof.effective_element_tags(gem)
    if "cold" in eff_tags:
        kws.extend([("cold damage", 5.2), ("freeze", 2.5), ("elemental damage", 3.6)])
        if "attack" in eff_tags:
            kws.extend([("elemental damage with attacks", 5.2), ("penetrates", 4.5)])
    if sk_prof.payoff_condition == "freeze":
        kws.extend([("frozen", 5.8), ("freeze", 3.2)])
    if "area" in eff_tags:
        kws.append(("area damage", 4.0))
    if "ammunition" in tags or "crossbow" in weapon_type.lower():
        kws.extend([
            ("crossbow", 6.2),
            ("reload", 7.2),
            ("bolt", 5.2),
        ])
    if "fire" in tags:
        kws.extend([("fire damage", 5.2), ("ignite", 2.8), ("elemental damage", 3.6)])
    if "channelling" in tags or g_name_low == "flameblast":
        kws.extend([
            ("channelling", 7.5),
            ("while channelling", 6.5),
            ("area damage", 5.0),
            ("area of effect", 4.2),
        ])
    if g_name_low == "flameblast":
        kws.extend([
            ("fire damage", 6.5),
            ("ignite", 6.2),
            ("magnitude of ignite", 7.2),
            ("burning", 5.0),
            ("spell damage", 5.5),
            ("cast speed", 5.0),
            ("penetrates", 4.8),
        ])
    if g_name_low == "spiral volley":
        kws.extend([
            ("frenzy charge", 6.0),
            ("deflection", 6.5),
            ("deflection rating", 6.2),
            ("subterfuge mask", 14.0),
            ("spectral ward", 11.0),
            ("evasion", 5.5),
            ("maximum energy shield", 5.5),
        ])
    if "chaos" in tags:
        kws.extend([("chaos damage", 5.2), ("wither", 3.0), ("damage over time", 3.8)])
    if "duration" in tags and "chaos" in tags:
        kws.append(("chaos damage over time", 5.5))
    if "totem" in tags:
        kws.extend([("totem", 6.5), ("maximum number of summoned totems", 11.0), ("placement speed", 3.5)])
        if gem.name.lower() == "spell totem":
            kws.extend([
                ("spell damage", 5.5), ("cold damage", 5.0), ("elemental damage", 4.2),
                ("cast speed", 4.5), ("critical hit chance", 4.8), ("critical damage bonus", 4.8),
            ])
    if "shapeshift" in tags or "bear" in tags or "wolf" in tags or "wyvern" in tags:
        kws.extend([("shapeshift", 5.5), ("attack damage", 4.5), ("melee damage", 4.5)])
    if "plant" in tags or "plant" in (gem.description or "").lower():
        kws.extend([
            ("plant skills", 8.5),
            ("with plant", 8.5),
            ("overgrown", 5.5),
            ("fissure", 4.5),
        ])
    elif "fissure" in (gem.description or "").lower():
        kws.append(("fissure", 4.5))
    if "trap" in tags:
        kws.extend([("trap", 6.0), ("trigger", 3.5)])
    if "mine" in tags:
        kws.extend([("mine", 6.0), ("detonation", 3.5)])
    if "bleed" in tags or "bleeding" in tags or offense_profile == "bleed":
        kws.extend([
            ("bleeding", 8.5 if offense_profile == "bleed" else 5.5),
            ("aggravated", 9.0 if offense_profile == "bleed" else 6.5),
            ("crimson assault", 12.0 if offense_profile == "bleed" else 6.0),
            ("magnitude of bleeding", 9.0 if offense_profile == "bleed" else 7.5),
            ("bleed", 6.8 if offense_profile == "bleed" else 4.5),
            ("blood barbs", 9.0),
            ("physical damage", 5.0),
            ("damage over time", 5.5),
            ("ailment", 4.5),
        ])
    if "poison" in tags or offense_profile == "poison":
        kws.extend([
            ("poison", 8.5 if offense_profile == "poison" else 5.5),
            ("poisons", 9.5),
            ("magnitude of poison", 8.5 if offense_profile == "poison" else 7.5),
            ("additional poison", 11.0),
            ("chaos damage", 5.5),
            ("wither", 5.0),
            ("damage over time", 6.0),
            ("ailment", 4.5),
            ("overwhelming toxicity", 14.0),
        ])
    if offense_profile == "chaos_dot":
        kws.extend([("chaos damage over time", 8.0), ("damage over time", 7.0), ("chaos damage", 6.0), ("spell damage", 4.8), ("wither", 4.5), ("skill effect duration", 3.5)])
    if offense_profile == "ignite":
        kws.extend([("ignite", 7.2), ("burning", 5.8), ("magnitude of ignite", 7.5), ("fire damage", 4.8), ("ailment", 3.8)])
    if offense_profile == "elemental_hit":
        kws.extend([
            ("elemental damage with attacks", 7.2),
            ("attack elemental damage", 7.0),
            ("elemental damage", 6.2),
            ("penetrates", 5.5),
            ("lightning damage", 4.6),
            ("cold damage", 4.6),
            ("fire damage", 4.6),
            ("attack speed", 5.0),
            ("skill speed", 5.0),
            ("ailment", 4.2),
            ("shock", 3.4),
            ("chill", 2.8),
            ("ignite", 2.8),
            ("critical hit chance", 3.8),
            ("critical damage bonus", 3.8),
        ])
    if offense_profile == "minion_spirit":
        kws.extend([("minions deal", 7.5), ("minion", 5.5), ("allies in your presence", 5.2), ("spirit", 5.0)])

    if gem.name.lower() in ("cast on critical", "cast on elemental ailment") or (
        "meta" in tags and "trigger" in tags
    ):
        kws.extend([
            ("spell damage", 5.5),
            ("cold damage", 5.5),
            ("elemental damage", 4.5),
            ("critical hit chance", 6.0),
            ("critical damage bonus", 5.5),
            ("cast speed", 4.5),
            ("energy", 4.5),
            ("trigger", 4.0),
            ("mana regeneration", 3.5),
        ])
    elif weapon_type.lower() == "unarmed":
        kws.extend([
            ("unarmed", 6.5),
            ("quarterstaff", 5.0),
            ("evasion", 5.0),
            ("maximum energy shield", 5.0),
            ("attack speed", 5.0),
            ("critical hit chance", 5.0),
            ("critical damage bonus", 5.0),
            ("power charge", 4.0),
            ("combo", 4.0),
            ("hollow form", 8.0),
            ("runic meridians", 7.0),
            ("stonefist", 6.5),
        ])

    wt = weapon_type.lower()
    if "bow" in wt:
        kws.extend([("bow", 5.0), ("quiver", 4.5)])
        if not is_dot_only and not is_shield_skill:
            kws.extend([("critical hit chance", 4.4), ("critical damage bonus", 4.4)])
    elif "crossbow" in wt:
        kws.extend([("crossbow", 5.5), ("reload speed", 3.5), ("grenade", 4.0 if "grenade" in tags else 0.5), ("deflection", 4.5)])
        if not is_dot_only and not is_shield_skill:
            kws.extend([("critical hit chance", 5.0), ("critical damage bonus", 5.0)])
    elif "quarterstaff" in wt or ("staff" in wt and "attack" in tags):
        kws.extend([
            ("quarterstaff", 6.0), ("with quarterstaves", 7.5), ("martial artistry", 8.5),
            ("hollow form", 9.0), ("runic meridians", 8.0),
            ("combo", 5.0), ("martial", 5.5), ("deflection", 5.2),
            ("evasion", 4.5), ("maximum energy shield", 4.5),
            ("attack speed", 5.5), ("skill speed", 5.5), ("power charge", 4.8),
        ])
        if not is_dot_only and not is_shield_skill:
            q_crit = 6.8 if g_name_low == "tempest flurry" else 5.6
            kws.extend([("critical hit chance", q_crit), ("critical damage bonus", q_crit + 0.4)])
    elif "mace" in wt:
        kws.extend([("mace", 5.0), ("two handed", 3.8), ("armour also applies to elemental damage", 4.5)])
    elif "spear" in wt:
        kws.extend([("spear", 5.0)])
        if not is_dot_only and not is_shield_skill:
            kws.extend([("critical hit chance", 4.4), ("critical damage bonus", 4.4)])
    elif "sword" in wt:
        kws.extend([("sword", 5.2), ("two handed" if "two" in wt else "one handed", 3.5)])
    elif "axe" in wt:
        kws.extend([("axe", 5.2), ("two handed" if "two" in wt else "one handed", 3.5)])
    elif "dagger" in wt:
        kws.extend([("dagger", 5.2)])
        if not is_dot_only and not is_shield_skill:
            kws.extend([("critical hit chance", 4.5), ("critical damage bonus", 4.5)])
    elif "claw" in wt:
        kws.extend([("claw", 5.2), ("life leech", 3.5)])
    elif "flail" in wt:
        kws.extend([("flail", 5.2)])
    elif "talisman" in wt:
        kws.extend([("shapeshift", 6.0), ("while shapeshifted", 6.0), ("attack damage", 4.5), ("deflection", 4.5), ("armour also applies to elemental damage", 4.0)])
        if not is_dot_only and not is_shield_skill:
            kws.extend([("critical hit chance", 5.0), ("critical damage bonus", 5.0)])

    sa = (stat_axis or "").strip().lower()
    if sa == "str_stack":
        kws.extend([
            ("to strength", 12.0),
            ("increased strength", 15.0),
            ("to all attributes", 12.5),
            ("increased attributes", 14.0),
            ("strength", 6.5),
            ("beef", 14.0),
        ])
    elif sa == "dex_stack":
        kws.extend([
            ("to dexterity", 12.0),
            ("increased dexterity", 15.0),
            ("to all attributes", 12.5),
            ("increased attributes", 14.0),
            ("dexterity", 6.5),
        ])
    elif sa == "int_stack":
        kws.extend([
            ("to intelligence", 12.0),
            ("increased intelligence", 15.0),
            ("to all attributes", 12.5),
            ("increased attributes", 14.0),
            ("intelligence", 6.5),
        ])
    elif sa == "mana_stack":
        kws.extend([
            ("maximum mana", 13.0),
            ("increased maximum mana", 15.0),
            ("to intelligence", 9.0),
            ("increased intelligence", 11.0),
            ("to all attributes", 8.5),
            ("mana regeneration", 7.5),
            ("mana cost efficiency", 6.5),
        ])
    return kws


def _excluded_node_phrases(
    gem: GemInfo,
    weapon_type: str,
    offense_profile: str = "hit_crit",
    defense_profile: str = "",
    dual_wield: bool = False,
) -> tuple[str, ...]:
    """Return stat phrases for weapon/archetype-exclusive notables that cannot affect this build."""
    tags = set(gem.tags)
    wt = weapon_type.lower()
    excl: list[str] = [] if dual_wield else ["while dual wielding", "dual wielding"]
    if defense_profile in ("ci_es", "ci_evasion_es"):
        # Chaos Inoculation sets Maximum Life to 1 -> ANY "bypasses Energy Shield" passive (e.g. Heavy Buffer 5% bypass) causes 20-dmg instant death!
        excl.extend(["mana costs converted to life costs", "bypasses energy shield"])
    if "spell" in tags and "attack" not in tags:
        # Block Sanguimantic Rituals (diverts Arcane Surge off Mana Regen) & Overzealous/Raw Mana (+% Mana Cost) on spells!
        excl.extend(["instead of mana regeneration", "increased mana cost of skills"])
    if "minion" not in tags and offense_profile != "minion_spirit":
        excl.extend(["minions deal", "minions have", "minion maximum life", "companion"])
    else:
        g_low_ex = gem.name.strip().lower()
        if gem.spirit_cost > 0:
            excl.append("reduced reservation efficiency of minion skills")
        if not any(k in g_low_ex for k in ("kelari", "navira", "ruzhan")):
            excl.append("minions have 15% reduced cast speed")
    if "totem" not in tags:
        excl.extend(["totem", "ballista"])
    if "attack" in tags and "spell" not in tags:
        excl.extend(["for spells", "spell skills"])
    if "bow" not in wt or "crossbow" in wt:
        excl.extend(["with bows", "bow skills", "equipped quiver"])
    if "crossbow" not in wt:
        excl.append("with crossbows")
    if "quarterstaff" not in wt and not ("staff" in wt and "attack" in tags) and wt != "unarmed":
        excl.append("with quarterstaves")
    if "dagger" not in wt:
        excl.append("with daggers")
    if "claw" not in wt:
        excl.append("with claws")
    if "spear" not in wt:
        excl.append("with spears")
    if "mace" not in wt:
        excl.append("with maces")
    if "axe" not in wt:
        excl.append("with axes")
    if "sword" not in wt:
        excl.append("with swords")
    if "crossbow" in wt or "bow" in wt:
        excl.append("parried")
    if "projectile" in tags and "melee" not in tags:
        excl.append("melee attack speed")
    return tuple(excl)


def score_node_relevance(
    node: dict[str, Any],
    keywords: list[tuple[str, float]],
    exclude_phrases: tuple[str, ...] = (),
) -> float:
    """Fast heuristic score for a passive tree node based on its stat lines."""
    if node.get("isClassStart") or node.get("isAscendancyStart"):
        return 0.0
    if node.get("isKeystone"):
        # Keystones have major downsides and are explored selectively in `_explore_beneficial_keystones`;
        # never allocate irrelevant keystones (e.g. Whispers of Doom on 0-curse builds) as spare-point filler!
        return 0.0
    v_opts = node.get("variantOptions")
    if isinstance(v_opts, list) and v_opts:
        best_opt_val = 0.0
        for opt in v_opts:
            opt_stats = " ".join(str(s) for s in (opt.get("stats") or [])).lower()
            if not opt_stats:
                continue
            if exclude_phrases and any(ph in opt_stats for ph in exclude_phrases):
                continue
            opt_text = f"{str(node.get('name', '')).lower()} {str(opt.get('name', '')).lower()} {opt_stats}"
            ov = sum(weight for kw, weight in keywords if kw in opt_text)
            if "+2 to level of all skills" in opt_stats:
                ov += 12.0
            elif "more " in opt_stats and "damage" in opt_stats:
                ov += 8.0
            if ov > best_opt_val:
                best_opt_val = ov
        if best_opt_val > 0.0 or not node.get("stats"):
            return best_opt_val * (2.2 if node.get("isNotable") else 1.0)
    stats_text = " ".join(node.get("stats", [])).lower()
    if not stats_text:
        return 0.0
    if exclude_phrases and any(ph in stats_text for ph in exclude_phrases):
        return 0.0
    text = f"{str(node.get('name', '')).lower()} {stats_text}"
    if "with command skills" in stats_text and not any("minion" in kw for kw, _ in keywords):
        return 0.0
    if "penetrates" in stats_text and "elemental resistance" in stats_text and not any(
        any(el in kw for el in ("elemental", "fire", "cold", "lightning")) for kw, _ in keywords
    ):
        return 0.0
    val = 0.0
    for kw, weight in keywords:
        if kw in text:
            val += weight
    if node.get("isNotable"):
        val *= 2.2
        if node.get("containJewelSocket"):
            # Ascendancy Jewel Socket notables (e.g. Lich Crystalline Phylactery: 100% increased Jewel Effect!)
            val += 14.0
    elif node.get("isJewelSocket") or node.get("containJewelSocket"):
        # Jewel sockets auto-slot realistic 4-mod PoE2 Rare Jewels inside Headless PoB2!
        val += 11.5
    return val


def _asc_node_meta_for(game_data: GameData, nid: int, asc_name: str) -> dict[str, Any]:
    """Return node metadata with switchOptions overlaid for replacement ascendancies (e.g. Abyssal Lich)."""
    node = game_data.nodes.get(nid, {})
    sw = node.get("switchOptions")
    if isinstance(sw, dict) and asc_name in sw:
        opt = sw[asc_name]
        merged = dict(node)
        if opt.get("name"):
            merged["name"] = opt["name"]
        if opt.get("stats"):
            merged["stats"] = opt["stats"]
        if opt.get("isNotable") is not None:
            merged["isNotable"] = bool(opt["isNotable"])
        return merged
    return node


# Master at Arms Warband notables behind Lessons in War (635): prevent illegally mixing Warbands
_MAA_WARBAND_BY_NODE: dict[int, tuple[str, int]] = {
    15234: ("redblade", 19007),
    52449: ("redblade", 19007),
    15479: ("redblade", 19007),
    29066: ("redblade", 19007),
    38214: ("mutewind", 19993),
    26959: ("mutewind", 19993),
    40578: ("mutewind", 19993),
    54987: ("mutewind", 19993),
    62321: ("brinerot", 20051),
    2349: ("brinerot", 20051),
    5252: ("brinerot", 20051),
    9029: ("brinerot", 20051),
}


def _asc_point_cost(game_data: GameData, nids: list[int] | set[int]) -> int:
    """PoE2 isMultipleChoiceOption and isFreeAllocate nodes cost 0 ascendancy points (matching PoB2 CountAllocNodes)."""
    total = 0
    for x in nids:
        nd = game_data.nodes.get(x, {})
        if nd.get("isMultipleChoiceOption") or nd.get("isFreeAllocate"):
            continue
        total += 1
    return total


def _single_choice_asc_parent(game_data: GameData, g: nx.Graph, nid: int) -> int | None:
    """Return the mutually-exclusive parent node ID if `nid` is a 1-pick child (MultipleChoiceOption or Master at Arms Weapon Mastery)."""
    nd = game_data.nodes.get(nid, {})
    if nd.get("isMultipleChoiceOption"):
        for nb in g.neighbors(nid):
            if game_data.nodes.get(nb, {}).get("isMultipleChoice"):
                return int(nb)
    if nd.get("isFreeAllocate") and str(nd.get("name", "")).lower().startswith("weapon mastery:"):
        for nb in g.neighbors(nid):
            if "manifold master" in str(game_data.nodes.get(nb, {}).get("name", "")).lower():
                return int(nb)
    return None


def _violates_asc_exclusivity(
    game_data: GameData,
    g: nx.Graph,
    existing_nodes: set[int] | list[int],
    new_nodes: list[int],
) -> bool:
    """Block >1 MultipleChoiceOption per parent, >1 Master at Arms Weapon Mastery on Set 1, or mixed Lessons in War Warbands."""
    used_parents: set[int] = set()
    used_warbands: set[str] = set()
    for nid in existing_nodes:
        p = _single_choice_asc_parent(game_data, g, nid)
        if p is not None:
            used_parents.add(p)
        wb = _MAA_WARBAND_BY_NODE.get(nid)
        if wb is not None:
            used_warbands.add(wb[0])
    batch_parents: set[int] = set()
    combined_set: set[int] = set(existing_nodes) | set(new_nodes)
    for nid in new_nodes:
        uc = game_data.nodes.get(nid, {}).get("unlockConstraint")
        if isinstance(uc, dict):
            req_nodes = uc.get("nodes") or []
            if any(int(r) not in combined_set for r in req_nodes):
                return True
        p = _single_choice_asc_parent(game_data, g, nid)
        if p is not None:
            if p in used_parents or p in batch_parents:
                return True
            batch_parents.add(p)
        wb = _MAA_WARBAND_BY_NODE.get(nid)
        if wb is not None:
            if used_warbands and wb[0] not in used_warbands:
                return True
            used_warbands.add(wb[0])
    return False


def _asc_candidate_targets(game_data: GameData, asc: AscendancyInfo) -> list[int]:
    """Return all notable & multiple-choice option target node IDs in this ascendancy graph."""
    g = game_data.ascendancy_graphs.get(asc.name)
    if g is None:
        return []
    targets: list[int] = []
    for nid in g.nodes:
        if nid == asc.start_node_id:
            continue
        meta = _asc_node_meta_for(game_data, nid, asc.name)
        if meta.get("isMultipleChoice"):
            continue
        stats_low = " ".join(str(s) for s in (meta.get("stats") or [])).lower()
        if "select a warband to reveal new passive skills" in stats_low:
            continue
        if meta.get("isNotable") or meta.get("isMultipleChoiceOption"):
            targets.append(nid)
    return targets


def _asc_granted_skill_weapon_compatible(
    game_data: GameData,
    node_meta: dict[str, Any],
    weapon_type: str = "",
    main_gem: GemInfo | None = None,
) -> bool:
    """Return False when an Ascendancy node grants a weapon-restricted skill incompatible with the build's weapon."""
    import re
    from poe2_engine.verifier import _normalize_weapon_classes

    stats = node_meta.get("stats") or ()
    if not stats:
        return True
    w_classes: set[str] = _normalize_weapon_classes(weapon_type)
    if not w_classes and main_gem is not None and main_gem.weapon_types:
        for wt in main_gem.weapon_types:
            w_classes |= _normalize_weapon_classes(wt)
    if not w_classes:
        return True
    for ln in stats:
        m = re.search(r"Grants Skill:\s*(.+)$", str(ln).strip(), re.I)
        if not m:
            continue
        gname = m.group(1).strip()
        ggem = game_data.gems_by_name.get(gname)
        if ggem and ggem.weapon_types:
            if not (set(ggem.weapon_types) & w_classes):
                return False
    return True


def choose_ascendancy_nodes(
    game_data: GameData,
    asc: AscendancyInfo,
    max_points: int,
    keywords: list[tuple[str, float]],
    required_node_id: int | None = None,
    exclude_phrases: tuple[str, ...] = (),
    weapon_type: str = "",
    main_gem: GemInfo | None = None,
) -> list[int]:
    """Pick a valid connected subgraph of up to `max_points` inside the ascendancy tree.

    Properly treats PoE2 `isMultipleChoice` + `isMultipleChoiceOption` as an atomic 1-point pair
    (option child costs 0 ascendancy points) and overlays `switchOptions` for replacement ascendancies.
    """
    if max_points <= 0 or not asc.start_node_id or asc.name not in game_data.ascendancy_graphs:
        return []
    g = game_data.ascendancy_graphs[asc.name]
    root = asc.start_node_id
    if root not in g:
        return []

    allocated: set[int] = {root}
    chosen: list[int] = []

    def _add_path(nodes_to_add: list[int]) -> None:
        for nid in nodes_to_add:
            if nid not in allocated and nid != root:
                allocated.add(nid)
                chosen.append(nid)

    if required_node_id is not None and required_node_id in g and nx.has_path(g, root, required_node_id):
        req_path = [n for n in nx.shortest_path(g, root, required_node_id) if n != root]
        if _asc_point_cost(game_data, req_path) <= max_points:
            _add_path(req_path)

    notable_targets = _asc_candidate_targets(game_data, asc)
    for _guard in range(max_points + 4):
        cur_pts = _asc_point_cost(game_data, chosen)
        best_path: list[int] | None = None
        best_val = -1.0

        # Always target Ascendancy Notables / Multiple-Choice Options first so we NEVER waste 2 points
        # on orphan 1-point small travel stubs while a full notable branch fits!
        for candidate_set in (notable_targets, list(g.nodes)):
            for nid in candidate_set:
                if nid in allocated or nid == root:
                    continue
                meta = _asc_node_meta_for(game_data, nid, asc.name)
                if meta.get("isMultipleChoice"):
                    continue
                stats_low = " ".join(str(s) for s in (meta.get("stats") or [])).lower()
                if "select a warband to reveal new passive skills" in stats_low:
                    continue
                try:
                    paths = [nx.shortest_path(g, src, nid) for src in allocated if nx.has_path(g, src, nid)]
                except Exception:
                    continue
                if not paths:
                    continue
                path = min(paths, key=len)
                new_nodes = [x for x in path if x not in allocated]
                if not new_nodes:
                    continue
                add_cost = _asc_point_cost(game_data, new_nodes)
                if cur_pts + add_cost > max_points:
                    continue
                if cur_pts >= max_points and add_cost > 0:
                    continue
                if _violates_asc_exclusivity(game_data, g, allocated, new_nodes):
                    continue
                path_val = 0.0
                for x in new_nodes:
                    xmeta = _asc_node_meta_for(game_data, x, asc.name)
                    xstats = " ".join(xmeta.get("stats", [])).lower()
                    if not _asc_granted_skill_weapon_compatible(game_data, xmeta, weapon_type=weapon_type, main_gem=main_gem):
                        path_val -= 25.0
                    elif exclude_phrases and any(ph in xstats for ph in exclude_phrases):
                        path_val -= 8.0
                    else:
                        path_val += score_node_relevance(xmeta, keywords, exclude_phrases)
                        path_val += 4.0 if (xmeta.get("isNotable") or xmeta.get("isMultipleChoiceOption")) else 0.5
                eff = path_val / max(1, add_cost)
                if eff > best_val:
                    best_val = eff
                    best_path = new_nodes
            if best_path:
                break

        if not best_path:
            break
        _add_path(best_path)

    return chosen


def optimize_ascendancy_nodes_live(
    game_data: GameData,
    asc: AscendancyInfo,
    max_points: int,
    main_nodes: list[int],
    attr_choices: dict[str, int],
    init_asc: list[int],
    eval_fn: Any,
    required_node_id: int | None = None,
    main_gem: GemInfo | None = None,
    keywords: list[tuple[str, float]] | None = None,
    offense_profile: str = "",
    defense_profile: str = "",
    has_shield: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    weapon_type: str = "",
    locked_asc_nodes: list[int] | None = None,
) -> tuple[list[int], EvaluationResult, BuildScore, float]:
    """Live PoB2-evaluated greedy ascendancy branch selection.

    Always spends ALL reachable ascendancy points (up to `max_points`), properly values Spirit-scaling
    minion notables (e.g. Infernalist `Beidat's Will`, `Loyal Hellhound`), and avoids zero-value or
    archetype-mismatched notables when stronger branches exist.
    """
    best_asc = list(init_asc)
    best_ev, best_sc, best_obj = eval_fn(main_nodes, best_asc, attr_choices)
    if max_points <= 0 or not asc.start_node_id or asc.name not in game_data.ascendancy_graphs:
        return best_asc, best_ev, best_sc, best_obj

    g = game_data.ascendancy_graphs[asc.name]
    root = asc.start_node_id
    if root not in g:
        return best_asc, best_ev, best_sc, best_obj

    targets = _asc_candidate_targets(game_data, asc)
    if not targets:
        return best_asc, best_ev, best_sc, best_obj

    main_tags = set(main_gem.tags) if main_gem is not None else set()
    is_minion = ("minion" in main_tags) or (offense_profile == "minion_spirit")
    is_spirit_minion = is_minion and main_gem is not None and main_gem.spirit_cost > 0
    is_spell = ("spell" in main_tags) and ("attack" not in main_tags)
    is_totem = "totem" in main_tags
    is_dot_only_asc = offense_profile in ("chaos_dot", "bleed", "ignite", "poison")
    kw_list = list(keywords or ())

    def _asc_branch_bonus(
        new_nodes: list[int],
        cur_ev: EvaluationResult,
        ev_t: EvaluationResult,
    ) -> float:
        """Physics-exact & archetype bonus for unmodeled/deferred ascendancy effects (e.g. Minion Spirit)."""
        bonus = 0.0
        # 1. Spirit-costing Minions: main_count is fixed during tree_fast eval, so +Spirit doesn't yet
        #    spawn extra minions! Credit +Spirit proportionally to the extra army DPS it unlocks.
        if is_spirit_minion and cur_ev.ok and ev_t.ok:
            delta_spirit = ev_t.stats.spirit - cur_ev.stats.spirit
            if delta_spirit > 5.0:
                base_sp = max(100.0, cur_ev.stats.spirit)
                # +25% Spirit -> ~+25% MORE minions -> strong real DPS multiplier
                bonus += 42.0 * math.log10(1.0 + delta_spirit / base_sp)
            elif delta_spirit < -5.0:
                base_sp = max(100.0, cur_ev.stats.spirit)
                bonus -= 35.0 * math.log10(1.0 + abs(delta_spirit) / base_sp)

        # 2. Check node texts for minion-specific value vs zero-value archetype mismatches
        zero_live_impact = (
            cur_ev.ok
            and ev_t.ok
            and abs(ev_t.stats.effective_dps - cur_ev.stats.effective_dps) < 1.0
            and abs(ev_t.stats.total_ehp - cur_ev.stats.total_ehp) < 1.0
            and abs(ev_t.stats.phys_max_hit - cur_ev.stats.phys_max_hit) < 1.0
            and abs(ev_t.stats.spirit - cur_ev.stats.spirit) < 1.0
        )
        asc_low = asc.name.strip().lower()
        main_name_low = main_gem.name.strip().lower() if main_gem is not None else ""
        branch_names_low = {
            str(_asc_node_meta_for(game_data, x, asc.name).get("name", "")).lower()
            for x in new_nodes
        }
        kw_score = 0.0
        for nid in new_nodes:
            meta = _asc_node_meta_for(game_data, nid, asc.name)
            nlow = str(meta.get("name", "")).lower()
            txt = " ".join(meta.get("stats", [])).lower()
            if not _asc_granted_skill_weapon_compatible(game_data, meta, weapon_type=weapon_type, main_gem=main_gem):
                bonus -= 25.0
            if kw_list:
                kw_score += score_node_relevance(meta, kw_list)
            if defense_profile in ("ci_es", "ci_evasion_es") and any(
                k in nlow for k in ("beidat's will", "beidat's hand", "beidat's gaze")
            ):
                # CI has 1 Max Life, so reserving 33% of Life yields 0 Spirit/ES/Mana.
                bonus -= 25.0
            if is_minion:
                if ("infernal hound" in txt or "hellhound" in nlow) and main_name_low == "summon infernal hound":
                    bonus += 3.2
                if (
                    defense_profile not in ("ci_es", "ci_evasion_es")
                    and ("beidat's will" in nlow or ("maximum spirit" in txt and "maximum life" in txt))
                ):
                    bonus += 2.5
                if "minion" in txt or "allies in your presence" in txt:
                    if zero_live_impact:
                        bonus += 1.2
                # Penalize strictly non-minion player-only notables on minion builds
                if zero_live_impact and any(
                    bad in txt or bad in nlow
                    for bad in (
                        "grinning immolation",
                        "50% more critical damage bonus",
                        "cascadable spells",
                        "repeatable spells",
                        "elemental archon",
                        "demon form",
                        "pyromantic pact",
                        "temporal rift",
                    )
                ):
                    bonus -= 2.5
            elif not is_spell and zero_live_impact:
                if any(bad in txt for bad in ("cascadable spells", "repeatable spells", "for spells", "cast a spell")):
                    bonus -= 1.5

            # Legacy 0.4/0.5 Infernal Flame nodes replace Maximum Mana with Infernal Flame:
            # strictly anti-synergistic with Mind Over Matter and high-%-mana Archmage / Mana Tempest shells.
            # PoE2 1.0 Pyromantic Pact keeps Maximum Mana and scales extra Fire damage off Mana — do NOT penalize it!
            if "infernal flame" in txt:
                if cur_ev.ok:
                    st_cur = cur_ev.stats
                    has_archmage_like_cost = st_cur.mana > 200.0 and st_cur.mana_cost >= max(95.0, st_cur.mana * 0.055)
                    if st_cur.mind_over_matter_pct > 0.0 or has_archmage_like_cost:
                        bonus -= 22.0

            # Witchhunter: value Obsessive Rituals + Ceremonial Ablution Sorcery Ward pair for Armour/Evasion builds;
            # penalize Obsessive Rituals on pure-ES shells where Armour+Evasion ~ 0.
            if asc_low == "witchhunter":
                if "ceremonial ablution" in nlow and defense_profile not in ("es_hybrid", "ci_es"):
                    if cur_ev.ok and ev_t.ok and ev_t.stats.phys_max_hit > cur_ev.stats.phys_max_hit * 1.15:
                        bonus += 3.5
                    else:
                        bonus += 2.0
                elif "obsessive rituals" in nlow and defense_profile in ("es_hybrid", "ci_es"):
                    bonus -= 4.0

            # Amazon: Stalking Panther doubles Evasion from Helmet/Gloves/Boots — dead on pure-ES shells where Evasion ~ 0.
            if asc_low == "amazon":
                if "stalking panther" in nlow and defense_profile in ("es_hybrid", "ci_es"):
                    if not (cur_ev.ok and cur_ev.stats.evasion >= 600.0):
                        bonus -= 12.0

            # Spirit Walker: reward The Natural Order + The Mórrigan's Balance on Tamed Companion;
            # penalize dead Companion/Idol/Tame Beast notables on non-companion builds.
            if asc_low == "spirit walker":
                is_companion_sw = main_name_low in ("tamed companion", "tame beast") or "companion" in main_tags
                if is_companion_sw:
                    if "the natural order" in nlow:
                        bonus += 18.0
                    elif "mórrigan" in nlow or "morrigan" in nlow:
                        bonus += 14.0
                    elif "wild protector" in nlow:
                        bonus += 5.0
                    elif "idolatry" in nlow:
                        bonus += 4.0
                    elif "catha's guidance" in nlow or "vivid stampede" in nlow or "primal bounty" in nlow:
                        bonus -= 4.0
                elif not is_minion:
                    if "idolatry" in nlow:
                        bonus -= 18.0
                    elif "the natural order" in nlow:
                        bonus -= 12.0
                    elif "catha's balance" in nlow:
                        bonus -= 8.0
                    elif any(
                        good in nlow
                        for good in ("mhacha's gift", "primal bounty", "vivid stampede", "mórrigan", "morrigan", "sacred unity")
                    ):
                        bonus += 2.0

            # Oracle: strongly penalize dead totem notable Unnamed Heartwood on non-totem builds (e.g. Oil Barrage),
            # while crediting +1 totem on actual Totem builds (Spell Totem); weight Forced Outcome, Unseen Path,
            # Entwined Realities, and Converging Paths (Moment of Vulnerability) over Fateful Vision / standalone Lesser Harm.
            if asc_low == "oracle":
                if "unnamed heartwood" in nlow:
                    bonus += 9.0 if is_totem else -24.0
                elif "forced outcome" in nlow:
                    bonus += -10.0 if is_minion else (5.0 if not is_dot_only_asc else -4.0)
                elif "the unseen path" in nlow:
                    bonus += 8.0 if is_minion else 4.0
                elif "entwined realities" in nlow:
                    bonus += 3.0
                elif "converging paths" in nlow or "moment of vulnerability" in txt:
                    bonus += 3.0
                elif "fateful vision" in nlow:
                    bonus -= 4.0
                elif "the lesser harm" in nlow:
                    bonus += 2.5 if is_minion else (0.0 if "forced outcome" in branch_names_low else -2.0)
                elif "harmony within" in nlow and (defense_profile in ("ci_es", "ci_evasion_es") or (not is_spell and not is_minion)):
                    bonus -= 8.0

            if asc_low == "shaman":
                if "sacred flow" in nlow:
                    bonus += 8.0 if is_minion else 2.5
                elif "wisdom of the maji" in nlow:
                    bonus += 4.5 if is_minion else 3.0
                elif "reactive growth" in nlow:
                    bonus += 3.0
                elif "avatar of evolution" in nlow:
                    bonus += 2.5
                elif ("furious wellspring" in nlow or "druidic champion" in nlow) and is_minion:
                    bonus -= 12.0
                elif "turning of the seasons" in nlow and is_minion:
                    bonus += 2.0

            # Pathfinder: strongly value Overwhelming Toxicity (2x max Poison stacks!) & Contagious Contamination on
            # Poison builds, value Sustainable Practices on Evasion shells, and penalize dead Concoction options.
            if asc_low == "pathfinder":
                is_poison_pf = (
                    offense_profile == "poison"
                    or "poison" in main_tags
                    or main_name_low in ("poisonburst arrow", "gas arrow", "toxic growth")
                )
                if "overwhelming toxicity" in nlow and is_poison_pf:
                    bonus += 14.0
                elif "contagious contamination" in nlow and is_poison_pf:
                    bonus += 8.0
                elif "concoction" in nlow and "concoction" not in main_name_low:
                    bonus -= 12.0
                elif "sustainable practices" in nlow and defense_profile in ("evasion_es", "ci_evasion_es", "life_evasion"):
                    bonus += 3.5
                elif "traveller's wisdom" in nlow:
                    bonus += 2.5
                elif "relentless pursuit" in nlow or "running assault" in nlow:
                    bonus += 2.0

            # Gemling Legionnaire: credit Implanted Gems (+2 to Level of matching-attribute skills),
            # Advanced Thaumaturgy (alt quality bonus, e.g. Incendiary Shot extra pellets!), and Integrated Efficiency
            if asc_low == "gemling legionnaire" and main_gem is not None:
                if (
                    ("motoric implants" in nlow and main_gem.req_dex > 0)
                    or ("bolstering implants" in nlow and main_gem.req_str > 0)
                    or ("neurological implants" in nlow and main_gem.req_int > 0)
                    or "implanted gems" in nlow
                ):
                    bonus += 5.5
                elif "advanced thaumaturgy" in nlow:
                    bonus += 8.0 if main_name_low == "incendiary shot" else 4.5
                elif "integrated efficiency" in nlow:
                    bonus += 5.0

            # Do not reward unmeasured Purple Flame pickup in the search prior.
            if asc_low == "acolyte of chayula" and not is_minion:
                if "chayula's gift" in nlow and zero_live_impact:
                    bonus += 4.5
                elif "sap of nightmares" in nlow and zero_live_impact and "attack" in main_tags and offense_profile != "chaos_dot":
                    bonus += 4.0

            # Deadeye: credit Gathering Winds (Tailwind enabled post-tree!), Endless Munitions (+1 proj), and Mirage Deadeye!
            if asc_low == "deadeye" and not is_minion:
                if "gathering winds" in nlow:
                    bonus += 10.5
                elif "endless munitions" in nlow and ("projectile" in main_tags or "bow" in main_tags):
                    bonus += 7.5
                elif "mirage deadeye" in nlow and ("bow" in main_tags or "projectile" in main_tags):
                    bonus += 6.0
                elif "avidity" in nlow and ("frenzy" in (main_gem.description or "").lower() or main_name_low in ("ice shot", "lightning arrow", "spiral volley")):
                    bonus += 4.0

            # Master at Arms: credit Weapon Mastery: Ruin (Melee Splash), Conviction (Lucky Phys), Determination, Pinpoint, Manifold Master, Traditions of Combat!
            if asc_low == "master at arms" and not is_minion:
                need_gb_asc = bool(giants_blood_shield or (dual_wield and weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")))
                if "weapon mastery: ruin" in nlow and zero_live_impact and ("strike" in main_tags or "melee" in main_tags):
                    bonus += 9.5
                elif "weapon mastery: conviction" in nlow and zero_live_impact and ("attack" in main_tags or "physical" in main_tags):
                    bonus += 8.5 if offense_profile == "bleed" else 8.0
                elif "manifold master" in nlow and "attack" in main_tags:
                    bonus += 9.0 if need_gb_asc else 5.5
                elif "traditions of combat" in nlow and "attack" in main_tags:
                    bonus += 8.0 if (need_gb_asc or offense_profile == "bleed") else 4.0
                elif "vaal artefacts" in nlow and "attack" in main_tags:
                    bonus += 10.0 if (need_gb_asc or offense_profile == "bleed") else 5.5
                elif "karui artefacts" in nlow and "attack" in main_tags and defense_profile in ("life_armour", "life_evasion"):
                    bonus += 7.5 if not need_gb_asc else 5.0

            # Stormweaver: credit Refracted Infusion + Storm's Recollection for Infusion spells (Ice Nova / Frost Wall / Comet / Arc)!
            if asc_low == "stormweaver" and is_spell and not is_minion:
                if "refracted infusion" in nlow:
                    bonus += 9.5 if main_name_low in ("ice nova", "frost wall", "comet", "arc", "spark", "firestorm") else 5.0
                elif "storm's recollection" in nlow:
                    bonus += 7.5 if main_name_low in ("ice nova", "frost wall", "comet", "arc", "spark", "firestorm") else 4.0

            # Smith of Kitava: modest tie-breaker for Smith's Masterwork Normal-Chest defensive core
            # (keeps Coal Stoker / Tantalum Alloy competitive via live PoB2 scoring without hardcoding Living Weapon).
            if asc_low == "smith of kitava" and defense_profile == "life_armour":
                if "smith's masterwork" in nlow:
                    bonus += 5.0
                elif "heatproofing" in nlow:
                    bonus += 4.0
                elif "flowing metal" in nlow or "dedication to kitava" in nlow:
                    bonus += 3.5
                elif "kitavan engraving" in nlow:
                    bonus += 3.0
                elif "internal layer" in nlow or "molten symbol" in nlow or "forged in flame" in nlow:
                    bonus += 2.5
                elif "support straps" in nlow or "leather bindings" in nlow:
                    bonus += 2.5

            # Blood Mage: value Blood Barbs for Bleed/slow Ele attacks, AND value Crimson Power + Grasping Wounds
            # + Sunder the Flesh + Gore Spike cleanly for Blood Mage crit spells (Bone Cage, Spark, Comet)!
            if asc_low == "blood mage":
                if "blood barbs" in nlow:
                    if offense_profile == "bleed":
                        bonus += 14.0
                    elif (
                        main_gem is not None
                        and "attack" in main_tags
                        and any(t in main_tags for t in ("lightning", "fire", "cold"))
                        and ("channelling" in main_tags or "slam" in main_tags or main_name_low in ("plasma blast", "snipe", "supercharged slam", "falling thunder"))
                    ):
                        bonus += 4.5
                elif is_spell and not is_dot_only_asc:
                    if "crimson power" in nlow:
                        bonus += 8.5
                    elif "grasping wounds" in nlow:
                        bonus += 7.5
                    elif "sunder the flesh" in nlow and zero_live_impact:
                        bonus += 7.0
                    elif "gore spike" in nlow and zero_live_impact:
                        bonus += 6.0
                    elif "vitality siphon" in nlow:
                        bonus += 6.0
                    elif "whispers of the flesh" in nlow:
                        bonus -= 2.0
                elif offense_profile != "bleed" and defense_profile in ("es_hybrid", "evasion_es"):
                    if "crimson power" in nlow:
                        bonus += 5.5
                    elif "grasping wounds" in nlow:
                        bonus += 5.0

            # PoE2 1.0 Shadow & Duelist archetype guidance for unparsed notables (ensures human-sensible 8/8 choices)
            if asc_low == "assassin" and zero_live_impact:
                if "marked for death" in nlow and not is_dot_only_asc and not is_minion:
                    bonus += 4.5
                elif "into the shadows" in nlow or "veil of night" in nlow or "elusive shade" in nlow:
                    bonus += 3.5
                elif "dark fortune" in nlow:
                    bonus += 2.5
                elif "first blood" in nlow and "attack" in main_tags:
                    bonus += 3.0
                elif "prospero's blade" in nlow:
                    bonus -= 3.5
            elif asc_low == "infiltrator" and zero_live_impact:
                if "leave no trace" in nlow:
                    bonus += 4.0 if ("fire" in main_tags or "detonator" in main_tags or "trap" in main_tags) else -6.0
                elif "the lord's labyrinth" in nlow:
                    bonus += 4.0 if ("trap" in main_tags or "hazard" in main_tags) else -5.0
                elif "maligaro's workshop" in nlow:
                    bonus += 3.5 if ("attack" in main_tags and not is_minion) else -3.0
                elif "perfect crime" in nlow or "stolen sight" in nlow:
                    bonus += 3.0
            elif asc_low == "knight" and zero_live_impact:
                if "righteous bastion" in nlow:
                    bonus += 4.5 if (has_shield or giants_blood_shield) else -2.0
                elif "honourbound" in nlow or "oathsworn" in nlow:
                    bonus += 3.0 if ("attack" in main_tags or "melee" in main_tags) else 1.0
                elif "esteemed mentor" in nlow:
                    bonus += 3.5 if (is_minion or "melee" in main_tags) else 0.5

            # Amazon: credit Open Weakness notables (Predatory Instinct + In for the Kill)
            # whose config toggle (`conditionEnemyHasOpenWeakness`) is enabled post-tree by infer_earned_config.
            # Skip Mystic Harvest (life leech) bonus on CI shells where Life is 1.
            if asc_low == "amazon" and "attack" in main_tags:
                if "predatory instinct" in nlow:
                    bonus += 5.0
                elif "in for the kill" in nlow:
                    bonus += 4.0
                elif (
                    "mystic harvest" in nlow
                    and defense_profile not in ("ci_es", "ci_evasion_es")
                    and (offense_profile == "elemental_hit" or any(t in main_tags for t in ("lightning", "cold", "fire")))
                ):
                    bonus += 2.5

            # Lich / Abyssal Lich: strongly value Crystalline Phylactery (100% Jewel Effect -> 2.34x Minion Crit / Caster Jewel synergy!)
            # alongside Necromantic Conduit, Soulless Form, and Eternal Life on ES/CI shells.
            if asc_low in ("lich", "abyssal lich"):
                is_es_shell = defense_profile in ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es", "")
                if "crystalline phylactery" in nlow:
                    if is_es_shell and (is_minion or is_spell):
                        bonus += 10.5
                    elif is_es_shell:
                        bonus += 6.5
                    else:
                        bonus += 2.0
                elif "necromantic conduit" in nlow:
                    bonus += 6.5 if is_minion else 3.0
                elif "umbral well" in nlow and is_minion:
                    bonus -= 18.0
                elif "eternal life" in nlow and defense_profile in ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es"):
                    bonus += 5.5
                elif "soulless form" in nlow:
                    if defense_profile in ("ci_es", "ci_evasion_es"):
                        bonus -= 14.0
                    else:
                        bonus += 4.0 if is_es_shell else 2.5
                elif "blackened heart" in nlow and is_minion:
                    bonus += 2.5
                elif is_minion and ("eldritch empowerment" in nlow or "price of power" in nlow):
                    bonus -= 6.0

            # Data-driven Power Charge consumer de-confliction (e.g. Lich / Abyssal Lich "Price of Power",
            # "Steward of Kulemak"): penalize when main skill is minion, already consumes Power Charges,
            # OR the build lacks a verified Power Charge supply (`comet_charged_payoffs` closed in Official mode).
            stats_txt_low = " ".join(str(s) for s in (meta.get("stats") or ())).lower()
            if (
                "consume a power charge" in stats_txt_low
                or "consumes a power charge" in stats_txt_low
                or "price of power" in nlow
                or "steward of kulemak" in nlow
            ):
                from .official_credit import allowed as _oc_pc_allowed

                main_desc_low = (main_gem.description or "").lower()
                has_verified_pc_supply = _oc_pc_allowed(
                    "comet_charged_payoffs", "", actor=nlow, action=main_name_low, source="tree_optimizer",
                )
                if (
                    is_minion
                    or ("consume" in main_desc_low and "power charge" in main_desc_low)
                    or main_name_low in ("falling thunder", "flicker strike", "bonestorm", "oil barrage", "spell totem")
                    or not has_verified_pc_supply
                ):
                    bonus -= 22.0

            # Warbringer: strongly value Warcaller's Bellow (Ignore Warcry Cooldowns!) + Turtle Charm + Renly's Training
            # for Fortifying Cry / Shield Wall / Giant's Blood Shield AWT, and Answered Call for Totems.
            if asc_low == "warbringer":
                is_warcry_wb = "warcry" in main_tags or main_name_low in ("fortifying cry", "seismic cry")
                is_shield_wb = (
                    has_shield
                    or giants_blood_shield
                    or "shield" in main_tags
                    or main_name_low in ("fortifying cry", "shield wall", "resonating shield", "shield charge")
                )
                if "warcaller's bellow" in nlow:
                    if is_warcry_wb:
                        bonus += 15.0
                    elif main_name_low == "shield wall":
                        bonus += 2.5
                elif "turtle charm" in nlow:
                    bonus += 10.5 if is_shield_wb else -10.0
                elif "renly's training" in nlow:
                    bonus += 7.0 if is_shield_wb else -8.0
                elif "answered call" in nlow:
                    bonus += 12.0 if is_totem else -12.0
                elif "wooden wall" in nlow:
                    bonus += 4.0 if is_totem else -12.0
                elif "jade heritage" in nlow and (is_warcry_wb or is_shield_wb or defense_profile == "life_armour"):
                    bonus += 4.5
                elif "imploding impacts" in nlow and not is_dot_only_asc:
                    bonus += 4.0
                elif "anvil's weight" in nlow and not is_dot_only_asc:
                    bonus += 2.5

        if zero_live_impact:
            # Prefer nodes with genuine keyword/utility synergy over truly dead 0%-impact notables
            bonus += 0.12 * min(12.0, kw_score) - (0.35 if kw_score <= 0.1 else 0.0)
        else:
            bonus += 0.02 * min(10.0, kw_score)
        return bonus

    allocated: set[int] = {root}
    chosen: list[int] = []

    def _add(nodes_to_add: list[int]) -> None:
        for nid in nodes_to_add:
            if nid not in allocated and nid != root:
                allocated.add(nid)
                chosen.append(nid)

    locked_asc_set: set[int] = set()
    if locked_asc_nodes:
        # Preserve already-allocated ascendancy nodes (e.g. extending a Lv 56 character's 4 asc pts -> 8)
        # via BFS from ascendancy start so input order never drops connected nodes.
        allowed_lock = {root} | {int(n) for n in locked_asc_nodes if int(n) in g}
        sub_lock = g.subgraph(allowed_lock)
        if root in sub_lock:
            q_lock = [root]
            seen_lock = {root}
            lock_ordered: list[int] = []
            while q_lock:
                u_l = q_lock.pop(0)
                for v_l in sub_lock.neighbors(u_l):
                    if v_l not in seen_lock:
                        seen_lock.add(v_l)
                        lock_ordered.append(v_l)
                        q_lock.append(v_l)
            if _asc_point_cost(game_data, lock_ordered) <= max_points:
                _add(lock_ordered)
                locked_asc_set = set(lock_ordered)

    if required_node_id is not None and required_node_id in g and nx.has_path(g, root, required_node_id):
        req_path = [n for n in nx.shortest_path(g, root, required_node_id) if n != root]
        if _asc_point_cost(game_data, chosen + [n for n in req_path if n not in allocated]) <= max_points:
            _add(req_path)

    for _step in range(max_points + 4):
        cur_pts = _asc_point_cost(game_data, chosen)
        cand_branches: list[tuple[int, list[int]]] = []
        seen_branch_sets: set[frozenset[int]] = set()
        for tid in targets:
            if tid in allocated:
                continue
            try:
                paths = [nx.shortest_path(g, src, tid) for src in allocated if nx.has_path(g, src, tid)]
            except Exception:
                continue
            if not paths:
                continue
            path = min(paths, key=len)
            new_nodes = [x for x in path if x not in allocated]
            if not new_nodes:
                continue
            add_cost = _asc_point_cost(game_data, new_nodes)
            if cur_pts + add_cost > max_points:
                continue
            if cur_pts >= max_points and add_cost > 0:
                continue
            if _violates_asc_exclusivity(game_data, g, allocated, new_nodes):
                continue
            key = frozenset(new_nodes)
            if key not in seen_branch_sets:
                seen_branch_sets.add(key)
                cand_branches.append((add_cost, new_nodes))

        # Also include 1-point small ascendancy nodes if only 1 point remains and no notable fits
        if not cand_branches and cur_pts < max_points:
            for nid in g.nodes:
                if nid in allocated or nid == root:
                    continue
                meta = _asc_node_meta_for(game_data, nid, asc.name)
                if meta.get("isMultipleChoice"):
                    continue
                if any(nb in allocated for nb in g.neighbors(nid)):
                    add_cost = _asc_point_cost(game_data, [nid])
                    if 0 < add_cost <= (max_points - cur_pts):
                        cand_branches.append((add_cost, [nid]))

        if not cand_branches:
            break
        # Include 2-pt Tier-1, 4-pt Tier-2, AND 5-pt Blood Mage Tier-2 branches from root!
        short_b = [b for b in cand_branches if b[0] <= 5]
        eval_pool = (short_b if short_b else cand_branches)[:24]

        cur_ev, cur_sc, cur_obj = eval_fn(main_nodes, chosen, attr_choices)
        best_round_branch: list[int] | None = None
        best_round_gain_per_pt = -1e9
        best_round_res: tuple[EvaluationResult, BuildScore, float] | None = None
        for add_cost, new_nodes in eval_pool:
            trial = chosen + new_nodes
            ev_t, sc_t, obj_t = eval_fn(main_nodes, trial, attr_choices)
            adj_gain = (obj_t - cur_obj) + _asc_branch_bonus(new_nodes, cur_ev, ev_t)
            gain_per_pt = adj_gain / max(1, add_cost)
            if gain_per_pt > best_round_gain_per_pt:
                best_round_gain_per_pt = gain_per_pt
                best_round_branch = new_nodes
                best_round_res = (ev_t, sc_t, obj_t)

        if best_round_branch is None:
            break
        _add(best_round_branch)

    # Always prefer the full-point greedy allocation (spending all reachable ascendancy points)
    # over a partially spent tree, and compare against init_asc (also full-point) using live + spirit bonus!
    if chosen and _asc_point_cost(game_data, chosen) > 0:
        ev_f, sc_f, obj_f = eval_fn(main_nodes, chosen, attr_choices)
        init_pts = _asc_point_cost(game_data, best_asc)
        chosen_pts = _asc_point_cost(game_data, chosen)
        # Apply Spirit-minion & archetype notable parity when comparing full-point chosen vs init_asc
        bonus_diff = 0.0
        if is_spirit_minion and best_ev.ok and ev_f.ok:
            sp_diff = ev_f.stats.spirit - best_ev.stats.spirit
            if abs(sp_diff) > 5.0:
                base_sp = max(100.0, min(ev_f.stats.spirit, best_ev.stats.spirit))
                sign = 1.0 if sp_diff > 0 else -1.0
                bonus_diff += sign * 42.0 * math.log10(1.0 + abs(sp_diff) / base_sp)

        asc_low_cmp = asc.name.strip().lower()
        main_low_cmp = main_gem.name.strip().lower() if main_gem is not None else ""

        def _asc_notable_count(nids: list[int]) -> int:
            return sum(
                1
                for x in nids
                if _asc_node_meta_for(game_data, x, asc.name).get("isNotable")
                or _asc_node_meta_for(game_data, x, asc.name).get("isMultipleChoiceOption")
            )

        def _static_set_adj(nids: list[int]) -> float:
            adj_v = 0.0
            set_names_low = {
                str(_asc_node_meta_for(game_data, x, asc.name).get("name", "")).lower()
                for x in nids
            }
            for nid in nids:
                meta = _asc_node_meta_for(game_data, nid, asc.name)
                nlow = str(meta.get("name", "")).lower()
                txt = " ".join(meta.get("stats", [])).lower()
                if asc_low_cmp == "spirit walker":
                    is_companion_sw_c = main_low_cmp in ("tamed companion", "tame beast") or "companion" in main_tags
                    if is_companion_sw_c:
                        if "the natural order" in nlow:
                            adj_v += 18.0
                        elif "mórrigan" in nlow or "morrigan" in nlow:
                            adj_v += 14.0
                        elif "wild protector" in nlow:
                            adj_v += 5.0
                        elif "idolatry" in nlow:
                            adj_v += 4.0
                        elif "catha's guidance" in nlow or "vivid stampede" in nlow or "primal bounty" in nlow:
                            adj_v -= 4.0
                    elif not is_minion:
                        if "idolatry" in nlow:
                            adj_v -= 18.0
                        elif "the natural order" in nlow:
                            adj_v -= 12.0
                        elif "catha's balance" in nlow:
                            adj_v -= 8.0
                        elif any(g_k in nlow for g_k in ("mhacha's gift", "primal bounty", "vivid stampede", "mórrigan", "morrigan", "sacred unity")):
                            adj_v += 2.0
                elif asc_low_cmp == "acolyte of chayula" and not is_minion:
                    if "chayula's gift" in nlow:
                        adj_v += 4.5
                    elif "sap of nightmares" in nlow and "attack" in main_tags:
                        adj_v += 4.0
                elif asc_low_cmp == "deadeye" and not is_minion:
                    if "gathering winds" in nlow:
                        adj_v += 10.5
                    elif "endless munitions" in nlow and ("projectile" in main_tags or "bow" in main_tags):
                        adj_v += 7.5
                    elif "mirage deadeye" in nlow and ("bow" in main_tags or "projectile" in main_tags):
                        adj_v += 6.0
                elif asc_low_cmp == "master at arms" and not is_minion:
                    need_gb_cmp = bool(giants_blood_shield or (dual_wield and weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")))
                    if "weapon mastery: ruin" in nlow and ("strike" in main_tags or "melee" in main_tags):
                        adj_v += 9.5
                    elif "weapon mastery: conviction" in nlow and ("attack" in main_tags or "physical" in main_tags):
                        adj_v += 8.5 if offense_profile == "bleed" else 8.0
                    elif "manifold master" in nlow and "attack" in main_tags:
                        adj_v += 9.0 if need_gb_cmp else 5.5
                    elif "traditions of combat" in nlow and "attack" in main_tags:
                        adj_v += 8.0 if (need_gb_cmp or offense_profile == "bleed") else 4.0
                    elif "vaal artefacts" in nlow and "attack" in main_tags:
                        adj_v += 10.0 if (need_gb_cmp or offense_profile == "bleed") else 5.5
                    elif "karui artefacts" in nlow and "attack" in main_tags and defense_profile in ("life_armour", "life_evasion"):
                        adj_v += 7.5 if not need_gb_cmp else 5.0
                elif asc_low_cmp == "stormweaver" and is_spell and not is_minion:
                    if "refracted infusion" in nlow:
                        adj_v += 9.5 if main_low_cmp in ("ice nova", "frost wall", "comet", "arc", "spark", "firestorm") else 5.0
                    elif "storm's recollection" in nlow:
                        adj_v += 7.5 if main_low_cmp in ("ice nova", "frost wall", "comet", "arc", "spark", "firestorm") else 4.0
                elif asc_low_cmp == "gemling legionnaire" and main_gem is not None:
                    if "implanted gems" in nlow or "motoric implants" in nlow or "bolstering implants" in nlow or "neurological implants" in nlow:
                        adj_v += 5.5
                    elif "advanced thaumaturgy" in nlow:
                        adj_v += 8.0 if main_low_cmp == "incendiary shot" else 4.5
                    elif "integrated efficiency" in nlow:
                        adj_v += 5.0
                elif asc_low_cmp == "smith of kitava" and defense_profile == "life_armour":
                    if "smith's masterwork" in nlow:
                        adj_v += 5.0
                    elif "flowing metal" in nlow or "dedication to kitava" in nlow:
                        adj_v += 3.5
                    elif "internal layer" in nlow or "molten symbol" in nlow or "forged in flame" in nlow:
                        adj_v += 2.5
                elif asc_low_cmp == "oracle":
                    if "unnamed heartwood" in nlow:
                        adj_v += 9.0 if is_totem else -24.0
                    elif "forced outcome" in nlow:
                        adj_v += -10.0 if is_minion else (5.0 if not is_dot_only_asc else -4.0)
                    elif "the unseen path" in nlow:
                        adj_v += 8.0 if is_minion else 4.0
                    elif "entwined realities" in nlow:
                        adj_v += 3.0
                    elif "converging paths" in nlow or "moment of vulnerability" in txt:
                        adj_v += 3.0
                    elif "fateful vision" in nlow:
                        adj_v -= 4.0
                    elif "the lesser harm" in nlow:
                        adj_v += 2.5 if is_minion else (0.0 if "forced outcome" in set_names_low else -2.0)
                    elif "harmony within" in nlow and (defense_profile in ("ci_es", "ci_evasion_es") or (not is_spell and not is_minion)):
                        adj_v -= 8.0
                elif asc_low_cmp == "shaman":
                    if "sacred flow" in nlow:
                        adj_v += 8.0 if is_minion else 2.5
                    elif "wisdom of the maji" in nlow:
                        adj_v += 4.5 if is_minion else 3.0
                    elif "reactive growth" in nlow:
                        adj_v += 3.0
                    elif "avatar of evolution" in nlow:
                        adj_v += 2.5
                    elif ("furious wellspring" in nlow or "druidic champion" in nlow) and is_minion:
                        adj_v -= 12.0
                    elif "turning of the seasons" in nlow and is_minion:
                        adj_v += 2.0
                elif asc_low_cmp == "pathfinder":
                    is_poison_pf = (
                        offense_profile == "poison"
                        or "poison" in main_tags
                        or main_low_cmp in ("poisonburst arrow", "gas arrow", "toxic growth")
                    )
                    if "overwhelming toxicity" in nlow and is_poison_pf:
                        adj_v += 14.0
                    elif "contagious contamination" in nlow and is_poison_pf:
                        adj_v += 8.0
                    elif "concoction" in nlow and "concoction" not in main_low_cmp:
                        adj_v -= 12.0
                    elif "sustainable practices" in nlow and defense_profile in ("evasion_es", "ci_evasion_es", "life_evasion"):
                        adj_v += 3.5
                    elif "traveller's wisdom" in nlow:
                        adj_v += 2.5
                    elif "relentless pursuit" in nlow or "running assault" in nlow:
                        adj_v += 2.0
                elif asc_low_cmp == "witchhunter":
                    if "ceremonial ablution" in nlow and defense_profile not in ("es_hybrid", "ci_es"):
                        adj_v += 2.5
                    elif "obsessive rituals" in nlow and defense_profile in ("es_hybrid", "ci_es"):
                        adj_v -= 4.0
                elif asc_low_cmp == "blood mage":
                    if "blood barbs" in nlow:
                        if offense_profile == "bleed":
                            adj_v += 14.0
                        elif (
                            main_gem is not None
                            and "attack" in main_tags
                            and any(t in main_tags for t in ("lightning", "fire", "cold"))
                            and ("channelling" in main_tags or "slam" in main_tags or main_low_cmp in ("plasma blast", "snipe", "supercharged slam", "falling thunder"))
                        ):
                            adj_v += 4.5
                    elif is_spell and not is_dot_only_asc:
                        if "crimson power" in nlow:
                            adj_v += 8.5
                        elif "grasping wounds" in nlow:
                            adj_v += 7.5
                        elif "sunder the flesh" in nlow:
                            adj_v += 7.0
                        elif "gore spike" in nlow:
                            adj_v += 6.0
                        elif "vitality siphon" in nlow:
                            adj_v += 2.5
                        elif "whispers of the flesh" in nlow:
                            adj_v -= 2.0
                    elif offense_profile != "bleed" and defense_profile in ("es_hybrid", "evasion_es"):
                        if "crimson power" in nlow:
                            adj_v += 5.5
                        elif "grasping wounds" in nlow:
                            adj_v += 5.0
                elif asc_low_cmp == "amazon" and "attack" in main_tags:
                    if "predatory instinct" in nlow:
                        adj_v += 5.0
                    elif "in for the kill" in nlow:
                        adj_v += 4.0
                    elif (
                        "mystic harvest" in nlow
                        and defense_profile not in ("ci_es", "ci_evasion_es")
                        and (offense_profile == "elemental_hit" or any(t in main_tags for t in ("lightning", "cold", "fire")))
                    ):
                        adj_v += 2.5
                elif asc_low_cmp in ("lich", "abyssal lich"):
                    is_es_shell = defense_profile in ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es", "")
                    if "crystalline phylactery" in nlow:
                        if is_es_shell and (is_minion or is_spell):
                            adj_v += 10.5
                        elif is_es_shell:
                            adj_v += 6.5
                        else:
                            adj_v += 2.0
                    elif "necromantic conduit" in nlow:
                        adj_v += 6.5 if is_minion else 3.0
                    elif "umbral well" in nlow and is_minion:
                        adj_v -= 18.0
                    elif "eternal life" in nlow and defense_profile in ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es"):
                        adj_v += 5.5
                    elif "soulless form" in nlow:
                        if defense_profile in ("ci_es", "ci_evasion_es"):
                            adj_v -= 14.0
                        else:
                            adj_v += 4.0 if is_es_shell else 2.5
                    elif "blackened heart" in nlow and is_minion:
                        adj_v += 2.5
                    elif is_minion and ("eldritch empowerment" in nlow or "price of power" in nlow):
                        adj_v -= 6.0
                # Data-driven Power Charge consumer de-confliction (Lich & Abyssal Lich "Price of Power",
                # "Steward of Kulemak"): penalize without a verified Power Charge supply as well.
                stats_txt_cmp = " ".join(str(s) for s in (meta.get("stats") or ())).lower()
                if (
                    "consume a power charge" in stats_txt_cmp
                    or "consumes a power charge" in stats_txt_cmp
                    or "price of power" in nlow
                    or "steward of kulemak" in nlow
                ):
                    from .official_credit import allowed as _oc_pc_cmp_allowed

                    main_desc_cmp = (main_gem.description or "").lower()
                    has_verified_pc_cmp = _oc_pc_cmp_allowed(
                        "comet_charged_payoffs", "", actor=nlow, action=main_low_cmp, source="tree_optimizer",
                    )
                    if (
                        is_minion
                        or ("consume" in main_desc_cmp and "power charge" in main_desc_cmp)
                        or main_low_cmp in ("falling thunder", "flicker strike", "bonestorm", "oil barrage", "spell totem")
                        or not has_verified_pc_cmp
                    ):
                        adj_v -= 22.0
                elif asc_low_cmp == "warbringer":
                    is_warcry_wb = "warcry" in main_tags or main_low_cmp in ("fortifying cry", "seismic cry")
                    is_shield_wb = (
                        has_shield
                        or giants_blood_shield
                        or "shield" in main_tags
                        or main_low_cmp in ("fortifying cry", "shield wall", "resonating shield", "shield charge")
                    )
                    if "warcaller's bellow" in nlow:
                        if is_warcry_wb:
                            adj_v += 15.0
                        elif main_low_cmp == "shield wall":
                            adj_v += 2.5
                    elif "turtle charm" in nlow:
                        adj_v += 10.5 if is_shield_wb else -10.0
                    elif "renly's training" in nlow:
                        adj_v += 7.0 if is_shield_wb else -8.0
                    elif "answered call" in nlow:
                        adj_v += 12.0 if is_totem else -12.0
                    elif "wooden wall" in nlow:
                        adj_v += 4.0 if is_totem else -12.0
                    elif "jade heritage" in nlow and (is_warcry_wb or is_shield_wb or defense_profile == "life_armour"):
                        adj_v += 4.5
                    elif "imploding impacts" in nlow and not is_dot_only_asc:
                        adj_v += 4.0
                    elif "anvil's weight" in nlow and not is_dot_only_asc:
                        adj_v += 2.5
            return adj_v

        bonus_diff += _static_set_adj(chosen) - _static_set_adj(best_asc)
        chosen_notables = _asc_notable_count(chosen)
        init_notables = _asc_notable_count(best_asc)
        init_missing_locked = bool(locked_asc_set and not locked_asc_set.issubset(set(best_asc)))
        # Prefer full ascendancy allocation & higher notable count (never let a 3-notable + 2-stub init_asc beat 4 notables!),
        # and always honor locked_asc_nodes when extending an existing character's ascendancy!
        if (
            (init_missing_locked and locked_asc_set.issubset(set(chosen)))
            or (chosen_pts > init_pts and (obj_f + bonus_diff) >= best_obj - 6.0)
            or (chosen_pts >= init_pts and chosen_notables > init_notables and (obj_f + bonus_diff) >= best_obj - 6.0)
            or (chosen_pts >= init_pts and (obj_f + bonus_diff) >= best_obj - 0.05)
            or (obj_f + bonus_diff) > best_obj
        ):
            best_asc, best_ev, best_sc, best_obj = list(chosen), ev_f, sc_f, obj_f

    # Final safety guarantee: if best_asc STILL has unspent reachable points (e.g. init_asc was short),
    # extend it with connected non-destructive ascendancy nodes until max_points is reached!
    if _asc_point_cost(game_data, best_asc) < max_points:
        ext_alloc = {root} | set(best_asc)
        ext_list = list(best_asc)
        while _asc_point_cost(game_data, ext_list) < max_points:
            rem = max_points - _asc_point_cost(game_data, ext_list)
            cands: list[tuple[float, list[int]]] = []
            for tid in targets:
                if tid in ext_alloc:
                    continue
                paths = [nx.shortest_path(g, src, tid) for src in ext_alloc if nx.has_path(g, src, tid)]
                if not paths:
                    continue
                new_n = [x for x in min(paths, key=len) if x not in ext_alloc]
                c = _asc_point_cost(game_data, new_n)
                if 0 <= c <= rem and not _violates_asc_exclusivity(game_data, g, ext_alloc, new_n):
                    ev_t, _, obj_t = eval_fn(main_nodes, ext_list + new_n, attr_choices)
                    if ev_t.ok:
                        cands.append((obj_t + _asc_branch_bonus(new_n, best_ev, ev_t), new_n))
            if not cands:
                # Try any 1-pt connected small node
                for nid in g.nodes:
                    if nid in ext_alloc or nid == root:
                        continue
                    meta = _asc_node_meta_for(game_data, nid, asc.name)
                    if meta.get("isMultipleChoice") or meta.get("isMultipleChoiceOption"):
                        continue
                    if _violates_asc_exclusivity(game_data, g, ext_alloc, [nid]):
                        continue
                    if any(nb in ext_alloc for nb in g.neighbors(nid)):
                        if _asc_point_cost(game_data, [nid]) <= rem:
                            ev_t, _, obj_t = eval_fn(main_nodes, ext_list + [nid], attr_choices)
                            if ev_t.ok:
                                cands.append((obj_t, [nid]))
            if not cands:
                break
            cands.sort(key=lambda x: x[0], reverse=True)
            _, pick_nodes = cands[0]
            for nid in pick_nodes:
                if nid not in ext_alloc:
                    ext_alloc.add(nid)
                    ext_list.append(nid)
        if _asc_point_cost(game_data, ext_list) > _asc_point_cost(game_data, best_asc):
            ev_e, sc_e, obj_e = eval_fn(main_nodes, ext_list, attr_choices)
            if ev_e.ok and (obj_e >= best_obj - 12.0 or ev_e.stats.effective_dps >= best_ev.stats.effective_dps * 0.85):
                best_asc, best_ev, best_sc, best_obj = ext_list, ev_e, sc_e, obj_e

    return best_asc, best_ev, best_sc, best_obj


def optimize_variant_choices_live(
    game_data: GameData,
    main_nodes: list[int],
    asc_nodes: list[int],
    attr_choices: dict[str, int],
    eval_fn: Any,
    main_gem: GemInfo | None = None,
    keywords: list[tuple[str, float]] | None = None,
) -> tuple[dict[str, int], EvaluationResult, BuildScore, float]:
    """Select the optimal PoE2 1.0+ `isMultipleChoiceVariant` effectId for every allocated variant node via live PoB2."""
    cur_choices = dict(attr_choices or {})
    all_alloc = list(dict.fromkeys([*asc_nodes, *main_nodes]))
    variant_nids = [
        nid
        for nid in all_alloc
        if game_data.nodes.get(nid, {}).get("isMultipleChoiceVariant")
        and game_data.nodes.get(nid, {}).get("variantOptions")
    ]
    if not variant_nids:
        ev0, sc0, obj0 = eval_fn(main_nodes, asc_nodes, cur_choices)
        return cur_choices, ev0, sc0, obj0

    kw_list = list(keywords or ())
    asc_set = set(asc_nodes)
    # Lock Master at Arms Lessons in War (635) to whichever Warband child notable was allocated, if any
    locked_warband_eff: int | None = None
    for nid in asc_set:
        wb = _MAA_WARBAND_BY_NODE.get(nid)
        if wb is not None:
            locked_warband_eff = wb[1]
            break

    cur_ev, cur_sc, cur_obj = eval_fn(main_nodes, asc_nodes, cur_choices)
    for nid in variant_nids:
        v_opts = game_data.nodes.get(nid, {}).get("variantOptions") or []
        if not v_opts:
            continue
        if nid == 635 and locked_warband_eff is not None:
            cur_choices[str(nid)] = locked_warband_eff
            cur_ev, cur_sc, cur_obj = eval_fn(main_nodes, asc_nodes, cur_choices)
            continue
        if main_gem is not None:
            grant_target = f"grants skill: {main_gem.name.strip().lower()}"
            grant_opt = next(
                (
                    opt
                    for opt in v_opts
                    if any(grant_target == str(s).strip().lower() for s in (opt.get("stats") or []))
                ),
                None,
            )
            if grant_opt is not None:
                cur_choices[str(nid)] = int(grant_opt.get("effectId", 1))
                cur_ev, cur_sc, cur_obj = eval_fn(main_nodes, asc_nodes, cur_choices)
                continue

        best_eff = int(v_opts[0].get("effectId", 1))
        best_rank = -1e12
        best_res: tuple[EvaluationResult, BuildScore, float] | None = None
        for opt in v_opts:
            eff_id = int(opt.get("effectId", 1))
            trial_choices = dict(cur_choices)
            trial_choices[str(nid)] = eff_id
            ev_t, sc_t, obj_t = eval_fn(main_nodes, asc_nodes, trial_choices)
            if not ev_t.ok:
                continue
            tie_break = 0.0
            opt_stats_low = " ".join(str(s) for s in (opt.get("stats") or [])).lower()
            if kw_list:
                tie_break += 0.005 * score_node_relevance(
                    {"name": opt.get("name", ""), "stats": opt.get("stats", []), "isNotable": True},
                    kw_list,
                )
            if main_gem is not None:
                if "strength requirement" in opt_stats_low and main_gem.req_str > 0:
                    tie_break += 0.05
                if "dexterity requirement" in opt_stats_low and main_gem.req_dex > 0:
                    tie_break += 0.05
                if "intelligence requirement" in opt_stats_low and main_gem.req_int > 0:
                    tie_break += 0.05
            rank = obj_t + tie_break
            if rank > best_rank:
                best_rank = rank
                best_eff = eff_id
                best_res = (ev_t, sc_t, obj_t)
        cur_choices[str(nid)] = best_eff
        if best_res is not None:
            cur_ev, cur_sc, cur_obj = best_res
    return cur_choices, cur_ev, cur_sc, cur_obj


def _primary_attr_idx(gem: GemInfo) -> int:
    if gem.req_int >= max(gem.req_str, gem.req_dex) and gem.req_int > 0:
        return 3
    if gem.req_str >= max(gem.req_dex, gem.req_int) and gem.req_str > 0:
        return 1
    return 2


def _stat_axis_attr_idx(stat_axis: str = "") -> int:
    sa = (stat_axis or "").strip().lower()
    if sa == "str_stack":
        return 1
    if sa == "dex_stack":
        return 2
    if sa in ("int_stack", "mana_stack"):
        return 3
    return 0


def _preferred_attr_idx(gem: GemInfo, stat_axis: str = "") -> int:
    axis_idx = _stat_axis_attr_idx(stat_axis)
    return axis_idx if axis_idx in (1, 2, 3) else _primary_attr_idx(gem)


def auto_attribute_choices(
    game_data: GameData,
    main_nodes: list[int],
    gem: GemInfo,
    req_str: float = 0.0,
    req_dex: float = 0.0,
    req_int: float = 0.0,
    have_str: float = 0.0,
    have_dex: float = 0.0,
    have_int: float = 0.0,
    existing_choices: dict[str, int] | None = None,
    stat_axis: str = "",
) -> dict[str, int]:
    """Assign switchable PoE2 +5 Attribute nodes (1=Str, 2=Dex, 3=Int) to cover requirements.

    When `existing_choices` is provided alongside live PoB2 `have_*` values, subtracts the existing
    travel nodes' +5 contributions first so deficits are computed accurately without double-counting!
    When `stat_axis` is set (`str_stack`/`dex_stack`/`int_stack`/`mana_stack`), all surplus travel
    nodes after minimum requirements are met are routed into the stacked attribute!
    """
    preserved_variants: dict[str, int] = {}
    if existing_choices:
        for k, v in existing_choices.items():
            try:
                if game_data.nodes.get(int(k), {}).get("isMultipleChoiceVariant"):
                    preserved_variants[str(k)] = int(v)
            except (TypeError, ValueError):
                pass
    attr_nodes = [nid for nid in main_nodes if game_data.nodes.get(nid, {}).get("isAttribute")]
    if not attr_nodes:
        return preserved_variants

    default_idx = _preferred_attr_idx(gem, stat_axis)

    # Subtract existing travel-node contributions when estimating baseline attributes before reassignment
    base_str, base_dex, base_int = have_str, have_dex, have_int
    if existing_choices and (have_str > 0.0 or have_dex > 0.0 or have_int > 0.0):
        c1 = sum(1 for k, v in existing_choices.items() if str(k) not in preserved_variants and int(v) == 1)
        c2 = sum(1 for k, v in existing_choices.items() if str(k) not in preserved_variants and int(v) == 2)
        c3 = sum(1 for k, v in existing_choices.items() if str(k) not in preserved_variants and int(v) == 3)
        base_str = max(0.0, have_str - 5.0 * c1)
        base_dex = max(0.0, have_dex - 5.0 * c2)
        base_int = max(0.0, have_int - 5.0 * c3)

    deficits = {
        1: max(0.0, req_str - base_str),
        2: max(0.0, req_dex - base_dex),
        3: max(0.0, req_int - base_int),
    }

    # Priority order: main gem's required attributes first (clears main skill & primary gear),
    # then smallest fillable deficit first so tighter requirements are 100% cleared!
    gem_req_attrs: set[int] = set()
    if gem.req_str > 0:
        gem_req_attrs.add(1)
    if gem.req_dex > 0:
        gem_req_attrs.add(2)
    if gem.req_int > 0:
        gem_req_attrs.add(3)

    ordered_attrs = sorted(
        (1, 2, 3),
        key=lambda idx: (0 if idx in gem_req_attrs else 1, deficits[idx] if deficits[idx] > 0 else 1e9, idx),
    )

    choices: dict[str, int] = dict(preserved_variants)
    for nid in attr_nodes:
        pick = default_idx
        for idx in ordered_attrs:
            if deficits[idx] > 0.0:
                pick = idx
                break
        choices[str(nid)] = pick
        deficits[pick] = max(0.0, deficits[pick] - 5.0)
    return choices


def repair_attribute_choices(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    main_nodes: list[int],
    ascendancy_nodes: list[int],
    current_choices: dict[str, int] | None = None,
    eval_result: EvaluationResult | None = None,
    weapon_sets: dict[str, int] | None = None,
    active_weapon_set: int = 1,
    max_passes: int = 4,
    stat_axis: str = "",
) -> tuple[dict[str, int], EvaluationResult]:
    """Deterministically reassign switchable +5 Attribute travel nodes using live PoB2 STR/DEX/INT shortfalls.

    Guarantees that any reachable STR/DEX/INT deficit across equipped gear + active/support gems is
    repaired by shifting surplus travel nodes (preserving already-met requirements whenever possible),
    verified directly in Headless PoB2. When `stat_axis` is set, also consolidates safe surplus
    travel nodes into the stacked attribute after all minimum requirements are satisfied.
    """
    ws_map = weapon_sets or {}
    all_nodes = list(dict.fromkeys([*main_nodes, *ascendancy_nodes]))
    # Only nodes active on the active weapon set contribute to current attributes
    active_attr_nodes = [
        nid
        for nid in main_nodes
        if game_data.nodes.get(nid, {}).get("isAttribute")
        and ws_map.get(str(nid), active_weapon_set) == active_weapon_set
    ]
    stack_target = _stat_axis_attr_idx(stat_axis)
    default_idx = _preferred_attr_idx(main_gem, stat_axis)
    # Exported trees may have integer keys. Normalize before reading or reassigning
    # nodes so a single travel node cannot be serialized with competing choices.
    cur = {str(k): int(v) for k, v in (current_choices or {}).items()}
    for nid in main_nodes:
        if game_data.nodes.get(nid, {}).get("isAttribute"):
            val = int(cur.get(str(nid), default_idx))
            cur[str(nid)] = val if val in (1, 2, 3) else default_idx

    def _eval(choices_map: dict[str, int]) -> EvaluationResult:
        if ws_map:
            return worker.evaluate_tree_fast(
                cls.id, asc.id, all_nodes, choices_map,
                weapon_sets=ws_map, active_weapon_set=active_weapon_set,
            )
        return worker.evaluate_tree_fast(cls.id, asc.id, all_nodes, choices_map)

    ev = eval_result if (eval_result is not None and eval_result.ok) else _eval(cur)
    if not ev.ok or not active_attr_nodes:
        return cur, ev

    gem_req_attrs: set[int] = set()
    if main_gem.req_str > 0:
        gem_req_attrs.add(1)
    if main_gem.req_dex > 0:
        gem_req_attrs.add(2)
    if main_gem.req_int > 0:
        gem_req_attrs.add(3)

    best_cur = dict(cur)
    best_ev = ev

    def _total_shortfall(e_res: EvaluationResult) -> float:
        s = e_res.stats
        return (
            max(0.0, s.req_str - s.str_val)
            + max(0.0, s.req_dex - s.dex_val)
            + max(0.0, s.req_int - s.int_val)
        )

    best_short = _total_shortfall(best_ev)

    if best_short > 0.0:
        for _ in range(max_passes):
            st = best_ev.stats
            shortfalls = {
                1: max(0.0, st.req_str - st.str_val),
                2: max(0.0, st.req_dex - st.dex_val),
                3: max(0.0, st.req_int - st.int_val),
            }
            if sum(shortfalls.values()) <= 0.0:
                break
            surpluses = {
                1: max(0.0, st.str_val - st.req_str),
                2: max(0.0, st.dex_val - st.req_dex),
                3: max(0.0, st.int_val - st.req_int),
            }
            nodes_by_attr: dict[int, list[int]] = {1: [], 2: [], 3: []}
            for nid in active_attr_nodes:
                a_idx = int(best_cur.get(str(nid), default_idx))
                if a_idx not in (1, 2, 3):
                    a_idx = default_idx
                nodes_by_attr[a_idx].append(nid)

            trial = dict(best_cur)
            moved = 0
            # Prioritize main_gem's required attributes first, then smallest fillable shortfall first
            target_order = sorted(
                [a for a in (1, 2, 3) if shortfalls[a] > 0.0],
                key=lambda a: (0 if a in gem_req_attrs else 1, shortfalls[a], a),
            )
            for dst in target_order:
                while shortfalls[dst] > 0.0:
                    # Pick donor attribute with largest safe surplus (>= 5.0 so we never break a met attribute!)
                    # Preserve stacked attribute last when another donor has safe surplus.
                    donors = [
                        src
                        for src in (1, 2, 3)
                        if src != dst and nodes_by_attr[src] and surpluses[src] >= 5.0
                    ]
                    if not donors:
                        break
                    donors.sort(key=lambda s: (1 if s == stack_target else 0, -surpluses[s]))
                    src = donors[0]
                    nid = nodes_by_attr[src].pop()
                    nodes_by_attr[dst].append(nid)
                    trial[str(nid)] = dst
                    surpluses[src] = max(0.0, surpluses[src] - 5.0)
                    shortfalls[dst] = max(0.0, shortfalls[dst] - 5.0)
                    moved += 1

            # If main_gem's OWN required attribute is still short and a non-main-gem attribute has surplus > 0
            # (even < 5) or non-zero nodes, allow stealing 1 extra node when it strictly reduces total shortfall
            if moved == 0:
                for dst in target_order:
                    if dst not in gem_req_attrs or shortfalls[dst] <= 0.0:
                        continue
                    donors = [
                        src
                        for src in (1, 2, 3)
                        if src != dst and src not in gem_req_attrs and nodes_by_attr[src]
                    ]
                    if not donors:
                        continue
                    donors.sort(key=lambda s: (1 if s == stack_target else 0, -surpluses[s]))
                    src = donors[0]
                    nid = nodes_by_attr[src].pop()
                    nodes_by_attr[dst].append(nid)
                    trial[str(nid)] = dst
                    shortfalls[dst] = max(0.0, shortfalls[dst] - 5.0)
                    moved += 1
                    break

            if moved == 0 or trial == best_cur:
                break

            ev_next = _eval(trial)
            if not ev_next.ok:
                break
            next_short = _total_shortfall(ev_next)
            if next_short < best_short - 0.1 or (next_short <= best_short and next_short == 0.0):
                best_cur = trial
                best_ev = ev_next
                best_short = next_short
                if best_short <= 0.0:
                    break
            else:
                break

    # Stat-stacker surplus consolidation: once ALL requirements are satisfied (0 shortfall),
    # funnel any safe surplus travel nodes into the target stacked attribute!
    if best_short <= 0.0 and stack_target in (1, 2, 3):
        for _ in range(2):
            st = best_ev.stats
            surpluses = {
                1: max(0.0, st.str_val - st.req_str),
                2: max(0.0, st.dex_val - st.req_dex),
                3: max(0.0, st.int_val - st.req_int),
            }
            nodes_by_attr = {1: [], 2: [], 3: []}
            for nid in active_attr_nodes:
                a_idx = int(best_cur.get(str(nid), default_idx))
                if a_idx not in (1, 2, 3):
                    a_idx = default_idx
                nodes_by_attr[a_idx].append(nid)
            trial = dict(best_cur)
            shifted = 0
            for src in (1, 2, 3):
                if src == stack_target or not nodes_by_attr[src]:
                    continue
                # Conservative 5.0-point margin per shifted node (handles +% increased attribute cleanly via live check)
                can_move = min(len(nodes_by_attr[src]), int(surpluses[src] // 5.0))
                for _i in range(can_move):
                    nid = nodes_by_attr[src].pop()
                    nodes_by_attr[stack_target].append(nid)
                    trial[str(nid)] = stack_target
                    shifted += 1
            if shifted == 0 or trial == best_cur:
                break
            ev_stack = _eval(trial)
            if ev_stack.ok and _total_shortfall(ev_stack) <= 0.0:
                best_cur = trial
                best_ev = ev_stack
            else:
                break

    return best_cur, best_ev


def prune_and_replace_dead_leaves(
    game_data: GameData,
    g: nx.Graph,
    root: int,
    main_gem: GemInfo,
    max_passives: int,
    keywords: list[tuple[str, float]],
    exclude_phrases: tuple[str, ...],
    candidate_pool: list[int],
    best_main: list[int],
    best_attr: dict[str, int],
    best_eval: EvaluationResult,
    best_score: BuildScore,
    best_obj: float,
    asc_nodes: list[int],
    eval_fn: Any,
    protected: set[int] | None = None,
    stat_axis: str = "",
) -> tuple[list[int], dict[str, int], EvaluationResult, BuildScore, float]:
    """Prune verified 0%-DPS / 0%-EHP dead leaf nodes and reinvest freed points into live-verified upgrades."""
    if not best_eval.ok or not best_main:
        return best_main, best_attr, best_eval, best_score, best_obj

    prot = set(protected or ())
    cur_set: set[int] = {root} | set(best_main)
    cur_attr = dict(best_attr)
    cur_ev, cur_sc, cur_obj = best_eval, best_score, best_obj
    dropped_dead: set[int] = set()

    def _shortfall(ev_r: EvaluationResult) -> float:
        s = ev_r.stats
        return max(0.0, s.req_str - s.str_val) + max(0.0, s.req_dex - s.dex_val) + max(0.0, s.req_int - s.int_val)

    # Sweep up to 2 passes to prune dead leaves (and any dead travel stub they expose)
    for _sweep in range(2):
        leaves = [
            n
            for n in cur_set
            if n != root
            and n not in prot
            and not game_data.nodes.get(n, {}).get("isKeystone")
            and sum(1 for nb in g.neighbors(n) if nb in cur_set) <= 1
        ]
        if not leaves:
            break
        # Test lowest heuristic-relevance leaves first (notables with wrong weapon/tag rise to top)
        leaves.sort(key=lambda n: score_node_relevance(game_data.nodes.get(n, {}), keywords, exclude_phrases))
        removed_any = False
        base_short = _shortfall(cur_ev)
        base_st = cur_ev.stats

        for nid in leaves[:14]:
            if nid not in cur_set:
                continue
            # Ensure still a leaf after earlier removals in this sweep
            if sum(1 for nb in g.neighbors(nid) if nb in cur_set) > 1:
                continue
            trial_main = [n for n in cur_set if n != root and n != nid]
            ev_t, sc_t, obj_t = eval_fn(trial_main, asc_nodes, cur_attr)
            if not ev_t.ok:
                continue
            st_t = ev_t.stats
            dps_drop = (base_st.effective_dps - st_t.effective_dps) / max(1.0, base_st.effective_dps)
            ehp_drop = (base_st.total_ehp - st_t.total_ehp) / max(1.0, base_st.total_ehp)
            pmh_drop = (base_st.phys_max_hit - st_t.phys_max_hit) / max(1.0, base_st.phys_max_hit)
            emh_drop = (base_st.min_ele_max_hit - st_t.min_ele_max_hit) / max(1.0, base_st.min_ele_max_hit)
            sp_drop = base_st.spirit - st_t.spirit
            short_inc = _shortfall(ev_t) - base_short
            is_dead = (
                dps_drop <= 0.001
                and ehp_drop <= 0.001
                and pmh_drop <= 0.001
                and emh_drop <= 0.001
                and sp_drop <= 0.5
                and short_inc <= 0.5
                and st_t.life >= base_st.life - 1.0
                and st_t.energy_shield >= base_st.energy_shield - 1.0
                and st_t.mana_regen >= base_st.mana_regen * 0.99
                and st_t.move_speed_mod >= base_st.move_speed_mod - 0.005
                and obj_t >= cur_obj - 0.05
            )
            if is_dead:
                cur_set.remove(nid)
                dropped_dead.add(nid)
                cur_ev, cur_sc, cur_obj = ev_t, sc_t, obj_t
                base_st = st_t
                base_short = _shortfall(cur_ev)
                removed_any = True
        if not removed_any:
            break

    # Reinvest all freed / unspent passive points (up to max_passives) into live-verified connected upgrades
    default_idx = _preferred_attr_idx(main_gem, stat_axis)
    reinvest_guard = 0
    while len(cur_set) - 1 < max_passives and reinvest_guard < 8:
        reinvest_guard += 1
        rem = max_passives - (len(cur_set) - 1)
        # 1. Gather 1-hop adjacent neighbors & 2-hop reachable high-relevance notables/jewel sockets
        adj_cands: list[tuple[float, list[int]]] = []
        seen_sets: set[frozenset[int]] = set()
        for u in cur_set:
            for v in g.neighbors(u):
                if v in cur_set or v in dropped_dead:
                    continue
                meta = game_data.nodes.get(v, {})
                if meta.get("isKeystone") or meta.get("isClassStart") or meta.get("ascendancyName"):
                    continue
                sc_v = score_node_relevance(meta, keywords, exclude_phrases)
                key = frozenset((v,))
                if key not in seen_sets:
                    seen_sets.add(key)
                    adj_cands.append((sc_v, [v]))
                # Also look 2-3 hops ahead for high-value notables/jewel sockets if budget allows
                if rem >= 2:
                    for w in g.neighbors(v):
                        if w in cur_set or w in dropped_dead or w == u:
                            continue
                        wmeta = game_data.nodes.get(w, {})
                        if (wmeta.get("isNotable") or wmeta.get("isJewelSocket")) and not wmeta.get("ascendancyName"):
                            sc_w = score_node_relevance(wmeta, keywords, exclude_phrases)
                            if sc_w > 1.0:
                                k2 = frozenset((v, w))
                                if k2 not in seen_sets:
                                    seen_sets.add(k2)
                                    adj_cands.append(((sc_v + sc_w) / 2.0, [v, w]))

        if not adj_cands:
            break
        adj_cands.sort(key=lambda x: x[0], reverse=True)
        best_add: list[int] | None = None
        best_add_gain = -1e9
        best_add_res: tuple[EvaluationResult, BuildScore, float, dict[str, int]] | None = None

        for _h, add_nodes in adj_cands[:8]:
            if len(add_nodes) > rem:
                continue
            trial_main = [n for n in cur_set if n != root] + add_nodes
            trial_attr = dict(cur_attr)
            for nid in add_nodes:
                if game_data.nodes.get(nid, {}).get("isAttribute"):
                    trial_attr.setdefault(str(nid), default_idx)
            ev_t, sc_t, obj_t = eval_fn(trial_main, asc_nodes, trial_attr)
            if not ev_t.ok:
                continue
            gain_per_pt = (obj_t - cur_obj) / max(1, len(add_nodes))
            if gain_per_pt > best_add_gain:
                best_add_gain = gain_per_pt
                best_add = add_nodes
                best_add_res = (ev_t, sc_t, obj_t, trial_attr)

        if best_add is None or best_add_res is None or best_add_gain <= 0.001:
            break
        for nid in best_add:
            cur_set.add(nid)
        cur_ev, cur_sc, cur_obj, cur_attr = best_add_res

    final_main = [n for n in cur_set if n != root][:max_passives]
    # Never throw away live passive points without a strict objective improvement from reinvestment!
    if cur_ev.ok and (
        cur_obj > best_obj + 0.05
        or (len(final_main) >= len(best_main) and cur_obj >= best_obj - 0.01)
    ):
        return final_main, cur_attr, cur_ev, cur_sc, cur_obj
    return best_main, best_attr, best_eval, best_score, best_obj


def build_initial_connected_tree(
    game_data: GameData,
    cls: ClassInfo,
    max_passives: int,
    keywords: list[tuple[str, float]],
    seed_nodes: list[int] | None = None,
    graph: nx.Graph | None = None,
) -> list[int]:
    """Build a valid connected main passive tree rooted at `cls.start_node_id`."""
    g = graph if graph is not None else game_data.main_graph
    root = cls.start_node_id
    if root not in g or max_passives <= 0:
        return []

    # Precompute BFS distances from class start for fast candidate filtering (wide radius for cross-tree reach)
    dist_from_root = nx.single_source_shortest_path_length(g, root, cutoff=38)

    # Candidate high-value notables reachable within 38 hops of class start
    candidates: list[tuple[float, int]] = []
    for nid, d in dist_from_root.items():
        if d == 0:
            continue
        node = game_data.nodes.get(nid, {})
        if not (node.get("isNotable") or node.get("isJewelSocket")):
            continue
        val = score_node_relevance(node, keywords)
        if val > 0.5:
            candidates.append((val / (1.0 + 0.16 * d), nid))
    candidates.sort(reverse=True)
    top_targets = [nid for _, nid in candidates[:120]]

    allocated: set[int] = {root}
    ordered: list[int] = []

    # Optionally seed from a previous leveling checkpoint tree (minimizes respecs!).
    # Use BFS from root over `seed_nodes` so numerical XML node order never drops connected branches!
    if seed_nodes:
        seed_allowed = {root} | {int(n) for n in seed_nodes if int(n) in g}
        sub_seed = g.subgraph(seed_allowed)
        if root in sub_seed:
            q_seed = [root]
            while q_seed and len(ordered) < max_passives:
                u_s = q_seed.pop(0)
                for v_s in sub_seed.neighbors(u_s):
                    if v_s not in allocated and len(ordered) < max_passives:
                        allocated.add(v_s)
                        ordered.append(v_s)
                        q_seed.append(v_s)

    # Greedily add highest-value connected notables using multi-source BFS
    while len(ordered) < max_passives and top_targets:
        # Multi-source shortest path from current allocated tree (capped radius 10 for speed)
        dists: dict[int, int] = {u: 0 for u in allocated}
        parent: dict[int, int] = {}
        frontier = list(allocated)
        depth = 0
        while frontier and depth < 10:
            nxt: list[int] = []
            depth += 1
            for u in frontier:
                for v in g.neighbors(u):
                    if v not in dists:
                        dists[v] = depth
                        parent[v] = u
                        nxt.append(v)
            frontier = nxt

        best_target = None
        best_path: list[int] = []
        best_eff = -1.0
        remaining = max_passives - len(ordered)

        for target in top_targets:
            if target in allocated or target not in dists:
                continue
            d = dists[target]
            if d == 0 or d > remaining:
                continue
            # Reconstruct path
            path: list[int] = []
            cur = target
            while cur not in allocated:
                path.append(cur)
                cur = parent[cur]
            path.reverse()
            path_val = sum(score_node_relevance(game_data.nodes.get(x, {}), keywords) for x in path)
            eff = path_val / len(path)
            if eff > best_eff:
                best_eff = eff
                best_target = target
                best_path = path

        if not best_target or not best_path:
            break
        for nid in best_path:
            if nid not in allocated and len(ordered) < max_passives:
                allocated.add(nid)
                ordered.append(nid)
        top_targets = [t for t in top_targets if t not in allocated]

    return ordered


def _prune_leaves(
    g: nx.Graph,
    root: int,
    allocated: set[int],
    drop_count: int,
    rng: random.Random,
    keywords: list[tuple[str, float]],
    nodes_meta: dict[int, dict[str, Any]],
    protected: set[int] | None = None,
) -> set[int]:
    """Remove `drop_count` leaf nodes (preserving connectivity to `root` and any `protected` core nodes)."""
    cur = set(allocated)
    prot = protected or set()
    for _ in range(drop_count):
        leaves = [
            n
            for n in cur
            if n != root and n not in prot and (n not in g or sum(1 for nb in g.neighbors(n) if nb in cur) <= 1)
        ]
        if not leaves:
            break
        # Bias pruning toward lower-relevance leaves while keeping exploration stochastic
        def _leaf_keep_score(n: int) -> float:
            nd_m = nodes_meta.get(n, {})
            sc_l = score_node_relevance(nd_m, keywords)
            if nd_m.get("isNotable"):
                st_l = " ".join(str(s) for s in (nd_m.get("stats") or ())).lower()
                if any(
                    ph in st_l
                    for ph in (
                        "cooldown recovery", "reservation efficiency", "to spirit",
                        "skill effect duration", "area of effect", "projectile speed",
                        "additional projectile", "pierce", "chain", "fork",
                        "energy gain", "frenzy charge", "power charge", "endurance charge",
                        "freeze buildup", "electrocute", "movement speed",
                    )
                ):
                    sc_l += 7.5
            return sc_l + rng.uniform(0, 4.0)

        leaves.sort(key=_leaf_keep_score)
        cur.remove(leaves[0])
    return cur


def _expand_to_target(
    g: nx.Graph,
    allocated: set[int],
    max_passives: int,
    candidate_pool: list[int],
    rng: random.Random,
    max_hops: int = 10,
) -> set[int]:
    """Attach a random high-value candidate notable to the current tree via shortest path."""
    cur = set(allocated)
    # Multi-source BFS up to max_hops
    dists: dict[int, int] = {u: 0 for u in cur}
    parent: dict[int, int] = {}
    frontier = list(cur)
    for depth in range(1, max_hops + 1):
        nxt: list[int] = []
        for u in frontier:
            for v in g.neighbors(u):
                if v not in dists:
                    dists[v] = depth
                    parent[v] = u
                    nxt.append(v)
        frontier = nxt

    remaining = max_passives - (len(cur) - 1)
    viable = [t for t in candidate_pool if t not in cur and t in dists and dists[t] <= remaining]
    if not viable:
        return cur

    target = rng.choice(viable[: min(35, len(viable))])
    node = target
    while node not in cur:
        cur.add(node)
        node = parent[node]
    return cur


def crossover_passive_trees(
    g: nx.Graph,
    root: int,
    parent_a_nodes: list[int],
    parent_b_nodes: list[int],
    max_passives: int,
    rng: random.Random,
    keywords: list[tuple[str, float]],
    nodes_meta: dict[int, dict[str, Any]],
    protected: set[int] | None = None,
) -> list[int]:
    """Splice two connected passive trees rooted at `root` into a strictly valid connected child tree.

    Builds the connected union subgraph of both parents rooted at `root`, then stochastically prunes
    excess leaves while favoring shared backbone nodes, high-relevance notables/jewel sockets,
    and any `protected` core nodes (e.g. Hollow Palm Technique).
    """
    if root not in g or max_passives <= 0:
        return []
    set_a = {n for n in parent_a_nodes if n in g and n != root}
    set_b = {n for n in parent_b_nodes if n in g and n != root}
    union_nodes = {root} | set_a | set_b
    sub = g.subgraph(union_nodes)
    if root not in sub:
        return []
    cur = set(nx.node_connected_component(sub, root))
    shared = set_a & set_b
    prot = set(protected or ())

    # Randomly favor either parent A or B slightly on non-shared branches to preserve coherent sub-clusters
    prefer_b = rng.random() < 0.5
    while len(cur) - 1 > max_passives:
        leaves = [
            n
            for n in cur
            if n != root and n not in prot and (n not in g or sum(1 for nb in g.neighbors(n) if nb in cur) <= 1)
        ]
        if not leaves:
            break

        def _keep_priority(nid: int) -> float:
            meta = nodes_meta.get(nid, {})
            base = score_node_relevance(meta, keywords)
            if meta.get("isKeystone"):
                base += 8.0
            if nid in shared:
                base += 6.0
            elif prefer_b and nid in set_b:
                base += 2.5
            elif (not prefer_b) and nid in set_a:
                base += 2.5
            return base + rng.uniform(0.0, 5.5)

        leaves.sort(key=_keep_priority)
        cur.remove(leaves[0])

    # Return in BFS order from root so downstream slicing/seeding is always strictly connected
    ordered: list[int] = []
    visited = {root}
    queue = [root]
    while queue and len(ordered) < max_passives:
        u = queue.pop(0)
        for v in g.neighbors(u):
            if v in cur and v not in visited:
                visited.add(v)
                ordered.append(v)
                queue.append(v)
                if len(ordered) >= max_passives:
                    break
    return ordered


def optimize_passive_tree(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    tier: BudgetTier,
    estimated_divines: float,
    max_passives: int,
    ascendancy_points: int,
    iterations: int = 25,
    campaign_mode: bool = False,
    seed_nodes: list[int] | None = None,
    respec_penalty_per_node: float = 0.0,
    rng_seed: int = 42,
    combo_rotation_mult: float = 1.0,
    offense_profile: str = "hit_crit",
    playstyle: str = "balanced",
    extra_keywords: list[tuple[str, float]] | None = None,
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    has_shield: bool = False,
    stat_axis: str = "",
    locked_keystones: list[str] | None = None,
    jewel_raw: str | None = None,
    use_node_power: bool = True,
    progress_cb: Any | None = None,
    step_cb: Any | None = None,
    cancel_fn: Any | None = None,
    seed_asc_nodes: list[int] | None = None,
    locked_asc_nodes: list[int] | None = None,
    seed_attr_choices: dict[str, int] | None = None,
    preserve_seed_start: bool = False,
    extra_protected_nodes: list[int] | set[int] | None = None,
    min_dps_floor: float = 0.0,
    extra_ws_nodes: list[int] | None = None,
    extra_ws_map: dict[int, int] | None = None,
    accept_fn: Callable[[EvaluationResult, float], bool] | None = None,
    required_asc_node_id: int | None = None,
    audit: list | None = None,
    payoff_ctx: PayoffContext | None = None,
) -> TreeSolution:
    """Optimize a connected passive tree + ascendancy nodes directly against live PoB2 math.

    Assumes the worker ALREADY has the build's level, items, skills, and config loaded
    via `worker.evaluate_spec(...)` so we can use the ultra-fast `evaluate_tree_fast(...)` path!
    """
    rng = random.Random(rng_seed)
    active_payoff = payoff_ctx is not None and payoff_ctx.kind != "none"
    need_giants_blood = bool(
        giants_blood_shield or (dual_wield and weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe"))
    )
    keywords = _keywords_for_skill(
        main_gem, weapon_type, defense_profile,
        offense_profile=offense_profile, giants_blood_shield=giants_blood_shield,
        dual_wield=dual_wield, stat_axis=stat_axis,
    )
    exclude_phrases = _excluded_node_phrases(
        main_gem, weapon_type, offense_profile=offense_profile, defense_profile=defense_profile,
        dual_wield=dual_wield,
    )
    if extra_keywords:
        keywords = keywords + list(extra_keywords)
    if active_payoff and payoff_ctx.extra_tree_keywords:
        keywords = keywords + list(payoff_ctx.extra_tree_keywords)
    if playstyle == "softcore":
        keywords = keywords + [("critical", 4.5), ("attack speed", 4.0), ("cast speed", 4.0), ("movement speed", 5.0), ("additional projectile", 5.0)]
    elif playstyle == "hardcore":
        if defense_profile in ("ci_es", "ci_evasion_es"):
            keywords = keywords + [("maximum energy shield", 8.0), ("recharge", 6.0), ("deflection", 5.5), ("evasion", 5.0)]
        else:
            keywords = keywords + [
                ("maximum life", 7.5),
                ("maximum energy shield", 6.5),
                ("armour", 6.0),
                ("physical damage reduction", 5.5),
                ("block", 5.5),
                ("life regeneration", 4.5),
                ("leech", 4.5),
                ("chaos resistance", 5.0),
                ("recharge", 4.5),
            ]
    g = game_data.main_graph
    root = cls.start_node_id

    req_asc_nid = required_ascendancy_node_for_skill(game_data, asc.name, main_gem.name)
    if req_asc_nid is None and asc.name.strip().lower() == "blood mage" and offense_profile == "bleed":
        # Blood Barbs (node 26282): enables Elemental Damage -> Bleeding + Aggravated Bleed on Cursed targets!
        req_asc_nid = next(
            (
                int(nid)
                for nid, nd in game_data.nodes.items()
                if str(nd.get("name", "")).strip().lower() == "blood barbs"
                and str(nd.get("ascendancyName", "")).strip().lower() == "blood mage"
            ),
            26282,
        )
    if (req_asc_nid is None and required_asc_node_id is not None
            and required_asc_node_id in game_data.ascendancy_graphs.get(asc.name, ())):
        req_asc_nid = required_asc_node_id
    if seed_asc_nodes:
        asc_nodes = list(seed_asc_nodes)
    else:
        asc_nodes = choose_ascendancy_nodes(
            game_data,
            asc,
            ascendancy_points,
            keywords,
            required_node_id=req_asc_nid,
            exclude_phrases=exclude_phrases,
            weapon_type=weapon_type,
            main_gem=main_gem,
        )
    g = game_data.main_graph_for(asc.name, asc_nodes, extra_nodes=seed_nodes or ())

    # Mandatory Keystone seeds: Unarmed Hollow Palm (64601), Giant's Blood + Shield (32349), and CI (56349)
    protected_nodes: set[int] = set()
    if extra_protected_nodes:
        for pn in extra_protected_nodes:
            if pn in g:
                protected_nodes.add(int(pn))
    eff_seed = list(seed_nodes) if seed_nodes else None
    if weapon_type.lower() == "unarmed" and 64601 in g and root in g:
        try:
            hp_path = [n for n in nx.shortest_path(g, root, 64601) if n != root]
            protected_nodes.update(hp_path)
            if eff_seed:
                eff_seed = hp_path + [n for n in eff_seed if n not in protected_nodes]
            else:
                eff_seed = hp_path
        except Exception:
            pass
    if need_giants_blood and 32349 in g and root in g:
        try:
            gb_path = [n for n in nx.shortest_path(g, root, 32349) if n != root]
            if len(gb_path) <= max_passives - 15:
                protected_nodes.update(gb_path)
                if eff_seed:
                    eff_seed = gb_path + [n for n in eff_seed if n not in protected_nodes]
                else:
                    eff_seed = gb_path
        except Exception:
            pass
    if not campaign_mode and defense_profile in ("ci_es", "ci_evasion_es") and root in g:
        ci_nid = next(
            (
                int(nid)
                for nid, nd in game_data.nodes.items()
                if str(nd.get("name", "")).strip().lower() == "chaos inoculation"
            ),
            56349,
        )
        if ci_nid in g:
            try:
                ci_path = [n for n in nx.shortest_path(g, root, ci_nid) if n != root]
                if len(ci_path) <= max_passives - 15:
                    protected_nodes.update(ci_path)
                    if eff_seed:
                        eff_seed = ci_path + [n for n in eff_seed if n not in protected_nodes]
                    else:
                        eff_seed = ci_path
            except Exception:
                pass
    if locked_keystones and root in g:
        ks_name_to_id = {
            str(nd.get("name", "")).strip().lower(): int(nid)
            for nid, nd in game_data.nodes.items()
            if nd.get("isKeystone") and nd.get("name")
        }
        for raw_ks in locked_keystones:
            ks_low = str(raw_ks or "").strip().lower()
            if not ks_low:
                continue
            ks_nid = ks_name_to_id.get(ks_low)
            if ks_nid is None or ks_nid not in g or ks_nid in protected_nodes:
                continue
            try:
                ks_path = [n for n in nx.shortest_path(g, root, ks_nid) if n != root]
                new_prot = protected_nodes | set(ks_path)
                if len(new_prot) <= max_passives - 10:
                    protected_nodes.update(ks_path)
                    if eff_seed:
                        eff_seed = ks_path + [n for n in eff_seed if n not in set(ks_path)]
                    else:
                        eff_seed = ks_path
            except Exception:
                pass

    if preserve_seed_start and seed_nodes:
        init_main = list(seed_nodes)[:max_passives]
    else:
        init_main = build_initial_connected_tree(game_data, cls, max_passives, keywords, seed_nodes=eff_seed, graph=g)
    if preserve_seed_start and seed_attr_choices:
        default_a = _preferred_attr_idx(main_gem, stat_axis)
        attr_choices = dict(seed_attr_choices)
        for nid in init_main:
            if game_data.nodes.get(nid, {}).get("isAttribute") and str(nid) not in attr_choices:
                attr_choices[str(nid)] = default_a
    else:
        attr_choices = auto_attribute_choices(
            game_data,
            init_main,
            main_gem,
            existing_choices=seed_attr_choices,
            stat_axis=stat_axis,
        )

    def _eval_nodes(main_list: list[int], a_nodes: list[int], a_choices: dict[str, int]) -> tuple[EvaluationResult, BuildScore, float]:
        main_set = set(main_list) | set(a_nodes)
        all_eval_nodes = list(main_list) + list(a_nodes)
        ws_payload: dict[str, int] | None = None
        if extra_ws_nodes and extra_ws_map:
            ws_payload = {}
            for wn in extra_ws_nodes:
                if wn not in main_set and wn in extra_ws_map:
                    all_eval_nodes.append(wn)
                    ws_payload[str(wn)] = extra_ws_map[wn]
        ev = worker.evaluate_tree_fast(
            cls.id,
            asc.id,
            all_eval_nodes,
            a_choices,
            weapon_sets=ws_payload,
            include_group_witness=bool(active_payoff and payoff_ctx.needs_group_witness),
        )
        ev_scored = apply_joint_stats_to_eval(game_data, main_gem, ev, payoff_ctx) if active_payoff else ev
        sc = score_evaluation(
            ev_scored, tier, main_gem, estimated_divines,
            campaign_mode=campaign_mode, combo_rotation_mult=combo_rotation_mult,
            playstyle=playstyle,
        )
        adj = sc.overall
        if seed_nodes and respec_penalty_per_node > 0:
            seed_set = set(seed_nodes)
            dropped = len(seed_set - set(main_list))
            adj -= dropped * respec_penalty_per_node
        if min_dps_floor > 0.0 and ev_scored.ok and ev_scored.stats.effective_dps < min_dps_floor:
            short_frac = max(0.0, 1.0 - ev_scored.stats.effective_dps / max(1.0, min_dps_floor))
            adj -= 250.0 + short_frac * 200.0
        if accept_fn is not None and ev_scored.ok and not accept_fn(ev_scored, sc.overall):
            adj -= 250.0
        if audit is not None:
            audit.append(dict(nodes=all_eval_nodes,choices=dict(a_choices or {}),ok=ev_scored.ok,
                              score=sc.overall,objective=adj))
        return ev_scored, sc, adj

    best_main = list(init_main)
    best_attr = dict(attr_choices)
    best_eval, best_score, best_obj = _eval_nodes(best_main, asc_nodes, best_attr)

    # Deterministic attribute repair once we see exact PoB2 ReqStr/ReqDex/ReqInt
    if best_eval.ok:
        repaired_attr, ev_rep = repair_attribute_choices(
            worker, game_data, cls, asc, main_gem, best_main, asc_nodes,
            current_choices=best_attr, eval_result=best_eval, stat_axis=stat_axis,
        )
        if repaired_attr != best_attr and ev_rep.ok:
            if active_payoff:
                ev_rep, sc_rep, obj_rep = _eval_nodes(best_main, asc_nodes, repaired_attr)
            else:
                sc_rep = score_evaluation(
                    ev_rep, tier, main_gem, estimated_divines,
                    campaign_mode=campaign_mode, combo_rotation_mult=combo_rotation_mult,
                    playstyle=playstyle,
                )
                obj_rep = sc_rep.overall
                if seed_nodes and respec_penalty_per_node > 0:
                    obj_rep -= len(set(seed_nodes) - set(best_main)) * respec_penalty_per_node
            if obj_rep >= best_obj - 0.5:
                prev_obj_rep = best_obj
                best_attr, best_eval, best_score, best_obj = repaired_attr, ev_rep, sc_rep, obj_rep
                if step_cb is not None and obj_rep > prev_obj_rep + 0.5:
                    try:
                        step_cb({
                            "phase": "tree",
                            "step": 0,
                            "total": max(1, int(iterations)),
                            "cand_score": round(float(sc_rep.overall), 1),
                            "best_score": round(float(sc_rep.overall), 1),
                            "dps": round(float(ev_rep.stats.effective_dps), 0),
                            "ehp": round(float(ev_rep.stats.total_ehp), 0),
                            "improved": True,
                            "nodes": list(best_main),
                            "message": "Repaired attribute travel nodes to meet gem/gear requirements",
                        })
                    except Exception:
                        pass

    if iterations <= 0 or max_passives <= 4:
        return TreeSolution(best_main, asc_nodes, best_attr, best_eval, best_score)

    # Live PoB2 Ascendancy Node Optimization before main tree SA (solves 0-keyword notables across all 23 ascendancies!)
    # Preserve user's chosen Ascendancy notables in keep_gear mode when seed_asc_nodes is explicitly provided.
    if not campaign_mode and ascendancy_points > 0 and not (preserve_seed_start and seed_asc_nodes):
        asc_nodes, best_eval, best_score, best_obj = optimize_ascendancy_nodes_live(
            game_data=game_data,
            asc=asc,
            max_points=ascendancy_points,
            main_nodes=best_main,
            attr_choices=best_attr,
            init_asc=asc_nodes,
            eval_fn=_eval_nodes,
            required_node_id=req_asc_nid,
            main_gem=main_gem,
            keywords=keywords,
            offense_profile=offense_profile,
            defense_profile=defense_profile,
            has_shield=has_shield,
            giants_blood_shield=giants_blood_shield,
            dual_wield=dual_wield,
            weapon_type=weapon_type,
            locked_asc_nodes=locked_asc_nodes,
        )
        best_attr, best_eval, best_score, best_obj = optimize_variant_choices_live(
            game_data=game_data,
            main_nodes=best_main,
            asc_nodes=asc_nodes,
            attr_choices=best_attr,
            eval_fn=_eval_nodes,
            main_gem=main_gem,
            keywords=keywords,
        )
        g = game_data.main_graph_for(asc.name, asc_nodes, extra_nodes=seed_nodes or ())

    # The endgame trainer supplies the ordinary level + quest allowance.
    # Additional points are earned only after settling on the live ascendancy.
    # Preserve smaller explicit budgets, imports and campaign milestone limits.
    if (not campaign_mode and not preserve_seed_start and not extra_ws_nodes
            and max_passives == tier.character_level - 1 + game_data.constants.get("campaignQuestPassives", 24)):
        max_passives += ascendancy_point_bonuses(game_data, asc_nodes, best_attr)[0]

    # Dynamic live mana-deficit & attribute-deficit boost: if the build is burning more mana/sec than
    # it recovers OR still has unmet STR/DEX/INT requirements after initial travel-node repair, inject
    # high-weight PoE2 0.5 sustain / attribute notables BEFORE building the SA candidate pool!
    if best_eval.ok:
        st_m = best_eval.stats
        mana_burn = st_m.effective_mana_drain_per_sec(max(0.5, st_m.speed))
        mana_rec = st_m.mana_regen + st_m.mana_leech_rate
        if mana_burn > max(20.0, mana_rec * 1.15):
            is_spell_m = "spell" in set(main_gem.tags) and "attack" not in set(main_gem.tags)
            has_archmage_m = any(
                "archmage" in str(b).lower() for b in (getattr(st_m, "active_buffs", None) or ())
            )
            if is_spell_m or has_archmage_m:
                s_mult = 1.25 if has_archmage_m else 1.0
                keywords = keywords + [
                    ("mana regeneration rate", 11.5 * s_mult),
                    ("mana cost efficiency", 12.0 * s_mult),
                    ("cost efficiency", 9.0 * s_mult),
                    ("arcane surge", 10.0 * s_mult),
                    ("maximum mana", 3.5),
                ]
            else:
                keywords = keywords + [
                    ("mana cost efficiency", 9.5),
                    ("cost efficiency of attacks", 10.5),
                    ("amount of mana leeched", 9.5),
                    ("mana regeneration rate", 8.0),
                    ("maximum mana", 4.0),
                ]
            if defense_profile not in ("es_hybrid", "ci_es", "ci_evasion_es"):
                keywords = keywords + [("mana costs converted to life costs", 6.5)]
        if st_m.req_str > st_m.str_val:
            keywords = keywords + [
                ("to strength", 9.5),
                ("increased strength", 12.0),
                ("to all attributes", 9.0),
                ("beef", 12.0),
            ]
        if st_m.req_dex > st_m.dex_val:
            keywords = keywords + [
                ("to dexterity", 9.5),
                ("increased dexterity", 12.0),
                ("to all attributes", 9.0),
            ]
        if st_m.req_int > st_m.int_val:
            keywords = keywords + [
                ("to intelligence", 9.5),
                ("increased intelligence", 12.0),
                ("to all attributes", 9.0),
            ]

    # Build a rich cross-tree candidate notable/jewel pool (up to 48 hops for deep SA!)
    deep_mode = iterations >= 25
    bfs_cutoff = 48 if deep_mode else 34
    dist_map = nx.single_source_shortest_path_length(g, root, cutoff=bfs_cutoff)
    pool_scored: list[tuple[float, int]] = []
    for nid, d in dist_map.items():
        if d == 0:
            continue
        meta = game_data.nodes.get(nid, {})
        if meta.get("isNotable") or meta.get("isJewelSocket"):
            v = score_node_relevance(meta, keywords, exclude_phrases)
            if v > 0.2:
                dist_decay = 0.09 if deep_mode else 0.14
                pool_scored.append((v / (1.0 + dist_decay * d), nid))
    pool_scored.sort(reverse=True)
    candidate_pool = [nid for _, nid in pool_scored[: (220 if deep_mode else 150)]]

    # PoB2-Grounded Live Node-Power Steiner-2Opt + Pareto Sweep (replaces cold keyword search!)
    sa_iterations = iterations
    np_candidate_pool: list[int] = []
    if (
        use_node_power
        and not campaign_mode
        and (respec_penalty_per_node <= 0.0 or preserve_seed_start)
        and max_passives >= 40
        and iterations >= 10
        and best_eval.ok
    ):
        try:
            from poe2_engine.milp_tree_solver import optimize_passive_tree_node_power

            np_rounds = 2 if iterations >= 30 else 1
            np_radius = 28 if iterations >= 30 else 24
            np_res = optimize_passive_tree_node_power(
                worker=worker,
                game_data=game_data,
                cls=cls,
                asc=asc,
                main_gem=main_gem,
                asc_nodes=asc_nodes,
                tier=tier,
                max_passives=max_passives,
                estimated_divines=estimated_divines,
                init_main=best_main,
                init_attr=best_attr,
                jewel_raw=jewel_raw,
                protected_nodes=protected_nodes,
                playstyle=playstyle,
                stat_axis=stat_axis,
                combo_rotation_mult=combo_rotation_mult,
                rounds=np_rounds,
                bfs_radius=np_radius,
                exclude_phrases=exclude_phrases,
                progress_cb=progress_cb,
                step_cb=step_cb,
                cancel_fn=cancel_fn,
                min_dps_floor=min_dps_floor,
                extra_ws_nodes=extra_ws_nodes,
                extra_ws_map=extra_ws_map,
                accept_fn=accept_fn,
                respec_penalty_per_node=respec_penalty_per_node,
                preserve_seed_mechanics=bool(preserve_seed_start and respec_penalty_per_node > 0.0),
            )
            if np_res.top_positive_notables:
                np_candidate_pool = list(np_res.top_positive_notables)
            if np_res.evaluation.ok:
                if active_payoff:
                    np_ev, np_sc, np_obj = _eval_nodes(
                        list(np_res.main_nodes), asc_nodes, dict(np_res.attribute_choices)
                    )
                else:
                    np_ev, np_sc, np_obj = np_res.evaluation, np_res.score, np_res.objective
                if np_ev.ok and np_obj > best_obj:
                    best_main = list(np_res.main_nodes)
                    best_attr = dict(np_res.attribute_choices)
                    best_eval = np_ev
                    best_score = np_sc
                    best_obj = np_obj
            # With global Steiner-2Opt already converged, only a short live SA polish is needed!
            if active_payoff:
                sa_iterations = min(iterations, 16 if iterations >= 25 else 10)
            else:
                sa_iterations = min(iterations, 12 if iterations >= 30 else 6)
            if progress_cb is not None:
                try:
                    progress_cb(f"Polishing winning global tree ({sa_iterations} SA steps)…")
                except Exception:
                    pass
        except Exception:
            pass

    if np_candidate_pool:
        candidate_pool = list(dict.fromkeys(np_candidate_pool + candidate_pool))[:220]

    cur_set = {root} | set(best_main)
    cur_obj = best_obj

    for step in range(sa_iterations):
        if cancel_fn is not None and cancel_fn():
            break
        temp = max(0.3, 4.5 * (1.0 - step / max(1, sa_iterations)))
        # Deeper SA performs periodic cross-tree branch jumps (larger prune + longer re-expansion hops)
        is_long_jump = deep_mode and (step % 4 == 0)
        if is_long_jump:
            drop_n = rng.randint(5, min(14, max(5, len(cur_set) // 5)))
            exp_branches = 3
            exp_hops = 12
        else:
            drop_n = rng.randint(2, min(8, max(2, len(cur_set) // 6)))
            exp_branches = 2
            exp_hops = 9

        mutated = _prune_leaves(g, root, cur_set, drop_n, rng, keywords, game_data.nodes, protected=protected_nodes)
        for _ in range(exp_branches):
            mutated = _expand_to_target(g, mutated, max_passives, candidate_pool, rng, max_hops=exp_hops)
        # Top off leftover unspent points so SA proposals compete apples-to-apples at full point cap!
        top_off_guard = 0
        while len(mutated) - 1 < max_passives and top_off_guard < 3:
            before_sz = len(mutated)
            mutated = _expand_to_target(g, mutated, max_passives, candidate_pool, rng, max_hops=6)
            if len(mutated) == before_sz:
                break
            top_off_guard += 1

        cand_main = [n for n in mutated if n != root][:max_passives]
        st = best_eval.stats
        cand_attr = auto_attribute_choices(
            game_data,
            cand_main,
            main_gem,
            req_str=st.req_str,
            req_dex=st.req_dex,
            req_int=st.req_int,
            have_str=st.str_val,
            have_dex=st.dex_val,
            have_int=st.int_val,
            existing_choices=best_attr,
            stat_axis=stat_axis,
        )
        ev, sc, obj = _eval_nodes(cand_main, asc_nodes, cand_attr)

        delta = obj - cur_obj
        if audit is not None:
            audit[-1].update(step=step,delta=delta,previous_best=best_obj,accepted=False)
        step_improved = False
        if delta > 0 or rng.random() < math.exp(delta / temp):
            if audit is not None:
                audit[-1]["accepted"]=True
            cur_set = {root} | set(cand_main)
            cur_obj = obj
            if obj > best_obj:
                best_main = cand_main
                best_attr = cand_attr
                best_eval = ev
                best_score = sc
                best_obj = obj
                step_improved = True
        if step_cb is not None and ev.ok:
            step_cb({
                "phase": "tree",
                "step": step + 1,
                "total": sa_iterations,
                "cand_score": round(float(sc.overall), 1),
                "best_score": round(float(best_score.overall), 1),
                "cand_dps": round(float(ev.stats.effective_dps), 0),
                "cand_ehp": round(float(ev.stats.total_ehp), 0),
                "dps": round(float(best_eval.stats.effective_dps), 0),
                "ehp": round(float(best_eval.stats.total_ehp), 0),
                "improved": step_improved,
                "best_nodes": list(best_main),
            })

    # PoB2-verified Keystone Exploration (CI, MoM, Glancing Blows, Iron Reflexes, Dance with Death, Blood Magic, etc.)
    if not campaign_mode and best_eval.ok and max_passives >= 40:
        best_main, best_attr, best_eval, best_score, best_obj = _explore_beneficial_keystones(
            game_data=game_data,
            g=g,
            root=root,
            main_gem=main_gem,
            defense_profile=defense_profile,
            max_passives=max_passives,
            keywords=keywords,
            best_main=best_main,
            best_attr=best_attr,
            best_eval=best_eval,
            best_score=best_score,
            best_obj=best_obj,
            asc_nodes=asc_nodes,
            eval_fn=_eval_nodes,
            max_hops=10 if deep_mode else 7,
            offense_profile=offense_profile,
            weapon_type=weapon_type,
            empty_offhand=empty_offhand,
            giants_blood_shield=need_giants_blood,
            protected=protected_nodes,
            has_shield=has_shield,
            stat_axis=stat_axis,
        )

    # PoB2-verified Dead Leaf Pruning & Reinvestment (eliminates 0%-DPS/0%-EHP dead leaf notables!)
    if not campaign_mode and best_eval.ok and len(best_main) >= 12:
        best_main, best_attr, best_eval, best_score, best_obj = prune_and_replace_dead_leaves(
            game_data=game_data,
            g=g,
            root=root,
            main_gem=main_gem,
            max_passives=max_passives,
            keywords=keywords,
            exclude_phrases=exclude_phrases,
            candidate_pool=candidate_pool,
            best_main=best_main,
            best_attr=best_attr,
            best_eval=best_eval,
            best_score=best_score,
            best_obj=best_obj,
            asc_nodes=asc_nodes,
            eval_fn=_eval_nodes,
            protected=protected_nodes,
            stat_axis=stat_axis,
        )

    # Final deterministic attribute repair so all travel nodes satisfy exact STR/DEX/INT requirements
    if best_eval.ok:
        rep_attr, rep_ev = repair_attribute_choices(
            worker, game_data, cls, asc, main_gem, best_main, asc_nodes,
            current_choices=best_attr, eval_result=best_eval, stat_axis=stat_axis,
        )
        if rep_attr != best_attr and rep_ev.ok:
            if active_payoff:
                rep_ev, rep_sc, _ = _eval_nodes(best_main, asc_nodes, rep_attr)
            else:
                rep_sc = score_evaluation(
                    rep_ev, tier, main_gem, estimated_divines,
                    campaign_mode=campaign_mode, combo_rotation_mult=combo_rotation_mult,
                    playstyle=playstyle,
                )
            best_attr, best_eval, best_score = rep_attr, rep_ev, rep_sc

    return TreeSolution(best_main, asc_nodes, best_attr, best_eval, best_score)


_DANCE_WITH_DEATH_WEAPONS = {
    "spear",
    "bow",
    "one hand sword",
    "one hand axe",
    "one hand mace",
    "dagger",
    "claw",
    "flail",
}


def _eligible_keystones(
    main_gem: GemInfo,
    defense_profile: str,
    eval_res: EvaluationResult,
    offense_profile: str = "",
    weapon_type: str = "",
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    has_shield: bool = False,
    glancing_uses_deflect: bool = False,
    has_dual_curse: bool = False,
    game_data: GameData | None = None,
) -> set[str]:
    """Identify PoE2 0.5 meta keystones compatible with this build's archetype to test live in PoB2."""
    tags = set(main_gem.tags)
    st = eval_res.stats
    wt_low = weapon_type.strip().lower()
    non_shield_wt = wt_low in ("bow", "crossbow", "quarterstaff", "staff", "talisman", "unarmed") or (
        "two hand" in wt_low and not giants_blood_shield
    )
    can_glancing_blows = (
        not empty_offhand
        and not non_shield_wt
        and (has_shield or giants_blood_shield or "shield" in tags or st.block_chance >= 15.0)
    )
    if glancing_uses_deflect:
        # Current Glancing Blows trades evasion for lucky deflection, regardless of block.
        can_glancing_blows = st.deflect_chance > 0

    allowed: set[str] = set()
    if defense_profile == "ci_es":
        allowed.add("Chaos Inoculation")
        if st.life_regen >= 35:
            allowed.add("Zealot's Oath")
    elif defense_profile == "ci_evasion_es":
        allowed.add("Chaos Inoculation")
        if can_glancing_blows:
            allowed.add("Glancing Blows")
    elif defense_profile == "es_hybrid":
        if st.energy_shield >= 1800:
            allowed.add("Chaos Inoculation")
        if not st.chaos_immune and not getattr(st, "eternal_life", False) and st.mana_unreserved >= 1200.0:
            allowed.add("Mind Over Matter")
        if st.life_regen >= 35 and not st.chaos_immune:
            allowed.add("Zealot's Oath")
        if not st.chaos_immune:
            allowed.add("Eldritch Battery")
    elif defense_profile == "evasion_es":
        if st.energy_shield >= 1800:
            allowed.add("Chaos Inoculation")
        if can_glancing_blows:
            allowed.add("Glancing Blows")
        if not st.chaos_immune and not getattr(st, "eternal_life", False) and st.mana_unreserved >= 1200.0:
            allowed.add("Mind Over Matter")
    elif defense_profile == "life_evasion":
        if can_glancing_blows:
            allowed.add("Glancing Blows")
        allowed.add("Iron Reflexes")
    else:
        if can_glancing_blows:
            allowed.add("Glancing Blows")
        allowed.add("Iron Reflexes")
        allowed.add("Eternal Youth")

    if "totem" in tags:
        allowed.add("Ancestral Bond")
    # Wildsurge Incantation grants 50% more damage at 75% less duration: allow on Plant spells (incl. Entangle),
    # but exclude sustained Storms (collapses multi-storm overlap 6.0s -> 1.5s and 4x-multiplies Infusion burn).
    if "plant" in tags and "storm" not in tags:
        allowed.add("Wildsurge Incantation")
    if "fire" in tags and "spell" in tags:
        allowed.add("Blackflame Covenant")
    if "attack" in tags:
        from .charge_cycle import needs_frenzy
        if not (hasattr(game_data, "gem_has_skill_type") and needs_frenzy(game_data, main_gem)):
            allowed.add("Resonance")
        gem_wts = " ".join(main_gem.weapon_types).lower()
        if empty_offhand and (
            wt_low in _DANCE_WITH_DEATH_WEAPONS
            or (not wt_low and any(w in gem_wts for w in ("spear", "bow", "sword", "axe", "mace", "dagger", "claw", "flail")))
        ):
            allowed.add("Dance with Death")
        if giants_blood_shield or ("melee" in tags and ("mace" in gem_wts or "slam" in tags)):
            allowed.add("Giant's Blood")
        if ("melee" in tags and "physical" in tags) or offense_profile == "bleed":
            allowed.add("Crimson Assault")
        # Non-ES life-leech/life-regen attacks can live-test Blood Magic (solves mana starvation OR unlocks Atalui's Bloodletting!)
        mana_burn = st.effective_mana_drain_per_sec(max(0.5, st.speed))
        mana_rec = st.mana_regen + st.mana_leech_rate
        life_rec = st.life_leech_rate + st.life_regen
        if (
            defense_profile not in ("es_hybrid", "ci_es", "ci_evasion_es")
            and st.life >= 1400.0
            and (
                (mana_burn > max(25.0, mana_rec * 1.35) and life_rec >= mana_burn * 0.50)
                or (
                    defense_profile == "life_armour"
                    and "melee" in tags
                    and st.life >= 2200.0
                    and life_rec >= max(35.0, mana_burn * 0.55)
                )
            )
        ):
            allowed.add("Blood Magic")
    if offense_profile == "bleed":
        allowed.add("Crimson Assault")
    if glancing_uses_deflect and can_glancing_blows:
        allowed.add("Glancing Blows")
    if has_dual_curse:
        allowed.add("Whispers of Doom")
    return allowed


def _explore_beneficial_keystones(
    game_data: GameData,
    g: nx.Graph,
    root: int,
    main_gem: GemInfo,
    defense_profile: str,
    max_passives: int,
    keywords: list[tuple[str, float]],
    best_main: list[int],
    best_attr: dict[str, int],
    best_eval: EvaluationResult,
    best_score: BuildScore,
    best_obj: float,
    asc_nodes: list[int],
    eval_fn: Any,
    max_hops: int = 7,
    offense_profile: str = "",
    weapon_type: str = "",
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    protected: set[int] | None = None,
    has_shield: bool = False,
    stat_axis: str = "",
    has_dual_curse: bool = False,
) -> tuple[list[int], dict[str, int], EvaluationResult, BuildScore, float]:
    """Test nearby compatible PoE2 Keystones directly in PoB2 and keep any that strictly raise score."""
    eligible_names = _eligible_keystones(
        main_gem, defense_profile, best_eval,
        offense_profile=offense_profile, weapon_type=weapon_type,
        empty_offhand=empty_offhand, giants_blood_shield=giants_blood_shield,
        has_shield=has_shield,
        glancing_uses_deflect=any(
            "chance to deflect is lucky" in line.lower()
            for line in game_data.nodes.get(19288, {}).get("stats", ())
        ),
        has_dual_curse=has_dual_curse,
        game_data=game_data,
    )
    if not eligible_names:
        return best_main, best_attr, best_eval, best_score, best_obj

    prot = set(protected or ())
    prot.add(64601)
    if giants_blood_shield:
        prot.add(32349)
    if defense_profile in ("ci_es", "ci_evasion_es"):
        prot.add(56349)

    is_spark_eb = (
        main_gem.name.strip().lower() == "spark"
        and defense_profile == "es_hybrid"
        and "Eldritch Battery" in eligible_names
    )
    priority_ks = (
        ("Dance with Death" in eligible_names and empty_offhand)
        or ("Giant's Blood" in eligible_names and giants_blood_shield)
        or ("Crimson Assault" in eligible_names and offense_profile == "bleed")
        or ("Blood Magic" in eligible_names)
        or is_spark_eb
    )
    eff_max_hops = max(max_hops, 18) if priority_ks else max_hops
    cur_set = {root} | set(best_main)
    # Multi-source BFS up to eff_max_hops from current allocated tree to find reachable compatible Keystones
    dists: dict[int, int] = {u: 0 for u in cur_set}
    parent: dict[int, int] = {}
    frontier = list(cur_set)
    for depth in range(1, eff_max_hops + 1):
        nxt: list[int] = []
        for u in frontier:
            for v in g.neighbors(u):
                if v not in dists:
                    dists[v] = depth
                    parent[v] = u
                    nxt.append(v)
        frontier = nxt

    ks_targets: list[tuple[int, int]] = []
    for nid, d in dists.items():
        if d == 0:
            continue
        meta = game_data.nodes.get(nid, {})
        kname = str(meta.get("name", ""))
        if meta.get("isKeystone") and kname in eligible_names:
            is_pri = (
                (kname == "Dance with Death" and empty_offhand)
                or (kname == "Giant's Blood" and giants_blood_shield)
                or (kname == "Crimson Assault" and offense_profile == "bleed")
                or (kname == "Blood Magic")
                or (kname == "Eldritch Battery" and is_spark_eb)
            )
            if d <= max_hops or (is_pri and d <= eff_max_hops):
                ks_targets.append((0 if is_pri else d, nid))
    ks_targets.sort()

    for _pri, ks_id in ks_targets[:6]:
        # Reconstruct path from current allocated set to ks_id (guard against stale parent after a previous keystone adoption)
        if ks_id in cur_set:
            continue
        ks_nm_cand = str((game_data.nodes.get(ks_id) or {}).get("name", ""))
        # Never pair Chaos Inoculation (56349) with Mind Over Matter (45918) unless Eldritch Battery (57513) is allocated,
        # and never allocate Chaos Inoculation onto a tree containing Heavy Buffer (27491, 5% ES bypass)
        if ks_nm_cand == "Mind Over Matter" and 56349 in cur_set and 57513 not in cur_set:
            continue
        if ks_nm_cand == "Chaos Inoculation" and (27491 in cur_set or (45918 in cur_set and 57513 not in cur_set)):
            continue
        path: list[int] = []
        node = ks_id
        stale = False
        while node not in cur_set:
            path.append(node)
            if node not in parent:
                stale = True
                break
            node = parent[node]
        if stale:
            continue
        path.reverse()
        need = len(path)
        if need <= 0 or need > eff_max_hops:
            continue

        # Prune `need` lowest-relevance leaf nodes from cur_set (preserving connectivity, path root, & protected nodes)
        path_root = node
        trial_set = set(cur_set)
        pruned_ok = True
        for _ in range(need):
            leaves = [
                n for n in trial_set
                if n != root and n != path_root and n not in prot and sum(1 for nb in g.neighbors(n) if nb in trial_set) <= 1
            ]
            if not leaves:
                pruned_ok = False
                break
            leaves.sort(key=lambda n: score_node_relevance(game_data.nodes.get(n, {}), keywords))
            trial_set.remove(leaves[0])
        if not pruned_ok:
            continue

        for pnode in path:
            trial_set.add(pnode)
        cand_main = [n for n in trial_set if n != root][:max_passives]
        st = best_eval.stats
        cand_attr = auto_attribute_choices(
            game_data, cand_main, main_gem,
            req_str=st.req_str, req_dex=st.req_dex, req_int=st.req_int,
            have_str=st.str_val, have_dex=st.dex_val, have_int=st.int_val,
            existing_choices=best_attr,
            stat_axis=stat_axis,
        )
        ev, sc, obj = eval_fn(cand_main, asc_nodes, cand_attr)
        if not ev.ok:
            continue
        if ks_nm_cand == "Blood Magic":
            from poe2_engine.verifier import has_unfunded_life_cost_drain
            if has_unfunded_life_cost_drain(ev.stats):
                continue
        # A profitable route can hide a harmful last point. Test the same
        # connecting passives without the optional defensive keystone.
        if ks_nm_cand in {"Eldritch Battery", "Chaos Inoculation", "Glancing Blows"}:
            without = [n for n in cand_main if n != ks_id]
            alt, _, alt_obj = eval_fn(without, asc_nodes, cand_attr)
            if alt.ok and (obj <= alt_obj or ev.stats.total_ehp < alt.stats.total_ehp * 0.85):
                continue
        # Keep keystone only if it strictly improves PoB2 score without breaking DPS
        # (No synthetic Whispers of Doom bonus when the build does not actually run >=2 curses.)
        # (and never let Iron Reflexes / Mind Over Matter gut total EHP!)
        ehp_ok_ks = (
            ks_nm_cand not in ("Iron Reflexes", "Mind Over Matter", "Eldritch Battery", "Chaos Inoculation", "Glancing Blows")
            or ev.stats.total_ehp >= best_eval.stats.total_ehp * 0.85
        )
        if ev.ok and ehp_ok_ks and ev.stats.effective_dps >= best_eval.stats.effective_dps * 0.85 and obj > best_obj + 0.5:
            best_main = cand_main
            best_attr = cand_attr
            best_eval = ev
            best_score = sc
            best_obj = obj
            # Stop after adopting 1 synergistic keystone per tree pass so parent/BFS stays strictly valid
            break

    return best_main, best_attr, best_eval, best_score, best_obj


def _mapping_keywords_for_skill(gem: GemInfo, weapon_type: str, defense_profile: str) -> list[tuple[str, float]]:
    """Keywords prioritizing clear speed, AoE, projectile coverage, movement speed, and on-kill sustain (Weapon Set 2)."""
    base = _keywords_for_skill(gem, weapon_type, defense_profile)
    map_boosts: list[tuple[str, float]] = [
        ("area of effect", 7.5),
        ("movement speed", 6.5),
        ("projectile speed", 4.5),
        ("additional projectile", 7.0),
        ("pierce", 4.5),
        ("chain", 5.0),
        ("fork", 4.5),
        ("on kill", 4.8),
        ("per enemy killed", 4.8),
        ("attack speed", 4.0),
        ("cast speed", 4.0),
        ("energy shield recharge", 3.2),
        ("deflection", 3.2),
        ("evasion", 2.5),
    ]
    return base + map_boosts


_ATTR_STAT_RE = re.compile(
    r"(?:\+\d+\s+to\s+(?:any\s+attribute|all\s+attributes|strength|dexterity|intelligence)"
    r"|\b\d+%\s+increased\s+(?:attributes|all\s+attributes|strength|dexterity|intelligence))\b",
    re.IGNORECASE,
)


def is_trunk_protected_node(node: dict[str, Any] | None, *, allow_attribute_bridge: bool = False) -> bool:
    """Return True if `node` must remain on the shared trunk (`allocMode=0`) and never enter `WS1`/`WS2`.

    Enforces PoE2 client laws (no Keystones, `isJewelSocket`, or `containJewelSocket` in Weapon Sets) and
    trunk survival invariance (no player Life/ES/Mana/Armour/Evasion/Block/Deflect/Resistances/Thresholds/Spirit
    or Minion Life/Resistances split across weapon sets, and no `+Attribute` nodes peeled into `WS1` or left as
    dangling `WS2` leaf tips).
    """
    if not node:
        return True
    if (
        node.get("isKeystone")
        or node.get("isJewelSocket")
        or node.get("containJewelSocket")
        or node.get("isClassStart")
        or node.get("isAscendancyStart")
        or node.get("ascendancyName")
    ):
        return True
    if not allow_attribute_bridge and node.get("isAttribute"):
        return True

    for raw_st in (node.get("stats") or ()):
        s_low = str(raw_st or "").strip().lower()
        if not s_low:
            continue
        if not allow_attribute_bridge and _ATTR_STAT_RE.search(s_low):
            return True
        # Player core pools, recovery, thresholds, flasks/charms, and damage-taken mitigation
        if (
            any(pk in s_low for pk in ("maximum life", "maximum energy shield", "maximum mana", "to maximum"))
            and not any(ek in s_low for ek in ("their maximum", "enemy", "enemies", "when you use a warcry"))
        ):
            return True
        if any(
            pk in s_low
            for pk in (
                "damage is taken from",
                "damage taken",
                "recoup",
                "stun threshold",
                "ailment threshold",
                "faster start of energy shield",
                "energy shield recharge",
                "energy shield recovery",
                "life regeneration",
                "life recovery",
                "regenerate",
                "flask",
                "charm",
                "cannot be electrocuted",
                "cannot be frozen",
                "cannot be stunned",
                "reduced effect of shock on you",
                "reduced effect of chill on you",
                "reduced effect of curses on you",
                "to spirit",
                "increased spirit",
                "reservation efficiency",
                "less spirit reservation",
            )
        ):
            return True
        # Energy Shield / Armour / Evasion / Block / Deflect (excluding offensive bypass/break/enemy stats)
        if "energy shield" in s_low and not any(
            ok in s_low for ok in ("bypasses energy shield", "enemy", "enemies", "penetrat", "ignore")
        ):
            return True
        if "armour" in s_low and not any(
            ok in s_low for ok in ("armour break", "break ", "broken", "enemy", "enemies", "penetrat", "ignore")
        ):
            return True
        if "evasion" in s_low and not any(ok in s_low for ok in ("enemy", "enemies", "ignore")):
            return True
        if "block" in s_low and not any(ok in s_low for ok in ("enemy", "enemies", "cannot block")):
            return True
        if "deflect" in s_low:
            return True
        # Player resistances (excluding penetration, exposure, and enemy resistance reduction)
        if "resistance" in s_low and not any(
            ok in s_low for ok in ("penetrat", "exposure", "enemy", "enemies", "curse", "hex", "lower")
        ):
            return True
        # Minion max life / resistances / revive (swapping off Minion Life chunks persistent minions!)
        if "minion" in s_low and any(
            mk in s_low for mk in ("maximum life", "resistance", "revive", "regenerate", "recoup", "armour", "evasion", "block")
        ):
            return True
    return False


def ascendancy_point_bonuses(game_data, allocated, choices=None):
    """Return granted ordinary points and conversions to weapon-set points separately.

    Multiple-choice variants expose all alternatives in the parent text. Read only
    the selected effect, or use a conservative minimum if no effect was specified.
    """
    ordinary = converted = 0
    for nid in set(map(int, allocated)):
        node = game_data.nodes.get(nid, {})
        if not node.get("ascendancyName"):
            continue
        options = node.get("variantOptions") or [node]
        selected = (choices or {}).get(str(nid), (choices or {}).get(nid))
        if selected is not None:
            options = [v for v in options if v.get("effectId") == selected] or options
        amounts = []
        for option in options:
            extra = sets = 0
            for line in option.get("stats", ()):
                if match := re.fullmatch(r"Grants (\d+) Passive Skill Points?", line, re.I):
                    extra += int(match[1])
                if match := re.fullmatch(r"(\d+) Passive Skill Points? become Weapon Set Skill Points?", line, re.I):
                    sets += int(match[1])
            amounts.append((extra, sets))
        ordinary += min(a for a, _ in amounts)
        converted += min(b for _, b in amounts)
    return ordinary, converted


def max_weapon_set_points_for_level(
    char_level: int,
    asc_nodes: list[int] | set[int] | tuple[int, ...] = (),
) -> int:
    """Return maximum legal Weapon Set passive points at `char_level` (4 per Act across Acts 1-6 + Ascendancy bonuses)."""
    if char_level < 14:
        base_pts = 0
    elif char_level < 28:
        base_pts = 4
    elif char_level < 42:
        base_pts = 8
    elif char_level < 50:
        base_pts = 12
    elif char_level < 58:
        base_pts = 16
    elif char_level < 63:
        base_pts = 20
    else:
        base_pts = 24
    asc_set = {int(x) for x in (asc_nodes or ())}
    if 8272 in asc_set:  # Witchhunter: Weapon Master (+100 Weapon Set points)
        base_pts += 100
    if 50042 in asc_set:  # Master at Arms: Manifold Master (+6 Weapon Set points)
        base_pts += 6
    return base_pts


def _pure_clear_ws2_keywords(gem: GemInfo, weapon_type: str) -> list[tuple[str, float]]:
    """Purely offensive / AoE / clear / speed keywords for Set-2 Clear skills (zero defensive stats)."""
    tags = {str(t).lower() for t in (gem.tags or ())}
    kws: list[tuple[str, float]] = [
        ("area of effect", 9.0),
        ("area damage", 6.5),
        ("movement speed", 9.0),
        ("on kill", 5.5),
    ]
    if "projectile" in tags:
        kws.extend([("projectile speed", 7.0), ("projectile damage", 5.5), ("chain", 7.5), ("pierce", 6.5), ("fork", 6.5)])
    if "spell" in tags:
        kws.extend([("cast speed", 6.5), ("spell damage", 5.5)])
    elif "attack" in tags:
        kws.extend([("attack speed", 6.5), ("attack damage", 5.5)])
    for el in ("fire", "cold", "lightning", "chaos", "physical"):
        if el in tags:
            kws.append((f"{el} damage", 5.0))
    return kws


def classify_weapon_set2_candidates(
    skills: list[dict[str, Any]] | None,
    game_data: GameData | None,
    *,
    asc_nodes: list[int] | set[int] | tuple[int, ...] = (),
    one_button: bool = False,
) -> dict[str, Any]:
    """Identify which non-Spirit active skill group(s) can trigger Weapon Set 2 and their PoB2 scaling keywords."""
    empty = {
        "mode": "none",
        "group_indices": [],
        "skill_names": [],
        "ws1_label": "",
        "ws2_label": "",
        "keywords": [],
        "recast_interval": 8.0,
    }
    if one_button or not skills or len(skills) < 2 or game_data is None:
        return empty

    asc_set = {int(x) for x in (asc_nodes or ())}
    has_martial_master = 61586 in asc_set

    # 1. Explicit Set-2 Clear group takes priority if present
    for idx, grp in enumerate(skills[1:], start=1):
        if grp.get("enabled") is False:
            continue
        lbl = str(grp.get("label") or "").strip()
        gms = grp.get("gems") or []
        if not gms:
            continue
        lead_nm = str(gms[0].get("name") or gms[0].get("n") or "").strip()
        if lbl.lower().startswith("set-2 clear") and lead_nm:
            g_clear = game_data.gems_by_name.get(lead_nm)
            if g_clear is not None:
                return {
                    "mode": "clear",
                    "group_indices": [idx],
                    "skill_names": [lead_nm],
                    "ws1_label": "Weapon Set 1 (Boss)",
                    "ws2_label": f"Weapon Set 2 (Clear: {lead_nm})",
                    "keywords": _pure_clear_ws2_keywords(g_clear, ""),
                    "recast_interval": 4.0,
                }

    # 2. Active Snapshot / Debuff Utility Groups (Warcry, self-cast Curse, self-cast Mark, Exposure/Sigil/Offering)
    picked_indices: list[int] = []
    picked_names: list[str] = []
    role_tags: list[str] = []
    kws: list[tuple[str, float]] = []
    min_interval = 9.0

    for idx, grp in enumerate(skills[1:], start=1):
        if grp.get("enabled") is False:
            continue
        lbl = str(grp.get("label") or "").strip()
        lbl_low = lbl.lower()
        gms = grp.get("gems") or []
        if not gms:
            continue
        lead_nm = str(gms[0].get("name") or gms[0].get("n") or "").strip()
        if not lead_nm:
            continue
        lead_low = lead_nm.lower()
        g_obj = game_data.gems_by_name.get(lead_nm)
        # Do not assume the reservation targets or spike survive a weapon swap.
        if game_data.gem_has_skill_type(g_obj, "Offering"):
            continue
        if g_obj is None or g_obj.is_support or g_obj.spirit_cost > 0:
            continue
        # Skip passive auras, Blasphemy, Muster minions, rapid spam Detonators, Trigger meta-gems, and non-Martial-Master Combo consumers
        if (
            lbl_low.startswith(("passive aura", "muster minion", "minion army", "trigger", "detonator ("))
            or lead_low in ("blasphemy", "hand of chayula", "tempest bell")
            and not (lead_low == "tempest bell" and has_martial_master)
        ):
            continue
        g_tags = {str(t).lower() for t in (g_obj.tags or ())}
        is_warcry_grp = "warcry" in g_tags or lbl_low.startswith("warcry")
        if "meta" in g_tags or "persistent" in g_tags or ("trigger" in g_tags and not is_warcry_grp):
            continue

        if is_warcry_grp:
            picked_indices.append(idx)
            picked_names.append(lead_nm)
            if "Warcry" not in role_tags:
                role_tags.append("Warcry")
            kws.extend([
                ("warcry", 12.0),
                ("warcries", 12.0),
                ("empowered attack", 9.5),
                ("cooldown recovery", 6.5),
                ("skill effect duration", 4.5),
            ])
            min_interval = min(min_interval, 6.0)
        elif "curse" in g_tags or lbl_low.startswith("curse ("):
            picked_indices.append(idx)
            picked_names.append(lead_nm)
            if "Curse" not in role_tags:
                role_tags.append("Curse")
            kws.extend([
                ("curse magnitude", 13.0),
                ("effect of your curses", 13.0),
                ("curses have", 11.0),
                ("curse duration", 6.0),
                ("curse", 8.5),
                ("skill effect duration", 5.0),
                ("cast speed", 3.5),
            ])
            min_interval = min(min_interval, 8.0)
        elif "mark" in g_tags or lead_low.endswith("mark") or lbl_low.startswith("mark"):
            picked_indices.append(idx)
            picked_names.append(lead_nm)
            if "Mark" not in role_tags:
                role_tags.append("Mark")
            kws.extend([
                ("mark skills", 13.0),
                ("effect of marks", 13.0),
                ("marked enemy", 11.0),
                ("mark", 9.0),
                ("magnitude of shock", 8.5),
                ("effect of shock", 8.5),
                ("skill effect duration", 4.5),
            ])
            min_interval = min(min_interval, 8.0)
        elif lead_low in ("sigil of power", "frost bomb", "orb of storms", "solar orb", "pain offering", "bone offering", "soul offering", "thunderstorm", "eye of winter", "flame wall") or lbl_low.startswith(("exposure (", "pain offering", "sigil")):
            picked_indices.append(idx)
            picked_names.append(lead_nm)
            r_lbl = "Offering" if "offering" in lead_low else ("Sigil" if "sigil" in lead_low else "Exposure")
            if r_lbl not in role_tags:
                role_tags.append(r_lbl)
            kws.extend([
                ("exposure", 11.0),
                ("offering", 11.5) if "offering" in lead_low else ("magnitude of shock", 8.0),
                ("effect of shock", 8.0),
                ("skill effect duration", 7.0),
                ("cooldown recovery", 5.5),
                ("area of effect", 4.0),
                ("cast speed", 3.5),
            ])
            min_interval = min(min_interval, 7.5)
        elif lead_low in ("charged staff", "barrage", "emergency reload"):
            picked_indices.append(idx)
            picked_names.append(lead_nm)
            if "Empower" not in role_tags:
                role_tags.append("Empower")
            kws.extend([
                ("skill effect duration", 8.5),
                ("cooldown recovery", 8.5),
                ("magnitude of shock", 6.5),
                ("effect of shock", 6.5),
            ])
            min_interval = min(min_interval, 8.0)

    if not picked_indices:
        return empty

    # Cap at top 2 Set-2 utility groups so rotation swaps stay crisp and infrequent
    if len(picked_indices) > 2:
        picked_indices = picked_indices[:2]
        picked_names = picked_names[:2]
        role_tags = role_tags[:2]

    role_str = " + ".join(role_tags[:2]) if role_tags else picked_names[0]
    return {
        "mode": "utility_snapshot",
        "group_indices": picked_indices,
        "skill_names": picked_names,
        "ws1_label": "Weapon Set 1 (Main DPS)",
        "ws2_label": f"Weapon Set 2 ({role_str})",
        "keywords": kws,
        "recast_interval": max(4.5, min_interval),
    }


def bind_weapon_set_skills_in_spec(
    skills: list[dict[str, Any]],
    weapon_sets: dict[str, int] | None,
    game_data: GameData | None,
    *,
    asc_nodes: list[int] | set[int] | tuple[int, ...] = (),
    one_button: bool = False,
) -> dict[str, Any]:
    """Assign `set1`/`set2` flags on `skills` whenever `weapon_sets` contains Set-2 nodes.

    Returns the `classify_weapon_set2_candidates` metadata dict. If no legal Set-2 skill group exists
    (e.g. `one_button=True`), clears all `set1`/`set2` restrictions and signals `"mode": "none"`.
    """
    has_ws2_nodes = bool(weapon_sets and any(int(v) == 2 for v in weapon_sets.values()))
    if not has_ws2_nodes:
        return {
            "mode": "none",
            "group_indices": [],
            "skill_names": [],
            "ws1_label": "",
            "ws2_label": "",
            "keywords": [],
            "recast_interval": 8.0,
        }
    cand = classify_weapon_set2_candidates(skills, game_data, asc_nodes=asc_nodes, one_button=one_button)
    if cand["mode"] == "none" or not cand["group_indices"]:
        for grp in skills:
            grp.pop("set1", None)
            grp.pop("set2", None)
        return cand

    ws2_idx_set = set(cand["group_indices"])
    for idx, grp in enumerate(skills):
        if idx == 0:
            grp["set1"] = True
            grp["set2"] = False
        elif idx in ws2_idx_set:
            grp["set1"] = False
            grp["set2"] = True
        else:
            # Spirit reservations, triggers, combos, and general utilities remain valid across both sets
            grp["set1"] = True
            grp["set2"] = True
    return cand


def optimize_weapon_set_split(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    tier: BudgetTier,
    estimated_divines: float,
    base_solution: TreeSolution,
    ws_points: int = 16,
    map_iterations: int = 8,
    rng_seed: int = 777,
    playstyle: str = "balanced",
    *,
    loaded_spec: dict[str, Any] | None = None,
    one_button: bool = False,
    combo_rotation_mult: float = 1.0,
) -> TreeSolution:
    """Optimize PoE2's Dual Weapon-Set Passive Points with strict Trunk Invariance & PoB2 Cross-Set Verification.

    Ground Rules:
      1. Trunk Invariance: Never place Keystones, Jewel Sockets (`isJewelSocket` / `containJewelSocket`),
         Player Defenses/Resists/Block/Spirit, or Minion Life/Resists in `WS1` or `WS2`, and never peel
         `+Attribute` nodes out of the trunk. Verify in PoB2 that both Set 1 and Set 2 independently satisfy
         all attribute requirements, Spirit reservations, resistances, and >=98.5% trunk EHP.
      2. Triggerable Set-2 Skill Binding: Only split when an active non-Spirit Set-2 skill group (`Warcry`,
         `Curse`, `Mark`, `Exposure`/`Sigil`/`Offering`, or `Set-2 Clear`) is bound (`set1=False, set2=True`).
         1-Button builds always keep a 100% unified trunk (`0/0` split).
      3. Variable Split Size (`k` in 6..24) & `250ms` Swap Animation Duty-Cycle Gate: Tests compact split sizes
         and commits a split ONLY if PoB2 proves a net >= +2.0% paid Boss DPS gain (after paying the 0.50s
         round-trip weapon-swap animation per utility recast cycle) or a genuine Set-2 Clear upgrade.
    """
    eff_cap = min(
        int(ws_points),
        max_weapon_set_points_for_level(tier.character_level, base_solution.ascendancy_nodes),
    )
    if one_button or eff_cap < 4 or len(base_solution.main_nodes) < 24 or not base_solution.evaluation.ok:
        return base_solution

    spec_skills = list((loaded_spec or {}).get("skills") or [])
    cand_meta = classify_weapon_set2_candidates(
        spec_skills,
        game_data,
        asc_nodes=base_solution.ascendancy_nodes,
        one_button=one_button,
    )
    if cand_meta["mode"] == "none" or not cand_meta["group_indices"]:
        return base_solution

    g = game_data.main_graph_for(asc.name, base_solution.ascendancy_nodes)
    root = cls.start_node_id
    if root not in g:
        return base_solution

    rng = random.Random(rng_seed)
    ws2_kws: list[tuple[str, float]] = list(cand_meta["keywords"])
    boss_kws = _keywords_for_skill(main_gem, weapon_type, defense_profile)

    base_ev = base_solution.evaluation
    base_dps = float(base_ev.stats.effective_dps or 0.0)
    base_ehp = float(base_ev.stats.total_ehp or 0.0)
    if base_dps <= 1.0:
        return base_solution

    has_ci_core = 56349 in ({root} | set(base_solution.main_nodes))
    es_bypass_nids: set[int] = (
        {
            int(nid)
            for nid, nd in game_data.nodes.items()
            if "bypasses energy shield" in " ".join(str(s) for s in (nd.get("stats") or ())).lower()
        }
        if has_ci_core
        else set()
    )

    # Bind Set 1 / Set 2 skill checkboxes in the live worker so PoB2's CalcSetup cross-set evaluator is active!
    if loaded_spec is not None:
        bound_spec = copy.deepcopy(loaded_spec)
        bound_Skills = bound_spec.get("skills") or []
        ws2_idx_set = set(cand_meta["group_indices"])
        for idx_s, grp_s in enumerate(bound_Skills):
            if idx_s == 0:
                grp_s["set1"], grp_s["set2"] = True, False
            elif idx_s in ws2_idx_set:
                grp_s["set1"], grp_s["set2"] = False, True
            else:
                grp_s["set1"], grp_s["set2"] = True, True
        bound_spec["includeExports"] = False
        worker.evaluate_spec(bound_spec)

    def _restore_unsplit_worker() -> None:
        if loaded_spec is not None:
            clean_spec = copy.deepcopy(loaded_spec)
            for grp_s in (clean_spec.get("skills") or ()):
                grp_s.pop("set1", None)
                grp_s.pop("set2", None)
            clean_spec["weaponSets"] = {}
            clean_spec["activeWeaponSet"] = 1
            clean_spec["includeExports"] = False
            worker.evaluate_spec(clean_spec)
        else:
            worker.evaluate_tree_fast(
                cls.id, asc.id, base_solution.all_nodes, base_solution.attribute_choices,
                weapon_sets={}, active_weapon_set=1,
            )

    def _clean_ws2_notable_score(meta: dict[str, Any]) -> float:
        """Score a Set-2 utility/clear notable while ignoring 'reduced/less skill effect duration' false matches."""
        raw_stats = [str(s or "") for s in (meta.get("stats") or ())]
        if cand_meta["mode"] == "utility_snapshot":
            filtered_stats = [
                s for s in raw_stats
                if not ("skill effect duration" in s.lower() and ("reduced " in s.lower() or "less " in s.lower()))
            ]
            if not filtered_stats:
                return 0.0
            meta_clean = dict(meta, stats=filtered_stats)
            return score_node_relevance(meta_clean, ws2_kws)
        return score_node_relevance(meta, ws2_kws)

    # Pre-rank reachable strictly non-defensive WS2 target notables across the whole web
    dist_from_root = nx.single_source_shortest_path_length(g, root, cutoff=28)
    ws2_notable_cands: list[tuple[float, int]] = []
    for nid, d in dist_from_root.items():
        if d == 0 or nid in es_bypass_nids:
            continue
        meta = game_data.nodes.get(nid, {})
        if not meta.get("isNotable") or is_trunk_protected_node(meta, allow_attribute_bridge=False):
            continue
        v = _clean_ws2_notable_score(meta)
        if v >= 6.0:
            ws2_notable_cands.append((v / (1.0 + 0.12 * d), nid))
    ws2_notable_cands.sort(reverse=True)
    cand_pool_all = [nid for _, nid in ws2_notable_cands[:80]]
    if not cand_pool_all:
        _restore_unsplit_worker()
        return base_solution

    # Round-trip weapon swap duty-cycle multiplier (2 * 250ms = 0.50s base swap per utility recast window)
    recast_int = float(cand_meta["recast_interval"])
    n_swaps_per_cycle = 1.0 if len(cand_meta["group_indices"]) == 1 else 1.25
    swap_overhead_s = 0.50 * n_swaps_per_cycle
    swap_duty_mult = recast_int / (recast_int + swap_overhead_s)

    def _set_passes_invariants(ev_chk: EvaluationResult) -> bool:
        if not ev_chk.ok:
            return False
        st_c = ev_chk.stats
        if (
            st_c.str_val + 0.5 < st_c.req_str
            or st_c.dex_val + 0.5 < st_c.req_dex
            or st_c.int_val + 0.5 < st_c.req_int
        ):
            return False
        if st_c.spirit_unreserved < -1e-4:
            return False
        if st_c.total_ehp < base_ehp * 0.985:
            return False
        if (
            st_c.fire_res < base_ev.stats.fire_res - 0.5
            or st_c.cold_res < base_ev.stats.cold_res - 0.5
            or st_c.lightning_res < base_ev.stats.lightning_res - 0.5
            or (not getattr(st_c, "chaos_immune", False) and st_c.chaos_res < base_ev.stats.chaos_res - 0.5)
        ):
            return False
        return True

    # Peel up to `max_peel` strictly offensive leaf nodes from `main_nodes` in priority order
    max_peel = min(eff_cap, 20, max(4, len(base_solution.main_nodes) // 5))
    peel_core = {root} | set(base_solution.main_nodes)
    ordered_peels: list[int] = []
    for _ in range(max_peel):
        leaves = [
            n
            for n in peel_core
            if n != root
            and not is_trunk_protected_node(game_data.nodes.get(n, {}), allow_attribute_bridge=False)
            and sum(1 for nb in g.neighbors(n) if nb in peel_core) <= 1
        ]
        if not leaves:
            break
        # Peel lowest-impact offensive leaves first so WS1 loses minimal Boss DPS when Set 2 is active
        leaves.sort(
            key=lambda n: (
                1 if game_data.nodes.get(n, {}).get("isNotable") else 0,
                score_node_relevance(game_data.nodes.get(n, {}), boss_kws),
            )
        )
        pick = leaves[0]
        peel_core.remove(pick)
        ordered_peels.append(pick)

    if len(ordered_peels) < 4:
        _restore_unsplit_worker()
        return base_solution

    candidate_ks = sorted({k for k in (6, 10, 14, min(18, len(ordered_peels)), len(ordered_peels)) if 4 <= k <= len(ordered_peels)})
    best_choice: tuple[float, list[int], list[int], EvaluationResult, BuildScore, EvaluationResult, dict[str, int]] | None = None

    for k_try in candidate_ks:
        ws1_cand = list(ordered_peels[:k_try])
        ws1_set_k = set(ws1_cand)
        core_k = ({root} | set(base_solution.main_nodes)) - ws1_set_k

        # Multi-source shortest paths from `core_k` into `cand_pool_all`, allowing +5 attr bridges ONLY on interior steps
        dists: dict[int, int] = {u: 0 for u in core_k}
        parent: dict[int, int] = {}
        frontier = list(core_k)
        for depth in range(1, min(k_try, 12) + 1):
            nxt: list[int] = []
            for u in frontier:
                for v in g.neighbors(u):
                    if (
                        v not in dists
                        and v not in ws1_set_k
                        and v not in es_bypass_nids
                        and not is_trunk_protected_node(game_data.nodes.get(v, {}), allow_attribute_bridge=True)
                    ):
                        dists[v] = depth
                        parent[v] = u
                        nxt.append(v)
            frontier = nxt

        reachable_targets = [
            t for t in cand_pool_all if t not in core_k and t not in ws1_set_k and t in dists and 0 < dists[t] <= k_try
        ]
        if not reachable_targets:
            continue

        def _grow_clean_ws2(seed_targets: list[int], budget_k: int) -> list[int]:
            cur_w2: list[int] = []
            cur_w2_set: set[int] = set()
            for tgt in seed_targets:
                if tgt in cur_w2_set or tgt in core_k:
                    continue
                # Reconstruct path back to core_k or cur_w2_set
                path_nodes: list[int] = []
                curr = tgt
                ok_p = True
                while curr not in core_k and curr not in cur_w2_set:
                    if curr not in parent:
                        ok_p = False
                        break
                    path_nodes.append(curr)
                    curr = parent[curr]
                if not ok_p or not path_nodes or len(cur_w2) + len(path_nodes) > budget_k:
                    continue
                for pn in reversed(path_nodes):
                    cur_w2.append(pn)
                    cur_w2_set.add(pn)
                if len(cur_w2) >= budget_k:
                    break
            # Prune any trailing +Attribute leaf tips so WS2 never ends on a dangling travel attribute!
            changed_tip = True
            while changed_tip and cur_w2:
                changed_tip = False
                occ = core_k | set(cur_w2)
                for n_w in list(cur_w2):
                    if is_trunk_protected_node(game_data.nodes.get(n_w, {}), allow_attribute_bridge=False):
                        deg_occ = sum(1 for nb in g.neighbors(n_w) if nb in occ)
                        if deg_occ <= 1:
                            cur_w2.remove(n_w)
                            occ.remove(n_w)
                            changed_tip = True
            return cur_w2

        # Test top deterministic + 3 stochastic combinations of reachable WS2 notables
        trial_orders: list[list[int]] = [reachable_targets[:8]]
        for _ in range(min(3, max(1, map_iterations // 2))):
            pool_sub = list(reachable_targets[: min(16, len(reachable_targets))])
            rng.shuffle(pool_sub)
            trial_orders.append(pool_sub)

        for t_ord in trial_orders:
            ws2_built = _grow_clean_ws2(t_ord, k_try)
            if len(ws2_built) < 3:
                continue
            # Match |WS1| == |WS2| cleanly (never peel more WS1 points than WS2 actually uses!)
            eff_m = len(ws2_built)
            ws1_matched = list(ordered_peels[:eff_m])
            ws_map_try = {str(n): 1 for n in ws1_matched}
            ws_map_try.update({str(n): 2 for n in ws2_built})
            all_n_try = list(base_solution.main_nodes) + ws2_built + list(base_solution.ascendancy_nodes)
            attr_try = dict(base_solution.attribute_choices)
            for nid_a in ws2_built:
                if game_data.nodes.get(nid_a, {}).get("isAttribute"):
                    attr_try.setdefault(str(nid_a), 3)

            ev2_try = worker.evaluate_tree_fast(
                cls.id, asc.id, all_n_try, attr_try, weapon_sets=ws_map_try, active_weapon_set=2
            )
            if not _set_passes_invariants(ev2_try):
                continue
            ev1_try = worker.evaluate_tree_fast(
                cls.id, asc.id, all_n_try, attr_try, weapon_sets=ws_map_try, active_weapon_set=1
            )
            if not _set_passes_invariants(ev1_try):
                continue

            if cand_meta["mode"] == "utility_snapshot":
                # Locked-weapon (Weapon 1 == Weapon 1 Swap) utility toggling has 0ms swap animation delay and
                # preserves Sceptre Spirit & persistent minions. Require zero Set-1 DPS loss (>= 99.8% base_dps)
                # plus at least one high-relevance Set-2 utility notable (Curse/Warcry/Mark/Offering/Duration/CDR).
                dps_ratio = float(ev1_try.stats.effective_dps or 0.0) / base_dps
                if dps_ratio < 0.998:
                    continue
                ws2_notable_scores = [
                    _clean_ws2_notable_score(game_data.nodes.get(n_w, {}))
                    for n_w in ws2_built
                    if game_data.nodes.get(n_w, {}).get("isNotable")
                ]
                if not ws2_notable_scores or max(ws2_notable_scores) < 10.0:
                    continue
                ws2_rel_sum = sum(ws2_notable_scores)
                if dps_ratio < 1.005 and ws2_rel_sum < 16.0:
                    continue
                utility_val = dps_ratio + 0.0008 * min(180.0, ws2_rel_sum) - 0.0006 * eff_m
            else:
                # Clear skill mode: preserve >=96% Set-1 Boss DPS while gaining real AoE/move speed/clear score in Set 2
                if float(ev1_try.stats.effective_dps or 0.0) < base_dps * 0.96:
                    continue
                sc2_try = score_evaluation(ev2_try, tier, main_gem, estimated_divines, playstyle=playstyle)
                clear_gain = (
                    (sc2_try.mapper - base_solution.score.mapper)
                    + 12.0 * max(0.0, ev2_try.stats.area_of_effect_mod - base_ev.stats.area_of_effect_mod)
                    + 20.0 * max(0.0, ev2_try.stats.move_speed_mod - base_ev.stats.move_speed_mod)
                )
                if clear_gain < 0.60:
                    continue
                utility_val = 1.0 + 0.02 * clear_gain - 0.001 * eff_m

            if best_choice is None or utility_val > best_choice[0]:
                sc1_try = score_evaluation(
                    ev1_try, tier, main_gem, estimated_divines,
                    combo_rotation_mult=combo_rotation_mult, playstyle=playstyle,
                )
                best_choice = (utility_val, ws1_matched, ws2_built, ev1_try, sc1_try, ev2_try, attr_try)

    if best_choice is None:
        _restore_unsplit_worker()
        return base_solution

    _, final_ws1, final_ws2, final_ev1, final_sc1, final_ev2, final_attr = best_choice
    final_ws_map = {str(n): 1 for n in final_ws1}
    final_ws_map.update({str(n): 2 for n in final_ws2})
    final_all_n = list(base_solution.main_nodes) + final_ws2 + list(base_solution.ascendancy_nodes)
    worker.evaluate_tree_fast(
        cls.id, asc.id, final_all_n, final_attr, weapon_sets=final_ws_map, active_weapon_set=1
    )

    return TreeSolution(
        main_nodes=list(base_solution.main_nodes),
        ascendancy_nodes=list(base_solution.ascendancy_nodes),
        attribute_choices=final_attr,
        evaluation=final_ev1,
        score=final_sc1,
        weapon_set1_nodes=final_ws1,
        weapon_set2_nodes=final_ws2,
        ws2_evaluation=final_ev2,
        ws1_label=str(cand_meta["ws1_label"]),
        ws2_label=str(cand_meta["ws2_label"]),
        ws2_skills=list(cand_meta["skill_names"]),
    )


def sanitize_ci_es_bypass_nodes(
    game_data: GameData,
    start_node_id: int,
    asc_name: str,
    asc_nodes: list[int] | tuple[int, ...],
    main_nodes: list[int] | tuple[int, ...],
    ws1_nodes: list[int] | tuple[int, ...],
    ws2_nodes: list[int] | tuple[int, ...],
) -> tuple[list[int], list[int], list[int]]:
    """Ensure Chaos Inoculation (56349) trees never include Heavy Buffer (27491, 5% ES bypass)
    or place Keystones/Jewel Sockets inside Weapon Set 1/2 split lists.
    """
    m_list = [int(x) for x in (main_nodes or ())]
    w1_list = [int(x) for x in (ws1_nodes or ())]
    w2_list = [int(x) for x in (ws2_nodes or ())]
    union_all = set(m_list) | set(w1_list) | set(w2_list)

    # Un-split any trunk-protected node (Keystones, Jewel Sockets, containJewelSocket, Defenses, Resists,
    # Spirit, Minion Life, or WS1 Attributes) and ensure core (allocMode=0) and WS2 are 100% connected & balanced!
    if w1_list or w2_list:
        g_ws = game_data.main_graph_for(asc_name, list(asc_nodes or ()))
        # Branch search permits an offensive notable with an incidental
        # attribute. Keep its explicit binding on export. Promoting it to
        # shared would grant free stats on swap and truncate the other set.
        def protected_primary(n):
            node = game_data.nodes.get(n, {})
            mixed = (node.get("isNotable") and not node.get("isAttribute")
                     and any(str(stat).strip() and not _ATTR_STAT_RE.search(str(stat).lower())
                             for stat in node.get("stats") or ()))
            return is_trunk_protected_node(node, allow_attribute_bridge=bool(mixed))

        bad_w1 = {
            n
            for n in w1_list
            if protected_primary(n)
        }
        bad_w2 = {
            n
            for n in w2_list
            if is_trunk_protected_node(game_data.nodes.get(n, {}), allow_attribute_bridge=True)
        }
        w1_set = (set(w1_list) - bad_w1) & set(m_list)
        w2_set = (set(w2_list) - bad_w2) - set(m_list)
        m_sub = g_ws.subgraph({start_node_id} | set(m_list))

        # Promote WS1 bridge nodes ONLY when a WS2 node cannot reach start_node_id via core + WS2 alone.
        core_ws0 = ({start_node_id} | set(m_list)) - w1_set
        if start_node_id in core_ws0 and w2_set:
            sub_direct = g_ws.subgraph(core_ws0 | w2_set)
            reach_direct = nx.node_connected_component(sub_direct, start_node_id)
            stranded_w2 = w2_set - reach_direct
            if stranded_w2:
                full_sub = g_ws.subgraph({start_node_id} | set(m_list) | w2_set)
                for wn2 in sorted(stranded_w2):
                    try:
                        bridge = nx.shortest_path(full_sub, start_node_id, wn2)
                        for p_nid in bridge:
                            if p_nid in w1_set:
                                w1_set.remove(p_nid)
                    except (nx.NetworkXNoPath, nx.NodeNotFound):
                        pass

        # Move any ws1 ancestors needed to connect all allocMode=0 core nodes directly to start_node_id
        while start_node_id in m_sub:
            core_ws = ({start_node_id} | set(m_list)) - w1_set
            core_sub = g_ws.subgraph(core_ws)
            reach_core = nx.node_connected_component(core_sub, start_node_id)
            stranded = core_ws - reach_core
            if not stranded:
                break
            progressed = False
            for st_nid in list(stranded):
                try:
                    sp_core = nx.shortest_path(m_sub, start_node_id, st_nid)
                    for p_nid in sp_core:
                        if p_nid in w1_set:
                            w1_set.remove(p_nid)
                            progressed = True
                except (nx.NetworkXNoPath, nx.NodeNotFound):
                    pass
            if not progressed:
                break

        # Keep only the component of w2_set connected to core_ws, and trim dangling +Attribute leaf tips on WS2
        core_ws = ({start_node_id} | set(m_list)) - w1_set
        sub_w2_conn = g_ws.subgraph(core_ws | w2_set)
        if start_node_id in sub_w2_conn:
            reach_w2 = nx.node_connected_component(sub_w2_conn, start_node_id)
            w2_set &= reach_w2
        else:
            w2_set.clear()

        trimmed_attr_tip = True
        while trimmed_attr_tip and w2_set:
            trimmed_attr_tip = False
            occ_w2 = core_ws | w2_set
            for wn2 in list(w2_set):
                if is_trunk_protected_node(game_data.nodes.get(wn2, {}), allow_attribute_bridge=False):
                    if wn2 not in g_ws or sum(1 for nb in g_ws.neighbors(wn2) if nb in occ_w2) <= 1:
                        w2_set.remove(wn2)
                        occ_w2.remove(wn2)
                        trimmed_attr_tip = True

        # The archive budgets shared points plus the larger active branch.
        # A shorter second set can leave points unused. Promoting the surplus
        # primary nodes to shared would silently grant them on every swap.
        intact = w1_set == set(w1_list) and w2_set == set(w2_list)
        while len(w2_set) > len(w1_set):
            occ_w2 = core_ws | w2_set
            leaves_w2 = [n for n in w2_list if n in w2_set and (n not in g_ws or sum(1 for nb in g_ws.neighbors(n) if nb in occ_w2) <= 1)]
            if not leaves_w2:
                w2_set.clear()
                break
            w2_set.remove(leaves_w2[-1])
        while not intact and len(w1_set) > len(w2_set):
            # Un-peel interior-most or last WS1 node back into trunk (core_ws + any WS1 node connected to core_ws stays connected!)
            unpeel_cands = [n for n in w1_list if n in w1_set and n in g_ws and any(nb in core_ws for nb in g_ws.neighbors(n))]
            pick_unpeel = unpeel_cands[0] if unpeel_cands else next(iter(w1_set))
            w1_set.remove(pick_unpeel)
            core_ws.add(pick_unpeel)

        if len(w1_set) < 3 or len(w2_set) < 3:
            w1_list = []
            w2_list = []
        else:
            w1_list = [n for n in w1_list if n in w1_set]
            w2_list = [n for n in w2_list if n in w2_set]

    if 56349 not in union_all or 27491 not in (set(m_list) | set(w1_list) | set(w2_list)):
        return m_list, w1_list, w2_list

    g = game_data.main_graph_for(asc_name, list(asc_nodes or ()))

    # 1. Remove 27491 from ws1/ws2 and keep ws2 connected to core
    if 27491 in w1_list:
        w1_list = [n for n in w1_list if n != 27491]
    if 27491 in w2_list:
        w2_list = [n for n in w2_list if n != 27491]
        core_ws = ({start_node_id} | (set(m_list) - {27491})) - set(w1_list)
        sub_ws2 = g.subgraph(core_ws | set(w2_list))
        if start_node_id in sub_ws2:
            reach_ws2 = nx.node_connected_component(sub_ws2, start_node_id)
            w2_list = [n for n in w2_list if n in reach_ws2]

    # 2. Remove 27491 from main_nodes; if 27491 bridged 4061 -> 36994 -> 7424 -> 1823, reroute via safe 44098 -> 25363
    if 27491 in m_list:
        orig_cap = len(m_list)
        m_set = set(m_list) - {27491}
        sub_m = g.subgraph(m_set | {start_node_id})
        if start_node_id in sub_m and not nx.is_connected(sub_m):
            # Drop the 2-node travel tail on the Heavy Buffer half of the Illuminated Crown wheel
            for tail_nid in (36994, 7424):
                if tail_nid in m_set and sum(1 for nb in g.neighbors(tail_nid) if nb in (m_set | {start_node_id})) <= 1:
                    m_set.remove(tail_nid)
            g_safe = g.copy()
            if 27491 in g_safe:
                g_safe.remove_node(27491)
            while True:
                sub_chk = g_safe.subgraph(m_set | {start_node_id})
                main_comp = nx.node_connected_component(sub_chk, start_node_id)
                orphans = (m_set | {start_node_id}) - main_comp
                if not orphans:
                    break
                # Reconnect any orphaned notable/keystone component via shortest safe path; drop tiny dead-end travel stubs
                has_imp = any(
                    game_data.nodes.get(o, {}).get("isNotable")
                    or game_data.nodes.get(o, {}).get("isKeystone")
                    or game_data.nodes.get(o, {}).get("isJewelSocket")
                    for o in orphans
                )
                if not has_imp and len(orphans) <= 2:
                    m_set -= orphans
                    break
                best_bridge: list[int] | None = None
                for o in orphans:
                    for c_u in main_comp:
                        if abs(int(game_data.nodes.get(o, {}).get("x", 0)) - int(game_data.nodes.get(c_u, {}).get("x", 0))) > 2500:
                            continue
                        try:
                            sp_b = nx.shortest_path(g_safe, c_u, o)
                        except (nx.NetworkXNoPath, nx.NodeNotFound):
                            continue
                        if best_bridge is None or len(sp_b) < len(best_bridge):
                            best_bridge = sp_b
                if best_bridge is None:
                    m_set -= orphans
                    break
                for bn in best_bridge[1:-1]:
                    m_set.add(bn)
            # Trim non-keystone leaves if reconnecting ever exceeded original passive count
            while len(m_set) > orig_cap:
                sub_trim = g.subgraph(m_set | {start_node_id})
                leaves_trim = [
                    n
                    for n in m_set
                    if not game_data.nodes.get(n, {}).get("isKeystone")
                    and not game_data.nodes.get(n, {}).get("isNotable")
                    and sum(1 for nb in sub_trim.neighbors(n)) <= 1
                ]
                if not leaves_trim:
                    break
                m_set.remove(leaves_trim[0])
        m_list = [n for n in m_list if n in m_set] + [n for n in sorted(m_set) if n not in set(m_list)]
        w1_list = [n for n in w1_list if n in m_set]

    return m_list, w1_list, w2_list
