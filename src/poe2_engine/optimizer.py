"""Stage A (Archetype Screener) + Stage B (Joint Endgame Optimizer) + Top-N Finder."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG, OUTPUT_DIR, BudgetTier
from poe2_engine.data_extractor import (
    RENAMED_GEMS_1_0,
    AscendancyInfo,
    ClassInfo,
    GameData,
    GemInfo,
    support_family_keys,
)
from poe2_engine.economy import EconomySnapshot, is_lineage_allowed_for_tier, price_of_lineage_support
from poe2_engine.gear import GearPlan, ensure_legal_offhand, generated_loadout_items, synthesize_gear_plan
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.scoring import BuildScore, normalize_playstyle, score_evaluation, select_diverse_top_n
from poe2_engine.synergy import (
    ComboPair,
    ascendancy_granted_skills_for,
    extract_ascendancy_granted_skills,
    get_synergy_graph,
    is_one_button_skill,
)
from poe2_engine.tree_optimizer import optimize_passive_tree, optimize_weapon_set_split
from poe2_engine.uniques import optimize_unique_synergies
from poe2_engine import discharge, toads


# Curated high-signal skill pool across all PoE2 weapons & playstyles for fast multi-class screening
# (Users can also pass --all-skills or filter by specific --class / --ascendancy / --skill)
DEFAULT_SKILL_SEEDS: dict[str, list[str]] = {
    "Ranger": ["Lightning Arrow", "Ice Shot", "Gas Arrow", "Spiral Volley", "Poisonburst Arrow"],
    "Huntress": ["Twister", "Lightning Spear", "Glacial Lance", "Rake"],
    "Mercenary": ["Shockburst Shards", "Stormblast Bolts", "Explosive Shot", "Gas Grenade", "Galvanic Rounds", "Fragmentation Rounds"],
    "Duelist": [
        "Shield Wall", "Lightning Spear", "Rake", "Glacial Lance", "Stormblast Bolts",
        "Shockburst Shards", "Sunder", "Rolling Slam", "Earthquake", "Tamed Companion",
        "Cyclone", "Worldcutter", "Charged Slash", "Perforate",
    ],
    "Warrior": ["Earthquake", "Rolling Slam", "Sunder", "Stampede", "Shield Wall"],
    "Monk": ["Whirling Assault", "Tempest Flurry", "Ice Strike", "Storm Wave", "Falling Thunder", "Flicker Strike"],
    "Shadow": [
        "Poison Trap", "Fire Trap", "Cluster Trap", "Freezing Trap",
        "Electrocution Trap", "Null Trap", "Concussive Trap",
        "Essence Drain", "Soul Extraction", "Ice Strike", "Tempest Flurry", "Flicker Strike",
        "Skeletal Brute", "Cast on Critical", "Hexblast",
        "Viper Strike", "Cobra Lash", "Ethereal Knives", "Blade Vortex",
    ],
    "Sorceress": ["Spark", "Arc", "Fireball", "Comet", "Cast on Critical", "Cast on Elemental Ailment"],
    "Witch": ["Hexblast", "Detonate Dead", "Spark", "Skeletal Arsonist", "Skeletal Frost Mage", "Cast on Critical"],
    "Druid": ["Tornado", "Volcano", "Entangle", "Maul", "Shred"],
}

# Cross-class and equipment-specific starters that a short class-only screen misses.
ASCENDANCY_SKILL_SEEDS = {
    "Master at Arms": ("Eviscerate", "Bloodied Blade", "Cyclone", "Perforate"),
    "Infiltrator": ("Gas Arrow", "Shrapnel Trap"),
    "Gemling Legionnaire": ("Incendiary Shot",),
    "Infernalist": ("Ravenous Swarm", *toads.SEEDS),
    "Acolyte of Chayula": ("Ice Shot", "Blade Vortex", "Ethereal Knives", "Blade of Night", *toads.SEEDS),
    "Assassin": ("Blade of Night", "Viper Strike"),
    "Lich": ("Essence Drain", *toads.SEEDS),
    "Blood Mage": toads.SEEDS,
    "Tactician": ("Glacial Lance",),
    "Chronomancer": ("Ice Nova",),
}

META_TRIGGER_SKILLS = {"cast on critical", "cast on elemental ailment"}
EXCLUDED_MAIN_SKILL_TAGS = {"curse", "mark", "buff", "aura", "banner", "warcry", "guard", "herald", "conditional"}
_NON_MAIN_SKILL_NAMES = {
    "skeletal cleric", "tame beast", "disengage", "escape shot", "frost wall",
    "flame wall", "contagion", "elemental surge", "ancestral spirits",
    "gladiator's prowess", "shroud", "weaver's trap", "duplicity", "refutation", "dead ringer",
    "keeper of the flame", "demon magus", "summon squire",
    "covenant of beidat", "covenant of ghorr", "covenant of k'tash",
    "hammer of the gods", "lightning warp",
}
_ALLOWED_CONDITIONAL_OR_META_CARRIERS = {
    "skeletal brute", "ancestral warrior totem", "spell totem", "pounce", "mortar cannon",
    "fortifying cry", "seismic cry", "eviscerate", "ravenous swarm",
}
_NON_MAIN_DESC_PHRASES = (
    "mark a corpse with a profane rune",
    "devour a corpse or cullable enemy",
    "culling enemies if their life is low enough",
)


def _is_meta_trigger(gem: GemInfo) -> bool:
    if gem.tier <= 0:
        return False
    low = gem.name.lower()
    if low in META_TRIGGER_SKILLS:
        return True
    tags = set(gem.tags)
    # Block PoE2 1.0 TrapTool skills unless PoB2 has wired Trap/TrapTool weaponTypes on them
    if "trap" in {t.lower() for t in tags} and not ({"TrapTool", "Trap"} & set(gem.weapon_types or ())):
        return False
    return "meta" in tags and "trigger" in tags and low.startswith("cast on ") and "dodge" not in low


def _is_meta_totem(gem: GemInfo) -> bool:
    tags = set(gem.tags)
    # Block PoE2 1.0 TrapTool skills unless PoB2 has wired Trap/TrapTool weaponTypes on them
    if "trap" in {t.lower() for t in tags} and not ({"TrapTool", "Trap"} & set(gem.weapon_types or ())):
        return False
    return ("meta" in tags and "totem" in tags) or gem.name.lower() in ("mortar cannon", "ancestral warrior totem", "spell totem")


def is_viable_main_skill(gem: GemInfo, granted: bool = False, allow_runic_ward: bool = False) -> bool:
    """Patch-agnostic filter for all real player-buildable main skills in PoE2 (0.5, 1.0, and beyond).

    `granted=True` is for ascendancy-granted skills, which have no gem tier or gem type.
    """
    from poe2_engine.data_extractor import requires_runic_ward_pool

    if gem.is_support:
        return False
    if not allow_runic_ward and requires_runic_ward_pool(gem):
        return False
    low = gem.name.lower()
    if low in _NON_MAIN_SKILL_NAMES:
        return False
    if _is_meta_trigger(gem):
        return True
    if low in _ALLOWED_CONDITIONAL_OR_META_CARRIERS:
        return gem.tier > 0
    tags = set(gem.tags)
    # Block PoE2 1.0 TrapTool skills unless PoB2 has wired Trap/TrapTool weaponTypes on them
    if "trap" in {t.lower() for t in tags} and not ({"TrapTool", "Trap"} & set(gem.weapon_types or ())):
        return False
    if low == "shrapnel trap":
        return gem.from_item and bool({"TrapTool", "Trap"}.intersection(gem.weapon_types))
    # Exempt permanent Minions from 'warcry' tag exclusion (e.g. Skeletal Brute!)
    eff_excl = EXCLUDED_MAIN_SKILL_TAGS - ({"warcry"} if "minion" in tags else set()) - (
        {"curse"} if toads.carries(gem) else set())
    if tags & eff_excl:
        return False
    desc_low = (gem.description or "").lower()
    if any(phrase in desc_low for phrase in _NON_MAIN_DESC_PHRASES):
        return False
    if granted:
        # Exclude trigger-only ascendancy skills (e.g. Vivid Stampede, Elemental Storm,
        # Ancestral Spirits, Elemental Surge) that cannot be cast directly as standalone skills.
        return "trigger" not in tags
    if gem.tier == 0:
        return ("shapeshift" in tags and "attack" in tags) or low in ("tamed companion", "summon spectre")
    return gem.gem_type in ("Attack", "Spell", "Minion", "Totem")


def candidate_captured_minions(
    game_data: GameData,
    main_gem: GemInfo,
    ascendancy_name: str = "",
    max_candidates: int = 6,
    dedup_by_name: bool = True,
) -> list[Any]:
    """Return PoB2-curated Beast Companions or Spectres legally usable by `(main_gem, ascendancy_name)`.

    Strictly gates Unique Boss Beasts (e.g. Zekoa, the Headcrusher; Mighty Silverfist; The Crowbell)
    to Spirit Walker (`The Natural Order`), while allowing all normal Rare Beasts on any class.
    Excludes any entry with `attack_time <= 0.05` (upstream PoB2 `1/0` animation-speed data bug).
    When `max_candidates <= 0`, returns the entire legal pool without truncating or dropping same-name variants.
    """
    from poe2_engine.data_extractor import is_unviable_sustained_captured_minion

    mlow = main_gem.name.lower()
    want_all = max_candidates <= 0
    use_dedup = dedup_by_name and not want_all
    if mlow == "tamed companion":
        allow_unique = ascendancy_name.strip().lower() == "spirit walker"
        pool = [
            b for b in (game_data.beasts or ())
            if not is_unviable_sustained_captured_minion(b) and (allow_unique or not b.is_unique_boss)
        ]
        pool.sort(
            key=lambda b: (
                1 if (allow_unique and b.is_unique_boss) else 0,
                1 if (b.recommended and b.life >= 1.5) else 0,
                b.damage
                * (1.0 + b.crit_chance / 100.0)
                * (1.0 + 0.08 * min(6, max(0, b.skill_count - 1)))
                / max(0.4, b.attack_time),
                b.life,
                b.skill_count,
                b.crit_chance,
                b.name,
                b.id,
            ),
            reverse=True,
        )
        if not use_dedup:
            return pool if want_all else pool[:max_candidates]
        out = []
        seen_names: set[str] = set()
        for b in pool:
            if b.name in seen_names:
                continue
            seen_names.add(b.name)
            out.append(b)
            if len(out) >= max_candidates:
                break
        return out
    if mlow == "summon spectre":
        pool = [
            s for s in (game_data.spectres or ())
            if not is_unviable_sustained_captured_minion(s) and not s.is_unique_boss and s.spectre_reservation > 0
        ]
        pool.sort(
            key=lambda s: (
                1 if (s.recommended and s.life >= 0.85) else 0,
                (s.damage * (1.0 + s.crit_chance / 100.0) / max(0.35, s.attack_time)) / max(20.0, s.spectre_reservation),
                s.life,
                s.damage,
                s.name,
                s.id,
            ),
            reverse=True,
        )
        if not use_dedup:
            return pool if want_all else pool[:max_candidates]
        out = []
        seen_names = set()
        for s in pool:
            if s.name in seen_names:
                continue
            seen_names.add(s.name)
            out.append(s)
            if len(out) >= max_candidates:
                break
        return out
    return []


def default_captured_minion(
    game_data: GameData | None,
    main_gem: GemInfo,
    ascendancy_name: str = "",
) -> Any | None:
    if game_data is None:
        return None
    cands = candidate_captured_minions(game_data, main_gem, ascendancy_name=ascendancy_name, max_candidates=1)
    return cands[0] if cands else None


def select_best_captured_minion(
    worker: PoBWorker,
    base_spec: dict[str, Any],
    game_data: GameData,
    main_gem: GemInfo,
    ascendancy_name: str = "",
    max_candidates: int = 24,
) -> Any | None:
    """Live-screen bindable Beasts or Spectres in LuaJIT at exact Spirit-legal counts and return the DPS winner."""
    cands = candidate_captured_minions(
        game_data, main_gem, ascendancy_name=ascendancy_name, max_candidates=max_candidates, dedup_by_name=False
    )
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    mlow = main_gem.name.lower()
    is_beast = mlow == "tamed companion"
    ev0 = worker.evaluate_spec(base_spec)
    if not ev0.ok:
        return cands[0]
    res = worker.rank_captured_minions([c.id for c in cands], is_beast=is_beast, strip_supports=True)
    ranked = res.get("ranked") if isinstance(res, dict) else None
    if ranked:
        win_id = str(ranked[0].get("id") or "")
        cm_win = game_data.resolve_captured_minion(
            skill_minion_id=win_id, kind=("beast" if is_beast else "spectre")
        )
        if cm_win is not None:
            return cm_win
    return cands[0]


# Conservative realistic multi-hit overlap counts for proven PoE2 multi-hit / shotgunning skills
# (Minion skills compute exact dynamic count from available Spirit instead!
#  Wave 3: removed inflated single-cast multipliers for spark, whirling assault, and explosive grenade
#  so the optimizer scales real per-cast DPS, cast speed, and grenade CDR.)
MULTI_HIT_SKILL_COUNTS: dict[str, int] = {
    "twister": 5,           # conservative 5 overlapping twisters with Whirling Slash combo
    "stormblast bolts": 3,  # multi-bolt ground detonation overlap
    "galvanic shards": 2,   # conservative 2 chaining beam hits per burst (statSet=2 Beam)
    "shockburst shards": 2, # 1.0 renamed Galvanic Shards
    "permafrost bolts": 5,  # conservative 5 of 10 merging shotgun fragments per burst on bosses
    "tornado": 2,
}

# PoE2 0.5 Support gems socketed onto Spirit buffs (with exact PoB2 0.5 Spirit reservation costs)
SPIRIT_SUPPORT_MAP: dict[str, list[tuple[str, int]]] = {
    "convalescence": [("Prolonged Duration II", 0), ("Vitality II", 40), ("Clarity II", 20)],
    "mana remnants": [("Clarity II", 20), ("Mysticism II", 30)],
    "ghost dance": [("Cannibalism II", 30), ("Precision II", 20)],
    "wind dancer": [("Blind II", 0), ("Magnified Area II", 0), ("Precision II", 20), ("Vitality II", 40)],
    "time of need": [("Vitality II", 40), ("Clarity II", 20), ("Herbalism II", 30)],
    "arctic armour": [("Vitality II", 40), ("Clarity II", 20)],
    "herald of thunder": [("Magnified Area II", 0), ("Elemental Armament II", 0)],
    "herald of ice": [("Magnified Area II", 0), ("Culling Strike II", 0)],
    "herald of ash": [("Magnified Area II", 0)],
    "herald of blood": [("Magnified Area II", 0), ("Brutality II", 0)],
    "herald of plague": [],
    "plague bearer": [("Magnified Area II", 0)],
    "savage fury": [("Prolonged Duration II", 0)],
    "raging spirits": [("Feeding Frenzy II", 0), ("Elemental Army", 0)],
    "lingering illusion": [("Prolonged Duration II", 0)],
    "elemental conflux": [],
    "siphon elements": [("Clarity II", 20)],
    "shard scavenger": [("Prolonged Duration II", 0)],
    "overwhelming presence": [],
    "magma barrier": [("Vitality II", 40)],
    "iron ward": [("Magnified Area II", 0)],
    "war banner": [("Prolonged Duration II", 0)],
    "defiance banner": [("Prolonged Duration II", 0)],
    "eternal rage": [],
    "trinity": [],
    "blink": [("Cooldown Recovery II", 0)],
    "withering presence": [("Prolonged Duration II", 0), ("Clarity II", 20)],
    "grim feast": [("Clarity II", 20), ("Vitality II", 40)],
    "combat frenzy": [("Charge Profusion II", 0), ("Precision II", 20)],
    "charge regulation": [("Clarity II", 20)],
    "archmage": [("Clarity II", 20)],
    "berserk": [("Vitality II", 40)],
    "attrition": [("Precision II", 20)],
}

# Preferred Offensive Spirit buffs by archetype (strictly filtered by _spirit_buff_compatible!)
SPIRIT_OFFENSIVE_PRIORITIES: list[tuple[str, list[str]]] = [
    ("Archmage", ["spell", "lightning"]),
    ("Withering Presence", ["chaos"]),
    ("Herald of Thunder", ["lightning", "attack"]),
    ("Herald of Ice", ["cold", "attack"]),
    ("Herald of Ash", ["fire", "attack"]),
    ("Herald of Blood", ["physical", "attack"]),
    ("Herald of Plague", ["chaos", "attack"]),
    ("Eternal Rage", ["melee", "attack"]),
    ("Berserk", ["melee", "attack"]),
    ("Charge Regulation", ["attack"]),
    ("Plague Bearer", ["chaos", "poison", "attack"]),
    ("Savage Fury", ["shapeshift", "bear", "wolf", "wyvern"]),
    ("Raging Spirits", ["fire", "spell"]),
    ("Shard Scavenger", ["crossbow"]),
    ("Elemental Conflux", ["lightning", "cold", "fire"]),
    ("Siphon Elements", ["spell", "lightning", "cold", "fire"]),
    ("War Banner", ["melee", "attack"]),
    ("Overwhelming Presence", ["attack", "spell"]),
    ("Attrition", ["attack", "spell"]),
    ("Trinity", ["lightning", "cold", "fire"]),
]

# Preferred Defensive & Sustain Spirit buffs by defense profile / skill archetype
SPIRIT_DEFENSIVE_PRIORITIES: dict[str, list[str]] = {
    "es_hybrid": ["Convalescence", "Time of Need", "Mana Remnants", "Arctic Armour"],
    "evasion_es": ["Wind Dancer", "Ghost Dance", "Convalescence"],
    "ci_es": ["Convalescence", "Grim Feast", "Mana Remnants", "Arctic Armour"],
    "ci_evasion_es": ["Wind Dancer", "Ghost Dance", "Convalescence", "Grim Feast"],
    "life_evasion": ["Wind Dancer", "Alchemist's Boon", "Time of Need"],
    "life_armour": ["Magma Barrier", "Time of Need", "Iron Ward", "Scavenged Plating", "Alchemist's Boon"],
}

# Backwards-compatible alias
SPIRIT_BUFF_PRIORITIES = SPIRIT_OFFENSIVE_PRIORITIES


def _support_fams(game_data: GameData | None, sup_or_name: GemInfo | str) -> frozenset[str]:
    """Return PoB2 gemFamily exclusion keys for a support gem or support name."""
    if isinstance(sup_or_name, GemInfo):
        return support_family_keys(sup_or_name)
    gem = None
    if game_data is not None:
        gem = game_data.support_gems_by_name.get(sup_or_name) or game_data.gems_by_name.get(sup_or_name)
    return support_family_keys(gem, fallback_name=sup_or_name)


def _is_lineage_support(game_data: GameData | None, sup_or_name: GemInfo | str) -> bool:
    """Return True if the support is a PoE2 Lineage support (MaxLineageCount = 1 per character)."""
    if isinstance(sup_or_name, GemInfo):
        return bool(sup_or_name.is_lineage)
    if game_data is None:
        return False
    gem = game_data.support_gems_by_name.get(sup_or_name) or game_data.gems_by_name.get(sup_or_name)
    return bool(gem is not None and gem.is_lineage)


_ELE_RES_LOWERING_CURSES: frozenset[str] = frozenset({
    "elemental weakness",
    "flammability",
    "conductivity",
    "hypothermia",
})
_ELE_EXPOSURE_SUPPORTS: frozenset[str] = frozenset({
    "fire exposure",
    "cold exposure",
    "lightning exposure",
})
_NO_ELE_AILMENT_SUPPORTS: frozenset[str] = frozenset({
    "elemental focus",
    "elemental confluence",
    "elemental armament iii",
})
_NO_IGNITE_SUPPORTS: frozenset[str] = frozenset({
    "immolate",
})


def _support_blocks_ignite(sup_or_name: GemInfo | str, game_data: GameData | None = None) -> bool:
    """Return True if a support prevents the supported skill from inflicting Ignite."""
    if isinstance(sup_or_name, GemInfo):
        nm = sup_or_name.name.strip().lower()
        desc = (sup_or_name.description or "").lower()
    else:
        nm = str(sup_or_name).strip().lower()
        gem_obj = (
            (game_data.support_gems_by_name.get(sup_or_name) or game_data.gems_by_name.get(sup_or_name))
            if game_data is not None
            else None
        )
        desc = (gem_obj.description or "").lower() if gem_obj is not None else ""
    if nm in _NO_IGNITE_SUPPORTS:
        return True
    return any(p in desc for p in ("unable to ignite", "cannot ignite", "cannot inflict ignite"))
_SECONDARY_SHOCK_ENABLERS: frozenset[str] = frozenset({
    "orb of storms",
    "thunderstorm",
    "lightning rod",
    "skeletal storm mage",
    "shock trap",
    "conductive runes",
})
_SECONDARY_CHILL_ENABLERS: frozenset[str] = frozenset({
    "frost bomb",
    "eye of winter",
    "ice shot",
    "permafrost bolts",
    "glacial bolt",
    "ice nova",
    "frostbolt",
    "freezing shards",
    "freezing trap",
    "glacial cascade",
    "escape shot",
    "ice-tipped arrows",
})
# Vulnerability to freeze (Freezing Mark) cannot supply buildup by itself.
_SECONDARY_FREEZE_ENABLERS = frozenset({
    "permafrost bolts", "glacial bolt", "frost bomb", "freezing trap",
    "ice nova", "glacial cascade", "ice shot", "frostbolt", "freezing shards",
})
_SECONDARY_IGNITE_ENABLERS: frozenset[str] = frozenset({
    "flame wall",
    "oil grenade",
    "fire trap",
    "explosive shot",
    "explosive grenade",
})
_ALL_SECONDARY_ELE_AILMENT_ENABLERS: frozenset[str] = (
    _SECONDARY_SHOCK_ENABLERS | _SECONDARY_CHILL_ENABLERS | _SECONDARY_IGNITE_ENABLERS
)
_PURE_MANA_SUPPORTS: frozenset[str] = frozenset({
    "lifetap",
    "efficiency ii",
    "efficiency i",
    "inspiration",
})
_MANA_SUSTAIN_SUPPORTS: frozenset[str] = _PURE_MANA_SUPPORTS | frozenset({
    "defy ii",
    "defy i",
})


def _has_unblocked_ailment_enabler(
    groups: list[dict[str, Any]] | None,
    enablers: frozenset[str],
) -> bool:
    """Return True iff an enabled socket group contains an enabler gem AND has NO Elemental Focus / Ele Armament III linked."""
    for grp in (groups or ()):
        if grp.get("enabled") is False:
            continue
        grp_names = {
            str(g.get("name", "")).strip().lower()
            for g in (grp.get("gems") or ())
            if g.get("enabled") is not False and str(g.get("name", "")).strip()
        }
        if not grp_names or (grp_names & _NO_ELE_AILMENT_SUPPORTS):
            continue
        if grp_names & enablers:
            return True
    return False


def _has_hollow_form_allocated(game_data: GameData | None, nodes: list[int] | None) -> bool:
    """Return True if an allocated ascendancy node grants the `Hollow Form` meta skill."""
    if game_data is None or not nodes:
        return False
    for nid in nodes:
        meta = game_data.nodes.get(nid)
        if not meta or not meta.get("ascendancyName"):
            continue
        for st_ln in (meta.get("stats") or ()):
            if re.search(r"Grants Skill:\s*Hollow Form\b", str(st_ln), re.I):
                return True
    return False
_PERSISTENT_BUFF_ONLY_SUPPORT_PREFIXES: tuple[str, ...] = (
    "cannibalism",
    "mysticism",
    "thornskin",
    "clarity",
    "vitality",
    "herbalism",
    "precision",
)


def strip_rakiata_conflicting_utilities(
    utility_groups: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Strip resistance-lowering curses & Exposure supports that invert against Rakiata's Flow."""
    if not utility_groups:
        return []
    cleaned: list[dict[str, Any]] = []
    for grp in utility_groups:
        gems = list(grp.get("gems") or ())
        if not gems:
            continue
        g0_low = str(gems[0].get("name", "")).strip().lower()
        g1_low = str(gems[1].get("name", "")).strip().lower() if len(gems) > 1 else ""
        if g0_low in _ELE_RES_LOWERING_CURSES or (g0_low == "blasphemy" and g1_low in _ELE_RES_LOWERING_CURSES):
            continue
        if str(grp.get("label", "")).lower().startswith("exposure"):
            continue
        kept_gems = [
            g for g in gems
            if str(g.get("name", "")).strip().lower() not in _ELE_EXPOSURE_SUPPORTS
        ]
        if not kept_gems:
            continue
        new_grp = dict(grp)
        new_grp["gems"] = kept_gems
        cleaned.append(new_grp)
    return cleaned


def strip_unique_conflicting_curses(
    utility_groups: list[dict[str, Any]] | None,
    gear: GearPlan | None,
    all_nodes: list[int] | None = None,
    game_data: GameData | None = None,
) -> list[dict[str, Any]]:
    """Strip utility Curses when an equipped unique item already inflicts a different Curse on Hit without +1 Curse limit."""
    if not utility_groups or gear is None:
        return list(utility_groups or [])
    known_curses = (
        "enfeeble",
        "temporal chains",
        "despair",
        "vulnerability",
        "elemental weakness",
        "flammability",
        "frostbite",
        "conductivity",
    )
    item_curses: set[str] = set()
    has_extra_curse_limit = False
    for it in (getattr(gear, "items", None) or ()):
        raw_low = str(it.get("raw", "")).lower()
        if "additional curse" in raw_low:
            has_extra_curse_limit = True
        for cname in known_curses:
            if (
                f"with {cname}" in raw_low
                or f"inflict {cname}" in raw_low
                or f"grants skill: {cname}" in raw_low
                or f") {cname}" in raw_low
            ):
                item_curses.add(cname)
    if not item_curses:
        return list(utility_groups)
    if not has_extra_curse_limit and game_data is not None and all_nodes:
        for nid in all_nodes:
            nd = game_data.nodes.get(nid) or {}
            nm_low = str(nd.get("name", "")).lower()
            st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
            if nm_low == "whispers of doom" or "additional curse" in st_low:
                has_extra_curse_limit = True
                break
    curse_limit = 2 if has_extra_curse_limit else 1
    rem_curse_slots = max(0, curse_limit - len(item_curses))

    cleaned: list[dict[str, Any]] = []
    seen_curses: set[str] = set(item_curses)
    for grp in utility_groups:
        gems = list(grp.get("gems") or ())
        if not gems:
            continue
        g0_low = str(gems[0].get("name", "")).strip().lower()
        if g0_low in known_curses:
            if g0_low in seen_curses or rem_curse_slots <= 0:
                continue
            seen_curses.add(g0_low)
            rem_curse_slots -= 1
            cleaned.append(grp)
        elif g0_low in ("blasphemy", "hand of chayula"):
            kept_gems = [gems[0]]
            for ge in gems[1:]:
                gn_low = str(ge.get("name", "")).strip().lower()
                if gn_low in known_curses:
                    if gn_low not in seen_curses and rem_curse_slots > 0:
                        seen_curses.add(gn_low)
                        rem_curse_slots -= 1
                        kept_gems.append(ge)
                else:
                    kept_gems.append(ge)
            has_payload = any(
                str(ge.get("name", "")).strip().lower() in known_curses
                or str(ge.get("name", "")).strip().lower().endswith(" mark")
                for ge in kept_gems[1:]
            )
            if has_payload:
                new_grp = dict(grp)
                new_grp["gems"] = kept_gems
                cleaned.append(new_grp)
        else:
            cleaned.append(grp)
    return cleaned


_KNOWN_DETONATOR_NAMES: frozenset[str] = frozenset({
    "explosive shot",
    "explosive grenade",
    "detonating arrow",
    "explosive spear",
    "rolling magma",
    "flame breath",
    "thunderous leap",
    "black powder blitz",
})


def is_usable_detonator(gem: GemInfo | None) -> bool:
    """A Detonator the character can aim at will. Detonate Dead needs a corpse, Detonate Minion and a Skeletal
    Arsonist a Minion to blow up, and Detonate a placed Trap, so none of them is assumed on a boss."""
    return bool(gem is not None and not gem.is_support and "detonator" in gem.tags and "minion" not in gem.tags
                and gem.name.strip().lower() not in ("detonate dead", "detonate minion", "detonate"))


def _spirit_hosted(grp: dict[str, Any], game_data: GameData | None) -> bool:
    """A skill inside a Spirit gem such as Projected Mirage fires only when that gem triggers, for example once per
    dodge with a 10 second cooldown. It cannot follow every shot. The verifier leaves these groups out as well."""
    gems = grp.get("gems") or ()
    host = game_data.gems_by_name.get(str(gems[0].get("name", "")).strip()) if gems and game_data is not None else None
    return bool(host and (host.spirit_cost > 0 or host.is_spirit) and "ammunition" not in host.tags)


def _has_socketed_detonator(skill_groups: list[dict[str, Any]], game_data: GameData | None) -> bool:
    """Return True if any enabled non-main socket group contains a Detonator skill the character uses at will."""
    for grp in skill_groups:
        if grp.get("enabled") is False or _spirit_hosted(grp, game_data):
            continue
        for g in grp.get("gems", ()):
            if g.get("enabled") is False:
                continue
            gname = str(g.get("name", "")).strip()
            if not gname:
                continue
            if gname.lower() in _KNOWN_DETONATOR_NAMES:
                return True
            if game_data is not None:
                gobj = game_data.active_gems_by_name.get(gname) or game_data.gems_by_name.get(gname)
                if is_usable_detonator(gobj):
                    return True
    return False


def _is_elemental_twister(
    main_gem: GemInfo,
    offense_profile: str = "",
    gear: GearPlan | None = None,
    equipped_names: set[str] | None = None,
) -> bool:
    """Return True when Twister is scaling Tri-Elemental / Elemental Hit rather than pure Physical."""
    if main_gem.name.lower() != "twister":
        return False
    prof = (offense_profile or (getattr(gear, "offense_profile", "") if gear is not None else "")).lower()
    if prof == "elemental_hit":
        return True
    eq = equipped_names or set()
    if eq & {"trinity", "herald of ice", "herald of thunder", "herald of ash", "ice-tipped arrows"}:
        return True
    if gear is not None:
        for it in (gear.items or ()):
            if it.get("slot") in ("Weapon 1", "Weapon 2"):
                raw_low = str(it.get("raw", "")).lower()
                if (
                    "skysliver" in raw_low
                    or "to fire damage" in raw_low
                    or "to cold damage" in raw_low
                    or "to lightning damage" in raw_low
                ):
                    return True
    return False


def _pick_mirage_secondary_ranged_gem(
    game_data: GameData | None,
    main_gem: GemInfo,
    used_active_names: set[str],
) -> GemInfo | None:
    """Pick a distinct compatible ranged attack skill for Mirage Archer / Mirage Deadeye.

    PoE2 0.3+ forbids socketing duplicate copies of the same active Skill Gem on one character.
    """
    if game_data is None:
        return None
    # PoE2 0.5 meta: Stormblast Bolts ALWAYS pairs Mirage Archer with Explosive Shot as its auto-Detonator!
    if main_gem.name.lower() == "stormblast bolts" and "explosive shot" not in used_active_names:
        es_gem = game_data.active_gems_by_name.get("Explosive Shot") or game_data.gems_by_name.get("Explosive Shot")
        if es_gem is not None and not es_gem.is_support:
            return es_gem
    main_wtypes = {w.lower() for w in (main_gem.weapon_types or ()) if w.lower() != "none"}
    main_tags = set(main_gem.tags)
    elem_tags = main_tags & {"lightning", "cold", "fire", "chaos", "physical"}

    if "crossbow" in main_wtypes or "crossbow" in main_tags:
        # PoE2 1.0.1: prefer Crossbow skills whose primary effect carries MirageArcherCanUse.
        # Exclude the 6 *AmmoPlayer gems lacking primary MirageArcherCanUse (Shockburst Shards,
        # Galvanic Rounds/Shards, Fragmentation Rounds, Armour Piercing Rounds, Incendiary Shot, Ice Shards).
        preferred = (
            "Explosive Shot",
            "Stormblast Bolts",
            "High Velocity Rounds",
            "Permafrost Bolts",
            "Explosive Grenade",
            "Flash Grenade",
            "Voltaic Grenade",
            "Cluster Grenade",
        )
    elif "spear" in main_wtypes:
        preferred = (
            "Lightning Spear",
            "Glacial Lance",
            "Storm Lance",
            "Explosive Spear",
            "Twister",
        )
    else:
        preferred = (
            "Lightning Arrow",
            "Ice Shot",
            "Rain of Arrows",
            "Spiral Volley",
            "Gas Arrow",
            "Poisonburst Arrow",
            "Snipe",
            "Stormcaller Arrow",
        )

    best_cand: tuple[int, int, GemInfo] | None = None
    for idx, pname in enumerate(preferred):
        if pname.lower() in used_active_names:
            continue
        g = game_data.active_gems_by_name.get(pname) or game_data.gems_by_name.get(pname)
        if g is None or g.is_support or g.tier <= 0 or g.spirit_cost > 0:
            continue
        gtags = set(g.tags)
        if not ("attack" in gtags and "projectile" in gtags and "melee" not in gtags):
            continue
        gwtypes = {w.lower() for w in (g.weapon_types or ()) if w.lower() != "none"}
        if main_wtypes and gwtypes and not (main_wtypes & gwtypes):
            continue
        elem_match = 1 if (elem_tags and (gtags & elem_tags)) else 0
        cand_key = (elem_match, -idx)
        if best_cand is None or cand_key > (best_cand[0], best_cand[1]):
            best_cand = (elem_match, -idx, g)
    if best_cand is not None:
        return best_cand[2]

    for g in game_data.active_gems:
        if g.name.lower() in used_active_names or g.tier <= 0 or g.spirit_cost > 0:
            continue
        if not is_viable_main_skill(g):
            continue
        gtags = set(g.tags)
        if not ("attack" in gtags and "projectile" in gtags and "melee" not in gtags):
            continue
        gwtypes = {w.lower() for w in (g.weapon_types or ()) if w.lower() != "none"}
        if main_wtypes and gwtypes and not (main_wtypes & gwtypes):
            continue
        return g
    return None


def _enforce_poe2_support_legality(skills: list[dict[str, Any]], game_data: GameData | None) -> None:
    """Enforce PoE2 0.5 per-skill `gemFamily` exclusion AND one copy of each Lineage support across groups."""
    if game_data is None:
        return
    global_lineage_used: set[str] = set()
    for grp in skills:
        gems = grp.get("gems")
        if not gems:
            continue
        local_fams: set[str] = set()
        cleaned: list[dict[str, Any]] = []
        for g_entry in gems:
            gname = str(g_entry.get("name", ""))
            sup_obj = game_data.support_gems_by_name.get(gname)
            if sup_obj is None:
                # Active / Spirit / Meta skill gem (not a support)
                cleaned.append(g_entry)
                continue
            fams = support_family_keys(sup_obj)
            if fams & local_fams:
                continue
            if sup_obj.is_lineage:
                lin_key = sup_obj.name.lower()
                if lin_key in global_lineage_used:
                    continue
                global_lineage_used.add(lin_key)
            local_fams.update(fams)
            cleaned.append(g_entry)
        grp["gems"] = cleaned


@dataclass
class OptimizedBuild:
    rank: int
    niche: str
    class_info: ClassInfo
    ascendancy: AscendancyInfo
    main_gem: GemInfo
    support_gems: list[GemInfo]
    spirit_gems: list[GemInfo]
    gear_plan: GearPlan
    main_nodes: list[int]
    ascendancy_nodes: list[int]
    attribute_choices: dict[str, int]
    evaluation: EvaluationResult
    score: BuildScore
    spec: dict[str, Any]
    pob_code: str = ""
    weapon_set1_nodes: list[int] = field(default_factory=list)
    weapon_set2_nodes: list[int] = field(default_factory=list)
    ws2_evaluation: EvaluationResult | None = None
    utility_skills: list[str] = field(default_factory=list)
    keystones: list[str] = field(default_factory=list)
    mark_search: dict[str, Any] = field(default_factory=dict)
    loadouts: dict[str, Any] = field(default_factory=dict)


def _pick_utility_skill_groups(
    game_data: GameData,
    main_gem: GemInfo,
    gem_level: int = 20,
    gem_quality: int = 0,
    campaign_mode: bool = False,
    one_button: bool = False,
    combo_pair: ComboPair | None = None,
    spirit_gems: list[GemInfo] | None = None,
    max_spirit: int = 190,
    partner_supports_override: list[str] | None = None,
    weapon_type: str = "",
    offense_profile: str = "",
    ascendancy_name: str = "",
    allow_auto_combo: bool = True,
    exact_unreserved_spirit: int = 0,
    allocated_keystones: set[str] | None = None,
    allow_lineage: bool = False,
    gear: GearPlan | None = None,
    has_infernal_flame: bool = False,
) -> list[dict[str, Any]]:
    """Build honest PoE2 utility/debuff & Producer->Consumer combo groups.

    In `one_button=True` ("Lazy Build") mode, strips ALL manual active buttons (Curse, Mark,
    Sigil, Exposure Orb, Combo setups) and optionally sockets passive `Blasphemy` + Curse aura
    only if Spirit budget allows.
    """
    if campaign_mode:
        return []
    from poe2_engine.skill_profiles import get_skill_profile

    tags = set(main_gem.tags)
    is_meta = _is_meta_trigger(main_gem)
    totem_payload = _meta_totem_payload_gem(game_data, main_gem) if _is_meta_totem(main_gem) else None
    prof_tags = get_skill_profile(game_data, main_gem).effective_element_tags(main_gem)
    eff_tags = set(tags) | prof_tags | (set(totem_payload.tags) if totem_payload is not None else set())
    is_spell = is_meta or ("spell" in eff_tags and "attack" not in eff_tags)
    is_minion = "minion" in tags
    off_prof_low = offense_profile.strip().lower()
    is_chaos_or_poison_only = off_prof_low in ("poison", "chaos_dot") and not any(
        "plaguefinger" in str(it.get("raw", "")).lower() for it in (getattr(gear, "items", None) or ())
    ) if "gear" in locals() else (off_prof_low in ("poison", "chaos_dot"))
    is_ele = (
        not is_chaos_or_poison_only
        and (
            is_meta
            or bool(eff_tags & {"fire", "cold", "lightning"})
            or off_prof_low == "elemental_hit"
        )
    )

    def _gem_entry(
        name: str,
        lvl: int = gem_level,
        qual: int = gem_quality,
        prefer_support: bool = False,
    ) -> dict[str, Any] | None:
        g = (
            (game_data.support_gems_by_name.get(name) or game_data.gems_by_name.get(name))
            if prefer_support
            else (game_data.active_gems_by_name.get(name) or game_data.gems_by_name.get(name))
        )
        if not g:
            return None
        return {"id": g.id, "name": g.name, "level": 1 if g.is_support else lvl, "quality": 0 if g.is_support else qual}

    curse_name = (
        "Despair"
        if (off_prof_low in ("poison", "chaos_dot") or ("chaos" in eff_tags and not is_ele))
        else ("Elemental Weakness" if is_ele else "Vulnerability")
    )
    if toads.carries(main_gem):  # the toads deal Chaos damage, whatever their curse is
        curse_name = "Temporal Chains" if main_gem.name == "Despair" else "Despair"
    suppress_second_curse = toads.forbids_other_curses(main_gem)

    ks_low_util = {str(k).strip().lower() for k in (allocated_keystones or ())}
    has_whispers_of_doom = "whispers of doom" in ks_low_util and "no spirit" not in ks_low_util
    mlow_init = main_gem.name.lower()
    wt_low_init = weapon_type.strip().lower()
    wtypes_low_init = {wt_low_init} if wt_low_init else {w.lower() for w in (main_gem.weapon_types or ())}
    is_qstaff_init = "quarterstaff" in wtypes_low_init or ("staff" in wtypes_low_init and "attack" in tags)
    is_spirit_minion = is_minion and main_gem.spirit_cost > 0
    is_tamed_comp = mlow_init == "tamed companion"
    def_second_curse = "Temporal Chains" if curse_name != "Temporal Chains" else "Enfeeble"

    # One-Button / Lazy Build mode: ZERO manual active buttons! Only passive Blasphemy aura if Spirit fits.
    if one_button:
        groups_1b: list[dict[str, Any]] = []
        used_spirit = sum(max(0, sg.spirit_cost) for sg in (spirit_gems or []))
        if is_meta:
            used_spirit += max(100, main_gem.spirit_cost)
        avail_1b_sp = exact_unreserved_spirit if exact_unreserved_spirit > 0 else (max_spirit - used_spirit)
        if not suppress_second_curse and not is_spirit_minion and not is_tamed_comp and not is_meta and avail_1b_sp >= 60:
            bl = _gem_entry("Blasphemy")
            cu = _gem_entry(curse_name)
            cu2 = _gem_entry(def_second_curse) if (has_whispers_of_doom and avail_1b_sp >= 120) else None
            if bl and cu:
                b_gems = [bl, cu] + ([cu2] if cu2 else [])
                b_lbl = f"{curse_name} + {def_second_curse}" if cu2 else curse_name
                groups_1b.append({
                    "label": f"Passive Aura (Blasphemy - {b_lbl})",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": b_gems,
                })
        return groups_1b

    groups: list[dict[str, Any]] = []
    added_gem_names: set[str] = {main_gem.name.lower()}

    def _attach_supports(
        skill_name: str,
        preferred: tuple[str, ...] = (),
        max_sups: int = 3,
        fallback_from_pob: bool = False,
    ) -> list[dict[str, Any]]:
        base = _gem_entry(skill_name)
        if not base:
            return []
        g_obj = game_data.active_gems_by_name.get(skill_name) or game_data.gems_by_name.get(skill_name)
        gems_list = [base]
        # PoE2 0.3+ allows reusing non-Lineage supports across DIFFERENT skills; enforce gemFamily uniqueness & RPN legality per skill!
        local_sup_families: set[str] = set()
        for sname in preferred:
            if len(gems_list) - 1 >= max_sups:
                break
            sup_obj = game_data.support_gems_by_name.get(sname) or game_data.gems_by_name.get(sname)
            if sup_obj is None:
                continue
            if g_obj is not None and not game_data.can_support_gem(g_obj, sup_obj):
                continue
            fams = _support_fams(game_data, sup_obj)
            if fams & local_sup_families:
                continue
            sg = _gem_entry(sup_obj.name, prefer_support=True)
            if sg:
                gems_list.append(sg)
                local_sup_families.update(fams)
        if fallback_from_pob and len(gems_list) - 1 < min(2, max_sups):
            if g_obj is not None:
                g_tags = set(g_obj.tags)
                is_spear = any("spear" in w.lower() for w in (g_obj.weapon_types or ()))
                is_xbow = "ammunition" in g_tags or any("crossbow" in w.lower() for w in (g_obj.weapon_types or ()))
                is_close_range_partner = ("melee" in g_tags) or is_xbow or is_spear
                for cand in game_data.get_compatible_supports(g_obj, limit=14, allow_lineage=False):
                    if len(gems_list) - 1 >= min(2, max_sups):
                        break
                    clow = cand.name.lower()
                    if skill_name.lower() in _ALL_SECONDARY_ELE_AILMENT_ENABLERS and clow in _NO_ELE_AILMENT_SUPPORTS:
                        continue
                    if "close combat" in clow and not is_close_range_partner:
                        continue
                    if "caltrops" in clow and not is_spear:
                        continue
                    fams = _support_fams(game_data, cand)
                    if fams & local_sup_families:
                        continue
                    sg = _gem_entry(cand.name, prefer_support=True)
                    if sg:
                        gems_list.append(sg)
                        local_sup_families.update(fams)
        return gems_list

    # 1. QoL Curse & Mark Automation (Blasphemy 0-button Aura / Whispers of Doom Dual-Curse / Hand of Chayula 1-Dash):
    #    - When exact PoB2 unreserved Spirit >= 120 and Whispers of Doom is allocated (on non-Spirit-minion hosts),
    #      automate BOTH Primary Curse + Temporal Chains inside Blasphemy (bypasses Whispers' 2x activation delay!).
    #    - When Whispers of Doom is allocated with 60..119 idle Spirit, automate Temporal Chains inside Blasphemy
    #      and deliver the Primary Curse via Hand of Chayula (Quarterstaff) or manual Curse.
    #    - When non-Quarterstaff build has >= 60 verified idle unreserved Spirit, upgrade manual Curse to Blasphemy!
    #    - On Quarterstaff melee attacks (Lv9+), collapse Curse + Mark (+ Ailith's Chimes Power Charge) into Hand of Chayula!
    can_use_blasphemy = (
        not suppress_second_curse
        and not is_spirit_minion
        and not is_tamed_comp
        and not is_meta
        and not (is_minion and main_gem.spirit_cost == 0)
        and gem_level >= 8
        and exact_unreserved_spirit >= 60
    )
    if can_use_blasphemy and has_whispers_of_doom and exact_unreserved_spirit >= 120:
        bl = _gem_entry("Blasphemy")
        cu1 = _gem_entry(curse_name)
        cu2 = _gem_entry(def_second_curse)
        if bl and cu1 and cu2:
            groups.append({
                "label": f"Passive Aura (Blasphemy - {curse_name} + {def_second_curse})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [bl, cu1, cu2],
            })
            added_gem_names.update({"blasphemy", curse_name.lower(), def_second_curse.lower()})
    elif can_use_blasphemy and has_whispers_of_doom:
        bl = _gem_entry("Blasphemy")
        cu2 = _gem_entry(def_second_curse)
        if bl and cu2:
            groups.append({
                "label": f"Passive Aura (Blasphemy - {def_second_curse})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [bl, cu2],
            })
            added_gem_names.update({"blasphemy", def_second_curse.lower()})
    elif can_use_blasphemy and not is_qstaff_init:
        bl = _gem_entry("Blasphemy")
        cu1 = _gem_entry(curse_name)
        if bl and cu1:
            groups.append({
                "label": f"Passive Aura (Blasphemy - {curse_name})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [bl, cu1],
            })
            added_gem_names.update({"blasphemy", curse_name.lower()})

    if (
        is_qstaff_init
        and "attack" in tags
        and gem_level >= 9
        and "Hand of Chayula" in game_data.gems_by_name
        and (curse_name.lower() not in added_gem_names or _pick_mark_name(main_gem, offense_profile))
    ):
        hoc_entry = _gem_entry("Hand of Chayula")
        if hoc_entry:
            hoc_gems: list[dict[str, Any]] = [hoc_entry]
            hoc_parts: list[str] = []
            if curse_name.lower() not in added_gem_names:
                cu_e = _gem_entry(curse_name)
                if cu_e:
                    hoc_gems.append(cu_e)
                    hoc_parts.append(curse_name)
                    added_gem_names.add(curse_name.lower())
            hoc_mk_name = _pick_mark_name(main_gem, offense_profile)
            if hoc_mk_name and hoc_mk_name.lower() not in added_gem_names:
                mk_e = _gem_entry(hoc_mk_name)
                if mk_e:
                    hoc_gems.append(mk_e)
                    hoc_parts.append(hoc_mk_name)
                    added_gem_names.add(hoc_mk_name.lower())
            if len(hoc_gems) >= 2:
                hoc_obj = game_data.gems_by_name.get("Hand of Chayula")
                ac_obj = game_data.support_gems_by_name.get("Ailith's Chimes")
                if allow_lineage and hoc_obj and ac_obj and game_data.can_support_gem(hoc_obj, ac_obj):
                    ac_e = _gem_entry(ac_obj.name, prefer_support=True)
                    if ac_e:
                        hoc_gems.append(ac_e)
                        added_gem_names.add("ailith's chimes")
                else:
                    pd_e = _gem_entry("Prolonged Duration II", prefer_support=True)
                    if pd_e:
                        hoc_gems.append(pd_e)
                groups.append({
                    "label": f"Combo (Hand of Chayula: {' + '.join(hoc_parts)})",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": hoc_gems,
                })
                added_gem_names.add("hand of chayula")

    if not suppress_second_curse and curse_name.lower() not in added_gem_names:
        c_gems = _attach_supports(curse_name, ("Heightened Curse", "Focused Curse"), max_sups=2)
        if c_gems:
            groups.append({
                "label": f"Curse ({curse_name})",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": c_gems,
            })
            added_gem_names.add(curse_name.lower())

    # 2. Data-Driven Producer -> Consumer Combo Partner (parsed live from PoB2 gem data!)
    _PARTNER_DEFAULT_SUPPORTS: dict[str, tuple[str, ...]] = {
        "lightning rod": ("Multishot II", "Concentrated Area", "Lightning Exposure"),
        "tempest bell": ("Overabundance II", "Concentrated Area", "Close Combat II"),
        "orb of storms": ("Overabundance II", "Chain II", "Lightning Exposure"),
        "frost bomb": ("Prolonged Duration II", "Magnified Area II", "Potent Exposure"),
        "whirling slash": ("Magnified Area II", "Rapid Attacks II", "Rage III"),
        "explosive shot": ("Multishot II", "Magnified Area II", "Rapid Attacks II"),
        "detonating arrow": ("Multishot II", "Magnified Area II", "Rapid Attacks II"),
        "rolling magma": ("Magnified Area II", "Rapid Casting II"),
        "unearth": ("Prolonged Duration II",),
        "ball lightning": ("Multishot II", "Magnified Area II"),
        "thunderstorm": ("Magnified Area II", "Prolonged Duration II"),
        "ice shot": ("Multishot II", "Freeze", "Glaciation II"),
        "permafrost bolts": ("Freeze", "Glaciation II", "Double Barrel II"),
        "oil grenade": ("Magnified Area II", "Prolonged Duration II", "Fire Exposure"),
    }
    resolved_combo = (
        combo_pair
        if combo_pair is not None
        else (get_synergy_graph(game_data).resolve_combo_partner(
            main_gem, one_button=False, weapon_type=weapon_type,
            dual_wield=bool(gear and gear.dual_wield), bleed=off_prof_low == "bleed",
        ) if allow_auto_combo else None)
    )
    if resolved_combo is not None and resolved_combo.partner_skill.lower() not in added_gem_names:
        weavers_gem = game_data.gems_by_name.get("Weaver's Trap") if ("trap" in tags and gem_level >= 13) else None
        p_skill_obj = game_data.gems_by_name.get(resolved_combo.partner_skill)
        if weavers_gem is not None and p_skill_obj is not None and "trap" in set(p_skill_obj.tags):
            # PoE2 1.0 Weaver's Trap (0 Mana, 0 Spirit, +25-28% CDR at Lv20+/20Q): triggers socketed Traps left-to-right!
            m_low_t = main_gem.name.lower()
            if m_low_t == "poison trap":
                # 1st Concussive Trap expands Gas Clouds + Heavy Stuns -> 2nd Fire Trap Ignites & Detonates expanded clouds!
                ordered_traps = ["Concussive Trap", "Fire Trap"]
            elif m_low_t == "fire trap":
                # 1st Poison Trap drops Gas Cloud -> 2nd Concussive Trap expands cloud & spreads Fire Trap's Ignite!
                ordered_traps = ["Poison Trap", "Concussive Trap"]
            else:
                aux = "Cluster Trap" if resolved_combo.partner_skill == "Concussive Trap" else "Concussive Trap"
                ordered_traps = [resolved_combo.partner_skill, aux]
            wt_gems: list[dict[str, Any]] = [_gem_entry("Weaver's Trap")]  # type: ignore[list-item]
            wt_names_label: list[str] = []
            for tn in ordered_traps:
                if tn.lower() not in added_gem_names:
                    te = _gem_entry(tn)
                    if te:
                        wt_gems.append(te)
                        wt_names_label.append(tn)
                        added_gem_names.add(tn.lower())
            wt_active_objs = [
                game_data.gems_by_name[g["name"]]
                for g in wt_gems
                if g and g.get("name") in game_data.gems_by_name and not game_data.gems_by_name[g["name"]].is_support
            ]
            for sup_n in ("Cooldown Recovery II", "Rearm II", "Magnified Area II"):
                sup_obj = game_data.support_gems_by_name.get(sup_n) or game_data.gems_by_name.get(sup_n)
                if sup_obj is None:
                    continue
                if wt_active_objs and not any(game_data.can_support_gem(ag, sup_obj) for ag in wt_active_objs):
                    continue
                se = _gem_entry(sup_obj.name, prefer_support=True)
                if se and len(wt_gems) < 6:
                    wt_gems.append(se)
            if len(wt_gems) >= 2:
                added_gem_names.add("weaver's trap")
                role_tag = "Co-DPS" if resolved_combo.include_partner_in_full_dps else "Combo"
                groups.append({
                    "label": f"{role_tag} (Weaver's Trap: {' → '.join(wt_names_label)})",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": wt_gems,
                })
        else:
            pref_psups = (
                tuple(partner_supports_override)
                if partner_supports_override
                else (
                    tuple(resolved_combo.partner_supports)
                    or _PARTNER_DEFAULT_SUPPORTS.get(resolved_combo.partner_skill.lower(), ())
                )
            )
            max_p_sups = max(3, len(partner_supports_override)) if partner_supports_override else 3
            if resolved_combo.mechanic == "armour_break" and not partner_supports_override and not pref_psups:
                pref_psups = ("Rapid Attacks II", "Armour Demolisher II")
            p_gems = _attach_supports(resolved_combo.partner_skill, pref_psups, max_sups=max_p_sups, fallback_from_pob=True)
            if p_gems:
                role_tag = "Co-DPS" if resolved_combo.include_partner_in_full_dps else "Combo"
                groups.append({
                    "label": f"{role_tag} ({resolved_combo.partner_skill} [{resolved_combo.mechanic}])",
                    "enabled": True,
                    "includeInFullDPS": bool(resolved_combo.include_partner_in_full_dps),
                    "gems": p_gems,
                })
                added_gem_names.add(resolved_combo.partner_skill.lower())

    # 3. Class Empower / Repeat / Warcry Force-Multipliers & Boss Payoffs (with real PoE2 supports!)
    mlow = main_gem.name.lower()
    wt_low = weapon_type.strip().lower()
    # When the equipped weapon type is known, match ONLY that weapon (never union all allowed
    # weapon_types on multi-weapon skills, which would attach Crossbow/Quarterstaff utilities to Bows).
    wtypes_low = {wt_low} if wt_low else {w.lower() for w in (main_gem.weapon_types or ())}
    is_bow_skill = "bow" in wtypes_low or (not wt_low and "bow" in tags)
    is_crossbow_skill = "crossbow" in wtypes_low or (not wt_low and "crossbow" in tags)
    is_qstaff_skill = "quarterstaff" in wtypes_low or ("staff" in wtypes_low and "attack" in tags)
    is_spear_proj = ("spear" in wtypes_low and "projectile" in tags)
    is_melee_or_slam = ("melee" in tags or "slam" in tags) and "attack" in tags

    if is_bow_skill or is_spear_proj:
        bar_gems = _attach_supports("Barrage", ("Cooldown Recovery II", "Rapid Casting II"), max_sups=2)
        if bar_gems and "barrage" not in added_gem_names:
            groups.append({"label": "Empower (Barrage)", "enabled": True, "includeInFullDPS": False, "gems": bar_gems})
            added_gem_names.add("barrage")
    if mlow == "twister" and offense_profile.strip().lower() == "elemental_hit" and "ice-tipped arrows" not in added_gem_names:
        ita_gems = _attach_supports("Ice-Tipped Arrows", ("Prolonged Duration II", "Cold Exposure"), max_sups=2)
        if ita_gems:
            groups.append({"label": "Buff (Ice-Tipped Arrows)", "enabled": True, "includeInFullDPS": False, "gems": ita_gems})
            added_gem_names.add("ice-tipped arrows")
    if is_bow_skill and "tornado shot" not in added_gem_names and mlow != "tornado shot":
        ts_gems = _attach_supports("Tornado Shot", ("Overabundance II", "Rapid Attacks II", "Durability"), max_sups=3)
        if ts_gems:
            groups.append({"label": "Amplifier (Tornado Shot)", "enabled": True, "includeInFullDPS": False, "gems": ts_gems})
            added_gem_names.add("tornado shot")
    if is_crossbow_skill and "emergency reload" not in added_gem_names:
        _w1_raw_er = " ".join(
            str(it.get("raw", "")) for it in (getattr(gear, "items", None) or ()) if it.get("slot") in ("Weapon 1", "Weapon 1 Swap")
        ).lower()
        if "cannot load or fire ammunition" not in _w1_raw_er:
            er_gems = _attach_supports("Emergency Reload", ("Cooldown Recovery II", "Prolonged Duration II"), max_sups=2)
            if er_gems:
                groups.append({"label": "Empower (Emergency Reload)", "enabled": True, "includeInFullDPS": False, "gems": er_gems})
                added_gem_names.add("emergency reload")
    has_wall_shatter_combo = bool(
        resolved_combo is not None
        and resolved_combo.mechanic in ("wall_shatter", "warcry_shatter")
    )
    if is_melee_or_slam and "infernal cry" not in added_gem_names and not (mlow == "shield wall" and has_wall_shatter_combo):
        cry_name = (
            "Fortifying Cry" if mlow == "shield wall"
            else ("Seismic Cry" if (mlow == "fortifying cry" or ("slam" in tags and "fire" not in tags)) else "Infernal Cry")
        )
        if cry_name.lower() not in added_gem_names:
            cry_sups = (
                ("Raging Cry", "Echoing Cry")
                if mlow == "fortifying cry"
                else (("Magnified Area II",) if cry_name == "Seismic Cry" else ("Magnified Area II", "Prolonged Duration II"))
            )
            cry_gems = _attach_supports(cry_name, cry_sups, max_sups=len(cry_sups))
            if cry_gems:
                groups.append({"label": f"Warcry ({cry_name})", "enabled": True, "includeInFullDPS": False, "gems": cry_gems})
                added_gem_names.add(cry_name.lower())
    if mlow == "fortifying cry" and "resonating shield" not in added_gem_names:
        rs_gems = _attach_supports("Resonating Shield", ("Armour Break III", "Rapid Attacks II"), max_sups=2)
        if rs_gems:
            groups.append({"label": "Trigger (Resonating Shield)", "enabled": True, "includeInFullDPS": False, "gems": rs_gems})
            added_gem_names.add("resonating shield")
    if mlow == "essence drain" and "contagion" not in added_gem_names:
        ct_gems = _attach_supports("Contagion", ("Magnified Area II", "Prolonged Duration II", "Unleash"), max_sups=3)
        if ct_gems:
            groups.append({"label": "Clear (Contagion)", "enabled": True, "includeInFullDPS": False, "gems": ct_gems})
            added_gem_names.add("contagion")
    main_desc_low = (main_gem.description or "").lower()
    main_consumes_power_charges = (
        ("consume" in main_desc_low and "power charge" in main_desc_low)
        or mlow in ("falling thunder", "flicker strike")
    )
    sp_names_for_cs = {sg.name.lower() for sg in (spirit_gems or ())}
    from .combat_mechanics import illusion_charges
    has_power_gen_for_cs = (
        illusion_charges(sp_names_for_cs | added_gem_names)
        or ("siphoning strike" in added_gem_names)
        or ("combat frenzy" in sp_names_for_cs)
        or ("ailith's chimes" in added_gem_names)
    )
    if is_qstaff_skill and not main_consumes_power_charges and has_power_gen_for_cs and "charged staff" not in added_gem_names:
        cs_gems = _attach_supports("Charged Staff", ("Elemental Armament II", "Lightning Attunement", "Prolonged Duration II"), max_sups=3)
        if cs_gems:
            groups.append({"label": "Buff (Charged Staff)", "enabled": True, "includeInFullDPS": False, "gems": cs_gems})
            added_gem_names.add("charged staff")
    if mlow in ("falling thunder", "flicker strike") and "mantra of destruction" not in added_gem_names:
        md_gems = _attach_supports("Mantra of Destruction", ("Prolonged Duration II",), max_sups=2)
        if md_gems:
            groups.append({"label": "Buff (Mantra of Destruction)", "enabled": True, "includeInFullDPS": False, "gems": md_gems})
            added_gem_names.add("mantra of destruction")
    # An attack can fund an attached, sustained glory skill without kills.
    # Discover the payload and its armour-break support from compatible gem data.
    if not one_button and {"physical", "strike", "attack"} <= tags:
        for payload in game_data.active_gems_by_name.values():
            if (payload == main_gem or payload.name.lower() in added_gem_names
                    or "sustained" not in payload.tags or "duration" not in payload.tags
                    or not set(payload.weapon_types).intersection(main_gem.weapon_types)
                    or "build glory by hitting enemies with attacks" not in (payload.description or "").lower()):
                continue
            links = [g.name for g in game_data.get_compatible_supports(payload, limit=999, allow_lineage=False)
                     if "break armour on hit" in (g.description or "").lower()]
            if links:
                gems = _attach_supports(payload.name, (*links, "Magnified Area II", "Prolonged Duration II"), max_sups=4)
                if gems:
                    groups.append({"label": f"Utility ({payload.name} Armour Break)", "enabled": True,
                                   "includeInFullDPS": False, "gems": gems})
                    added_gem_names.add(payload.name.lower())
                    break
    if mlow == "oil barrage" and "profane ritual" not in added_gem_names:
        from .official_credit import allowed as _ob_allowed
        if _ob_allowed("oil_barrage_empowered_supply", "", actor="Profane Ritual", action="Oil Barrage", source="optimizer"):
            if not illusion_charges({sg.name.lower() for sg in (spirit_gems or ())} | added_gem_names):
                pr_gems = _attach_supports("Profane Ritual", ("Prolonged Duration II", "Magnified Area II"), max_sups=2)
                if pr_gems:
                    groups.append({"label": "Combo (Profane Ritual [power_charge])", "enabled": True, "includeInFullDPS": False, "gems": pr_gems})
                    added_gem_names.add("profane ritual")
    if is_spell and not is_minion:
        from poe2_engine.data_extractor import requires_mana_fuel_spending

        alloc_ks_low = {str(k).strip().lower() for k in (allocated_keystones or ())}
        has_no_mana_casting = (
            has_infernal_flame
            or "blood magic" in alloc_ks_low
            or requires_mana_fuel_spending(main_gem)
            or "totem" in tags
        )
        from poe2_engine.official_credit import allowed as _oc_util_allowed

        if (
            not has_no_mana_casting
            and ("lightning" in eff_tags or "storm" in eff_tags)
            and "mana tempest" not in added_gem_names
            and _oc_util_allowed("mana_tempest_step_out", "", actor="Mana Tempest", action=main_gem.name, source="optimizer")
        ):
            mt_gems = _attach_supports("Mana Tempest", (), max_sups=0)
            if mt_gems:
                groups.append({"label": "Empower (Mana Tempest)", "enabled": True, "includeInFullDPS": False, "gems": mt_gems})
                added_gem_names.add("mana tempest")
        has_chiming_staff = bool(
            gear is not None
            and any(
                "chiming staff" in str(it.get("raw", "")).lower()
                for it in (gear.items or ())
                if str(it.get("slot", "")) in ("Weapon 1", "Weapon 1 Swap")
            )
        )
        if (
            has_chiming_staff
            and (mlow == "flameblast" or ("channelling" in eff_tags and "fire" in eff_tags))
            and "sigil of power" not in added_gem_names
        ):
            sp_gems = _attach_supports("Sigil of Power", ("Magnified Area II", "Prolonged Duration II", "Rapid Casting II"), max_sups=3)
            if sp_gems:
                groups.append({"label": "Sigil (Sigil of Power)", "enabled": True, "includeInFullDPS": False, "gems": sp_gems})
                added_gem_names.add("sigil of power")

    if mlow == "essence drain" and "contagion" not in added_gem_names:
        ct_gems = _attach_supports("Contagion", ("Magnified Area II", "Prolonged Duration II", "Unleash"), max_sups=3)
        if ct_gems:
            groups.append({"label": "Clear Spread (Contagion)", "enabled": True, "includeInFullDPS": False, "gems": ct_gems})
            added_gem_names.add("contagion")
    if mlow in ("galvanic shards", "shockburst shards", "stormblast bolts") and not ({"shockburst rounds", "galvanic rounds"} & added_gem_names):
        payoff_nm = "Galvanic Rounds" if "Galvanic Rounds" in game_data.gems_by_name else "Shockburst Rounds"
        sb_gems = _attach_supports(payoff_nm, ("Concentrated Area", "Elemental Armament II", "Execute II"), max_sups=3)
        if sb_gems:
            groups.append({"label": f"Boss Payoff ({payoff_nm})", "enabled": True, "includeInFullDPS": False, "gems": sb_gems})
            added_gem_names.add(payoff_nm.lower())
    if allow_auto_combo and mlow in ("ice shot", "lightning arrow") and "snipe" not in added_gem_names:
        sn_gems = _attach_supports("Snipe", ("Window of Opportunity II", "Concentrated Area", "Elemental Armament II"), max_sups=3)
        if sn_gems:
            groups.append({"label": "Boss Payoff (Snipe)", "enabled": True, "includeInFullDPS": False, "gems": sn_gems})
            added_gem_names.add("snipe")

    if is_minion:
        is_single_companion = ("companion" in tags) or mlow in ("wild protector", "tamed companion")
        # 0-Spirit Command/Summon Minions (e.g. Disciple of Varashta Djinn, Spirit Walker Wild Protector) leave
        # the full Spirit pool free; Tamed Companion reserves ~42% of Max Spirit dynamically, leaving ~55% free!
        # For single-target Companions (Wild Protector / Tamed Companion), deploy an AoE Skeleton army
        # (Skeletal Arsonist with Magnified Area + Multishot) so companion_area > 0 improves pack coverage cleanly!
        if leaves_spirit_to_an_army(main_gem) and mlow != "tamed companion":
            used_sp = main_gem.spirit_cost + sum(max(0, sg.spirit_cost) for sg in (spirit_gems or ()))
            avail_sp = max(0, max_spirit - used_sp)
            if main_gem.spirit_cost:
                avail_sp = max(45, avail_sp)  # The finished build has more Spirit than this estimate and sizes the army.
            if avail_sp >= 45:
                if is_single_companion and "area" not in tags:
                    army_name, army_sups = (
                        "Skeletal Arsonist",
                        ("Magnified Area II", "Multishot II", "Feeding Frenzy II", "Minion Mastery"),
                    )
                else:
                    army_name, army_sups = (
                        ("Skeletal Frost Mage", ("Cold Penetration", "Feeding Frenzy II", "Minion Mastery", "Multishot II"))
                        if "cold" in tags else
                        ("Skeletal Arsonist", ("Fire Penetration II", "Feeding Frenzy II", "Minion Mastery", "Multishot II"))
                        if "fire" in tags else
                        ("Skeletal Reaver", ("Brutality III", "Feeding Frenzy II", "Minion Mastery", "Martial Tempo"))
                    )
                if army_name.lower() not in added_gem_names:
                    a_gems = _attach_supports(army_name, army_sups, max_sups=4, fallback_from_pob=True)
                    if a_gems:
                        # Reserve room for 3 cheap distinct Muster reviving minion types (~83-92 Spirit at Lv20)
                        # alongside the companion army so Muster multiplies Kelari/Navira/Ruzhan DPS legally!
                        muster_added = 0
                        muster_spirit_used = 0
                        if avail_sp >= 130:
                            # PoB2 Lv20 Spirit costs: Skeletal Cleric=18, Skeletal Sniper=28, Skeletal Reaver=28,
                            # Skeletal Arsonist=37, Skeletal Frost Mage=37 (Skeletal Warrior is free via Sceptre!)
                            muster_cands = (
                                ("Skeletal Cleric", 20, ("Meat Shield II", "Minion Mastery")),
                                ("Skeletal Sniper", 30, ("Minion Mastery", "Feeding Frenzy II")),
                                ("Skeletal Arsonist", 40, ("Minion Mastery", "Feeding Frenzy II")),
                                ("Skeletal Frost Mage", 40, ("Minion Mastery", "Feeding Frenzy II")),
                                ("Skeletal Reaver", 30, ("Minion Mastery", "Feeding Frenzy II")),
                            )
                            for m_name, m_sp_est, m_sups in muster_cands:
                                if muster_added >= 3:
                                    break
                                if m_name.lower() == army_name.lower() or m_name.lower() in added_gem_names:
                                    continue
                                if avail_sp - muster_spirit_used - m_sp_est < 45:
                                    continue
                                m_gems = _attach_supports(m_name, m_sups, max_sups=2, fallback_from_pob=False)
                                if m_gems:
                                    m_gems[0]["count"] = 1
                                    groups.append({
                                        "label": f"Muster Minion ({m_name})",
                                        "enabled": True,
                                        "includeInFullDPS": False,
                                        "gems": m_gems,
                                    })
                                    added_gem_names.add(m_name.lower())
                                    muster_spirit_used += m_sp_est
                                    muster_added += 1
                        rem_sp = max(45, avail_sp - muster_spirit_used)
                        a_gems[0]["count"] = max(1, min(8, rem_sp // 48))
                        groups.append({
                            "label": f"Minion Army ({army_name})",
                            "enabled": True,
                            "includeInFullDPS": True,
                            "gems": a_gems,
                        })
                        added_gem_names.add(army_name.lower())
        elif mlow == "tamed companion":
            # Tamed Companion reserves ~42% of Max Spirit; use a conservative share of remaining Spirit
            # for an AoE Skeletal Arsonist pack-clear squad when Spirit headroom allows.
            used_sp = int(round(max_spirit * 0.45)) + sum(max(0, sg.spirit_cost) for sg in (spirit_gems or ()))
            avail_tc_sp = max(0, max_spirit - used_sp)
            if avail_tc_sp >= 80 and "skeletal arsonist" not in added_gem_names:
                a_gems = _attach_supports(
                    "Skeletal Arsonist",
                    ("Magnified Area II", "Multishot II", "Feeding Frenzy II", "Minion Mastery"),
                    max_sups=4,
                    fallback_from_pob=True,
                )
                if a_gems:
                    a_gems[0]["count"] = max(1, min(3, avail_tc_sp // 45))
                    groups.append({
                        "label": "Minion Army (Skeletal Arsonist)",
                        "enabled": True,
                        "includeInFullDPS": True,
                        "gems": a_gems,
                    })
                    added_gem_names.add("skeletal arsonist")
        elif "persistent" in tags and "undead" in tags and main_gem.spirit_cost > 0:
            # Universal Muster Reviving Undead Minion Zoo:
            # Pair 1x Skeletal Cleric (~18-20 Spirit at Lv20: heals/revives army + Muster stack) and
            # 1x complementary utility reviving Undead companion (Skeletal Reaver Armour Break for Physical/Chaos
            # armies, Skeletal Storm Mage Shock for Elemental/Spectre armies, or Skeletal Frost Mage Chill/Exposure
            # when main skill is Skeletal Storm Mage) so Muster multiplies the entire army legally in PoB2!
            min_zoo_sp = 210 if mlow == "summon spectre" else 175
            if max_spirit >= min_zoo_sp:
                if "physical" in eff_tags and "lightning" not in eff_tags and "cold" not in eff_tags:
                    sec_comp = (
                        ("Skeletal Storm Mage", ("Shock", "Rapid Casting II", "Overcharge"))
                        if mlow == "skeletal reaver"
                        else ("Skeletal Reaver", ("Armour Break III", "Martial Tempo", "Feeding Frenzy II"))
                    )
                elif mlow == "skeletal storm mage":
                    from poe2_engine.official_credit import allowed as _oc_ice_allowed

                    fm_sups = (
                        ("Ice Bite II", "Rapid Casting II", "Glaciation II")
                        if _oc_ice_allowed("ice_bite_linked_freeze_buff", "", actor="Ice Bite II", source="optimizer")
                        else ("Rapid Casting II", "Glaciation II", "Cold Penetration")
                    )
                    sec_comp = ("Skeletal Frost Mage", fm_sups)
                else:
                    sec_comp = ("Skeletal Storm Mage", ("Shock", "Rapid Casting II", "Overcharge"))
                for comp_name, comp_sups in (
                    sec_comp,
                    ("Skeletal Cleric", ("Meat Shield II", "Minion Mastery")),
                ):
                    if comp_name.lower() != mlow and comp_name.lower() not in added_gem_names:
                        cm_gems = _attach_supports(comp_name, comp_sups, max_sups=3, fallback_from_pob=False)
                        if cm_gems:
                            cm_gems[0]["count"] = 1
                            groups.append({
                                "label": f"Muster Minion ({comp_name})",
                                "enabled": True,
                                "includeInFullDPS": False,
                                "gems": cm_gems,
                            })
                            added_gem_names.add(comp_name.lower())
            if "cold" in eff_tags and "frost bomb" not in added_gem_names:
                # Frost Bomb already applies innate -30%..-50% Exposure via GlobalEffect; do NOT link Cold Exposure support!
                fb_gems = _attach_supports("Frost Bomb", ("Potent Exposure", "Short Fuse II", "Magnified Area II"), max_sups=3)
                if fb_gems:
                    groups.append({
                        "label": "Exposure (Frost Bomb)",
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": fb_gems,
                    })
                    added_gem_names.add("frost bomb")
        from .official_credit import allowed as _sniper_det_allowed
        if (
            mlow == "skeletal sniper"
            and weapon_type.strip().lower() == "talisman"
            and "rolling magma" not in added_gem_names
            and _sniper_det_allowed("gas_cloud_detonation", "", actor="Skeletal Sniper", source="optimizer")
        ):
            # Only a Detonator skill makes the gas explode. This one needs a Talisman, and no other fits a caster's hands.
            rm_gems = _attach_supports("Rolling Magma", ("Magnified Area II", "Rapid Casting II"), max_sups=2)
            if rm_gems:
                groups.append({
                    "label": "Detonator (Rolling Magma)",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": rm_gems,
                })
                added_gem_names.add("rolling magma")
        # Single-companion builds (Wild Protector, Tamed Companion): pair a legal 0-Spirit secondary
        # pack-clear skill so single-target companions never collapse to cov = 1.00 on map packs.
        if is_single_companion and not one_button:
            for c_clear in companion_clear_candidates(
                game_data,
                main_gem,
                weapon_type=weapon_type,
                offense_profile=offense_profile,
                max_level=100,
                limit=3,
            ):
                if c_clear.name.lower() in added_gem_names:
                    continue
                cc_gems = _attach_supports(
                    c_clear.name,
                    ("Magnified Area II", "Rapid Casting II", "Multishot II", "Chain III"),
                    max_sups=3,
                    fallback_from_pob=True,
                )
                if cc_gems:
                    groups.append({
                        "label": f"Clear ({c_clear.name})",
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": cc_gems,
                    })
                    added_gem_names.add(c_clear.name.lower())
                    break
        # A Skeleton build does not send a second fighter to the spike with every cast.
        second = () if game_data.gem_has_skill_type(main_gem, "CreatesSkeletonMinion") else ("Danse Macabre",)
        po_gems = _attach_supports("Pain Offering", (*second, "Prolonged Duration II", "Magnified Area II"), max_sups=3)
        if po_gems and "pain offering" not in added_gem_names:
            groups.append({"label": "Pain Offering", "enabled": True, "includeInFullDPS": False, "gems": po_gems})
    elif is_spell:
        # Elemental exposure orb matching spell (or Spell Totem payload!) element.
        # - Frost Bomb applies innate Exposure natively (no Cold Exposure support needed!).
        # - Eye of Winter + Cold Exposure and Orb of Storms + Lightning Exposure depend on unverified
        #   `exposure_support_ailment`, so do NOT auto-socket them in Official mode (saves a slot and -4.8% overhead).
        # - Never auto-attach dead ("Flame Wall", "Fire Exposure"): Flame Wall is fakeHit (avgDmg=0).
        from poe2_engine.official_credit import allowed as _oc_exp_allowed

        if "cold" in eff_tags and _is_meta_totem(main_gem) and "frost bomb" not in added_gem_names:
            fb_gems = _attach_supports("Frost Bomb", ("Potent Exposure", "Magnified Area II"), max_sups=2)
            if fb_gems:
                groups.append({"label": "Exposure (Frost Bomb)", "enabled": True, "includeInFullDPS": False, "gems": fb_gems})
                added_gem_names.add("frost bomb")
        else:
            exp_pair = (
                ("Eye of Winter", "Cold Exposure") if (is_meta or "cold" in eff_tags) else
                ("Orb of Storms", "Lightning Exposure") if "lightning" in eff_tags else
                None
            )
            if (
                exp_pair
                and exp_pair[0].lower() not in added_gem_names
                and _oc_exp_allowed(
                    "exposure_support_ailment", "own_ailment_uptime",
                    actor=exp_pair[0], action=exp_pair[1], source="optimizer",
                )
            ):
                exp_sups = (exp_pair[1],) if exp_pair[0] == "Eye of Winter" else (exp_pair[1], "Magnified Area II")
                e_gems = _attach_supports(exp_pair[0], exp_sups, max_sups=len(exp_sups))
                if len(e_gems) >= 2:
                    groups.append({"label": f"Exposure ({exp_pair[0]})", "enabled": True, "includeInFullDPS": False, "gems": e_gems})
        # Slow-burst curse toads (FIRST_BURST = 1.5s) and chaining-only spells (no area/projectile tag,
        # e.g. Exsanguinate) need a fast AoE pack-clear skill so map packs don't overwhelm low-recovery casters.
        needs_spell_clear = (
            not one_button
            and not any(str(g.get("label", "")).lower().startswith(("clear", "set-2 clear")) for g in groups)
            and (
                toads.carries(main_gem)
                or ("chaining" in tags and "area" not in tags and "projectile" not in tags)
            )
        )
        if needs_spell_clear:
            from poe2_engine.synergy import candidate_clear_skills

            spell_clear_cands = candidate_clear_skills(main_gem, game_data, limit=4)
            if not spell_clear_cands:
                spell_clear_cands = companion_clear_candidates(
                    game_data, main_gem, weapon_type=weapon_type, offense_profile=offense_profile, limit=3
                )
            for sc_gem in spell_clear_cands:
                if sc_gem.name.lower() in added_gem_names:
                    continue
                if toads.carries(main_gem) and sc_gem.name.lower() == "contagion":
                    continue
                sc_gems = _attach_supports(
                    sc_gem.name,
                    ("Magnified Area II", "Rapid Casting II", "Chain III", "Multishot II"),
                    max_sups=3,
                    fallback_from_pob=True,
                )
                if sc_gems:
                    groups.append({
                        "label": f"Clear ({sc_gem.name})",
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": sc_gems,
                    })
                    added_gem_names.add(sc_gem.name.lower())
                    break
    else:
        # Attack builds: strictly 1 Mark max (skip if combo partner already added any Mark!)
        has_any_mark = any(" mark" in nm or nm.endswith("mark") for nm in added_gem_names)
        mark_name = _pick_mark_name(main_gem, offense_profile)
        if mark_name and not has_any_mark and mark_name.lower() not in added_gem_names:
            mk_candidates = (
                ("Mark for Death II", "Eternal Mark", "Charged Mark")
                if can_break_armour(main_gem, offense_profile=offense_profile)
                else ("Eternal Mark", "Charged Mark")
            )
            mk_gems = _attach_supports(mark_name, mk_candidates, max_sups=3)
            if mk_gems:
                groups.append({"label": f"Mark ({mark_name})", "enabled": True, "includeInFullDPS": False, "gems": mk_gems})
        # Endurance-charge-consuming Mace skills (e.g. Ancestral Warrior Totem: "Consume 3 Endurance Charges"):
        # attach Boneshatter + Enduring Impact II as an active Endurance Charge generator when not 1-button.
        desc_low_m = (main_gem.description or "").lower()
        if (
            not one_button
            and "consume" in desc_low_m
            and "endurance charge" in desc_low_m
            and any("mace" in w.lower() for w in (main_gem.weapon_types or ()))
            and "boneshatter" not in added_gem_names
        ):
            bs_gems = _attach_supports(
                "Boneshatter",
                ("Enduring Impact II", "Overpower", "Impact Shockwave"),
                max_sups=3,
            )
            if bs_gems:
                groups.append({
                    "label": "Charge Generator (Boneshatter)",
                    "enabled": True,
                    "includeInFullDPS": False,
                    "gems": bs_gems,
                })
                added_gem_names.add("boneshatter")

    if not one_button and is_melee_or_slam and allow_auto_combo:
        from poe2_engine.melee_discovery import melee_partners

        for role, partner, preferred in melee_partners(
            game_data, main_gem, weapons=wtypes_low,
            gem_level=gem_level, has_warcry=any(g["label"].startswith("Warcry") for g in groups),
            opener=game_data.gems_by_name.get(resolved_combo.partner_skill) if resolved_combo else None,
        ):
            if partner.name.lower() in added_gem_names:
                continue
            if role == "Clear" and len(groups) + len(spirit_gems or ()) >= 8:
                continue
            gems = _attach_supports(partner.name, preferred)
            if gems:
                groups.append({"label": f"{role} ({partner.name})", "enabled": True,
                               "includeInFullDPS": False, "gems": gems})
                added_gem_names.add(partner.name.lower())

    # Fill sparse gem kits up to 6 total non-item groups (main + spirit + utility) with practical
    # 0-Spirit, weapon-matched, tier-unlocked mobility and defensive/control skills.
    _total_groups_now = 1 + len(spirit_gems or ()) + len(groups)
    if _total_groups_now < 6:
        _w2_raw_util = " ".join(
            str(it.get("raw", "")) for it in (getattr(gear, "items", None) or ()) if it.get("slot") in ("Weapon 2", "Weapon 2 Swap")
        ).lower()
        _has_shield_util = (
            ("shield" in _w2_raw_util and "focus" not in _w2_raw_util and "quiver" not in _w2_raw_util)
            or bool(tags & {"active_blocking", "shield"})
        )
        _has_warcry_util = any(str(g.get("label", "")).startswith("Warcry") for g in groups)

        def _try_add_practical(skill_name: str, label: str, prefs: tuple[str, ...], min_tier: int = 1) -> bool:
            nonlocal _total_groups_now
            if _total_groups_now >= 6:
                return False
            sk_low = skill_name.strip().lower()
            if sk_low in added_gem_names:
                return False
            g_obj = game_data.active_gems_by_name.get(skill_name)
            if g_obj is None or g_obj.is_support or int(g_obj.spirit_cost or 0) != 0:
                return False
            if gem_level < max(int(min_tier), int(g_obj.tier or 1)):
                return False
            p_gems = _attach_supports(g_obj.name, prefs, max_sups=2, fallback_from_pob=False)
            if not p_gems:
                return False
            groups.append({
                "label": label,
                "enabled": True,
                "includeInFullDPS": False,
                "gems": p_gems,
            })
            added_gem_names.add(g_obj.name.lower())
            _total_groups_now += 1
            return True

        # 1. Mobility (at most 1)
        _mobility_candidates: list[tuple[str, str, tuple[str, ...], int]] = []
        if _has_shield_util:
            _mobility_candidates.append(("Shield Charge", "Mobility (Shield Charge)", ("Rapid Attacks II", "Cooldown Recovery II"), 3))
        if any(m in wtypes_low for m in ("one hand mace", "two hand mace")):
            _mobility_candidates.append(("Leap Slam", "Mobility (Leap Slam)", ("Rapid Attacks II", "Rage III"), 7))
        if is_bow_skill:
            _mobility_candidates.append(("Escape Shot", "Mobility (Escape Shot)", ("Rapid Attacks II", "Freeze"), 1))
        if "spear" in wtypes_low:
            _mobility_candidates.append(("Disengage", "Mobility (Disengage)", ("Rapid Attacks II", "Cooldown Recovery II"), 1))
        if is_qstaff_skill:
            _mobility_candidates.append(("Vaulting Impact", "Mobility (Vaulting Impact)", ("Rapid Attacks II", "Magnified Area II"), 5))
        if any(s in wtypes_low for s in ("one hand sword", "two hand sword")):
            _mobility_candidates.append(("Rending Dash", "Mobility (Rending Dash)", ("Rapid Attacks II", "Cooldown Recovery II"), 5))
        if "dagger" in wtypes_low:
            _mobility_candidates.append(("Whirling Blades", "Mobility (Whirling Blades)", ("Rapid Attacks II", "Cooldown Recovery II"), 7))
        if is_crossbow_skill:
            _mobility_candidates.append(("Flash Grenade", "Defense (Flash Grenade)", ("Cooldown Recovery II", "Magnified Area II"), 3))
        for _sn, _lbl, _prefs, _mt in _mobility_candidates:
            if _try_add_practical(_sn, _lbl, _prefs, _mt):
                break

        # 2. Defensive / Control utility (while total < 6)
        if _total_groups_now < 6:
            if is_minion:
                for _sn, _lbl, _prefs, _mt in (
                    ("Unearth", "Utility (Unearth)", ("Prolonged Duration II", "Magnified Area II"), 1),
                    ("Frost Wall", "Defense (Frost Wall)", ("Prolonged Duration II", "Cooldown Recovery II"), 9),
                    ("Bone Cage", "Defense (Bone Cage)", ("Magnified Area II", "Pin"), 3),
                ):
                    if _total_groups_now >= 6:
                        break
                    _try_add_practical(_sn, _lbl, _prefs, _mt)
            elif is_spell or "intelligence" in tags:
                _spell_defs: list[tuple[str, str, tuple[str, ...], int]] = []
                if off_prof_low in ("poison", "chaos_dot") or "chaos" in eff_tags:
                    _spell_defs.append(("Dark Effigy", "Utility (Dark Effigy)", ("Withering Touch", "Rapid Casting II"), 7))
                _spell_defs.extend([
                    ("Frost Wall", "Defense (Frost Wall)", ("Prolonged Duration II", "Cooldown Recovery II"), 9),
                    ("Bone Cage", "Defense (Bone Cage)", ("Magnified Area II", "Pin"), 3),
                ])
                for _sn, _lbl, _prefs, _mt in _spell_defs:
                    if _total_groups_now >= 6:
                        break
                    _try_add_practical(_sn, _lbl, _prefs, _mt)
            elif is_melee_or_slam or "strength" in tags:
                if _has_shield_util and _total_groups_now < 6:
                    _try_add_practical("Shield Wall", "Defense (Shield Wall)", ("Magnified Area II", "Prolonged Duration II"), 5)
                if not _has_warcry_util and _total_groups_now < 6:
                    _try_add_practical("Seismic Cry", "Warcry (Seismic Cry)", ("Magnified Area II", "Prolonged Duration II"), 5)
    return groups


def _spirit_weapon_compatible(gem: GemInfo, weapon_type: str) -> bool:
    """Reject persistent Spirit gems whose weaponTypes exclude the equipped weapon (e.g. Wind Dancer on Wands)."""
    wtypes = {str(w).strip().lower() for w in (getattr(gem, "weapon_types", None) or ()) if w}
    wt = str(weapon_type or "").strip().lower()
    if not wtypes or not wt:
        return True
    if wt in wtypes:
        return True
    if wt == "quarterstaff" and "staff" in wtypes:
        return True
    return False


def _stats_can_elemental_ailment(stats: Any) -> bool:
    """True when live PoB2 stats show elemental damage or elemental ailment chance/buildup."""
    if stats is None:
        return False
    return any(
        float(getattr(stats, k, 0.0) or 0.0) > 0.0
        for k in (
            "ignite_chance",
            "shock_chance",
            "freeze_chance",
            "freeze_buildup_avg",
            "electrocute_buildup_avg",
            "fire_dps",
            "cold_dps",
            "lightning_dps",
        )
    )


def can_break_armour(
    main_gem: GemInfo | None,
    *,
    eval_stats: Any | None = None,
    supports: list[GemInfo] | tuple[GemInfo, ...] = (),
    utility_groups: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    offense_profile: str = "",
) -> bool:
    """Return True if the build has a real source of Armour Break (so Mark for Death II is not dead)."""
    if eval_stats is not None:
        if (
            bool(getattr(eval_stats, "can_armour_break", False))
            or float(getattr(eval_stats, "armour_break_per_hit", 0.0) or 0.0) > 0.0
            or float(getattr(eval_stats, "minion_armour_break", 0.0) or 0.0) > 0.0
        ):
            return True
    if main_gem is not None:
        mlow = main_gem.name.strip().lower()
        mdlow = (main_gem.description or "").lower()
        if mlow in ("armour breaker", "sunder") or "armour break" in mdlow or "breaks armour" in mdlow or "break armour" in mdlow:
            return True
    for s in supports or ():
        sn = str(getattr(s, "name", "") or "").lower()
        sd = str(getattr(s, "description", "") or "").lower()
        if "armour break" in sn or "armour break" in sd or "breaks armour" in sd or "break armour" in sd:
            return True
    for grp in utility_groups or ():
        if not grp.get("enabled", True):
            continue
        for g in grp.get("gems") or ():
            gn = str(g.get("name", "") or "").lower()
            if "armour break" in gn or "armour breaker" in gn or "eroding sands" in gn or "sunder" in gn:
                return True
    return False


def _has_rage_source(
    main_gem: GemInfo | None,
    eval_stats: Any | None,
    spirit_gems: list[GemInfo] | tuple[GemInfo, ...] = (),
    supports: list[GemInfo] | tuple[GemInfo, ...] = (),
    utility_groups: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> bool:
    """Return True if the build has a real Rage generation source (so Berserk is not dead drain)."""
    if any(g.name.strip().lower() == "eternal rage" for g in (spirit_gems or ())):
        return True
    if eval_stats is not None:
        if (
            float(getattr(eval_stats, "maximum_rage", 0.0) or 0.0) > 0.0
            and any(
                float(getattr(eval_stats, k, 0.0) or 0.0) > 0.0
                for k in (
                    "rage_on_hit",
                    "rage_on_ignite",
                    "rage_regen",
                    "minimum_rage",
                    "gain_maximum_rage_on_hit_chance",
                    "current_rage",
                )
            )
        ):
            return True
    if main_gem is not None and "rage" in (main_gem.description or "").lower():
        return True
    for s in supports or ():
        sn = str(getattr(s, "name", "") or "").lower()
        sd = str(getattr(s, "description", "") or "").lower()
        if "rage" in sn or "gain" in sd and "rage" in sd:
            return True
    for grp in utility_groups or ():
        if not grp.get("enabled", True):
            continue
        for g in grp.get("gems") or ():
            if "rage" in str(g.get("name", "") or "").lower():
                return True
    return False


def _has_charge_source(
    main_gem: GemInfo | None,
    eval_stats: Any | None = None,
    spirit_gems: list[GemInfo] | tuple[GemInfo, ...] = (),
    supports: list[GemInfo] | tuple[GemInfo, ...] = (),
    utility_groups: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> bool:
    """Return True if the build has a genuine charge generation source (so Charge Regulation is not dead)."""
    _CHARGE_GEN_GEMS = frozenset({
        "combat frenzy",
        "sniper's mark",
        "lingering illusion",
        "siphoning strike",
        "killing palm",
        "scavenged plating",
        "charge profusion",
        "ailith's chimes",
        "magma barrier",
    })
    equipped_low: set[str] = set()
    if main_gem is not None:
        equipped_low.add(main_gem.name.strip().lower())
    for g in spirit_gems or ():
        gn = str(getattr(g, "name", "") or "").strip().lower()
        if gn in _CHARGE_GEN_GEMS:
            return True
        equipped_low.add(gn)
    for s in supports or ():
        sn = str(getattr(s, "name", "") or "").strip().lower()
        sd = str(getattr(s, "description", "") or "").lower()
        if sn in _CHARGE_GEN_GEMS:
            return True
        if ("gain" in sd or "grant" in sd or "generate" in sd) and "charge" in sd:
            return True
    for grp in utility_groups or ():
        if not grp.get("enabled", True):
            continue
        for g in grp.get("gems") or ():
            gn = str(g.get("name", "") or "").strip().lower()
            if gn in _CHARGE_GEN_GEMS:
                return True
            equipped_low.add(gn)
    from .official_credit import allowed as _chg_allowed
    if "profane ritual" in equipped_low and "sacrifice" in equipped_low:
        if _chg_allowed("corpse_skills_need_corpses", "", actor="Sacrifice", action="Profane Ritual", source="optimizer"):
            return True
    if "engage" in equipped_low and bool(eval_stats and getattr(eval_stats, "can_parry", False)):
        if _chg_allowed("eviscerate_frenzy_supply", "", actor="Engage", action="Parry", source="optimizer"):
            return True
    if main_gem is not None:
        md = (main_gem.description or "").lower()
        if ("gain" in md or "grant" in md or "generate" in md) and any(
            ct in md for ct in ("frenzy charge", "power charge", "endurance charge")
        ) and "consume" not in md:
            return True
    return False


def _spirit_buff_compatible(
    buff_name: str,
    main_gem: GemInfo,
    weapon_type: str = "",
    offense_profile: str = "",
    gear: GearPlan | None = None,
    has_infernal_flame: bool = False,
    has_blood_magic: bool = False,
) -> bool:
    """Strictly verify PoE2 mechanical compatibility between a Spirit buff and the main skill + weapon."""
    b = buff_name.strip().lower()
    tags = set(main_gem.tags)
    mlow = main_gem.name.lower()
    desc_low = (main_gem.description or "").lower()
    wtypes = {w.lower() for w in (main_gem.weapon_types or ())}
    wt_low = weapon_type.strip().lower()
    is_attack = "attack" in tags
    is_spell_totem = mlow == "spell totem"
    is_spell = ("spell" in tags or is_spell_totem) and not is_attack
    is_minion = "minion" in tags
    is_crossbow = (wt_low == "crossbow") if wt_low else ("crossbow" in wtypes or "ammunition" in tags)
    is_ele_profile = (offense_profile or (getattr(gear, "offense_profile", "") if gear is not None else "")).strip().lower() == "elemental_hit"
    from poe2_engine.skill_profiles import get_skill_profile

    eff_prof_tags = get_skill_profile(None, main_gem).effective_element_tags(main_gem)
    tags = tags | (eff_prof_tags & {"fire", "cold", "lightning", "chaos", "physical"})
    is_ele_twister = _is_elemental_twister(main_gem, offense_profile=offense_profile, gear=gear)
    has_ele = bool(tags & {"lightning", "cold", "fire"}) or is_ele_profile or is_ele_twister or is_spell_totem

    if b in ("cast on critical", "cast on elemental ailment"):
        return mlow == "comet"

    off_prof_sp = (offense_profile or (getattr(gear, "offense_profile", "") if gear is not None else "")).strip().lower()
    has_plaguefinger_sp = any(
        "plaguefinger" in str(it.get("raw", "")).lower() for it in (getattr(gear, "items", None) or ())
    )
    is_pure_chaos_or_poison_sp = off_prof_sp in ("poison", "chaos_dot") and not has_plaguefinger_sp

    # PoE2 Heralds ONLY trigger from Attack Hits (never Spells, Minions, or non-hit Poison/Chaos clouds) and match damage type!
    if b == "herald of thunder":
        return is_attack and not is_minion and not is_pure_chaos_or_poison_sp and ("lightning" in tags or is_ele_profile or is_ele_twister)
    if b == "herald of ice":
        return is_attack and not is_minion and not is_pure_chaos_or_poison_sp and ("cold" in tags or is_ele_profile or is_ele_twister)
    if b == "herald of ash":
        return is_attack and not is_minion and not is_pure_chaos_or_poison_sp and ("fire" in tags or is_ele_profile or is_ele_twister)
    if b == "scrap collector":
        return ("trap" in tags or "grenade" in tags or "trap" in mlow or "grenade" in mlow) and not is_minion
    if b == "herald of blood":
        return is_attack and not is_minion and ("physical" in tags or "bleed" in desc_low)
    if b == "herald of plague":
        return is_attack and not is_minion and ("chaos" in tags or "poison" in tags or "poison" in desc_low)
    if b == "plague bearer":
        off_low = (offense_profile or (getattr(gear, "offense_profile", "") if gear is not None else "")).strip().lower()
        return not is_minion and off_low != "chaos_dot" and (off_low == "poison" or "poison" in tags or "poison" in desc_low)
    if b == "raging spirits":
        return is_spell and "fire" in tags
    if b == "archmage":
        # PoE2 Archmage ("Non-Channelling Spells", scaled off Maximum Mana):
        # 0.0% DPS on Channelling spells, does not apply to Totems, and anti-synergizes with Infernal Flame!
        return (
            is_spell
            and has_ele
            and not is_minion
            and "chaos" not in tags
            and "channelling" not in tags
            and "totem" not in tags
            and not has_infernal_flame
        )
    if b in ("mana remnants", "clarity i", "clarity ii"):
        return is_spell and not is_minion and "totem" not in tags and not has_infernal_flame and not has_blood_magic
    if b == "siphon elements":
        from .official_credit import allowed as _siphon_allowed
        if not (
            _siphon_allowed("siphon_fire_pickup", "fire_pickup", actor="Siphon Elements", source="optimizer")
            or _siphon_allowed("infusion_remnant_supply_rates", "supply_rate", actor="Siphon Elements", source="optimizer")
        ):
            return False
        return is_spell and has_ele and not is_minion
    if b == "trinity":
        # Trinity requires multi-elemental Hit damage (tri-ele attacks / Painter's Servant / Elemental Twister) to build >100 Resonance!
        return (is_ele_profile or is_ele_twister) and not is_minion and mlow not in ("falling thunder",)
    if b == "elemental conflux":
        return has_ele and not is_minion
    if b == "savage fury":
        return bool(tags & {"shapeshift", "bear", "wolf", "wyvern"})
    if b == "shard scavenger":
        return is_crossbow
    if b == "eternal rage":
        return is_attack and not is_minion
    if b == "berserk":
        return is_attack and not is_minion and ("melee" in tags or "rage" in desc_low)
    if b == "charge regulation":
        return is_attack and not is_minion
    if b == "war banner":
        return is_attack and not is_minion
    if b == "withering presence":
        return "chaos" in tags
    if b in ("overwhelming presence", "attrition"):
        return (is_attack or is_spell) and not is_minion
    if b in ("mirage archer", "projected mirage"):
        # Stormblast Bolts auto-sockets Explosive Shot inside Mirage Archer / Projected Mirage as its Detonator!
        return mlow == "stormblast bolts"
    if b == "lingering illusion":
        if mlow == "oil barrage":
            from .official_credit import allowed as _li_allowed
            return _li_allowed("oil_barrage_empowered_supply", "", actor="Lingering Illusion", action="Oil Barrage", source="optimizer")
        return mlow in ("whirling assault", "tempest flurry", "flicker strike", "falling thunder") or (
            "totem" in tags and "conditional" in tags and "power" in desc_low
        )
    if b == "combat frenzy":
        return is_attack and not is_minion and bool(
            "cold" in tags or "pin" in tags or "freeze" in desc_low or "electrocute" in desc_low
        )
    return False


def _has_shield_offhand(main_gem: GemInfo, weapon_type: str = "") -> bool:
    """Return True only when the archetype actually equips a Shield in Weapon 2."""
    from poe2_engine.gear import TWO_HAND_WEAPON_TYPES

    mlow = main_gem.name.lower()
    if mlow == "fortifying cry" or "shield" in mlow:
        return True
    wt = weapon_type.strip()
    if wt.lower() == "shield":
        return True
    if not wt:
        wlist = [w for w in (main_gem.weapon_types or ()) if w.lower() != "none"]
        wt = wlist[0] if wlist else ("Sceptre" if "minion" in main_gem.tags else "Wand")
    if wt in TWO_HAND_WEAPON_TYPES or wt in ("Bow", "Crossbow", "Staff", "Quarterstaff", "Wand", "Sceptre", "Unarmed"):
        return False
    return True


def companion_clear_candidates(
    game_data: GameData,
    main_gem: GemInfo,
    weapon_type: str = "",
    offense_profile: str = "",
    max_level: int = 100,
    limit: int = 4,
) -> list[GemInfo]:
    """Discover legal 0-Spirit secondary pack-clear skills for single-companion or low-coverage builds.

    Purely data-driven over `game_data.active_gems` via `synergy.clears_packs_alone`:
    - When wielding a martial weapon (Spear/Sword/Mace/Bow/Dagger/etc.), prefers fast weapon-legal AoE/proj skills.
    - When wielding a caster/minion weapon (Sceptre/Wand/Staff), selects 0-Spirit weapon-unrestricted AoE/chaining
      spells matching the build's tags/element (e.g. Bone Cage, Entangle, Ball Lightning, Spark).
    """
    from poe2_engine.skill_profiles import get_skill_profile
    from poe2_engine.synergy import clears_packs_alone

    wt_low = (weapon_type or "").strip().lower()
    is_caster_weapon = wt_low in ("", "sceptre", "wand", "staff", "unarmed")
    m_tags = {t.lower() for t in (main_gem.tags or ())}
    m_eles = m_tags & {"physical", "fire", "cold", "lightning", "chaos"}
    off_low = (offense_profile or "").strip().lower()
    if off_low in ("chaos_dot", "poison"):
        m_eles.add("chaos")
    elif off_low == "ignite":
        m_eles.add("fire")
    elif off_low == "bleed":
        m_eles.add("physical")

    scored: list[tuple[float, GemInfo]] = []
    for g in game_data.active_gems:
        if g.name == main_gem.name or g.unlock_level > max_level or not clears_packs_alone(g, game_data):
            continue
        gt = {t.lower() for t in g.tags}
        gw = {w.lower() for w in (g.weapon_types or ()) if w.lower() != "none"}
        if not is_caster_weapon:
            if not gw or wt_low not in gw:
                continue
        else:
            if "spell" not in gt or gw:
                continue
        gp = get_skill_profile(game_data, g)
        g_eles = gt | gp.effective_element_tags(g)
        ele_match = 1.6 if (m_eles & g_eles) else 0.0
        aoe_bonus = (1.1 if "area" in gt else 0.0) + (1.0 if "nova" in gt else 0.0) + (0.9 if "chaining" in gt else 0.0) + (0.6 if "projectile" in gt else 0.0)
        spd_bonus = min(1.4, max(0.3, float(gp.best.speed or 1.0)) * 0.45)
        sc = ele_match + aoe_bonus + spd_bonus
        if sc > 1.0:
            scored.append((sc, g))
    scored.sort(key=lambda r: (-r[0], r[1].tier, r[1].name))
    return [g for _, g in scored[: max(1, limit)]]


def _spirit_gem_zero_official_credit(
    buff_name: str,
    main_gem: GemInfo,
    *,
    eval_stats: Any = None,
    offense_profile: str = "",
    gear: GearPlan | None = None,
    experimental_search: bool = False,
) -> bool:
    """Return True when a Spirit gem earns 0 official credit for `(main_gem, eval_stats)` in official search.

    Keeps `experimental_search=True` unrestricted while preventing official Spirit selection and
    optimization from wasting 30-60 Spirit on unmodeled or unverified zero-effect Spirit reservations:
    - `Withering Presence` on ranged skills (`not boss_in_presence(main_gem, eval_stats)`)
    - `Attrition` (unmodeled `+0.00%` in PoB2 Preview)
    - `Overwhelming Presence` (0% in PoB2 Preview while `overwhelming_presence_threshold` is unverified)
    - `Blink` (0 official travel/dodge credit while `blink_roll_availability` is unverified)
    - Unpaid `Herald of Thunder` (0 PoB2 DPS & 0 sim spread while `herald_ailment_triggers` is unverified)
    - Unpaid `Herald of Plague` (0 PoB2 DPS/EHP; sim spread only applies to lethal melee-strike poison builds)
    """
    if experimental_search:
        return False
    from .boss_states import boss_in_presence
    from .official_credit import allowed

    b = buff_name.strip().lower()
    if b == "withering presence":
        return not boss_in_presence(main_gem, eval_stats)
    if b == "attrition":
        return True
    if b == "siphon elements":
        return not (
            allowed("siphon_fire_pickup", "fire_pickup", actor="Siphon Elements", source="optimizer")
            or allowed("infusion_remnant_supply_rates", "supply_rate", actor="Siphon Elements", source="optimizer")
        )
    if b == "overwhelming presence":
        return not allowed(
            "overwhelming_presence_threshold",
            "boss_contact",
            actor="Overwhelming Presence",
            source="optimizer",
        )
    if b == "wind dancer":
        return not allowed(
            "wind_dancer_stage_loss",
            "average_stages",
            actor="Wind Dancer",
            source="optimizer",
        )
    if b == "convalescence":
        return not allowed(
            "convalescence_recharge_end",
            "cooldown_after_early_end",
            actor="Convalescence",
            source="optimizer",
        )
    if b == "alchemist's boon":
        return not allowed(
            "alchemists_boon_passive_charge_income",
            "",
            actor="Alchemist's Boon",
            source="optimizer",
        )
    if b == "lingering illusion" and main_gem.name.strip().lower() == "oil barrage":
        return not allowed(
            "oil_barrage_empowered_supply",
            "",
            actor="Lingering Illusion",
            action="Oil Barrage",
            source="optimizer",
        )
    if b == "blink":
        return not allowed(
            "blink_roll_availability",
            "map_move_speed",
            actor="Blink",
            source="optimizer",
        )
    if b in ("herald of thunder", "herald of ice", "herald of ash", "herald of plague"):
        return not allowed(
            "herald_ailment_triggers",
            "pack_burst",
            actor=buff_name,
            source="optimizer",
        )
    return False


def _pick_spirit_gems(
    game_data: GameData,
    main_gem: GemInfo,
    max_spirit: int = 160,
    defense_profile: str = "life_evasion",
    playstyle: str = "balanced",
    weapon_type: str = "",
    max_gem_level: int = 100,
    offense_profile: str = "",
    gear: GearPlan | None = None,
    one_button: bool = False,
    has_infernal_flame: bool = False,
    experimental_search: bool = False,
) -> list[GemInfo]:
    """Select offensive + defensive/sustain Spirit buffs tailored to playstyle within the Spirit pool."""
    ps = normalize_playstyle(playstyle)
    tags = set(main_gem.tags)
    mlow = main_gem.name.lower()
    desc_low = (main_gem.description or "").lower()
    is_dw_gear = bool(gear is not None and getattr(gear, "dual_wield", False))
    has_shield = (not is_dw_gear) and (
        _has_shield_offhand(main_gem, weapon_type)
        or bool(
            gear is not None
            and (
                getattr(gear, "giants_blood_shield", False)
                or any(it.get("slot") == "Weapon 2" and "Shield" in str(it.get("raw", "")) for it in (gear.items or ()))
            )
        )
    )
    eff_off_prof = offense_profile or (getattr(gear, "offense_profile", "") if gear is not None else "")
    is_ele_twister = _is_elemental_twister(main_gem, offense_profile=eff_off_prof, gear=gear)
    chosen: list[GemInfo] = []
    chosen_names: set[str] = set()
    used = 0

    def _try_add(name: str) -> bool:
        nonlocal used
        if name in chosen_names:
            return False
        if name.strip().lower() == "charge regulation" and not _has_charge_source(
            main_gem, eval_stats=None, spirit_gems=chosen
        ):
            return False
        if _spirit_gem_zero_official_credit(
            name,
            main_gem,
            eval_stats=None,
            offense_profile=eff_off_prof,
            gear=gear,
            experimental_search=experimental_search,
        ):
            return False
        g = game_data.gems_by_name.get(name)
        if not g:
            return False
        if g.unlock_level > max_gem_level:
            return False
        if not _spirit_weapon_compatible(g, weapon_type):
            return False
        cost = max(0, g.spirit_cost)
        if used + cost > max_spirit:
            return False
        chosen.append(g)
        chosen_names.add(name)
        used += cost
        return True

    def _def_allowed(dname: str) -> bool:
        from poe2_engine.data_extractor import requires_mana_fuel_spending

        has_ele_for_mr = (
            eff_off_prof in ("elemental_hit", "ignite")
            or bool(tags & {"fire", "cold", "lightning"})
        )
        if dname == "Mana Remnants" and (
            has_infernal_flame
            or "totem" in tags
            or "spell" not in tags
            or requires_mana_fuel_spending(main_gem)
            or eff_off_prof == "chaos_dot"
            or not has_ele_for_mr
        ):
            return False
        if dname == "Time of Need" and defense_profile.startswith("ci_"):
            return False
        if dname == "Magma Barrier" and not has_shield:
            return False
        if dname == "Arctic Armour" and "spell" not in tags:
            return False
        if dname == "Ghost Dance" and defense_profile not in ("evasion_es", "ci_evasion_es"):
            return False
        if dname == "Grim Feast" and "minion" not in tags:
            return False
        return True

    # Meta-Trigger skills (Cast on Critical / Cast on Elemental Ailment) reserve 100 Spirit in Group 1!
    if _is_meta_trigger(main_gem):
        used += max(100, main_gem.spirit_cost)
        for dname in ("Convalescence", "Mana Remnants", "Ghost Dance"):
            if not _def_allowed(dname):
                continue
            _try_add(dname)
        return chosen

    # 1. Pick 1-2 defensive/sustain Spirit buffs first so boss attrition & mana sustain are covered!
    # Persistent Spirit Minion main skills reserve their own Spirit for minion count, so keep buff Spirit lean!
    is_spirit_minion = "minion" in tags and main_gem.spirit_cost > 0
    if mlow == "ravenous swarm":
        # A single reservation spawns untargetable swarms. Spare Spirit cannot
        # buy another copy and they cannot fuel Grim Feast on death, but leftover
        # Spirit should fund compatible co-minions/spirit buffs rather than sit idle.
        used += main_gem.spirit_cost
        if defense_profile in ("evasion_es", "ci_evasion_es"):
            _try_add("Ghost Dance")
            _try_add("Wind Dancer")
        if "es" in defense_profile and not one_button:
            _try_add("Convalescence")
        if not defense_profile.startswith("ci_"):
            _try_add("Time of Need")
        if not one_button:
            for cm_name in ("Raging Spirits", "Skeletal Storm Mage", "Skeletal Arsonist", "Skeletal Cleric"):
                if cm_name == "Raging Spirits" or max_spirit - used >= 60:
                    _try_add(cm_name)
        return chosen
    if is_spirit_minion:
        _try_add("Grim Feast")
        if max_spirit >= 220:
            _try_add("Convalescence")
        return chosen

    # Stormblast Bolts real 0.5 meta: prefer socketing Mirage Archer (Explosive Shot) as auto-Detonator when Spirit allows!
    if mlow == "stormblast bolts" and not one_button:
        if not _try_add("Projected Mirage"):
            _try_add("Mirage Archer")

    # Charge-driven 0.5 S-tier skills: Combat Frenzy ONLY triggers on Freeze, Electrocute, or Pin!
    can_proc_cf = bool(
        "cold" in tags
        or "pin" in tags
        or "freeze" in desc_low
        or "electrocute" in desc_low
    )
    if mlow in ("whirling assault", "tempest flurry"):
        if can_proc_cf:
            _try_add("Combat Frenzy")
        _try_add("Lingering Illusion")
    elif mlow == "oil barrage":
        if can_proc_cf:
            _try_add("Combat Frenzy")
        if experimental_search:
            _try_add("Lingering Illusion")
    elif mlow in ("falling thunder", "flicker strike"):
        if can_proc_cf:
            _try_add("Combat Frenzy")
    elif "totem" in tags and "conditional" in tags:
        # Charge-gated meta totems: Spell Totem can spend Power Charges (Lingering Illusion);
        # Endurance-only totems (Ancestral Warrior Totem) generate Endurance Charges via Magma Barrier / Boneshatter.
        if "power" in desc_low:
            _try_add("Lingering Illusion")
    elif mlow in ("lightning spear", "storm lance", "glacial lance", "spiral volley", "shred", "fragmentation rounds"):
        if can_proc_cf:
            _try_add("Combat Frenzy")

    # Core archetype-defining Spirit enablers before secondary defensive buffs so tight Spirit pools
    # never crowd out Withering Presence (Chaos DoT), Archmage (Spark/Lightning spells), or Eternal Rage (Bleed)!
    eff_off_low = eff_off_prof.lower()
    if ("trap" in tags or "grenade" in tags or "trap" in mlow or "grenade" in mlow) and not is_spirit_minion:
        _try_add("Scrap Collector")
    if eff_off_low == "chaos_dot" or mlow in ("essence drain", "contagion", "dark effigy"):
        _try_add("Withering Presence")
    if (mlow == "spark" or ("spell" in tags and "lightning" in tags and "attack" not in tags and "chaos" not in tags)) and ps != "hardcore":
        if _spirit_buff_compatible("Archmage", main_gem, weapon_type, offense_profile=eff_off_prof, gear=gear, has_infernal_flame=has_infernal_flame):
            if _try_add("Archmage") and not has_infernal_flame:
                # Pair Mana Remnants right behind Archmage so tight Spirit pools never starve Archmage casters of Mana sustain!
                _try_add("Mana Remnants")
    if eff_off_low == "bleed" and "attack" in tags and "minion" not in tags:
        _try_add("Eternal Rage")

    # Tri-Elemental Twister & elemental_hit attacks (incl. Whirling Assault, Tempest Flurry & Ice Strike): prioritize Trinity + Charge Regulation!
    if (
        is_ele_twister
        or (eff_off_low == "elemental_hit" and mlow in ("whirling assault", "tempest flurry", "ice strike", "oil barrage", "galvanic shards", "shockburst shards"))
        or mlow == "tempest flurry"
    ) and ps != "hardcore" and max_spirit >= 130:
        _try_add("Trinity")
        if mlow in ("whirling assault", "tempest flurry", "ice strike") and _has_charge_source(main_gem, eval_stats=None, spirit_gems=chosen):
            _try_add("Charge Regulation")

    if ps == "softcore":
        # Softcore picks its #1 verified offensive buff first, then guarantees at least 1 core
        # verified defensive/sustain layer (e.g. Wind Dancer / Ghost Dance / Convalescence) before
        # spending remaining Spirit on a 2nd offensive buff and 2nd defensive layer so high-cost
        # offensive buffs (e.g. 100-Spirit Elemental Conflux + 60-Spirit Eternal Rage) never starve
        # builds of core survivability.
        off_added = 0
        for name, _req_tags in SPIRIT_OFFENSIVE_PRIORITIES:
            if _spirit_buff_compatible(name, main_gem, weapon_type, offense_profile=eff_off_prof, gear=gear, has_infernal_flame=has_infernal_flame):
                if _try_add(name):
                    off_added += 1
                    break
        def_sc_added = 0
        def_list = SPIRIT_DEFENSIVE_PRIORITIES.get(defense_profile, SPIRIT_DEFENSIVE_PRIORITIES["life_evasion"])
        for dname in def_list:
            if not _def_allowed(dname):
                continue
            if _try_add(dname):
                def_sc_added += 1
                break
        if off_added < 2:
            for name, _req_tags in SPIRIT_OFFENSIVE_PRIORITIES:
                if _spirit_buff_compatible(name, main_gem, weapon_type, offense_profile=eff_off_prof, gear=gear, has_infernal_flame=has_infernal_flame):
                    if _try_add(name):
                        off_added += 1
                        if off_added >= 2:
                            break
        _try_add("Blink")
        for dname in def_list:
            if def_sc_added >= 2:
                break
            if not _def_allowed(dname):
                continue
            if _try_add(dname):
                def_sc_added += 1
        return chosen

    def_limit = 3 if ps == "hardcore" else 2
    def_added = 0
    for dname in SPIRIT_DEFENSIVE_PRIORITIES.get(defense_profile, SPIRIT_DEFENSIVE_PRIORITIES["life_evasion"]):
        if not _def_allowed(dname):
            continue
        if _try_add(dname):
            def_added += 1
            if def_added >= def_limit:
                break

    if is_ele_twister and ps == "hardcore":
        _try_add("Trinity")

    # 2. Fill remaining Spirit with compatible offensive heralds / buffs
    off_added = 0
    for name, _req_tags in SPIRIT_OFFENSIVE_PRIORITIES:
        if _spirit_buff_compatible(name, main_gem, weapon_type, offense_profile=eff_off_prof, gear=gear, has_infernal_flame=has_infernal_flame):
            if _try_add(name):
                off_added += 1
                if off_added >= 2 or len(chosen) >= 4:
                    break

    return chosen


def _compute_main_skill_count(
    main_gem: GemInfo,
    spirit_gems: list[GemInfo],
    estimated_spirit: int = 200,
    ascendancy_name: str = "",
    tree_version: str = "0_5",
    strict_single_hit: bool = False,
    one_button: bool = False,
) -> int:
    """Compute honest active count for Spirit-reserved Minions or patch-verified multi-hit skills.

    Spirit Minion army counts are always active (patch-agnostic, refined live via _solve_exact_minion_count).
    Patch 0.5 hardcoded multi-hit overlaps are automatically disabled when `strict_single_hit=True`
    or when running on a new PoE2 tree version (e.g. PoE2 1.0) so stale patch assumptions never leak.
    """
    tags = set(main_gem.tags)
    mlow_cnt = main_gem.name.lower()
    if mlow_cnt in ("tamed companion", "ravenous swarm"):
        # Swarm has a single buff reservation, not one reservation per insect.
        return 1
    if "minion" in tags and main_gem.spirit_cost > 0:
        reserved = sum(max(0, g.spirit_cost) for g in spirit_gems)
        avail = max(main_gem.spirit_cost, estimated_spirit - reserved)
        # Minion gem reservation scales down with gem level (~38-50 spirit each at Lv 20)
        eff_cost = max(28, int(main_gem.spirit_cost * 0.44))
        return max(1, min(14, avail // eff_cost))
    if strict_single_hit or tree_version != "0_5":
        return 1
    mlow = main_gem.name.lower()
    if one_button and mlow == "twister":
        # Without Whirling Slash combo in 1-button mode, Twister fires a single twister per cast
        return 1
    return MULTI_HIT_SKILL_COUNTS.get(mlow, 1)


_INFUSION_GENERATOR_SKILLS: frozenset[str] = frozenset({
    "living bomb",
    "frost bomb",
    "orb of storms",
    "siphon elements",
    "snap",
})

# PoE2 1.0.1 exact consumer -> consumed infusion element(s) map (game-27643583.sqlite).
_INFUSION_CONSUMER_ELEMENTS: dict[str, frozenset[str]] = {
    "spark": frozenset({"cold"}),
    "ice nova": frozenset({"cold"}),
    "frost darts": frozenset({"cold"}),
    "shard of winter": frozenset({"cold"}),
    "arohongui's bloodmoon": frozenset({"cold"}),
    "comet": frozenset({"fire"}),
    "fireball": frozenset({"fire"}),
    "ball lightning": frozenset({"fire"}),
    "incinerate": frozenset({"fire"}),
    "arc": frozenset({"lightning"}),
    "flame wall": frozenset({"lightning"}),
    "frost wall": frozenset({"lightning"}),
    "ember fusillade": frozenset({"lightning"}),
    "firestorm": frozenset({"fire", "cold", "lightning"}),
}

_INFUSION_FIXED_GENERATOR_ELEMENTS: dict[str, frozenset[str]] = {
    "frost bomb": frozenset({"cold"}),
    "living bomb": frozenset({"fire"}),
    "orb of storms": frozenset({"lightning"}),
}


def consumed_infusion_elements(gem: GemInfo | None) -> frozenset[str]:
    """Return the set of infusion elements (`fire`, `cold`, `lightning`) consumed by `gem` in PoE2 1.0.1."""
    if gem is None:
        return frozenset()
    low = (gem.name or "").strip().lower()
    if low in _INFUSION_CONSUMER_ELEMENTS:
        return _INFUSION_CONSUMER_ELEMENTS[low]
    elems: set[str] = set()
    for ss in (gem.stat_sets or ()):
        lbl = str(ss.get("label", "") or "").lower()
        if "infus" in lbl:
            for e in ("fire", "cold", "lightning"):
                if e in lbl:
                    elems.add(e)
    if not elems:
        dlow = (gem.description or "").lower()
        if "infusion" in dlow and "consume" in dlow:
            for e in ("fire", "cold", "lightning"):
                if f"{e} infusion" in dlow:
                    elems.add(e)
    return frozenset(elems)


def _has_elemental_equilibrium(
    game_data: GameData | None = None,
    nodes: list[int] | tuple[int, ...] | set[int] | None = None,
    allocated_keystones: list[str] | tuple[str, ...] | set[str] | None = None,
) -> bool:
    if any(str(k or "").strip().lower() == "elemental equilibrium" for k in (allocated_keystones or ())):
        return True
    if game_data is not None and nodes:
        nodes_map = getattr(game_data, "nodes", None) or {}
        for nid in nodes:
            nd = nodes_map.get(int(nid))
            if isinstance(nd, dict) and str(nd.get("name", "")).strip().lower() == "elemental equilibrium":
                return True
    return False


def resolve_stat_set_conditions_from_groups(
    config: dict[str, Any] | None,
    other_groups: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    spirit_gems: list[GemInfo] | tuple[GemInfo, ...] | None = None,
    one_button: bool = False,
    game_data: GameData | None = None,
    main_gem: GemInfo | None = None,
    main_supports: list[Any] | tuple[Any, ...] | None = None,
    nodes: list[int] | tuple[int, ...] | None = None,
    allocated_keystones: list[str] | tuple[str, ...] | None = None,
    for_pack: bool = False,
) -> dict[str, bool]:
    """Derive active multi-statSet payoff unlock flags strictly from earned config & witnessed utility groups."""
    cfg = config or {}
    other_gem_names: set[str] = {sg.name.strip().lower() for sg in (spirit_gems or ())}
    has_det = False
    has_stance = False
    for grp in (other_groups or ()):
        if grp.get("enabled") is False:
            continue
        lbl_low = str(grp.get("label", "")).strip().lower()
        if lbl_low.startswith(("clear", "set-2 clear")):
            continue
        for gm in (grp.get("gems") or ()):
            if gm.get("enabled") is False:
                continue
            gn = str(gm.get("name", "")).strip()
            if not gn:
                continue
            glow = gn.lower()
            other_gem_names.add(glow)
            if not one_button and game_data is not None:
                gobj = game_data.gems_by_name.get(gn)
                if is_usable_detonator(gobj) and not _spirit_hosted(grp, game_data):
                    has_det = True
                if game_data.gem_has_skill_type(gobj, "EntersReadiedStance"):
                    has_stance = True
    from .official_credit import allowed
    if has_det and main_gem is not None and game_data is not None:
        from .gas_rotation import gas_parts
        if gas_parts(game_data, main_gem) and not allowed(
            "gas_cloud_detonation", "", actor=main_gem.name, source="optimizer"
        ):
            has_det = False
    # Never unlock unthrottled 100%-infused statSets on map-clear pack specs or non-infusion main skills.
    has_infusion = False
    if not for_pack:
        main_sup_low = {
            (s if isinstance(s, str) else str(getattr(s, "name", "") or "")).strip().lower()
            for s in (main_supports or ())
        }
        has_ele_focus = bool(main_sup_low & _NO_ELE_AILMENT_SUPPORTS)
        has_ee = _has_elemental_equilibrium(game_data=game_data, nodes=nodes, allocated_keystones=allocated_keystones)
        active_gens = ({"siphon elements"} & other_gem_names) | (
            (other_gem_names & _INFUSION_GENERATOR_SKILLS) if not one_button else set()
        )
        if main_gem is not None:
            needed_elems = consumed_infusion_elements(main_gem)
            if needed_elems:
                produced: set[str] = set()
                if bool(cfg.get("conditionInfusionConsumedRecently")):
                    produced.update(needed_elems)
                for gname in active_gens:
                    if gname in _INFUSION_FIXED_GENERATOR_ELEMENTS:
                        if has_ee:
                            produced.update(("fire", "cold", "lightning"))
                        else:
                            produced.update(_INFUSION_FIXED_GENERATOR_ELEMENTS[gname])
                    elif gname in ("siphon elements", "snap"):
                        # Siphon Elements & Snap require inflicting/consuming the matching elemental ailment.
                        if not has_ele_focus:
                            if bool(cfg.get("conditionEnemyFrozen")):
                                produced.add("cold")
                            if bool(cfg.get("conditionEnemyIgnited")):
                                produced.add("fire")
                            if bool(cfg.get("conditionEnemyShocked")):
                                produced.add("lightning")
                            if has_ee and produced:
                                produced.update(("fire", "cold", "lightning"))
                if bool(produced & needed_elems) and allowed(
                    "infusion_remnant_supply_rates", "supply_rate", action=main_gem.name, source="optimizer"
                ):
                    has_infusion = True
        else:
            # Backward-compatible path when caller omits main_gem: require a valid 1.0.1 generator (no Solar Orb).
            has_infusion = (
                bool(active_gens) or bool(cfg.get("conditionInfusionConsumedRecently"))
            ) and allowed("infusion_remnant_supply_rates", "supply_rate", source="optimizer")
    has_parried = (not one_button) and ("parry" in other_gem_names)
    return {
        "has_freeze_enabler": bool(cfg.get("conditionEnemyFrozen")),
        "has_shock_enabler": bool(cfg.get("conditionEnemyShocked")),
        "has_power_charges": bool(cfg.get("usePowerCharges")),
        "has_frenzy_charges": bool(cfg.get("useFrenzyCharges")),
        "has_armour_break": bool(cfg.get("conditionEnemyArmourBroken")),
        "has_rage": float(cfg.get("multiplierRage") or 0.0) > 0.0,
        "has_bleed": bool(cfg.get("conditionEnemyBleeding")),
        "has_blood_ground": False,
        "has_parried": has_parried,
        "has_ready_stance": has_stance and bool(cfg.get("conditionUsedSkillFromReadyStanceRecently")),
        "has_poison_enabler": bool(cfg.get("conditionEnemyPoisoned")),
        "has_detonator": has_det,
        "has_grown_pustules": bool(cfg.get("pustuleDamageTaken")),
        "has_infusion": has_infusion,
    }


# The second part of these hits three to seven times as hard, but asks for more than a use. Three need a release with
# Perfect Timing, whose Explosion on a Frozen target gives Snipe a third part. The Slam of Stampede ends a whole charge.
# Each waits for its rule.
GATED_PARTS = {"snipe": "perfect_timing_release", "perfect strike": "perfect_timing_release",
               "gathering storm": "perfect_timing_release", "stampede": "own_parts_at_once"}


def engage_distance(gem: GemInfo) -> int:
    """Distance of a melee hit to the boss in tenths of a metre. Who is paid the final spike of Glacial Cascade stands
    at the end of its line, too far for Close Combat."""
    from .official_credit import allowed

    return 48 if gem.name == "Glacial Cascade" and allowed(
        "own_parts_at_once", "glacial_cascade", actor=gem.name, action=gem.name, source="optimizer") else 10


def _default_stat_set_for_gem(
    gem: GemInfo,
    offense_profile: str = "",
    has_freeze_enabler: bool = False,
    has_detonator: bool = False,
    has_power_charges: bool = False,
    has_shock_enabler: bool = False,
    has_frenzy_charges: bool = False,
    has_infusion: bool = False,
    has_armour_break: bool = False,
    has_rage: bool = False,
    has_bleed: bool = False,
    has_blood_ground: bool = False,
    has_parried: bool = False,
    has_poison_enabler: bool = False,
    has_ready_stance: bool = False,
    has_grown_pustules: bool = False,
) -> int | None:
    """Pick the primary damaging statSet index for PoE2 multi-statSet skills strictly from earned combat conditions."""
    low = gem.name.lower()
    if low in (
        "blade of night",
        "boneshatter",
        "molten forge",
        "hollow focus",
        "glacial bolt",
        "grim pillars",
        "midnight zenith",
        "lightning arrow",
        "ice shot",
    ):
        # Pin to statSet 1 so skill_profiles_v2.json never promotes conditional Ambushing/Shockwave/
        # Ice-Crystal/nearby-Beam/behind-Shards secondary parts onto solo Pinnacle boss hits.
        return 1
    if low == "frozen locus":
        return 2  # statSet 1 (Leap) deals 0 damage; statSet 2 (Crystal) is gated by requires_crystal_break.
    if low == "glacial cascade":
        from .official_credit import allowed

        if not allowed("own_parts_at_once", "glacial_cascade", actor=gem.name, action=gem.name, source="optimizer"):
            return 1  # Wave; statSet 2 ("Final Burst") is conditional & gated by `own_parts_at_once`.
    ss = gem.stat_sets or []
    if len(ss) < 2:
        return None
    labels = [(int(x.get("index", i + 1)), str(x.get("label", "")).lower()) for i, x in enumerate(ss)]
    from .combat_mechanics import requires_fire_infusion
    if requires_fire_infusion(gem):
        # Automatic selection has no witnessed per-cast supply. Direct
        # Preview probes can still explicitly select either stat set.
        return 1
    if has_ready_stance and "from ready stance" in (gem.description or "").lower():
        # A readied attack may replace the normal sequence. Blood/Sand secondary
        # effects still require their own resource and are never the primary hit.
        for idx, label in labels:
            if label.startswith("readied ") or (
                "final strike" in gem.description.lower() and label in {"drill", "final strike"}
            ):
                return idx
    if low == "falling thunder":
        # Without Power Charges it fires no projectile at all.
        return next((idx for idx, lbl in labels if ("projectile" if has_power_charges else "melee") in lbl), 1)
    if low == "oil barrage":
        if has_power_charges:
            for idx, lbl in labels:
                if "empowered" in lbl:
                    return idx
            return 3
        for idx, lbl in labels:
            if "base" in lbl:
                return idx
        return 1
    if low in ("essence drain", "vine arrow") or offense_profile == "chaos_dot":
        for idx, lbl in labels:
            if "damage over time" in lbl or "vines" in lbl or "dot" in lbl:
                return idx
    from .gas_rotation import gas_stat_sets, needs_poisoned_target
    # A Detonator alone cannot supply corpses, flask charges or a
    # prerequisite ailment for a conditional gas payoff.
    gas = gas_stat_sets(gem)
    if gas and needs_poisoned_target(gem) and not has_poison_enabler:
        return next((idx for idx, _ in labels if idx not in gas), 1)
    if gas and gem.tier > 0 and "payoff" not in gem.tags:
        return gas[1] if has_detonator and offense_profile != "poison" else gas[0]
    if low == "toxic growth":
        # A Detonator alone does NOT grow Toxic Pustules — only a verified Gas Cloud partner does!
        if has_grown_pustules:
            for idx, lbl in labels:
                if "explosion" in lbl:
                    return idx
        return 1
    if low == "cluster trap":
        for idx, lbl in labels:
            if lbl == "trap":
                return idx
    if low == "blade vortex":
        for idx, lbl in labels:
            if lbl == "blades" or "blades" in lbl:
                return idx
    if low == "conductive runes":
        for idx, lbl in labels:
            if "explosion" in lbl:
                return idx
    if low == "poisonburst arrow":
        for idx, lbl in labels:
            if "poison burst" in lbl or "burst" in lbl:
                return idx
    if low in GATED_PARTS:
        from .official_credit import allowed

        rule = GATED_PARTS[low]
        if not allowed(rule, low.replace(" ", "_"), actor=gem.name, action=gem.name, source="optimizer"):
            return 1
        return 3 if low == "snipe" and has_freeze_enabler else 2
    if low == "rapid assault":
        # Six stabs a use. The last one hits for four of the others and needs nothing. Its spearhead needs a Detonator.
        return 3 if has_detonator else 2
    if low == "stormblast bolts":
        want = "explosion" if has_detonator else "impact"
        for idx, lbl in labels:
            if want in lbl:
                return idx
        return 2 if has_detonator else 1
    if low == "shockwave totem":
        return 1  # Its slam makes Jagged Ground erupt but cannot create any.
    if low == "icestorm":
        return 1  # Base Storm; statSet 2 ("Improved Bolt") consumes Chill/Freeze without verified count limit.
    if low in ("earthquake", "stormcaller arrow", "siege cascade", "ice shards"):
        return 1  # Delayed second parts are gated (`own_second_part`); never let skill_profiles_v2 flip to statSet 2.
    if low == "explosive spear":
        return 3 if has_frenzy_charges else 1  # statSet 2 is uncharged 2.5s Explosion; statSet 3 is Frenzy-Charged.
    if low == "siege ballista":
        for idx, lbl in labels:
            if "explosion" in lbl:
                return idx
    if low in ("galvanic rounds",):
        for idx, lbl in labels:
            if "beam" in lbl:
                return idx
    if low in ("galvanic shards", "shockburst shards"):
        if has_shock_enabler:
            for idx, lbl in labels:
                if "pulse" in lbl or "beam" in lbl:
                    return idx
        return 1
    # PoB2-native profile fallback for any multi-statSet skill (strictly gated by witnessed conditions!)
    from poe2_engine.skill_profiles import get_skill_profile

    prof = get_skill_profile(None, gem)
    rec = prof.active_record(
        has_freeze_enabler=has_freeze_enabler,
        has_detonator=has_detonator,
        has_power_charges=has_power_charges,
        has_shock_enabler=has_shock_enabler,
        has_frenzy_charges=has_frenzy_charges,
        has_infusion=has_infusion,
        has_armour_break=has_armour_break,
        has_rage=has_rage,
        has_bleed=has_bleed,
        has_blood_ground=has_blood_ground,
        has_parried=has_parried,
        has_poison_enabler=has_poison_enabler,
    )
    # Non-damaging wrapper statSet 1 fallback (e.g. Elemental Sundering 'Pulse', Frozen Locus 'Crystal',
    # Rolling Slam wrapper, Spearfield wrapper) — pick the first unconditional damaging sub-part.
    if rec.stat_set == 1 and float(getattr(rec, "effective_dps", 0.0) or 0.0) <= 0.0 and len(labels) >= 2:
        from poe2_engine.skill_profiles import classify_part_condition

        wrapper_lbl = labels[0][1].strip()
        if wrapper_lbl in (low, "pulse", "crystal"):
            for pref_lbl in ("second slam", "first slam"):
                hit_idx = next((idx for idx, lbl in labels[1:] if lbl.strip() == pref_lbl), None)
                if hit_idx is not None:
                    return hit_idx
            desc_low_ss = (gem.description or "").lower()
            for idx, lbl in labels[1:]:
                if not classify_part_condition(lbl, "", desc_low_ss):
                    if any(k in lbl for k in ("explosion", "slam", "cold", "fire", "lightning", "impact", "hit", "burst")):
                        return idx
    return rec.stat_set if rec.stat_set >= 1 else 1


def _default_stage_count_for_gem(gem: GemInfo) -> int | None:
    if gem.max_stages > 1:
        return gem.max_stages
    return None


def _meta_totem_payload_gem(game_data: GameData | None, main_gem: GemInfo) -> GemInfo | None:
    if game_data is None:
        return None
    low = main_gem.name.lower()
    desc_low = (main_gem.description or "").lower()
    if low == "mortar cannon" or "grenade" in desc_low:
        for cand in ("Explosive Grenade", "Cluster Grenade", "Gas Grenade"):
            g = game_data.active_gems_by_name.get(cand) or game_data.gems_by_name.get(cand)
            if g:
                return g
    elif low == "ancestral warrior totem" or "mace" in desc_low or "slam" in desc_low:
        for cand in ("Sunder", "Rolling Slam", "Earthquake"):
            g = game_data.active_gems_by_name.get(cand) or game_data.gems_by_name.get(cand)
            if g:
                return g
    elif low == "spell totem" or "spell" in desc_low:
        from poe2_engine.data_extractor import requires_runic_ward_pool

        for cand in ("Comet", "Spark", "Arc", "Fireball", "Entangle"):
            g = game_data.active_gems_by_name.get(cand) or game_data.gems_by_name.get(cand)
            if g and not requires_runic_ward_pool(g):
                return g
    return None


def leaves_spirit_to_an_army(gem: GemInfo) -> bool:
    """Whether the number of these Minions takes no Spirit, so that an army beside them can use what is left."""
    return "minion" in gem.tags and (gem.spirit_cost == 0 or gem.name == "Ravenous Swarm")


def _solve_exact_minion_count(
    worker: PoBWorker,
    spec_template: dict[str, Any],
    max_cap: int = 16,
) -> int:
    """Measure exact per-minion Spirit reservation directly in PoB2 and return max legal count (>= 0 unreserved)."""
    s1 = dict(spec_template)
    s1["skills"] = [dict(g) for g in spec_template["skills"]]
    s1["skills"][0] = dict(s1["skills"][0])
    s1["skills"][0]["gems"] = [dict(g) for g in s1["skills"][0]["gems"]]
    s1["skills"][0]["gems"][0]["count"] = 1
    ev1 = worker.evaluate_spec(s1)
    if not ev1.ok or ev1.stats.spirit_unreserved <= 0:
        return 1
    u1 = ev1.stats.spirit_unreserved

    s2 = dict(s1)
    s2["skills"] = [dict(g) for g in s1["skills"]]
    s2["skills"][0] = dict(s2["skills"][0])
    s2["skills"][0]["gems"] = [dict(g) for g in s2["skills"][0]["gems"]]
    s2["skills"][0]["gems"][0]["count"] = 2
    ev2 = worker.evaluate_spec(s2)
    if not ev2.ok:
        return 1
    cost_each = u1 - ev2.stats.spirit_unreserved
    if cost_each <= 1.0:
        return 1
    return max(1, min(max_cap, 1 + int(u1 // cost_each)))


SNIPERS_MARK_CRIT_OFFENSE = ("", "hit_crit", "elemental_hit")
SNIPERS_MARK_MIN_UPTIME = 0.75


def _pick_mark_name(main_gem: GemInfo, offense_profile: str) -> str:
    """Seed utility sockets before gear is known. Final builds compare legal Mark and Herald pairs."""
    from poe2_engine.skill_profiles import get_skill_profile

    tags = get_skill_profile(None, main_gem).effective_element_tags(main_gem)
    op = offense_profile.strip().lower()
    if op == "bleed" or main_gem.name.lower() in ("rake", "blood hunt"):
        return "Bloodhound's Mark"
    if "lightning" in tags:
        return "Voltaic Mark"
    if "cold" in tags:
        return "Freezing Mark"
    if "dexterity" in tags and op in SNIPERS_MARK_CRIT_OFFENSE:
        return "Sniper's Mark"
    return ""


def snipers_mark_procs(crit_chance_pct: float, hits_per_sec: float) -> bool:
    """Legacy four-second crit heuristic for diagnostics only. Never funds charges."""
    return _probabilistic_uptime(crit_chance_pct, hits_per_sec, 4.0) >= SNIPERS_MARK_MIN_UPTIME


def _probabilistic_uptime(chance_pct: float, hits_per_sec: float, duration_s: float) -> float:
    """Exact steady-state proc uptime `1 - (1 - p)^(hits_per_sec * duration_s)`."""
    p = max(0.0, min(1.0, float(chance_pct) / 100.0))
    n = max(0.0, float(hits_per_sec) * float(duration_s))
    if p <= 0.0 or n <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    return 1.0 - ((1.0 - p) ** n)


def prune_unwitnessed_utility_groups(
    utility_groups: list[dict[str, Any]] | None,
    earned_cfg: dict[str, Any],
    damage_shares: dict[str, float] | None = None,
    game_data: GameData | None = None,
    has_rakiatas_flow: bool = False,
    has_infernal_flame: bool = False,
    has_blood_magic: bool = False,
    main_gem: GemInfo | None = None,
) -> list[dict[str, Any]]:
    """Prune dead conditional utility groups (e.g. Charged Staff without Power Charges, Archmage/Mana Tempest with Infernal Flame) and align curses."""
    if not utility_groups:
        return []
    out: list[dict[str, Any]] = []
    has_power = bool(earned_cfg.get("usePowerCharges"))
    main_tags = set(main_gem.tags) if main_gem is not None else set()
    is_chan_or_totem = ("channelling" in main_tags) or ("totem" in main_tags)
    target_curse_name: str | None = None
    if damage_shares and game_data is not None:
        phys_sh = float(damage_shares.get("Physical", 0.0) or 0.0)
        ele_sh = (
            float(damage_shares.get("Fire", 0.0) or 0.0)
            + float(damage_shares.get("Cold", 0.0) or 0.0)
            + float(damage_shares.get("Lightning", 0.0) or 0.0)
        )
        chaos_sh = float(damage_shares.get("Chaos", 0.0) or 0.0)
        if ele_sh < 0.10 and phys_sh < 0.25 and chaos_sh >= 0.55 and "Despair" in game_data.gems_by_name:
            target_curse_name = "Despair"
        elif phys_sh < 0.20 and ele_sh >= 0.55 and not has_rakiatas_flow and "Elemental Weakness" in game_data.gems_by_name:
            target_curse_name = "Elemental Weakness"
        elif ele_sh < 0.10 and chaos_sh < 0.15 and phys_sh >= 0.55 and "Vulnerability" in game_data.gems_by_name:
            target_curse_name = "Vulnerability"
    offensive_curses = {"elemental weakness", "vulnerability", "despair", "flammability", "hypothermia", "conductivity"}
    for grp in utility_groups:
        gems = grp.get("gems") or []
        if not gems:
            continue
        g0_low = str(gems[0].get("name", "")).strip().lower()
        if g0_low == "charged staff" and not has_power:
            continue
        if g0_low == "archmage" and (has_infernal_flame or is_chan_or_totem):
            continue
        if g0_low in ("mana remnants", "mana tempest") and has_infernal_flame:
            continue
        if g0_low == "mana remnants" and has_blood_magic:
            continue
        if g0_low == "mana tempest" and "totem" in main_tags:
            continue
        if (has_infernal_flame or has_blood_magic) and len(gems) > 1:
            cleaned_gems = [
                g for idx_g, g in enumerate(gems)
                if idx_g == 0 or not str(g.get("name", "")).strip().lower().startswith(("clarity ", "mysticism "))
            ]
            if len(cleaned_gems) != len(gems):
                grp = {**grp, "gems": cleaned_gems}
                gems = cleaned_gems
        if (
            target_curse_name is not None
            and g0_low in offensive_curses
            and g0_low != target_curse_name.lower()
            and game_data is not None
        ):
            c_gem = game_data.gems_by_name[target_curse_name]
            new_grp = dict(grp)
            new_gems = [dict(g) for g in gems]
            new_gems[0] = {
                "id": c_gem.id,
                "name": c_gem.name,
                "level": int(gems[0].get("level", 20)),
                "quality": int(gems[0].get("quality", 0)),
            }
            new_grp["label"] = f"Curse ({c_gem.name})"
            new_grp["gems"] = new_gems
            out.append(new_grp)
            continue
        out.append(grp)
    return out


# Mean stacks of Withering Presence in a minute, for estimates without group data. The verifier measures every build.
WITHER_ESTIMATE = 3


def infer_earned_config(
    base_config: dict[str, Any],
    main_gem: GemInfo,
    spirit_gems: list[GemInfo],
    utility_groups: list[dict[str, Any]] | None = None,
    eval_stats: Any = None,
    main_count: int = 1,
    campaign_mode: bool = False,
    one_button: bool = False,
    combo_pair: ComboPair | None = None,
    supports: list[GemInfo] | list[str] | None = None,
    gear: GearPlan | None = None,
    group_witnesses: list[Any] | None = None,
) -> dict[str, Any]:
    """Build an honest PoB2 config enabling ONLY mechanics the build's equipped kit provably generates.

    Zero fake padding & zero sticky latches: never carries stale condition* flags across gear/keystone swaps!
    """
    cfg = {
        k: v
        for k, v in (base_config or HONEST_BOSS_CONFIG).items()
        if k in ("enemyIsBoss", "enemyLevel", "enemyPhysicalReduction")
    }
    cfg.setdefault("enemyIsBoss", "Pinnacle")
    cfg.setdefault("enemyLevel", 82)
    # breach_flame_uptime is unverified. Preview assumes ten if the XML omits this value.
    cfg["purpleFlameStacks"] = 0
    if campaign_mode:
        return cfg

    tags = set(main_gem.tags)
    from .armour_cycle import sustained_minion_break
    from .boss_states import GemsOnly, armour_stays_broken, boss_in_presence, boss_states, distance_for_presence

    # The player's capability flag cannot witness a summoned actor's hits,
    # boss armour threshold, or a consuming link's reapplication cycle.
    # (Assigned below after support_names and skill_flags are populated.)
    mname = main_gem.name.lower()
    equipped_names: set[str] = {mname}
    for sg in spirit_gems:
        equipped_names.add(sg.name.lower())
    for grp in (utility_groups or []):
        # The evaluated active_buffs below carries eligible aura payloads.
        # Socketed names alone would re-enable an inactive weapon-set curse.
        lead_low = str((grp.get("gems") or [{}])[0].get("name") or "").strip().lower()
        if lead_low == "blasphemy":
            continue
        if grp.get("enabled") is False:
            continue
        if lead_low == "demon magus":
            from .official_credit import allowed as _oc_allowed
            if not _oc_allowed("demon_magus_casts_socketed_spells", "", actor="Demon Magus", source="optimizer"):
                equipped_names.add("demon magus")
                continue
        for g in grp.get("gems", []):
            if g.get("enabled") is False:
                continue
            equipped_names.add(str(g.get("name", "")).lower())
    if eval_stats:
        for b in (getattr(eval_stats, "active_buffs", None) or ()):
            equipped_names.add(str(b).lower())

    support_names: set[str] = set()
    for s in (supports or ()):
        support_names.add((s.name if hasattr(s, "name") else str(s)).lower())

    if supports is not None:
        main_has_ele_focus = bool(support_names & _NO_ELE_AILMENT_SUPPORTS)
        main_has_brutality = any("brutality" in sn for sn in support_names)
    else:
        main_has_ele_focus = (
            bool(equipped_names & _NO_ELE_AILMENT_SUPPORTS)
            and (
                "elemental expression" not in equipped_names
                or (
                    eval_stats is not None
                    and float(getattr(eval_stats, "shock_chance", 0.0) or 0.0) <= 0.0
                    and float(getattr(eval_stats, "ignite_chance", 0.0) or 0.0) <= 0.0
                )
            )
        )
        main_has_brutality = (
            "brutality iii" in equipped_names
            or "pure brutality" in equipped_names
            or ("brutality" in equipped_names and "herald of blood" not in equipped_names)
        )

    skill_flags = dict(getattr(eval_stats, "skill_flags", None) or {}) if eval_stats is not None else {}
    main_consumes_break = (
        "exploit weakness" in support_names
        or "armour implosion" in support_names
        or mname == "leap slam"
        or any(
            getattr(gw, "index", 0) == 1 and getattr(gw, "consumes_armour_break", False)
            for gw in (group_witnesses or ())
        )
    )
    can_credit_break = (
        "minion" not in tags
        and not skill_flags.get("fakeHit")
        and not main_consumes_break
        and bool(getattr(eval_stats, "can_armour_break", False))
    )

    # 1. Skill-specific earned stages / combo / minion presence / realistic ranged distance & Close Range
    is_close_or_merging = (
        "melee" in tags
        or "merging" in tags
        or bool(skill_flags.get("melee"))
        or bool(skill_flags.get("merging"))
    )
    if is_close_or_merging:
        cfg["enemyDistance"] = engage_distance(main_gem)
        cfg["conditionAtCloseRange"] = cfg["enemyDistance"] == 10
    elif "projectile" in tags or "grenade" in tags or bool(skill_flags.get("projectile")):
        cfg.setdefault("enemyDistance", 35)
    if eval_stats:
        distance_for_presence(cfg, main_gem, eval_stats)
    if "sigil of power" in equipped_names:
        cfg["sigilOfPowerStages"] = 3
    if not one_button and "whirling slash" in equipped_names:
        cfg["whirlwindStages"] = 3
        cfg["conditionHitMeleeRecently"] = True
    has_culmination = any("culmination" in n for n in (support_names | equipped_names))
    if not one_button and (mname in ("whirling assault", "tempest flurry", "tempest bell") or has_culmination):
        cfg["multiplierCombo"] = 6
    from .official_credit import allowed as _burgeon_allowed
    has_burgeon = any("burgeon" in n for n in (support_names | equipped_names))
    if (
        "channelling" in tags
        and "sustained" not in tags
        and mname != "oil barrage"
        and (has_burgeon or main_gem.max_stages > 1 or mname in ("plasma blast", "supercharged slam"))
        and _burgeon_allowed("burgeon_channel_seconds", "whole_seconds", actor=main_gem.name, source="optimizer")
    ):
        cfg["multiplierChannelling"] = 3
    else:
        cfg.pop("multiplierChannelling", None)
    if "minion" in tags and main_count > 1:
        cfg["multiplierMinionsInPresence"] = main_count

    # 1b. Earned PoB2 flags from the resolved Producer -> Consumer combo partner (only when socketed!)
    if not one_button and combo_pair is not None and combo_pair.partner_skill.lower() in equipped_names:
        partner_low = combo_pair.partner_skill.lower()
        partner_blocked_ele = any(
            grp.get("enabled") is not False
            and any(str(g.get("name", "")).strip().lower() == partner_low for g in (grp.get("gems") or ()) if g.get("enabled") is not False)
            and any(str(g.get("name", "")).strip().lower() in _NO_ELE_AILMENT_SUPPORTS for g in (grp.get("gems") or ()) if g.get("enabled") is not False)
            for grp in (utility_groups or ())
        )
        for k, v in combo_pair.earned_config.items():
            # Elemental & charge conditions must pass live equipment/PoB2 witness checks below (never bypass The Three Dragons!)
            if k in (
                "conditionEnemyFrozen",
                "conditionFrozenEnemyRecently",
                "conditionEnemyChilled",
                "conditionEnemyShocked",
                "conditionEnemyIgnited",
                "conditionEnemyHeavyStunned",
                "useFrenzyCharges",
                "usePowerCharges",
            ):
                continue
            if partner_blocked_ele and k in ("conditionEnemyShocked", "conditionEnemyChilled", "conditionEnemyFrozen", "conditionEnemyIgnited"):
                continue
            cfg[k] = v

    # 1c. Trinity Resonance & Elemental Twister ground/buff enablers
    is_ele_twister = _is_elemental_twister(main_gem, gear=gear, equipped_names=equipped_names)
    is_ele_build = (
        bool(tags & {"fire", "cold", "lightning"})
        or is_ele_twister
        or (gear is not None and getattr(gear, "offense_profile", "").lower() == "elemental_hit")
        or (
            eval_stats is not None
            and (
                float(getattr(eval_stats, "shock_chance", 0.0) or 0.0) > 0.0
                or float(getattr(eval_stats, "ignite_chance", 0.0) or 0.0) > 0.0
                or float(getattr(eval_stats, "freeze_buildup_avg", 0.0) or 0.0) > 0.0
            )
        )
    )
    if "trinity" in equipped_names and is_ele_build and not main_has_brutality:
        from .combat_mechanics import paid_affinity
        from .official_credit import allowed as _trinity_allowed
        is_proxy_or_fake = bool(tags & {"totem", "trap", "minion"}) or mname == "flame wall"
        if is_proxy_or_fake:
            cfg["configResonanceCount"] = 0
        elif eval_stats is not None:
            cfg["configResonanceCount"] = paid_affinity(eval_stats)
        elif _trinity_allowed("trinity_affinity_balance", "one_element_full", actor="Trinity", source="optimizer"):
            # Without numbers yet the search assumes what most builds may count. The final price asks again.
            cfg["configResonanceCount"] = 90

    if mname == "twister" and not one_button and "whirling slash" in equipped_names and not main_has_brutality:
        weapon_text = ""
        items_text = ""
        if gear is not None:
            weapon_text = " ".join(
                str(it.get("raw", "")) for it in (gear.items or ()) if it.get("slot") in ("Weapon 1", "Weapon 2")
            ).lower()
            items_text = " ".join(str(it.get("raw", "")) for it in (gear.items or ())).lower()
        has_trinity = "trinity" in equipped_names
        has_painters = "painter's servant" in items_text
        has_tw_fire = (
            "herald of ash" in equipped_names
            or "flame wall" in equipped_names
            or "purity of fire" in equipped_names
            or has_trinity
            or has_painters
            or "to fire damage" in weapon_text
            or "sacred flame" in items_text
            or "guiding palm of the heart" in items_text
        )
        has_tw_cold = (
            "ice-tipped arrows" in equipped_names
            or "herald of ice" in equipped_names
            or "purity of ice" in equipped_names
            or has_trinity
            or has_painters
            or "to cold damage" in weapon_text
            or "guiding palm of the eye" in items_text
        )
        has_tw_light = (
            "herald of thunder" in equipped_names
            or has_trinity
            or has_painters
            or "to lightning damage" in weapon_text
            or "skysliver" in items_text
            or "guiding palm of the eye" in items_text
        )
        if has_tw_fire:
            cfg["twisterFire"] = True
        if has_tw_cold:
            cfg["twisterCold"] = True
        if has_tw_light:
            cfg["twisterLightning"] = True

    # 2. Earned Ailments (probabilistic steady-state uptime >= 70% OR real non-main skill source!)
    # NEVER enable Elemental Ailments from the main skill when Elemental Focus is linked!
    # NEVER count a secondary skill (Lightning Rod, Orb of Storms, etc.) as an ailment enabler when
    # that secondary socket group ITSELF has Elemental Focus / Elemental Armament III linked!
    # Also NEVER treat Voltaic Mark as an unconditional Shock grantor (applies Electrocution buildup in PoE2 0.5).
    non_main_shock = (not one_button) and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_SHOCK_ENABLERS)
    # A reactive reservation alone cannot establish that the boss was hit or chilled.
    non_main_chill = not one_button and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_CHILL_ENABLERS)
    non_main_ignite = (not one_button) and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_IGNITE_ENABLERS)

    hit_speed = max(0.25, float(getattr(eval_stats, "speed", 0.0) or 1.5)) if eval_stats else 1.5
    if eval_stats and group_witnesses:
        from .rotation_optimizer import burgeon_seconds, release_period
        release = release_period(main_gem, next((g for g in group_witnesses if g.index == 1), None), eval_stats.speed)
        hit_speed = 1 / release if release else hit_speed  # one hit per release, not per stage
        channelled = burgeon_seconds(support_names | equipped_names, release)
        if channelled is not None and _burgeon_allowed(
            "burgeon_channel_seconds", "whole_seconds", actor=main_gem.name, source="optimizer"
        ):
            cfg["multiplierChannelling"] = channelled
        else:
            cfg.pop("multiplierChannelling", None)
    shock_up = _probabilistic_uptime(getattr(eval_stats, "shock_chance", 0.0), hit_speed, 8.0) if eval_stats else 0.0
    ignite_up = _probabilistic_uptime(getattr(eval_stats, "ignite_chance", 0.0), hit_speed, 4.0) if eval_stats else 0.0
    bleed_up = _probabilistic_uptime(getattr(eval_stats, "bleed_chance", 0.0), hit_speed, 5.0) if eval_stats else 0.0
    poison_up = _probabilistic_uptime(getattr(eval_stats, "poison_chance", 0.0), hit_speed, 4.0) if eval_stats else 0.0

    if non_main_shock or (not main_has_ele_focus and (shock_up >= 0.70 or ("lightning" in tags and not eval_stats and not _is_meta_trigger(main_gem)))):
        cfg["conditionEnemyShocked"] = True
    elif main_has_ele_focus:
        cfg.pop("conditionEnemyShocked", None)
        cfg.pop("ShockStacks", None)

    if non_main_chill or (
        not main_has_ele_focus
        and (
            ("cold" in tags and not _is_meta_trigger(main_gem))
            or (eval_stats is not None and float(getattr(eval_stats, "freeze_buildup_avg", 0.0) or 0.0) >= 5.0)
        )
    ):
        cfg["conditionEnemyChilled"] = True
    elif main_has_ele_focus:
        cfg.pop("conditionEnemyChilled", None)
        cfg.pop("conditionEnemyFrozen", None)
        cfg.pop("conditionFrozenEnemyRecently", None)

    items_raw_low = " ".join(
        str(it.get("raw", "")) for it in (getattr(gear, "items", None) or ())
    ).lower()
    cold_cannot_freeze = bool(eval_stats and getattr(eval_stats, "cold_cannot_freeze", False)) or (
        "cold damage from hits contributes to flammability" in items_raw_low
    )
    cannot_freeze_all = bool(eval_stats and getattr(eval_stats, "cannot_freeze", False))
    cannot_shock_all = bool(eval_stats and getattr(eval_stats, "cannot_shock", False))
    cannot_ignite_all = bool(eval_stats and getattr(eval_stats, "cannot_ignite", False))
    main_has_biting_frost = any("biting frost" in sn for sn in support_names)

    from .combat_mechanics import freeze_uptime, stays_frozen
    contact = "withering presence" in equipped_names and boss_in_presence(main_gem, eval_stats)
    cfg.pop("multiplierWitheredStackCount", None)
    if contact:
        cfg["multiplierWitheredStackCount"] = WITHER_ESTIMATE
    frozen_recently_earned = False
    if group_witnesses is not None and eval_stats is not None:
        from poe2_engine.verifier import boss_witnesses, compute_freeze_duty_cycle, has_sustained_shock, periodic_wither

        active = boss_witnesses(list(group_witnesses), one_button)
        if contact:  # The aura is a reservation, which the witnesses of the fight leave out.
            cfg["multiplierWitheredStackCount"] = int(periodic_wither(list(group_witnesses)))
        freeze_dc = compute_freeze_duty_cycle(
            main_gem, list(support_names), eval_stats, active, one_button=one_button
        )
        if has_sustained_shock(eval_stats, active):
            cfg["conditionEnemyShocked"] = True
        else:
            cfg.pop("conditionEnemyShocked", None)
            cfg.pop("ShockStacks", None)
        # A main-link restriction (e.g. Elemental Focus) does not disable a measured
        # independent primer. Global restrictions already zero that group's buildup.
        can_freeze_boss = freeze_dc.can_freeze_pinnacle and (
            not cannot_freeze_all or freeze_dc.primer_group_index > 1
        )
        boss_stays_frozen = can_freeze_boss and stays_frozen(eval_stats, freeze_dc)
        frozen_recently_earned = bool(
            boss_stays_frozen
            and not freeze_dc.is_consume_payoff
            and not getattr(eval_stats, "consumes_freeze", False)
            and freeze_uptime(freeze_dc.primer_buildup_rate_pct_per_sec) >= 0.70
        )
    else:
        # A skill tag or socketed utility is not evidence of sustained Pinnacle Shock.
        # Only a measured main hit can establish it before the group probe is ready.
        if not campaign_mode and str(cfg.get("enemyIsBoss", "Pinnacle")).lower() != "none":
            if main_has_ele_focus or shock_up < 0.70:
                cfg.pop("conditionEnemyShocked", None)
                cfg.pop("ShockStacks", None)
        non_main_freeze = (
            str(cfg.get("enemyIsBoss", "Pinnacle")).lower() == "none"
            and not one_button
            and not cannot_freeze_all
            and not cold_cannot_freeze
            and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_FREEZE_ENABLERS)
        )
        main_overlap = (
            max(1.0, float(getattr(eval_stats, "projectile_count", 1.0) or 1.0))
            if skill_flags.get("merging")
            else 1.0
        )
        main_fb_rate = (
            float(getattr(eval_stats, "freeze_buildup_avg", 0.0) or 0.0) * main_overlap * hit_speed
            if eval_stats is not None
            else 0.0
        )
        main_can_freeze = (
            not main_has_ele_focus
            and not main_has_biting_frost
            and not cannot_freeze_all
            and main_fb_rate >= 5.0
        )
        can_freeze_boss = non_main_freeze or main_can_freeze
        boss_stays_frozen = can_freeze_boss and (
            str(cfg.get("enemyIsBoss", "Pinnacle")).lower() == "none"
            or stays_frozen(eval_stats, SimpleNamespace(
                can_freeze_pinnacle=True, is_consume_payoff=False, primer_buildup_rate_pct_per_sec=main_fb_rate)))
        frozen_recently_earned = bool(
            boss_stays_frozen
            and not main_has_biting_frost
            and not getattr(eval_stats, "consumes_freeze", False)
            and (
                str(cfg.get("enemyIsBoss", "Pinnacle")).lower() == "none"
                or freeze_uptime(main_fb_rate) >= 0.70
            )
        )

    if can_freeze_boss:
        cfg["conditionEnemyChilled"] = True
    if boss_stays_frozen:
        cfg["conditionEnemyFrozen"] = True
        if frozen_recently_earned:
            cfg["conditionFrozenEnemyRecently"] = True
        else:
            cfg.pop("conditionFrozenEnemyRecently", None)
    else:
        cfg.pop("conditionEnemyFrozen", None)
        cfg.pop("conditionFrozenEnemyRecently", None)
        if cold_cannot_freeze or (main_has_ele_focus and not non_main_chill):
            cfg.pop("conditionEnemyChilled", None)

    if cannot_shock_all:
        cfg.pop("conditionEnemyShocked", None)
        cfg.pop("ShockStacks", None)
    main_has_no_ignite = any(_support_blocks_ignite(sn) for sn in support_names)
    if cannot_ignite_all:
        cfg.pop("conditionEnemyIgnited", None)
    elif non_main_ignite or (
        not main_has_ele_focus
        and not main_has_no_ignite
        and (ignite_up >= 0.70 or ("fire" in tags and not eval_stats))
    ):
        cfg["conditionEnemyIgnited"] = True
    elif main_has_ele_focus or main_has_no_ignite:
        cfg.pop("conditionEnemyIgnited", None)

    if bleed_up >= 0.70:
        cfg["conditionEnemyBleeding"] = True
        if getattr(eval_stats, "can_aggravate_bleed", False):
            cfg["conditionBleedAggravated"] = True
    if poison_up >= 0.70:
        cfg["conditionEnemyPoisoned"] = True
    # Only the verifier has witnessed pulse intervals and durations.
    if (can_credit_break and armour_stays_broken(group_witnesses or ())) or sustained_minion_break(
            main_gem, eval_stats, group_witnesses):
        cfg["conditionEnemyArmourBroken"] = True
    from .spell_delivery import above_ninety_mana
    if above_ninety_mana(eval_stats, tags, supports, group_witnesses, utility_groups):
        cfg["conditionAbove90Mana"] = True

    # 3. Earned Charges & Rage (only when a real generator is socketed or PoB2 flag is set; respects Resonance keystone!)
    has_resonance = bool(eval_stats and getattr(eval_stats, "resonance_keystone", False))
    main_desc_low = (main_gem.description or "").lower()
    # Combat Frenzy explicitly requires Freezing, Electrocuting, or Pinning the enemy!
    can_freeze = bool(cfg.get("conditionEnemyFrozen"))
    can_electrocute = (
        "electrocute" in main_desc_low
        or any("electrocute" in n for n in equipped_names)
        or bool(eval_stats and float(getattr(eval_stats, "electrocute_buildup_avg", 0.0) or 0.0) >= 5.0)
    )
    can_pin = (
        "pin" in tags
        or any(n == "pin" or n.startswith("pin ") or "pinning" in n for n in equipped_names)
        or bool(eval_stats and float(getattr(eval_stats, "pin_buildup_avg", 0.0) or 0.0) >= 5.0)
    )
    from .official_credit import allowed as _credit_allowed
    can_proc_combat_frenzy = (
        "combat frenzy" in equipped_names
        and (can_freeze or can_electrocute or can_pin)
        and _credit_allowed(
            "combat_frenzy_supply", "charged_share",
            actor="Combat Frenzy", action=main_gem.name, source="optimizer",
        )
    )
    # snipers_mark_activation_reward has no witnessed sustained charge budget.
    # Preserve Mark discovery and Charged Mark activation independently.
    # Engage consumes Parried to grant charges. Its follow-up cannot also
    # count the consumed debuff as a permanent damage multiplier.
    gen_frenzy = can_proc_combat_frenzy
    if mname == "eviscerate":
        # Eviscerate needs a charge to start and cannot generate one during use; Buckler Parry supply is unverified.
        from .charge_cycle import independent_source
        has_indep = bool(group_witnesses and independent_source(group_witnesses))
        has_buckler_parry = (
            not one_button
            and "engage" in equipped_names
            and getattr(eval_stats, "can_parry", False)
            and _credit_allowed("eviscerate_frenzy_supply", "", actor="Engage", action="Eviscerate", source="optimizer")
        )
        gen_frenzy = (not one_button and has_indep) or has_buckler_parry
    # Profane Ritual requires corpses (Sacrifice + Undead Minions is unverified and earns 0 official Power Charge credit).
    from .charge_cycle import takes_found_power
    from .combat_mechanics import illusion_charges
    w1_opt_low = str(
        (getattr(eval_stats, "equipped_weapon1_type", "") if eval_stats is not None else "")
        or (getattr(gear, "weapon_type", "") if gear is not None else "")
    ).strip().lower()
    has_qstaff_opt = (not w1_opt_low) or ("quarterstaff" in w1_opt_low)
    allow_power_opt = _credit_allowed(
        "comet_charged_payoffs", "", actor="PowerCharges", action=main_gem.name, source="optimizer",
    )
    gen_power = (
        (illusion_charges(equipped_names) and allow_power_opt)
        or (
            "siphoning strike" in equipped_names
            and bool(cfg.get("conditionEnemyShocked"))
            and has_qstaff_opt
            and allow_power_opt
        )
        or (
            "profane ritual" in equipped_names
            and "sacrifice" in equipped_names
            and _credit_allowed("corpse_skills_need_corpses", "", actor="Sacrifice", action="Profane Ritual", source="optimizer")
        )
    )
    # Per-swing / per-use Power Charge consumers (including Lich Price of Power, Spell Totem, Charge Regulation,
    # Flame Breath, Pinnacle of Power, Hollow Form, Potential, etc.) cannot claim permanent max-Power-Charge uptime!
    consumes_power_every_use = takes_found_power(None, main_gem, supports or (), eval_stats, equipped_names)
    consumes_frenzy_every_use = mname != "eviscerate" and bool(
        re.search(r"\bconsumes? (?:a |all |your )?frenzy charges?\b", main_desc_low))
    if has_resonance:
        if gen_frenzy and not consumes_power_every_use:
            cfg["usePowerCharges"] = True
        if gen_power:
            cfg["useEnduranceCharges"] = True
    else:
        if gen_frenzy and not consumes_frenzy_every_use:
            cfg["useFrenzyCharges"] = True
        if gen_power and not consumes_power_every_use:
            cfg["usePowerCharges"] = True
    if consumes_power_every_use:
        cfg.pop("usePowerCharges", None)
    if consumes_frenzy_every_use:
        cfg.pop("useFrenzyCharges", None)
    from .rage_pricing import snapshot_stacks
    stacks = snapshot_stacks(main_gem, eval_stats, group_witnesses, one_button=one_button)
    if stacks:
        cfg["multiplierRage"] = stacks
    from .minion_rage import minion_ramp_stacks
    minion_stacks = minion_ramp_stacks(main_gem, eval_stats)
    if minion_stacks:
        cfg["multiplierMinionRage"] = minion_stacks

    # 3b. Capability-driven PoB2 ConfigOptions.lua combat states (Crossbows, Traps, Totems, Companions,
    #     Exposures, Crit Weakness, Corrosion, Curses/Marks/Warcries, Leech, Impale, Flame Wall, Rising Tempest)
    is_xbow = bool(skill_flags.get("crossbow")) or "ammunition" in tags or (
        eval_stats is not None and float(getattr(eval_stats, "reload_time", 0.0) or 0.0) > 0.0
    )
    if is_xbow:
        cfg["conditionReloadedRecently"] = True

    if bool(skill_flags.get("trap")) or "trap" in tags:
        cfg["TriggeredTrapsRecently"] = True
        cfg["conditionThrownTrapOrMineRecently"] = True
        cfg["multiplierTrapTriggeredRecently"] = min(8, max(1, int(round(3.0 * hit_speed))))

    from .totem_placement import has_paid_totem
    if has_paid_totem(
        main_gem, eval_stats, equipped_names,
        skill_flags=skill_flags, group_witnesses=group_witnesses,
    ):
        cfg["conditionHaveTotem"] = True
        cfg["conditionSummonedTotemRecently"] = True

    if (eval_stats and getattr(eval_stats, "have_companion", False)) or any(
        k in equipped_names for k in ("tamed companion", "summon squire")
    ):
        cfg["companionInPresence"] = True

    _curse_set = {
        "despair", "conductivity", "flammability", "hypothermia",
        "vulnerability", "enfeeble", "temporal chains", "elemental weakness",
    }
    if (
        (equipped_names & _curse_set)
        and not (eval_stats and getattr(eval_stats, "cannot_apply_curses", False))
        and "rakiata's flow" not in support_names
    ):
        _has_blasphemy_curse = "blasphemy" in equipped_names or bool(
            eval_stats and getattr(eval_stats, "blasphemy_curses", None)
        )
        if _has_blasphemy_curse or _credit_allowed(
            "manual_curse_boss_uptime", "uptime", actor="Curse", source="optimizer"
        ):
            cfg["conditionEnemyCursed"] = True
            cfg["conditionCursedEnemyRecently"] = True
    from .verifier import has_manual_recent_mark
    if has_manual_recent_mark(utility_groups, group_witnesses, one_button=one_button):
        cfg["conditionCastMarkRecently"] = True
    if bool(skill_flags.get("warcry")) or "warcry" in tags or any(n.endswith(" cry") for n in equipped_names):
        cfg["conditionUsedWarcryRecently"] = True
        cfg["conditionUsedWarcryInPast8Seconds"] = True

    if "flame wall" in equipped_names and ("projectile" in tags or bool(skill_flags.get("projectile"))):
        cfg["flameWallAddedDamage"] = True

    if "rising tempest" in (support_names | equipped_names):
        if any(any(w in n for w in ("fire", "flame", "ember", "solar", "volcano", "incinerate", "ash")) for n in equipped_names - {mname}):
            cfg["risingTempestFire"] = True
        if any(any(w in n for w in ("cold", "frost", "ice", "glacial", "permafrost", "arctic", "freezing")) for n in equipped_names - {mname}):
            cfg["risingTempestCold"] = True
        if any(any(w in n for w in ("lightning", "thunder", "storm", "shock", "orb of storms", "voltaic", "galvanic")) for n in equipped_names - {mname}):
            cfg["risingTempestLightning"] = True

    if eval_stats:
        if getattr(eval_stats, "can_corrode", False):
            cfg["multiplierCorrosionStackCount"] = 4
        if "scavenged plating" in equipped_names and can_credit_break:
            cfg["scavengedPlatingStacks"] = 10
        if float(getattr(eval_stats, "life_leech_rate", 0.0) or 0.0) > 0.0:
            cfg["conditionLeeching"] = True
            cfg["conditionLeechingLife"] = True
        if float(getattr(eval_stats, "mana_leech_rate", 0.0) or 0.0) > 0.0 and float(getattr(eval_stats, "mana", 0.0) or 0.0) > 0.0:
            cfg["conditionLeeching"] = True
            cfg["conditionLeechingMana"] = True
        if float(getattr(eval_stats, "es_leech_rate", 0.0) or 0.0) > 0.0:
            cfg["conditionLeeching"] = True
            cfg["conditionLeechingEnergyShield"] = True
        if getattr(eval_stats, "can_impale", False):
            cfg["conditionImpaledRecently"] = True
        if getattr(eval_stats, "can_blind", False):
            cfg["conditionEnemyBlinded"] = True
        if getattr(eval_stats, "can_maim", False):
            cfg["conditionEnemyMaimed"] = True
        if getattr(eval_stats, "can_intimidate", False):
            cfg["conditionEnemyIntimidated"] = True
        from .official_credit import allowed as _pin_allowed
        if float(getattr(eval_stats, "pin_buildup_avg", 0.0) or 0.0) >= 15.0 and _pin_allowed(
            "pin_and_pacify", "boss_uptime", actor=main_gem.name, source="optimizer",
        ):
            cfg["conditionEnemyPinned"] = True
            cfg["conditionPinnedEnemyRecently"] = True
        if (
            float(getattr(eval_stats, "energy_shield", 0.0) or 0.0) >= 200.0
            and (
                float(getattr(eval_stats, "es_regen", 0.0) or 0.0)
                + float(getattr(eval_stats, "es_leech_rate", 0.0) or 0.0)
                + float(getattr(eval_stats, "es_recharge_rate", 0.0) or 0.0)
            ) > 0.0
        ):
            cfg["conditionHaveEnergyShield"] = True

    # 4. Earned Crit Recently using exact steady-state probability 1 - (1 - crit)^(4s * speed) >= 0.75
    if eval_stats:
        crit_up = _probabilistic_uptime(getattr(eval_stats, "crit_chance", 0.0), hit_speed, 4.0)
        if crit_up >= 0.75:
            cfg["conditionCritRecently"] = True

        # 5. Earned Ascendancy Notable Configs (STRICTLY gated on live allocated ascendancy notables!)
        asc_notables = {str(x).lower() for x in (getattr(eval_stats, "allocated_asc_notables", None) or [])}
        # Trials of partners bring no witnesses. The names still say that an Exposure support may be the source of the flag.
        from poe2_engine.verifier import boss_witnesses as _boss_wits_opt
        _filtered_boss_wits = _boss_wits_opt(list(group_witnesses), one_button) if group_witnesses else ()
        boss_states(cfg, main_gem, eval_stats, _filtered_boss_wits, hit_speed, group_witnesses or (GemsOnly(equipped_names | support_names),))
        if "refracted infusion" in asc_notables and bool(
            equipped_names & {"frost bomb", "orb of storms", "siphon elements", "living bomb", "frost wall", "snap"}
        ):
            cfg["conditionInfusionConsumedRecently"] = True
        from .boss_states import shield_wall_shatter_allowed
        if not one_button and mname == "shield wall":
            active_wits = [
                gw for gw in (group_witnesses or ())
                if getattr(gw, "index", 0) != 1
                and getattr(gw, "enabled", True) is not False
                and float(getattr(gw, "speed", 0.0) or 0.0) > 0.0
                and not getattr(gw, "disable_reason", "")
            ]
            if group_witnesses:
                shatter_ok = any(
                    shield_wall_shatter_allowed(gw.gem_name, getattr(gw, "gems", ()), source="optimizer")
                    for gw in active_wits
                )
            else:
                shatter_candidates = [n for n in equipped_names if n != mname and n != "forge hammer"]
                if combo_pair is not None and combo_pair.mechanic in ("wall_shatter", "warcry_shatter"):
                    cp_name = str(getattr(combo_pair, "partner_skill", "") or "")
                    if cp_name:
                        shatter_candidates.append(cp_name)
                shatter_ok = any(shield_wall_shatter_allowed(cn, (), source="optimizer") for cn in shatter_candidates)
            if shatter_ok:
                cfg["conditionShieldWallSlammed"] = True
        if mname == "incendiary shot":
            from .official_credit import cautious_rate as _is_cautious_rate

            proj_n = float(getattr(eval_stats, "projectile_count", 10.0) or 10.0)
            if _credit_allowed("overlap_single_ignite", "merged_hit", actor=main_gem.name, source="optimizer"):
                cfg["incendiaryShotFragmentsHit"] = max(
                    1, int(round(float(_is_cautious_rate("overlap_single_ignite")) * proj_n))
                )
            else:
                cfg["incendiaryShotFragmentsHit"] = 1

    if any(n in equipped_names for n in ("inexorable critical", "inexorable critical i", "inexorable critical ii")):
        cfg["SecondsSinceInevitableCrit"] = max(1, int(round(1.0 / hit_speed)))

    from .combat_mechanics import restrict_unproven_config
    restrict_unproven_config(cfg, main_gem)
    return cfg


def has_free_skill_slot(spec: dict[str, Any] | None) -> bool:
    """PoE2 has nine skill slots, and one more per Unset Ring. Skills of the ascendancy or of an item need none."""
    used = sum(1 for g in (spec or {}).get("skills") or ()
               if g.get("gems") and g.get("enabled", True) and not (g.get("grantSlot") or g.get("grantNode"))
               and not str(g.get("label") or "").startswith(("Mirage Deadeye", "Called Shots", "Ascendancy (")))
    return used < 9 + sum("unset ring" in str(i.get("raw", "")).lower() for i in (spec or {}).get("items") or ())


_SPEC_NODE_FLAG_INDEX: dict[int, tuple[int, frozenset[int], frozenset[int], frozenset[int]]] = {}


def _spec_node_flags(
    game_data: GameData | None,
    nodes: list[int] | tuple[int, ...] | set[int] | None,
) -> tuple[bool, bool, bool]:
    """Return `(has_infernal_flame, has_blood_magic, has_chaos_inoculation)` for allocated `nodes`."""
    if game_data is None or not nodes:
        return False, False, False
    nodes_map = getattr(game_data, "nodes", None)
    if not isinstance(nodes_map, dict) or not nodes_map:
        return False, False, False
    if isinstance(game_data, GameData):
        key = id(nodes_map)
        entry = _SPEC_NODE_FLAG_INDEX.get(key)
        if entry is None or entry[0] != len(nodes_map):
            if len(_SPEC_NODE_FLAG_INDEX) >= 8:
                _SPEC_NODE_FLAG_INDEX.clear()
            inf_ids: set[int] = set()
            bm_ids: set[int] = set()
            ci_ids: set[int] = set()
            for raw_nid, nd in nodes_map.items():
                if not isinstance(nd, dict):
                    continue
                nid = int(raw_nid)
                name_low = str(nd.get("name", "")).strip().lower()
                if name_low == "blood magic":
                    bm_ids.add(nid)
                elif name_low == "chaos inoculation":
                    ci_ids.add(nid)
                st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
                if "infernal flame" in st_low or "replaces maximum mana" in st_low:
                    inf_ids.add(nid)
            entry = (len(nodes_map), frozenset(inf_ids), frozenset(bm_ids), frozenset(ci_ids))
            _SPEC_NODE_FLAG_INDEX[key] = entry
        _, inf_set, bm_set, ci_set = entry
        alloc_set = {int(n) for n in nodes}
        return (
            not alloc_set.isdisjoint(inf_set),
            not alloc_set.isdisjoint(bm_set),
            not alloc_set.isdisjoint(ci_set),
        )
    from poe2_engine.data_extractor import has_pyromantic_pact

    has_inf = has_pyromantic_pact(game_data, nodes)
    has_bm = any(str(nodes_map.get(int(nid), {}).get("name", "")).strip().lower() == "blood magic" for nid in nodes)
    has_ci = any(str(nodes_map.get(int(nid), {}).get("name", "")).strip().lower() == "chaos inoculation" for nid in nodes)
    return has_inf, has_bm, has_ci


def _build_spec_dict(
    cls: ClassInfo,
    asc: AscendancyInfo,
    level: int,
    main_gem: GemInfo,
    supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear: GearPlan,
    nodes: list[int],
    attribute_choices: dict[str, int],
    gem_level: int,
    gem_quality: int,
    config: dict[str, Any],
    include_exports: bool = False,
    export_name: str = "PoE2 Engine Build",
    weapon_sets: dict[str, int] | None = None,
    active_weapon_set: int = 1,
    utility_groups: list[dict[str, Any]] | None = None,
    game_data: GameData | None = None,
    main_count: int = 1,
    one_button: bool = False,
    skill_minion_id: str = "",
    clear_skill: str = "",
    for_pack: bool = False,
) -> dict[str, Any]:
    spec_cfg: dict[str, Any] = dict(config or {})
    spec_cfg["purpleFlameStacks"] = 0
    spec_cfg.pop("multiplierDarkWhisper", None)
    spec_cfg.pop("demonFormStacks", None)
    if spec_cfg.get("inDemonForm") is not True:
        spec_cfg["inDemonForm"] = False
    # Gear swaps and replayed archives can bypass the initial Spirit picker.
    # Filter before allocating links, estimating spare Spirit or wrapping Comet.
    spirit_gems = [
        gem for gem in spirit_gems
        if _spirit_weapon_compatible(gem, getattr(gear, "weapon_type", ""))
    ]
    wrapped_spirit_name: str = ""
    comet_trigger_gem = (
        next((sg for sg in spirit_gems if _is_meta_trigger(sg)), None)
        if (main_gem.name.lower() == "comet" and not _is_meta_trigger(main_gem))
        else None
    )
    if _is_meta_trigger(main_gem) and game_data is not None and "Comet" in game_data.gems_by_name:
        comet_gem = game_data.gems_by_name["Comet"]
        spark_gem = game_data.gems_by_name.get("Spark")
        rc_sup = game_data.gems_by_name.get("Rapid Casting II")
        pc_sup = game_data.gems_by_name.get("Pinpoint Critical")
        skills: list[dict[str, Any]] = [
            {
                "label": f"{main_gem.name} — Comet",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 2,
                "gems": [
                    {"id": main_gem.id, "name": main_gem.name, "level": gem_level, "quality": gem_quality},
                    {"id": comet_gem.id, "name": comet_gem.name, "level": gem_level, "quality": gem_quality},
                    *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in supports],
                ],
            }
        ]
        if spark_gem:
            act_gems: list[dict[str, Any]] = [
                {"id": spark_gem.id, "name": spark_gem.name, "level": gem_level, "quality": gem_quality, "count": 1}
            ]
            if rc_sup:
                act_gems.append({"id": rc_sup.id, "name": rc_sup.name, "level": 1, "quality": 0})
            if pc_sup and main_gem.name.lower() == "cast on critical":
                act_gems.append({"id": pc_sup.id, "name": pc_sup.name, "level": 1, "quality": 0})
            skills.append({
                "label": "Trigger Activator (Spark)",
                "enabled": True,
                "includeInFullDPS": True,
                "gems": act_gems,
            })
    elif comet_trigger_gem is not None and game_data is not None:
        wrapped_spirit_name = comet_trigger_gem.name.lower()
        spark_gem = game_data.gems_by_name.get("Spark")
        rc_sup = game_data.gems_by_name.get("Rapid Casting II")
        pc_sup = game_data.gems_by_name.get("Pinpoint Critical")
        skills = [
            {
                "label": f"{comet_trigger_gem.name} — {main_gem.name}",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 2,
                "gems": [
                    {"id": comet_trigger_gem.id, "name": comet_trigger_gem.name, "level": gem_level, "quality": gem_quality},
                    {"id": main_gem.id, "name": main_gem.name, "level": gem_level, "quality": gem_quality, "count": max(1, int(main_count))},
                    *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in supports[:4]],
                ],
            }
        ]
        if spark_gem:
            act_gems = [{"id": spark_gem.id, "name": spark_gem.name, "level": gem_level, "quality": gem_quality, "count": 1}]
            if rc_sup:
                act_gems.append({"id": rc_sup.id, "name": rc_sup.name, "level": 1, "quality": 0})
            if pc_sup and wrapped_spirit_name == "cast on critical":
                act_gems.append({"id": pc_sup.id, "name": pc_sup.name, "level": 1, "quality": 0})
            skills.append({
                "label": "Trigger Activator (Spark)",
                "enabled": True,
                "includeInFullDPS": False,
                "gems": act_gems,
            })
    elif _is_meta_totem(main_gem) and game_data is not None:
        payload_gem = _meta_totem_payload_gem(game_data, main_gem)
        if payload_gem is not None:
            p_entry: dict[str, Any] = {
                "id": payload_gem.id,
                "name": payload_gem.name,
                "level": gem_level,
                "quality": gem_quality,
                "count": max(1, int(main_count)),
            }
            p_ss = _default_stat_set_for_gem(payload_gem, gear.offense_profile)
            if p_ss:
                p_entry["statSet"] = p_ss
            skills = [
                {
                    "label": f"{main_gem.name} ({payload_gem.name})",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "mainActiveSkill": 2,
                    "gems": [
                        {"id": main_gem.id, "name": main_gem.name, "level": gem_level, "quality": gem_quality, "count": max(1, int(main_count))},
                        p_entry,
                        *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in supports],
                    ],
                }
            ]
        else:
            skills = [
                {
                    "label": "Main Skill",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [
                        {"id": main_gem.id, "name": main_gem.name, "level": gem_level, "quality": gem_quality, "count": max(1, int(main_count))},
                        *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in supports],
                    ],
                }
            ]
    else:
        eff_main_count = 1 if main_gem.name.lower() == "tamed companion" else max(1, int(main_count))
        main_entry: dict[str, Any] = {
            "id": main_gem.id,
            "name": main_gem.name,
            "level": gem_level,
            "quality": gem_quality,
            "count": eff_main_count,
        }
        resolved_skill_minion = str(skill_minion_id or getattr(gear, "skill_minion_id", "") or "").strip()
        if resolved_skill_minion and game_data is not None:
            resolved_skill_minion = game_data.resolve_captured_minion_id(resolved_skill_minion)
        if not resolved_skill_minion and main_gem.name.lower() in ("tamed companion", "summon spectre"):
            def_cm = default_captured_minion(game_data, main_gem, asc.name)
            if def_cm is not None:
                resolved_skill_minion = def_cm.id
        if resolved_skill_minion and main_gem.name.lower() in ("tamed companion", "summon spectre"):
            main_entry["skillMinion"] = resolved_skill_minion
        # Payoff statSets (Fragmentation Rounds Vs Frozen, Viper's Bite Serpent, Incinerate Ignited Ground, etc.)
        # are ONLY selected when their combat condition is genuinely earned in config/utility groups!
        ss_conds = resolve_stat_set_conditions_from_groups(
            config, utility_groups, spirit_gems=spirit_gems, one_button=one_button, game_data=game_data,
            main_gem=main_gem, main_supports=supports, nodes=nodes, for_pack=for_pack,
        )
        ss_idx = _default_stat_set_for_gem(
            main_gem,
            gear.offense_profile,
            **ss_conds,
        )
        if ss_idx:
            main_entry["statSet"] = ss_idx
        stg_cnt = _default_stage_count_for_gem(main_gem)
        if stg_cnt:
            main_entry["skillStageCount"] = stg_cnt
        # Martial Artist Hollow Form meta-wrapping: when Hollow Form Technique is allocated on Whirling Assault,
        # socket Whirling Assault directly inside Hollow Form in SG1 (mainActiveSkill=2, up to 4 supports = 6 sockets).
        hf_wrap_gem = (
            (game_data.active_gems_by_name.get("Hollow Form") or game_data.gems_by_name.get("Hollow Form"))
            if (
                game_data is not None
                and main_gem.name.lower() == "whirling assault"
                and asc.name.lower() == "martial artist"
                and _has_hollow_form_allocated(game_data, nodes)
            )
            else None
        )
        if hf_wrap_gem is not None:
            main_grp_dict: dict[str, Any] = {
                "label": f"{hf_wrap_gem.name} ({main_gem.name})",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": 2,
                "gems": [
                    {"id": hf_wrap_gem.id, "name": hf_wrap_gem.name, "level": gem_level, "quality": gem_quality},
                    main_entry,
                    *[
                        {"id": s.id, "name": s.name, "level": 1, "quality": 0}
                        for s in supports[:4]
                    ],
                ],
            }
        else:
            # 2-effect standalone totems (Shockwave Totem, Artillery/Siege Ballista, Dark Effigy): effect #2 is the attacking skill!
            # Damaging Warcries (Fortifying Cry / Seismic Cry) leave mainActiveSkill=1 so engine_bridge.lua's
            # resolveAutoBestWarcrySkill() dynamically selects the highest-DPS legal sub-skill (Shield Wave / Twisted Pact) with 0.00% XML drift!
            main_act_idx = 2 if (main_gem.has_second_effect and "totem" in set(main_gem.tags)) or (
                supports and supports[0].name == toads.SUPPORT) else 1
            main_grp_dict = {
                "label": "Main Skill",
                "enabled": True,
                "includeInFullDPS": True,
                "mainActiveSkill": main_act_idx,
                "gems": [
                    main_entry,
                    *[
                        {"id": s.id, "name": s.name, "level": 1, "quality": 0}
                        for s in supports
                    ],
                ],
            }
            if "minion" in set(main_gem.tags):
                main_grp_dict["autoBestMinionSkill"] = True
            if resolved_skill_minion and main_gem.name.lower() in ("tamed companion", "summon spectre"):
                main_grp_dict["skillMinion"] = resolved_skill_minion
        skills = [main_grp_dict]
    if one_button and skills:
        skills[0]["oneButton"] = True
    from poe2_engine.granted_synergies import granted_support_sockets, is_item_main_skill, item_skill_grant

    has_brutality = any("brutality" in s.name.lower() for s in supports)
    has_infernal_flame_spec, has_bm_node, has_ci_spec = _spec_node_flags(game_data, nodes)
    has_bm_spec = bool(
        has_bm_node
        or any(
            ("spend life instead of mana" in str(it.get("raw", "")).lower() or "you have no mana" in str(it.get("raw", "")).lower())
            for it in (getattr(gear, "items", None) or ())
        )
    )
    if is_item_main_skill(main_gem):
        # The item sets the level and the sockets, and Preview replaces quality with 0. Without the item there is no skill.
        slot, level_of_item = item_skill_grant(gear.items, main_gem, active_weapon_set) or (None, 0)
        gems = skills[0]["gems"]
        gems[0].update(level=max(1, level_of_item), quality=0)
        skills[0].update(gems=gems[:1 + granted_support_sockets(level_of_item)], enabled=bool(slot), grantSlot=slot)
    main_tags_spec = set(main_gem.tags)
    is_chan_or_totem_spec = ("channelling" in main_tags_spec) or ("totem" in main_tags_spec)
    _brutality_blocked_spirit = frozenset({
        "herald of thunder", "herald of ice", "herald of ash",
        "trinity", "elemental conflux", "archmage", "siphon elements",
    })
    eff_spirit_gems = [
        sg for sg in spirit_gems
        if not (has_brutality and sg.name.lower() in _brutality_blocked_spirit)
        and not (sg.name.lower() == "archmage" and (is_chan_or_totem_spec or has_infernal_flame_spec))
        and not ((has_infernal_flame_spec or has_bm_spec) and sg.name.lower() in ("mana remnants", "clarity i", "clarity ii"))
        and not (has_ci_spec and sg.name.lower() == "berserk")
    ]

    # Compute honest spare Spirit budget for Tier-I/II Spirit supports (Vitality II=40, Clarity II=20, etc.)
    # without ever over-reserving Spirit in PoB2!
    is_spirit_minion = "minion" in set(main_gem.tags) and main_gem.spirit_cost > 0
    if level >= 85 and not is_spirit_minion:
        est_total_spirit = 100  # PoE2 campaign quests (A1+A3+Interlude 3 = 100 base Spirit)
        for it in (gear.items or ()):
            raw_txt = str(it.get("raw", ""))
            for m_sp in re.finditer(r"(?m)^\+(\d+)\s+to\s+Spirit\b", raw_txt):
                est_total_spirit += int(m_sp.group(1))
            if "Sceptre" in raw_txt and it.get("slot") in ("Weapon 1", "Weapon 2"):
                est_total_spirit += 100
        reserved_spirit = sum(max(0, sg.spirit_cost) for sg in eff_spirit_gems)
        if _is_meta_trigger(main_gem):
            reserved_spirit += max(100, main_gem.spirit_cost)
        # Keep a 10 Spirit safety cushion so PoB2 never goes negative while allowing Vitality II (40) + Clarity II (20) when affordable
        extra_spirit_budget = max(0, min(80, est_total_spirit - reserved_spirit - 10))
    else:
        extra_spirit_budget = 0

    has_pandemonius_inv = bool(
        (config or {}).get("conditionEnemyFrozen")
        and any("the pandemonius" in str(it.get("raw", "")).lower() for it in (getattr(gear, "items", None) or ()))
    )
    has_rakiata = any(s.name.lower() == "rakiata's flow" for s in supports) or has_pandemonius_inv
    eff_utility_groups = (
        strip_rakiata_conflicting_utilities(utility_groups)
        if (has_rakiata or has_brutality)
        else utility_groups
    )
    eff_utility_groups = strip_unique_conflicting_curses(eff_utility_groups, gear, nodes, game_data)
    eff_utility_groups = toads.strip_conflicting_curses(eff_utility_groups, main_gem, supports)
    if has_infernal_flame_spec or "totem" in main_tags_spec:
        eff_utility_groups = [
            grp for grp in (eff_utility_groups or ())
            if not (
                grp.get("gems")
                and str(grp["gems"][0].get("name", "")).strip().lower()
                in ({"mana tempest", "archmage", "mana remnants"} if has_infernal_flame_spec else {"mana tempest"})
            )
        ]
    used_active_names: set[str] = {main_gem.name.lower()}
    for grp in (eff_utility_groups or ()):
        if grp.get("gems"):
            g0_low = str(grp["gems"][0].get("name", "")).lower()
            # Allow Stormblast Bolts Mirage Archer to claim Explosive Shot (dedup drops redundant standalone group)
            if main_gem.name.lower() == "stormblast bolts" and g0_low == "explosive shot" and not one_button:
                continue
            used_active_names.add(g0_low)
    non_lineage_main_sups = [s for s in supports if not s.is_lineage]

    is_ranged_proj_attack = "attack" in set(main_gem.tags) and "projectile" in set(main_gem.tags) and "melee" not in set(main_gem.tags)
    used_spirit_aura_fams: set[str] = set()
    for sg in eff_spirit_gems:
        sg_low = sg.name.lower()
        if wrapped_spirit_name and sg_low == wrapped_spirit_name:
            continue
        # Data-driven Spirit Meta-Container auto-socketing: Mirage Archer sockets a DISTINCT secondary ranged attack!
        if sg_low in ("mirage archer", "projected mirage") and is_ranged_proj_attack and not _is_meta_trigger(main_gem):
            sec_gem = _pick_mirage_secondary_ranged_gem(game_data, main_gem, used_active_names)
            if sec_gem is not None:
                used_active_names.add(sec_gem.name.lower())
                ma_compat_sups = [
                    s for s in non_lineage_main_sups
                    if game_data is None or game_data.can_support_gem(sec_gem, s) or game_data.can_support_gem(sg, s)
                ][:4]
                ma_gems: list[dict[str, Any]] = [
                    {"id": sg.id, "name": sg.name, "level": gem_level, "quality": gem_quality},
                    {"id": sec_gem.id, "name": sec_gem.name, "level": gem_level, "quality": gem_quality},
                    *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in ma_compat_sups],
                ]
                if game_data is not None and len(ma_gems) < 6:
                    cdr = game_data.gems_by_name.get("Cooldown Recovery II")
                    if cdr and (game_data.can_support_gem(sg, cdr) or game_data.can_support_gem(sec_gem, cdr)) and all(s.name != cdr.name for s in ma_compat_sups):
                        ma_gems.append({"id": cdr.id, "name": cdr.name, "level": 1, "quality": 0})
                skills.append({
                    "label": f"Mirage Archer ({sec_gem.name})",
                    "enabled": True,
                    "includeInFullDPS": False,  # Throttled honestly via scoring/sim uptime (never 100% clone double-count!)
                    "gems": ma_gems,
                })
                continue

        sg_gems: list[dict[str, Any]] = [
            {"id": sg.id, "name": sg.name, "level": gem_level, "quality": gem_quality}
        ]
        if game_data is not None and level >= 70:
            local_sp_fams: set[str] = set()
            for sname, scost_fallback in SPIRIT_SUPPORT_MAP.get(sg_low, []):
                if (has_infernal_flame_spec or has_bm_spec) and sname.lower().startswith(("clarity ", "mysticism ")):
                    continue
                if has_ci_spec and sname.lower().startswith(("vitality ", "cannibalism ", "herbalism ")):
                    continue
                fams = _support_fams(game_data, sname)
                if fams & local_sp_fams:
                    continue
                is_aura_sup = any(sname.lower().startswith(p) for p in _PERSISTENT_BUFF_ONLY_SUPPORT_PREFIXES)
                if is_aura_sup and (fams & used_spirit_aura_fams):
                    continue
                sup_obj = game_data.support_gems_by_name.get(sname) or game_data.gems_by_name.get(sname)
                if sup_obj is None or not game_data.can_support_gem(sg, sup_obj):
                    continue
                # Use LIVE PoB2 spirit_cost (falling back to Tier I if Tier II exceeds spare Spirit budget!)
                real_cost = sup_obj.spirit_cost if sup_obj.spirit_cost > 0 else scost_fallback
                if real_cost > extra_spirit_budget and sname.endswith(" II"):
                    t1_name = sname[:-3] + " I"
                    t1_obj = game_data.support_gems_by_name.get(t1_name) or game_data.gems_by_name.get(t1_name)
                    if t1_obj is not None and game_data.can_support_gem(sg, t1_obj):
                        t1_cost = t1_obj.spirit_cost if t1_obj.spirit_cost > 0 else max(0, real_cost // 2)
                        if t1_cost <= extra_spirit_budget:
                            sup_obj = t1_obj
                            real_cost = t1_cost
                if real_cost <= extra_spirit_budget:
                    sg_gems.append({"id": sup_obj.id, "name": sup_obj.name, "level": 1, "quality": 0})
                    sup_fams_added = _support_fams(game_data, sup_obj)
                    local_sp_fams.update(sup_fams_added)
                    if is_aura_sup:
                        used_spirit_aura_fams.update(sup_fams_added)
                    extra_spirit_budget -= real_cost
        skills.append(
            {
                "label": sg.name,
                "enabled": True,
                "includeInFullDPS": False,
                "gems": sg_gems,
            }
        )
    if eff_utility_groups:
        has_chiming_wep = any(
            "chiming staff" in str(it.get("raw", "")).lower()
            for it in (gear.items or ())
            if str(it.get("slot", "")) in ("Weapon 1", "Weapon 1 Swap")
        )
        for u_grp in eff_utility_groups:
            u_gms = u_grp.get("gems") or []
            if u_gms and str(u_gms[0].get("name", "")).strip().lower() == "sigil of power" and not has_chiming_wep:
                continue
            skills.append(u_grp)

    # Inject Set-2 Clear skill directly into spec["skills"] for multi-button builds so PoB2 XML & .build JSON match UI 1:1
    if clear_skill and not one_button and game_data is not None:
        cg = game_data.gems_by_name.get(clear_skill)
        if cg is not None and not cg.is_support and cg.name.lower() != main_gem.name.lower():
            existing_names_low = {
                str(gx.get("name", "")).strip().lower()
                for grp_x in skills
                for gx in (grp_x.get("gems") or ())
            }
            if cg.name.lower() not in existing_names_low:
                clear_sups = game_data.get_compatible_supports(cg, limit=3, allow_lineage=False)
                skills.append(
                    {
                        "label": f"Set-2 Clear ({cg.name})",
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": [
                            {"id": cg.id, "name": cg.name, "level": gem_level, "quality": gem_quality},
                            *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in clear_sups],
                        ],
                    }
                )

    # Data-driven Ascendancy-Granted Meta-Container & Companion Auto-Linker (100% honest: ONLY if node is allocated!)
    asc_granted_groups: set[int] = set()
    if game_data is not None and nodes:
        existing_labels_low = {str(g.get("label", "")).lower() for g in skills}
        existing_first_gems = {
            str(g["gems"][0].get("name", "")).lower()
            for g in skills
            if g.get("gems")
        }
        granted_from_alloc: list[str] = []
        from .data_extractor import allocated_stats
        for nid in nodes:
            meta = game_data.nodes.get(nid)
            if not meta or not meta.get("ascendancyName"):
                continue
            for st_ln in allocated_stats(meta, nid, attribute_choices):
                m_gs = re.search(r"Grants Skill:\s*(.+)$", str(st_ln), re.I)
                if m_gs:
                    gname = m_gs.group(1).strip()
                    if gname and gname.lower() != main_gem.name.lower() and gname.lower() not in existing_first_gems:
                        granted_from_alloc.append(gname)
        for gname in dict.fromkeys(granted_from_alloc):
            g_obj = game_data.gems_by_name.get(gname)
            if g_obj is None:
                continue
            glow = gname.lower()
            dlow = (g_obj.description or "").lower()
            # Strictly enforce PoE2 weapon-class compatibility on Ascendancy-granted skills (e.g. Mirage Deadeye -> Bow/Crossbow/Spear only, NEVER Talisman!)
            if g_obj.weapon_types:
                from poe2_engine.verifier import _normalize_weapon_classes

                eq_w_classes = _normalize_weapon_classes(getattr(gear, "weapon_type", "") or "")
                if eq_w_classes and not (set(g_obj.weapon_types) & eq_w_classes):
                    continue
            # 1. Ranged Attack Mirage container (e.g. Deadeye Mirage Deadeye): socket a DISTINCT secondary ranged attack!
            if ("socketed ranged attacks" in dlow or "socketed projectile attacks" in dlow) and is_ranged_proj_attack and not _is_meta_trigger(main_gem):
                sec_gem = _pick_mirage_secondary_ranged_gem(game_data, main_gem, used_active_names | existing_first_gems)
                if sec_gem is not None:
                    used_active_names.add(sec_gem.name.lower())
                    m_gems = [
                        {"id": g_obj.id, "name": g_obj.name, "level": gem_level, "quality": gem_quality},
                        {"id": sec_gem.id, "name": sec_gem.name, "level": gem_level, "quality": gem_quality},
                        *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in non_lineage_main_sups[:3]],
                    ]
                    cdr = game_data.gems_by_name.get("Cooldown Recovery II")
                    if cdr:
                        m_gems.append({"id": cdr.id, "name": cdr.name, "level": 1, "quality": 0})
                    asc_grp = {
                        "label": f"{g_obj.name} ({sec_gem.name})",
                        "enabled": True,
                        "includeInFullDPS": False,  # Throttled honestly via scoring/sim uptime (no 3x phantom DPS!)
                        "gems": m_gems,
                    }
                    skills.append(asc_grp)
                    asc_granted_groups.add(id(asc_grp))
                    existing_first_gems.add(glow)
            # 2. Mark Auto-Applier container (e.g. Deadeye Called Shots)
            elif "socketed mark skill" in dlow:
                mk_name = _pick_mark_name(main_gem, gear.offense_profile)
                mk_obj = game_data.gems_by_name.get(mk_name) if mk_name else None
                if mk_obj:
                    # Remove standalone manual Mark group so there's no duplicate active Mark gem
                    skills = [s for s in skills if not (s.get("gems") and str(s["gems"][0].get("name", "")).lower() == mk_name.lower())]
                    cs_gems = [
                        {"id": g_obj.id, "name": g_obj.name, "level": gem_level, "quality": gem_quality},
                        {"id": mk_obj.id, "name": mk_obj.name, "level": gem_level, "quality": gem_quality},
                    ]
                    mk_sups = (
                        ("Mark for Death II", "Eternal Mark")
                        if can_break_armour(main_gem, supports=supports, utility_groups=skills, offense_profile=gear.offense_profile)
                        else ("Eternal Mark",)
                    )
                    for sn in mk_sups:
                        so = game_data.gems_by_name.get(sn)
                        if so:
                            cs_gems.append({"id": so.id, "name": so.name, "level": 1, "quality": 0})
                    asc_grp = {
                        "label": f"{g_obj.name} ({mk_name})",
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": cs_gems,
                    }
                    skills.append(asc_grp)
                    asc_granted_groups.add(id(asc_grp))
                    existing_first_gems.add(glow)
            # 3. Melee Hit Elemental Spell Trigger container (e.g. Smith of Kitava Fire Spell on Hit)
            elif "triggers socketed fire spells" in dlow and "melee" in set(main_gem.tags):
                fb = game_data.gems_by_name.get("Fireball") or game_data.gems_by_name.get("Detonate Dead")
                if fb:
                    fs_gems = [
                        {"id": g_obj.id, "name": g_obj.name, "level": gem_level, "quality": gem_quality},
                        {"id": fb.id, "name": fb.name, "level": gem_level, "quality": gem_quality},
                    ]
                    for sn in ("Concentrated Area", "Elemental Penetration", "Fire Attunement"):
                        so = game_data.support_gems_by_name.get(sn) or game_data.gems_by_name.get(sn)
                        if so:
                            fs_gems.append({"id": so.id, "name": so.name, "level": 1, "quality": 0})
                    asc_grp = {
                        "label": f"{g_obj.name} ({fb.name})",
                        "enabled": True,
                        "includeInFullDPS": False,  # Throttled honestly via scoring/sim uptime
                        "gems": fs_gems,
                    }
                    skills.append(asc_grp)
                    asc_granted_groups.add(id(asc_grp))
                    existing_first_gems.add(glow)
            # 3b. Martial Artist Hollow Form clone container: socket a DISTINCT compatible non-channelled melee attack!
            elif "socketed melee attack" in dlow and "melee" in set(main_gem.tags):
                hf_cands = ("Falling Thunder", "Storm Wave", "Ice Strike", "Tempest Flurry", "Glacial Cascade", "Sunder")
                sec_melee = None
                main_wtypes = {w.lower() for w in (main_gem.weapon_types or ()) if w.lower() != "none"}
                for cname in hf_cands:
                    if cname.lower() in (used_active_names | existing_first_gems):
                        continue
                    cg = game_data.active_gems_by_name.get(cname) or game_data.gems_by_name.get(cname)
                    if cg is None or cg.is_support or "channelling" in set(cg.tags):
                        continue
                    cw = {w.lower() for w in (cg.weapon_types or ()) if w.lower() != "none"}
                    if main_wtypes and cw and not (main_wtypes & cw):
                        continue
                    sec_melee = cg
                    break
                if sec_melee is not None:
                    used_active_names.add(sec_melee.name.lower())
                    hf_gems: list[dict[str, Any]] = [
                        {"id": g_obj.id, "name": g_obj.name, "level": gem_level, "quality": gem_quality},
                        {"id": sec_melee.id, "name": sec_melee.name, "level": gem_level, "quality": gem_quality},
                        *[{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in non_lineage_main_sups[:3]],
                    ]
                    asc_grp = {
                        "label": f"{g_obj.name} ({sec_melee.name})",
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": hf_gems,
                    }
                    skills.append(asc_grp)
                    asc_granted_groups.add(id(asc_grp))
                    existing_first_gems.add(glow)
            # 4. Ascendancy Companion / Offensive Buff Skills (e.g. Summon Infernal Hound, Elemental Storm, Blood Boil, Supporting Fire)
            elif glow in ("summon infernal hound", "elemental storm", "supporting fire", "blood boil", "elemental expression"):
                if glow == "summon infernal hound" and main_gem.name.lower() != "summon infernal hound":
                    from .official_credit import allowed as _hound_allowed
                    if not _hound_allowed(
                        "infernal_hounds_beside_another_skill", "",
                        actor="Summon Infernal Hound", source="optimizer",
                    ):
                        continue
                pref_map = {
                    "summon infernal hound": ("Elemental Army", "Meat Shield II", "Minion Mastery"),
                    "elemental storm": ("Magnified Area II", "Prolonged Duration II", "Concentrated Area"),
                    "supporting fire": ("Concentrated Area", "Fire Penetration II", "Cooldown Recovery II"),
                    "blood boil": ("Magnified Area II", "Prolonged Duration II"),
                    "elemental expression": ("Concentrated Area", "Elemental Focus", "Magnified Area II"),
                }
                ag_gems = [{"id": g_obj.id, "name": g_obj.name, "level": gem_level, "quality": gem_quality}]
                for sn in pref_map.get(glow, ()):
                    so = game_data.support_gems_by_name.get(sn) or game_data.gems_by_name.get(sn)
                    if so and so.is_support and game_data.can_support_gem(g_obj, so):
                        ag_gems.append({"id": so.id, "name": so.name, "level": 1, "quality": 0})
                if len(ag_gems) > 1 and glow not in existing_labels_low:
                    asc_grp = {
                        "label": f"Ascendancy ({g_obj.name})",
                        "enabled": True,
                        "includeInFullDPS": False,
                        "gems": ag_gems,
                    }
                    skills.append(asc_grp)
                    asc_granted_groups.add(id(asc_grp))
                    existing_first_gems.add(glow)

    if game_data is not None:
        from poe2_engine.granted_synergies import append_granted_groups
        append_granted_groups(game_data, main_gem, gear, nodes, level, gem_level, gem_quality, one_button, skills,
                              active_weapon_set=active_weapon_set, attribute_choices=attribute_choices)

    # Deduplicate active skill names across ALL socket groups (including Ascendancy-granted skills)
    # so PoE2's zero-duplicate active gem rule is strictly upheld (e.g. no duplicate Blood Boil or Explosive Shot).
    deduped_skills: list[dict[str, Any]] = []
    seen_active_gems: set[str] = set()
    for idx_g, grp in enumerate(skills):
        gems_in_grp = grp.get("gems") or []
        if not gems_in_grp:
            continue
        grp_active_names: list[str] = []
        for gi, g_entry in enumerate(gems_in_grp):
            gname = str(g_entry.get("name", "")).strip()
            if not gname:
                continue
            if game_data is not None:
                is_sup = gname in game_data.support_gems_by_name
            else:
                is_sup = (gi > 0 and int(g_entry.get("level", 1)) == 1 and int(g_entry.get("quality", 0)) == 0)
            if not is_sup:
                grp_active_names.append(gname.lower())
        if idx_g > 0 and grp_active_names and any(an in seen_active_gems for an in grp_active_names):
            continue
        seen_active_gems.update(grp_active_names)
        deduped_skills.append(grp)
    skills = deduped_skills

    # Enforce PoE2's strict 9-skill-gem slot cap (+1 per equipped Unset Ring) on non-ascendancy socketed groups
    # AFTER ascendancy-granted skill additions & global active-gem deduplication!
    # (Ascendancy-granted skills like Mirage Deadeye / Called Shots / Blood Boil are free and do not consume a gem slot.)
    unset_bonus = sum(1 for it in gear.items if "unset ring" in str(it.get("raw", "")).lower())
    skill_slot_cap = 9 + unset_bonus

    def _is_free_asc_group(grp: dict[str, Any]) -> bool:
        if id(grp) in asc_granted_groups or grp.get("grantSlot"):
            return True
        lbl = str(grp.get("label", ""))
        return lbl.startswith(("Mirage Deadeye", "Called Shots", "Ascendancy ("))

    def _drop_priority(grp: dict[str, Any]) -> int:
        lbl = str(grp.get("label", "")).lower()
        # Higher number = drop FIRST when trimming non-ascendancy socketed groups to 9 slots
        if lbl.startswith("boss payoff"):
            return 100
        if lbl.startswith("exposure"):
            return 90
        if lbl.startswith("amplifier"):
            return 80
        if lbl.startswith("empower") or lbl.startswith("warcry") or lbl.startswith("buff ("):
            return 70
        if lbl.startswith("sigil") or lbl.startswith("pain offering"):
            return 60
        if lbl.startswith("mark"):
            return 50
        if lbl.startswith("curse"):
            return 40
        if grp.get("includeInFullDPS"):
            return 0
        if lbl.startswith(("combo (", "setup (", "mirage archer", "detonator (")):
            return 5
        if lbl.startswith("set-2 clear"):
            return 10
        if lbl.startswith("muster minion ("):
            return 12
        return 15

    while True:
        non_asc_indices = [i for i, g in enumerate(skills) if not _is_free_asc_group(g)]
        if len(non_asc_indices) <= skill_slot_cap:
            break
        droppable = [i for i in non_asc_indices if i > 0]
        if not droppable:
            break
        drop_idx = max(droppable, key=lambda i: (_drop_priority(skills[i]), i))
        skills.pop(drop_idx)

    # Honest Stormblast Bolts & Oil Barrage StatSet enforcement:
    # - Stormblast Bolts: ONLY allow statSet=2 (Explosion) when a real Detonator skill is socketed AND not one_button!
    # - Oil Barrage: the Empowered barrage eats a Power Charge every 1.5 s and none can be gained during it. No known
    #   source keeps that up, so the base barrage is priced. It deals about 15% less.
    if skills and skills[0].get("gems"):
        mlow_spec = main_gem.name.lower()
        if mlow_spec in ("stormblast bolts", "poison trap", "gas arrow", "gas grenade", "toxic growth"):
            has_det = (not one_button) and _has_socketed_detonator(skills[1:], game_data)
            sb_ss = _default_stat_set_for_gem(main_gem, gear.offense_profile, has_detonator=has_det,
                                              has_grown_pustules=bool(spec_cfg.get("pustuleDamageTaken")))
            if sb_ss:
                skills[0]["gems"][0]["statSet"] = sb_ss
        elif mlow_spec == "oil barrage":
            ob_ss = _default_stat_set_for_gem(main_gem, gear.offense_profile)
            if ob_ss:
                skills[0]["gems"][0]["statSet"] = ob_ss
        else:
            from poe2_engine.skill_profiles import get_skill_profile

            sk_prof_spec = get_skill_profile(game_data, main_gem)
            if sk_prof_spec.payoff_condition == "freeze":
                # Socketing a cold skill cannot override a failed Pinnacle buildup check, and it Freezes no pack either:
                # Herald of Ice only bursts from an enemy that is Frozen already.
                has_fz_enabler = bool(spec_cfg.get("conditionEnemyFrozen"))
                fz_ss = _default_stat_set_for_gem(main_gem, gear.offense_profile, has_freeze_enabler=has_fz_enabler)
                if fz_ss:
                    skills[0]["gems"][0]["statSet"] = fz_ss
                if has_fz_enabler:
                    spec_cfg["conditionEnemyChilled"] = True
                    spec_cfg["conditionEnemyFrozen"] = True
                else:
                    spec_cfg.pop("conditionEnemyFrozen", None)

    # Earned channelling & culmination config during live support screening (exclude Oil Barrage and Flameblast,
    # whose real channel duration depends on live speed and is witnessed by `burgeon_seconds` in verifier.py).
    from .official_credit import allowed as _spec_burgeon_allowed
    _main_tags_low = set(main_gem.tags)
    if (
        "channelling" in _main_tags_low
        and "sustained" not in _main_tags_low
        and main_gem.name.lower() not in ("oil barrage", "flameblast")
        and (any("burgeon" in s.name.lower() for s in supports) or main_gem.max_stages > 1)
        and _spec_burgeon_allowed("burgeon_channel_seconds", "whole_seconds", actor=main_gem.name, source="optimizer")
    ):
        spec_cfg.setdefault("multiplierChannelling", 3)
    if not one_button and any("culmination" in s.name.lower() for s in supports):
        spec_cfg.setdefault("multiplierCombo", 6)

    # Enforce PoE2 0.5 per-skill gemFamily exclusion & one copy of each Lineage support across groups
    _enforce_poe2_support_legality(skills, game_data)
    if one_button:
        for grp in skills:
            if isinstance(grp, dict):
                grp["oneButton"] = True

    # Final safety net: NEVER allow Elemental Focus / Elemental Armament III on Main Skill to pair with illegal main-skill Elemental Ailments
    # Only count secondary skill groups as ailment enablers when that secondary group ITSELF does NOT link Elemental Focus / Ele Armament III!
    if any(s.name.lower() in _NO_ELE_AILMENT_SUPPORTS for s in supports):
        sec_groups = skills[1:]
        if one_button or not _has_unblocked_ailment_enabler(sec_groups, _SECONDARY_SHOCK_ENABLERS):
            spec_cfg.pop("conditionEnemyShocked", None)
            spec_cfg.pop("ShockStacks", None)
        if (one_button or not _has_unblocked_ailment_enabler(sec_groups, _SECONDARY_CHILL_ENABLERS)) and not (
            _has_unblocked_ailment_enabler(sec_groups, frozenset({"herald of ice"}))
        ):
            spec_cfg.pop("conditionEnemyChilled", None)
            spec_cfg.pop("conditionEnemyFrozen", None)
        if one_button or not _has_unblocked_ailment_enabler(sec_groups, _SECONDARY_IGNITE_ENABLERS):
            spec_cfg.pop("conditionEnemyIgnited", None)
    elif any(_support_blocks_ignite(s) for s in supports):
        sec_groups = skills[1:]
        if one_button or not _has_unblocked_ailment_enabler(sec_groups, _SECONDARY_IGNITE_ENABLERS):
            spec_cfg.pop("conditionEnemyIgnited", None)

    # Guard Rage config if a Rage-disabling keystone (e.g. Primal Hunger) is allocated
    if game_data is not None and nodes:
        if any(str(game_data.nodes.get(nid, {}).get("name", "")).strip().lower() == "primal hunger" for nid in nodes):
            spec_cfg.pop("multiplierRage", None)

    _node_set_spec = {int(n) for n in (nodes or ())}
    eff_gear_spec = (
        ensure_legal_offhand(game_data, gear, main_gem, nodes=nodes, char_level=level, ascendancy_name=asc.name)
        if (game_data is not None and len(_node_set_spec) >= 10)
        else gear
    )
    _clean_attr_choices = {
        str(k): v
        for k, v in (attribute_choices or {}).items()
        if str(k).isdigit() and int(k) in _node_set_spec
    }
    spec_dict: dict[str, Any] = {
        "level": level,
        "classId": cls.id,
        "ascendancyId": asc.id,
        "nodes": nodes,
        "attributeChoices": _clean_attr_choices,
        "items": generated_loadout_items(eff_gear_spec.items, _node_set_spec, game_data),
        "skills": skills,
        "mainSocketGroup": 1,
        "config": spec_cfg,
        "includeExports": include_exports,
        "activeWeaponSet": active_weapon_set,
        "offenseProfile": gear.offense_profile,
        "one_button": one_button,
        "exportMeta": {
            "name": export_name,
            "author": "PoE2 Build Engine",
            "description": f"Generated by PoE2 Build Engine ({cls.name}/{asc.name} {main_gem.name})",
        },
    }
    if gear.jewel_raw:
        spec_dict["jewelTemplate"] = gear.jewel_raw
    if gear.unique_jewel_raw:
        spec_dict["uniqueJewel"] = gear.unique_jewel_raw
    if gear.character_runes:
        spec_dict["characterRunes"] = gear.character_runes
    eff_spec_minion = str(skill_minion_id or getattr(gear, "skill_minion_id", "") or "").strip()
    if eff_spec_minion and game_data is not None:
        eff_spec_minion = game_data.resolve_captured_minion_id(eff_spec_minion)
    if not eff_spec_minion and main_gem.name.lower() in ("tamed companion", "summon spectre"):
        def_cm_end = default_captured_minion(game_data, main_gem, asc.name)
        if def_cm_end is not None:
            eff_spec_minion = def_cm_end.id
    if eff_spec_minion:
        if main_gem.name.lower() == "tamed companion":
            spec_dict["beastList"] = [eff_spec_minion]
        elif main_gem.name.lower() == "summon spectre":
            spec_dict["spectreList"] = [eff_spec_minion]
    if game_data is not None:
        from .offering import fit_offerings

        skills[:] = fit_offerings(game_data, skills, active_weapon_set, spec_dict["items"])
    if weapon_sets:
        from poe2_engine.tree_optimizer import bind_weapon_set_skills_in_spec

        ws_bind = bind_weapon_set_skills_in_spec(
            skills,
            weapon_sets,
            game_data,
            asc_nodes=nodes,
            one_button=one_button,
        )
        if ws_bind["mode"] == "none" and any(int(v) == 2 for v in weapon_sets.values()):
            ws2_drop = {int(k) for k, v in weapon_sets.items() if str(k).isdigit() and int(v) == 2}
            spec_dict["nodes"] = [int(n) for n in nodes if int(n) not in ws2_drop]
            _rem_nodes = set(spec_dict["nodes"])
            spec_dict["attributeChoices"] = {
                str(k): v
                for k, v in (spec_dict.get("attributeChoices") or {}).items()
                if str(k).isdigit() and int(k) in _rem_nodes
            }
            weapon_sets = None
    if weapon_sets:
        spec_dict["weaponSets"] = weapon_sets
    return spec_dict


def _affordable_supports(
    links: list[GemInfo], available: float | None, economy: EconomySnapshot | None, screen: dict | None = None,
) -> bool:
    """Check all paid links together, including during greedy and replacement trials."""
    if available is None:
        return True
    paid = [g for g in links if g.is_lineage]
    cost = sum(price_of_lineage_support(g.name, economy) for g in paid)
    if cost <= max(0.0, available) + 1e-8:
        return True
    if screen is not None:
        screen.setdefault("budget_rejections", []).append(dict(
            supports=[g.name for g in paid], required=cost, available=max(0.0, available)))
        if len(paid) == 1:
            screen["exclusions"][paid[0].name] = "over_budget"
    return False


def optimize_support_gems(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    level: int,
    main_gem: GemInfo,
    spirit_gems: list[GemInfo],
    gear: GearPlan,
    nodes: list[int],
    attribute_choices: dict[str, int],
    tier: BudgetTier,
    max_supports: int,
    max_gem_level: int = 100,
    candidate_limit: int = 32,
    config: dict[str, Any] | None = None,
    utility_groups: list[dict[str, Any]] | None = None,
    preferred_supports: set[str] | None = None,
    continuity_bonus: float = 0.08,
    one_button: bool = False,
    main_count: int = 1,
    screen_log: list[dict] | None = None,
    support_allowance: float | None = None,
    economy: EconomySnapshot | None = None,
    reserve_mana: bool = False,
    payoff_ctx: Any = None,
    screen_clear_supports: bool = True,
) -> tuple[list[GemInfo], EvaluationResult]:
    """Greedily pick the best unique support gems verified directly by PoB2 DPS gain.

    When `preferred_supports` is provided (e.g. supports already cut in a previous leveling act or
    used in the final endgame 5-link), compatible unlocked preferred supports receive a modest
    `continuity_bonus` (default +8% marginal tie-breaker) so fresh-start leveling reuses existing
    supports whenever DPS is comparable while still allowing much stronger early supports to win.
    """
    from .armour_cycle import sustained_minion_break
    from .boss_states import smelting_stacks

    cfg = dict(config or HONEST_BOSS_CONFIG)
    # The incoming config belongs to the previous link set. Price the
    # unlinked summon and each replacement against intact Armour first.
    from .minion_rage import minion_ramp_stacks
    cfg.pop("multiplierMinionRage", None)
    recheck_break = {"minion", "persistent"}.issubset(main_gem.tags)
    if recheck_break:
        cfg.pop("conditionEnemyArmourBroken", None)
        cfg.pop("multiplierUruksSmeltingStacks", None)
    pref_set = set(preferred_supports or ())
    # Strict Lineage Support Tier Gate (uses canonical is_lineage_allowed_for_tier!)
    allow_lin = is_lineage_allowed_for_tier(getattr(tier, "name", ""), min(int(level), int(max_gem_level)))
    off_prof = getattr(gear, "offense_profile", "")
    off_low = off_prof.lower()
    asc_low = asc.name.lower()
    def_prof_low = str(getattr(gear, "defense_profile", "") or "").strip().lower()
    is_ci_build = def_prof_low in ("ci_es", "ci_evasion_es") or any(
        str(game_data.nodes.get(nid, {}).get("name", "")).strip().lower() == "chaos inoculation"
        for nid in (nodes or ())
    )
    is_hollow_form_wrapped = (
        main_gem.name.lower() == "whirling assault"
        and asc_low == "martial artist"
        and _has_hollow_form_allocated(game_data, nodes)
    )
    eff_max_supports = min(max_supports, 4) if is_hollow_form_wrapped else max_supports

    _SOLO_CAP_SUPPORTS: dict[str, int] = {
        "uhtred's exodus": 1,   # Requires NO other supports (locks 5-link greedy stack to 1 support!)
        "uhtred's omen": 2,     # Requires exactly 1 other support (locks 5-link greedy stack to 2 supports!)
        "uhtred's augury": 3,   # Requires exactly 2 other supports (locks 5-link greedy stack to 3 supports!)
    }

    _validation_target_gem = (
        game_data.gems_by_name["Comet"]
        if (_is_meta_trigger(main_gem) and "Comet" in game_data.gems_by_name)
        else ((_meta_totem_payload_gem(game_data, main_gem) or main_gem) if _is_meta_totem(main_gem) else main_gem)
    )
    screen = None
    if screen_log is not None:
        screen = dict(skill=main_gem.name, profile=off_prof, nodes=len(nodes or ()), exclusions={}, damage={})
        screen_log.append(screen)
    _valid_main_support_names = {
        s.name
        for s in game_data.get_compatible_supports(
            _validation_target_gem,
            max_level=max_gem_level,
            limit=999,
            offense_profile=off_prof,
            allow_lineage=allow_lin,
            exclusion_log=screen["exclusions"] if screen is not None else None,
        )
    }

    if screen is not None:
        screen["pool"] = sorted(_valid_main_support_names)

    def _seed_into(target_list: list[GemInfo], sname: str, *, allow_minion_buff: bool = True) -> None:
        resolved_sname = RENAMED_GEMS_1_0.get(sname, sname) if game_data.tree_version != "0_5" else sname
        sg = game_data.support_gems_by_name.get(resolved_sname) or game_data.gems_by_name.get(resolved_sname)
        if sg is None or not sg.is_support or sg in target_list:
            return
        if sg.name not in _valid_main_support_names:
            return
        if sg.is_lineage and not allow_lin:
            return
        if sg.unlock_level > max_gem_level:
            return
        sl = sg.name.lower()
        if sl in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[sl]:
            return
        if sl == "hourglass":
            # Hourglass adds a long 10s cooldown to non-cooldown main skills (crushing cast rate to 0.1/s on Essence Drain!)
            return
        if is_ci_build and sl in ("lifetap", "extraction"):
            return
        if not allow_minion_buff:
            if any(sl == p or sl.startswith(p + " ") for p in _PERSISTENT_BUFF_ONLY_SUPPORT_PREFIXES):
                return
            st = set(sg.tags)
            if "buff" in st and "persistent" in st:
                return
        target_list.append(sg)

    if _is_meta_trigger(main_gem) and "Comet" in game_data.gems_by_name:
        payload_gem = game_data.gems_by_name["Comet"]
        candidates: list[GemInfo] = []
        for extra_n in (
            "Rakiata's Flow",
            "Ixchel's Torment",
            "Uhtred's Augury",
            "Vorana's Siege",
            "Boundless Energy II",
            "Energy Retention",
            "Spell Cascade",
            "Zenith II",
            "Pinpoint Critical",
            "Supercritical",
            "Concentrated Area",
            "Considered Casting",
            "Cold Penetration",
            "Cold Attunement",
            "Cold Mastery",
            "Dialla's Desire",
        ):
            _seed_into(candidates, extra_n)
        raw_mt_cands = game_data.get_compatible_supports(
            payload_gem, max_level=max_gem_level, limit=candidate_limit + 4,
            offense_profile=off_prof, allow_lineage=allow_lin,
        )
        for c in raw_mt_cands:
            if c in candidates or (c.is_lineage and not allow_lin):
                continue
            clow = c.name.lower()
            if clow in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[clow]:
                continue
            if is_ci_build and clow in ("lifetap", "extraction"):
                continue
            candidates.append(c)
            if len(candidates) >= max(candidate_limit, 24):
                break
    elif _is_meta_totem(main_gem):
        payload_gem = _meta_totem_payload_gem(game_data, main_gem) or main_gem
        payload_tags = set(payload_gem.tags)
        candidates = []
        tot_seeds: list[str] = [
            "Urgent Totems III",
            "Overabundance II",
            "Vorana's Siege",
            "Concentrated Area",
            "Considered Casting",
            "Rapid Casting III",
            "Rapid Casting II",
            "Deliberation",
            "Spell Echo",
            "Spell Cascade",
            "Pinpoint Critical",
            "Supercritical",
            "Controlled Destruction",
            "Dialla's Desire",
        ]
        if bool(payload_tags & {"fire", "cold", "lightning"}) or off_low == "elemental_hit":
            tot_seeds.insert(2, "Rakiata's Flow")
            tot_seeds.extend(("Cold Penetration", "Fire Penetration II", "Lightning Penetration", "Elemental Armament II"))
        for extra_n in tot_seeds:
            _seed_into(candidates, extra_n)
        raw_tot_cands = game_data.get_compatible_supports(
            payload_gem, max_level=max_gem_level, limit=candidate_limit + 6,
            offense_profile=off_prof, allow_lineage=allow_lin,
        )
        # Exclude self-life-sacrifice supports (e.g. Extraction) on Totems where there is no player Spell Life Leech
        for c in raw_tot_cands:
            if c in candidates or (c.is_lineage and not allow_lin):
                continue
            clow = c.name.lower()
            if clow in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[clow]:
                continue
            if clow in ("extraction", "zenith i", "zenith ii") or (is_ci_build and clow == "lifetap"):
                continue
            candidates.append(c)
            if len(candidates) >= max(candidate_limit, 28):
                break
    else:
        raw_cands = game_data.get_compatible_supports(
            main_gem, max_level=max_gem_level, limit=candidate_limit + 6,
            offense_profile=off_prof, allow_lineage=allow_lin,
        )
        from poe2_engine.skill_profiles import get_skill_profile

        # Filter weapon-mismatched supports and enrich converted skills with PoB2-probed element tags
        _m_prof = get_skill_profile(game_data, main_gem)
        main_tags = set(main_gem.tags) | _m_prof.effective_element_tags(main_gem)
        mlow = main_gem.name.lower()
        is_attack_skill = "attack" in main_tags
        is_spell_skill = "spell" in main_tags and not is_attack_skill
        is_melee_skill = "melee" in main_tags
        is_minion_skill = "minion" in main_tags
        is_warcry_skill = "warcry" in main_tags
        is_channelling_skill = "channelling" in main_tags
        is_slam_skill = "slam" in main_tags
        is_grenade_skill = "grenade" in main_tags or "grenade" in mlow
        is_bow_skill = any("bow" in w.lower() and "crossbow" not in w.lower() for w in (main_gem.weapon_types or ()))
        is_spear_skill = any("spear" in w.lower() for w in (main_gem.weapon_types or ()))
        is_xbow_skill = "ammunition" in main_tags or any("crossbow" in w.lower() for w in (main_gem.weapon_types or ()))
        is_qstaff_skill = any(("quarterstaff" in w.lower() or "staff" in w.lower()) for w in (main_gem.weapon_types or ())) and is_attack_skill
        is_talisman_skill = "shapeshift" in main_tags or any("talisman" in w.lower() for w in (main_gem.weapon_types or ()))
        is_close_range_attack = is_melee_skill or is_xbow_skill or is_spear_skill
        has_plaguefinger = any(
            "plaguefinger" in str(it.get("raw", "")).lower()
            for it in (getattr(gear, "items", None) or ())
        )
        candidates = []

        def _is_persistent_buff_only_sup(sup_obj: GemInfo) -> bool:
            sl = sup_obj.name.lower()
            if any(sl == p or sl.startswith(p + " ") for p in _PERSISTENT_BUFF_ONLY_SUPPORT_PREFIXES):
                return True
            st = set(sup_obj.tags)
            return "buff" in st and "persistent" in st

        from .official_credit import allowed as _sup_credit_allowed
        _allow_kurgal_seed = _sup_credit_allowed(
            "kurgals_leash_command_uptime", "", actor="Kurgal's Leash", source="optimizer",
        )

        def _seed_support(sname: str) -> None:
            if sname == "Kurgal's Leash" and not _allow_kurgal_seed:
                return
            _seed_into(candidates, sname, allow_minion_buff=not is_minion_skill)

        if "command" in main_tags:
            for cmd_sup in ("Muster", "Master's Will", "Bidding II", "Vorana's Siege", "Kurgal's Leash", "Commandment"):
                _seed_support(cmd_sup)

        # Damage Warcry support seeding (Fortifying Cry Shield Wave, Seismic Cry + Paquate's Pact!)
        if is_warcry_skill:
            for wc_sup in (
                "Paquate's Pact",
                "Brutality III",
                "Swift Affliction II",
                "Physical Mastery",
                "Heft",
                "Rageforged II",
                "Deep Cuts II",
                "Bleed III",
                "Cooldown Recovery II",
                "Concentrated Area",
                "Magnified Area II",
                "Raging Cry",
                "Echoing Cry",
                "Second Wind III",
            ):
                _seed_support(wc_sup)
            if is_close_range_attack:
                _seed_support("Close Combat II")

        # Minion & Djinn support seeding (BUG-S1 fix + Wave 3/4 Muster / Bidding / Tul's Stillness / Rakiata's Flow + full Spectre/Beast diversity!)
        if is_minion_skill:
            is_single_companion_sup = ("companion" in main_tags) or mlow in ("wild protector", "tamed companion")
            if is_single_companion_sup:
                for comp_clear_sup in (
                    "Minion Splash II",
                    "Minion Splash I",
                    "Magnified Area II",
                    "Impact Shockwave",
                    "Multishot II",
                    "Fork",
                    "Chain III",
                    "Wildshards II",
                ):
                    _seed_support(comp_clear_sup)
            if mlow in ("summon spectre", "tamed companion"):
                for m_sup in (
                    "Multishot II",
                    "Wildshards II",
                    "Concentrated Area",
                    "Controlled Destruction",
                    "Feeding Frenzy II",
                    "Minion Mastery",
                    "Muster",
                    "Hulking Minions",
                    "Pure Brutality",
                    "Brutality III",
                    "Elemental Armament II",
                    "Elemental Armament III",
                    "Elemental Focus",
                    "Rakiata's Flow",
                    "Rapid Attacks III",
                    "Rapid Attacks II",
                    "Rapid Casting III",
                    "Rapid Casting II",
                    "Heavy Swing",
                    "Heft",
                    "Close Combat II",
                    "Fire Penetration II",
                    "Cold Penetration",
                    "Lightning Penetration",
                    "Deadly Poison II",
                    "Poison III",
                    "Bleed III",
                    "Vorana's Siege",
                    "Kurgal's Leash",
                    "Uul-Netol's Embrace",
                    "Tul's Stillness",
                ):
                    _seed_support(m_sup)
            elif "mage" in mlow or bool(main_tags & {"lightning", "cold", "fire"}):
                for m_sup in (
                    "Wildshards II",
                    "Concentrated Area",
                    "Rapid Casting II",
                    "Tul's Stillness",
                    "Master's Will",
                    "Bidding II",
                    "Muster",
                    "Feeding Frenzy II",
                    "Minion Mastery",
                    "Cold Penetration",
                    "Elemental Focus",
                    "Rakiata's Flow",
                    "Vorana's Siege",
                    "Kurgal's Leash",
                    "Hulking Minions",
                    "Controlled Destruction",
                    "Lightning Penetration",
                    "Fire Penetration II",
                    "Uul-Netol's Embrace",
                ):
                    _seed_support(m_sup)
            else:
                for m_sup in (
                    "Muster",
                    "Master's Will",
                    "Bidding II",
                    "Vorana's Siege",
                    "Kurgal's Leash",
                    "Hulking Minions",
                    "Feeding Frenzy II",
                    "Minion Mastery",
                    "Brutality III",
                    "Rapid Attacks III",
                    "Heavy Swing",
                    "Heft",
                    "Close Combat II",
                    "Concentrated Area",
                    "Uul-Netol's Embrace",
                ):
                    _seed_support(m_sup)

        # Chaos DoT support seeding (Essence Drain / Contagion / chaos_dot -> full 5/5 real DoT multipliers, NO Hourglass!)
        if off_low == "chaos_dot" or mlow in ("essence drain", "contagion", "vine arrow"):
            for cd_sup in (
                "Swift Affliction II",
                "Considered Casting",
                "Deliberation",
                "Chaos Mastery",
                "Dialla's Desire",
                "Zenith II",
                "Minion Pact II",
                "Minion Pact I",
                "Controlled Destruction",
                "Chaos Attunement",
                "Chain III",
                "Chaotic Freeze",
                "Prolonged Duration II",
            ):
                _seed_support(cd_sup)

        # Elemental & Hit Spell support seeding (Spark, Comet, etc. — unlocks Rakiata's Flow, Zenith II, Vilenta's, Rapid Casting II!)
        if toads.carries(main_gem):
            for toad_sup in (
                "Chaos Mastery",
                "Dialla's Desire",
                "Rapid Casting II",
                "Deliberation",
                "Arcane Surge",
                "Concentrated Area",
                "Controlled Destruction",
                "Considered Casting",
                "Atalui's Bloodletting",
                "Chaos Attunement",
                "Magnified Area II",
                "Heightened Curse",
                "Focused Curse",
            ):
                _seed_support(toad_sup)
        if is_spell_skill and not is_minion_skill and off_low != "chaos_dot":
            if "chaining" in main_tags:
                for ch_sp in ("Chain III", "Unleash", "Rapid Casting II", "Deliberation", "Spell Cascade", "Dialla's Desire"):
                    _seed_support(ch_sp)
            is_ele_spell = bool(main_tags & {"fire", "cold", "lightning"}) or off_low == "elemental_hit"
            if is_ele_spell:
                for sp_ele in (
                    "Rakiata's Flow",
                    "Zenith II",
                    "Vilenta's Propulsion",
                    "Vorana's Siege",
                    "Ixchel's Torment",
                    "Uhtred's Augury",
                    "Dialla's Desire",
                ):
                    _seed_support(sp_ele)
            for sp_sup in (
                "Rapid Casting II",
                "Considered Casting",
                "Spell Echo",
                "Spell Cascade",
                "Pinpoint Critical",
                "Supercritical",
                "Controlled Destruction",
                "Concentrated Area",
                "Deliberation",
                "Rapid Casting III",
            ):
                _seed_support(sp_sup)
            if "projectile" in main_tags or mlow == "spark":
                for sp_proj in ("Vilenta's Propulsion", "Projectile Acceleration III", "Pierce III"):
                    _seed_support(sp_proj)
            if "cold" in main_tags:
                for c_sup in ("Cold Penetration", "Cold Attunement", "Cold Mastery"):
                    _seed_support(c_sup)
            if "lightning" in main_tags:
                for l_sup in ("Lightning Penetration", "Lightning Attunement", "Lightning Mastery"):
                    _seed_support(l_sup)
            if "fire" in main_tags:
                for f_sup in ("Fire Penetration II", "Fire Attunement", "Fire Mastery"):
                    _seed_support(f_sup)
            if "physical" in main_tags or mlow in ("bone cage", "bonestorm"):
                for phys_sp in (
                    "Atalui's Bloodletting",
                    "Spell Cascade",
                    "Concentrated Area",
                    "Considered Casting",
                    "Brutality III",
                    "Pinpoint Critical",
                    "Supercritical",
                    "Arcane Tempo",
                    "Rapid Casting II",
                    "Rapid Casting III",
                    "Physical Mastery",
                    "Zenith II",
                    "Astral Projection",
                    "Dialla's Desire",
                ):
                    _seed_support(phys_sp)

        # Channelling support seeding (Plasma Blast, Supercharged Slam — exclude Oil Barrage Burgeon trap)
        if is_channelling_skill:
            ch_sups = ("Rageforged II", "Ambrosia II") if mlow == "oil barrage" else ("Burgeon II", "Burgeon I", "Rageforged II", "Ambrosia II")
            for ch_sup in ch_sups:
                _seed_support(ch_sup)
        # Slam support seeding (only true Slam skills — Shield Wall is NOT a Slam and cannot use Fist of War!)
        if is_slam_skill:
            for sl_sup in ("Fist of War II", "Fist of War III", "Heavy Swing", "Heft", "Magnified Area II"):
                _seed_support(sl_sup)

        # Trap & Hazard support seeding (Calculated Traps, Delayed Reaction, Rearm II, Cooldown Recovery II)
        if "trap" in main_tags or "hazard" in main_tags:
            for tr_sup in (
                "Calculated Traps",
                "Delayed Reaction",
                "Rearm II",
                "Rearm I",
                "Cooldown Recovery II",
                "Cooldown Recovery I",
                "Concentrated Area",
                "Fire Penetration II",
                "Cold Penetration II",
                "Lightning Penetration II",
                "Elemental Armament II",
                "Searing Flame II",
                "Ignite III",
                "Heft",
            ):
                _seed_support(tr_sup)

        # Poison support seeding (Poisonburst Arrow, Gas Arrow, Poison Trap, Toxic Growth, Shield Wall, Plaguefinger!)
        if off_low == "poison" or mlow in ("poisonburst arrow", "gas arrow", "toxic growth", "poison trap"):
            for ps_sup in (
                "Deadly Poison II",
                "Poison III",
                "Bursting Plague",
                "Escalating Poison",
                "Swift Affliction II",
                "Corrosion",
                "Fork",
                "Minion Pact II",
                "Stoicism II",
                "Deliberation",
                "Concentrated Area",
                "Heft",
                "Projectile Acceleration III",
                "Rapid Attacks II",
                "Uul-Netol's Embrace",
                "Arakaali's Lust",
                "Garukhan's Resolve",
            ):
                _seed_support(ps_sup)
            if has_plaguefinger:
                for pf_sup in ("Rakiata's Flow", "Elemental Armament II", "Fire Attunement", "Cold Attunement", "Lightning Attunement"):
                    _seed_support(pf_sup)

        # Shield Wall shatter support seeding (coverage, Blood Magic / Atalui's Bloodletting, pure phys/hit!)
        if mlow == "shield wall":
            for sw_sup in (
                "Atalui's Bloodletting",
                "Ahn's Citadel",
                "Magnified Area II",
                "Close Combat II",
                "Heft",
                "Heavy Swing",
                "Rageforged II",
                "Vorana's Siege",
                "Pure Brutality",
                "Brutality III",
                "Fire Attunement",
                "Stoicism II",
            ):
                _seed_support(sw_sup)

        # Melee / Blood Magic Life-cost support seeding (Atalui's Bloodletting scales directly off Life cost!)
        if is_attack_skill and ("melee" in main_tags or "physical" in main_tags):
            has_blood_magic = any(
                str(game_data.nodes.get(nid, {}).get("name", "")).strip().lower() == "blood magic"
                for nid in (nodes or ())
            )
            if has_blood_magic or (def_prof_low == "life_armour" and mlow == "shield wall"):
                _seed_support("Atalui's Bloodletting")

        # Bleed support seeding (Rake, Blood Hunt, Blood Mage Elemental-Bleed — excludes Shield Wall shatter!)
        if (off_low == "bleed" and mlow != "shield wall") or mlow in ("rake", "blood hunt") or (asc_low == "blood mage" and is_attack_skill and mlow != "shield wall"):
            for bl_sup in (
                "Deep Cuts II",
                "Bleed III",
                "Poison III",
                "Rageforged II",
                "Rigwald's Ferocity",
                "Garukhan's Resolve",
                "Uul-Netol's Embrace",
                "Ancestral Call II",
                "Heft",
                "Heavy Swing",
                "Brutality III",
                "Rapid Attacks II",
                "Rapid Attacks III",
                "Stoicism II",
                "Concentrated Area",
                "Concoct II",
                "Burgeon II",
            ):
                _seed_support(bl_sup)
            if is_close_range_attack:
                _seed_support("Close Combat II")
            if mlow == "shield wall":
                _seed_support("Ahn's Citadel")
            if is_melee_skill:
                _seed_support("Bloodlust")
        if off_low == "ignite" or mlow == "flameblast":
            for ig_sup in (
                "Burgeon II",
                "Rakiata's Flow",
                "Zenith II",
                "Considered Casting",
                "Searing Flame II",
                "Ignite III",
                "Fiery Death",
                "Scouring Flame",
                "Xoph's Pyre",
                "Dialla's Desire",
                "Atziri's Impatience",
                "Uhtred's Constellation",
                "Eternal Flame II",
                "Wildfire",
                "Momentum",
                "Concentrated Area",
                "Fire Penetration II",
                "Fire Mastery",
                "Rageforged II",
                "Ambrosia II",
                "Elemental Armament II",
            ):
                _seed_support(ig_sup)

        # Grenade support seeding (Explosive Grenade, Cluster Grenade, Oil Grenade, Flash Grenade)
        if is_grenade_skill:
            for gr_sup in (
                "Rakiata's Flow",
                "Atziri's Impatience",
                "Cooldown Recovery II",
                "Multishot II",
                "Short Fuse II",
                "Short Fuse I",
                "Payload",
                "Fire Penetration II",
                "Elemental Armament II",
                "Fire Attunement",
                "Concentrated Area",
                "Deliberation",
                "Rapid Attacks II",
                "Defy II",
                "Rageforged II",
                "Vorana's Siege",
            ):
                _seed_support(gr_sup)

        # Unlock Tri-Elemental Twister meta supports alongside Brutality III for pure phys!
        if mlow == "twister":
            for tw_sup in (
                "Projectile Acceleration III",
                "Elemental Armament II",
                "Elemental Armament III",
                "Retreat III",
                "Prolonged Duration II",
                "Rakiata's Flow",
                "Rigwald's Ferocity",
                "Vorana's Siege",
                "Oisin's Oath",
                "Rapid Attacks II",
                "Close Combat II",
                "Execute III",
                "Deliberation",
                "Brutality III",
            ):
                _seed_support(tw_sup)
        elif is_attack_skill:
            for atk_sup in (
                "Rigwald's Ferocity",
                "Vorana's Siege",
                "Oisin's Oath",
                "Rapid Attacks III",
                "Rapid Attacks II",
                "Execute III",
                "Pinpoint Critical",
                "Blindside",
                "Overextend",
                "Stoicism II",
                "Concentrated Area",
                "Deliberation",
                "Rageforged II",
            ):
                _seed_support(atk_sup)
            if is_close_range_attack:
                _seed_support("Close Combat II")
            if is_melee_skill or is_qstaff_skill:
                for m_atk_sup in (
                    "Crescendo II",
                    "Rakiata's Flow",
                    "Rigwald's Ferocity",
                    "Garukhan's Resolve",
                    "Elemental Armament II",
                    "Rapid Attacks II",
                    "Culmination II",
                    "Lightning Attunement",
                    "Embitter",
                    "Excise",
                    "Impale",
                    "Heavy Swing",
                    "Heft",
                    "Ancestral Call II",
                    "Uul-Netol's Embrace",
                ):
                    _seed_support(m_atk_sup)
                if "projectile" in main_tags:
                    _seed_support("Nova Projectiles I")
            if is_slam_skill or mlow == "shield wall":
                for sl_sup in ("Fist of War II", "Fist of War III", "Heavy Swing", "Heft", "Magnified Area II"):
                    _seed_support(sl_sup)
            if is_talisman_skill:
                for tal_sup in ("Impale", "Heavy Swing", "Heft", "Uul-Netol's Embrace", "Garukhan's Resolve", "Embitter"):
                    _seed_support(tal_sup)
            if off_low == "elemental_hit" or bool(main_tags & {"fire", "cold", "lightning"}) or has_plaguefinger:
                for ele_sup in ("Rakiata's Flow", "Elemental Armament II", "Elemental Focus", "Rageforged II"):
                    _seed_support(ele_sup)
                if "cold" in main_tags or off_low == "elemental_hit":
                    from poe2_engine.official_credit import allowed as _oc_ib_allowed

                    _seed_support("Embitter")
                    _seed_support("Verglas")
                    if _oc_ib_allowed("ice_bite_linked_freeze_buff", "", actor="Ice Bite II", source="optimizer"):
                        _seed_support("Ice Bite II")
            if is_xbow_skill:
                for xb_sup in (
                    "Double Barrel III",
                    "Double Barrel II",
                    "Nimble Reload",
                    "Close Combat II",
                    "Concentrated Area",
                    "Supercritical",
                    "Exploit Weakness",
                    "Cold Penetration",
                    "Rakiata's Flow",
                    "Elemental Armament II",
                    "Elemental Armament III",
                    "Elemental Focus",
                    "Rapid Clip",
                    "Fresh Clip",
                    "Ratha's Assault",
                    "Garukhan's Resolve",
                ):
                    _seed_support(xb_sup)
            if is_bow_skill or mlow == "spiral volley":
                for bw_sup in ("Armour Break III", "Uruk's Smelting", "Heightened Charges", "Perpetual Charge"):
                    _seed_support(bw_sup)

        eff_cand_limit = max(candidate_limit, len(candidates) + 10)
        for c in raw_cands:
            if c in candidates:
                continue
            clow = c.name.lower()
            # Exclude Minion Instability for permanent Skeletons/Minions (falsely triggers one-shot suicide DPS in PoB2!)
            if clow == "minion instability":
                continue
            # Exclude Hourglass on non-cooldown main skills (adds 10s cooldown -> 0.1/s cast rate!)
            if clow == "hourglass":
                continue
            # Exclude fixed-link-cap Uhtred supports (Exodus=1, Omen=2, Augury=3) when full link count exceeds cap!
            if clow in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[clow]:
                continue
            # Never seed Lifetap on CI / 1-Life builds!
            if is_ci_build and clow == "lifetap":
                continue
            # BUG-S1: Block persistent-buff/aura utility supports (Cannibalism/Mysticism/Thornskin/Clarity/Vitality/Herbalism/Precision) on minion damage skills!
            if is_minion_skill and _is_persistent_buff_only_sup(c):
                continue
            # BUG-S2: Block Biting Frost when skill deals no cold damage (neither cold-tagged nor elemental_hit)!
            if "biting frost" in clow and not ("cold" in main_tags or off_low == "elemental_hit"):
                continue
            if c.is_lineage and not allow_lin:
                continue
            if "close combat" in clow and not is_close_range_attack:
                continue
            if "caltrops" in clow and not is_spear_skill:
                continue
            if clow == "extraction" and (
                "totem" in main_tags
                or is_ci_build
                or (def_prof_low == "es_hybrid" and asc_low != "blood mage")
            ):
                continue
            candidates.append(c)
            if len(candidates) >= eff_cand_limit:
                break
        if pref_set:
            cand_names = {c.name for c in candidates}
            for pname in pref_set:
                pg = game_data.gems_by_name.get(pname)
                if not (pg and pg.is_support and pg.name not in cand_names and pg.unlock_level <= max_gem_level):
                    continue
                if pg.is_lineage and not allow_lin:
                    continue
                plow = pg.name.lower()
                if plow in ("minion instability", "hourglass"):
                    continue
                if plow in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[plow]:
                    continue
                if is_ci_build and plow in ("lifetap", "extraction"):
                    continue
                if is_minion_skill and _is_persistent_buff_only_sup(pg):
                    continue
                if "biting frost" in plow and not ("cold" in main_tags or off_low == "elemental_hit"):
                    continue
                if "close combat" in plow and not is_close_range_attack:
                    continue
                if "caltrops" in plow and not is_spear_skill:
                    continue
                candidates.append(pg)
                cand_names.add(pg.name)

    _payoff_kind = str(getattr(payoff_ctx, "kind", "none") or "none") if payoff_ctx is not None else "none"
    _payoff_active = payoff_ctx is not None and _payoff_kind != "none"
    _needs_gw = bool(_payoff_active and getattr(payoff_ctx, "needs_group_witness", False))
    _em_host_obj = getattr(payoff_ctx, "host_gem", None) if _payoff_kind == "energy_meta" else None
    _em_host_name = str(getattr(_em_host_obj, "name", _em_host_obj) or "").strip().lower()
    _is_coea_payoff = _payoff_kind == "energy_meta" and (
        _em_host_name == "cast on elemental ailment"
        or (
            not _em_host_name
            and any(
                str((grp.get("gems") or [{}])[0].get("name", "")).strip().lower() == "cast on elemental ailment"
                for grp in (utility_groups or ())
                if grp.get("enabled", True)
            )
        )
    )
    if _payoff_kind == "energy_meta":
        from poe2_engine import energy_trigger as _et_mod

        cand_names_em = {c.name for c in candidates}
        for a_sup in _et_mod._ailment_supports(game_data, main_gem, max_gem_level):
            if a_sup.name in cand_names_em or a_sup.name not in _valid_main_support_names:
                continue
            if a_sup.is_lineage and not allow_lin:
                continue
            alow = a_sup.name.lower()
            if alow in ("minion instability", "hourglass"):
                continue
            if alow in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[alow]:
                continue
            if is_ci_build and alow in ("lifetap", "extraction"):
                continue
            candidates.append(a_sup)
            cand_names_em.add(a_sup.name)
        for e_sup in game_data.support_gems_by_name.values():
            if (
                e_sup.name not in cand_names_em
                and e_sup.name in _valid_main_support_names
                and e_sup.unlock_level <= max_gem_level
                and (allow_lin or not e_sup.is_lineage)
                and "energy" in (e_sup.description or "").lower()
                and game_data.can_support_gem(main_gem, e_sup)
            ):
                elow = e_sup.name.lower()
                if elow in ("minion instability", "hourglass"):
                    continue
                if elow in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[elow]:
                    continue
                if is_ci_build and elow in ("lifetap", "extraction"):
                    continue
                candidates.append(e_sup)
                cand_names_em.add(e_sup.name)

    required = toads.with_support(game_data, main_gem, [], eff_max_supports)
    chosen: list[GemInfo] = list(required)
    used_names: set[str] = set()

    main_tags_eval = set(main_gem.tags)
    is_minion_main = "minion" in main_tags_eval
    is_attack_main = "attack" in main_tags_eval
    has_full_tree = len(nodes) >= 15
    upkeep_mana = 0.0  # curses, Marks and Offerings, once their groups are measured
    from .rotation_optimizer import SUSTAINED_BOSS_HORIZON_SECONDS, mana_income, utility_upkeep

    def _mana_deficit_ratio(ev: EvaluationResult) -> float:
        s = ev.stats
        if is_minion_main or getattr(s, "blood_magic", False) or getattr(s, "has_infernal_flame", False):
            return 0.0
        m_cost = max(0.0, float(s.mana_cost or 0.0))
        mps_cost = max(0.0, float(getattr(s, "mana_per_second_cost", 0.0) or 0.0))
        if m_cost <= 0.0 and mps_cost <= 0.0:
            return 0.0
        spd = max(0.25, float(s.speed or 1.0))
        # Match scoring.py:337-338 refresh cadence for Totems and Duration DoTs (e.g. Spell Totem, Essence Drain)
        is_refresh = ("totem" in main_tags_eval) or (
            float(getattr(s, "total_dot_dps", 0.0) or 0.0) > float(s.effective_dps or 0.0) * 0.55
            and "duration" in main_tags_eval
        )
        eff_rate = min(0.45, spd) if is_refresh else spd
        m_drain = s.effective_mana_drain_per_sec(eff_rate)
        m_rec = mana_income(replace(s, upkeep_mana=upkeep_mana), SUSTAINED_BOSS_HORIZON_SECONDS)
        return m_drain / max(1.0, m_rec)

    def _eval_dps_metric(ev: EvaluationResult, *, enforce_mana: bool = False) -> float:
        if not ev.ok:
            return 0.0
        s = ev.stats
        l_cost = max(0.0, float(getattr(s, "life_cost", 0.0) or 0.0))
        cur_life = float(getattr(s, "life", 0.0) or 0.0)
        if l_cost > 0.0 and not is_minion_main and not getattr(s, "blood_magic", False) and not getattr(s, "has_infernal_flame", False):
            # CI / 1-Life AND PoE2 1.0.0c Lich Eternal Life (while ES > 0) CANNOT pay Life costs!
            if is_ci_build or cur_life <= 50.0 or (getattr(s, "eternal_life", False) and float(getattr(s, "energy_shield", 0.0) or 0.0) > 100.0):
                return 0.0
        if _payoff_active:
            try:
                from poe2_engine.driver_payoff import evaluate_joint_value
            except ImportError:
                evaluate_joint_value = None
            if evaluate_joint_value is not None:
                jv = evaluate_joint_value(
                    game_data, main_gem, ev, payoff_ctx, upkeep_mana=upkeep_mana,
                )
                return float(jv.sustained_dps if enforce_mana else jv.realized_dps)
        if payoff_ctx is None and main_gem.name.lower() == "spark":
            from poe2_engine.spark_hits import paid_spark_stats

            s, _ = paid_spark_stats(main_gem, ev, s)
        dps = float(s.effective_dps or 0.0)
        if dps <= 0.0:
            return 0.0
        dps += discharge.worth(main_gem.name, s, _base_witnesses, one_button)
        if is_minion_main or getattr(s, "blood_magic", False) or getattr(s, "has_infernal_flame", False):
            return dps
        spd = max(0.25, float(s.speed or 1.0))
        if l_cost > 0.0:
            l_drain = l_cost * spd
            l_rec = (
                max(0.0, float(s.life_regen or 0.0))
                + max(0.0, float(s.life_leech_rate or 0.0))
                + max(0.0, float(s.life_on_hit_rate or 0.0))
                + max(40.0, 0.08 * cur_life)
            )
            if l_drain > l_rec * 1.15:
                dps *= max(0.10, min(1.0, (l_rec * 1.15) / l_drain))
        if enforce_mana:
            ratio = _mana_deficit_ratio(ev)
            if ratio > 1.0:
                dps *= max(0.08, min(1.0, (1.0 / ratio) ** 1.15))
        return dps

    _base_witnesses: list = []
    base_spec = _build_spec_dict(
        cls, asc, level, main_gem, chosen, spirit_gems, gear, nodes, attribute_choices,
        tier.gem_level, tier.gem_quality, cfg, utility_groups=utility_groups, game_data=game_data,
        main_count=main_count, one_button=one_button,
    )
    if _needs_gw:
        base_spec["includeGroupWitness"] = True
    best_eval = worker.evaluate_spec(base_spec)
    if best_eval.ok and float(getattr(best_eval.stats, "life", 0.0) or 0.0) <= 50.0:
        is_ci_build = True
    # Witness live per-group Freeze buildup once (~1ms) so Biting Frost (which sets CannotFreeze on Main Skill!)
    # is ONLY considered when an external non-herald primer skill genuinely freezes Pinnacle bosses (>= 5.0%/s).
    _base_witnesses = worker.witness_groups() if best_eval.ok else []
    if _needs_gw and best_eval.ok and not best_eval.group_witnesses and _base_witnesses:
        best_eval = replace(best_eval, group_witnesses=_base_witnesses)
    upkeep_mana = utility_upkeep(_base_witnesses, one_button, stats=best_eval.stats if best_eval.ok else None)
    _has_external_freeze_witness = (not one_button) and any(
        gw.index != 1
        and not gw.is_herald
        and (not gw.is_reservation or gw.is_minion or gw.is_meta)
        and (gw.freeze_buildup_per_use * max(0.25, gw.speed)) >= 5.0
        for gw in _base_witnesses
    )
    if not _has_external_freeze_witness:
        candidates = [c for c in candidates if "biting frost" not in c.name.lower()]
    best_raw_dps = _eval_dps_metric(best_eval, enforce_mana=False)
    last_cfg = base_spec["config"]

    _sp_low_for_ef = {sg.name.lower() for sg in (spirit_gems or ())}
    _gear_raw_low = " ".join(str(it.get("raw", "")) for it in (getattr(gear, "items", None) or ())).lower()
    _blocks_brutality = (
        bool(_sp_low_for_ef & {"archmage", "trinity"})
        or off_low in ("elemental_hit", "chaos_dot", "poison", "ignite")
        or ("painter's servant" in _gear_raw_low)
        or ("original sin" in _gear_raw_low)
    )
    # Admission only. The final verifier prices each spender at its own
    # cadence and compares a non-spending link. Slow attacks alone grant nothing.
    from .rage_pricing import snapshot_stacks
    supplied = best_eval.ok and snapshot_stacks(
        main_gem, best_eval.stats, _base_witnesses, game_data, supports=chosen,
        one_button=one_button, weapon_set=best_eval.active_weapon_set,
    ) > 0

    clear_candidates: list[GemInfo] = []
    # Full-catalog PoB2 in-Lua batch screening: probe ONLY legal obtainability-verified supports not already in
    # `candidates` (avoiding 200+ redundant BuildOutput() calls per pass while preserving 100% catalog coverage).
    if not _is_meta_trigger(main_gem) and not _is_meta_totem(main_gem) and (
        has_full_tree or len(candidates) < 18 or main_gem.name.lower() in ("summon spectre", "tamed companion")
    ):
        existing_names = {c.name for c in candidates}
        untested_legal_ids = [
            sg.id
            for sname in _valid_main_support_names
            if sname not in existing_names
            for sg in [game_data.support_gems_by_name.get(sname) or game_data.gems_by_name.get(sname)]
            if sg is not None and sg.is_support and sg.unlock_level <= max_gem_level and (allow_lin or not sg.is_lineage)
        ]
        batch_res = (
            worker.score_supports(
                candidate_ids=untested_legal_ids,
                socket_group_index=1,
                support_level=1,
                support_quality=0,
            )
            if untested_legal_ids
            else {}
        )
        batch_scores = (batch_res.get("scores") or {}) if isinstance(batch_res, dict) else {}
        batch_sups = list(batch_scores.values())
        if batch_sups:
            repeat_hit_names: set[str] = set()
            coverage_deltas: list[Any] = []
            try:
                from poe2_engine.clear_support_screen import classify_support_row_deltas
            except ImportError:
                classify_support_row_deltas = None
            if classify_support_row_deltas is not None and best_eval.ok and hasattr(best_eval.stats, "area_of_effect_mod"):
                row_deltas = classify_support_row_deltas(main_gem, best_eval.stats, batch_scores)
                for d in row_deltas:
                    if getattr(d, "is_repeat_hit_support", False):
                        repeat_hit_names.add(str(d.support_name))
                    if getattr(d, "is_coverage_support", False) and float(getattr(d, "pack_throughput_ratio", 0.0) or 0.0) > 1.15:
                        coverage_deltas.append(d)
                coverage_deltas.sort(
                    key=lambda d: (float(getattr(d, "pack_throughput_ratio", 0.0) or 0.0), str(getattr(d, "support_name", ""))),
                    reverse=True,
                )
            elif best_eval.ok and main_gem.name.lower() == "spark":
                from poe2_engine.spark_hits import paid_spark_multiplier

                base_st_sp = best_eval.stats
                base_sp_mult = paid_spark_multiplier(
                    main_gem.name,
                    float(getattr(base_st_sp, "skill_duration", 0.0) or 0.0),
                    float(getattr(base_st_sp, "projectile_speed_mod", 1.0) or 1.0),
                    float(getattr(base_st_sp, "projectile_count", 1.0) or 1.0),
                    action="screen_base",
                )
                for row in batch_sups:
                    r_dur = float(row.get("skillDuration", 0.0) or getattr(base_st_sp, "skill_duration", 0.0) or 0.0)
                    r_pspd = float(row.get("projectileSpeedMod", 0.0) or getattr(base_st_sp, "projectile_speed_mod", 1.0) or 1.0)
                    r_pcnt = float(row.get("projectileCount", 0.0) or getattr(base_st_sp, "projectile_count", 1.0) or 1.0)
                    r_mult = paid_spark_multiplier(main_gem.name, r_dur, r_pspd, r_pcnt, action="screen_row")
                    if r_mult > max(1.0, base_sp_mult) * 1.02:
                        r_nm_sp = str(row.get("name", "") or "")
                        if r_nm_sp:
                            repeat_hit_names.add(r_nm_sp)

            def _batch_support_eligible(r_name: str, *, require_new: bool = True) -> GemInfo | None:
                sg = game_data.support_gems_by_name.get(r_name) or game_data.gems_by_name.get(r_name)
                if sg is None or not sg.is_support or sg.name not in _valid_main_support_names:
                    return None
                if require_new and sg.name in existing_names:
                    return None
                if sg.unlock_level > max_gem_level or (sg.is_lineage and not allow_lin):
                    return None
                sl = sg.name.lower()
                if sl in ("minion instability", "hourglass") or ("grants_active_skill" in set(sg.tags) and not sg.is_lineage):
                    return None
                if "conditional" in set(sg.tags):
                    return None
                if sl in _SOLO_CAP_SUPPORTS and eff_max_supports > _SOLO_CAP_SUPPORTS[sl]:
                    return None
                if is_ci_build and sl in ("lifetap", "extraction"):
                    return None
                if is_minion_skill and _is_persistent_buff_only_sup(sg):
                    return None
                if "close combat" in sl and not (is_close_range_attack or is_minion_main):
                    return None
                if "caltrops" in sl and not is_spear_skill:
                    return None
                return sg

            for row in batch_sups:
                r_dps = float(row.get("dps", 0.0) or 0.0)
                r_name = str(row.get("name", "") or "")
                # A break provider can be neutral in the intact-Armour
                # batch and still cross the threshold in a full trial.
                raises_break = recheck_break and (
                    float(row.get("minionArmourBreak", 0) or 0) > best_eval.stats.minion_armour_break
                )
                raises_rage = recheck_break and (
                    float(row.get("minionRageOnHit", 0) or 0) > best_eval.stats.minion_rage_on_hit
                )
                is_repeat_hit = r_name in repeat_hit_names
                if r_dps <= best_raw_dps * 1.005 and not (raises_break or raises_rage or is_repeat_hit):
                    continue
                sg = _batch_support_eligible(r_name, require_new=True)
                if sg is None:
                    continue
                candidates.append(sg)
                existing_names.add(sg.name)

            if coverage_deltas:
                seen_clear: set[str] = set()
                for d in coverage_deltas:
                    d_name = str(getattr(d, "support_name", "") or "")
                    if not d_name or d_name in seen_clear:
                        continue
                    sg_c = _batch_support_eligible(d_name, require_new=False)
                    if sg_c is None:
                        continue
                    clear_candidates.append(sg_c)
                    seen_clear.add(sg_c.name)
                    if len(clear_candidates) >= 6:
                        break

    _partner_owns_shock = (not one_button) and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_SHOCK_ENABLERS)
    _partner_owns_chill = not one_button and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_CHILL_ENABLERS)
    _partner_owns_freeze = (not one_button) and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_FREEZE_ENABLERS)
    _partner_owns_ignite = (not one_button) and _has_unblocked_ailment_enabler(utility_groups, _SECONDARY_IGNITE_ENABLERS)
    _blocks_no_ele_ailments = (
        main_gem.name.lower() == "freezing trap"
        or ("herald of ice" in _sp_low_for_ef and "cold" in main_tags_eval and not _partner_owns_freeze)
        # Elemental Focus on Snipe itself makes the Ice Shot primer even more important.
        or (main_gem.name.lower() == "ice shot" and not one_button and not _partner_owns_freeze
            and any(
                g.get("name") == "Snipe" and g.get("enabled") is not False
                for grp in utility_groups or () if grp.get("enabled") is not False
                for g in grp.get("gems") or ()
            ))
        or ("herald of thunder" in _sp_low_for_ef and "lightning" in main_tags_eval and not _partner_owns_shock)
    )

    _coea_blocked_sups: set[str] = set()
    if _is_coea_payoff:
        from poe2_engine import energy_trigger as _et_mod

        _coea_blocked_sups = {n.lower() for n in _et_mod.NO_AILMENTS}

    # Calculated Traps disables proximity triggering, and Planned Fuse (`grenade_only_detonate_from_detonators`)
    # prevents grenades from exploding without a Detonator. Gate the final pool on a legal non-1-button Detonator.
    _has_trap_detonator = resolve_stat_set_conditions_from_groups(
        cfg, utility_groups, one_button=one_button, game_data=game_data
    )["has_detonator"]
    if not _has_trap_detonator:
        candidates = [c for c in candidates if c.name not in ("Calculated Traps", "Planned Fuse")]
    if clear_candidates and not _has_trap_detonator:
        clear_candidates = [c for c in clear_candidates if c.name not in ("Calculated Traps", "Planned Fuse")]

    _forbids_overabundance = (
        toads.doom_open(main_gem)
        and eff_max_supports > len(toads.DOOM_LINKS)
        and any(s.name in toads.DOOM_LINKS for s in required)
    )

    def _keep_legal_cand(c: GemInfo) -> bool:
        clow = c.name.lower()
        return (
            not (_blocks_brutality and "brutality" in clow)
            and not (not supplied and game_data.gem_has_skill_type(c, "ConsumesRage"))
            and not (_blocks_no_ele_ailments and clow in _NO_ELE_AILMENT_SUPPORTS)
            and clow not in _coea_blocked_sups
            and not (_forbids_overabundance and "overabundance" in clow)
        )

    candidates = [c for c in candidates if _keep_legal_cand(c)]
    if clear_candidates:
        clear_candidates = [c for c in clear_candidates if _keep_legal_cand(c)]

    def _cfg_for_support_trial(trial_sups: list[GemInfo]) -> dict[str, Any]:
        out_c = dict(cfg)
        out_c.pop("conditionFullMana", None)
        out_c.pop("conditionAbove90Mana", None)
        if any(s.name.lower() in _NO_ELE_AILMENT_SUPPORTS for s in trial_sups):
            if not _partner_owns_shock:
                out_c.pop("conditionEnemyShocked", None)
                out_c.pop("conditionEnemyLightningExposure", None)
            if not _partner_owns_chill:
                out_c.pop("conditionEnemyChilled", None)
            if not _partner_owns_freeze:
                out_c.pop("conditionEnemyFrozen", None)
                out_c.pop("conditionEnemyColdExposure", None)
            if not _partner_owns_ignite:
                out_c.pop("conditionEnemyIgnited", None)
                out_c.pop("conditionEnemyFireExposure", None)
        elif any(_support_blocks_ignite(s) for s in trial_sups) and not _partner_owns_ignite:
            out_c.pop("conditionEnemyIgnited", None)
        return out_c

    if support_allowance is not None:
        candidates = [s for s in candidates if _affordable_supports([s], support_allowance, economy, screen)]
        if clear_candidates:
            clear_candidates = [s for s in clear_candidates if _affordable_supports([s], support_allowance, economy, None)]

    # Phase 1: Pick pure DAMAGE supports first! Keep pure mana-cost supports (Lifetap / Efficiency / Inspiration)
    # out of the greedy damage-support loop so we NEVER double-tax main links with Lifetap + Efficiency II
    # or waste damage slots before gear/tree mana sustain is evaluated!
    damage_candidates = [
        sup for sup in candidates
        if sup.name.lower() not in _PURE_MANA_SUPPORTS
        and not (is_ci_build and sup.name.lower() in ("lifetap", "extraction"))
    ]

    _fast_accepts_gw = False
    if _needs_gw:
        import inspect as _inspect_opt

        try:
            _sig_fast = _inspect_opt.signature(worker.evaluate_skills_fast).parameters
            _fast_accepts_gw = (
                "include_group_witness" in _sig_fast
                or any(p.kind is _inspect_opt.Parameter.VAR_KEYWORD for p in _sig_fast.values())
            )
        except (TypeError, ValueError):
            _fast_accepts_gw = False

    def _call_eval_skills_fast(skills_arg, main_grp_arg, cfg_arg):
        if _needs_gw and _fast_accepts_gw:
            return worker.evaluate_skills_fast(
                skills_arg, main_grp_arg, cfg_arg, include_group_witness=True,
            )
        return worker.evaluate_skills_fast(skills_arg, main_grp_arg, cfg_arg)

    # Single-pass screening of damage candidate supports using fast Lua skill-only eval (keeps items/tree warm!)
    def _trial_evaluation(spec, links):
        nonlocal last_cfg
        from .spell_delivery import above_ninety_mana

        trial_cfg = spec["config"]
        result = _call_eval_skills_fast(spec["skills"], spec["mainSocketGroup"],
                                        trial_cfg if trial_cfg != last_cfg else None)
        last_cfg = trial_cfg
        if not result.ok:
            return result
        earned = {}
        if above_ninety_mana(result.stats, main_tags_eval, links, result.group_witnesses, utility_groups):
            earned["conditionAbove90Mana"] = True
        minion_stacks = minion_ramp_stacks(main_gem, result.stats)
        if minion_stacks:
            earned["multiplierMinionRage"] = minion_stacks
        if recheck_break and sustained_minion_break(main_gem, result.stats, _base_witnesses):
            earned["conditionEnemyArmourBroken"] = True
            stacks = smelting_stacks(main_gem, result.stats, result.group_witnesses or ())
            if stacks:
                earned["multiplierUruksSmeltingStacks"] = stacks
        if earned:
            last_cfg = dict(trial_cfg, **earned)
            result = _call_eval_skills_fast(spec["skills"], spec["mainSocketGroup"], last_cfg)
        return result

    # Compare against a baseline with the same threshold test. The batch
    # above deliberately saw intact Armour so it could not inherit payoffs.
    if recheck_break and best_eval.ok and (
        sustained_minion_break(main_gem, best_eval.stats, _base_witnesses)
        or minion_ramp_stacks(main_gem, best_eval.stats)
    ):
        best_eval = _trial_evaluation(base_spec, chosen)
        best_raw_dps = _eval_dps_metric(best_eval, enforce_mana=False)

    _life_cost_sup_names = {"lifetap", "atalui's bloodletting", "extraction"}
    from poe2_engine.verifier import has_unfunded_life_cost_drain

    marginal: list[tuple[float, GemInfo]] = []
    conditional = set()
    if screen is not None:
        screen["baseline"] = best_raw_dps
        screen["shortlist"] = [s.name for s in candidates]
    for sup in damage_candidates:
        if sup in required:
            continue
        sup_cfg = _cfg_for_support_trial([*required, sup])
        test_spec = _build_spec_dict(
            cls, asc, level, main_gem, [*required, sup], spirit_gems, gear, nodes, attribute_choices,
            tier.gem_level, tier.gem_quality, sup_cfg, utility_groups=utility_groups, game_data=game_data,
            main_count=main_count, one_button=one_button,
        )
        ev = _trial_evaluation(test_spec, [*required, sup])
        if ev.ok:
            if sup.name.lower() in _life_cost_sup_names and has_unfunded_life_cost_drain(ev.stats):
                if screen is not None:
                    screen["damage"][sup.name] = dict(dps=0.0, passed=False, reason="unfunded_life_cost_drain")
                continue
            s_dps = _eval_dps_metric(ev, enforce_mana=False)
            if screen is not None:
                screen["damage"][sup.name] = dict(dps=s_dps, passed=s_dps > best_raw_dps * 1.005)
                if getattr(ev.stats, "minion_rage_on_hit", 0):
                    from .minion_rage import minion_contact
                    trace = minion_contact(main_gem, ev.stats)
                    cap = trace.time_to_cap if trace else None
                    screen["damage"][sup.name].update(
                        minion_rage=ev.stats.minion_rage, minion_gain=ev.stats.minion_rage_on_hit,
                        minion_speed=ev.stats.minion_speed, minion_hit_chance=ev.stats.minion_hit_chance,
                        minion_cold_mean=trace.mean if trace else None,
                        minion_first_cap_s=cap + ev.stats.skill_cooldown if cap is not None else None,
                    )
            if s_dps > best_raw_dps * 1.005:
                gain = s_dps - best_raw_dps
                if sup.name in pref_set:
                    gain *= 1.0 + continuity_bonus
                marginal.append((gain, sup))
                if recheck_break and (
                    ev.stats.minion_rage_on_hit > best_eval.stats.minion_rage_on_hit
                    or ev.stats.minion_armour_break > best_eval.stats.minion_armour_break
                ):
                    conditional.add(sup.name)

        elif screen is not None:
            screen["damage"][sup.name] = dict(error=ev.error or "pob_eval_failed")

    marginal.sort(key=lambda x: x[0], reverse=True)

    def _is_poison_sup_name(sl: str) -> bool:
        return ("poison" in sl) or ("bursting plague" in sl) or ("corrosion" in sl)

    # Each independent branch starts at the same unlinked score. Only a
    # one-for-one exchange is compared against a completed stack.
    unlinked = best_raw_dps, best_eval

    def _greedy_stack(skip_brutality=False, *, exchange=None):
        nonlocal last_cfg
        loc_chosen: list[GemInfo] = list(required)
        loc_used: set[str] = set().union(*(_support_fams(game_data, s) for s in required))
        loc_dps, loc_eval = unlinked
        branch = "alternative" if skip_brutality else "ordinary"
        pool = enumerate(marginal, 1)
        if exchange is not None:
            slot, proposed, loc_dps, loc_eval = exchange
            loc_chosen = chosen[:slot] + chosen[slot + 1:]
            loc_used = set().union(*(_support_fams(game_data, link) for link in loc_chosen))
            branch = "exchange"
            pool = [proposed]
        for rank, (gain, sup) in pool:
            attempt = {}
            if screen is not None:
                attempt.update(support=sup.name, incumbent=[g.name for g in loc_chosen], before=loc_dps,
                               rank=rank, gain=gain, limit=eff_max_supports, threshold=loc_dps * 1.002,
                               branch=branch)
                if exchange is not None:
                    attempt.update(replacing=chosen[slot].name, incumbent=[g.name for g in chosen])
                screen.setdefault("stack", []).append(attempt)
            if len(loc_chosen) >= eff_max_supports:
                if screen is None:
                    break
                attempt["status"] = "sockets_full"
                continue
            sup_low = sup.name.lower()
            if skip_brutality and "brutality" in sup_low:
                attempt["status"] = "alternative_branch"
                continue
            # Enforce PoB2 gemFamily mutual exclusion (handles Bleed I-IV, Arbiter's Ignition, and all 49 cross-name groups!)
            fams = _support_fams(game_data, sup)
            if fams & loc_used:
                attempt["status"] = "family_conflict"
                continue
            # Never stack two mana-sustain supports together (e.g. Defy II + Efficiency II / Lifetap)
            if sup_low in _MANA_SUSTAIN_SUPPORTS and any(s.name.lower() in _MANA_SUSTAIN_SUPPORTS for s in loc_chosen):
                attempt["status"] = "second_sustain_support"
                continue
            # BUG-S2: Never stack Biting Frost alongside Brutality!
            if "biting frost" in sup_low and any("brutality" in s.name.lower() for s in loc_chosen):
                attempt["status"] = "incompatible_damage"
                continue
            if "brutality" in sup_low and any("biting frost" in s.name.lower() for s in loc_chosen):
                attempt["status"] = "incompatible_damage"
                continue
            # PoE2 Brutality disables Chaos damage, which zeroes out Poison — enforce Brutality vs Poison mutual exclusion!
            if _is_poison_sup_name(sup_low) and any("brutality" in s.name.lower() for s in loc_chosen):
                attempt["status"] = "incompatible_damage"
                continue
            if "brutality" in sup_low and any(_is_poison_sup_name(s.name.lower()) for s in loc_chosen):
                attempt["status"] = "incompatible_damage"
                continue
            trial = loc_chosen + [sup]
            if not _affordable_supports(trial, support_allowance, economy, screen):
                attempt["status"] = "over_budget"
                continue
            trial_cfg = _cfg_for_support_trial(trial)
            spec = _build_spec_dict(
                cls, asc, level, main_gem, trial, spirit_gems, gear, nodes, attribute_choices,
                tier.gem_level, tier.gem_quality, trial_cfg, utility_groups=utility_groups, game_data=game_data,
                main_count=main_count, one_button=one_button,
            )
            ev = _trial_evaluation(spec, trial)
            if not ev.ok:
                attempt.update(status="evaluation_failed", reason=ev.error)
            if ev.ok:
                if sup_low in _life_cost_sup_names and has_unfunded_life_cost_drain(ev.stats):
                    attempt.update(status="unfunded_life_cost_drain")
                    continue
                s_dps = _eval_dps_metric(ev, enforce_mana=False)
                # Freeze-consuming payoff supports (e.g. Biting Frost I/II) grant SkillConsumesFreeze:
                # only 1 single hit consumes each Boss Freeze cycle! Evaluate paid single-consumption duty-cycle DPS
                # so rapid-fire skills never treat single-hit freeze consumption as 100% continuous Frozen uptime.
                if any(game_data.gem_has_skill_type(s_t, "SkillConsumesFreeze") for s_t in trial) and not game_data.gem_has_skill_type(main_gem, "SkillConsumesFreeze"):
                    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

                    paid_bf = evaluate_paid_boss_cycle(
                        main_gem=main_gem,
                        main_supports=trial,
                        stats=ev.stats,
                        group_witnesses=_base_witnesses,
                        game_data=game_data,
                        one_button=one_button,
                        unfrozen_fallback_dps=loc_dps,
                    )
                    s_dps = paid_bf.realized_paid_dps / max(1.0, paid_bf.shotgun_overlap)
                attempt.update(status="accepted" if s_dps > loc_dps * 1.002 else "below_gain", dps=s_dps)
                if s_dps > loc_dps * 1.002:
                    loc_chosen = trial
                    loc_used.update(fams)
                    loc_dps = s_dps
                    loc_eval = ev
        return loc_chosen, loc_used, loc_dps, loc_eval

    chosen, used_names, best_raw_dps, best_eval = _greedy_stack(skip_brutality=False)
    # If Brutality won slot #1 while a Poison support was also a strong marginal candidate (e.g. Shield Wall
    # dual-ailment Bleed III + Poison III), also evaluate the non-Brutality branch live and keep the true DPS winner!
    if any("brutality" in s.name.lower() for s in chosen) and any(_is_poison_sup_name(s.name.lower()) for _, s in marginal):
        alt_chosen, alt_used, alt_dps, alt_eval = _greedy_stack(skip_brutality=True)
        if alt_dps > best_raw_dps * 1.005:
            chosen, used_names, best_raw_dps, best_eval = alt_chosen, alt_used, alt_dps, alt_eval

    # A conditional provider may rank below a flat multiplier in isolation
    # and beat it after other links change hit cadence. Try at most two
    # providers, replacing each socket against the same frozen stack.
    if conditional and len(chosen) == eff_max_supports and chosen:
        equipped = {link.name for link in chosen}
        offers = [pair for pair in enumerate(marginal, 1)
                  if pair[1][1].name in conditional - equipped]
        winner = (chosen, used_names, best_raw_dps, best_eval)
        for offer in offers[:2]:
            for slot in range(len(required), len(chosen)):
                result = _greedy_stack(exchange=(slot, offer, best_raw_dps, best_eval))
                if len(result[0]) == len(chosen) and result[2] > winner[2]:
                    winner = result
        chosen, used_names, best_raw_dps, best_eval = winner
    if screen is not None:
        screen["damage_winner"] = dict(links=[g.name for g in chosen], dps=best_raw_dps)

    # Phase 2: Post-stack single-slot mana-sustain safeguard (ZERO Lifetap+Efficiency double-tax; ZERO Lifetap on CI!).
    # Only trigger when mana is genuinely unsustainable AFTER gear/tree regen+leech (higher bar pre-tree so
    # healthy builds don't waste damage slots before tree mana nodes are allocated!).
    mana_trigger_thresh = 1.08 if has_full_tree else 1.45
    already_has_mana_sup = any(s.name.lower() in _MANA_SUSTAIN_SUPPORTS for s in chosen)
    needs_repair = best_eval.ok and not already_has_mana_sup and _mana_deficit_ratio(best_eval) > mana_trigger_thresh
    if needs_repair and not reserve_mana and any(g.index == 1 and g.chaos_debuff_dps and g.duration for g in _base_witnesses):
        # The fast worker can hold a rejected trial. Re-evaluate the exact
        # retained links before deciding whether cast spam predicts a deficit.
        from .rotation_optimizer import paid_debuff_cycle

        retained = _build_spec_dict(
            cls, asc, level, main_gem, chosen, spirit_gems, gear, nodes, attribute_choices,
            tier.gem_level, tier.gem_quality, cfg, utility_groups=utility_groups, game_data=game_data,
            main_count=main_count, one_button=one_button,
        )
        checked = _trial_evaluation(retained, chosen)
        cycle = paid_debuff_cycle(checked.stats, worker.witness_groups(), one_button) if checked.ok else None
        if cycle is not None and cycle.realized_paid_dps > 0 and cycle.mana_throttle_mult >= 1.0 - 1e-8:
            needs_repair = False
            if screen is not None:
                screen["refresh_payment"] = dict(links=[g.name for g in chosen], spend=cycle.cycle_mana,
                                                 paid_dps=cycle.realized_paid_dps,
                                                 spam_ratio=_mana_deficit_ratio(best_eval), result="no_wait")
    if needs_repair:
        cur_sust_dps = _eval_dps_metric(best_eval, enforce_mana=True)
        cur_deficit = _mana_deficit_ratio(best_eval)
        primary_mana_names: tuple[str, ...] = (
            ("Efficiency II", "Defy II", "Inspiration", "Efficiency I")
            if is_attack_main
            else ("Efficiency II", "Inspiration", "Efficiency I")
        )

        def _try_mana_sub(ms_name: str) -> tuple[list[GemInfo], set[str], EvaluationResult, float] | None:
            nonlocal last_cfg
            ms_gem = game_data.support_gems_by_name.get(ms_name) or game_data.gems_by_name.get(ms_name)
            if not (ms_gem and ms_gem.is_support and ms_gem.unlock_level <= max_gem_level):
                return None
            if is_ci_build and ms_gem.name.lower() == "lifetap":
                return None
            ms_fams = _support_fams(game_data, ms_gem)
            if ms_fams & used_names:
                return None
            # Test appending if an empty socket exists, else replacing each NON-REQUIRED active support
            # (never evict verified atomic links such as Doedre's Undoing + Imminent Doom + Spell Cascade!).
            candidate_trials: list[list[GemInfo]] = []
            if len(chosen) < eff_max_supports:
                candidate_trials.append(chosen + [ms_gem])
            elif len(chosen) > len(required):
                for drop_idx in range(len(chosen) - 1, len(required) - 1, -1):
                    candidate_trials.append(chosen[:drop_idx] + chosen[drop_idx + 1 :] + [ms_gem])
            best_sub: tuple[list[GemInfo], set[str], EvaluationResult, float] | None = None
            for trial_ms in candidate_trials:
                if not _affordable_supports(trial_ms, support_allowance, economy, screen):
                    continue
                spec_ms = _build_spec_dict(
                    cls, asc, level, main_gem, trial_ms, spirit_gems, gear, nodes, attribute_choices,
                    tier.gem_level, tier.gem_quality, cfg, utility_groups=utility_groups, game_data=game_data,
                    main_count=main_count, one_button=one_button,
                )
                ev_ms = _trial_evaluation(spec_ms, trial_ms)
                if not ev_ms.ok:
                    if screen is not None:
                        screen.setdefault("mana_trials", []).append(dict(
                            links=[g.name for g in trial_ms], error=ev_ms.error or "pob_eval_failed"))
                    continue
                if ms_gem.name.lower() in _life_cost_sup_names and has_unfunded_life_cost_drain(ev_ms.stats):
                    if screen is not None:
                        screen.setdefault("mana_trials", []).append(dict(
                            links=[g.name for g in trial_ms], error="unfunded_life_cost_drain"))
                    continue
                s_dps_ms = _eval_dps_metric(ev_ms, enforce_mana=True)
                if screen is not None:
                    screen.setdefault("mana_trials", []).append(dict(
                        links=[g.name for g in trial_ms], spam_dps=s_dps_ms,
                        spam_ratio=_mana_deficit_ratio(ev_ms)))
                if s_dps_ms <= 0.0:
                    continue
                if best_sub is None or s_dps_ms > best_sub[3]:
                    new_fams: set[str] = set()
                    for s in trial_ms:
                        new_fams.update(_support_fams(game_data, s))
                    best_sub = (trial_ms, new_fams, ev_ms, s_dps_ms)
            return best_sub

        # Try Efficiency II / Defy II / Inspiration / Efficiency I strictly BEFORE Lifetap!
        best_non_lt: tuple[list[GemInfo], set[str], EvaluationResult, float] | None = None
        for ms_name in primary_mana_names:
            sub = _try_mana_sub(ms_name)
            if sub is not None and (best_non_lt is None or sub[3] > best_non_lt[3]):
                best_non_lt = sub
                if _mana_deficit_ratio(sub[2]) <= 1.02 and sub[3] >= cur_sust_dps * 1.02:
                    break

        picked_sub: tuple[list[GemInfo], set[str], EvaluationResult, float] | None = None
        accept_mult = 0.98 if cur_deficit > 1.25 else 1.02
        if best_non_lt is not None and best_non_lt[3] >= cur_sust_dps * accept_mult and _mana_deficit_ratio(best_non_lt[2]) < cur_deficit * 0.92:
            picked_sub = best_non_lt

        # Only consider Lifetap as an absolute last resort when NOT CI, mana is severely unsustainable (> 1.45),
        # life recovery is real (never drain a zero-leech Evasion Bow build dry!),
        # and Efficiency II / Defy II failed to bring mana deficit <= 1.25!
        _lt_life_rec = (
            max(0.0, float(getattr(best_eval.stats, "life_regen", 0.0) or 0.0))
            + max(0.0, float(getattr(best_eval.stats, "life_leech_rate", 0.0) or 0.0))
            + max(0.0, float(getattr(best_eval.stats, "life_on_hit_rate", 0.0) or 0.0))
        )
        _is_low_rec_ranged_ev = (
            is_attack_main
            and asc_low != "blood mage"
            and _lt_life_rec < 45.0
        )
        lt_needed = (
            not is_ci_build
            and not _is_low_rec_ranged_ev
            and cur_deficit > 1.45
            and (picked_sub is None or _mana_deficit_ratio(picked_sub[2]) > 1.25)
        )
        if lt_needed:
            sub_lt = _try_mana_sub("Lifetap")
            if sub_lt is not None:
                ref_dps = picked_sub[3] if picked_sub is not None else cur_sust_dps
                if sub_lt[3] > ref_dps * 1.08:
                    picked_sub = sub_lt

        if screen is not None:
            screen["mana_decision"] = dict(
                incumbent=[g.name for g in chosen], spam_dps=cur_sust_dps, spam_ratio=cur_deficit,
                minimum_dps=cur_sust_dps * accept_mult, maximum_ratio=cur_deficit * 0.92,
                best_non_lifetap=[g.name for g in best_non_lt[0]] if best_non_lt else [],
                lifetap_considered=lt_needed, replaced=picked_sub is not None)
        if picked_sub is not None:
            chosen, used_names, best_eval, _ = picked_sub

    # Fill remaining empty sockets on Doedre's Undoing curse builds so they never stall at 3-4 links
    # (e.g. before Windscream boots are applied or when remaining curse-compatible supports are cast-rate/utility).
    if toads.carries(main_gem) and len(chosen) < eff_max_supports:
        cur_fams: set[str] = set()
        for s in chosen:
            cur_fams.update(_support_fams(game_data, s))
        cur_dps_fill = _eval_dps_metric(best_eval, enforce_mana=False) if best_eval.ok else 0.0
        fill_pool = [s for s in damage_candidates if s not in chosen] + [
            s for s in candidates if s not in chosen and s not in damage_candidates
        ]
        for f_sup in fill_pool:
            if len(chosen) >= eff_max_supports:
                break
            f_low = f_sup.name.lower()
            if f_low in _MANA_SUSTAIN_SUPPORTS and any(s.name.lower() in _MANA_SUSTAIN_SUPPORTS for s in chosen):
                continue
            f_fams = _support_fams(game_data, f_sup)
            if f_fams & cur_fams:
                continue
            trial_fill = chosen + [f_sup]
            if not _affordable_supports(trial_fill, support_allowance, economy, screen):
                continue
            spec_fill = _build_spec_dict(
                cls, asc, level, main_gem, trial_fill, spirit_gems, gear, nodes, attribute_choices,
                tier.gem_level, tier.gem_quality, _cfg_for_support_trial(trial_fill),
                utility_groups=utility_groups, game_data=game_data,
                main_count=main_count, one_button=one_button,
            )
            ev_fill = _trial_evaluation(spec_fill, trial_fill)
            if not ev_fill.ok:
                continue
            if f_low in _life_cost_sup_names and has_unfunded_life_cost_drain(ev_fill.stats):
                continue
            fill_dps = _eval_dps_metric(ev_fill, enforce_mana=False)
            if cur_dps_fill > 0.0 and fill_dps < cur_dps_fill * 0.995:
                continue
            chosen = trial_fill
            cur_fams.update(f_fams)
            best_eval = ev_fill
            cur_dps_fill = max(cur_dps_fill, fill_dps)

    # Phase 3 (2D): Compact pack-clear support swap check when no separate Set-2 clear skill is assigned.
    _has_separate_clear_skill = any(
        grp.get("enabled", True)
        and str(grp.get("label", "") or "").strip().lower().startswith(("clear", "set-2 clear"))
        for grp in (utility_groups or ())
    )
    if (
        screen_clear_supports
        and not _is_meta_trigger(main_gem)
        and clear_candidates
        and len(chosen) >= 2
        and not _has_separate_clear_skill
        and best_eval.ok
    ):
        try:
            from poe2_engine.clear_support_screen import screen_clear_support_swaps
        except ImportError:
            screen_clear_support_swaps = None
        if screen_clear_support_swaps is not None:
            import inspect as _inspect_cs

            _can_run_clear_swap = True
            if getattr(screen_clear_support_swaps, "__module__", "") == "poe2_engine.clear_support_screen":
                try:
                    _w_fast_params = _inspect_cs.signature(worker.evaluate_skills_fast).parameters
                    _w_has_varkw = any(
                        p.kind is _inspect_cs.Parameter.VAR_KEYWORD for p in _w_fast_params.values()
                    )
                    if not _w_has_varkw and not (
                        {"include_group_witness", "include_exports"} <= set(_w_fast_params)
                    ):
                        _can_run_clear_swap = False
                except (TypeError, ValueError, AttributeError):
                    _can_run_clear_swap = False
            if _can_run_clear_swap:
                clear_spec = _build_spec_dict(
                    cls, asc, level, main_gem, chosen, spirit_gems, gear, nodes, attribute_choices,
                    tier.gem_level, tier.gem_quality, _cfg_for_support_trial(chosen), utility_groups=utility_groups,
                    game_data=game_data, main_count=main_count, one_button=one_button,
                )
                swap_kwargs: dict[str, Any] = {
                    "tier": tier,
                    "economy": economy,
                    "support_allowance": support_allowance,
                }
                try:
                    _cs_params = _inspect_cs.signature(screen_clear_support_swaps).parameters
                    _cs_varkw = any(
                        p.kind is _inspect_cs.Parameter.VAR_KEYWORD for p in _cs_params.values()
                    )
                    if _payoff_active and (_cs_varkw or "payoff_ctx" in _cs_params):
                        swap_kwargs["payoff_ctx"] = payoff_ctx
                    if required and (_cs_varkw or "required_supports" in _cs_params):
                        swap_kwargs["required_supports"] = [s.name for s in required]
                    if upkeep_mana > 0.0 and (_cs_varkw or "upkeep_mana" in _cs_params):
                        swap_kwargs["upkeep_mana"] = upkeep_mana
                except (TypeError, ValueError):
                    pass
                swap_res = screen_clear_support_swaps(
                    worker,
                    game_data,
                    clear_spec,
                    main_gem,
                    chosen,
                    clear_candidates,
                    **swap_kwargs,
                )
                if swap_res is not None:
                    swapped_sups, swap_meta = swap_res
                    if swapped_sups and [s.name for s in swapped_sups] != [s.name for s in chosen]:
                        meta_eval = (
                            swap_meta
                            if isinstance(swap_meta, EvaluationResult)
                            else (swap_meta.get("evaluation") if isinstance(swap_meta, dict) else None)
                        )
                        if isinstance(meta_eval, EvaluationResult) and meta_eval.ok:
                            chosen = list(swapped_sups)
                            best_eval = meta_eval
                        else:
                            swapped_spec = _build_spec_dict(
                                cls, asc, level, main_gem, list(swapped_sups), spirit_gems, gear, nodes, attribute_choices,
                                tier.gem_level, tier.gem_quality, _cfg_for_support_trial(list(swapped_sups)),
                                utility_groups=utility_groups, game_data=game_data,
                                main_count=main_count, one_button=one_button,
                            )
                            ev_swap = _trial_evaluation(swapped_spec, list(swapped_sups))
                            if ev_swap.ok:
                                chosen = list(swapped_sups)
                                best_eval = ev_swap
                        if screen is not None and isinstance(swap_meta, dict):
                            screen["clear_swap"] = {
                                k: v for k, v in swap_meta.items() if k != "evaluation"
                            }

    if screen is not None:
        screen["selected"] = [s.name for s in chosen]
    return chosen, best_eval


_CAPTURED_MINION_PATCH_SHORTLIST: dict[tuple[str, str, bool], list[str]] = {}


def optimize_captured_minion_and_supports(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    level: int,
    main_gem: GemInfo,
    cur_supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear: GearPlan,
    nodes: list[int],
    attribute_choices: dict[str, int],
    tier: BudgetTier,
    config: dict[str, Any] | None = None,
    utility_groups: list[dict[str, Any]] | None = None,
    one_button: bool = False,
    rng: Any | None = None,
    top_k_finalists: int = 5,
    full_catalog: bool = False,
    support_allowance: float | None = None,
    economy: EconomySnapshot | None = None,
) -> tuple[Any | None, list[GemInfo], int, list[dict[str, Any]], EvaluationResult | None, list[dict[str, Any]]]:
    """Jointly discover the mathematically optimal `(Spectre/Beast, 5-Link Supports, Army Count, Matched Curse)`.

    1. Screens the full PoB2 bindable catalog (`558` Spectres / `188` Beasts) unlinked in LuaJIT at exact
       Spirit-legal army counts (caching a diverse Top-54 patch shortlist across `(style, dominantElement)` buckets
       per worker process + 8 random explorers per episode so per-episode screening stays sub-second, while
       `full_catalog=True` sweeps every monster directly).
    2. Selects `top_k_finalists` diverse finalists across `(style, dominantElement)` buckets (proj_attack,
       proj_spell, area_spell, melee x Physical/Fire/Cold/Lightning/Chaos) plus the current minion baseline.
    3. For each finalist, aligns the utility curse to its element, runs `optimize_support_gems` (`ENGINE_SCORE_SUPPORTS`)
       to discover that monster's exact mathematical 5-Link support combo, solves post-support Spirit-legal army
       count (`_solve_exact_minion_count`), and returns the true supported-army-DPS winner + finalist leaderboard.
    """
    import copy

    mlow = main_gem.name.lower()
    is_beast = mlow == "tamed companion"
    allow_unique = is_beast and (asc.name.strip().lower() == "spirit walker")
    all_cands = candidate_captured_minions(
        game_data, main_gem, ascendancy_name=asc.name, max_candidates=0, dedup_by_name=False
    )
    if not all_cands:
        return None, list(cur_supports), 1, list(utility_groups or ()), None, []

    all_ids = [c.id for c in all_cands]
    cfg_base = dict(config or HONEST_BOSS_CONFIG)
    base_utils = copy.deepcopy(list(utility_groups or ()))
    cur_mid = str(getattr(gear, "skill_minion_id", "") or "").strip()
    if not cur_mid or cur_mid not in game_data.captured_minions_by_id:
        cur_mid = all_ids[0]
        gear.skill_minion_id = cur_mid

    # Neutralize offensive curse during unlinked catalog screening so Vulnerability does not unfairly favor Physical over Elemental/Chaos!
    neutral_utils = [
        g for g in base_utils
        if not str(g.get("label", "")).strip().lower().startswith("curse (")
    ]
    probe_spec = _build_spec_dict(
        cls, asc, level, main_gem, [], spirit_gems, gear, nodes, attribute_choices,
        tier.gem_level, tier.gem_quality, cfg_base, utility_groups=neutral_utils,
        game_data=game_data, main_count=1, one_button=one_button,
    )
    ev_probe = worker.evaluate_spec(probe_spec)
    if not ev_probe.ok:
        return game_data.captured_minions_by_id.get(cur_mid), list(cur_supports), 1, base_utils, ev_probe, []

    cache_key = (str(game_data.tree_version), mlow, allow_unique)
    if full_catalog or cache_key not in _CAPTURED_MINION_PATCH_SHORTLIST:
        full_res = worker.rank_captured_minions(all_ids, is_beast=is_beast, strip_supports=True)
        full_ranked = list(full_res.get("ranked") or []) if isinstance(full_res, dict) else []
        if full_ranked and cache_key not in _CAPTURED_MINION_PATCH_SHORTLIST:
            shortlist: list[str] = []
            seen_sl: set[str] = set()
            for r in full_ranked[:18]:
                rid = str(r.get("id") or "")
                if rid and rid not in seen_sl:
                    seen_sl.add(rid)
                    shortlist.append(rid)
            bucket_counts: dict[tuple[str, str], int] = {}
            for r in full_ranked:
                rid = str(r.get("id") or "")
                if not rid or rid in seen_sl:
                    continue
                bkey = (str(r.get("style") or "melee"), str(r.get("dominantElement") or "Physical"))
                if bucket_counts.get(bkey, 0) < 4:
                    bucket_counts[bkey] = bucket_counts.get(bkey, 0) + 1
                    seen_sl.add(rid)
                    shortlist.append(rid)
                if len(shortlist) >= 56:
                    break
            if is_beast and len(shortlist) < 56:
                for cm_b in all_cands:
                    if cm_b.recommended and cm_b.skill_count >= 3 and cm_b.id not in seen_sl:
                        seen_sl.add(cm_b.id)
                        shortlist.append(cm_b.id)
                        if len(shortlist) >= 56:
                            break
            _CAPTURED_MINION_PATCH_SHORTLIST[cache_key] = shortlist
        ranked_rows = full_ranked
    else:
        cached_sl = list(_CAPTURED_MINION_PATCH_SHORTLIST[cache_key])
        screen_ids: list[str] = []
        seen_sc: set[str] = set()
        for rid in ([cur_mid] + cached_sl[:26]):
            if rid and rid not in seen_sc and rid in game_data.captured_minions_by_id:
                seen_sc.add(rid)
                screen_ids.append(rid)
        rem_pool = [rid for rid in all_ids if rid not in seen_sc]
        if rem_pool:
            if rng is not None:
                explorers = rng.sample(rem_pool, min(8, len(rem_pool)))
            else:
                explorers = rem_pool[:8]
            screen_ids.extend(explorers)
        sub_res = worker.rank_captured_minions(screen_ids, is_beast=is_beast, strip_supports=True)
        ranked_rows = list(sub_res.get("ranked") or []) if isinstance(sub_res, dict) else []

    if not ranked_rows:
        return game_data.captured_minions_by_id.get(cur_mid), list(cur_supports), 1, base_utils, ev_probe, []

    # Select diverse finalists across (style, dominantElement) buckets so projectile/spell/elemental Spectres
    # with superlinear support combos (Multishot II / Wildshards II / Rakiata's Flow / Concentrated Area) compete fairly!
    finalist_rows: list[dict[str, Any]] = []
    seen_fin: set[str] = set()
    for r in ranked_rows[:2]:
        rid = str(r.get("id") or "")
        if rid and rid not in seen_fin:
            seen_fin.add(rid)
            finalist_rows.append(r)
    seen_buckets: set[tuple[str, str]] = set()
    for r in ranked_rows:
        if len(finalist_rows) >= max(2, top_k_finalists):
            break
        rid = str(r.get("id") or "")
        if not rid or rid in seen_fin:
            continue
        bkey = (str(r.get("style") or "melee"), str(r.get("dominantElement") or "Physical"))
        if bkey not in seen_buckets:
            seen_buckets.add(bkey)
            seen_fin.add(rid)
            finalist_rows.append(r)
    for r in ranked_rows:
        if len(finalist_rows) >= max(2, top_k_finalists):
            break
        rid = str(r.get("id") or "")
        if rid and rid not in seen_fin:
            seen_fin.add(rid)
            finalist_rows.append(r)
    if cur_mid and cur_mid not in seen_fin:
        cur_row = next((r for r in ranked_rows if str(r.get("id") or "") == cur_mid), None)
        if cur_row is not None and len(finalist_rows) < max(3, top_k_finalists + 1):
            finalist_rows.append(cur_row)
            seen_fin.add(cur_mid)

    allow_lin = is_lineage_allowed_for_tier(getattr(tier, "name", ""), int(level))

    def _utils_for_element(dom_elem: str, strip_ele_curse_for_rakiata_probe: bool = False) -> list[dict[str, Any]]:
        if strip_ele_curse_for_rakiata_probe and dom_elem in ("Fire", "Cold", "Lightning"):
            return strip_rakiata_conflicting_utilities(base_utils)
        fake_shares = {"Physical": 0.0, "Fire": 0.0, "Cold": 0.0, "Lightning": 0.0, "Chaos": 0.0}
        fake_shares[dom_elem if dom_elem in fake_shares else "Physical"] = 1.0
        return prune_unwitnessed_utility_groups(
            copy.deepcopy(base_utils), cfg_base, damage_shares=fake_shares, game_data=game_data, has_rakiatas_flow=False
        )

    best_tuple: tuple[float, Any, list[GemInfo], int, list[dict[str, Any]], EvaluationResult] | None = None
    leaderboard: list[dict[str, Any]] = []
    orig_gear_mid = gear.skill_minion_id

    try:
        for f_row in finalist_rows:
            fid = str(f_row.get("id") or "")
            c_info = game_data.captured_minions_by_id.get(fid)
            if c_info is None:
                continue
            gear.skill_minion_id = fid
            dom_el = str(f_row.get("dominantElement") or "Physical")
            # When Lineage supports are allowed on an Elemental Spectre, strip Ele Weakness during support search
            # so Rakiata's Flow sees the true +50% -> -50% Pinnacle resistance inversion; restore Ele Weakness after if Rakiata wasn't picked!
            probe_utils_f = _utils_for_element(dom_el, strip_ele_curse_for_rakiata_probe=allow_lin)
            f_sups, _ = optimize_support_gems(
                worker, game_data, cls, asc, level, main_gem, spirit_gems, gear,
                nodes, attribute_choices, tier, max_supports=tier.support_slots,
                candidate_limit=32, config=cfg_base, utility_groups=probe_utils_f,
                one_button=one_button, main_count=1, support_allowance=support_allowance, economy=economy,
            )
            has_rak = any(s.name.lower() == "rakiata's flow" for s in f_sups)
            final_utils_f = (
                strip_rakiata_conflicting_utilities(base_utils)
                if has_rak
                else _utils_for_element(dom_el, strip_ele_curse_for_rakiata_probe=False)
            )
            cnt_probe_spec = _build_spec_dict(
                cls, asc, level, main_gem, f_sups, spirit_gems, gear, nodes, attribute_choices,
                tier.gem_level, tier.gem_quality, cfg_base, utility_groups=final_utils_f,
                game_data=game_data, main_count=1, one_button=one_button,
            )
            exact_cnt = 1 if is_beast else _solve_exact_minion_count(worker, cnt_probe_spec)
            final_cfg_f = infer_earned_config(
                HONEST_BOSS_CONFIG, main_gem, spirit_gems, final_utils_f,
                main_count=exact_cnt, one_button=one_button, supports=f_sups, gear=gear,
            )
            cnt_probe_spec["skills"][0]["gems"][0]["count"] = exact_cnt
            cnt_probe_spec["config"] = final_cfg_f
            ev_fin = worker.evaluate_spec(cnt_probe_spec)
            if not ev_fin.ok:
                continue
            # Final damage-share curse alignment check against witnessed supported stats
            aligned_utils = prune_unwitnessed_utility_groups(
                final_utils_f, final_cfg_f, damage_shares=ev_fin.stats.damage_shares(),
                game_data=game_data, has_rakiatas_flow=has_rak,
            )
            if aligned_utils != final_utils_f:
                final_utils_f = aligned_utils
                cnt_probe_spec = _build_spec_dict(
                    cls, asc, level, main_gem, f_sups, spirit_gems, gear, nodes, attribute_choices,
                    tier.gem_level, tier.gem_quality, final_cfg_f, utility_groups=final_utils_f,
                    game_data=game_data, main_count=exact_cnt, one_button=one_button,
                )
                ev_fin2 = worker.evaluate_spec(cnt_probe_spec)
                if ev_fin2.ok:
                    ev_fin = ev_fin2
            sup_army_dps = float(ev_fin.stats.effective_dps or 0.0)
            unlinked_army_dps = float(f_row.get("armyDps", 0.0) or 0.0)
            leaderboard.append({
                "id": fid,
                "name": c_info.name,
                "sub_skill": str(f_row.get("subSkillName") or ""),
                "style": str(f_row.get("style") or ""),
                "dominant_element": dom_el,
                "spirit_cost_each": float(f_row.get("spiritCostEach", c_info.spectre_reservation) or 0.0),
                "legal_count": exact_cnt,
                "unlinked_unit_dps": float(f_row.get("dpsPerUnit", 0.0) or 0.0),
                "unlinked_army_dps": unlinked_army_dps,
                "supported_army_dps": round(sup_army_dps, 1),
                "supported_unit_dps": round(sup_army_dps / max(1, exact_cnt), 1),
                "support_combo_mult": round(sup_army_dps / max(1.0, unlinked_army_dps), 2),
                "supports": [s.name for s in f_sups],
                "spirit_unreserved": round(float(ev_fin.stats.spirit_unreserved or 0.0), 1),
            })
            if best_tuple is None or sup_army_dps > best_tuple[0]:
                best_tuple = (sup_army_dps, c_info, f_sups, exact_cnt, final_utils_f, ev_fin)
    finally:
        gear.skill_minion_id = orig_gear_mid

    leaderboard.sort(key=lambda r: float(r["supported_army_dps"]), reverse=True)
    if best_tuple is None:
        return game_data.captured_minions_by_id.get(cur_mid), list(cur_supports), 1, base_utils, ev_probe, leaderboard
    _, win_info, win_sups, win_cnt, win_utils, win_ev = best_tuple
    gear.skill_minion_id = win_info.id
    return win_info, win_sups, win_cnt, win_utils, win_ev, leaderboard


def optimize_spirit_gems(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    supports: list[GemInfo],
    cur_spirit_gems: list[GemInfo],
    gear: GearPlan,
    nodes: list[int],
    attribute_choices: dict[str, int],
    tier: BudgetTier,
    baseline_eval: EvaluationResult,
    baseline_score: BuildScore,
    utility_groups: list[dict[str, Any]] | None = None,
    main_count: int = 1,
    one_button: bool = False,
    combo_pair: ComboPair | None = None,
    combo_rotation_mult: float = 1.0,
    playstyle: str = "balanced",
    candidate_limit: int = 10,
    trace: dict | None = None,
    experimental_search: bool = False,
) -> tuple[list[GemInfo], EvaluationResult, BuildScore, dict[str, Any]]:
    """Live Headless PoB2 Spirit Gem Optimizer: tests archetype-compatible Spirit gems (Mirage Archer,
    Elemental Conflux, Eternal Rage, Magma Barrier, Heralds, Blink, etc.) within actual Spirit budget.
    """
    tags = set(main_gem.tags)
    mlow = main_gem.name.lower()
    ps = normalize_playstyle(playstyle)
    # Ghost Dance recovers ES equal to 5% of Evasion Rating on Hit — requires BOTH ES (>=250) AND Evasion (>=600 or >=8% evade)!
    if baseline_eval.ok:
        _b_es = float(getattr(baseline_eval.stats, "energy_shield", 0.0) or 0.0)
        _b_ev = float(getattr(baseline_eval.stats, "evasion", 0.0) or 0.0)
        _b_ev_pct = float(getattr(baseline_eval.stats, "evade_chance", 0.0) or 0.0)
        has_es_for_ghost_dance = _b_es >= 250.0 and (_b_ev >= 600.0 or _b_ev_pct >= 8.0)
    else:
        has_es_for_ghost_dance = gear.defense_profile in ("evasion_es", "ci_evasion_es")
    has_neg_life_regen = (
        baseline_eval.ok
        and (
            float(getattr(baseline_eval.stats, "life_regen", 0.0) or 0.0) < -1.0
            or (
                float(getattr(baseline_eval.stats, "life", 0.0) or 0.0) <= 1.0
                and bool(getattr(baseline_eval.stats, "chaos_immune", False))
            )
        )
    )
    from poe2_engine.skill_profiles import get_skill_profile

    _cur_sp_prof = get_skill_profile(game_data, main_gem)
    _cur_eff_tags = tags | _cur_sp_prof.effective_element_tags(main_gem)
    _cur_has_ele = (
        bool(_cur_eff_tags & {"fire", "cold", "lightning"})
        or gear.offense_profile in ("elemental_hit", "ignite")
        or _is_elemental_twister(main_gem, offense_profile=gear.offense_profile, gear=gear)
        or mlow == "spell totem"
        or (baseline_eval.ok and _stats_can_elemental_ailment(baseline_eval.stats))
    )
    _mr_allowed_for_build = (
        gear.offense_profile != "chaos_dot"
        and _cur_has_ele
        # Remnants need an elemental Ailment on the enemy. Elemental Focus stops the main skill from causing one.
        and (not {getattr(s, "name", str(s)).lower() for s in supports or ()} & _NO_ELE_AILMENT_SUPPORTS
             or (not one_button and _has_unblocked_ailment_enabler(
                 utility_groups, _SECONDARY_SHOCK_ENABLERS | _SECONDARY_CHILL_ENABLERS | _SECONDARY_IGNITE_ENABLERS)))
    )
    _has_rage_cur = _has_rage_source(
        main_gem,
        baseline_eval.stats if baseline_eval.ok else None,
        cur_spirit_gems,
        supports,
        utility_groups,
    )
    from .charge_cycle import needs_frenzy as _needs_frenzy_sp

    _util_names_sp = {
        str(g.get("name", "")).strip().lower()
        for grp in (utility_groups or ())
        if grp.get("enabled", True)
        for g in (grp.get("gems") or ())
    }
    _has_surplus_frenzy = bool({"combat frenzy", "sniper's mark"} & (_util_names_sp | {sg.name.lower() for sg in cur_spirit_gems}))
    _block_charge_reg = (
        (_needs_frenzy_sp(game_data, main_gem) and not _has_surplus_frenzy)
        or not _has_charge_source(
            main_gem,
            baseline_eval.stats if baseline_eval.ok else None,
            cur_spirit_gems,
            supports,
            utility_groups,
        )
    )
    clean_cur_spirit = [
        sg for sg in cur_spirit_gems
        if not (sg.name.lower() == "ghost dance" and not has_es_for_ghost_dance)
        and not (sg.name.lower() == "berserk" and (has_neg_life_regen or not _has_rage_cur))
        and not (sg.name.lower() == "charge regulation" and _block_charge_reg)
        and _spirit_weapon_compatible(sg, gear.weapon_type)
        and not (sg.name.lower() == "mana remnants" and not _mr_allowed_for_build)
        and not _spirit_gem_zero_official_credit(
            sg.name,
            main_gem,
            eval_stats=baseline_eval.stats if baseline_eval.ok else None,
            offense_profile=gear.offense_profile,
            gear=gear,
            experimental_search=experimental_search,
        )
    ]
    cfg = infer_earned_config(
        HONEST_BOSS_CONFIG, main_gem, clean_cur_spirit, utility_groups,
        eval_stats=baseline_eval.stats if baseline_eval.ok else None,
        main_count=main_count, one_button=one_button, combo_pair=combo_pair,
        supports=supports, gear=gear,
    )
    # Spirit-reserved minions spend spare Spirit on extra minions; Meta-triggers spend 100 Spirit on Group 1
    if ("minion" in tags and main_gem.spirit_cost > 0) or _is_meta_trigger(main_gem) or not baseline_eval.ok:
        if trace is not None:
            trace["skip"]="reserved_minion_or_meta" if baseline_eval.ok else "invalid_baseline"
        return list(clean_cur_spirit), baseline_eval, baseline_score, cfg

    from poe2_engine.skill_profiles import get_skill_profile

    # Build targeted candidate Spirit pool matching PoB2-probed damage shares, weapon, defense, and playstyle
    _sp_prof = get_skill_profile(game_data, main_gem)
    eff_tags = tags | _sp_prof.effective_element_tags(main_gem)
    is_ranged_proj = "attack" in tags and "projectile" in tags and "melee" not in tags
    is_xbow_main = "ammunition" in tags or bool(_sp_prof.flags.get("crossbow")) or any("crossbow" in w.lower() for w in (main_gem.weapon_types or ()))
    is_melee = "melee" in tags and "attack" in tags
    is_spell = ("spell" in tags or mlow == "spell totem") and "attack" not in tags
    is_ele_twister = _is_elemental_twister(main_gem, offense_profile=gear.offense_profile, gear=gear)
    is_ele = bool(eff_tags & {"fire", "cold", "lightning"}) or gear.offense_profile == "elemental_hit" or is_ele_twister or mlow == "spell totem"
    has_shield = any(it.get("slot") == "Weapon 2" and "Shield" in str(it.get("raw", "")) for it in gear.items)

    cand_names: list[str] = []
    if gear.offense_profile == "chaos_dot" or mlow in ("essence drain", "contagion", "dark effigy"):
        cand_names.extend(["Withering Presence", "Convalescence", "Grim Feast", "Ghost Dance", "Wind Dancer"])
    if mlow == "spark" or (is_spell and "lightning" in eff_tags and "chaos" not in eff_tags):
        cand_names.extend(["Archmage", "Elemental Conflux", "Mana Remnants", "Convalescence", "Grim Feast"])
    if mlow == "comet":
        # Allow Comet to evaluate Cast on Critical / Cast on Elemental Ailment meta-trigger setups vs self-cast!
        cand_names.extend(["Cast on Critical", "Cast on Elemental Ailment", "Archmage"])
    if mlow == "stormblast bolts":
        if not one_button:
            cand_names.extend(["Projected Mirage", "Mirage Archer"])
        cand_names.extend(["Trinity", "Eternal Rage", "Wind Dancer", "Herald of Thunder", "Berserk", "Charge Regulation"])
    if mlow in ("whirling assault", "tempest flurry", "ice strike", "flicker strike", "eviscerate", "falling thunder", "oil barrage", "shred", "galvanic shards", "shockburst shards"):
        cand_names.extend(["Trinity", "Charge Regulation", "Herald of Ice", "Herald of Thunder", "Eternal Rage", "Berserk", "Lingering Illusion", "Combat Frenzy", "Savage Fury"])
    if game_data.gem_has_skill_type(main_gem, "SkillConsumesFrenzyChargesOnUse") and "physical" in tags:
        cand_names.extend(["Scavenged Plating", "Wind Dancer", "Berserk", "Herald of Blood"])
    if "attack" in tags:
        if "cold" in eff_tags:
            cand_names.append("Herald of Ice")
        if "lightning" in eff_tags:
            cand_names.append("Herald of Thunder")
        if "fire" in eff_tags:
            cand_names.append("Herald of Ash")
        if is_xbow_main and (_sp_prof.payoff_condition or combo_pair is not None):
            from .official_credit import allowed as _ss_cand_allowed
            if _ss_cand_allowed("shard_scavenger_reload_lift", "uptime_multiplier", actor="Shard Scavenger", source="optimizer"):
                cand_names.append("Shard Scavenger")
        cand_names.append("Eternal Rage")
    if is_ele_twister or gear.offense_profile == "elemental_hit":
        cand_names.extend(["Trinity", "Charge Regulation", "Herald of Ice", "Herald of Thunder", "Herald of Ash", "Eternal Rage", "Berserk"])
    if gear.defense_profile in ("evasion_es", "ci_evasion_es"):
        cand_names.extend(["Wind Dancer", "Ghost Dance", "Convalescence", "Grim Feast"])
    elif gear.defense_profile == "es_hybrid":
        cand_names.extend(["Convalescence", "Time of Need", "Arctic Armour", "Wind Dancer"])
    elif gear.defense_profile == "life_evasion":
        cand_names.extend(["Wind Dancer", "Alchemist's Boon", "Time of Need"])
    elif gear.defense_profile == "ci_es":
        cand_names.extend(["Convalescence", "Grim Feast", "Mana Remnants"])
    if is_ranged_proj:
        cand_names.extend(["Herald of Thunder", "Herald of Ice", "Herald of Ash"])
        from .official_credit import allowed as _ss_rp_allowed
        if _ss_rp_allowed("shard_scavenger_reload_lift", "uptime_multiplier", actor="Shard Scavenger", source="optimizer"):
            cand_names.append("Shard Scavenger")
    if is_ele:
        cand_names.extend(["Trinity", "Elemental Conflux", "Herald of Thunder", "Herald of Ice", "Herald of Ash"])
    if is_spell:
        cand_names.extend(["Archmage", "Elemental Conflux", "Raging Spirits", "Convalescence", "Mana Remnants"])
    # Withered raises all Damage over Time since 1.0, not only Chaos Damage.
    from .boss_states import boss_in_presence

    burns = (baseline_eval.stats.total_dot_dps > 0.1 * baseline_eval.stats.effective_dps
             and boss_in_presence(main_gem, baseline_eval.stats))
    if burns:
        cand_names.insert(0, "Withering Presence")
    if is_melee or "attack" in tags:
        cand_names.extend(["Eternal Rage", "Berserk", "Charge Regulation", "Herald of Ash", "Herald of Blood", "Herald of Plague", "Overwhelming Presence"])
    if gear.offense_profile == "bleed" and mlow != "shield wall":
        cand_names.insert(0, "Herald of Blood")
        cand_names.insert(0, "Eternal Rage")
        cand_names.insert(1, "Berserk")
    elif mlow == "shield wall" or (is_melee and "physical" in tags and gear.offense_profile != "bleed"):
        cand_names.insert(0, "Herald of Ash")
        cand_names.insert(0, "Eternal Rage")
    elif gear.offense_profile == "poison":
        cand_names.insert(0, "Herald of Plague")
    if has_shield:
        cand_names.extend(["Magma Barrier", "Iron Ward", "Time of Need"])
    elif gear.defense_profile == "life_armour":
        cand_names.extend(["Iron Ward", "Time of Need"])
    if ps == "softcore":
        cand_names.append("Blink")
    elif ps == "hardcore":
        cand_names.extend(["Convalescence", "Wind Dancer", "Time of Need"])
        if has_es_for_ghost_dance:
            cand_names.extend(["Ghost Dance", "Grim Feast"])
        if has_shield:
            cand_names.append("Magma Barrier")

    _def_utility_spirits = {"convalescence", "grim feast", "mana remnants", "ghost dance", "wind dancer", "magma barrier", "iron ward", "time of need", "arctic armour", "alchemist's boon", "blink"}
    cur_list = list(clean_cur_spirit)
    cur_names = {g.name.lower() for g in cur_list}
    candidates: list[GemInfo] = []
    seen_c: set[str] = set()
    for nm in cand_names:
        low = nm.lower()
        if low in cur_names or low in seen_c:
            continue
        if _spirit_gem_zero_official_credit(
            nm,
            main_gem,
            eval_stats=baseline_eval.stats if baseline_eval.ok else None,
            offense_profile=gear.offense_profile,
            gear=gear,
            experimental_search=experimental_search,
        ):
            continue
        if low == "mana remnants" and (not is_spell or not _mr_allowed_for_build):
            continue
        if low == "time of need" and gear.defense_profile.startswith("ci_"):
            continue
        if low == "arctic armour" and not is_spell:
            continue
        if low == "magma barrier" and not has_shield:
            continue
        if low == "grim feast" and "minion" not in tags:
            continue
        if low == "ghost dance" and not has_es_for_ghost_dance:
            continue
        if low in ("mirage archer", "projected mirage") and one_button:
            continue
        g = game_data.gems_by_name.get(nm)
        if g and not _spirit_weapon_compatible(g, gear.weapon_type):
            continue
        if low not in _def_utility_spirits and not (burns and low == "withering presence") and not _spirit_buff_compatible(
            nm, main_gem, gear.weapon_type, offense_profile=gear.offense_profile, gear=gear
        ):
            continue
        if g and g.spirit_cost > 0:
            candidates.append(g)
            seen_c.add(low)
            if len(candidates) >= candidate_limit:
                break

    if trace is not None:
        trace.update(pool=cand_names, eligible=[g.name for g in candidates], limit=candidate_limit, trials=[])
    if not candidates:
        return list(cur_list), baseline_eval, baseline_score, cfg

    best_list = list(cur_list)
    best_eval = baseline_eval
    best_score = baseline_score
    best_cfg = cfg

    # Load items + tree ONCE into the warm worker, then evaluate all Spirit trials via fast skill-only eval!
    init_sp_spec = _build_spec_dict(
        cls, asc, tier.character_level, main_gem, supports, cur_list, gear,
        nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg,
        utility_groups=utility_groups, game_data=game_data, main_count=main_count,
        one_button=one_button,
    )
    ev_init = worker.evaluate_spec(init_sp_spec)
    if len(clean_cur_spirit) < len(cur_spirit_gems) and ev_init.ok:
        best_eval = ev_init
        best_score = score_evaluation(
            ev_init, tier, main_gem, gear.estimated_divines,
            combo_rotation_mult=combo_rotation_mult, playstyle=ps,
        )

    from .rotation_optimizer import SUSTAINED_BOSS_HORIZON_SECONDS, mana_income

    def _est_spirit_mana_uptime(ev: EvaluationResult, trial_list: list[GemInfo]) -> float:
        s = ev.stats
        if "minion" in tags or getattr(s, "blood_magic", False) or getattr(s, "has_infernal_flame", False):
            return 1.0
        m_cost = max(0.0, float(s.mana_cost or 0.0))
        mps_cost = max(0.0, float(getattr(s, "mana_per_second_cost", 0.0) or 0.0))
        if m_cost <= 0.0 and mps_cost <= 0.0:
            return 1.0
        spd = max(0.25, float(s.speed or 1.0))
        is_ref = ("totem" in tags) or (
            float(getattr(s, "total_dot_dps", 0.0) or 0.0) > float(s.effective_dps or 0.0) * 0.55
            and "duration" in tags
        )
        m_drain = s.effective_mana_drain_per_sec(
            min(0.45, spd) if is_ref and not float(getattr(s, "placement_share", 0.0) or 0.0) else spd
        )
        if m_drain <= 1.0:
            return 1.0
        # No assumed pickup rate in candidate fitness. Compare measured recovery only.
        return min(1.0, mana_income(s, SUSTAINED_BOSS_HORIZON_SECONDS) / m_drain)

    def _spirit_mana_fitness(ev: EvaluationResult, sc: BuildScore, trial_list: list[GemInfo]) -> float:
        up = _est_spirit_mana_uptime(ev, trial_list)
        pen = 0.0
        if up < 0.85:
            pen += (0.85 - up) * 18.0
        if up < 0.65:
            pen += (0.65 - up) * 35.0
        return sc.overall - pen

    best_fit = _spirit_mana_fitness(best_eval, best_score, best_list)

    _had_eternal_rage_init = any(g.name.lower() == "eternal rage" for g in clean_cur_spirit)
    _rf_gem = (
        (game_data.support_gems_by_name.get("Rageforged II") or game_data.gems_by_name.get("Rageforged II"))
        if tier.character_level >= 55
        else (game_data.support_gems_by_name.get("Rageforged I") or game_data.gems_by_name.get("Rageforged I"))
    )
    _already_has_rf = any("rageforged" in s.name.lower() for s in supports)

    def _try_spirit_set(trial_list: list[GemInfo]) -> tuple[EvaluationResult, BuildScore, dict[str, Any], float, float] | None:
        attempt = {}
        if trace is not None:
            attempt.update(previous=[g.name for g in best_list], candidate=[g.name for g in trial_list],
                           baseline=best_fit, status="evaluation_failed")
            trace["trials"].append(attempt)
        # Coupled (Eternal Rage + Rageforged II) valuation: Eternal Rage's primary endgame payoff is unlocking
        # Rageforged II (+35-40% More Damage) on the main link! Test with Rageforged II substituted into the last
        # support slot when evaluating Eternal Rage so Spirit optimization sees the true coupled return.
        eff_sups = supports
        if (
            not _had_eternal_rage_init
            and not _already_has_rf
            and _rf_gem is not None
            and game_data.can_support_gem(main_gem, _rf_gem)
            and supports
            and any(g.name.lower() == "eternal rage" for g in trial_list)
        ):
            eff_sups = list(supports[:-1]) + [_rf_gem]
        t_cfg = infer_earned_config(
            HONEST_BOSS_CONFIG, main_gem, trial_list, utility_groups,
            eval_stats=best_eval.stats, main_count=main_count, one_button=one_button, combo_pair=combo_pair,
            supports=eff_sups, gear=gear,
        )
        t_spec = _build_spec_dict(
            cls, asc, tier.character_level, main_gem, eff_sups, trial_list, gear,
            nodes, attribute_choices, tier.gem_level, tier.gem_quality, t_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        ev = worker.evaluate_skills_fast(t_spec["skills"], t_spec["mainSocketGroup"], t_spec["config"])
        if not ev.ok or ev.stats.spirit_unreserved < 0:
            if ev.ok:
                attempt.update(status="insufficient_spirit", free=ev.stats.spirit_unreserved)
            return None
        # Re-infer once if the new Spirit gem unlocked Rage / Wither / Armour Break / Trinity (e.g. Eternal Rage!)
        t_cfg2 = infer_earned_config(
            HONEST_BOSS_CONFIG, main_gem, trial_list, utility_groups,
            eval_stats=ev.stats, main_count=main_count, one_button=one_button, combo_pair=combo_pair,
            supports=eff_sups, gear=gear,
        )
        if t_cfg2 != t_cfg:
            t_spec2 = _build_spec_dict(
                cls, asc, tier.character_level, main_gem, eff_sups, trial_list, gear,
                nodes, attribute_choices, tier.gem_level, tier.gem_quality, t_cfg2,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ev2 = worker.evaluate_skills_fast(t_spec2["skills"], t_spec2["mainSocketGroup"], t_spec2["config"])
            if ev2.ok and ev2.stats.spirit_unreserved >= 0:
                ev = ev2
                t_cfg = t_spec2["config"]
        else:
            t_cfg = t_spec["config"]
        # If coupled Rageforged II was only a valuation probe, also verify actual current supports stay legal
        if eff_sups is not supports:
            # Keep the coupled score for ranking Eternal Rage, while caller's post-Spirit support re-pass locks Rageforged II!
            pass
        # E33/E37: Charge Regulation consumes 1 charge every 10.0-12.4s.
        # Do not attach it without a genuine charge generator OR to exact Frenzy-consuming loops without surplus Frenzy.
        if any(g.name.lower() == "charge regulation" for g in trial_list):
            if not _has_charge_source(main_gem, ev.stats, trial_list, eff_sups, utility_groups):
                attempt.update(status="charge_regulation_no_charge_source")
                return None
            if (
                _needs_frenzy_sp(game_data, main_gem)
                and not bool({"combat frenzy", "sniper's mark"} & (_util_names_sp | {g.name.lower() for g in trial_list}))
            ):
                attempt.update(status="charge_regulation_steals_frenzy")
                return None
        # Never allow Berserk when standing Life Regen goes negative (including CI life=1!) OR no Rage source.
        if any(g.name.lower() == "berserk" for g in trial_list):
            if ev.stats.life_regen < -1.0 or (ev.stats.life <= 1.0 and ev.stats.chaos_immune):
                attempt.update(status="negative_regen")
                return None
            if float(getattr(ev.stats, "maximum_rage", 0.0) or 0.0) <= 0.0 or not _has_rage_source(
                main_gem, ev.stats, trial_list, eff_sups, utility_groups
            ):
                attempt.update(status="no_rage_source")
                return None
        sc = score_evaluation(
            ev, tier, main_gem, gear.estimated_divines,
            combo_rotation_mult=combo_rotation_mult, playstyle=ps,
        )
        up = _est_spirit_mana_uptime(ev, trial_list)
        fit = _spirit_mana_fitness(ev, sc, trial_list)
        attempt.update(status="evaluated",fitness=fit,uptime=up,free=ev.stats.spirit_unreserved)
        return ev, sc, t_cfg, up, fit

    # If Archmage is already active without Mana Remnants, test pairing Mana Remnants first!
    if any(g.name.lower() == "archmage" for g in best_list) and not any(g.name.lower() == "mana remnants" for g in best_list):
        mr_gem = game_data.gems_by_name.get("Mana Remnants")
        if mr_gem is not None and is_spell and _mr_allowed_for_build:
            mr_trials: list[list[GemInfo]] = []
            if best_eval.stats.spirit_unreserved >= mr_gem.spirit_cost and len(best_list) < 5:
                mr_trials.append(best_list + [mr_gem])
            for idx_r in range(len(best_list) - 1, -1, -1):
                if best_list[idx_r].name.lower() != "archmage":
                    mr_trials.append(best_list[:idx_r] + [mr_gem] + best_list[idx_r + 1 :])
            for tr_mr in mr_trials:
                res_mr = _try_spirit_set(tr_mr)
                if res_mr is not None and res_mr[4] >= best_fit + 0.3:
                    best_list, best_eval, best_score, best_cfg, best_fit = tr_mr, res_mr[0], res_mr[1], res_mr[2], res_mr[4]
                    break

    for cand in candidates:
        is_arch_cand = cand.name.lower() == "archmage"
        # 1. Try adding directly if spare Spirit fits
        if best_eval.stats.spirit_unreserved >= cand.spirit_cost and len(best_list) < 5:
            trial = best_list + [cand]
            res = _try_spirit_set(trial)
            if res is not None:
                ev, sc, t_cfg, up, fit = res
                if not (is_arch_cand and up < 0.65) and fit >= best_fit + 0.4:
                    best_list, best_eval, best_score, best_cfg, best_fit = trial, ev, sc, t_cfg, fit
                    continue
        # 2. Otherwise try swapping out any single Spirit gem (back to front) or 2 cheap gems if cand costs 60+
        if best_list:
            swapped_one = False
            for drop_i in range(len(best_list) - 1, -1, -1):
                swap_trial = best_list[:drop_i] + best_list[drop_i + 1 :] + [cand]
                res = _try_spirit_set(swap_trial)
                if res is not None:
                    ev, sc, t_cfg, up, fit = res
                    if not (is_arch_cand and up < 0.65) and fit >= best_fit + 0.6:
                        best_list, best_eval, best_score, best_cfg, best_fit = swap_trial, ev, sc, t_cfg, fit
                        swapped_one = True
                        break
            if swapped_one:
                continue
            if cand.spirit_cost >= 60 and len(best_list) >= 2:
                swap2 = best_list[:-2] + [cand]
                res2 = _try_spirit_set(swap2)
                if res2 is not None:
                    ev2, sc2, t_cfg2, up2, fit2 = res2
                    if not (is_arch_cand and up2 < 0.65) and fit2 >= best_fit + 0.8:
                        best_list, best_eval, best_score, best_cfg, best_fit = swap2, ev2, sc2, t_cfg2, fit2

    # Safeguard: never keep Archmage if it still crashes mana uptime below 0.65 and dropping it improves mana-sustainable fitness!
    if any(g.name.lower() == "archmage" for g in best_list) and _est_spirit_mana_uptime(best_eval, best_list) < 0.65:
        no_arch = [g for g in best_list if g.name.lower() != "archmage"]
        drop_trials: list[list[GemInfo]] = [no_arch]
        for repl_nm in ("Elemental Conflux", "Convalescence", "Mana Remnants"):
            if any(g.name.lower() == repl_nm.lower() for g in no_arch):
                continue
            rg = game_data.gems_by_name.get(repl_nm)
            if rg is not None and (repl_nm.lower() in _def_utility_spirits or _spirit_buff_compatible(repl_nm, main_gem, gear.weapon_type, offense_profile=gear.offense_profile, gear=gear)):
                drop_trials.append(no_arch + [rg])
        for tr_drop in drop_trials:
            res_d = _try_spirit_set(tr_drop)
            if res_d is not None and res_d[4] > best_fit + 0.2:
                best_list, best_eval, best_score, best_cfg, best_fit = tr_drop, res_d[0], res_d[1], res_d[2], res_d[4]

    return best_list, best_eval, best_score, best_cfg


def _partner_support_budget(game_data, base_spec, economy, limit, gear_cost):
    """The base spec has the partner unlinked, so replacing it releases only its own spend."""
    from .economy import equipped_lineage_cost

    occupied = {
        g["name"].casefold()
        for group in base_spec["skills"] if group.get("enabled", True)
        for g in group.get("gems", ()) if g.get("enabled", True)
        if _is_lineage_support(game_data, g.get("name", ""))
    }
    remaining = None if limit is None else max(
        0.0, limit - gear_cost - equipped_lineage_cost(game_data, base_spec, economy)
    )
    return occupied, remaining


def _partner_witness_index(skills: list[dict[str, Any]], partner_name_low: str) -> int | None:
    """Return the 1-based PoB2 socketGroupList index for `partner_name_low` (matching applySkillGroups)."""
    pos = 0
    for sgrp in skills:
        gems = sgrp.get("gems") or ()
        if not gems:
            continue
        pos += 1
        if str(gems[0].get("name", "") or "").lower() == partner_name_low:
            return pos
    return None


def _primer_evaluator(worker):
    """Reuse only the immediately preceding load in an uninterrupted primer scan.

    No result cache. Equipment, allocation, configuration or group identity
    changes force a full load. The worker must not be shared with other probes.
    """
    import inspect as _inspect

    previous = None
    fast = getattr(worker, "evaluate_skills_fast", None)
    fast_accepts_witness_indices = False
    if callable(fast):
        try:
            _sig_params = _inspect.signature(fast).parameters
            fast_accepts_witness_indices = (
                "witness_group_indices" in _sig_params
                or any(p.kind is _inspect.Parameter.VAR_KEYWORD for p in _sig_params.values())
            )
        except (TypeError, ValueError):
            fast_accepts_witness_indices = False

    def evaluate(spec):
        nonlocal previous
        groups = spec["skills"]
        if not fast or spec.get("includeExports") or any(
                g.get("grantNode") or g.get("grantSlot") for g in groups):
            previous = None
            return worker.evaluate_spec(spec)
        # Snapshot mutable inputs. Only non-leading gems may change.
        static = dict(spec, skills=[dict(g, gems=g.get("gems", [])[:1]) for g in groups])
        key = json.dumps(static)
        if key == previous:
            previous = None
            w_indices = spec.get("witnessGroupIndices")
            if w_indices and fast_accepts_witness_indices:
                ev = fast(
                    groups, spec["mainSocketGroup"], spec["config"],
                    include_group_witness=True,
                    witness_group_indices=w_indices,
                )
            else:
                ev = fast(groups, spec["mainSocketGroup"], spec["config"], include_group_witness=True)
            if ev.ok and ev.group_witnesses:
                previous = key
                return ev
        ev = worker.evaluate_spec(spec)
        previous = key if ev.ok and ev.group_witnesses else None
        return ev

    return evaluate


def optimize_partner_supports(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    main_supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear: GearPlan,
    nodes: list[int],
    attribute_choices: dict[str, int],
    tier: BudgetTier,
    combo_pair: ComboPair,
    config: dict[str, Any],
    utility_groups: list[dict[str, Any]],
    main_count: int = 1,
    candidate_limit: int = 24,
    *,
    economy: EconomySnapshot | None = None,
    max_divines: float | None = None,
    trace: dict | None = None,
) -> tuple[list[str], list[dict[str, Any]], EvaluationResult]:
    """Universal PoB2 support optimizer for 2-skill combo partners (Co-DPS AND Setup/Primer partners).

    Uses `worker.score_supports()` directly on the partner socket group plus capability-driven
    `infer_earned_config()` re-evaluation so debuff/capability supports on setup skills (e.g.
    `Cold Exposure`, `Breachlord's Rift`, `Corrosion`, `Strip Armour`, `Fire/Lightning Exposure`)
    are discovered natively from their real PoB2 lift on the main skill, while remaining slots are
    filled with the strongest buildup/area/speed/utility supports for the partner's role.
    """
    partner_gem = game_data.gems_by_name.get(combo_pair.partner_skill)
    if partner_gem is None:
        return [], utility_groups, worker.evaluate_spec(_build_spec_dict(
            cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
            nodes, attribute_choices, tier.gem_level, tier.gem_quality, config,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
        ))

    # Locate the partner utility group index
    p_idx = next(
        (
            i
            for i, grp in enumerate(utility_groups)
            if grp.get("gems") and str(grp["gems"][0].get("name", "")).lower() == partner_gem.name.lower()
        ),
        None,
    )
    if p_idx is None:
        return [], utility_groups, worker.evaluate_spec(_build_spec_dict(
            cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
            nodes, attribute_choices, tier.gem_level, tier.gem_quality, config,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
        ))

    from poe2_engine.skill_profiles import get_skill_profile

    p_prof = get_skill_profile(game_data, partner_gem)
    p_tags = set(partner_gem.tags) | p_prof.effective_element_tags(partner_gem)
    m_prof = get_skill_profile(game_data, main_gem)
    m_tags = set(main_gem.tags) | m_prof.effective_element_tags(main_gem)
    partner_is_ele_enabler = partner_gem.name.lower() in _ALL_SECONDARY_ELE_AILMENT_ENABLERS
    is_spear = any("spear" in w.lower() for w in (partner_gem.weapon_types or ()))
    is_xbow_p = "ammunition" in p_tags or any("crossbow" in w.lower() for w in (partner_gem.weapon_types or ()))
    is_close_range_p = ("melee" in p_tags) or is_xbow_p or is_spear
    allow_partner_lin = is_lineage_allowed_for_tier(getattr(tier, "name", ""), tier.character_level)

    def _with_p_sups(sup_objs: list[GemInfo]) -> list[dict[str, Any]]:
        out_u = [dict(g) for g in utility_groups]
        pg_base = {"id": partner_gem.id, "name": partner_gem.name, "level": tier.gem_level, "quality": tier.gem_quality}
        out_u[p_idx]["gems"] = [pg_base] + [{"id": s.id, "name": s.name, "level": 1, "quality": 0} for s in sup_objs]
        return out_u

    base_u = _with_p_sups([])
    base_cfg = infer_earned_config(
        HONEST_BOSS_CONFIG, main_gem, spirit_gems, base_u,
        main_count=main_count, combo_pair=combo_pair, supports=main_supports, gear=gear,
    )
    base_p_spec = _build_spec_dict(
        cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
        nodes, attribute_choices, tier.gem_level, tier.gem_quality, base_cfg,
        utility_groups=base_u, game_data=game_data, main_count=main_count,
    )
    occupied, remaining = _partner_support_budget(
        game_data, base_p_spec, economy, max_divines, gear.estimated_divines
    )
    if trace is not None:
        trace.update(available=remaining, exclusions={}, skill=partner_gem.name)
    best_eval = worker.evaluate_spec(base_p_spec)
    if best_eval.ok:
        base_cfg2 = infer_earned_config(
            HONEST_BOSS_CONFIG, main_gem, spirit_gems, base_u,
            eval_stats=best_eval.stats, main_count=main_count, combo_pair=combo_pair,
            supports=main_supports, gear=gear,
        )
        if base_cfg2 != base_cfg:
            base_p_spec2 = _build_spec_dict(
                cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
                nodes, attribute_choices, tier.gem_level, tier.gem_quality, base_cfg2,
                utility_groups=base_u, game_data=game_data, main_count=main_count,
            )
            ev_b2 = worker.evaluate_skills_fast(base_p_spec2["skills"], base_p_spec2["mainSocketGroup"], base_p_spec2["config"])
            if ev_b2.ok:
                best_eval = ev_b2
                base_cfg = base_cfg2
    best_dps = best_eval.stats.effective_dps

    # Locate the exact 1-based PoB2 socketGroupIndex of partner_gem in base_p_spec["skills"]
    p_pob_group_idx = next(
        (
            idx_s + 1
            for idx_s, sgrp in enumerate(base_p_spec["skills"])
            if sgrp.get("gems") and str(sgrp["gems"][0].get("name", "")).lower() == partner_gem.name.lower()
        ),
        None,
    )

    batch_rows: list[dict[str, Any]] = []
    if p_pob_group_idx is not None:
        p_batch_res = worker.score_supports(
            socket_group_index=p_pob_group_idx,
            support_level=1,
            support_quality=0,
        )
        if isinstance(p_batch_res, dict):
            batch_rows = list((p_batch_res.get("scores") or {}).values())

    # Candidate pool: combine batch-probed PoB2 capability/DPS supports with compatible supports
    _valid_partner_support_names = {
        s.name
        for s in game_data.get_compatible_supports(
            partner_gem, max_level=tier.character_level, limit=999, allow_lineage=allow_partner_lin
        )
    }
    candidates: list[GemInfo] = []
    seen_c: set[str] = set()
    debuff_flagged_names: set[str] = set()

    def _try_add_cand(sg: GemInfo | None, *, allow_debuff_override: bool = False) -> None:
        if sg is None or not sg.is_support or sg.name in seen_c:
            return
        if not allow_debuff_override and sg.name not in _valid_partner_support_names:
            return
        if sg.tier == 0 and not sg.is_lineage:
            return
        if sg.unlock_level > tier.character_level:
            return
        if sg.is_lineage:
            if not allow_partner_lin or sg.name.casefold() in occupied:
                if trace is not None:
                    trace["exclusions"][sg.name] = "lineage_in_use" if allow_partner_lin else "tier"
                return
            if not _affordable_supports([sg], remaining, economy, trace):
                return
        clow = sg.name.lower()
        if partner_is_ele_enabler and (clow in _NO_ELE_AILMENT_SUPPORTS or game_data.gem_has_skill_type(sg, "SkillConsumesFreeze")):
            return
        if "close combat" in clow and not is_close_range_p:
            return
        if "caltrops" in clow and not is_spear:
            return
        # PoE2 1.0 Exposure supports only trigger when the supported skill inflicts their specific ailment!
        if clow == "fire exposure" and "fire" not in p_tags:
            return
        if clow == "cold exposure" and "cold" not in p_tags:
            return
        if clow == "lightning exposure" and "lightning" not in p_tags:
            return
        if clow == "corrosion" and "chaos" not in p_tags and "poison" not in (partner_gem.description or "").lower() and gear.offense_profile != "poison":
            return
        if clow in ("minion instability", "hourglass", "lifetap", "extraction"):
            return
        candidates.append(sg)
        seen_c.add(sg.name)

    for row in batch_rows:
        r_name = str(row.get("name", "") or "")
        sg = game_data.support_gems_by_name.get(r_name) or game_data.gems_by_name.get(r_name)
        if sg is None:
            continue
        has_debuff_cap = bool(
            row.get("canApplyFireExposure")
            or row.get("canApplyColdExposure")
            or row.get("canApplyLightningExposure")
            or row.get("canApplyCriticalWeakness")
            or row.get("canCorrode")
            or row.get("armourBreakColdDamageTaken")
            or row.get("armourBreakLightningDamageTaken")
        )
        if has_debuff_cap or float(row.get("dps", 0.0) or 0.0) > best_dps * 1.003:
            _try_add_cand(sg, allow_debuff_override=has_debuff_cap)
            if has_debuff_cap:
                debuff_flagged_names.add(sg.name)

    for seed_n in (
        *(combo_pair.partner_supports or ()),
        "Cold Exposure", "Fire Exposure", "Lightning Exposure", "Breachlord's Rift", "Corrosion",
        "Strip Armour", "Eroding Sands", "Uruk's Smelting", "Concentrated Area", "Elemental Armament II",
        "Lightning Attunement", "Cold Attunement", "Fire Attunement", "Deliberation", "Multishot II",
        "Overabundance II", "Freeze", "Deep Freeze", "Rapid Attacks II", "Rapid Casting II",
        "Nimble Reload", "Double Barrel III", "Double Barrel II", "Magnified Area II", "Prolonged Duration II",
        "Charge Profusion II", "Charge Profusion I", "Perpetual Charge", "Heightened Charges",
        "Ancestral Call II", "Ancestral Call I", "Ancestral Advantage",
        "Enduring Impact II", "Enduring Impact I", "Frenzied Riposte", "Frenzied Slicing",
    ):
        _try_add_cand(game_data.support_gems_by_name.get(seed_n) or game_data.gems_by_name.get(seed_n))

    for c in game_data.get_compatible_supports(partner_gem, max_level=tier.character_level, limit=candidate_limit + 6, allow_lineage=allow_partner_lin):
        _try_add_cand(c)
        if len(candidates) >= candidate_limit + 14:
            break

    def _eval_partner_trial(trial_sups: list[GemInfo]) -> tuple[EvaluationResult, float]:
        u_trial = _with_p_sups(trial_sups)
        cfg1 = infer_earned_config(
            HONEST_BOSS_CONFIG, main_gem, spirit_gems, u_trial,
            eval_stats=best_eval.stats if best_eval.ok else None,
            main_count=main_count, combo_pair=combo_pair, supports=main_supports, gear=gear,
        )
        sp1 = _build_spec_dict(
            cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
            nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg1,
            utility_groups=u_trial, game_data=game_data, main_count=main_count,
        )
        ev1 = worker.evaluate_skills_fast(sp1["skills"], sp1["mainSocketGroup"], sp1["config"])
        if not ev1.ok:
            return ev1, 0.0
        # Second pass when a partner support newly unlocked Exposure / Armour Break / Corrosion / Crit Weakness in modDB!
        cfg2 = infer_earned_config(
            HONEST_BOSS_CONFIG, main_gem, spirit_gems, u_trial,
            eval_stats=ev1.stats, main_count=main_count, combo_pair=combo_pair,
            supports=main_supports, gear=gear,
        )
        if cfg2 != cfg1:
            sp2 = _build_spec_dict(
                cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
                nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg2,
                utility_groups=u_trial, game_data=game_data, main_count=main_count,
            )
            ev2 = worker.evaluate_skills_fast(sp2["skills"], sp2["mainSocketGroup"], sp2["config"])
            if ev2.ok:
                ev1 = ev2
        return ev1, float(ev1.stats.effective_dps or 0.0)

    marginal: list[tuple[float, GemInfo]] = []
    for sup in candidates:
        ev, tdps = _eval_partner_trial([sup])
        if trace is not None:
            trace.setdefault("damage", {})[sup.name] = (
                dict(dps=tdps, threshold=best_dps * 1.003, passed=tdps > best_dps * 1.003)
                if ev.ok else dict(error=ev.error or "pob_eval_failed"))
        if ev.ok and tdps > best_dps * 1.003:
            marginal.append((tdps - best_dps, sup))
    marginal.sort(key=lambda x: x[0], reverse=True)

    chosen: list[GemInfo] = []
    used_fams: set[str] = set()
    max_p_slots = min(tier.support_slots, 4 if not combo_pair.include_partner_in_full_dps else tier.support_slots)
    for idx, (_, sup) in enumerate(marginal):
        if len(chosen) >= max_p_slots:
            if trace is not None:
                trace.setdefault("stack", []).append(dict(links=[g.name for g in chosen],
                    status="full", untested=[g.name for _, g in marginal[idx:]]))
            break
        if not _affordable_supports(chosen + [sup], remaining, economy, trace):
            continue
        fams = _support_fams(game_data, sup)
        if fams & used_fams:
            if trace is not None:
                trace.setdefault("stack", []).append(dict(links=[g.name for g in chosen],
                    status="family_conflict", candidate=sup.name))
            continue
        trial = chosen + [sup]
        ev, tdps = _eval_partner_trial(trial)
        if trace is not None:
            trace.setdefault("stack", []).append(dict(
                links=[g.name for g in trial], incumbent=best_dps,
                **(dict(dps=tdps, threshold=best_dps * 1.002,
                        status="added" if tdps > best_dps * 1.002 else "below_threshold")
                   if ev.ok else dict(status="error", error=ev.error or "pob_eval_failed"))))
        if ev.ok and tdps > best_dps * 1.002:
            chosen = trial
            used_fams.update(fams)
            best_dps = tdps
            best_eval = ev

    # For setup/primer partners (include_partner_in_full_dps=False), once all direct boss-DPS multiplier supports
    # (Cold Exposure, Breachlord's Rift, Corrosion, etc.) are locked in, fill remaining primer slots (up to 3-4)
    # with role-appropriate buildup / AoE / reload / cast-speed utility supports!
    if not combo_pair.include_partner_in_full_dps and len(chosen) < min(3, max_p_slots):
        # Data-driven PoB2 buildup/speed/charge-utility ranking for remaining primer sockets
        def _primer_utility_bonus(trial_sups: list[GemInfo], *, include_charges: bool) -> float:
            bonus = 0.0
            for sg in trial_sups:
                dlow = (sg.description or "").lower()
                if include_charges and (
                    "generate an additional charge" in dlow
                    or "additional charge" in dlow
                    or "grant an endurance charge" in dlow
                    or "grant you a frenzy charge" in dlow
                    or "gain a frenzy charge" in dlow
                    or "gain a power charge" in dlow
                ):
                    bonus += 0.45 + (0.10 if "random type" in dlow else 0.0) + 0.01 * max(0, int(sg.tier or 0))
                elif include_charges and (
                    "not to remove each charge" in dlow
                    or "benefits of that consumption to be doubled" in dlow
                ):
                    bonus += 0.30 + 0.01 * max(0, int(sg.tier or 0))
                elif "ancestral boost" in dlow or "ancestrally boosted" in dlow:
                    bonus += 0.22 + 0.02 * max(0, int(sg.tier or 0))
                elif "cooldown recovery" in dlow or "more area of effect" in dlow or "more duration" in dlow:
                    bonus += 0.08 + 0.01 * max(0, int(sg.tier or 0))
            return bonus

        evaluate_primer = _primer_evaluator(worker)

        def _measure_primer_buildup_score(trial_sups: list[GemInfo]) -> tuple[EvaluationResult, float, float]:
            u_t = _with_p_sups(trial_sups)
            cfg_t = infer_earned_config(
                HONEST_BOSS_CONFIG, main_gem, spirit_gems, u_t,
                eval_stats=best_eval.stats if best_eval.ok else None,
                main_count=main_count, combo_pair=combo_pair, supports=main_supports, gear=gear,
            )
            sp_t = _build_spec_dict(
                cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
                nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg_t,
                utility_groups=u_t, game_data=game_data, main_count=main_count,
            )
            sp_t["includeGroupWitness"] = True
            partner_w_idx = _partner_witness_index(sp_t["skills"], partner_gem.name.lower())
            if partner_w_idx is not None:
                sp_t["witnessGroupIndices"] = [partner_w_idx]
            ev_t = evaluate_primer(sp_t)
            if not ev_t.ok:
                return ev_t, 0.0, 0.0
            p_gw = next((gw for gw in ev_t.group_witnesses if gw.gem_name.lower() == partner_gem.name.lower()), None)
            if p_gw is None and sp_t.get("witnessGroupIndices"):
                sp_full = dict(sp_t)
                sp_full.pop("witnessGroupIndices", None)
                ev_t = evaluate_primer(sp_full)
                if not ev_t.ok:
                    return ev_t, 0.0, 0.0
                p_gw = next((gw for gw in ev_t.group_witnesses if gw.gem_name.lower() == partner_gem.name.lower()), None)
            if p_gw is None:
                return ev_t, float(ev_t.stats.effective_dps or 0.0), 0.0
            spd_p = max(0.25, p_gw.speed)
            mech_low = (combo_pair.mechanic or "").lower()
            if mech_low == "freeze":
                b_score = p_gw.freeze_buildup_per_use * spd_p
            elif mech_low in ("shock", "lightning_infusion"):
                b_score = p_gw.shock_chance * spd_p
            elif mech_low in ("ignite", "fire_infusion", "detonator"):
                b_score = (p_gw.ignite_chance + 10.0) * spd_p
            elif mech_low in ("frenzy_charge", "power_charge", "endurance_charge"):
                b_score = spd_p * max(1.0, p_gw.projectile_count) * (1.0 + _primer_utility_bonus(trial_sups, include_charges=True))
            else:
                b_score = spd_p * max(1.0, p_gw.projectile_count) * (1.0 + _primer_utility_bonus(trial_sups, include_charges=False))
            return ev_t, float(ev_t.stats.effective_dps or 0.0), b_score

        _, _, cur_b_score = _measure_primer_buildup_score(chosen)
        primer_pool = [
            c for c in candidates
            if game_data.can_support_gem(partner_gem, c)
            and not c.is_lineage
            and not (partner_is_ele_enabler and (c.name.lower() in _NO_ELE_AILMENT_SUPPORTS or game_data.gem_has_skill_type(c, "SkillConsumesFreeze")))
        ]
        while len(chosen) < min(3, max_p_slots):
            best_add: tuple[float, GemInfo, EvaluationResult] | None = None
            for ug in primer_pool:
                fams = _support_fams(game_data, ug)
                if fams & used_fams:
                    continue
                ev_u, tdps_u, b_u = _measure_primer_buildup_score(chosen + [ug])
                if not ev_u.ok or tdps_u < best_dps * 0.998:
                    continue
                if b_u > cur_b_score * 1.005:
                    if best_add is None or b_u > best_add[0]:
                        best_add = (b_u, ug, ev_u)
            if best_add is None:
                break
            cur_b_score, win_ug, win_ev_u = best_add
            chosen.append(win_ug)
            used_fams.update(_support_fams(game_data, win_ug))
            best_eval = win_ev_u

    # Keep the measured empty baseline if every inherited link was rejected.
    final_u = _with_p_sups(chosen)
    if trace is not None:
        trace["selected"] = [s.name for s in chosen]
    return [g.name for g in chosen], final_u, best_eval


def enumerate_archetypes(
    game_data: GameData,
    class_filter: str | None = None,
    ascendancy_filter: str | None = None,
    skill_filter: str | None = None,
    tag_filter: str | None = None,
    all_skills: bool = False,
    one_button: bool = False,
    include_ascendancy_skills: bool = True,
    item_skills: tuple[GemInfo, ...] | None = None,
) -> list[tuple[ClassInfo, AscendancyInfo, GemInfo]]:
    """Generate (Class, Ascendancy, Main Skill) tuples to screen.

    Automatically includes ascendancy-granted main skills (e.g. Disciple of Varashta Djinn
    minions, Pathfinder Concoctions, Smith of Kitava Manifest Weapon) bound exclusively to
    their granting ascendancy, and filters to true 1-button skills when `one_button=True`.
    `item_skills` are skills of uniques that this budget can equip. A caller must lock the unique.
    """
    from poe2_engine.granted_synergies import is_item_main_skill

    item_skills = tuple(g for g in item_skills or () if is_viable_main_skill(g, granted=True))
    classes = list(game_data.classes.values())
    if class_filter:
        classes = [game_data.find_class(class_filter)]

    granted_map = extract_ascendancy_granted_skills(game_data)
    pairs: list[tuple[ClassInfo, AscendancyInfo, GemInfo]] = []
    for cls in classes:
        ascs = cls.ascendancies
        if ascendancy_filter:
            ascs = [a for a in ascs if a.name.lower() == ascendancy_filter.strip().lower()]
        if skill_filter:
            target_g = game_data.find_gem(skill_filter)
            gems = [target_g] if target_g in item_skills or not is_item_main_skill(target_g) else []
            granting_ascs = {aname for (aname, sname) in granted_map if sname == target_g.name}
            if granting_ascs and not ascendancy_filter:
                ascs = [a for a in ascs if a.name in granting_ascs]
        elif all_skills or tag_filter:
            gems = [g for g in game_data.active_gems if is_viable_main_skill(g)] + list(item_skills)
        else:
            seed_names = DEFAULT_SKILL_SEEDS.get(cls.name, [])
            gems = [game_data.gems_by_name[n] for n in seed_names if n in game_data.gems_by_name]
            if not gems:
                gems = [g for g in game_data.active_gems if is_viable_main_skill(g)][:8]

        if tag_filter and not skill_filter:
            tf = tag_filter.strip().lower()
            gems = [
                g
                for g in gems
                if tf in {t.lower() for t in g.tags}
                and not (tf == "minion" and g.name.lower() == "cast on minion death")
            ]

        if one_button and not skill_filter:
            gems = [g for g in gems if is_one_button_skill(g)[0]]

        for asc in ascs:
            seen_names: set[str] = set()
            for g in gems:
                pairs.append((cls, asc, g))
                seen_names.add(g.name)
            if not (all_skills or tag_filter or skill_filter):
                for name in ASCENDANCY_SKILL_SEEDS.get(asc.name, ()):
                    candidate = game_data.gems_by_name.get(name)
                    if not candidate or name in seen_names or not is_viable_main_skill(candidate):
                        continue
                    if one_button and not is_one_button_skill(candidate)[0]:
                        continue
                    pairs.append((cls, asc, candidate))
                    seen_names.add(name)
            # Append ascendancy-granted main skills exclusively to their granting ascendancy
            if include_ascendancy_skills and not skill_filter:
                for granted_gem, _nid in ascendancy_granted_skills_for(game_data, asc.name):
                    if granted_gem.name in seen_names or not is_viable_main_skill(granted_gem, granted=True):
                        continue
                    if tag_filter and tag_filter.strip().lower() not in {t.lower() for t in granted_gem.tags}:
                        continue
                    if one_button and not is_one_button_skill(granted_gem)[0]:
                        continue
                    pairs.append((cls, asc, granted_gem))
                    seen_names.add(granted_gem.name)
    return pairs


def run_endgame_optimization(
    game_data: GameData,
    economy: EconomySnapshot,
    budget_name: str = "league_start",
    top_n: int = 5,
    screen_limit: int = 18,
    refine_top_k: int = 8,
    tree_iterations: int = 25,
    class_filter: str | None = None,
    ascendancy_filter: str | None = None,
    skill_filter: str | None = None,
    all_skills: bool = False,
    max_divines_override: float | None = None,
    enable_uniques: bool = True,
    enable_weapon_sets: bool = True,
    progress_cb: Any = None,
) -> list[OptimizedBuild]:
    """Run Stage A (Coarse Screening) -> Stage B (Joint Supports + Uniques + Tree + Weapon-Set Split) -> Top-N."""
    from poe2_engine.lifecycle_curve import _ev_with_paid_dps, _paid_loadout_dps, recheck_site_conditions
    from poe2_engine.loadout_search import Context, search_loadouts
    from poe2_engine.mark_search import ICE, THUNDER, saved_sockets, select_mark_herald

    tier = BUDGET_TIERS.get(budget_name, BUDGET_TIERS["league_start"])
    eff_max_div = tier.max_divines if max_divines_override is None else max(0.0, max_divines_override)
    spirit_cap = 150 if tier.rare_tier in ("super_budget", "ssf", "starter") else 190
    archetypes = enumerate_archetypes(
        game_data,
        class_filter=class_filter,
        ascendancy_filter=ascendancy_filter,
        skill_filter=skill_filter,
        all_skills=all_skills,
    )
    if screen_limit > 0 and len(archetypes) > screen_limit and not skill_filter:
        # Spread evenly across classes & ascendancies so we screen diverse builds
        by_class: dict[str, list[tuple[ClassInfo, AscendancyInfo, GemInfo]]] = {}
        for item in archetypes:
            by_class.setdefault(item[0].name, []).append(item)
        sampled: list[tuple[ClassInfo, AscendancyInfo, GemInfo]] = []
        idx = 0
        while len(sampled) < screen_limit:
            added = False
            for cname in sorted(by_class.keys()):
                lst = by_class[cname]
                if idx < len(lst):
                    sampled.append(lst[idx])
                    added = True
                    if len(sampled) >= screen_limit:
                        break
            if not added:
                break
            idx += 1
        archetypes = sampled

    quest_passives = int(game_data.constants.get("campaignQuestPassives", 24))
    max_passives = max(20, (tier.character_level - 1) + quest_passives)  # PoE2: (level - 1) + campaign quest passives (118 at Lv95, 123 at Lv100)
    worker = PoBWorker()
    try:
        # === STAGE A: Coarse Screening ===
        screened: list[dict[str, Any]] = []
        for i, (cls, asc, gem) in enumerate(archetypes):
            if progress_cb:
                progress_cb("screen", i + 1, len(archetypes), f"{cls.name}/{asc.name} — {gem.name}")
            gear = synthesize_gear_plan(
                game_data, gem, tier_name=tier.rare_tier, char_level=tier.character_level,
                economy=economy, max_divines=eff_max_div, ascendancy_name=asc.name,
            )
            spirit_gems = _pick_spirit_gems(
                game_data, gem, max_spirit=spirit_cap, defense_profile=gear.defense_profile,
                weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, gear=gear,
            )
            utility_groups = _pick_utility_skill_groups(
                game_data, gem, gem_level=tier.gem_level, gem_quality=tier.gem_quality,
                weapon_type=gear.weapon_type, offense_profile=gear.offense_profile,
                ascendancy_name=asc.name,
            )
            main_count = _compute_main_skill_count(
                gem, spirit_gems, estimated_spirit=spirit_cap + 60,
                ascendancy_name=asc.name, tree_version=game_data.tree_version,
            )
            earned_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups, main_count=main_count, gear=gear,
            )
            quick_supports = toads.with_support(
                game_data, gem, game_data.get_compatible_supports(gem, limit=6), 3)[: min(3, tier.support_slots)]

            base_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, quick_supports, spirit_gems, gear,
                [], {}, tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            )
            worker.evaluate_spec(base_spec)

            # Fast heuristic connected tree + ascendancy (0 SA steps during coarse pass)
            tree_sol = optimize_passive_tree(
                worker, game_data, cls, asc, gem, gear.weapon_type, gear.defense_profile,
                tier, gear.estimated_divines, max_passives=max_passives,
                ascendancy_points=tier.ascendancy_points, iterations=0,
            )
            screened.append({
                "class_info": cls,
                "ascendancy": asc,
                "main_gem": gem,
                "gear_plan": gear,
                "spirit_gems": spirit_gems,
                "utility_groups": utility_groups,
                "main_count": main_count,
                "earned_cfg": earned_cfg,
                "supports": quick_supports,
                "tree": tree_sol,
                "eval": tree_sol.evaluation,
                "score": tree_sol.score,
            })

        # Keep top K diverse candidates for Stage B deep optimization
        stage_b_pool = select_diverse_top_n(screened, top_n=min(refine_top_k, len(screened)))

        # === STAGE B: Deep Joint Optimization (Supports + Budget Uniques + Tree SA + Keystones + Weapon-Set Split) ===
        refined: list[dict[str, Any]] = []
        for i, cand in enumerate(stage_b_pool):
            cls = cand["class_info"]
            asc = cand["ascendancy"]
            gem = cand["main_gem"]
            gear = cand["gear_plan"]
            spirit_gems = list(cand["spirit_gems"])
            utility_groups = list(cand["utility_groups"])
            main_count = int(cand["main_count"])
            earned_cfg = dict(cand["earned_cfg"])
            tree_sol = cand["tree"]
            if progress_cb:
                progress_cb("refine", i + 1, len(stage_b_pool), f"{cls.name}/{asc.name} — {gem.name}")

            # 1. Optimize Support Gems with live PoB2 verification
            best_supports, _ = optimize_support_gems(
                worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices, tier,
                max_supports=tier.support_slots, candidate_limit=14,
                config=earned_cfg, utility_groups=utility_groups,
            )

            # 2. Load build with optimized supports + curses/marks + jewels + spirit supports, then run SA + Keystone search
            loaded_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, best_supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            )
            ev_pre = worker.evaluate_spec(loaded_spec)
            # Refresh earned config using PoB2's own calculated flags (CritRecently, CanWither, CanArmourBreak, CanGainRage)
            earned_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
                eval_stats=ev_pre.stats if ev_pre.ok else None, main_count=main_count,
                supports=best_supports, gear=gear,
            )
            loaded_spec["config"] = earned_cfg
            worker.evaluate_spec(loaded_spec)

            opt_tree = optimize_passive_tree(
                worker, game_data, cls, asc, gem, gear.weapon_type, gear.defense_profile,
                tier, gear.estimated_divines, max_passives=max_passives,
                ascendancy_points=tier.ascendancy_points, iterations=tree_iterations,
                rng_seed=100 + i,
                jewel_raw=gear.jewel_raw,
            )
            gear = ensure_legal_offhand(
                game_data, gear, gem, nodes=opt_tree.all_nodes,
                char_level=tier.character_level, ascendancy_name=asc.name,
            )

            # 3. Verify Spirit budget; trim lowest-priority spirit gem until unreserved >= 0 (supports 0-Spirit Acolyte!)
            while opt_tree.evaluation.stats.spirit_unreserved < 0 and len(spirit_gems) > 0:
                spirit_gems.pop()
                loaded_spec = _build_spec_dict(
                    cls, asc, tier.character_level, gem, best_supports, spirit_gems, gear,
                    opt_tree.all_nodes, opt_tree.attribute_choices,
                    tier.gem_level, tier.gem_quality, earned_cfg,
                    utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                )
                ev_fix = worker.evaluate_spec(loaded_spec)
                sc_fix = score_evaluation(ev_fix, tier, gem, gear.estimated_divines)
                opt_tree.evaluation = ev_fix
                opt_tree.score = sc_fix

            # 4. Budget-bounded Unique Item & Unique Jewel Synergy Search (strictly skipped on SSF!)
            if enable_uniques and tier.allow_uniques and not tier.is_ssf:
                gear, ev_u, sc_u = optimize_unique_synergies(
                    worker, game_data, economy, cls, asc, gem, best_supports, spirit_gems, gear,
                    opt_tree.all_nodes, opt_tree.attribute_choices, tier,
                    opt_tree.evaluation, opt_tree.score, _build_spec_dict,
                    max_divines_override=eff_max_div, candidate_limit=8,
                    config=earned_cfg, utility_groups=utility_groups,
                )
                opt_tree.evaluation = ev_u
                opt_tree.score = sc_u

            # 5. Dual Weapon-Set Passive Points Split (Set 1 Boss / Set 2 Map Clear)
            if enable_weapon_sets and tier.weapon_set_points >= 4:
                loaded_spec = _build_spec_dict(
                    cls, asc, tier.character_level, gem, best_supports, spirit_gems, gear,
                    opt_tree.all_nodes, opt_tree.attribute_choices,
                    tier.gem_level, tier.gem_quality, earned_cfg,
                    utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                )
                worker.evaluate_spec(loaded_spec)
                opt_tree = optimize_weapon_set_split(
                    worker, game_data, cls, asc, gem, gear.weapon_type, gear.defense_profile,
                    tier, gear.estimated_divines, opt_tree,
                    ws_points=tier.weapon_set_points, map_iterations=6, rng_seed=500 + i,
                    loaded_spec=loaded_spec,
                )

            # Compare on the finished gear and tree before ranking. Keep this exact
            # spec through export so rebuilding the utility seed cannot undo the win.
            finished = _build_spec_dict(
                cls, asc, tier.character_level, gem, best_supports, spirit_gems, gear,
                opt_tree.all_nodes, opt_tree.attribute_choices, tier.gem_level, tier.gem_quality, earned_cfg,
                weapon_sets=opt_tree.weapon_sets_map or None, active_weapon_set=1,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            )
            finished["includeGroupWitness"] = True
            result = recheck_site_conditions(
                worker, game_data, finished, worker.evaluate_spec(finished), gem, best_supports, False,
            )
            result, selection = select_mark_herald(worker, game_data, finished, result, gem, best_supports, False)
            if not result.ok:
                continue
            paid = _paid_loadout_dps(worker, game_data, finished, result, gem, best_supports, False, selection)
            opt_tree.evaluation = _ev_with_paid_dps(result, paid)
            opt_tree.score = score_evaluation(opt_tree.evaluation, tier, gem, gear.estimated_divines)
            if selection:
                chosen = saved_sockets(finished["skills"])
                spirit_gems = [g for g in spirit_gems if g.name not in (ICE, THUNDER)]
                spirit_gems.extend(game_data.gems_by_name[g["gems"][0]["name"]] for g in chosen
                                   if g["gems"][0]["name"] in (ICE, THUNDER))
                utility_groups = [g for g in utility_groups if not g["gems"][0]["name"].endswith(" Mark")]
                utility_groups.extend(g for g in chosen if g["gems"][0]["name"].endswith(" Mark"))
            refined.append({
                "finished_spec": finished,
                "mark_search": selection,
                "class_info": cls,
                "ascendancy": asc,
                "main_gem": gem,
                "gear_plan": gear,
                "spirit_gems": spirit_gems,
                "utility_groups": utility_groups,
                "main_count": main_count,
                "earned_cfg": earned_cfg,
                "supports": best_supports,
                "tree": opt_tree,
                "eval": opt_tree.evaluation,
                "score": opt_tree.score,
            })

        # === Final Diverse Top-N Selection + PoB2 XML/Share-Code/.build Export ===
        winners_raw = select_diverse_top_n(refined, top_n=top_n)
        winners: list[OptimizedBuild] = []
        for w in winners_raw:
            cls = w["class_info"]
            asc = w["ascendancy"]
            gem = w["main_gem"]
            gear = w["gear_plan"]
            tree_sol = w["tree"]
            utility_groups = w["utility_groups"]
            title = f"#{w['rank']} {w['niche']} - {asc.name} {gem.name}"

            final_spec = w["finished_spec"]
            final_spec["includeExports"] = True
            final_spec["exportMeta"]["name"] = title
            final_eval = _ev_with_paid_dps(worker.evaluate_spec(final_spec), w["eval"].stats.effective_dps)
            final_score = score_evaluation(final_eval, tier, gem, gear.estimated_divines)
            pob_code = encode_pob_code(final_eval.pob_xml) if final_eval.pob_xml else ""
            ks_names = [
                str(game_data.nodes[nid]["name"])
                for nid in tree_sol.main_nodes
                if game_data.nodes.get(nid, {}).get("isKeystone")
            ]

            winners.append(
                OptimizedBuild(
                    rank=w["rank"],
                    niche=w["niche"],
                    class_info=cls,
                    ascendancy=asc,
                    main_gem=gem,
                    support_gems=w["supports"],
                    spirit_gems=w["spirit_gems"],
                    gear_plan=gear,
                    main_nodes=tree_sol.main_nodes,
                    ascendancy_nodes=tree_sol.ascendancy_nodes,
                    attribute_choices=tree_sol.attribute_choices,
                    evaluation=final_eval,
                    score=final_score,
                    spec=final_spec,
                    pob_code=pob_code,
                    weapon_set1_nodes=tree_sol.weapon_set1_nodes,
                    weapon_set2_nodes=tree_sol.weapon_set2_nodes,
                    ws2_evaluation=tree_sol.ws2_evaluation,
                    utility_skills=[g["label"] for g in utility_groups],
                    keystones=ks_names,
                    mark_search=w["mark_search"],
                    loadouts=search_loadouts(
                        worker, game_data, economy,
                        Context(gem.name, len(final_spec["skills"]), gear.weapon_type, gear.offense_profile,
                                gear.defense_profile, gear.estimated_divines, False, tier=tier.name,
                                max_divines=eff_max_div, allow_uniques=enable_uniques),
                        pob_code, final_eval.stats.effective_dps,
                    ) if pob_code and tier.character_level >= 82 else {},
                )
            )
        return winners
    finally:
        worker.close()


def save_optimization_outputs(
    winners: list[OptimizedBuild],
    budget_name: str,
    out_dir: Path = OUTPUT_DIR,
) -> Path:
    """Persist Top-N builds as PoB2 XML, PoB2 Share Codes, PoE2 .build JSON, and a Markdown report."""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    run_dir = out_dir / f"top{len(winners)}_{budget_name}_{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    md_lines = [
        f"# PoE2 Top {len(winners)} Optimized Builds ({budget_name})",
        "",
        "| Rank | Niche | Class / Ascendancy | Main Skill | Pinnacle DPS | Total EHP | Phys / Ele Max Hit | Res (F/C/L/Ch) | Est. Budget | Score |",
        "|---:|---|---|---|---:|---:|---:|---|---:|---:|",
    ]

    summary_json: list[dict[str, Any]] = []
    for b in winners:
        s = b.evaluation.stats
        slug = f"rank{b.rank}_{b.ascendancy.name}_{b.main_gem.name}".replace(" ", "_").lower()
        if b.evaluation.pob_xml:
            (run_dir / f"{slug}.xml").write_text(b.evaluation.pob_xml, encoding="utf-8")
        if b.pob_code:
            (run_dir / f"{slug}.pob.txt").write_text(b.pob_code, encoding="utf-8")
        loadouts = dict(b.loadouts)
        for mode in ("mapping", "boss"):
            pick = dict(loadouts.get(mode, {}))
            code = pick.pop("pobCode", None)
            if code:
                pick["pob_code_file"] = f"{slug}.{mode}.pob.txt"
                (run_dir / pick["pob_code_file"]).write_text(code, encoding="utf-8")
            elif pick.get("status") == "kept":
                pick["pob_code_file"] = f"{slug}.pob.txt"
            if pick:
                loadouts[mode] = pick
        if b.evaluation.poe2_build_json:
            (run_dir / f"{slug}.build").write_text(b.evaluation.poe2_build_json, encoding="utf-8")

        budget_disp = "SSF (0 Div)" if b.gear_plan.estimated_divines <= 0.0 and "ssf" in budget_name.lower() else f"~{b.gear_plan.estimated_divines:.1f} Div"
        md_lines.append(
            f"| #{b.rank} | {b.niche} | {b.class_info.name} / **{b.ascendancy.name}** | {b.main_gem.name} "
            f"| {s.effective_dps:,.0f} | {s.total_ehp:,.0f} | {s.phys_max_hit:,.0f} / {s.min_ele_max_hit:,.0f} "
            f"| {s.fire_res:.0f}/{s.cold_res:.0f}/{s.lightning_res:.0f}/{s.chaos_res:.0f}% "
            f"| {budget_disp} | **{b.score.overall:.1f}** |"
        )

        summary_json.append({
            "rank": b.rank,
            "niche": b.niche,
            "class": b.class_info.name,
            "ascendancy": b.ascendancy.name,
            "main_skill": b.main_gem.name,
            "supports": [g.name for g in b.support_gems],
            "spirit_gems": [g.name for g in b.spirit_gems],
            "mark_search": b.mark_search,
            "loadouts": loadouts,
            "equipped_uniques": b.gear_plan.equipped_uniques,
            "weapon_type": b.gear_plan.weapon_type,
            "passives_used": len(b.main_nodes),
            "ascendancy_used": (
                b.evaluation.used_ascendancy
                if (b.evaluation and b.evaluation.ok and b.evaluation.used_ascendancy > 0)
                else len(b.ascendancy_nodes)
            ),
            "weapon_set1_nodes": len(b.weapon_set1_nodes),
            "weapon_set2_nodes": len(b.weapon_set2_nodes),
            "estimated_divines": b.gear_plan.estimated_divines,
            "effective_dps": s.effective_dps,
            "total_ehp": s.total_ehp,
            "life": s.life,
            "energy_shield": s.energy_shield,
            "phys_max_hit": s.phys_max_hit,
            "min_ele_max_hit": s.min_ele_max_hit,
            "deflect_chance": s.deflect_chance,
            "life_regen": s.life_regen,
            "life_leech_rate": s.life_leech_rate,
            "mana_regen": s.mana_regen,
            "mana_leech_rate": s.mana_leech_rate,
            "score": b.score.overall,
            "feasible": b.score.feasible,
            "violations": b.score.violations,
            "pob_code_file": f"{slug}.pob.txt",
            "poe2_build_file": f"{slug}.build",
        })

    md_lines.append("")
    for b, summary in zip(winners, summary_json):
        s = b.evaluation.stats
        uniq_str = (
            ", ".join(f"`{u['name']}` ({u['slot']}, ~{u['divines']:.2f} Div)" for u in b.gear_plan.equipped_uniques)
            if b.gear_plan.equipped_uniques
            else "_Pure crafted rares (SSF-ready)_"
        )
        ws_str = (
            f"Set 1 Boss `{len(b.weapon_set1_nodes)}` pts / Set 2 Map `{len(b.weapon_set2_nodes)}` pts"
            + (
                f" (Map Set: AoE `{b.ws2_evaluation.stats.area_of_effect_mod:.2f}x`, MS `{b.ws2_evaluation.stats.move_speed_mod*100:.0f}%`)"
                if b.ws2_evaluation and b.ws2_evaluation.ok
                else ""
            )
            if b.weapon_set2_nodes
            else "_Unified tree_"
        )
        md_lines.extend([
            f"## #{b.rank} — {b.ascendancy.name} {b.main_gem.name} ({b.niche})",
            f"- **Weapon / Defense:** `{b.gear_plan.weapon_type}` / `{b.gear_plan.defense_profile}` | **Anoint:** `{b.gear_plan.anoint_notable or 'none'}`",
            f"- **Main Links:** `{b.main_gem.name}` + " + (", ".join(f"`{g.name}`" for g in b.support_gems) or "_none_"),
            f"- **Spirit Skills:** " + (", ".join(f"`{g.name}` ({g.spirit_cost} Spirit)" for g in b.spirit_gems) or "_none_"),
            f"- **Utility / Debuffs:** " + (", ".join(f"`{u}`" for u in b.utility_skills) or "_none_"),
            f"- **Keystones:** " + (", ".join(f"`{k}`" for k in b.keystones) or "_none_"),
            f"- **Uniques:** {uniq_str}",
            f"- **Weapon-Set Passives:** {ws_str}",
            f"- **Sustain & Mitigation:** Life Regen `{s.life_regen:.0f}/s` | Leech `{s.life_leech_rate:.0f} Life/s, {s.mana_leech_rate:.0f} Mana/s` | Mana Regen `{s.mana_regen:.0f}/s` | Deflect `{s.deflect_chance:.0f}%` | ES Recharge `{s.es_recharge_rate:.0f}/s` ({s.es_recharge_delay:.2f}s delay)",
            f"- **Stats (Pinnacle Boss):** DPS `{s.effective_dps:,.0f}` (Crit `{s.crit_chance:.1f}%` x`{s.crit_multiplier:.2f}`) | Life `{s.life:,.0f}` | ES `{s.energy_shield:,.0f}` | EHP `{s.total_ehp:,.0f}` | Spirit `{s.spirit_unreserved:.0f}/{s.spirit:.0f}` | Move Speed `{s.move_speed_mod*100:.0f}%`",
            f"- **Constraints:** " + ("All gates passed" if b.score.feasible else "; ".join(b.score.violations)),
            "",
        ])

        for mode, metric in (("boss", "sustained boss DPS"), ("mapping", "simulated T15 maps/hour")):
            pick = b.loadouts.get(mode, {})
            if pick.get("status") == "selected":
                gain = f"+{100 * (pick['value'] / pick['baseline'] - 1):.1f}%" if pick["baseline"] else "First clears"
                swaps = ", ".join(f"{e['target']} · {e['from'] or 'open'} → {e['to']}" for e in pick["changes"])
                filename = summary["loadouts"][mode]["pob_code_file"]
                md_lines.append(f"- [**{gain} {metric}**]({filename}) · {swaps}")
                if mode == "mapping":
                    base, winner = pick["baseRoute"], pick["route"]
                    md_lines.append(f"  - {base['mapsPerHour']:.2f} → {winner['mapsPerHour']:.2f} completed maps/hour"
                                    f" · {base['mappingDps']:,} → {winner['mappingDps']:,} pack and rare combat DPS"
                                    f" · {winner['completed']}/{winner['attempts']} maps completed")
        md_lines.append("")

    (run_dir / "report.md").write_text("\n".join(md_lines), encoding="utf-8")
    (run_dir / "summary.json").write_text(json.dumps(summary_json, indent=2), encoding="utf-8")
    return run_dir
