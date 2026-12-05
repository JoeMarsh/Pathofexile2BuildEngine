"""Budget-tiered realistic rare & unique gear synthesizer using real PoE2 bases."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from poe2_engine.data_extractor import GameData, GemInfo
from poe2_engine.economy import EconomySnapshot


@dataclass
class GearPlan:
    items: list[dict[str, str]]  # [{"slot": "Weapon 1", "raw": "..."}]
    estimated_divines: float
    weapon_type: str
    defense_profile: str  # "life_evasion", "life_armour", "es_hybrid"
    offense_profile: str = "hit_crit"  # "hit_crit", "bleed", "ignite", "poison", "minion_spirit"
    equipped_uniques: list[dict[str, Any]] = field(default_factory=list)
    jewel_raw: str = ""
    unique_jewel_raw: str = ""
    anoint_notable: str = ""
    character_runes: dict[str, str] = field(default_factory=dict)


OFFENSE_PROFILES = ("hit_crit", "chaos_dot", "bleed", "ignite", "poison", "minion_spirit")


def eligible_offense_profiles(main_gem: GemInfo, ascendancy_name: str = "") -> tuple[str, ...]:
    """Return patch-agnostic searchable offense scaling axes compatible with `(main_gem, ascendancy)`."""
    tags = set(main_gem.tags)
    mlow = main_gem.name.lower()
    asc_low = ascendancy_name.strip().lower()
    desc_low = (main_gem.description or "").lower()
    if "minion" in tags and mlow != "manifest weapon":
        return ("minion_spirit",)
    opts: list[str] = []
    if ("chaos" in tags and "duration" in tags and ("spell" in tags or "totem" in tags)) or mlow in (
        "essence drain", "contagion", "dark effigy", "vine arrow",
    ):
        opts.append("chaos_dot")
    opts.append("hit_crit")
    is_attack = "attack" in tags
    # Blood Mage's Blood Barbs lets elemental hits contribute to Bleed magnitude!
    if asc_low == "blood mage" or "bleed" in tags or "bleeding" in desc_low or (is_attack and "physical" in tags):
        opts.append("bleed")
    if "fire" in tags or "ignite" in desc_low or "burning" in desc_low:
        opts.append("ignite")
    if "chaos" in tags or "poison" in tags or "poison" in desc_low or (is_attack and asc_low == "pathfinder"):
        opts.append("poison")
    return tuple(dict.fromkeys(opts))


# Tiered realistic mod strengths so generated rares match real PoE2 crafting/trade tiers
# Includes SSF (pure craftable self-found rares, 0 trade), super_budget, starter, mid, and endgame.
TIER_MODS: dict[str, dict[str, Any]] = {
    "campaign_early": {
        "max_req_level": 24,
        "cost_div": 0.0,
        "life": 35,
        "es": 25,
        "res": 16,
        "chaos_res": 0,
        "attr": 10,
        "phys_pct": 55,
        "flat_phys": (6, 12),
        "flat_ele": (8, 18),
        "spd": 8,
        "spell_pct": 35,
        "gem_lvl": 1,
        "ms": 10,
        "spirit": 0,
        "def_pct": 30,
        "life_regen": 5,
        "mana_regen_pct": 20,
        "es_recharge_faster": 15,
        "es_recharge_rate": 10,
        "life_leech_pct": 0,
        "mana_leech_pct": 0,
        "life_on_kill": 6,
        "mana_on_kill": 3,
        "deflect_pct": 8,
        "local_crit": 0.0,
        "local_crit_dmg": 0,
        "spell_crit": 0,
        "global_crit": 0,
        "crit_dmg": 0,
        "rune_tier": "none",
        "use_anoint": False,
        "use_jewels": False,
    },
    "campaign_mid": {
        "max_req_level": 45,
        "cost_div": 0.02,
        "life": 60,
        "es": 45,
        "res": 24,
        "chaos_res": 10,
        "attr": 18,
        "phys_pct": 85,
        "flat_phys": (14, 28),
        "flat_ele": (18, 40),
        "spd": 12,
        "spell_pct": 55,
        "gem_lvl": 2,
        "ms": 20,
        "spirit": 25,
        "def_pct": 50,
        "life_regen": 10,
        "mana_regen_pct": 30,
        "es_recharge_faster": 25,
        "es_recharge_rate": 14,
        "life_leech_pct": 5,
        "mana_leech_pct": 4,
        "life_on_kill": 12,
        "mana_on_kill": 6,
        "deflect_pct": 12,
        "local_crit": 1.5,
        "local_crit_dmg": 12,
        "spell_crit": 32,
        "global_crit": 14,
        "crit_dmg": 15,
        "rune_tier": "basic",
        "use_anoint": False,
        "use_jewels": False,
    },
    "super_budget": {
        "max_req_level": 75,
        "cost_div": 0.25,
        "life": 82,
        "es": 62,
        "res": 29,
        "chaos_res": 14,
        "attr": 20,
        "phys_pct": 105,
        "flat_phys": (20, 40),
        "flat_ele": (26, 56),
        "spd": 14,
        "spell_pct": 72,
        "gem_lvl": 2,
        "ms": 20,
        "spirit": 35,
        "def_pct": 65,
        "life_regen": 16,
        "mana_regen_pct": 38,
        "es_recharge_faster": 32,
        "es_recharge_rate": 18,
        "life_leech_pct": 6,
        "mana_leech_pct": 5,
        "life_on_kill": 18,
        "mana_on_kill": 9,
        "deflect_pct": 16,
        "local_crit": 2.4,
        "local_crit_dmg": 15,
        "spell_crit": 45,
        "global_crit": 20,
        "crit_dmg": 20,
        "rune_tier": "basic",
        "use_anoint": True,
        "use_jewels": True,
    },
    "ssf": {
        "max_req_level": 80,
        "cost_div": 0.0,
        "life": 92,
        "es": 74,
        "res": 32,
        "chaos_res": 18,
        "attr": 24,
        "phys_pct": 120,
        "flat_phys": (24, 48),
        "flat_ele": (32, 68),
        "spd": 16,
        "spell_pct": 85,
        "gem_lvl": 3,
        "ms": 25,
        "spirit": 42,
        "def_pct": 78,
        "life_regen": 20,
        "mana_regen_pct": 45,
        "es_recharge_faster": 38,
        "es_recharge_rate": 20,
        "life_leech_pct": 6,
        "mana_leech_pct": 5,
        "life_on_kill": 22,
        "mana_on_kill": 11,
        "deflect_pct": 18,
        "local_crit": 3.2,
        "local_crit_dmg": 18,
        "spell_crit": 58,
        "global_crit": 25,
        "crit_dmg": 26,
        "rune_tier": "greater",
        "use_anoint": True,
        "use_jewels": True,
    },
    "starter": {
        "max_req_level": 78,
        "cost_div": 1.0,
        "life": 95,
        "es": 75,
        "res": 32,
        "chaos_res": 18,
        "attr": 24,
        "phys_pct": 125,
        "flat_phys": (24, 48),
        "flat_ele": (32, 68),
        "spd": 16,
        "spell_pct": 85,
        "gem_lvl": 3,
        "ms": 25,
        "spirit": 42,
        "def_pct": 80,
        "life_regen": 22,
        "mana_regen_pct": 48,
        "es_recharge_faster": 40,
        "es_recharge_rate": 21,
        "life_leech_pct": 7,
        "mana_leech_pct": 6,
        "life_on_kill": 22,
        "mana_on_kill": 11,
        "deflect_pct": 19,
        "local_crit": 3.4,
        "local_crit_dmg": 18,
        "spell_crit": 60,
        "global_crit": 26,
        "crit_dmg": 26,
        "rune_tier": "greater",
        "use_anoint": True,
        "use_jewels": True,
    },
    "mid": {
        "max_req_level": 84,
        "cost_div": 10.0,
        "life": 120,
        "es": 105,
        "res": 38,
        "chaos_res": 25,
        "attr": 30,
        "phys_pct": 155,
        "flat_phys": (34, 68),
        "flat_ele": (48, 98),
        "spd": 21,
        "spell_pct": 115,
        "gem_lvl": 4,
        "ms": 30,
        "spirit": 55,
        "def_pct": 105,
        "life_regen": 30,
        "mana_regen_pct": 62,
        "es_recharge_faster": 48,
        "es_recharge_rate": 25,
        "life_leech_pct": 8,
        "mana_leech_pct": 7,
        "life_on_kill": 30,
        "mana_on_kill": 14,
        "deflect_pct": 23,
        "local_crit": 4.2,
        "local_crit_dmg": 22,
        "spell_crit": 78,
        "global_crit": 32,
        "crit_dmg": 33,
        "rune_tier": "soul_core",
        "use_anoint": True,
        "use_jewels": True,
    },
    "endgame": {
        "max_req_level": 90,
        "cost_div": 55.0,
        "life": 145,
        "es": 135,
        "res": 42,
        "chaos_res": 32,
        "attr": 36,
        "phys_pct": 185,
        "flat_phys": (44, 86),
        "flat_ele": (65, 130),
        "spd": 25,
        "spell_pct": 140,
        "gem_lvl": 5,
        "ms": 35,
        "spirit": 68,
        "def_pct": 130,
        "life_regen": 38,
        "mana_regen_pct": 75,
        "es_recharge_faster": 54,
        "es_recharge_rate": 28,
        "life_leech_pct": 9,
        "mana_leech_pct": 8,
        "life_on_kill": 38,
        "mana_on_kill": 18,
        "deflect_pct": 26,
        "local_crit": 4.8,
        "local_crit_dmg": 25,
        "spell_crit": 95,
        "global_crit": 37,
        "crit_dmg": 38,
        "rune_tier": "soul_core",
        "use_anoint": True,
        "use_jewels": True,
    },
}


TWO_HAND_WEAPON_TYPES = {
    "Bow",
    "Crossbow",
    "Staff",
    "Quarterstaff",
    "Two Hand Mace",
    "Two Hand Sword",
    "Two Hand Axe",
    "Talisman",
}


def _pick_best_base(
    game_data: GameData,
    base_type: str,
    max_req_level: int,
    prefer_defense: str | None = None,
) -> str:
    """Choose the highest-level valid PoE2 item base matching type & level."""
    candidates = game_data.bases_by_type.get(base_type, [])
    if not candidates:
        return base_type
    eligible = [b for b in candidates if int(b.get("reqLevel", 1)) <= max_req_level]
    if not eligible:
        eligible = candidates

    def _score(b: dict[str, Any]) -> tuple[int, int, int]:
        arm = b.get("armour") or {}
        ev = int(arm.get("Evasion") or arm.get("EvasionBaseMin") or 0)
        ar = int(arm.get("Armour") or arm.get("ArmourBaseMin") or 0)
        es = int(arm.get("EnergyShield") or arm.get("EnergyShieldBaseMin") or 0)
        ward = int(arm.get("Ward") or arm.get("WardBaseMin") or 0)
        is_runeforged = "runeforged" in str(b.get("name", "")).lower() or ward > 0
        pref = 0
        primary_val = 0
        if prefer_defense == "evasion" and ev > 0:
            pref = 3 if (ar == 0 and es == 0) else 2
            primary_val = ev
        elif prefer_defense == "armour" and ar > 0:
            pref = 3 if (ev == 0 and es == 0) else 2
            primary_val = ar
        elif prefer_defense == "es" and es > 0:
            pref = 3 if (ev == 0 and ar == 0 and not is_runeforged) else (1 if is_runeforged else 2)
            primary_val = es
        elif prefer_defense == "ev_es" and ev > 0 and es > 0:
            pref = 3 if not is_runeforged else 2
            primary_val = ev + es * 3
        else:
            primary_val = ev + es * 3 + ar
        if is_runeforged and prefer_defense != "ward":
            pref -= 1
        return (pref, primary_val, int(b.get("reqLevel", 1)))

    eligible.sort(key=_score, reverse=True)
    return str(eligible[0]["name"])


def _element_for_skill(gem: GemInfo) -> str:
    if gem.name.lower() in ("cast on critical", "cast on elemental ailment"):
        return "Cold"  # Comet payload
    tags = set(gem.tags)
    if "lightning" in tags:
        return "Lightning"
    if "cold" in tags:
        return "Cold"
    if "fire" in tags:
        return "Fire"
    if "chaos" in tags:
        return "Chaos"
    return "Physical"


def _is_shield_attack_skill(gem: GemInfo) -> bool:
    low = gem.name.lower()
    tags = set(gem.tags)
    return (
        not gem.weapon_types
        and ("attack" in tags or "melee" in tags)
        and ("shield" in low or "raised shield" in (gem.description or "").lower())
    )


def _weapon_type_for_skill(gem: GemInfo, game_data: GameData) -> str:
    low = gem.name.lower()
    if low in ("cast on critical", "cast on elemental ailment"):
        return "Wand"
    tags = set(gem.tags)
    if _is_shield_attack_skill(gem):
        return "One Hand Mace"
    if gem.weapon_types:
        # Pathfinder Concoctions & unarmed skills list weapon_types=['None'] -> empty Weapon 1!
        if gem.weapon_types == ["None"] or all(w.lower() == "none" for w in gem.weapon_types):
            return "Unarmed"
        # PoE2 0_5 labels all Quarterstaff attack gems with weapon_types=['Staff'] -> map to Quarterstaff!
        if "attack" in tags and "Staff" in gem.weapon_types and len(gem.weapon_types) <= 2:
            return "Quarterstaff"
        # Prefer Two Hand Mace for multi-weapon Strength slams, Shockwave/Ancestral Warrior Totems, & Manifest Weapon
        # (prevents alphabetical lock onto 'One Hand Mace', 'Bow', or 'Claw'!)
        if "Two Hand Mace" in gem.weapon_types and (
            "slam" in tags
            or "totem" in tags
            or low in ("manifest weapon", "sunder", "hammer of the gods", "earthquake", "rolling slam", "stampede", "volcanic fissure", "boneshatter", "earthshatter", "forge hammer", "leap slam", "molten blast", "perfect strike", "armour breaker")
        ):
            return "Two Hand Mace"
        # Prefer weapon types that actually have bases in PoB2
        for wt in gem.weapon_types:
            if wt.lower() == "none":
                continue
            if wt == "Staff" and "attack" in tags:
                return "Quarterstaff"
            if wt in game_data.bases_by_type:
                return wt
            if wt == "Quarterstaff":
                for b in game_data.bases_by_type.get("Staff", []):
                    if b.get("subType") == "Warstaff" or "quarterstaff" in b["name"].lower():
                        return "Quarterstaff"
        return gem.weapon_types[0]
    if "minion" in tags:
        return "Sceptre"
    return "Wand"


def _pick_weapon_base(game_data: GameData, weapon_type: str, max_req_level: int) -> str:
    if weapon_type == "Quarterstaff":
        all_qs = [
            b
            for b in game_data.bases_by_type.get("Staff", [])
            if b.get("subType") == "Warstaff" or "quarterstaff" in b["name"].lower()
        ]
        cands = [b for b in all_qs if int(b.get("reqLevel", 1)) <= max_req_level] or all_qs
        if cands:
            cands.sort(key=lambda b: int(b.get("reqLevel", 1)), reverse=True)
            return str(cands[0]["name"])
    elif weapon_type == "Staff":
        all_st = [
            b
            for b in game_data.bases_by_type.get("Staff", [])
            if b.get("subType") != "Warstaff" and "quarterstaff" not in b["name"].lower()
        ]
        cands = [b for b in all_st if int(b.get("reqLevel", 1)) <= max_req_level] or all_st
        if cands:
            cands.sort(key=lambda b: int(b.get("reqLevel", 1)), reverse=True)
            return str(cands[0]["name"])
    return _pick_best_base(game_data, weapon_type, max_req_level)


def _defense_profile_for_gem(gem: GemInfo) -> str:
    if gem.name.lower() in ("cast on critical", "cast on elemental ailment"):
        return "es_hybrid"
    tags = set(gem.tags)
    # Talisman / Shapeshift skills tie Str==Int (50/0/50) or 0/0/0 -> use form/tag tie-breaking!
    if "shapeshift" in tags or "bear" in tags or "wolf" in tags or "wyvern" in tags:
        if "bear" in tags or "slam" in tags:
            return "life_armour"
        if "wolf" in tags:
            return "life_evasion"
    if _is_shield_attack_skill(gem):
        return "life_armour"
    # 2H Crossbow skills tie Str == Dex (50/50) and have no Shield -> Evasion + Deflection fits best!
    if "ammunition" in tags or any(w.lower() == "crossbow" for w in (gem.weapon_types or ())):
        return "life_evasion"
    if gem.req_int > max(gem.req_str, gem.req_dex) and gem.req_int > 0:
        return "es_hybrid"
    if gem.req_str >= max(gem.req_dex, gem.req_int) and gem.req_str > 0:
        return "life_armour"
    if gem.req_int >= max(gem.req_str, gem.req_dex) and gem.req_int > 0:
        return "es_hybrid"
    return "life_evasion"


def _make_raw_item(
    title: str,
    base_name: str,
    mods: list[str],
    quality: int = 20,
    runes: list[str] | None = None,
    enchants: list[str] | None = None,
    catalyst: str | None = None,
    catalyst_quality: int = 0,
    rarity: str = "RARE",
) -> str:
    if rarity.upper() == "NORMAL":
        lines = [
            "Rarity: NORMAL",
            base_name,
            f"Quality: {quality}",
        ]
    else:
        lines = [
            f"Rarity: {rarity.upper()}",
            title,
            base_name,
            f"Quality: {quality}",
        ]
    if catalyst and catalyst_quality > 0:
        lines.append(f"Catalyst: {catalyst}")
        lines.append(f"CatalystQuality: {catalyst_quality}")
    if runes:
        lines.append("Sockets: " + " ".join("S" for _ in runes))
        for r in runes:
            lines.append(f"Rune: {r}")
    ench = [e for e in (enchants or []) if e]
    lines.append(f"Implicits: {len(ench)}")
    for e in ench:
        lines.append(f"{{enchant}}{e}")
    lines.extend(m for m in mods if m)
    return "\n".join(lines)


def _pick_weapon_runes(
    weapon_type: str,
    element: str,
    is_spell: bool,
    is_minion: bool,
    rune_tier: str,
) -> list[str]:
    if rune_tier == "none":
        return []
    slots = 2 if weapon_type in TWO_HAND_WEAPON_TYPES else 1
    if is_minion and weapon_type == "Sceptre":
        # Sceptres have specificType='sceptre' in PoE2 0_5 (weapon-only runes yield 0 stats!)
        r = "Rabbit Idol" if rune_tier == "soul_core" else "Greater Vision Rune"
        return [r] * slots
    if is_spell:
        if element == "Lightning":
            r = "Greater Storm Rune" if rune_tier in ("greater", "soul_core") else "Storm Rune"
        elif element == "Cold":
            r = "Greater Glacial Rune" if rune_tier in ("greater", "soul_core") else "Glacial Rune"
        elif element == "Fire":
            r = "Greater Desert Rune" if rune_tier in ("greater", "soul_core") else "Desert Rune"
        else:
            r = "Greater Iron Rune" if rune_tier in ("greater", "soul_core") else "Iron Rune"
        return [r] * slots
    # Attack weapons
    if rune_tier == "soul_core" and element in ("Lightning", "Cold", "Fire"):
        return (["Greater Iron Rune", "Soul Core of Citaqualotl"] if slots == 2 else ["Soul Core of Citaqualotl"])
    if rune_tier == "soul_core":
        return (["Greater Iron Rune", "Soul Core of Ticaba"] if slots == 2 else ["Greater Iron Rune"])
    r = "Greater Iron Rune" if rune_tier == "greater" else "Iron Rune"
    return [r] * slots


def _pick_armour_runes(slot: str, def_profile: str, rune_tier: str) -> list[str]:
    if rune_tier == "none":
        return []
    if slot == "Body Armour":
        if rune_tier == "soul_core":
            # Respect PoE2 0_5 limit=1 on Soul Core of Jiquani (max 1 across character!)
            if def_profile == "es_hybrid":
                return ["Soul Core of Jiquani", "Soul Core of Citaqualotl"]
            return ["Soul Core of Jiquani", "Greater Iron Rune"]
        return ["Greater Iron Rune", "Greater Body Rune"] if rune_tier == "greater" else ["Iron Rune", "Body Rune"]
    if rune_tier == "soul_core":
        if slot == "Helmet":
            return ["Soul Core of Zalatl" if def_profile == "es_hybrid" else "Soul Core of Citaqualotl"]
        if slot == "Boots":
            return ["Soul Core of Tacati"]
        return ["Soul Core of Citaqualotl"]
    return ["Greater Iron Rune" if rune_tier == "greater" else "Iron Rune"]


def _pick_anoint_notable(
    game_data: GameData,
    main_gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    offense_profile: str = "hit_crit",
) -> str:
    """Dynamically pick the strongest Distilled Emotion Amulet Anoint Notable from the live tree."""
    tags = set(main_gem.tags)
    kws: list[tuple[str, float]] = [
        ("critical damage bonus", 5.5 if offense_profile == "hit_crit" else 2.0),
        ("critical hit chance", 4.5 if offense_profile == "hit_crit" else 1.8),
        ("more damage", 6.0),
        ("damage penetrates", 5.5),
    ]
    if offense_profile == "bleed":
        kws.extend([("bleeding", 7.5), ("aggravated", 7.0), ("magnitude of bleeding", 8.0), ("ailment", 4.5)])
    elif offense_profile == "ignite":
        kws.extend([("ignite", 7.5), ("burning", 6.0), ("magnitude of ignite", 8.0), ("ailment", 4.5)])
    elif offense_profile == "poison":
        kws.extend([("poison", 7.5), ("magnitude of poison", 8.0), ("chaos damage", 5.0), ("ailment", 4.5)])
    elif offense_profile == "minion_spirit":
        kws.extend([("minions deal", 8.0), ("minion", 6.5), ("allies in your presence", 6.0), ("spirit", 5.0)])
    if "spell" in tags and "attack" not in tags:
        kws.extend([("spell damage", 5.5), ("cast speed", 4.5), ("gain ", 4.0)])
    if "attack" in tags:
        kws.extend([("attack damage", 5.2), ("attack speed", 4.8)])
    if "projectile" in tags:
        kws.extend([("projectile damage", 5.0), ("additional projectile", 7.0)])
    if "minion" in tags:
        kws.extend([("minions deal", 7.0), ("minion", 5.0)])
    for elem in ("lightning", "cold", "fire", "chaos"):
        if elem in tags:
            kws.append((f"{elem} damage", 5.5))
    if defense_profile == "es_hybrid":
        kws.append(("maximum energy shield", 3.5))
    elif defense_profile == "life_evasion":
        kws.append(("deflection", 3.5))
    wt_low = weapon_type.lower()
    if "bow" in wt_low:
        kws.append(("bow", 5.0))
    elif "quarterstaff" in wt_low:
        kws.append(("quarterstaff", 5.0))

    best_name = ""
    best_val = 0.0
    for node in game_data.nodes.values():
        if not node.get("isNotable") or node.get("ascendancyName"):
            continue
        name = str(node.get("name", "")).strip()
        if not name or not all(ch.isalpha() or ch in (" ", "'", "-") for ch in name):
            continue
        text = " ".join(node.get("stats", [])).lower()
        if not text or "cannot " in text or "less " in text:
            continue
        val = sum(w for kw, w in kws if kw in text)
        if val > best_val:
            best_val = val
            best_name = name
    return best_name


def synthesize_rare_jewel(
    main_gem: GemInfo,
    defense_profile: str,
    tier_name: str,
    offense_profile: str = "hit_crit",
) -> str:
    """Create a realistic 4-mod PoE2 Rare Jewel (Ruby/Emerald/Sapphire) for allocated passive tree sockets."""
    t = TIER_MODS.get(tier_name, TIER_MODS["starter"])
    if not t.get("use_jewels"):
        return ""
    tags = set(main_gem.tags)
    is_spell = "spell" in tags and "attack" not in tags
    is_minion = "minion" in tags or offense_profile == "minion_spirit"
    scale = 1.0 if tier_name == "endgame" else (0.85 if tier_name == "mid" else 0.7)

    if defense_profile == "es_hybrid":
        base = "Sapphire"
        mods = [
            f"{int(18 * scale)}% increased maximum Energy Shield",
            f"{int(14 * scale)}% faster start of Energy Shield Recharge",
        ]
    elif defense_profile == "life_evasion":
        base = "Emerald"
        mods = [
            f"{int(16 * scale)}% increased Evasion Rating",
            f"{int(4 * scale)}% increased Attack Speed" if not is_spell else f"{int(4 * scale)}% increased Cast Speed",
        ]
    else:
        base = "Ruby"
        mods = [
            f"{int(16 * scale)}% increased Armour",
            f"{int(4 * scale)}% increased Attack Speed" if not is_spell else f"{int(4 * scale)}% increased Cast Speed",
        ]

    if is_minion:
        mods.extend([
            f"Minions deal {int(15 * scale)}% increased Damage",
            f"Minions have {int(15 * scale)}% increased maximum Life",
        ])
    elif offense_profile == "chaos_dot":
        mods.extend([
            f"{int(15 * scale)}% increased Chaos Damage",
            f"{int(15 * scale)}% increased Spell Damage",
        ])
    elif offense_profile == "bleed":
        mods.extend([
            f"{int(15 * scale)}% increased Magnitude of Bleeding you inflict",
            f"{int(12 * scale)}% chance to inflict Bleeding on Hit",
        ])
    elif offense_profile == "ignite":
        mods.extend([
            f"{int(15 * scale)}% increased Ignite Magnitude",
            f"{int(15 * scale)}% increased Chance to Ignite",
        ])
    elif offense_profile == "poison":
        mods.extend([
            f"{int(15 * scale)}% increased Magnitude of Poison you inflict",
            f"{int(12 * scale)}% chance to Poison on Hit",
        ])
    elif is_spell:
        mods.extend([
            f"{int(18 * scale)}% increased Critical Spell Damage Bonus",
            f"{int(14 * scale)}% increased Critical Hit Chance",
        ])
    else:
        mods.extend([
            f"{int(18 * scale)}% increased Critical Damage Bonus",
            f"{int(14 * scale)}% increased Critical Hit Chance",
        ])

    return _make_raw_item("Engine Jewel", base, mods, quality=0)


def _estimate_structural_rare_cost(
    base_cost: float,
    tier_name: str,
    items: list[dict[str, str]],
    weapon_type: str,
    def_profile: str,
    character_runes: dict[str, str],
) -> float:
    """Estimate a self-comparative relative rare-gear Divine cost from structural PoE2 crafting complexity.

    Prices builds relative to the tier baseline based on slot count (unarmed vs 2H vs 1H+Quiver/Focus,
    Ritualist Ring 3), scarce mod combinations (Phys+Crit weapons, +4/+5 gem-level Caster weapons,
    high-ES/Spirit armour), and socketed Soul Cores, while staying strictly 0.0 on SSF.
    """
    if tier_name == "ssf" or base_cost <= 0.0:
        return 0.0

    by_slot = {it["slot"]: it["raw"] for it in items}
    mult = 1.0

    # 1. Weapon / Off-hand slot structure
    w1 = by_slot.get("Weapon 1", "")
    w2 = by_slot.get("Weapon 2", "")
    if weapon_type == "Unarmed" or not w1:
        # Saves crafting an entire 6-mod endgame weapon (partially offset by high EV/ES body armour)
        mult -= 0.24
    else:
        if w2:
            if "Quiver" in w2 or "Focus" in w2:
                mult += 0.14  # Two offensive high-tier rare crafts
            else:
                mult += 0.06  # Shield / Buckler defensive off-hand
        # 2. Scarce weapon mod combinations
        has_phys_pct = "% increased Physical Damage" in w1
        has_crit = "Critical Hit Chance" in w1
        has_spd = "Attack Speed" in w1 or "Cast Speed" in w1
        has_high_gem = ("+5 to Level" in w1) or ("+4 to Level" in w1)
        if has_phys_pct and has_crit and has_spd:
            mult += 0.18  # Triple-prefix phys + crit + speed attack weapons are hardest to roll
        elif has_high_gem and has_crit:
            mult += 0.12  # +4/+5 Spell/Elemental + Crit caster weapons
        elif "Minion Skills" in w1 and "Spirit" in w1:
            mult += 0.07  # +Minion + Spirit sceptres
        elif not has_crit:
            mult -= 0.04  # Non-crit / DoT weapons have much easier suffix crafting

    # 3. Defensive armour base & suffix pressure
    if def_profile == "es_hybrid":
        mult += 0.10  # Triple-ES + Spirit + Recharge bases are structurally priciest
    elif def_profile == "life_evasion":
        mult += 0.04  # Evasion + Deflection
    else:
        mult -= 0.05  # Armour + Life bases are easiest to roll

    # 4. Extra ascendancy gear / rune slots
    if "Ring 3" in by_slot:
        mult += 0.10  # Ritualist extra catalyzed ring slot
    if character_runes:
        mult += 0.06  # Martial Artist 5/5 Chakra runes

    # 5. Soul Core count premium
    soul_cores = sum(it["raw"].count("Soul Core") for it in items) + sum(
        1 for v in character_runes.values() if "Soul Core" in v
    )
    if soul_cores > 4:
        mult += min(0.08, (soul_cores - 4) * 0.015)

    mult = max(0.62, min(1.45, mult))
    est = base_cost * mult
    return round(est, 1) if est >= 10.0 else round(est, 2)


def synthesize_gear_plan(
    game_data: GameData,
    main_gem: GemInfo,
    tier_name: str = "starter",
    char_level: int = 90,
    economy: EconomySnapshot | None = None,
    max_divines: float | None = None,
    ascendancy_name: str = "",
    defense_profile_override: str | None = None,
    offense_profile_override: str | None = None,
) -> GearPlan:
    """Create a realistic, level- and budget-appropriate PoE2 gear set (with catalysts, flasks, charms, & ascendancy slots)."""
    t = TIER_MODS.get(tier_name, TIER_MODS["starter"])
    max_lvl = min(char_level, int(t["max_req_level"]))
    asc_low = ascendancy_name.strip().lower()
    is_meta_trigger = main_gem.name.lower() in ("cast on critical", "cast on elemental ailment")
    is_manifest_weapon = main_gem.name.lower() == "manifest weapon"
    is_shield_skill = _is_shield_attack_skill(main_gem)
    is_hollow_palm = (
        main_gem.name.lower() == "whirling assault"
        and asc_low == "martial artist"
        and not tier_name.startswith("campaign")
    )
    weapon_type = "Unarmed" if is_hollow_palm else _weapon_type_for_skill(main_gem, game_data)
    is_unarmed_weapon = is_hollow_palm or weapon_type == "Unarmed"
    element = _element_for_skill(main_gem)
    is_spell = is_meta_trigger or ("spell" in main_gem.tags and "attack" not in main_gem.tags)
    is_minion = "minion" in main_gem.tags and not is_manifest_weapon
    is_smith_masterwork = asc_low == "smith of kitava" and not tier_name.startswith("campaign")
    is_invoker_grace = asc_low == "invoker" and not tier_name.startswith("campaign")
    valid_profiles = ("es_hybrid", "life_evasion", "life_armour")
    if is_hollow_palm:
        def_profile = "es_hybrid"
    elif is_shield_skill:
        def_profile = "life_armour"
    elif defense_profile_override in valid_profiles:
        def_profile = defense_profile_override
    else:
        def_profile = _defense_profile_for_gem(main_gem)
    elig_off = eligible_offense_profiles(main_gem, ascendancy_name)
    if is_minion:
        off_profile = "minion_spirit"
    elif offense_profile_override in elig_off:
        off_profile = offense_profile_override
    elif elig_off and elig_off[0] == "chaos_dot":
        off_profile = "chaos_dot"
    else:
        off_profile = "hit_crit"
    ail_scale = 1.0 if tier_name == "endgame" else (0.8 if tier_name == "mid" else (0.65 if tier_name in ("starter", "ssf") else 0.45))
    arm_pref = (
        "ev_es" if (is_hollow_palm or is_invoker_grace)
        else ("es" if def_profile == "es_hybrid" else ("armour" if def_profile == "life_armour" else "evasion"))
    )
    q = 0 if tier_name.startswith("campaign") else 20
    cat_q = 20 if tier_name in ("mid", "endgame") else (10 if tier_name in ("ssf", "starter") else 0)
    jewel_cat = "Necrotic" if is_minion else ("Sibilant" if is_spell else "Reaver")
    def_cat = "Carapace" if def_profile == "es_hybrid" else "Flesh"

    items: list[dict[str, str]] = []

    # 1. Weapon 1 (EMPTY hands for Hollow Palm / Pathfinder Concoctions Unarmed!)
    rune_tier = str(t.get("rune_tier", "none"))
    is_proj_weapon = ("projectile" in main_gem.tags) or (weapon_type in ("Bow", "Crossbow"))
    if not is_unarmed_weapon:
        w_base = _pick_weapon_base(game_data, weapon_type, max_lvl)
        w_mods: list[str] = []
        if is_spell or is_minion:
            if is_minion:
                w_mods = [
                    f"+{t['gem_lvl']} to Level of all Minion Skills",
                    f"Allies in your Presence deal {t['spell_pct']}% increased Damage",
                    f"Allies in your Presence have {t['spd']}% increased Attack Speed",
                    f"+{max(55, int(t['spirit'] * 1.65))} to Spirit",
                    f"+{t['attr']} to Intelligence",
                ]
            else:
                lvl_tag = element if element in ("Lightning", "Cold", "Fire", "Chaos") else "Spell"
                w_mods = [
                    f"{t['spell_pct']}% increased Spell Damage",
                    f"+{t['gem_lvl']} to Level of all {lvl_tag} Spell Skills",
                    f"{t['spd']}% increased Cast Speed",
                    f"{t['mana_regen_pct']}% increased Mana Regeneration Rate",
                    f"+{t['attr']} to Intelligence",
                ]
                if off_profile == "chaos_dot":
                    w_mods.append(f"{t['spell_pct'] // 2}% increased Chaos Damage")
                else:
                    if element in ("Lightning", "Cold", "Fire", "Chaos"):
                        w_mods.append(f"Gain {max(10, t['spd'])}% of Damage as Extra {element} Damage")
                    if t["spell_crit"] > 0:
                        w_mods.append(f"{t['spell_crit']}% increased Critical Hit Chance for Spells")
                    if t["crit_dmg"] > 0:
                        w_mods.append(f"{t['crit_dmg']}% increased Critical Damage Bonus")
        else:
            lo, hi = t["flat_phys"]
            elo, ehi = t["flat_ele"]
            w_mods = [
                f"{t['phys_pct']}% increased Physical Damage",
                f"Adds {lo} to {hi} Physical Damage",
                f"{t['spd']}% increased Attack Speed",
                f"+{t['gem_lvl']} to Level of all Projectile Skills" if is_proj_weapon else f"+{t['gem_lvl']} to Level of all Melee Skills",
            ]
            if element in ("Lightning", "Cold", "Fire"):
                w_mods.append(f"Adds {elo} to {ehi} {element} Damage")
            if asc_low == "amazon":
                # Amazon Penetrate (+25% Weapon Accuracy as flat Phys) & Critical Strike excess accuracy!
                w_mods.append(f"+{max(160, int(t['phys_pct'] * 2.4))} to Accuracy Rating")
            if t["local_crit"] > 0:
                w_mods.append(f"+{t['local_crit']:.1f}% to Critical Hit Chance")
            if t["local_crit_dmg"] > 0:
                w_mods.append(f"+{t['local_crit_dmg']}% to Critical Damage Bonus")
            if t["life_leech_pct"] > 0:
                w_mods.append(f"Leeches {t['life_leech_pct']}% of Physical Damage as Life")

        w_runes = _pick_weapon_runes(weapon_type, element, is_spell, is_minion, rune_tier)
        w1_raw = _make_raw_item("Engine Weapon", w_base, w_mods, quality=q, runes=w_runes)
        items.append({"slot": "Weapon 1", "raw": w1_raw})
        items.append({"slot": "Weapon 1 Swap", "raw": w1_raw})

    # 2. Weapon 2 (Offhand: EMPTY for Hollow Palm/Concoctions; Quiver for Bow; Focus for Wand/Sceptre or Varashta Staff; Shield for 1H melee)
    w2_raw: str | None = None
    if is_unarmed_weapon:
        w2_raw = None
    elif weapon_type == "Bow":
        q_base = _pick_best_base(game_data, "Quiver", max_lvl)
        lo, hi = t["flat_phys"]
        q_mods = [
            f"Adds {lo // 2} to {hi // 2} Physical Damage to Attacks",
            f"{t['spd'] // 2 + 4}% increased Attack Speed",
            f"{t['phys_pct'] // 3}% increased Damage with Bow Skills",
            f"+{t['attr']} to Dexterity",
            f"+{t['life'] // 2} to maximum Life",
            f"Gain {t['life_on_kill']} Life per enemy killed",
        ]
        if t["global_crit"] > 0:
            q_mods.append(f"{t['global_crit']}% increased Critical Hit Chance for Attacks")
        if t["crit_dmg"] > 0:
            q_mods.append(f"{t['crit_dmg']}% increased Critical Damage Bonus for Attack Damage")
        w2_raw = _make_raw_item("Engine Quiver", q_base, q_mods, quality=0)
    elif weapon_type in ("Wand", "Sceptre") or (weapon_type == "Staff" and asc_low == "disciple of varashta"):
        f_base = _pick_best_base(game_data, "Focus", max_lvl, prefer_defense="es")
        f_mods = [
            f"{t['spell_pct'] // 2}% increased Spell Damage",
            f"+{max(1, t['gem_lvl'] - 2)} to Level of all Spell Skills",
            f"+{t['es']} to maximum Energy Shield",
            f"{t['es_recharge_rate']}% increased Energy Shield Recharge Rate",
            f"{t['mana_regen_pct']}% increased Mana Regeneration Rate",
            f"+{t['res']}% to Fire Resistance",
        ]
        if t["spell_crit"] > 0 and off_profile != "chaos_dot":
            f_mods.append(f"{int(t['spell_crit'] * 0.7)}% increased Critical Hit Chance for Spells")
        f_runes = (["Greater Iron Rune"] if rune_tier in ("greater", "soul_core") else (["Iron Rune"] if rune_tier == "basic" else []))
        w2_raw = _make_raw_item("Engine Focus", f_base, f_mods, quality=q, runes=f_runes)
    elif weapon_type not in TWO_HAND_WEAPON_TYPES:
        s_pref = "armour" if is_shield_skill else arm_pref
        s_base = _pick_best_base(game_data, "Shield", max_lvl, prefer_defense=s_pref)
        s_mods = [
            f"+{t['life']} to maximum Life",
            f"+{int(t['es'] * 2.2)} to Armour" if s_pref == "armour" else f"+{int(t['es'] * 1.8)} to Evasion Rating",
            f"{t['def_pct']}% increased Armour" if s_pref == "armour" else f"{t['def_pct']}% increased Evasion Rating",
            f"+{t['res']}% to Fire Resistance",
            f"+{t['res']}% to Cold Resistance",
            f"+{t['res']}% to Lightning Resistance",
            f"+{t['attr']} to Strength",
        ]
        s_runes = _pick_armour_runes("Shield", def_profile, rune_tier)
        w2_raw = _make_raw_item("Engine Shield", s_base, s_mods, quality=q, runes=s_runes)
    if w2_raw is not None:
        items.append({"slot": "Weapon 2", "raw": w2_raw})
        items.append({"slot": "Weapon 2 Swap", "raw": w2_raw})

    # 3. Body Armour (Smith of Kitava uses Rarity: NORMAL Q20 2-socket chest so Smith's Masterwork + forged notables activate!)
    # PoE2 rare items have strictly <= 3 Prefixes:
    # - Invoker (Lead me through Grace) / Hollow Palm: 3 defense prefixes (+EV, +ES, % EV/ES) -> NO +Life or +Spirit!
    # - ES Hybrid with Spirit: 3 prefixes (+ES, % ES, +Spirit) -> NO +Life (Blood Mage Crimson Power converts chest ES to Life).
    # - Life Armour / Evasion: 3 prefixes (+Life, % Def, +Spirit if caster/minion/meta else +Flat Def).
    body_base = _pick_best_base(game_data, "Body Armour", max_lvl, prefer_defense="armour" if is_smith_masterwork else arm_pref)
    body_runes = (
        ["Greater Iron Rune", "Greater Iron Rune"]
        if ((is_hollow_palm or is_invoker_grace) and rune_tier in ("greater", "soul_core"))
        else _pick_armour_runes("Body Armour", def_profile, rune_tier)
    )
    if is_smith_masterwork:
        items.append({"slot": "Body Armour", "raw": _make_raw_item("Engine Chest", body_base, [], quality=q, runes=body_runes, rarity="NORMAL")})
    else:
        body_mods = [
            f"+{t['res']}% to Fire Resistance",
            f"+{t['res']}% to Cold Resistance",
            f"+{t['res']}% to Lightning Resistance",
        ]
        if is_hollow_palm or is_invoker_grace:
            # Strictly 3 legal Prefixes: +Flat EV, +Flat ES, % EV/ES (no 4th +Life or +Spirit prefix!)
            body_mods.append(f"+{int(t['es'] * 2.4)} to Evasion Rating")
            body_mods.append(f"+{int(t['es'] * 1.3)} to maximum Energy Shield")
            body_mods.append(f"{t['def_pct']}% increased Evasion and Energy Shield")
            body_mods.append(f"Gain Deflection Rating equal to {t['deflect_pct']}% of Evasion Rating")
        elif def_profile == "es_hybrid":
            body_mods.append(f"+{int(t['es'] * 1.4)} to maximum Energy Shield")
            body_mods.append(f"{t['def_pct']}% increased Energy Shield")
            if t["spirit"] > 0:
                body_mods.append(f"+{t['spirit']} to Spirit")
            else:
                body_mods.append(f"+{int(t['life'] * 1.25)} to maximum Life")
            body_mods.append(f"{t['life_regen']} Life Regeneration per second")
        elif def_profile == "life_armour":
            body_mods.append(f"+{int(t['life'] * 1.25)} to maximum Life")
            body_mods.append(f"{t['def_pct']}% increased Armour")
            if t["spirit"] > 0 and (is_minion or is_meta_trigger or is_spell):
                body_mods.append(f"+{t['spirit']} to Spirit")
            else:
                body_mods.append(f"+{int(t['es'] * 2.4)} to Armour")
            body_mods.append(f"{int(t['life_regen'] * 1.35)} Life Regeneration per second")
        else:
            body_mods.append(f"+{int(t['life'] * 1.25)} to maximum Life")
            body_mods.append(f"{t['def_pct']}% increased Evasion Rating")
            if t["spirit"] > 0 and (is_minion or is_meta_trigger or is_spell):
                body_mods.append(f"+{t['spirit']} to Spirit")
            else:
                body_mods.append(f"+{int(t['es'] * 2.6)} to Evasion Rating")
            body_mods.append(f"Gain Deflection Rating equal to {t['deflect_pct']}% of Evasion Rating")
        items.append({"slot": "Body Armour", "raw": _make_raw_item("Engine Chest", body_base, body_mods, quality=q, runes=body_runes)})

    # 4. Helmet (with Global Crit Chance + Rune/Soul Core; strict 3-prefix EV+ES for Hollow Palm)
    helm_base = _pick_best_base(game_data, "Helmet", max_lvl, prefer_defense=arm_pref)
    helm_mods = [
        f"+{t['res']}% to Fire Resistance",
        f"+{t['res']}% to Cold Resistance",
        f"+{t['attr']} to Intelligence",
    ]
    if is_hollow_palm:
        # Strictly 3 legal Prefixes: +Flat EV, +Flat ES, % EV/ES (no 4th +Life prefix)
        helm_mods.append(f"+{int(t['es'] * 1.5)} to Evasion Rating")
        helm_mods.append(f"+{t['es']} to maximum Energy Shield")
        helm_mods.append(f"{t['def_pct']}% increased Evasion and Energy Shield")
    elif def_profile == "es_hybrid":
        helm_mods.append(f"+{t['life']} to maximum Life")
        helm_mods.append(f"+{t['es']} to maximum Energy Shield")
        helm_mods.append(f"{t['es_recharge_faster']}% faster start of Energy Shield Recharge")
    elif def_profile == "life_evasion":
        helm_mods.append(f"+{t['life']} to maximum Life")
        helm_mods.append(f"+{int(t['es'] * 1.4)} to Evasion Rating")
        helm_mods.append(f"{t['def_pct']}% increased Evasion Rating")
        helm_mods.append(f"Gain Deflection Rating equal to {max(10, t['deflect_pct'] - 4)}% of Evasion Rating")
    else:
        helm_mods.append(f"+{t['life']} to maximum Life")
        helm_mods.append(f"+{int(t['es'] * 1.4)} to Armour")
        helm_mods.append(f"{t['def_pct']}% increased Armour")
        helm_mods.append(f"{t['life_regen']} Life Regeneration per second")
    if is_minion:
        if tier_name in ("mid", "endgame"):
            helm_mods.append("+2 to Level of all Minion Skills")
        elif tier_name in ("ssf", "starter"):
            helm_mods.append("+1 to Level of all Minion Skills")
    elif t["global_crit"] > 0 and off_profile == "hit_crit":
        helm_mods.append(f"{t['global_crit']}% increased Critical Hit Chance")
    if t["chaos_res"] > 0:
        helm_mods.append(f"+{t['chaos_res']}% to Chaos Resistance")
    helm_runes = ["Greater Iron Rune"] if (is_hollow_palm and rune_tier in ("greater", "soul_core")) else _pick_armour_runes("Helmet", def_profile, rune_tier)
    items.append({"slot": "Helmet", "raw": _make_raw_item("Engine Helm", helm_base, helm_mods, quality=q, runes=helm_runes)})

    # 5. Gloves (with Critical Damage Bonus + Leech/On-Kill; strict 3-prefix EV/ES + Flat Phys for Hollow Palm)
    gloves_base = _pick_best_base(game_data, "Gloves", max_lvl, prefer_defense=arm_pref)
    gloves_mods = [
        f"+{t['res']}% to Lightning Resistance",
        f"+{t['res']}% to Cold Resistance",
        f"+{t['attr']} to Dexterity",
    ]
    if is_hollow_palm:
        # 2 defense prefixes here (+Flat EV, % EV/ES) + 1 Flat Phys attack prefix below = strictly 3 legal Prefixes
        gloves_mods.append(f"+{int(t['es'] * 1.2)} to Evasion Rating")
        gloves_mods.append(f"{t['def_pct']}% increased Evasion and Energy Shield")
    else:
        gloves_mods.append(f"+{t['life']} to maximum Life")
    if off_profile == "bleed":
        gloves_mods.append(f"{int(28 * ail_scale)}% increased Magnitude of Bleeding you inflict")
        gloves_mods.append(f"{int(20 * ail_scale)}% chance to inflict Bleeding on Hit")
    elif off_profile == "ignite":
        gloves_mods.append(f"{int(28 * ail_scale)}% increased Magnitude of Ignite you inflict")
    elif off_profile == "poison":
        gloves_mods.append(f"{int(28 * ail_scale)}% increased Magnitude of Poison you inflict")
        gloves_mods.append(f"{int(20 * ail_scale)}% chance to Poison on Hit")
    elif t["crit_dmg"] > 0:
        gloves_mods.append(f"{int(t['crit_dmg'] * 0.85)}% increased Critical Damage Bonus")
    if not is_spell:
        lo, hi = t["flat_phys"]
        gloves_mods.append(f"Adds {lo // 3} to {hi // 3} Physical Damage to Attacks")
        gloves_mods.append(f"{max(6, t['spd'] // 2)}% increased Attack Speed")
        if asc_low == "amazon":
            gloves_mods.append(f"+{max(120, int(t['phys_pct'] * 1.6))} to Accuracy Rating")
        if t["life_leech_pct"] > 0:
            gloves_mods.append(f"Leech {t['life_leech_pct']}% of Physical Attack Damage as Life")
        if t["mana_leech_pct"] > 0:
            gloves_mods.append(f"Leech {t['mana_leech_pct']}% of Physical Attack Damage as Mana")
    else:
        gloves_mods.append(f"Gain {t['life_on_kill']} Life per enemy killed")
        gloves_mods.append(f"Gain {t['mana_on_kill']} Mana per enemy killed")
    gloves_runes = ["Greater Iron Rune"] if (is_hollow_palm and rune_tier in ("greater", "soul_core")) else _pick_armour_runes("Gloves", def_profile, rune_tier)
    items.append({"slot": "Gloves", "raw": _make_raw_item("Engine Gloves", gloves_base, gloves_mods, quality=q, runes=gloves_runes)})

    # 6. Boots (with Move Speed + Recharge/Deflection; strict 3-prefix MS + EV/ES for Hollow Palm)
    boots_base = _pick_best_base(game_data, "Boots", max_lvl, prefer_defense=arm_pref)
    boots_mods = [
        f"{t['ms']}% increased Movement Speed",
        f"+{t['res']}% to Fire Resistance",
        f"+{t['res']}% to Lightning Resistance",
    ]
    if is_hollow_palm:
        # Strictly 3 legal Prefixes: Move Speed, +Flat EV, % EV/ES (no 4th +Life or 5th +Flat ES)
        boots_mods.append(f"+{int(t['es'] * 1.2)} to Evasion Rating")
        boots_mods.append(f"{t['def_pct']}% increased Evasion and Energy Shield")
    elif def_profile == "es_hybrid":
        boots_mods.append(f"+{t['life']} to maximum Life")
        boots_mods.append(f"{t['es_recharge_faster']}% faster start of Energy Shield Recharge")
    elif def_profile == "life_evasion":
        boots_mods.append(f"+{t['life']} to maximum Life")
        boots_mods.append(f"Gain Deflection Rating equal to {max(10, t['deflect_pct'] - 4)}% of Evasion Rating")
    else:
        boots_mods.append(f"+{t['life']} to maximum Life")
        boots_mods.append(f"{t['life_regen']} Life Regeneration per second")
    if t["chaos_res"] > 0:
        boots_mods.append(f"+{t['chaos_res']}% to Chaos Resistance")
    boots_runes = ["Greater Iron Rune"] if (is_hollow_palm and rune_tier in ("greater", "soul_core")) else _pick_armour_runes("Boots", def_profile, rune_tier)
    items.append({"slot": "Boots", "raw": _make_raw_item("Engine Boots", boots_base, boots_mods, quality=q, runes=boots_runes)})

    # 7. Amulet (Attributes + Spirit + Life + Mana Regen + Crit + Skill level + Distilled Emotion Anoint!)
    amu_base = _pick_best_base(game_data, "Amulet", max_lvl)
    amu_mods = [
        f"+{t['life']} to maximum Life",
        f"+{t['attr']} to all Attributes",
        f"+{t['res']}% to Fire Resistance",
        f"{t['mana_regen_pct']}% increased Mana Regeneration Rate",
    ]
    if t["global_crit"] > 0:
        amu_mods.append(f"{t['global_crit']}% increased Critical Hit Chance")
    if t["crit_dmg"] > 0:
        amu_mods.append(f"{t['crit_dmg']}% increased Critical Damage Bonus")
    if t["spirit"] > 0:
        sp_amt = (t["spirit"] // 2 + 25) if is_minion else (t["spirit"] // 2 + 15)
        amu_mods.append(f"+{sp_amt} to Spirit")
    if is_minion:
        if tier_name in ("mid", "endgame"):
            amu_mods.append("+3 to Level of all Minion Skills")
        elif tier_name in ("ssf", "starter"):
            amu_mods.append("+1 to Level of all Minion Skills")
    elif tier_name in ("mid", "endgame"):
        amu_mods.append("+2 to Level of all Spell Skills" if is_spell else "+2 to Level of all Projectile Skills" if is_proj_weapon else "+2 to Level of all Melee Skills")
    elif tier_name in ("ssf", "starter"):
        amu_mods.append("+1 to Level of all Spell Skills" if is_spell else "+1 to Level of all Projectile Skills" if is_proj_weapon else "+1 to Level of all Melee Skills")

    anoint_notable = _pick_anoint_notable(game_data, main_gem, weapon_type, def_profile, off_profile) if t.get("use_anoint") else ""
    amu_enchants = [f"Allocates {anoint_notable}"] if anoint_notable else []
    items.append({
        "slot": "Amulet",
        "raw": _make_raw_item(
            "Engine Amulet", amu_base, amu_mods, quality=0, enchants=amu_enchants,
            catalyst="Adaptive" if cat_q > 0 else None, catalyst_quality=cat_q,
        ),
    })

    # 8. Belt
    belt_base = _pick_best_base(game_data, "Belt", max_lvl)
    belt_mods = [
        f"+{t['life']} to maximum Life",
        f"+{t['attr']} to Strength",
        f"+{t['res']}% to Fire Resistance",
        f"+{t['res']}% to Cold Resistance",
        f"{t['life_regen']} Life Regeneration per second",
    ]
    if t["chaos_res"] > 0:
        belt_mods.append(f"+{t['chaos_res']}% to Chaos Resistance")
    items.append({"slot": "Belt", "raw": _make_raw_item("Engine Belt", belt_base, belt_mods, quality=0)})

    # 9. Rings 1 & 2 (+ Ring 3 for Ritualist's AdditionalRingSlot!) with PoE2 20% Jewellery Catalysts
    ring_base = _pick_best_base(game_data, "Ring", max_lvl)
    lo, hi = t["flat_phys"]
    elo, ehi = t["flat_ele"]
    r1_mods = [
        f"+{t['life']} to maximum Life",
        f"+{t['res']}% to Fire Resistance",
        f"+{t['res']}% to Lightning Resistance",
        f"+{t['attr']} to Dexterity",
        f"{t['mana_regen_pct']}% increased Mana Regeneration Rate" if is_spell else f"Gain {t['life_on_kill']} Life per enemy killed",
    ]
    r2_mods = [
        f"+{t['life']} to maximum Life",
        f"+{t['res']}% to Cold Resistance",
        f"+{t['res']}% to Lightning Resistance",
        f"+{t['attr']} to Intelligence",
        f"{t['mana_regen_pct']}% increased Mana Regeneration Rate" if is_spell else (
            f"Leech {t['mana_leech_pct']}% of Physical Attack Damage as Mana"
            if t["mana_leech_pct"] > 0
            else f"Gain {t['mana_on_kill']} Mana per enemy killed"
        ),
    ]
    if off_profile == "bleed":
        r1_mods.append(f"{int(30 * ail_scale)}% increased Magnitude of Bleeding you inflict")
        r2_mods.append(f"{int(25 * ail_scale)}% chance to inflict Bleeding on Hit")
    elif off_profile == "ignite":
        r1_mods.append(f"{int(30 * ail_scale)}% increased Magnitude of Ignite you inflict")
        r2_mods.append(f"{int(25 * ail_scale)}% increased Chance to Ignite")
    elif off_profile == "poison":
        r1_mods.append(f"{int(30 * ail_scale)}% increased Magnitude of Poison you inflict")
        r2_mods.append(f"{int(25 * ail_scale)}% chance to Poison on Hit")
    elif is_spell:
        r1_mods.append(f"{max(6, t['spd'] // 2)}% increased Cast Speed")
        r2_mods.append(f"{max(12, t['spell_pct'] // 5)}% increased {element} Damage" if element in ("Lightning", "Cold", "Fire", "Chaos") else f"{max(6, t['spd'] // 2)}% increased Cast Speed")
    else:
        r1_mods.append(f"Adds {lo // 3} to {hi // 3} Physical Damage to Attacks")
        if element in ("Lightning", "Cold", "Fire"):
            r2_mods.append(f"Adds {elo // 3} to {ehi // 3} {element} Damage to Attacks")
    if t["chaos_res"] > 0:
        r2_mods.append(f"+{t['chaos_res']}% to Chaos Resistance")
    items.append({"slot": "Ring 1", "raw": _make_raw_item("Engine Ring I", ring_base, r1_mods, quality=0, catalyst=jewel_cat, catalyst_quality=cat_q)})
    items.append({"slot": "Ring 2", "raw": _make_raw_item("Engine Ring II", ring_base, r2_mods, quality=0, catalyst=def_cat, catalyst_quality=cat_q)})

    # Ritualist ascendancy unlocks Ring 3 (3rd Ring Slot!)
    if asc_low == "ritualist":
        r3_mods = [
            f"+{t['life']} to maximum Life",
            f"+{t['res']}% to Fire Resistance",
            f"+{t['res']}% to Cold Resistance",
            f"+{t['attr']} to all Attributes",
            f"{max(6, t['spd'] // 2)}% increased Cast Speed" if is_spell else f"Adds {lo // 3} to {hi // 3} Physical Damage to Attacks",
        ]
        items.append({"slot": "Ring 3", "raw": _make_raw_item("Engine Ring III", ring_base, r3_mods, quality=0, catalyst=jewel_cat, catalyst_quality=cat_q)})

    # 10. Flasks & Charms (realistic PoE2 Life/Mana flasks + Freeze/Stun immunity Charms)
    if not tier_name.startswith("campaign"):
        items.append({
            "slot": "Flask 1",
            "raw": "Rarity: MAGIC\nSapping Ultimate Life Flask\nUltimate Life Flask\nQuality: 20\nImplicits: 0\n50% increased Amount Recovered",
        })
        items.append({
            "slot": "Flask 2",
            "raw": "Rarity: MAGIC\nSaturated Ultimate Mana Flask\nUltimate Mana Flask\nQuality: 20\nImplicits: 0\n50% increased Amount Recovered",
        })
        items.append({
            "slot": "Charm 1",
            "raw": "Rarity: MAGIC\nThawing Charm\nThawing Charm\nImplicits: 0\n20% increased Duration",
        })
        items.append({
            "slot": "Charm 2",
            "raw": "Rarity: MAGIC\nStone Charm\nStone Charm\nImplicits: 0\n20% increased Duration",
        })

    # Martial Artist ascendancy unlocks 5 Character Chakra Rune slots (respecting limit=1 on Jiquani!)
    character_runes: dict[str, str] = {}
    if asc_low == "martial artist" and rune_tier != "none":
        character_runes = {
            "Helmet Rune #1": "Soul Core of Citaqualotl" if rune_tier == "soul_core" else "Greater Iron Rune",
            "Body Armour Rune #1": "Greater Body Rune",
            "Body Armour Rune #2": "Greater Iron Rune",
            "Gloves Rune #1": "Soul Core of Citaqualotl" if rune_tier == "soul_core" else "Greater Iron Rune",
            "Boots Rune #1": "Soul Core of Tacati" if rune_tier == "soul_core" else "Greater Iron Rune",
        }

    jewel_raw = synthesize_rare_jewel(main_gem, def_profile, tier_name, off_profile)

    est_div = _estimate_structural_rare_cost(
        base_cost=float(t["cost_div"]),
        tier_name=tier_name,
        items=items,
        weapon_type=weapon_type,
        def_profile=def_profile,
        character_runes=character_runes,
    )
    if max_divines is not None:
        est_div = min(est_div, max_divines)

    return GearPlan(
        items=items,
        estimated_divines=est_div,
        weapon_type=weapon_type,
        defense_profile=def_profile,
        offense_profile=off_profile,
        jewel_raw=jewel_raw,
        anoint_notable=anoint_notable,
        character_runes=character_runes,
    )
