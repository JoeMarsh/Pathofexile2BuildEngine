"""Patch-agnostic PoE2 Producer -> Consumer synergy graph, Ascendancy affinity, and One-Button classifier.

Parses mechanics directly from Path of Building 2's live extracted gem & passive tree data
(`gems.json` and `tree.json`) so Day-0 PoE2 1.0 skills, ascendancies, and combos are
automatically discovered without hardcoded patch-specific build lists.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
import math
from typing import Any

from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo


# ---------------------------------------------------------------------------
# 1. Ascendancy-Granted Main Skills (parsed live from tree.json)
# ---------------------------------------------------------------------------

_UTILITY_GRANTED_PHRASES = (
    "teleport",
    "ward",
    "recover life",
    "recover mana",
    "recharge",
    "freeze time",
    "reset cooldown",
    "meditate",
    "encase yourself",
    "sacrifice a corpse",
    "curse",
    "mark",
    "stance",
    "aura",
    "transform into a demon",
    "prevent",
    "dash",
    "blink",
    "dodge",
    "trigger socketed",
)

_UTILITY_GRANTED_TAGS = {"curse", "mark", "buff", "aura", "banner", "warcry", "guard", "herald", "travel", "movement"}


def extract_ascendancy_granted_skills(game_data: GameData) -> dict[tuple[str, str], int]:
    """Scan PoB2's passive tree for ascendancy notables that grant real offensive/minion skills.

    Returns a mapping `(ascendancy_name, skill_name) -> granting_node_id`.
    Automatically picks up Disciple of Varashta Djinn minions, Pathfinder Concoctions,
    Smith of Kitava Manifest Weapon, Spirit Walker Vivid Stampede, Warbringer Ancestral
    Spirits, and any brand-new ascendancy-granted main skills in PoE2 1.0+.
    """
    cache_attr = "_ascendancy_granted_skills_cache"
    cached = getattr(game_data, cache_attr, None)
    if cached is not None:
        return cached

    granted: dict[tuple[str, str], int] = {}
    for nid, node in game_data.nodes.items():
        asc_name = str(node.get("ascendancyName") or "").strip()
        if not asc_name:
            continue
        stat_lines: list[str] = list(node.get("stats", []) or [])
        for vopt in node.get("variantOptions") or []:
            if isinstance(vopt, dict):
                stat_lines.extend(str(s) for s in (vopt.get("stats") or []))
        for stat in stat_lines:
            if "Grants Skill:" not in stat:
                continue
            skill_name = stat.split("Grants Skill:", 1)[1].strip()
            gem = game_data.gems_by_name.get(skill_name)
            if not gem or gem.is_support:
                continue
            if gem.gem_type not in ("Attack", "Spell", "Minion", "Totem"):
                continue
            tags = set(gem.tags)
            if tags & _UTILITY_GRANTED_TAGS:
                continue
            desc_low = (gem.description or "").lower()
            name_low = gem.name.lower()
            # Filter out pure defensive/utility spells that happen to have gem_type == "Spell"
            if any(p in desc_low for p in _UTILITY_GRANTED_PHRASES) and gem.gem_type != "Minion":
                # Allow skills that still explicitly deal damage (e.g., Blink-like attack or concoction)
                if "damage" not in desc_low and "attack" not in tags:
                    continue
            if any(k in name_low for k in ("ward", "rift", "freeze", "snap", "meditate", "jade", "agony", "vulnerability", "hollow ")):
                continue
            # Require either Minion, Attack, Totem, or explicit damaging Spell description
            if gem.gem_type == "Spell" and "damage" not in desc_low and "explode" not in desc_low:
                continue
            granted[(asc_name, gem.name)] = int(nid)

    setattr(game_data, cache_attr, granted)
    return granted


def ascendancy_granted_skills_for(game_data: GameData, asc_name: str) -> list[tuple[GemInfo, int]]:
    """Return `(GemInfo, granting_node_id)` pairs granted exclusively by `asc_name`."""
    granted = extract_ascendancy_granted_skills(game_data)
    out: list[tuple[GemInfo, int]] = []
    for (aname, sname), nid in granted.items():
        if aname == asc_name and sname in game_data.gems_by_name:
            out.append((game_data.gems_by_name[sname], nid))
    return out


def required_ascendancy_node_for_skill(game_data: GameData, asc_name: str, skill_name: str) -> int | None:
    """Return the ascendancy node ID that grants `skill_name` for `asc_name`, or None if standard gem."""
    granted = extract_ascendancy_granted_skills(game_data)
    return granted.get((asc_name, skill_name))


# ---------------------------------------------------------------------------
# 2. Patch-Agnostic Skill <-> Ascendancy Affinity Scorer
# ---------------------------------------------------------------------------

def _ascendancy_text(game_data: GameData, asc_name: str) -> str:
    cache_attr = "_ascendancy_text_cache"
    cache = getattr(game_data, cache_attr, None)
    if cache is None:
        cache = {}
        for node in game_data.nodes.values():
            aname = str(node.get("ascendancyName") or "").strip()
            if not aname:
                continue
            parts = [str(node.get("name") or ""), *(str(s) for s in (node.get("stats") or []))]
            for vopt in node.get("variantOptions") or []:
                if isinstance(vopt, dict):
                    parts.append(str(vopt.get("name") or ""))
                    parts.extend(str(s) for s in (vopt.get("stats") or []))
            cache[aname] = (cache.get(aname, "") + " " + " ".join(parts)).lower()
        setattr(game_data, cache_attr, cache)
    return cache.get(asc_name, "")


def _ascendancy_notable_count(game_data: GameData, asc_name: str) -> int:
    cache_attr = "_ascendancy_notable_count_cache"
    cache = getattr(game_data, cache_attr, None)
    if cache is None:
        cache = {}
        for node in game_data.nodes.values():
            aname = str(node.get("ascendancyName") or "").strip()
            if aname and (node.get("isNotable") or node.get("isMultipleChoiceOption")):
                cache[aname] = cache.get(aname, 0) + 1
        setattr(game_data, cache_attr, cache)
    return cache.get(asc_name, 8)


def compute_skill_ascendancy_affinity(
    gem: GemInfo,
    asc: AscendancyInfo,
    cls: ClassInfo,
    game_data: GameData,
) -> float:
    """Compute pure PoB2-data-driven synergy affinity between a skill and an ascendancy.

    Used ONLY to pick a sensible natural-home Pass-1 probe for each skill so strong skills
    (e.g., Whirling Assault, Ice Shot, Skeletal Arsonist, Entangle, Kelari) aren't buried by
    a random incompatible Pass-1 pairing. Pass-2+ UCB1 still freely explores cross-class pairs!
    """
    granted = extract_ascendancy_granted_skills(game_data)
    # Check if this gem is exclusively granted by a specific ascendancy
    granting_ascs = {aname for (aname, sname) in granted if sname == gem.name}
    if granting_ascs:
        return 100.0 if asc.name in granting_ascs else -100.0

    score = 0.0
    tags = set(gem.tags)
    desc_low = (gem.description or "").lower()
    wtypes = {w.lower() for w in (gem.weapon_types or [])}
    asc_txt = _ascendancy_text(game_data, asc.name)

    # 1. Attribute / tree-region alignment from PoB2 class base stats
    attr_weights = {"strength": cls.base_str, "dexterity": cls.base_dex, "intelligence": cls.base_int}
    max_attr = max(attr_weights.values()) or 1
    for attr_tag, val in attr_weights.items():
        if attr_tag in tags:
            score += 4.5 * (val / max_attr)

    # 2. Direct tag & weapon keyword matches against PoB2's actual ascendancy notable text
    keyword_checks: list[tuple[bool, tuple[str, ...], float]] = [
        ("minion" in tags, ("minion", "djinn", "ally", "allies", "command", "spirit", "presence"), 7.0),
        ("totem" in tags, ("totem", "ancestral"), 8.0),
        ("projectile" in tags, ("projectile", "bow", "crossbow", "spear", "additional projectile", "tailwind", "mark"), 4.5),
        ("bow" in wtypes or "bow" in tags, ("bow", "projectile", "quiver", "mark", "tailwind", "frenzy"), 6.0),
        ("crossbow" in wtypes or "crossbow" in tags or "grenade" in tags, ("crossbow", "grenade", "reload", "bolt", "ammo", "projectile"), 6.0),
        ("quarterstaff" in wtypes or "staff" in wtypes or "quarterstaff" in tags or "combo" in desc_low, ("combo", "quarterstaff", "hollow form", "unarmed", "strike", "power charge", "elemental expression"), 7.5),
        ("spear" in wtypes or "spear" in tags, ("spear", "projectile", "frenzy", "bleed", "parry", "accuracy rating", "excess chance to hit", "elemental surge", "open weakness", "ring slot", "rings and amulets", "blood boils", "companion", "owl feather"), 5.5),
        ("one hand sword" in wtypes or "two hand sword" in wtypes or "sword" in tags, ("sword", "martial weapon", "weapon mastery", "valour", "glory", "banner", "strike"), 6.5),
        ("dagger" in wtypes or "claw" in wtypes or "trap" in tags or "hazard" in tags, ("stealth", "ambush", "darkness", "poison", "hazard", "detonator", "blind", "impale"), 6.5),
        ("slam" in tags or "two hand mace" in wtypes or "one hand mace" in wtypes, ("slam", "aftershock", "heavy stun", "armour", "warcry", "crushing", "ancestral"), 6.0),
        ("warcry" in tags, ("warcry", "warcries", "shield", "block", "armour", "aftershock", "corpse"), 8.0),
        ("attack" in tags, ("attacks using your weapons", "accuracy rating", "excess chance to hit", "open weakness", "skill speed", "ring slot", "rings and amulets", "attack damage", "attack speed", "weapon's damage"), 3.0),
        ("shapeshift" in tags or "talisman" in wtypes, ("shapeshift", "bear", "wolf", "wyvern", "rage", "primal", "apocalypse"), 7.5),
        ("plant" in tags or "storm" in tags, ("plant", "storm", "totem", "elemental", "spell", "critical", "inevitable"), 6.5),
        ("spell" in tags, ("spell", "cast speed", "mana", "energy shield", "critical", "elemental", "infusion", "life"), 4.0),
        ("melee" in tags or "slam" in tags or "strike" in tags, ("melee", "slam", "strike", "aftershock", "armour", "rage", "heavy stun", "combo"), 5.0),
        ("fire" in tags, ("fire", "ignite", "demon", "infernal", "elemental"), 3.5),
        ("cold" in tags, ("cold", "freeze", "chill", "elemental"), 3.5),
        ("lightning" in tags, ("lightning", "shock", "electrocute", "elemental"), 3.5),
        ("chaos" in tags or "poison" in desc_low, ("chaos", "poison", "wither", "curse", "darkness", "flask"), 5.0),
        ("bleed" in desc_low or "physical" in tags, ("bleed", "physical", "impale", "armour", "critical"), 3.0),
        ("meta" in tags and "trigger" in tags, ("trigger", "critical", "energy", "cast speed", "mana", "elemental", "cooldown"), 6.0),
    ]
    # Normalize keyword-hit density for omnibus multi-choice trees (e.g. 28-notable Master at Arms vs 8-notable focused trees)
    notable_cnt = _ascendancy_notable_count(game_data, asc.name)
    kw_scale = min(1.0, math.sqrt(9.0 / max(9, notable_cnt)))
    for cond, kws, w in keyword_checks:
        if cond:
            hits = sum(1 for kw in kws if kw in asc_txt)
            if hits > 0:
                score += kw_scale * w * min(2.2, 0.7 + 0.45 * hits)

    # 3. Avoid pairing 0-Spirit ascendancies (e.g. Embrace the Darkness) with Spirit-reserving main skills
    if ("embrace the darkness" in asc_txt or "cannot have spirit" in asc_txt) and (
        gem.spirit_cost > 0 or ("minion" in tags) or ("meta" in tags and "trigger" in tags)
    ):
        score -= 20.0

    return round(score, 2)


# ---------------------------------------------------------------------------
# 3. Producer -> Consumer Synergy Graph (parsed live from gems.json)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SkillMechanics:
    gem_name: str
    produces: frozenset[str]
    consumes: frozenset[str]
    cast_time: float
    is_co_dps_ground: bool = False  # True for persistent ground payoffs (Lightning Rod, Tempest Bell)


@dataclass(frozen=True)
class ComboPair:
    main_skill: str
    partner_skill: str
    mechanic: str
    role: str  # "producer" (partner enables main) or "co_dps_payoff" (partner placed & triggered by main)
    include_partner_in_full_dps: bool
    rotation_dps_mult: float  # Honest combined cast-time multiplier (<= 1.0)
    earned_config: dict[str, Any] = field(default_factory=dict)
    partner_supports: tuple[str, ...] = ()


class ProducerConsumerGraph:
    """Data-driven Producer -> Consumer synergy graph built directly from PoB2 gem metadata."""

    def __init__(self, game_data: GameData) -> None:
        self.game_data = game_data
        self.mechanics: dict[str, SkillMechanics] = {}
        self.producers_by_mech: dict[str, list[GemInfo]] = {}
        self.consumers_by_mech: dict[str, list[GemInfo]] = {}
        self._build()

    def _extract_mechanics(self, gem: GemInfo) -> SkillMechanics:
        from poe2_engine.skill_profiles import get_skill_profile

        prof = get_skill_profile(self.game_data, gem)
        eff_tags = set(gem.tags) | prof.effective_element_tags(gem)
        name_low = gem.name.lower()
        desc_low = (gem.description or "").lower()
        tags = set(gem.tags)
        ct = max(0.35, float(gem.cast_time or 0.75))

        produces: set[str] = set()
        consumes: set[str] = set()
        is_co_dps_ground = False

        # Whirlwind
        if "kicks up a whirlwind" in desc_low or "creates a whirlwind" in desc_low:
            produces.add("whirlwind")
        if "consumes the whirlwind" in desc_low or "touches a whirlwind" in desc_low:
            consumes.add("whirlwind")

        # Corpses
        if name_low == "unearth" or "bone construct" in desc_low or ("create" in desc_low and "corpse" in desc_low):
            produces.add("corpse")
        if "consume a corpse" in desc_low or "cause a corpse to" in desc_low or "consume corpses" in desc_low or "consumes corpses" in desc_low or "detonate a corpse" in desc_low:
            consumes.add("corpse")

        # Ball Lightning -> Lightning Warp
        if name_low == "ball lightning":
            produces.add("ball_lightning")
        if "ball lightning" in desc_low and name_low != "ball lightning":
            consumes.add("ball_lightning")

        # Lightning Rod <-> Chaining Lightning Arrows / Spells
        if name_low == "lightning rod" or ("remains in the ground" in desc_low and "chaining lightning" in desc_low):
            produces.add("lightning_rod")
            is_co_dps_ground = True
        if ("lightning" in tags and ("chains" in desc_low or "chaining" in desc_low or "beam" in desc_low)) and name_low != "lightning rod":
            consumes.add("lightning_rod")

        # Elemental Infusions (Fire / Cold / Lightning)
        if "fire infusion" in desc_low:
            if any(w in desc_low for w in ("consume", "consumes")):
                consumes.add("fire_infusion")
            else:
                produces.add("fire_infusion")
        if "cold infusion" in desc_low:
            if any(w in desc_low for w in ("consume", "consumes")):
                consumes.add("cold_infusion")
            else:
                produces.add("cold_infusion")
        if "lightning infusion" in desc_low:
            if any(w in desc_low for w in ("consume", "consumes")):
                consumes.add("lightning_infusion")
            else:
                produces.add("lightning_infusion")
        if "all three types of elemental infusion" in desc_low or "elemental infusion" in desc_low or "an infusion remnant" in desc_low:
            if any(w in desc_low for w in ("consume", "consumes")) and "leaves behind" not in desc_low and "create an infusion remnant" not in desc_low:
                consumes.update(("fire_infusion", "cold_infusion", "lightning_infusion"))
            elif any(w in desc_low for w in ("leaves behind", "remnant", "create", "grant")):
                produces.update(("fire_infusion", "cold_infusion", "lightning_infusion"))

        # Drenched / Storm -> Plant skills (Druid/Oracle synergy)
        if "drenched" in desc_low or ("storm" in tags and ("rain" in desc_low or "water" in desc_low)):
            produces.add("drenched_plant")
        if "plant" in tags or "overgrown" in desc_low:
            consumes.add("drenched_plant")

        # Combo / Tempest Bell
        if "strike" in tags and "melee" in tags and "conditional" not in tags:
            produces.add("combo_strike")
        if name_low == "tempest bell" or ("build combo" in desc_low and "bell" in name_low):
            consumes.add("combo_strike")
            produces.add("tempest_bell")
            is_co_dps_ground = True

        # Shock / Freeze / Ignite producers & consumers (skip weapon-only tier-0 Solar Orb; evaluate uninfused base statSet for producers!)
        base_rec = prof.base if prof.payoff_condition == "infusion" else prof.best
        is_pure_ailment_consumer = (
            "consume the elemental energy from a frozen, shocked or ignited" in desc_low
            or (
                "payoff" in tags
                and "consume" in desc_low
                and float(base_rec.shock_chance or 0.0) <= 0.05
                and float(base_rec.ignite_chance or 0.0) <= 0.05
                and float(base_rec.freeze_buildup_avg or 0.0) <= 0.05
            )
        )
        if not is_pure_ailment_consumer:
            if ("orb" in tags and name_low != "solar orb") or name_low in ("orb of storms", "frost bomb", "flame wall", "thunderstorm"):
                if "lightning" in tags:
                    produces.add("shock")
                    produces.add("lightning_infusion")
                if "cold" in tags:
                    produces.add("freeze")
                    produces.add("cold_infusion")
                if "fire" in tags:
                    produces.add("ignite")
                    produces.add("fire_infusion")
            if (
                not ("under the cull threshold" in desc_low)
                and (
                    ("lightning" in tags and ("shock" in desc_low or "electrocute" in desc_low or "bolts of lightning" in desc_low))
                    or float(base_rec.shock_chance or 0.0) >= 8.0
                )
            ):
                produces.add("shock")
            if (
                float(base_rec.freeze_buildup_avg or 0.0) > 0.0
                or ("cold" in tags and ("freeze" in desc_low or "freezing" in desc_low or "chill" in desc_low or "icy" in desc_low))
            ) and prof.payoff_condition != "freeze":
                produces.add("freeze")
            if (
                "fire" in tags
                and ("ignite" in desc_low or "burning" in desc_low or "oil" in desc_low)
            ) or float(base_rec.ignite_chance or 0.0) >= 15.0:
                produces.add("ignite")

        if (
            prof.payoff_condition == "shock"
            or any(p in desc_low for p in ("consumes shock", "consume shock", "shocked enemies", "shocked enemy", "lightning ailment", "detonates shock", "extra damage to shocked"))
            or bool(re.search(r"consumes?\b[^.]{0,65}\bshock(?:ed)?\b", desc_low))
        ):
            consumes.add("shock")
        if (
            prof.payoff_condition == "freeze"
            or any(p in desc_low for p in ("consumes freeze", "consume freeze", "consume the freeze", "frozen enemies", "frozen enemy", "chilled or frozen"))
            or ("shatter" in desc_low and any(c in desc_low for c in ("cold", "frozen", "ice", "chill")))
            or bool(re.search(r"consumes?\b[^.]{0,65}\bfroz(?:en|e)\b", desc_low))
        ):
            consumes.add("freeze")
        if (
            any(p in desc_low for p in ("consumes ignite", "consume ignite", "ignited enemies", "ignited enemy", "burning enemies"))
            or bool(re.search(r"consumes?\b[^.]{0,65}\bignit(?:ed|e)\b", desc_low))
            or name_low in ("cluster grenade",)
        ):
            consumes.add("ignite")

        if self.game_data.gem_has_skill_type(gem, "EntersReadiedStance"):
            produces.add("ready_stance")
        if self.game_data.gem_has_skill_type(gem, "ReadiedSkill") and "melee" in gem.tags:
            consumes.add("ready_stance")

        # Armour Break (covers 'Break Armour', 'weakening their Armour', Armour Piercing Rounds, Ferocious Roar, Resonating Shield)
        if ("break" in desc_low and "armour" in desc_low) or "weakening their armour" in desc_low or name_low in (
            "armour piercing rounds", "armour breaker", "ferocious roar", "resonating shield",
        ):
            produces.add("armour_break")
        if "fully broken armour" in desc_low or ("consumes" in desc_low and "broken armour" in desc_low) or name_low in ("sunder", "high velocity rounds"):
            consumes.add("armour_break")

        # Chaos DoT Triad (Essence Drain + Contagion -> Dark Effigy +100% MORE per Chaos DoT!)
        if name_low in ("essence drain", "contagion"):
            produces.add("chaos_dot")
        if name_low == "dark effigy":
            consumes.add("chaos_dot")

        # Warcry-Shatter, Wall-Shatter (Slams / Warcries / Shield Charge), Heavy Stun & Bleed Payoffs
        is_non_minion_act = "minion" not in tags and "persistent" not in tags
        is_repeatable_act = is_non_minion_act and "conditional" not in tags and "totem" not in tags
        if "warcry" in tags and is_repeatable_act:
            produces.add("warcry_shatter")
        if is_repeatable_act and ("slam" in tags or "warcry" in tags or name_low == "shield charge"):
            produces.add("wall_shatter")
        if name_low in ("earthshatter", "forge hammer", "shield wall"):
            consumes.add("warcry_shatter")
        if ("slams" in desc_low and "shatter" in desc_low) or name_low == "shield wall":
            consumes.add("wall_shatter")
        if name_low in ("rolling slam", "flash grenade", "boneshatter", "maul") and name_low != "boneshatter":
            produces.add("heavy_stun")
        if name_low in ("boneshatter", "hammer of the gods") or "heavy stunned" in desc_low or "primed for stun" in desc_low:
            consumes.add("heavy_stun")
        if name_low in ("rake", "rapid assault"):
            produces.add("bleed_payoff")
        if name_low == "blood hunt":
            consumes.add("bleed_payoff")

        # Charges (Frenzy / Power) — avoid marking charge producers as consumers via cross-clause regex!
        if re.search(r"gain[^.]{0,40}frenzy charge|grant[^.]{0,40}frenzy charge", desc_low) or name_low in ("sniper's mark", "combat frenzy", "disengage"):
            produces.add("frenzy_charge")
        if re.search(r"consume[^.]{0,35}frenzy charge|expending[^.]{0,35}frenzy charge", desc_low) and name_low not in ("disengage", "sniper's mark", "combat frenzy"):
            consumes.add("frenzy_charge")
        if re.search(r"gain[^.]{0,40}power charge|grant[^.]{0,40}power charge", desc_low) or name_low in ("lingering illusion", "profane ritual", "siphoning strike", "killing palm"):
            produces.add("power_charge")
        if re.search(r"(?:consumes?|expending)[^.]{0,45}power(?:\s+and/or\s+endurance)?\s+charges?", desc_low) and name_low not in ("profane ritual", "siphoning strike", "killing palm", "lingering illusion"):
            consumes.add("power_charge")

        # Flammable Poisonous Gas -> Detonator (includes Gas Arrow & Gas Grenade!)
        if "flammable" in desc_low or "poisonous gas" in desc_low or "poison gas" in desc_low or name_low in ("gas arrow", "gas grenade"):
            produces.add("poison_gas")
        if "detonator" in tags and ("fire" in tags or "ignite" in desc_low):
            consumes.add("poison_gas")

        # Detonator skills -> Detonate-triggered payloads (auto-detected via PoB2 payoff_condition == "detonator" or description)
        if "detonator" in tags:
            produces.add("detonator")
        if prof.payoff_condition == "detonator" or (
            "detonator skill" in desc_low and "poison" not in desc_low and "oil" not in name_low
        ):
            consumes.add("detonator")

        # Curse Expiry Window (Hexblast)
        if "curse" in tags and "mark" not in tags:
            produces.add("curse")
        if "half of the duration has expired" in desc_low or ("detonates" in desc_low and "curse" in desc_low):
            consumes.add("curse")

        return SkillMechanics(
            gem_name=gem.name,
            produces=frozenset(produces),
            consumes=frozenset(consumes),
            cast_time=ct,
            is_co_dps_ground=is_co_dps_ground,
        )

    def _build(self) -> None:
        for gem in self.game_data.active_gems:
            if gem.is_support:
                continue
            sm = self._extract_mechanics(gem)
            self.mechanics[gem.name] = sm
            # Never register tier-0 weapon-only skills (e.g. Solar Orb) as cuttable combo producers
            is_weapon_only_t0 = (gem.tier == 0) and (
                "grants_active_skill" in set(gem.tags) or gem.name.lower() == "solar orb"
            )
            if not is_weapon_only_t0:
                for m in sm.produces:
                    self.producers_by_mech.setdefault(m, []).append(gem)
            for m in sm.consumes:
                self.consumers_by_mech.setdefault(m, []).append(gem)

    @staticmethod
    def _weapons_compatible(main_gem: GemInfo, partner_gem: GemInfo) -> bool:
        """Return True if both skills can be cast with the same equipped weapon (or partner is weapon-agnostic)."""
        m_tags = {t.lower() for t in (main_gem.tags or ())}
        p_tags = {t.lower() for t in (partner_gem.tags or ())}
        m_trap = "trap" in m_tags
        p_trap = "trap" in p_tags
        if m_trap != p_trap:
            return False  # PoE2 1.0 Traps strictly require a TrapTool weapon (never pair onto Sceptre/Talisman/Spear!)
        if p_trap and not ({"TrapTool", "Trap"} & set(partner_gem.weapon_types or ())):
            return False  # Do not pair unshimmed Trap skills when upstream PoB2 lacks TrapTool
        pw = set(partner_gem.weapon_types or [])
        if not pw:
            return True  # Spells / curses / marks / spirit skills work with any weapon
        mw = set(main_gem.weapon_types or [])
        _SHIELD_MAINHANDS = {"One Hand Mace", "Two Hand Mace", "One Hand Sword", "One Hand Axe", "Spear", "Dagger"}
        if not mw:
            # Melee/Shield attacks with empty weaponTypes (e.g. Shield Wall, Shield Charge) pair with equipped mainhand Melee weapons!
            if "attack" in m_tags and "melee" in m_tags and bool(pw & _SHIELD_MAINHANDS):
                return True
            return False  # Don't ask a pure Spell caster to swap to a Bow/Quarterstaff mid-rotation
        if mw & pw:
            return True
        # Offhand Shield skills (Weapon 2) coexist with mainhand Melee weapons (Weapon 1, incl. Giant's Blood 2H Mace)
        if ("Shield" in mw and bool(pw & _SHIELD_MAINHANDS)) or ("Shield" in pw and bool(mw & _SHIELD_MAINHANDS)):
            return True
        return False

    def resolve_combo_partner(
        self,
        main_gem: GemInfo,
        one_button: bool = False,
        preferred_partner: str | None = None,
        weapon_type: str | None = None,
        dual_wield: bool = False,
        bleed: bool = False,
    ) -> ComboPair | None:
        """Find the highest-value, weapon-compatible Producer or Co-DPS Payoff partner for `main_gem`.

        Returns None in `one_button=True` mode (strictly zero manual 2-button rotations!).
        """
        if one_button:
            return None
        sm = self.mechanics.get(main_gem.name)
        if sm is None:
            return None

        main_tags = set(main_gem.tags)
        m_ct = sm.cast_time

        # Priority order of mechanical synergies (most impactful / mandatory first)
        priority_mechs = (
            "ready_stance",
            "whirlwind",
            "ball_lightning",
            "corpse",
            "chaos_dot",
            "curse",
            "poison_gas",
            "detonator",
            "lightning_rod",
            "wall_shatter",
            "warcry_shatter",
            "heavy_stun",
            "bleed_payoff",
            "drenched_plant",
            "lightning_infusion",
            "cold_infusion",
            "fire_infusion",
            "armour_break",
            "frenzy_charge",
            "power_charge",
            "shock",
            "freeze",
            "ignite",
        )

        # Producer -> Co-DPS Payoff: Essence Drain -> Dark Effigy (+100% MORE per Chaos DoT!)
        if main_gem.name.lower() == "essence drain":
            de = self.game_data.gems_by_name.get("Dark Effigy")
            if de:
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=de.name,
                    mechanic="chaos_dot",
                    role="co_dps_payoff",
                    include_partner_in_full_dps=True,
                    rotation_dps_mult=0.88,
                )

        # A mandatory spender needs a separate producer. Shortlist compatible
        # consumers of Parried with a possible item source, then let the
        # verifier check the actual loadout. This grants no extra hits.
        if self.game_data.gem_has_skill_type(main_gem, "RequiresCharges"):
            from .charge_discovery import charge_producers, hand_candidates

            for name in charge_producers(self.game_data, main_gem):
                producer = self.game_data.active_gems_by_name[name]
                if not self._weapons_compatible(main_gem, producer):
                    continue
                if weapon_type and weapon_type not in producer.weapon_types:
                    continue
                if not any(hand_candidates(self.game_data, producer)):
                    continue
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=name,
                    mechanic="frenzy_charge",
                    role="producer",
                    include_partner_in_full_dps=False,
                    rotation_dps_mult=0.88,
                    earned_config={"useFrenzyCharges": True},
                )

        # Toxic Pustules grow only on Poison from another skill. A detonator does nothing for them, so the pair that
        # the price counts is a gas cloud cast by hand with the same bow.
        from .gas_rotation import growing_cloud

        cloud = growing_cloud(self.game_data, main_gem)
        if cloud:
            return ComboPair(main_skill=main_gem.name, partner_skill=cloud.name, mechanic="pustule_growth",
                             role="producer", include_partner_in_full_dps=False, rotation_dps_mult=0.88)

        # Druid Werewolf Cross Slash -> Lunar Assault (Cold Freeze + Shred Ice Fragments enabler)
        if main_gem.name.lower() == "cross slash":
            la = self.game_data.gems_by_name.get("Lunar Assault")
            if la and self._weapons_compatible(main_gem, la):
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=la.name,
                    mechanic="freeze",
                    role="producer",
                    include_partner_in_full_dps=False,
                    rotation_dps_mult=0.88,
                    earned_config={"conditionEnemyChilled": True, "conditionEnemyFrozen": True},
                    partner_supports=("Freeze", "Cold Exposure", "Rapid Attacks II"),
                )

        # Bow Ice Shot -> Snipe (Frozen boss burst payoff: Freeze with Ice Shot, shatter with Snipe Icy Blast)
        if main_gem.name.lower() == "ice shot":
            sn = self.game_data.gems_by_name.get("Snipe")
            if sn and self._weapons_compatible(main_gem, sn):
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=sn.name,
                    mechanic="freeze",
                    role="co_dps_payoff",
                    include_partner_in_full_dps=False,
                    rotation_dps_mult=0.92,
                    earned_config={"conditionEnemyChilled": True},
                    partner_supports=("Supercritical", "Concentrated Area", "Elemental Armament II"),
                )

        # Crossbow Incendiary Shot -> Rapid Shot (Heat producer for 2.0x Ignite) or Oil Grenade fallback
        if main_gem.name.lower() == "incendiary shot":
            rs = self.game_data.gems_by_name.get("Rapid Shot")
            if rs and self._weapons_compatible(main_gem, rs):
                from poe2_engine.combat_mechanics import training_verified
                from poe2_engine.official_credit import allowed as _credit_allowed

                inc_cfg: dict[str, Any] = {"conditionEnemyIgnited": True}
                if training_verified("incendiary_shot_heat_supply") or _credit_allowed("incendiary_shot_heat_supply", "supply"):
                    inc_cfg["incendiaryShotConsumedHeat"] = True
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=rs.name,
                    mechanic="ignite",
                    role="producer",
                    include_partner_in_full_dps=False,
                    rotation_dps_mult=0.90,
                    earned_config=inc_cfg,
                    partner_supports=("Martial Tempo", "Prolonged Duration II"),
                )
            og = self.game_data.gems_by_name.get("Oil Grenade")
            if og and self._weapons_compatible(main_gem, og):
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=og.name,
                    mechanic="ignite",
                    role="producer",
                    include_partner_in_full_dps=False,
                    rotation_dps_mult=0.90,
                    earned_config={"conditionEnemyIgnited": True},
                    partner_supports=("Magnified Area II", "Prolonged Duration II", "Fire Exposure"),
                )

        # 1.0 Chaos Decay Payoff -> Inflictor: Soulrend / Soul Extraction <- Essence Drain (PoB2 #2727 Decay uptime!)
        # Never put Essence Drain's statSet=1 Hit into FullDPS alongside Soul Extraction's continuous channel.
        if main_gem.name.lower() in ("soulrend", "soul extraction"):
            ed = self.game_data.gems_by_name.get("Essence Drain")
            if ed:
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=ed.name,
                    mechanic="decay",
                    role="setup",
                    include_partner_in_full_dps=False,
                    rotation_dps_mult=0.88,
                )

        # Producer -> Detonator: Poison Trap -> Fire Trap (both use TrapTool + unlocks Leave No Trace & Dread Engineer's Concoction!)
        if main_gem.name.lower() == "poison trap":
            ft = self.game_data.gems_by_name.get("Fire Trap") or self.game_data.gems_by_name.get("Rolling Magma")
            if ft:
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=ft.name,
                    mechanic="poison_gas",
                    role="co_dps_payoff" if ft.name == "Fire Trap" else "producer",
                    include_partner_in_full_dps=(ft.name == "Fire Trap"),
                    rotation_dps_mult=0.88,
                    earned_config={"conditionEnemyIgnited": True, "conditionEnemyPoisoned": True},
                )

        # Producer -> Detonator: Gas Arrow / Gas Grenade -> weapon-compatible [Detonator] skill (Flame Wall is NOT a Detonator in PoE2 1.0!)
        if "poison_gas" in sm.produces and main_gem.name.lower() in ("gas arrow", "gas grenade"):
            if main_gem.name.lower() == "gas arrow":
                det = (
                    self.game_data.gems_by_name.get("Rolling Magma")
                    or self.game_data.gems_by_name.get("Detonating Arrow")
                )
            else:
                det = (
                    self.game_data.gems_by_name.get("Explosive Shot")
                    or self.game_data.gems_by_name.get("Explosive Grenade")
                )
            if det:
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=det.name,
                    mechanic="poison_gas",
                    role="producer",
                    include_partner_in_full_dps=False,
                    rotation_dps_mult=0.86,
                    earned_config={"conditionEnemyIgnited": True},
                )

        # Special producer -> persistent co-DPS ground payoff: Melee Strike -> Tempest Bell
        wtypes_low = {w.lower() for w in (main_gem.weapon_types or [])}
        if "combo_strike" in sm.produces and ({"quarterstaff", "staff", "unarmed"} & wtypes_low or "quarterstaff" in main_tags):
            bell = self.game_data.gems_by_name.get("Tempest Bell")
            if bell and self._weapons_compatible(main_gem, bell):
                # Placed once every ~4.5s (1.0s cast) -> honest action-time factor ~0.82
                rot = round(4.5 / (4.5 + max(0.6, float(bell.cast_time or 1.0))), 3)
                return ComboPair(
                    main_skill=main_gem.name,
                    partner_skill=bell.name,
                    mechanic="tempest_bell",
                    role="co_dps_payoff",
                    include_partner_in_full_dps=True,
                    rotation_dps_mult=rot,
                    earned_config={"multiplierCombo": 6},
                )

        # Standard consumer -> producer search
        for mech in priority_mechs:
            if mech not in sm.consumes:
                continue
            candidates = [
                g for g in self.producers_by_mech.get(mech, [])
                if g.name != main_gem.name
                and self._weapons_compatible(main_gem, g)
                and (g.tier > 0 or g.name in ("Whirling Slash", "Unearth", "Ball Lightning"))
            ]
            if mech == "armour_break":
                # Reservation buffs belong in the spirit budget. In particular,
                # gaining stacks *when* armour breaks is not a setup attack.
                candidates = [g for g in candidates if "persistent" not in g.tags]
            if weapon_type:
                wt_l = weapon_type.strip().lower()
                candidates = [
                    g for g in candidates
                    if not g.weapon_types
                    or any(w.lower() == wt_l for w in g.weapon_types)
                    or ("shield" in {w.lower() for w in g.weapon_types} and "shield" in {w.lower() for w in (main_gem.weapon_types or ())})
                ]
            if preferred_partner:
                pref_l = preferred_partner.strip().lower()
                pref_matches = [g for g in candidates if g.name.lower() == pref_l]
                if pref_matches:
                    candidates = pref_matches
                else:
                    continue
            if not candidates:
                continue

            if mech == "ready_stance":
                gd = self.game_data
                if not dual_wield and not preferred_partner:
                    candidates = [g for g in candidates if not gd.gem_has_skill_type(g, "DualWieldOnly")]
                if not candidates:
                    continue

                def rank_stance(g):
                    blood = gd.gem_has_skill_type(g, "SkillConsumesParried")
                    sand = gd.gem_has_skill_type(g, "CreatesSandDisk")
                    return (blood and sand, blood if bleed else sand, g.tier)

                opener = max(candidates, key=rank_stance)
                return ComboPair(
                    main_skill=main_gem.name, partner_skill=opener.name, mechanic=mech,
                    role="producer", include_partner_in_full_dps=False, rotation_dps_mult=1.0,
                    partner_supports=("Rapid Attacks II", "Defensive Stance", "Cleaving Stance"),
                )

            # Prefer PoB2-measured ailment buildup / merging shotgun multipliers / same-weapon / ground-orb enablers
            from poe2_engine.skill_profiles import get_skill_profile as _get_prof

            def _rank_producer(g: GemInfo) -> tuple[int, float, int, float]:
                nm = g.name.lower()
                gtags = set(g.tags)
                gd_low = (g.description or "").lower()
                g_prof = _get_prof(self.game_data, g)
                same_weap = 1 if (wtypes_low and bool({w.lower() for w in (g.weapon_types or ())} & wtypes_low)) else 0
                passive_acc_pen = 0.25 if "passively generate" in gd_low else 1.0
                merge_mult = 5.0 if g_prof.flags.get("merging") else 1.0
                if mech == "wall_shatter":
                    is_attack_shatter = 1 if ("slam" in gtags or nm == "shield charge") else 0
                    has_cd = 1 if ("cooldown" in gtags or "warcry" in gtags or "channelling" in gtags) else 0
                    is_grounded_slam = 1 if ("slam" in gtags and "travel" not in gtags and "channelling" not in gtags and "fire" not in gtags) else 0
                    own_dps = float(g_prof.best.effective_dps or 0.0) if is_attack_shatter else 0.0
                    # Purely data-driven: zero-cooldown repeatable grounded Slams > travel/cooldown Warcries; higher PoB2 DPS / tier first
                    tier_rank = float(g.tier or 0) * (1.2 if "payoff" in gtags else 1.0)
                    return (
                        (1 - has_cd) * 2 + is_grounded_slam,
                        own_dps if own_dps > 0.0 else tier_rank,
                        is_attack_shatter,
                        -float(g.cast_time or 0.75),
                    )
                if mech == "freeze":
                    buildup_score = round(float(g_prof.best.freeze_buildup_avg or 0.0) * merge_mult * passive_acc_pen, 4)
                    is_orb_or_same = 1 if (same_weap or bool(gtags & {"orb", "duration", "storm", "hazard"})) else 0
                    return (is_orb_or_same + same_weap, buildup_score, -int(g.tier or 1), -float(g.cast_time or 0.75))
                if mech == "shock":
                    s_score = round(float(g_prof.best.shock_chance or 0.0) * merge_mult * passive_acc_pen, 3)
                    is_orb = 2 if bool(gtags & {"orb", "duration", "storm", "hazard"}) else same_weap
                    return (is_orb, s_score, -int(g.tier or 1), -float(g.cast_time or 0.75))
                preferred = 2 if nm in (
                    "lingering illusion", "whirling slash", "ball lightning", "unearth", "lightning rod",
                    "essence drain", "contagion", "armour piercing rounds", "armour breaker",
                    "sniper's mark", "seismic cry", "infernal cry", "fortifying cry", "rolling slam", "flash grenade", "rake",
                    "oil grenade", "explosive shot",
                ) else (1 if nm in (
                    "thunderstorm", "orb of storms", "frost bomb", "flame wall",
                    "living bomb", "siphoning strike", "despair", "gas arrow", "gas grenade",
                    "explosive grenade", "explosive spear",
                ) else 0)
                is_orb_or_dur = 1 if (gtags & {"orb", "duration", "storm", "mark", "hazard", "warcry", "curse"}) else 0
                ct = float(g.cast_time or 0.75)
                return (preferred, float(same_weap), is_orb_or_dur, -ct)

            candidates.sort(key=_rank_producer, reverse=True)
            partner = candidates[0]
            p_sm = self.mechanics.get(partner.name)
            p_ct = p_sm.cast_time if p_sm else 0.75

            # Determine honest includeInFullDPS + earned PoB2 config + rotation cast-time factor
            earned: dict[str, Any] = {}
            include_full = False
            rot_mult = 1.0
            role = "producer"

            if mech == "whirlwind":
                earned["whirlwindStages"] = 3
                earned["conditionHitMeleeRecently"] = True
            elif mech == "detonator":
                # Firing bolts + detonating with Explosive Shot (or Mirage Archer auto-detonation)
                rot_mult = 0.88
            elif mech == "lightning_rod":
                # Lightning Rod is planted every ~4.0s and triggered by chaining Lightning Arrow. One bow fires both, so
                # the paid cycle counts the bursts. Adding both skills at their full rate would count the time twice.
                role = "co_dps_payoff"
                rot_mult = round(4.0 / (4.0 + p_ct), 3)  # ~0.80 honest action-time factor
                earned["conditionEnemyShocked"] = True
            elif mech == "drenched_plant":
                earned["conditionEnemyShocked"] = True
            elif mech == "lightning_infusion":
                # Do not emit unverified conditionInfusionConsumedRecently / arcLightningInfused without witnessed supply!
                earned["conditionEnemyShocked"] = True
            elif mech == "cold_infusion":
                earned["conditionEnemyChilled"] = True
            elif mech == "fire_infusion":
                # Living Bomb deals 0 hit damage when planted and fire_infusion pickup is unverified; emit no free config flags.
                pass
            elif mech == "chaos_dot":
                include_full = True
                role = "co_dps_payoff"
                rot_mult = 0.88
            elif mech == "poison_gas":
                rot_mult = 0.86
                earned["conditionEnemyIgnited"] = True
            elif mech in ("wall_shatter", "warcry_shatter"):
                p_tags_w = {t.lower() for t in (partner.tags or ())}
                from poe2_engine.boss_states import shield_wall_shatter_allowed
                if (main_gem.name.lower() == "shield wall" or "wall" in main_tags) and shield_wall_shatter_allowed(
                    partner.name, p_tags_w, source="synergy"
                ):
                    earned["conditionShieldWallSlammed"] = True
                if ("slam" in p_tags_w and "totem" not in p_tags_w) or partner.name.lower() == "shield charge":
                    from poe2_engine.rotation_optimizer import requires_wall_shatter
                    include_full = requires_wall_shatter(main_gem)  # only this pair has a cycle that shares the time
                    role = "co_dps_payoff"
                    rot_mult = 0.55
                else:
                    rot_mult = 0.88
            elif mech == "heavy_stun":
                rot_mult = 0.85
                # Do NOT emit unearned permanent `conditionEnemyHeavyStunned = True` (boss Heavy Stun is brief & unverified).
            elif mech == "bleed_payoff":
                rot_mult = 0.86
                earned["conditionEnemyBleeding"] = True
            elif mech == "armour_break":
                from poe2_engine.boss_states import armour_stays_broken
                from poe2_engine.pob_runtime import GroupWitness
                main_consumes = (
                    main_gem.name.strip().lower() == "leap slam"
                    or self.game_data.gem_has_skill_type(main_gem, "ConsumesFullyBrokenArmour")
                )
                partner_consumes = (
                    partner.name.strip().lower() == "leap slam"
                    or self.game_data.gem_has_skill_type(partner, "ConsumesFullyBrokenArmour")
                )
                probe_witnesses = [
                    GroupWitness(
                        index=1, label="Main", gem_name=main_gem.name,
                        speed=1.0, hit_chance=100.0,
                        consumes_armour_break=main_consumes,
                    ),
                    GroupWitness(
                        index=2, label="Partner", gem_name=partner.name,
                        speed=1.0, hit_chance=100.0,
                        armour_break_per_hit=0.0 if partner_consumes else 10000.0,
                        armour_break_duration=15.0,
                        enemy_base_armour=8063.0,
                        consumes_armour_break=partner_consumes,
                    ),
                ]
                if armour_stays_broken(probe_witnesses):
                    earned["conditionEnemyArmourBroken"] = True
            elif mech == "frenzy_charge":
                earned["useFrenzyCharges"] = True
            elif mech == "power_charge":
                earned["usePowerCharges"] = True
            elif mech == "shock":
                earned["conditionEnemyShocked"] = True
            elif mech == "freeze":
                earned["conditionEnemyChilled"] = True
                desc_m = (main_gem.description or "").lower()
                m_prof_f = _get_prof(self.game_data, main_gem)
                if (
                    m_prof_f.payoff_condition == "freeze"
                    or main_gem.name.lower() == "snipe"
                    or "consume freeze" in desc_m
                    or "consumes freeze" in desc_m
                    or "consume the freeze" in desc_m
                ):
                    earned["conditionEnemyFrozen"] = True
                    rot_mult = 0.85
            elif mech == "ignite":
                earned["conditionEnemyIgnited"] = True

            # Avoid duplicate-counting for skills whose mandatory 1:1 cast cadence is already modeled in scoring.py
            if mech in ("ball_lightning", "corpse"):
                rot_mult = 1.0  # scoring.py already computes exact 1:1 cycle rate for Lightning Warp / DD

            return ComboPair(
                main_skill=main_gem.name,
                partner_skill=partner.name,
                mechanic=mech,
                role=role,
                include_partner_in_full_dps=include_full,
                rotation_dps_mult=rot_mult,
                earned_config=earned,
            )

        return None

    def candidate_combo_partners(
        self,
        main_gem: GemInfo,
        one_button: bool = False,
        limit: int = 3,
        weapon_type: str | None = None,
        dual_wield: bool = False,
        bleed: bool = False,
    ) -> list[ComboPair]:
        """Return up to `limit` distinct PoB2-derived Producer -> Consumer candidate pairs for paid-rotation competition."""
        if one_button:
            return []
        primary = self.resolve_combo_partner(main_gem, one_button=False, weapon_type=weapon_type,
                                             dual_wield=dual_wield, bleed=bleed)
        if primary is None:
            return []
        out: list[ComboPair] = [primary]
        seen_p = {primary.partner_skill.lower()}
        from .oil_rotation import oil_partner

        oil = oil_partner(self.game_data, main_gem)
        if oil and limit > 1 and oil.name.lower() not in seen_p and (not weapon_type or weapon_type in oil.weapon_types):
            out.append(ComboPair(main_skill=main_gem.name, partner_skill=oil.name, mechanic="oil_ground",
                                 role="producer", include_partner_in_full_dps=False, rotation_dps_mult=0.88))
            seen_p.add(oil.name.lower())
        sm = self.mechanics.get(main_gem.name)
        if sm is None:
            return out
        # Rank candidates by PoB2 effectiveness so the top `limit` includes the strongest Slams + Warcries
        from poe2_engine.skill_profiles import get_skill_profile as _get_prof_c

        mech_order = [primary.mechanic] + [m for m in sm.consumes if m != primary.mechanic]
        for mech in mech_order:
            prods = list(self.producers_by_mech.get(mech, []))
            if mech == "wall_shatter":
                def _ws_cand_key(g: GemInfo) -> tuple[int, float, int]:
                    gt = set(g.tags)
                    is_w = 1 if ("warcry" in gt or "channelling" in gt) else 0
                    is_gslam = 1 if ("slam" in gt and "travel" not in gt and "channelling" not in gt and "fire" not in gt) else 0
                    dps_c = float(_get_prof_c(self.game_data, g).best.effective_dps or 0.0)
                    tier_c = float(g.tier or 0) * (1.2 if "payoff" in gt else 1.0)
                    return (1 - is_w + is_gslam, dps_c if dps_c > 0.0 else tier_c, int(g.tier or 0))
                slams_sorted = sorted([g for g in prods if "warcry" not in set(g.tags)], key=_ws_cand_key, reverse=True)
                cries_sorted = sorted([g for g in prods if "warcry" in set(g.tags)], key=_ws_cand_key, reverse=True)
                # Interleave top Slams + top Warcry so MAP-Elites competes BOTH zero-cooldown Slams and Warcries!
                prods = slams_sorted[: max(1, limit - 2)] + cries_sorted[:2] + slams_sorted[max(1, limit - 2) :]
            for g in prods:
                if len(out) >= limit:
                    break
                if g.name == main_gem.name or g.name.lower() in seen_p:
                    continue
                if not self._weapons_compatible(main_gem, g) or g.tier <= 0:
                    continue
                if not dual_wield and self.game_data.gem_has_skill_type(g, "DualWieldOnly"):
                    continue
                if weapon_type and g.weapon_types:
                    wt_l = weapon_type.strip().lower()
                    g_wts = {w.lower() for w in g.weapon_types}
                    if wt_l not in g_wts and not ("shield" in g_wts and "shield" in {w.lower() for w in (main_gem.weapon_types or ())}):
                        continue
                cp = self.resolve_combo_partner(main_gem, one_button=False, preferred_partner=g.name, weapon_type=weapon_type)
                if cp is None or cp.partner_skill.lower() in seen_p:
                    continue  # a pair with a fixed partner answers every proposal with the same one
                seen_p.add(cp.partner_skill.lower())
                out.append(cp)
            if len(out) >= limit:
                break
        return out

    def list_combos(self, skill_filter: str | None = None, limit: int = 40) -> list[ComboPair]:
        """List discovered Producer -> Consumer pairs across all active skills in the current PoB2 patch."""
        out: list[ComboPair] = []
        seen: set[tuple[str, str]] = set()
        filt = skill_filter.strip().lower() if skill_filter else None
        for gem in sorted(self.game_data.active_gems, key=lambda g: g.name):
            if gem.is_support or gem.tier <= 0:
                continue
            if filt and filt not in gem.name.lower():
                continue
            pair = self.resolve_combo_partner(gem, one_button=False)
            if pair is None:
                continue
            key = (pair.main_skill, pair.partner_skill)
            if key in seen:
                continue
            seen.add(key)
            out.append(pair)
            if len(out) >= limit:
                break
        return out


def get_synergy_graph(game_data: GameData) -> ProducerConsumerGraph:
    """Cached ProducerConsumerGraph builder attached to `game_data`."""
    cached = getattr(game_data, "_synergy_graph_cache", None)
    if cached is None:
        cached = ProducerConsumerGraph(game_data)
        setattr(game_data, "_synergy_graph_cache", cached)
    return cached


# ---------------------------------------------------------------------------
# 4. One-Button / "Lazy Build" Eligibility Classifier
# ---------------------------------------------------------------------------

_MANDATORY_TWO_BUTTON_NAMES = {
    "hexblast",
    "detonate dead",
    "lightning warp",
    "living bomb",
    "volatile dead",
    "bitter dead",
    "decompose",
    "elemental sundering",
    "snap",
    "tempest bell",
    "shockburst rounds",
    "galvanic rounds",
    "snipe",
    "flameblast",
    "dark effigy",     # Totem only fires at enemies already afflicted by a Chaos DoT debuff
    "fortifying cry",  # Triggers Shield Wave only when subsequent Shield Attacks deal damage
}


_PAYOFF_CONSUME_SKILL_TYPES: tuple[str, ...] = (
    "SkillConsumesFreeze",
    "SkillConsumesShock",
    "SkillConsumesIgnite",
    "SkillConsumesPowerChargesOnUse",
    "SkillConsumesFrenzyChargesOnUse",
    "SkillConsumesEnduranceChargesOnUse",
    "SkillConsumesParried",
    "SkillConsumesBleed",
    "SkillConsumesPoison",
    "SkillConsumesArmourBreak",
    "SkillConsumesCombo",
)

_PAYOFF_REQUIRES_SETUP_PHRASES: tuple[str, ...] = (
    "consume the freeze",
    "consumes the freeze",
    "consume freeze",
    "consumes freeze",
    "consume the elemental",
    "consume their shock",
    "consume shock",
    "consumes shock",
    "consuming ignite",
    "consume ignite",
    "consumes ignite",
    "consume bleeding",
    "consumes the debuff",
    "consumes a cold infusion",
    "consumes a fire infusion",
    "consumes a lightning infusion",
    "detonate a curse",
    "affected by a lightning ailment",
    "affected by lightning ailments",
    "significantly more damage to shocked",
    "suffered blood loss",
    "hitting a target that is poisoned",
    "poisoned enemy",
    "enemies with fully broken armour",
    "bleeding targets hit",
    "the pulse itself deals no damage",
    "consuming freeze",
    "are consumed to fuel",
)


def _payoff_requires_setup(gem: GemInfo, game_data: GameData | None = None) -> bool:
    """Return True iff a `payoff`-tagged skill genuinely requires an external setup/consumption prerequisite.

    Unconditional attacks whose base statSet 1 deals full standalone damage and merely grant an
    optional bonus effect on primed targets (e.g. Sunder, Leap Slam, Vaulting Impact) return False.
    """
    if game_data is not None:
        if any(game_data.gem_has_skill_type(gem, st) for st in _PAYOFF_CONSUME_SKILL_TYPES):
            return True
    desc_low = (gem.description or "").lower()
    if any(phrase in desc_low for phrase in _PAYOFF_REQUIRES_SETUP_PHRASES):
        return True
    if gem.stat_sets:
        ss0 = gem.stat_sets[0]
        ss0_stats = {str(x).lower() for x in (ss0.get("stats") or ())}
        if "base_deal_no_damage" in ss0_stats or bool(ss0.get("projectilesNotFired")):
            return True
        from poe2_engine.skill_profiles import classify_part_condition

        if classify_part_condition(str(ss0.get("label") or ""), "", desc_low):
            return True
    return False


def is_one_button_skill(gem: GemInfo, game_data: GameData | None = None) -> tuple[bool, str]:
    """Return `(eligible, reason)` for true One-Button / Lazy Build gameplay.

    Excludes skills that mechanically require a second setup skill (corpses, curses,
    Ball Lightning, ailment/charge-consuming payoffs, combo finishers). Allows standalone
    1-button attacks (including unconditional base-hit attacks that carry an optional
    `payoff` bonus tag), spells, persistent minions, totems, shapeshift attacks, and
    auto-trigger Meta skills (Cast on Critical / Cast on Elemental Ailment).
    """
    from poe2_engine.data_extractor import requires_mana_fuel_spending, requires_runic_ward_pool
    from poe2_engine.rotation_optimizer import (
        _COMMAND_ONLY_DJINN_EFFECT_IDS,
        is_living_bomb_skill,
        requires_corpse,
        requires_crystal_break,
        requires_wall_shatter,
    )

    if requires_wall_shatter(gem):
        return False, "requires a witnessed shatter for repeatable clear"
    if requires_crystal_break(gem):
        return False, "requires an explicit crystal breaker"
    if is_living_bomb_skill(gem):
        return False, "requires a hitting partner to detonate threshold seed"
    if requires_corpse(gem):
        return False, "requires corpse generator"
    name_low = gem.name.lower()
    if (
        getattr(gem, "granted_effect_id", "") in _COMMAND_ONLY_DJINN_EFFECT_IDS
        or name_low in ("kelari, the tainted sands", "ruzhan, the blazing sword", "navira, the last mirage", "kelari's malediction")
    ):
        return False, "requires manual Command casts (no idle attack)"
    tags = set(gem.tags)
    desc_low = (gem.description or "").lower()

    if requires_mana_fuel_spending(gem):
        return False, "requires spending Mana on other skills to build Fuel"
    if requires_runic_ward_pool(gem):
        return False, "requires Runic Ward pool and generator"
    if name_low in _MANDATORY_TWO_BUTTON_NAMES:
        return False, "requires mandatory setup skill"
    if "conditional" in tags:
        return False, "conditional/combo finisher"
    if "payoff" in tags and "minion" not in tags and _payoff_requires_setup(gem, game_data=game_data):
        return False, "requires setup ailment payoff"
    if "half of the duration has expired" in desc_low:
        return False, "requires curse expiry window"
    if "ball lightning" in desc_low and name_low != "ball lightning":
        return False, "requires Ball Lightning setup"
    if ("consume a corpse" in desc_low or "cause a corpse to" in desc_low or "detonate a corpse" in desc_low) and "minion" not in tags:
        return False, "requires corpse generator"
    if "build combo by" in desc_low:
        return False, "requires combo-builder strike"
    if "consumes shock" in desc_low or "consumes freeze" in desc_low or "consumes ignite" in desc_low:
        return False, "requires ailment setup"

    if "minion" in tags:
        return True, "passive minion army (0-1 button)"
    if "meta" in tags and "trigger" in tags:
        return True, "auto-trigger meta loop (1 button)"
    if "totem" in tags:
        return True, "totem placement (1 button)"
    return True, "standalone 1-button skill"


# ---------------------------------------------------------------------------
# 5. Slow Boss-Nuke Detector & Set-2 Map Clear Skill Resolver
# ---------------------------------------------------------------------------

def is_slow_boss_nuke(gem: GemInfo) -> bool:
    """Return True if `gem` is a charge-and-release channelling nuke or pure single-target boss skill.

    Explicitly excludes continuous/moving channelling skills tagged `sustained` or `travel`
    (e.g. Incinerate, Flame Breath, Rampage, Fury of the Mountain, Volcano, Shield Charge,
    and future PoE2 1.0 moving channels like Cyclone).
    """
    mlow = gem.name.lower()
    tags = set(gem.tags)
    desc_low = (gem.description or "").lower()
    if "sustained" in tags or "travel" in tags:
        return False
    if mlow in ("plasma blast", "snipe", "flameblast", "hammer of the gods"):
        return True
    if "channelling" in tags or "lengthy charging" in desc_low or "charging period" in desc_low:
        return True
    if "strike" in tags and "area" not in tags and "projectile" not in tags:
        return True
    return False


def resolve_clear_skill(
    main_gem: GemInfo,
    game_data: GameData,
    one_button: bool = False,
) -> GemInfo | None:
    """Pick a fast same-weapon (or matching-element spell) Set-2 map clear skill for slow boss nukers.

    Returns None for skills that already clear well on their own or in `one_button=True` mode.
    """
    if one_button or not is_slow_boss_nuke(main_gem):
        return None
    mw = {w.lower() for w in (main_gem.weapon_types or [])}
    tags = set(main_gem.tags)

    # Preferred fast clear skills by weapon class (all checked live against game_data so patch-agnostic)
    if "crossbow" in mw or "ammunition" in tags:
        preferred = ("Shockburst Shards", "Galvanic Shards", "Explosive Shot", "Permafrost Bolts", "Fragmentation Rounds")
    elif "two hand sword" in mw or "one hand sword" in mw or "sword" in tags:
        preferred = ("Cyclone", "Charged Slash", "Earthrend")
    elif "dagger" in mw:
        preferred = ("Cobra Lash", "Whirling Blades", "Blade of Night")
    elif "bow" in mw:
        preferred = ("Ice Shot", "Lightning Arrow", "Spiral Volley", "Gas Arrow")
    elif "spear" in mw:
        preferred = ("Lightning Spear", "Twister", "Glacial Lance")
    elif "staff" in mw or "quarterstaff" in mw:
        preferred = ("Storm Wave", "Ice Strike", "Whirling Assault")
    elif "talisman" in mw:
        preferred = ("Lunar Assault", "Shred", "Rampage", "Maul")
    elif "mace" in mw or "two hand mace" in mw or "one hand mace" in mw:
        preferred = ("Sunder", "Rolling Slam", "Stampede")
    elif "spell" in tags and "attack" not in tags:
        if "lightning" in tags:
            preferred = ("Spark", "Arc", "Ball Lightning")
        elif "cold" in tags:
            preferred = ("Ice Nova", "Frostbolt", "Eye of Winter")
        elif "fire" in tags:
            preferred = ("Fireball", "Firestorm", "Ember Fusillade")
        else:
            preferred = ("Bone Cage", "Essence Drain", "Spark")
    else:
        preferred = ()

    for pname in preferred:
        if pname.lower() == main_gem.name.lower():
            continue
        cand = game_data.gems_by_name.get(pname)
        if cand and not cand.is_support:
            return cand

    # Fallback: dynamically find any fast non-channelling Area/Projectile skill sharing weapon class (Day-0 1.0 safe!)
    if mw:
        for g in game_data.active_gems:
            if g.is_support or g.tier <= 0 or g.name == main_gem.name:
                continue
            gw = {w.lower() for w in (g.weapon_types or [])}
            gtags = set(g.tags)
            if (mw & gw) and ("area" in gtags or "projectile" in gtags) and not is_slow_boss_nuke(g):
                return g
    return None


def clears_packs_alone(gem: GemInfo, game_data: GameData) -> bool:
    """Whether this skill can be repeated on packs without the help of another button."""
    if gem.is_support or gem.is_spirit or gem.spirit_cost > 0 or gem.tier <= 0:
        return False
    if gem.cooldown > 1.5 or is_slow_boss_nuke(gem) or not is_one_button_skill(gem, game_data=game_data)[0]:
        return False
    tags = {t.lower() for t in gem.tags}
    return not tags & {"curse", "mark", "warcry", "buff", "offering", "minion", "meta"} and bool(
        tags & {"area", "projectile", "chaining", "nova"})


def own_clear_skills(main_gem: GemInfo, game_data: GameData, skill_groups: list[dict[str, Any]]) -> list[GemInfo]:
    """The skills of a finished build that could clear its packs. The one that was added for packs comes first."""
    on = [g for g in skill_groups if g.get("enabled", True) and g.get("gems") and g["gems"][0].get("enabled", True)]
    on.sort(key=lambda g: not str(g.get("label") or "").lower().startswith(("set-2 clear", "clear")))
    gems = [game_data.gems_by_name.get(n) for n in dict.fromkeys(g["gems"][0]["name"] for g in on)]
    return [g for g in gems if g is not None and g.name != main_gem.name and clears_packs_alone(g, game_data)]


def candidate_clear_skills(
    main_gem: GemInfo,
    game_data: GameData,
    limit: int = 3,
) -> list[GemInfo]:
    """Data-driven candidate Set-2 / secondary-ammo pack-clear skills sharing weapon compatibility or spell element."""
    from poe2_engine.skill_profiles import get_skill_profile

    mw = {w.lower() for w in (main_gem.weapon_types or [])}
    m_tags = {t.lower() for t in main_gem.tags}
    m_prof = get_skill_profile(game_data, main_gem)
    m_eles = m_tags & {"fire", "cold", "lightning", "chaos", "physical"}
    if not m_eles:
        m_eles = m_prof.effective_element_tags(main_gem)
    is_spell_only = ("spell" in m_tags) and ("attack" not in m_tags) and not mw

    scored: list[tuple[float, GemInfo]] = []
    for g in game_data.active_gems:
        if g.name == main_gem.name or not clears_packs_alone(g, game_data):
            continue
        gt = {t.lower() for t in g.tags}
        gw = {w.lower() for w in (g.weapon_types or [])}
        if mw:
            if not (mw & gw):
                continue
        elif is_spell_only:
            if "spell" not in gt or gw:
                continue
        else:
            continue

        gp = get_skill_profile(game_data, g)
        g_eles = gt | gp.effective_element_tags(g)
        ele_match = 1.5 if (m_eles & g_eles) else 0.0
        shotgun_bonus = 1.6 if game_data.gem_is_merging_shotgun(g, 1) else 0.0
        aoe_chain_bonus = (0.9 if "chaining" in gt else 0.0) + (0.7 if "area" in gt else 0.0) + (0.6 if "projectile" in gt else 0.0)
        freeze_pack_bonus = 1.1 if float(gp.best.freeze_buildup_avg or 0.0) >= 8.0 else 0.0
        spd_bonus = min(1.5, max(0.3, float(gp.best.speed or 1.0)) * 0.45)
        # Do not pick a pure conditional single-consume finisher as a standalone trash-clear skill
        consume_pen = -2.0 if game_data.gem_has_skill_type(g, "SkillConsumesFreeze") else 0.0
        sc = ele_match + shotgun_bonus + aoe_chain_bonus + freeze_pack_bonus + spd_bonus + consume_pen
        if sc > 1.2:
            scored.append((sc, g))

    scored.sort(key=lambda r: (-r[0], r[1].tier, r[1].name))
    return [g for _, g in scored[:limit]]
