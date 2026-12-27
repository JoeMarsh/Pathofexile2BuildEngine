"""Budget-tiered realistic rare & unique gear synthesizer using real PoE2 bases."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
import json
from pathlib import Path
import re
from typing import Any

from poe2_engine import toads
from poe2_engine.config import CACHE_DIR, POB_SRC
from poe2_engine.data_extractor import DEFAULT_GAME_CONSTANTS, GameData, GemInfo, load_game_constants
from poe2_engine.economy import ENDGAME_RUNE_FLOOR_DIVINES, EconomySnapshot


@lru_cache(maxsize=1)
def load_mod_rune_rules() -> tuple[frozenset[str], dict[str, frozenset[str]]]:
    """Parse PoB2 Data/ModRunes.lua once -> (limited_rune_names, {rune_name: frozenset(allowed_slot_types)})."""
    limited: set[str] = {
        "Saqawal's Rune of the Sky",
        "Farrul's Rune of the Hunt",
        "Idol of Thruldana",
        "Soul Core of Opiloti",
        "Hedgewitch Assandra's Rune of Wisdom",
        "Jiquani's Soul Core of Munitions",
        "Xipocado's Soul Core of Dominion",
        "Soul Core of Ticaba",
    }
    slot_types: dict[str, set[str]] = {}
    path = POB_SRC / "Data" / "ModRunes.lua"
    if not path.is_file():
        return frozenset(limited), {}
    cur_rune = ""
    cur_slot = ""
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m_rune = re.match(r'^\t\["([^"]+)"\]\s*=\s*\{', line)
        if m_rune:
            cur_rune = m_rune.group(1)
            cur_slot = ""
            slot_types.setdefault(cur_rune, set())
            continue
        if cur_rune:
            m_slot = re.match(r'^\t\t\["([^"]+)"\]\s*=\s*\{', line)
            if m_slot:
                cur_slot = m_slot.group(1).strip().lower()
                slot_types[cur_rune].add(cur_slot)
                continue
            if cur_slot and re.search(r'\blimit\s*=\s*1\b', line):
                limited.add(cur_rune)
    return frozenset(limited), {k: frozenset(v) for k, v in slot_types.items()}


def is_rune_allowed_for_slot_kind(rune_name: str, slot_kind: str) -> bool:
    """Return True if rune_name may legally be socketed in a PoB2 ModRunes.lua slot category."""
    _, slot_types = load_mod_rune_rules()
    allowed = slot_types.get(rune_name)
    if not allowed:
        return True
    sk = slot_kind.strip().lower()
    if sk in allowed:
        return True
    if sk in ("bow", "crossbow", "spear", "sword", "axe", "mace", "dagger", "claw", "quarterstaff", "flail", "weapon 1", "weapon 2"):
        return "weapon" in allowed
    if sk in ("armour", "body armour", "helmet", "gloves", "boots", "shield"):
        return "armour" in allowed
    return False


@dataclass
class GearPlan:
    items: list[dict[str, str]]  # [{"slot": "Weapon 1", "raw": "..."}]
    estimated_divines: float
    weapon_type: str
    defense_profile: str  # "es_hybrid", "evasion_es", "ci_es", "ci_evasion_es", "life_evasion", "life_armour"
    offense_profile: str = "hit_crit"  # "hit_crit", "elemental_hit", "chaos_dot", "bleed", "ignite", "poison", "minion_spirit"
    equipped_uniques: list[dict[str, Any]] = field(default_factory=list)
    jewel_raw: str = ""
    unique_jewel_raw: str = ""
    anoint_notable: str = ""
    character_runes: dict[str, str] = field(default_factory=dict)
    empty_offhand: bool = False
    jewel_pool: list[str] = field(default_factory=list)
    giants_blood_shield: bool = False
    dual_wield: bool = False
    stat_axis: str = ""
    skill_minion_id: str = ""
    rare_tier: str = ""
    searched_payoff: tuple[float, float] | None = None  # Decay per use and per hit that only the search assumes


DUAL_WIELD_1H_TYPES: tuple[str, ...] = (
    "One Hand Sword", "One Hand Axe", "One Hand Mace", "Dagger", "Claw", "Flail",
)
GIANTS_BLOOD_2H_TYPES: tuple[str, ...] = ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")


def giants_blood_weapon_types(gem: GemInfo, game_data: GameData, level: int) -> tuple[str, ...]:
    """Two-handed candidates with a legal base for this skill and level."""
    return tuple(
        kind for kind in gem.weapon_types
        if kind in GIANTS_BLOOD_2H_TYPES and any(
            int(base.get("reqLevel", 1)) <= level and not _is_excluded_special_base(base)
            for base in game_data.bases_by_type.get(kind, ())
        )
    )


def requires_giants_blood_keystone(
    weapon_type: str,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
) -> bool:
    """Return True when the weapon loadout requires Giant's Blood (32349): either 2H+Shield or Dual-2H."""
    if giants_blood_shield:
        return True
    return bool(dual_wield and weapon_type in GIANTS_BLOOD_2H_TYPES)


DEFENSE_PROFILES = ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es", "life_evasion", "life_armour")
OFFENSE_PROFILES = ("hit_crit", "elemental_hit", "chaos_dot", "bleed", "ignite", "poison", "minion_spirit")
STAT_AXES: tuple[str, ...] = ("", "str_stack", "dex_stack", "int_stack", "mana_stack")


def _normalize_stat_axis(stat_axis: str | None) -> str:
    sa = (stat_axis or "").strip().lower()
    return sa if sa in STAT_AXES else ""


def eligible_offense_profiles(main_gem: GemInfo, ascendancy_name: str = "") -> tuple[str, ...]:
    """Return patch-agnostic searchable offense scaling axes compatible with `(main_gem, ascendancy)`."""
    if toads.carries(main_gem):  # one Chaos hit, nothing over time
        return ("hit_crit",)
    tags = set(main_gem.tags)
    mlow = main_gem.name.lower()
    asc_low = ascendancy_name.strip().lower()
    desc_low = (main_gem.description or "").lower()
    if "minion" in tags and mlow != "manifest weapon" and "attack" not in tags:
        return ("minion_spirit",)
    # Pure Chaos DoT spells never scale profitably with hit_crit (dead Spell Crit Wand/Focus/Amulet!)
    if mlow in ("essence drain", "contagion"):
        return ("chaos_dot",)

    opts: list[str] = []
    is_attack = "attack" in tags
    is_shield_atk = _is_shield_attack_skill(main_gem)

    if ("chaos" in tags and "duration" in tags and ("spell" in tags or "totem" in tags)) or mlow in (
        "dark effigy", "vine arrow",
    ):
        opts.append("chaos_dot")

    # Native Poison skills & Pathfinder poison archetypes prioritize "poison" first
    is_native_poison = (
        mlow in ("poisonburst arrow", "gas arrow", "toxic growth", "vine arrow", "poison trap")
        or "poison" in tags
        or (is_attack and "poison" in desc_low)
        or (is_attack and asc_low == "pathfinder" and ("chaos" in tags or "poison" in desc_low))
    )
    if is_native_poison:
        opts.append("poison")

    # Native Bleed spears & single-hit Shield skills (except Shield Wall multi-segment shatter!) prioritize "bleed" first
    is_native_bleed = (
        mlow in ("rake", "blood hunt")
        or "bleed" in tags
        or (is_shield_atk and mlow != "shield wall")
    )
    if is_native_bleed:
        opts.append("bleed")

    opts.append("hit_crit")
    if is_attack:
        # Tri-Elemental flat attack scaling (Skysliver / Painter's Servant / The Taming / Yoke / Trinity)
        opts.append("elemental_hit")
    # Blood Mage's Blood Barbs lets elemental hits contribute to Bleed magnitude!
    # Exclude Shield Wall multi-segment shatter from Bleed detour (scales pure hit/AoE/Armour, not Bleed).
    if (asc_low == "blood mage" or "bleed" in tags or "bleeding" in desc_low or (is_attack and "physical" in tags)) and mlow != "shield wall":
        opts.append("bleed")
    if "fire" in tags or "ignite" in desc_low or "burning" in desc_low:
        opts.append("ignite")
    if "chaos" in tags or "poison" in tags or "poison" in desc_low or (is_attack and asc_low == "pathfinder"):
        opts.append("poison")
    return tuple(dict.fromkeys(opts))


# Tiered realistic mod strengths clamped strictly within PoE2 0.5 ModItem.lua T1 ceilings.
# Includes SSF (pure craftable self-found rares, 0 trade), super_budget, starter, mid, and endgame.
# What a budget buys. Until 22 December 2026 every budget rolled one step better, which costs several times the
# money of the budget to craft. Resistances, attributes and Spirit kept their rolls: a build needs them to work at all.
TIER_MODS: dict[str, dict[str, Any]] = {
    "campaign_early": {
        "max_req_level": 24,
        "cost_div": 0.0,
        "scale": 0.35,
        "life": 35,
        "es": 22,
        "res": 16,
        "chaos_res": 0,
        "attr": 10,
        "all_attr_amulet": 6,
        "all_attr_ring": 5,
        "phys_pct": 52,
        "flat_phys": (6, 11),
        "flat_ele": (8, 16),
        "spd": 8,
        "ranged_spd": 8,
        "spell_pct": 34,
        "gem_lvl": 1,
        "ms": 10,
        "spirit": 0,
        "sceptre_spirit_pct": 20,
        "def_pct": 30,
        "def_pct_small": 28,
        "life_regen": 5,
        "mana_regen_pct": 18,
        "es_recharge_rate": 16,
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
        "scale": 0.52,
        "life": 60,
        "es": 38,
        "res": 24,
        "chaos_res": 9,
        "attr": 17,
        "all_attr_amulet": 9,
        "all_attr_ring": 6,
        "phys_pct": 82,
        "flat_phys": (13, 24),
        "flat_ele": (16, 34),
        "spd": 12,
        "ranged_spd": 11,
        "spell_pct": 52,
        "gem_lvl": 2,
        "ms": 20,
        "spirit": 30,
        "sceptre_spirit_pct": 26,
        "def_pct": 48,
        "def_pct_small": 44,
        "life_regen": 10,
        "mana_regen_pct": 28,
        "es_recharge_rate": 16,
        "life_leech_pct": 6.0,
        "mana_leech_pct": 5.0,
        "life_on_kill": 12,
        "mana_on_kill": 6,
        "deflect_pct": 12,
        "local_crit": 1.5,
        "local_crit_dmg": 12,
        "spell_crit": 30,
        "global_crit": 14,
        "crit_dmg": 14,
        "rune_tier": "basic",
        "use_anoint": False,
        "use_jewels": False,
    },
    "super_budget": {
        "max_req_level": 75,
        "cost_div": 0.25,
        "scale": 0.52,
        "life": 60,
        "es": 38,
        "res": 31,
        "chaos_res": 13,
        "attr": 20,
        "all_attr_amulet": 12,
        "all_attr_ring": 8,
        "phys_pct": 82,
        "flat_phys": (13, 24),
        "flat_ele": (16, 34),
        "spd": 12,
        "ranged_spd": 11,
        "spell_pct": 52,
        "gem_lvl": 2,
        "ms": 20,
        "spirit": 32,
        "sceptre_spirit_pct": 34,
        "def_pct": 48,
        "def_pct_small": 44,
        "life_regen": 10,
        "mana_regen_pct": 28,
        "es_recharge_rate": 16,
        "life_leech_pct": 6.0,
        "mana_leech_pct": 5.0,
        "life_on_kill": 12,
        "mana_on_kill": 6,
        "deflect_pct": 12,
        "local_crit": 1.5,
        "local_crit_dmg": 12,
        "spell_crit": 30,
        "global_crit": 14,
        "crit_dmg": 14,
        "rune_tier": "basic",
        "use_anoint": True,
        "use_jewels": True,
    },
    "ssf": {
        "max_req_level": 80,
        "cost_div": 0.0,
        "scale": 0.65,
        "life": 82,
        "es": 52,
        "res": 33,
        "chaos_res": 17,
        "attr": 24,
        "all_attr_amulet": 15,
        "all_attr_ring": 9,
        "phys_pct": 102,
        "flat_phys": (18, 34),
        "flat_ele": (24, 48),
        "spd": 14,
        "ranged_spd": 12,
        "spell_pct": 66,
        "gem_lvl": 2,
        "ms": 20,
        "spirit": 38,
        "sceptre_spirit_pct": 42,
        "def_pct": 64,
        "def_pct_small": 58,
        "life_regen": 14,
        "mana_regen_pct": 36,
        "es_recharge_rate": 17,
        "life_leech_pct": 6.2,
        "mana_leech_pct": 5.2,
        "life_on_kill": 18,
        "mana_on_kill": 9,
        "deflect_pct": 15,
        "local_crit": 2.4,
        "local_crit_dmg": 15,
        "spell_crit": 38,
        "global_crit": 19,
        "crit_dmg": 19,
        "rune_tier": "greater",
        "use_anoint": True,
        "use_jewels": True,
    },
    "starter": {
        "max_req_level": 78,
        "cost_div": 1.0,
        "scale": 0.65,
        "life": 82,
        "es": 52,
        "res": 33,
        "chaos_res": 17,
        "attr": 24,
        "all_attr_amulet": 15,
        "all_attr_ring": 9,
        "phys_pct": 102,
        "flat_phys": (18, 34),
        "flat_ele": (24, 48),
        "spd": 14,
        "ranged_spd": 12,
        "spell_pct": 66,
        "gem_lvl": 2,
        "ms": 20,
        "spirit": 38,
        "sceptre_spirit_pct": 42,
        "def_pct": 64,
        "def_pct_small": 58,
        "life_regen": 14,
        "mana_regen_pct": 36,
        "es_recharge_rate": 17,
        "life_leech_pct": 6.2,
        "mana_leech_pct": 5.2,
        "life_on_kill": 18,
        "mana_on_kill": 9,
        "deflect_pct": 15,
        "local_crit": 2.4,
        "local_crit_dmg": 15,
        "spell_crit": 38,
        "global_crit": 19,
        "crit_dmg": 19,
        "rune_tier": "greater",
        "use_anoint": True,
        "use_jewels": True,
    },
    "mid": {
        "max_req_level": 84,
        "cost_div": 10.0,
        "scale": 0.78,
        "life": 95,
        "es": 64,
        "res": 38,
        "chaos_res": 22,
        "attr": 28,
        "all_attr_amulet": 19,
        "all_attr_ring": 11,
        "phys_pct": 122,
        "flat_phys": (22, 40),
        "flat_ele": (30, 58),
        "spd": 16,
        "ranged_spd": 14,
        "spell_pct": 78,
        "gem_lvl": 3,
        "ms": 25,
        "spirit": 48,
        "sceptre_spirit_pct": 50,
        "def_pct": 76,
        "def_pct_small": 70,
        "life_regen": 19,
        "mana_regen_pct": 45,
        "es_recharge_rate": 19,
        "life_leech_pct": 6.5,
        "mana_leech_pct": 5.2,
        "life_on_kill": 22,
        "mana_on_kill": 11,
        "deflect_pct": 19,
        "local_crit": 3.4,
        "local_crit_dmg": 18,
        "spell_crit": 48,
        "global_crit": 24,
        "crit_dmg": 24,
        "rune_tier": "soul_core",
        "use_anoint": True,
        "use_jewels": True,
    },
    "endgame": {
        "max_req_level": 90,
        "cost_div": 55.0,
        "scale": 0.88,
        "life": 120,
        "es": 78,
        "res": 42,
        "chaos_res": 26,
        "attr": 33,
        "all_attr_amulet": 23,
        "all_attr_ring": 13,
        "phys_pct": 148,
        "flat_phys": (29, 51),
        "flat_ele": (44, 82),
        "spd": 20,
        "ranged_spd": 16,
        "spell_pct": 96,
        "gem_lvl": 4,
        "ms": 30,
        "spirit": 58,
        "sceptre_spirit_pct": 60,
        "def_pct": 90,
        "def_pct_small": 82,
        "life_regen": 24,
        "mana_regen_pct": 55,
        "es_recharge_rate": 22,
        "life_leech_pct": 7.0,
        "mana_leech_pct": 5.8,
        "life_on_kill": 30,
        "mana_on_kill": 14,
        "deflect_pct": 22,
        "local_crit": 4.2,
        "local_crit_dmg": 22,
        "spell_crit": 58,
        "global_crit": 29,
        "crit_dmg": 29,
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
    "Trap",
    "TrapTool",
}


# Genesis Tree / special-tag / mod-cap-altering / demigod bases excluded from generic rare synthesis
_EXCLUDED_SPECIAL_BASES: set[str] = {
    # Amulets with affix-cap alterations or special Genesis/socket mechanics
    "absent amulet",
    "lament amulet",
    "portent amulet",
    "dusk amulet",
    "gloam amulet",
    "penumbra amulet",
    "tenebrous amulet",
    "twisted amulet",
    "distorted amulet",
    "corona amulet",
    # Rings with Genesis Tree chase implicits, affix-cap alterations, or special mechanics
    "biostatic ring",
    "oneiric ring",
    "vitalic ring",
    "mnemonic ring",
    "kinetic ring",
    "grasping ring",
    "breach ring",
    "refined breach ring",
    "unset ring",
    "abyssal signet",
    "golden hoop",
    "dusk ring",
    "gloam ring",
    "penumbra ring",
    "tenebrous ring",
    "ring",
    # Belts with special 1-charm-only or demigod implicits
    "golden obi",
    "stalking belt",
    "invoking belt",
    "sinew belt",
    "forking belt",
}


def _is_excluded_special_base(b: dict[str, Any]) -> bool:
    if b.get("hidden") or "unique" in str(b.get("id", "")).lower():
        return True
    name_low = str(b.get("name", "")).strip().lower()
    if name_low in _EXCLUDED_SPECIAL_BASES:
        return True
    if "runemastered" in name_low or "runeforged" in name_low:
        return True
    b_tags = {str(t).lower() for t in (b.get("tags") or ())}
    if "runeforged" in b_tags:
        return True
    imp = str(b.get("implicit") or "")
    if "Modifier allowed" in imp or "Modifiers allowed" in imp or "as though it was" in imp:
        return True
    return False


def _base_allows_explicit_mods(base_rec: dict[str, Any], explicit_text: str) -> bool:
    """Enforce PoE2 `no_<elem>_spell_mods` base-tag locks on element-restricted Wands & Staves."""
    tags = {str(t).lower() for t in (base_rec.get("tags") or ())}
    no_spell_tags = {t for t in tags if t.startswith("no_") and t.endswith("_spell_mods")}
    if not no_spell_tags:
        return True
    low = explicit_text.lower()
    if "level of all spell skills" in low:
        return False
    for elem in ("fire", "cold", "lightning", "chaos", "physical"):
        if f"no_{elem}_spell_mods" in no_spell_tags and (f"{elem} spell" in low or f"{elem} damage" in low):
            return False
    return True


def swap_rare_item_base_raw(
    game_data: GameData,
    old_raw: str,
    new_base_name: str,
    base_type: str,
    tier_name: str = "endgame",
) -> str | None:
    """Swap a RARE item's base type & resolved implicits while preserving enchants, runes, catalysts & explicit mods."""
    lines = old_raw.splitlines()
    if len(lines) < 4 or not lines[0].startswith("Rarity: RARE"):
        return None
    imp_idx = next((i for i, ln in enumerate(lines) if ln.startswith("Implicits:")), None)
    if imp_idx is None:
        return None
    try:
        old_imp_cnt = int(lines[imp_idx].split(":", 1)[1].strip())
    except Exception:
        old_imp_cnt = 0
    old_imp_block = lines[imp_idx + 1 : imp_idx + 1 + max(0, old_imp_cnt)]
    enchant_lines = [ln for ln in old_imp_block if ln.strip().startswith("{enchant}")]
    explicit_mods = lines[imp_idx + 1 + max(0, old_imp_cnt) :]

    rec = _find_base_record(game_data, new_base_name, base_type=base_type)
    if rec is not None and not _base_allows_explicit_mods(rec, "\n".join(explicit_mods)):
        return None

    new_imps = _resolve_base_implicits(game_data, new_base_name, tier_name, base_type=base_type)
    new_imp_block = [*enchant_lines, *new_imps]
    return "\n".join([
        lines[0],
        lines[1],
        new_base_name,
        *lines[3:imp_idx],
        f"Implicits: {len(new_imp_block)}",
        *new_imp_block,
        *explicit_mods,
    ])


def _find_base_record(game_data: GameData, base_name: str, base_type: str | None = None) -> dict[str, Any] | None:
    low = base_name.strip().lower()
    pool = game_data.bases_by_type.get(base_type, []) if base_type else game_data.bases
    for b in pool:
        if str(b.get("name", "")).strip().lower() == low:
            return b
    if base_type:
        for b in game_data.bases:
            if str(b.get("name", "")).strip().lower() == low:
                return b
    return None


def granted_skill_level(rare_tier: str) -> int:
    """Level of a skill that an item of this gear tier grants. Level 20 needs a Perfect Flux, which has no price here."""
    return {"endgame": 19, "mid": 18, "starter": 16, "ssf": 16, "super_budget": 14}.get(rare_tier, 8)


def _resolve_base_implicits(
    game_data: GameData,
    base_name: str,
    tier_name: str,
    base_type: str | None = None,
) -> list[str]:
    """Resolve real PoE2 base `Implicits:` lines from `bases.json` for `base_name` scaled to `tier_name`."""
    rec = _find_base_record(game_data, base_name, base_type=base_type)
    if not rec:
        return []
    imp_raw = str(rec.get("implicit") or "").strip()
    if not imp_raw:
        return []

    roll_frac = (
        0.85 if tier_name == "endgame"
        else (0.72 if tier_name == "mid" else (0.55 if tier_name in ("starter", "ssf", "super_budget") else 0.35))
    )
    # Patch 1.0 belts roll one or two slots, whatever the data says. Other sources add the rest.
    charm_slots = 2 if tier_name in ("endgame", "mid", "starter", "ssf", "super_budget") else 1
    skill_lvl = granted_skill_level(tier_name)

    out: list[str] = []
    for raw_ln in imp_raw.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("{variant:"):
            continue
        if re.search(r"Has \(1-3\) Charm Slot", ln):
            plural = "Slots" if charm_slots > 1 else "Slot"
            out.append(f"Has {charm_slots} Charm {plural}")
            continue
        if "Grants Skill: Level (1-20)" in ln:
            out.append(ln.replace("Level (1-20)", f"Level {skill_lvl}"))
            continue

        def _repl_range(m: re.Match[str]) -> str:
            lo_s, hi_s = m.group(1), m.group(2)
            if "." in lo_s or "." in hi_s:
                val = float(lo_s) + (float(hi_s) - float(lo_s)) * roll_frac
                return f"{val:.2f}".rstrip("0").rstrip(".")
            lo_i, hi_i = int(lo_s), int(hi_s)
            return str(int(round(lo_i + (hi_i - lo_i) * roll_frac)))

        resolved = re.sub(r"\((\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)\)", _repl_range, ln)
        out.append(resolved)
    return out


def _pick_best_base(
    game_data: GameData,
    base_type: str,
    max_req_level: int,
    prefer_defense: str | None = None,
    prefer_names: tuple[str, ...] | None = None,
    trace: list | None = None,
) -> str:
    """Choose the highest-level valid standard PoE2 item base matching type & level (excluding Genesis/special bases)."""
    candidates = game_data.bases_by_type.get(base_type, [])
    if not candidates:
        return base_type
    standard = [b for b in candidates if not _is_excluded_special_base(b)]
    pool = standard or candidates
    eligible = [b for b in pool if int(b.get("reqLevel", 1)) <= max_req_level]
    if not eligible:
        eligible = pool

    def record(winner, rule, ranked):
        if trace is not None:
            trace.append(dict(base_type=base_type, level_cap=max_req_level, preference=prefer_defense,
                              rule=rule, winner=winner, scores=ranked,
                              filtered={r["name"]: "special" if r not in pool else "level"
                                        for r in candidates if r not in eligible}))
        return winner

    if prefer_names:
        for pname in prefer_names:
            plow = pname.lower()
            hit = next((b for b in eligible if str(b.get("name", "")).strip().lower() == plow), None)
            if hit is not None:
                return record(str(hit["name"]), "preferred_base", {r["name"]: None for r in eligible} if trace is not None else {})

    def _score(b: dict[str, Any]) -> tuple[int, int, int]:
        arm = b.get("armour") or {}
        ev = int(arm.get("Evasion") or arm.get("EvasionBaseMin") or 0)
        ar = int(arm.get("Armour") or arm.get("ArmourBaseMin") or 0)
        es = int(arm.get("EnergyShield") or arm.get("EnergyShieldBaseMin") or 0)
        ward = int(arm.get("Ward") or arm.get("WardBaseMin") or 0)
        bname = str(b.get("name", "")).lower()
        is_runeforged = "runeforged" in bname or ward > 0
        is_rarity_only = bname in ("gold amulet", "gold ring")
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
        elif prefer_defense == "ar_es" and ar > 0 and es > 0:
            pref = 3 if not is_runeforged else 2
            primary_val = ar + es * 3
        elif prefer_defense == "ar_ev" and ar > 0 and ev > 0:
            pref = 3 if not is_runeforged else 2
            primary_val = ar + ev
        else:
            primary_val = ev + es * 3 + ar
        if is_runeforged and prefer_defense != "ward":
            pref -= 1
        if is_rarity_only:
            pref -= 2
        return (pref, primary_val, int(b.get("reqLevel", 1)))

    eligible.sort(key=_score, reverse=True)
    return record(str(eligible[0]["name"]), "defence_then_level",
                  {r["name"]: _score(r) for r in eligible} if trace is not None else {})


def _element_for_skill(gem: GemInfo, game_data: GameData | None = None) -> str:
    if gem.name.lower() in ("cast on critical", "cast on elemental ailment"):
        return "Cold"  # Comet payload
    if toads.carries(gem):
        return "Chaos"
    from poe2_engine.skill_profiles import get_skill_profile

    prof = get_skill_profile(game_data, gem)
    shares = prof.damage_shares()
    best_elem = max(("Lightning", "Cold", "Fire", "Chaos", "Physical"), key=lambda e: float(shares.get(e, 0.0) or 0.0))
    if float(shares.get(best_elem, 0.0) or 0.0) >= 0.25:
        return best_elem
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
    desc_low = (gem.description or "").lower()
    ss_low = " ".join(str(s.get("label", "")) for s in (gem.stat_sets or ())).lower()
    return (
        not gem.weapon_types
        and ("attack" in tags or "melee" in tags)
        and (
            "shield" in low
            or "raised shield" in desc_low
            or "shield attack" in desc_low
            or "shield wave" in desc_low
            or "shield wave" in ss_low
            or low == "fortifying cry"
        )
    )


def _is_crit_caster_minion(gem: GemInfo) -> bool:
    """Return True for PoE2 crit/caster projectile minions that scale strongly with Minion Crit & Cast Speed."""
    low = gem.name.lower()
    return "minion" in set(gem.tags) and any(
        k in low for k in ("frost mage", "storm mage", "skeletal sniper")
    )


def _prefers_two_hand_spell_staff(gem: GemInfo, defense_profile: str) -> bool:
    """Return True for pure high-level-scaling spells where a +7/+8 Two-Handed Staff beats Wand+Focus cleanly."""
    if defense_profile in ("ci_es", "ci_evasion_es"):
        return False
    return gem.name.lower() in ("flameblast", "frostbolt", "bone cage")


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
        if "Two Hand Sword" in gem.weapon_types and (
            low in ("cyclone", "earthrend", "charged slash", "bloodied blade", "sand scour")
            or ("slam" in tags and "Two Hand Sword" in game_data.bases_by_type)
        ):
            return "Two Hand Sword"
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
    if "minion" in tags and "attack" not in tags:
        return "Sceptre"
    if "warcry" in tags:
        if "Two Hand Mace" in game_data.bases_by_type:
            return "Two Hand Mace"
        return "One Hand Mace"
    # PoE2 1.0 Attack Traps & Hazards: prefer Trap/TrapTool when loaded in PoB2, falling back to Dagger!
    if "trap" in tags:
        if "Trap" in game_data.bases_by_type:
            return "Trap"
        if "TrapTool" in game_data.bases_by_type:
            return "TrapTool"
    if "attack" in tags:
        if "Dagger" in game_data.bases_by_type and ("dexterity" in tags or "intelligence" in tags or "trap" in tags or "hazard" in tags):
            return "Dagger"
        if "One Hand Sword" in game_data.bases_by_type:
            return "One Hand Sword"
        return "One Hand Mace"
    return "Wand"


def _pick_weapon_base(
    game_data: GameData,
    weapon_type: str,
    max_req_level: int,
    offense_profile: str = "hit_crit",
    main_gem: GemInfo | None = None,
) -> str:
    # Consult once-per-patch Headless PoB2 Good Base Finder (`optimal_bases` in discovered_mechanisms_v2.json) for Lv 65+ builds!
    if max_req_level >= 65 and weapon_type not in ("Unarmed", "None", ""):
        try:
            from poe2_engine.mechanism_engine import get_discovered_optimal_bases

            is_grenade_q = bool(main_gem and ("grenade" in main_gem.name.lower() or "grenade" in set(main_gem.tags)))
            is_rain_q = bool(
                main_gem
                and (
                    "rain" in (main_gem.description or "").lower()
                    or main_gem.name.lower() in ("siege cascade", "hailstorm rounds", "rain of arrows", "arrow rain")
                )
            )
            elem_q = _element_for_skill(main_gem, game_data).lower() if main_gem is not None else "any"
            sub_key = "grenade" if is_grenade_q else ("rain" if is_rain_q else f"{offense_profile}_{elem_q}")
            disc_names = get_discovered_optimal_bases("weapons", weapon_type, sub_key, offense_profile)
            if disc_names:
                lookup_btype = (
                    "Staff"
                    if weapon_type in ("Quarterstaff", "Staff")
                    else (("Trap" if "Trap" in game_data.bases_by_type else "TrapTool") if weapon_type in ("Trap", "TrapTool") else weapon_type)
                )
                pool_b = [
                    b for b in game_data.bases_by_type.get(lookup_btype, [])
                    if not _is_excluded_special_base(b)
                    and int(b.get("reqLevel", 1)) <= max_req_level
                    and (
                        (b.get("subType") == "Warstaff" or "quarterstaff" in str(b.get("name", "")).lower())
                        if weapon_type == "Quarterstaff"
                        else (
                            (b.get("subType") != "Warstaff" and "quarterstaff" not in str(b.get("name", "")).lower())
                            if weapon_type == "Staff"
                            else True
                        )
                    )
                ]
                by_low = {str(b.get("name", "")).strip().lower(): b for b in pool_b}
                for dname in disc_names:
                    b_hit = by_low.get(dname.strip().lower())
                    if b_hit is None:
                        continue
                    if not is_grenade_q and "cannot load or fire ammunition" in str(b_hit.get("implicit", "")).lower():
                        continue
                    if weapon_type in ("Wand", "Staff") and main_gem is not None:
                        # Respect no_<elem>_spell_mods on element-specific Wands/Staves
                        b_tags = {str(t).lower() for t in (b_hit.get("tags") or ())}
                        if elem_q in ("fire", "cold", "lightning", "chaos", "physical") and f"no_{elem_q}_spell_mods" in b_tags:
                            continue
                    return str(b_hit["name"])
        except Exception:
            pass

    if weapon_type == "Quarterstaff":
        all_qs = [
            b
            for b in game_data.bases_by_type.get("Staff", [])
            if (b.get("subType") == "Warstaff" or "quarterstaff" in b["name"].lower())
            and not _is_excluded_special_base(b)
        ]
        cands = [b for b in all_qs if int(b.get("reqLevel", 1)) <= max_req_level] or all_qs
        if cands:
            if offense_profile in ("hit_crit", "elemental_hit"):
                # Prefer Sinister Quarterstaff (12% base Crit!) for crit attack scaling; avoid 0%-crit Dreaming Quarterstaff
                for pname in ("Sinister Quarterstaff", "Lunar Quarterstaff", "Razor Quarterstaff", "Aegis Quarterstaff"):
                    hit = next((b for b in cands if str(b.get("name", "")).strip().lower() == pname.lower()), None)
                    if hit is not None:
                        return str(hit["name"])
            cands.sort(key=lambda b: ("runeforged" not in b["name"].lower(), int(b.get("reqLevel", 1))), reverse=True)
            return str(cands[0]["name"])
    elif weapon_type == "Staff":
        all_st = [
            b
            for b in game_data.bases_by_type.get("Staff", [])
            if b.get("subType") != "Warstaff"
            and "quarterstaff" not in str(b.get("name", "")).lower()
            and not _is_excluded_special_base(b)
        ]
        cands = [b for b in all_st if int(b.get("reqLevel", 1)) <= max_req_level] or all_st
        if cands:
            elem = _element_for_skill(main_gem, game_data).lower() if main_gem is not None else ""
            is_true_phys = bool(main_gem is not None and elem == "physical" and "physical" in set(main_gem.tags))
            has_elem_lock = elem in ("fire", "cold", "lightning", "chaos") or is_true_phys

            def _no_spell_tags(b: dict[str, Any]) -> set[str]:
                return {
                    str(t).lower()
                    for t in (b.get("tags") or ())
                    if str(t).lower().startswith("no_") and str(t).lower().endswith("_spell_mods")
                }

            def _staff_compat(b: dict[str, Any]) -> bool:
                no_tags = _no_spell_tags(b)
                if not no_tags:
                    return True
                if not has_elem_lock:
                    return False
                return f"no_{elem}_spell_mods" not in no_tags

            compat = [b for b in cands if _staff_compat(b)]
            if compat:
                # Prefer element-neutral standard Staves (0 no_*_spell_mods locks) at highest level
                neutral = [b for b in compat if not _no_spell_tags(b)]
                pick_pool = neutral or compat
                pick_pool.sort(
                    key=lambda b: (
                        "runeforged" not in str(b.get("name", "")).lower(),
                        int(b.get("reqLevel", 1)),
                        str(b.get("name", "")),
                    ),
                    reverse=True,
                )
                return str(pick_pool[0]["name"])
            # Fallback outside level cap only to avoid violating no_<elem>_spell_mods locks
            compat_all = [b for b in all_st if _staff_compat(b)]
            if compat_all:
                compat_all.sort(
                    key=lambda b: (
                        bool(_no_spell_tags(b)),
                        int(b.get("reqLevel", 1)),
                        str(b.get("name", "")),
                    )
                )
                return str(compat_all[0]["name"])
            cands.sort(key=lambda b: ("runeforged" not in str(b.get("name", "")).lower(), int(b.get("reqLevel", 1))), reverse=True)
            return str(cands[0]["name"])
    elif weapon_type == "Wand":
        # Prefer element-neutral Wands (avoiding Volatile/Frigid/Galvanic/Bone/Withered `no_*_spell_mods` tag locks!)
        return _pick_best_base(
            game_data,
            "Wand",
            max_lvl := max_req_level,
            prefer_names=("Dueling Wand", "Twisted Wand", "Critical Wand", "Torture Wand", "Acrid Wand", "Siphoning Wand", "Attuned Wand"),
        )
    elif weapon_type == "Spear" and offense_profile == "elemental_hit":
        # Elemental spears scale flat ele damage -> prefer high APS & 7% base Crit (Akoyan / Soaring / Flying Spear)!
        return _pick_best_base(
            game_data,
            "Spear",
            max_req_level,
            prefer_names=("Akoyan Spear", "Soaring Spear", "Flying Spear", "Seaglass Spear", "Grand Spear"),
        )
    elif weapon_type == "Spear" and offense_profile == "bleed":
        # Bleed spears scale single-hit Physical damage -> prefer highest flat Phys (Grand / Flying / Akoyan / Soaring Spear)
        return _pick_best_base(
            game_data,
            "Spear",
            max_req_level,
            prefer_names=("Grand Spear", "Flying Spear", "Akoyan Spear", "Soaring Spear"),
        )
    elif weapon_type == "Bow" and offense_profile == "poison":
        # Poison bows scale big Phys/Chaos base hit -> Obliterator Bow (62-115 Phys) / Fanatic Bow (Phys+Chaos)!
        return _pick_best_base(
            game_data,
            "Bow",
            max_req_level,
            prefer_names=("Obliterator Bow", "Fanatic Bow", "Gemini Bow", "Warmonger Bow"),
        )
    elif weapon_type == "Crossbow":
        is_grenade = bool(
            main_gem
            and ("grenade" in main_gem.name.lower() or "grenade" in set(main_gem.tags))
        )
        if is_grenade:
            # Trarthan Cannon unlocks `cannon`-tag Grenade CDR (up to 40%) + massive 58-134 Phys base!
            pref_grenade = ("Trarthan Cannon", "Siege Crossbow", "Cannonade Crossbow", "Bombard Crossbow")
            return _pick_best_base(game_data, "Crossbow", max_req_level, prefer_names=pref_grenade)
        else:
            # PoE2 1.0: Gemini Crossbow implicit is now 'Rain Skills fire an additional Projectile' (5% crit),
            # whereas Elegant Crossbow (Lv 78) & Piercing Crossbow (Lv 50) have 8.5% base Crit for bolt skills!
            mlow_xb = main_gem.name.lower() if main_gem else ""
            if mlow_xb in ("siege cascade", "hailstorm rounds"):
                pref_xbows: tuple[str, ...] = ("Gemini Crossbow", "Elegant Crossbow", "Desolate Crossbow", "Flexed Crossbow")
            elif offense_profile in ("bleed", "poison"):
                pref_xbows = ("Trarthan Cannon", "Gemini Crossbow", "Desolate Crossbow", "Stout Crossbow", "Runeforged Dyad Crossbow")
            else:
                pref_xbows = (
                    "Elegant Crossbow",
                    "Engraved Crossbow",
                    "Gemini Crossbow",
                    "Desolate Crossbow",
                    "Intricate Crossbow",
                    "Bleak Crossbow",
                    "Piercing Crossbow",
                    "Runeforged Dyad Crossbow",
                    "Alloy Crossbow",
                    "Varnished Crossbow",
                )
            return _pick_best_base(game_data, "Crossbow", max_req_level, prefer_names=pref_xbows)
    elif weapon_type in ("TrapTool", "Trap"):
        # Heavy Trap (59-88 Phys + 100% Surpassing Chance to Rearm!) & Lead Trap (Lv 51, 100% Rearm!)
        # -> Bladed/Lethal Trap (14% base Crit) -> Brazier/Urn/Clay/Basket Trap campaign ladder!
        pref_traps = (
            ("Heavy Trap", "Amphora Trap", "Mechanised Trap", "Lead Trap", "Spike Trap", "Bladed Trap", "Brazier Trap", "Urn Trap", "Clay Trap", "Basket Trap")
            if offense_profile == "poison"
            else ("Heavy Trap", "Lethal Trap", "Mechanised Trap", "Lead Trap", "Conduit Trap", "Spike Trap", "Bladed Trap", "Brazier Trap", "Urn Trap", "Clay Trap", "Basket Trap")
        )
        trap_btype = "Trap" if "Trap" in game_data.bases_by_type else "TrapTool"
        return _pick_best_base(game_data, trap_btype, max_req_level, prefer_names=pref_traps)
    return _pick_best_base(game_data, weapon_type, max_req_level)


def _defense_profile_for_gem(gem: GemInfo, ascendancy_name: str = "") -> str:
    asc_low = ascendancy_name.strip().lower()
    tags = set(gem.tags)
    is_xbow_gem = "ammunition" in tags or any(w.lower() == "crossbow" for w in (gem.weapon_types or ()))
    if asc_low == "witchhunter":
        # Witchhunter's Sorcery Ward scales 100% off Armour + Evasion — never default to es_hybrid!
        if _is_shield_attack_skill(gem) or (gem.req_str > gem.req_dex and gem.req_str > 0 and not is_xbow_gem):
            return "life_armour"
        return "life_evasion"
    if asc_low in ("gemling legionnaire", "tactician") and is_xbow_gem:
        # Mercenary bottom STR/DEX tree corner scales Life/Evasion/Armour/EV-ES, never pure es_hybrid!
        return "life_evasion"
    if asc_low in ("lich", "abyssal lich"):
        # Lich Eternal Life / Soulless Form scale directly off Energy Shield!
        return "es_hybrid"
    if gem.name.lower() in ("cast on critical", "cast on elemental ailment"):
        return "es_hybrid"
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
    # Minions (including 0-req Ascendancy Djinn) and pure Spells (including Str/Int Spell Totem) naturally scale ES+Spirit!
    if "minion" in tags or ("spell" in tags and "attack" not in tags):
        return "es_hybrid"
    if gem.req_int > max(gem.req_str, gem.req_dex) and gem.req_int > 0:
        return "es_hybrid"
    if gem.req_str >= max(gem.req_dex, gem.req_int) and gem.req_str > 0:
        return "life_armour"
    if "attack" in tags and gem.req_dex > 0 and gem.req_int > 0 and gem.req_dex >= gem.req_int:
        return "evasion_es"
    if gem.req_int >= max(gem.req_str, gem.req_dex) and gem.req_int > 0:
        return "es_hybrid"
    return "life_evasion"


# Both choices of the Act 2 reward "Medallion" give a slot. The Lua bridge grants the same one.
QUEST_CHARM_LEVEL = 26
# Patch 1.0 & Preview (`CalcPerform.lua:2116`, `ItemsTab.lua:288`) allow up to six Charm slots.
MAX_CHARMS = 6


def resolve_belt_charm_slots(belt_raw: str) -> int:
    """Resolve exact active Charm slot count (1..6) from a PoB2 raw Belt item text block."""
    if not belt_raw:
        return 1
    lines = [ln.strip() for ln in belt_raw.splitlines() if ln.strip()]
    for ln in lines:
        m_hdr = re.match(r"^Charm Slots:\s*(\d+)\b", ln, re.I)
        if m_hdr:
            return max(1, min(MAX_CHARMS, int(m_hdr.group(1))))

    selected_var: str | None = None
    version_count = 0
    current_ver_idx = 0
    explicit_ver = 0
    for ln in lines:
        if ln.startswith("Version:"):
            version_count += 1
            if "current" in ln.split(":", 1)[1].strip().lower():
                current_ver_idx = version_count
        elif ln.startswith("Selected Version:"):
            m_sver = re.match(r"^Selected Version:\s*(\d+)", ln, re.I)
            if m_sver:
                explicit_ver = int(m_sver.group(1))
        elif selected_var is None:
            m_sv = re.match(r"^Selected Variant:\s*(\S+)", ln, re.I)
            if m_sv:
                selected_var = m_sv.group(1).strip()
    selected_ver = (
        explicit_ver
        if 1 <= explicit_ver <= version_count
        else (current_ver_idx if current_ver_idx > 0 else version_count)
    )

    base_slots: int | None = None
    extra_slots = 0
    for ln in lines:
        rem = ln
        skip_ln = False
        while rem.startswith("{"):
            m_tg = re.match(r"^\{(version|variant|group|base):([^}]+)\}(.*)$", rem)
            if not m_tg:
                break
            tk, tv, rem = m_tg.group(1), m_tg.group(2), m_tg.group(3).strip()
            toks = {p.strip() for p in tv.split(",") if p.strip()}
            if tk == "version" and selected_ver > 0 and str(selected_ver) not in toks:
                skip_ln = True
                break
            if tk == "variant" and selected_var is not None and selected_var not in toks:
                skip_ln = True
                break
        if skip_ln:
            continue
        m_r = re.search(r"\{range:([0-9.]+)\}", rem)
        r_val = float(m_r.group(1)) if m_r else 0.5
        clean = re.sub(r"\{[^}]+\}", "", rem).strip()

        m_base_rng = re.search(r"\bHas\s+\((\d+)-(\d+)\)\s+Charm\s+Slots?\b", clean, re.I)
        if m_base_rng:
            lo, hi = int(m_base_rng.group(1)), int(m_base_rng.group(2))
            base_slots = int(lo + r_val * (hi - lo) + 0.5)
            continue
        m_base_fix = re.search(r"\bHas\s+(\d+)\s+Charm\s+Slots?\b", clean, re.I)
        if m_base_fix:
            base_slots = int(m_base_fix.group(1))
            continue
        m_plus_rng = re.search(r"(?:Has\s+)?\+\((\d+)-(\d+)\)\s+(?:to\s+)?Charm\s+Slots?\b", clean, re.I)
        if m_plus_rng:
            lo, hi = int(m_plus_rng.group(1)), int(m_plus_rng.group(2))
            extra_slots += int(lo + r_val * (hi - lo) + 0.5)
            continue
        m_plus_fix = re.search(r"(?:Has\s+)?\+(\d+)\s+(?:to\s+)?Charm\s+Slots?\b", clean, re.I)
        if m_plus_fix:
            extra_slots += int(m_plus_fix.group(1))

    resolved = (base_slots if base_slots is not None else 1) + extra_slots
    return max(1, min(MAX_CHARMS, resolved))


def generated_loadout_items(items: list[dict[str, Any]], nodes: set[int], game_data: GameData | None) -> list[dict[str, Any]]:
    """Keep generated charm slots empty when the tree budgets Sacred Flow Spirit."""
    if game_data and any(game_data.nodes.get(n, {}).get("name") == "Sacred Flow" for n in nodes):
        return [item for item in items if not str(item.get("slot", "")).startswith("Charm ")]
    return cap_charms_to_belt(items)


def cap_charms_to_belt(items: list[dict[str, Any]], level: int = 90) -> list[dict[str, Any]]:
    """Drop charms beyond the slots of the equipped belt and the Act 2 quest."""
    belt_raw = next((str(it.get("raw", "")) for it in items if str(it.get("slot", "")) == "Belt"), "")
    if not belt_raw:
        return items
    allowed = min(MAX_CHARMS, resolve_belt_charm_slots(belt_raw) + (level >= QUEST_CHARM_LEVEL))
    out: list[dict[str, Any]] = []
    for it in items:
        sl = str(it.get("slot", ""))
        if sl.startswith("Charm "):
            try:
                c_idx = int(sl.split(" ", 1)[1])
                if c_idx > allowed:
                    continue
            except ValueError:
                pass
        out.append(it)
    return out


_DEAD_MANA_LEECH_RE = re.compile(
    r"^(?:Leech|Leeches)\s+[\d.]+%\s+of\s+Physical(?:\s+Attack)?\s+Damage\s+as\s+Mana$",
    re.IGNORECASE,
)


def prune_dead_gear_slots(
    items: list[dict[str, Any]],
    *,
    allocated_node_ids: set[int] | list[int] | tuple[int, ...] = (),
    blood_magic: bool = False,
    chaos_immune: bool = False,
    defense_profile: str = "",
) -> list[dict[str, Any]]:
    """Remove strictly inert auxiliary slots and replace dead Blood Magic Mana Leech suffixes on rare rings."""
    alloc_set = {int(n) for n in allocated_node_ids} if allocated_node_ids else set()
    has_prosperos_blade = 1053 in alloc_set
    is_ci = bool(chaos_immune or defense_profile in ("ci_es", "ci_evasion_es"))
    out: list[dict[str, Any]] = []
    for it in items:
        sl = str(it.get("slot", ""))
        raw = str(it.get("raw", ""))
        is_unique = "Rarity: UNIQUE" in raw
        if sl in ("Prospero's Coin 1", "Prospero's Coin 2") and alloc_set and not has_prosperos_blade:
            continue
        if sl == "Flask 1" and is_ci and not is_unique and "Ultimate Life Flask" in raw:
            continue
        if sl == "Flask 2" and blood_magic and not is_unique and "Ultimate Mana Flask" in raw:
            continue
        if blood_magic and not is_unique and sl.startswith("Ring ") and "Rarity: RARE" in raw:
            lines = raw.splitlines()
            start = next(
                (i + 1 + int(ln.split(":")[1]) for i, ln in enumerate(lines) if ln.startswith("Implicits:")),
                len(lines),
            )
            changed = False
            exp_text = "\n".join(lines[start:])
            # Legal ModItem.lua ring suffix fallbacks (LifeRegeneration7 max 18, Strength6 25, Dexterity6 25, Intelligence6 25)
            for idx in range(start, len(lines)):
                if _DEAD_MANA_LEECH_RE.match(lines[idx].strip()):
                    for repl_key, repl_line in (
                        ("life regeneration per second", "18 Life Regeneration per second"),
                        ("to strength", "+25 to Strength"),
                        ("to dexterity", "+25 to Dexterity"),
                        ("to intelligence", "+25 to Intelligence"),
                    ):
                        if repl_key not in exp_text.lower():
                            lines[idx] = repl_line
                            exp_text += "\n" + repl_line
                            changed = True
                            break
            if changed:
                it = dict(it, raw="\n".join(lines))
        out.append(it)
    return out


def _make_raw_item(
    title: str,
    base_name: str,
    mods: list[str],
    quality: int = 20,
    runes: list[str] | None = None,
    enchants: list[str] | None = None,
    implicits: list[str] | None = None,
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
    imps = [i for i in (implicits or []) if i]
    lines.append(f"Implicits: {len(ench) + len(imps)}")
    for e in ench:
        lines.append(f"{{enchant}}{e}")
    for imp in imps:
        lines.append(imp)
    lines.extend(m for m in mods if m)
    return "\n".join(lines)


def _stat_rune_for_axis(
    stat_axis: str,
    rune_tier: str,
    tier_name: str = "endgame",
    prefer_mana_regen: bool = False,
) -> str:
    """Return a ModRunes.lua-verified attribute or mana rune matching `(stat_axis, rune_tier, tier_name)`."""
    sa = _normalize_stat_axis(stat_axis)
    is_endgame = (tier_name or "").strip().lower() == "endgame"
    if sa == "str_stack":
        base = "Robust Rune"
    elif sa == "dex_stack":
        base = "Adept Rune"
    elif sa == "int_stack":
        base = "Resolve Rune"
    elif sa == "mana_stack":
        base = "Inspiration Rune" if prefer_mana_regen else "Mind Rune"
    else:
        return ""
    if rune_tier == "soul_core" and is_endgame:
        return f"Perfect {base}"
    if rune_tier in ("greater", "soul_core"):
        return f"Greater {base}"
    return base


def _pick_weapon_runes(
    weapon_type: str,
    element: str,
    is_spell: bool,
    is_minion: bool,
    rune_tier: str,
    offense_profile: str = "hit_crit",
    tier_name: str = "endgame",
    is_grenade: bool = False,
    is_command_minion: bool = False,
    stat_axis: str = "",
) -> list[str]:
    if rune_tier == "none":
        return []
    sa = _normalize_stat_axis(stat_axis)
    slots = 2 if weapon_type in TWO_HAND_WEAPON_TYPES else 1
    is_endgame_tier = (tier_name or "").strip().lower() == "endgame"
    if sa == "mana_stack" and weapon_type in ("Wand", "Staff"):
        mind_r = _stat_rune_for_axis("mana_stack", rune_tier, tier_name, prefer_mana_regen=False)
        insp_r = _stat_rune_for_axis("mana_stack", rune_tier, tier_name, prefer_mana_regen=True)
        if slots == 2:
            if rune_tier == "soul_core" and is_endgame_tier:
                return ["Hedgewitch Assandra's Rune of Wisdom", mind_r]
            return [mind_r, insp_r]
        return [mind_r]
    if is_minion and weapon_type == "Sceptre":
        # Sceptres have specificType='sceptre' in PoE2 0_5 (must use ModRunes.lua 'sceptre'-key runes/idols!)
        if is_command_minion and rune_tier == "soul_core":
            # Xipocado's Soul Core of Dominion (sceptre, limit=1): Minions deal 40% increased Damage with Command Skills
            return ["Xipocado's Soul Core of Dominion"] * slots
        r = "Rabbit Idol" if rune_tier == "soul_core" else "Primate Idol"
        return [r] * slots
    if is_spell:
        # Endgame Caster Wand/Staff: Hedgewitch Assandra's Rune of Wisdom (+1 to Level of all Spell Skills, limit=1)
        if rune_tier == "soul_core" and is_endgame_tier and weapon_type in ("Wand", "Staff"):
            if slots == 1:
                return ["Hedgewitch Assandra's Rune of Wisdom"]
            second = "Perfect Iron Rune" if offense_profile == "chaos_dot" else (
                "Greater Storm Rune" if element == "Lightning"
                else ("Greater Glacial Rune" if element == "Cold"
                      else ("Greater Desert Rune" if element == "Fire" else "Perfect Iron Rune"))
            )
            return ["Hedgewitch Assandra's Rune of Wisdom", second]
        if offense_profile == "chaos_dot":
            r = "Perfect Iron Rune" if rune_tier == "soul_core" else ("Greater Iron Rune" if rune_tier == "greater" else "Iron Rune")
            return [r] * slots
        if element == "Lightning":
            r = "Greater Storm Rune" if rune_tier in ("greater", "soul_core") else "Storm Rune"
        elif element == "Cold":
            r = "Greater Glacial Rune" if rune_tier in ("greater", "soul_core") else "Glacial Rune"
        elif element == "Fire":
            r = "Greater Desert Rune" if rune_tier in ("greater", "soul_core") else "Desert Rune"
        else:
            r = "Greater Iron Rune" if rune_tier in ("greater", "soul_core") else "Iron Rune"
        return [r] * slots
    # Grenade Crossbows: +1 Grenade Skill Gems (Jiquani's) + 10% double grenade activation (Ancient Rune of Detonation)
    if is_grenade and weapon_type == "Crossbow":
        if rune_tier == "soul_core" and is_endgame_tier:
            return ["Jiquani's Soul Core of Munitions", "Ancient Rune of Detonation"] if slots == 2 else ["Jiquani's Soul Core of Munitions"]
        if rune_tier == "soul_core":
            return ["Ancient Rune of Detonation", "Greater Iron Rune"] if slots == 2 else ["Ancient Rune of Detonation"]
        if rune_tier == "greater":
            return ["Ancient Rune of Detonation", "Greater Iron Rune"] if slots == 2 else ["Greater Iron Rune"]
        return ["Iron Rune"] * slots
    # Bleed weapons: Soul Core of Opiloti (40% inc Bleed Magnitude, limit=1) + Farrul's/Perfect Iron Rune
    if offense_profile == "bleed":
        if rune_tier == "soul_core" and is_endgame_tier:
            return ["Soul Core of Opiloti", "Farrul's Rune of the Hunt"] if slots == 2 else ["Soul Core of Opiloti"]
        if rune_tier == "soul_core":
            return ["Soul Core of Opiloti", "Greater Iron Rune"] if slots == 2 else ["Soul Core of Opiloti"]
        r = "Greater Iron Rune" if rune_tier == "greater" else "Iron Rune"
        return [r] * slots
    # Poison weapons: Idol of Thruldana (+1 max Poisons, limit=1) + Soul Core of Tacati (25% Poison Magnitude)
    if offense_profile == "poison":
        if rune_tier == "soul_core" and is_endgame_tier:
            return ["Idol of Thruldana", "Soul Core of Tacati"] if slots == 2 else ["Soul Core of Tacati"]
        if rune_tier == "soul_core":
            return ["Soul Core of Tacati", "Greater Iron Rune"] if slots == 2 else ["Soul Core of Tacati"]
        r = "Greater Iron Rune" if rune_tier == "greater" else "Iron Rune"
        return [r] * slots
    # Attack weapons: PoE2 0.5 Endgame Beast runes (strictly endgame tier only, limit=1 each!)
    if offense_profile == "elemental_hit":
        if rune_tier == "soul_core" and is_endgame_tier:
            # Saqawal's (Gain 5% as Extra all Elements) + Farrul's (50% inc Attack Dmg vs Rare/Unique, Bonded +1 Attack Skills)
            return (["Saqawal's Rune of the Sky", "Farrul's Rune of the Hunt"] if slots == 2 else ["Saqawal's Rune of the Sky"])
        if rune_tier == "soul_core":
            # Mid-game: Soul Core of Citaqualotl grants 40% increased Elemental Damage with Attacks
            return (["Soul Core of Citaqualotl", "Soul Core of Ticaba"] if slots == 2 else ["Soul Core of Citaqualotl"])
        if rune_tier == "greater":
            return (["Greater Storm Rune", "Greater Glacial Rune"] if slots == 2 else ["Greater Storm Rune"])
        return (["Storm Rune", "Glacial Rune"] if slots == 2 else ["Storm Rune"])
    if rune_tier == "soul_core" and is_endgame_tier:
        # Works cleanly even with Brutality III (no elemental/chaos dependency)
        return (["Farrul's Rune of the Hunt", "Soul Core of Ticaba"] if slots == 2 else ["Farrul's Rune of the Hunt"])
    if rune_tier == "soul_core" and element in ("Lightning", "Cold", "Fire"):
        return (["Greater Iron Rune", "Soul Core of Citaqualotl"] if slots == 2 else ["Soul Core of Citaqualotl"])
    if rune_tier == "soul_core":
        return (["Greater Iron Rune", "Soul Core of Ticaba"] if slots == 2 else ["Greater Iron Rune"])
    r = "Greater Iron Rune" if rune_tier == "greater" else "Iron Rune"
    return [r] * slots


def _pick_armour_runes(
    slot: str,
    def_profile: str,
    rune_tier: str,
    offense_profile: str = "hit_crit",
    tier_name: str = "endgame",
    is_ele_spell: bool = False,
    use_armour_to_ele_rune: bool = False,
    stat_axis: str = "",
) -> list[str]:
    if rune_tier == "none":
        return []
    sa = _normalize_stat_axis(stat_axis)
    is_ci = def_profile in ("ci_es", "ci_evasion_es")
    is_endgame = (tier_name or "").strip().lower() == "endgame"
    if sa in ("str_stack", "dex_stack", "int_stack"):
        stat_r = _stat_rune_for_axis(sa, rune_tier, tier_name)
        if slot == "Body Armour":
            return [stat_r, stat_r]
        if slot == "Helmet" and rune_tier == "soul_core" and is_endgame:
            # Legacy of Greymake (helmet, limit=1, limitId=AldursLegacyLimit1, levelReq=65): +50 to all Attributes!
            return ["Legacy of Greymake"]
        return [stat_r]
    if sa == "mana_stack":
        mind_r = _stat_rune_for_axis("mana_stack", rune_tier, tier_name, prefer_mana_regen=False)
        insp_r = _stat_rune_for_axis("mana_stack", rune_tier, tier_name, prefer_mana_regen=True)
        if slot == "Body Armour":
            return [mind_r, mind_r]
        if slot == "Helmet":
            return ["Soul Core of Zalatl"] if rune_tier == "soul_core" else [mind_r]
        if slot == "Gloves":
            return [insp_r]
        return [mind_r]
    iron_top = "Perfect Iron Rune" if (rune_tier == "soul_core" and is_endgame) else ("Greater Iron Rune" if rune_tier in ("greater", "soul_core") else "Iron Rune")
    mana_regen_rune = (
        "Perfect Inspiration Rune" if (rune_tier == "soul_core" and is_endgame)
        else ("Greater Inspiration Rune" if rune_tier in ("greater", "soul_core") else "Inspiration Rune")
    )
    if is_ci:
        # Chaos Inoculation: ZERO Life (no Soul Core of Jiquani) and ZERO Chaos Res (no Soul Core of Tacati)!
        # Maximize local ES / EV+ES pool via Perfect/Greater Iron Runes, plus Cost Efficiency / Mana Regen on high-mana elemental casters.
        if slot == "Body Armour":
            return [iron_top, iron_top]
        if slot == "Helmet" and is_ele_spell and rune_tier == "soul_core":
            # Idol of Eeshta (helmet, limit=1, levelReq=50): 15% increased Cost Efficiency!
            return ["Idol of Eeshta"]
        if slot == "Gloves" and is_ele_spell and rune_tier in ("greater", "soul_core"):
            # Perfect/Greater Inspiration Rune (armour): +21%/+18% increased Mana Regeneration Rate!
            return [mana_regen_rune]
        if slot == "Gloves" and offense_profile == "bleed" and rune_tier in ("greater", "soul_core"):
            return ["Wolf Idol"]
        return [iron_top]
    life_regen_rune = (
        "Tecrod's Gaze" if (rune_tier == "soul_core" and is_endgame)
        else (
            "Perfect Rebirth Rune" if rune_tier == "soul_core"
            else ("Greater Rebirth Rune" if rune_tier == "greater" else "Rebirth Rune")
        )
    )
    if slot == "Body Armour":
        if rune_tier == "soul_core":
            # Respect PoE2 0_5 limit=1 on Soul Core of Jiquani (max 1 across character!)
            if def_profile == "es_hybrid":
                # Give non-elemental es_hybrid casters real sustained Life Regen (Tecrod's Gaze 1.5%/s @ endgame, Perfect Rebirth Rune 0.5%/s @ mid)
                return ["Soul Core of Jiquani", mana_regen_rune if is_ele_spell else life_regen_rune]
            if use_armour_to_ele_rune and is_endgame and def_profile == "life_armour":
                # Legacy of Blackbraid (body armour, limit=1, levelReq=65): +50% of Armour also applies to Elemental Damage!
                return ["Soul Core of Jiquani", "Legacy of Blackbraid"]
            return ["Soul Core of Jiquani", "Greater Iron Rune"]
        if def_profile == "es_hybrid":
            return ["Greater Iron Rune", life_regen_rune] if rune_tier == "greater" else ["Iron Rune", life_regen_rune]
        return ["Greater Iron Rune", "Greater Body Rune"] if rune_tier == "greater" else ["Iron Rune", "Body Rune"]
    if slot == "Shield" and use_armour_to_ele_rune and is_endgame and rune_tier == "soul_core" and def_profile == "life_armour":
        # Idol of Greust (shield, limit=1): +25% of Armour also applies to Elemental Damage!
        return ["Idol of Greust"]
    if slot == "Gloves" and is_ele_spell and rune_tier in ("greater", "soul_core"):
        return [mana_regen_rune]
    if slot == "Gloves" and offense_profile == "bleed" and rune_tier in ("greater", "soul_core"):
        return ["Wolf Idol"]
    if rune_tier == "soul_core":
        if slot == "Helmet":
            if is_ele_spell:
                # Idol of Eeshta (15% Cost Efficiency) outperforms Soul Core of Zalatl (+5% Max Mana) on Archmage/high-mana casters!
                return ["Idol of Eeshta"]
            return ["Soul Core of Zalatl" if def_profile == "es_hybrid" else "Soul Core of Citaqualotl"]
        if slot == "Boots":
            return ["Soul Core of Tacati"]
        return ["Soul Core of Citaqualotl"]
    return ["Greater Iron Rune" if rune_tier == "greater" else "Iron Rune"]


# PoE2 0.5 Liquid/Distilled Emotion tier ladder (from PoB2 Data/LiquidEmotions.lua)
EMOTION_TIER: dict[str, int] = {
    "ire": 1,
    "guilt": 2,
    "greed": 3,
    "paranoia": 4,
    "envy": 5,
    "disgust": 6,
    "despair": 7,
    "fear": 8,
    "suffering": 9,
    "isolation": 10,
    "melancholy": 11,
    "ferocity": 11,
    "contempt": 11,
}

# Max Liquid Emotion tier allowed per budget tier (never T9 Suffering / T10 Isolation on SSF/Super Budget/League Start!)
TIER_MAX_ANOINT_EMOTION: dict[str, int] = {
    "campaign_early": 0,
    "campaign_mid": 0,
    "super_budget": 5,   # Up to Envy (T5); blocks Disgust/Despair/Fear/Suffering/Isolation on 0.5D
    "ssf": 6,            # Up to Disgust (T6); realistic self-found Delirium, blocks T8-T10
    "starter": 7,        # Up to Despair (T7); blocks T8 Fear / T9 Suffering / T10 Isolation on 2D
    "league_start": 7,
    "mid": 9,            # Up to Suffering (T9); Isolation reserved for Endgame
    "mid_game": 9,
    "endgame": 11,       # Full access including T10 Isolation & Potent Endgame emotions
}

_ANOINTABLE_NOTABLES_CACHE: dict[str, set[str]] = {}
_ANOINT_RECIPES_CACHE: dict[str, dict[str, tuple[str, ...]]] = {}


def _get_anoint_recipes(tree_version: str) -> dict[str, tuple[str, ...]]:
    """Load exact notable -> Liquid Emotion recipe tuple mapping from extracted cache or PoB2 TreeData."""
    ver = tree_version or "0_5"
    if ver in _ANOINT_RECIPES_CACHE:
        return _ANOINT_RECIPES_CACHE[ver]
    recipes: dict[str, tuple[str, ...]] = {}
    candidates: list[Path] = []
    cache_tree_path = CACHE_DIR / "tree.json"
    if cache_tree_path.exists():
        candidates.append(cache_tree_path)
    pob_tree_json = POB_SRC / "TreeData" / ver / "tree.json"
    if pob_tree_json.exists():
        candidates.append(pob_tree_json)
    # When a newly released tree version (e.g. 1_0) has not populated Liquid Emotion recipes in tree.lua yet,
    # fall back to 0_5 recipe tiers (matched strictly against notables that still exist in `game_data.nodes`).
    fallback_05 = POB_SRC / "TreeData" / "0_5" / "tree.json"
    if fallback_05.exists() and fallback_05 not in candidates:
        candidates.append(fallback_05)
    for cand in candidates:
        try:
            raw_tree = json.loads(cand.read_text(encoding="utf-8"))
            if cand == cache_tree_path and str(raw_tree.get("treeVersion", "")) not in ("", ver):
                continue
            for n in (raw_tree.get("nodes") or {}).values():
                if n.get("isNotable") and not n.get("ascendancyName") and n.get("recipe"):
                    nm = str(n.get("name", "")).strip()
                    rec = tuple(str(e).strip() for e in (n.get("recipe") or []) if str(e).strip())
                    if nm and rec:
                        recipes[nm] = rec
            if recipes:
                break
        except Exception:
            pass
    _ANOINT_RECIPES_CACHE[ver] = recipes
    _ANOINTABLE_NOTABLES_CACHE[ver] = set(recipes.keys())
    return recipes


def _get_anointable_notable_names(tree_version: str) -> set[str]:
    """Load exact anointable notable names (with non-empty Liquid Emotion `recipe`) from PoB2 TreeData."""
    return set(_get_anoint_recipes(tree_version).keys())


def _anoint_recipe_max_tier(recipe: tuple[str, ...] | list[str] | None) -> int:
    if not recipe:
        return 99
    return max((EMOTION_TIER.get(str(e).strip().lower(), 10) for e in recipe), default=99)


def _pick_anoint_notable(
    game_data: GameData,
    main_gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    offense_profile: str = "hit_crit",
    tier_name: str = "endgame",
    excluded_notables: set[str] | None = None,
    stat_axis: str = "",
    has_brutality: bool = False,
) -> str:
    """Dynamically pick the strongest budget-legal Liquid Emotion Amulet Anoint Notable (excluding already allocated notables)."""
    tlow = (tier_name or "endgame").strip().lower()
    max_emotion_tier = TIER_MAX_ANOINT_EMOTION.get(tlow, 11)
    if max_emotion_tier <= 0:
        return ""

    from poe2_engine.skill_profiles import get_skill_profile

    excl = {n.strip().lower() for n in (excluded_notables or ()) if n and n.strip()}
    tags = set(main_gem.tags)
    is_minion = "minion" in tags or offense_profile == "minion_spirit"
    is_shield_atk = _is_shield_attack_skill(main_gem)
    is_crit_profile = offense_profile in ("hit_crit", "elemental_hit") and not is_shield_atk
    is_dot_profile = offense_profile in ("chaos_dot", "bleed", "ignite", "poison")
    sk_prof = get_skill_profile(game_data, main_gem)
    eff_elem_tags = sk_prof.effective_element_tags(main_gem)
    has_ele_damage = (not has_brutality) and (
        bool(eff_elem_tags & {"fire", "cold", "lightning"})
        or offense_profile in ("elemental_hit", "ignite")
        or is_minion
    )
    kws: list[tuple[str, float]] = [
        ("more damage", 6.0),
        ("damage penetrates", 5.5 if (not is_dot_profile and has_ele_damage) else 0.0),
    ]
    if is_crit_profile:
        kws.extend([
            ("critical damage bonus", 5.5),
            ("critical hit chance", 4.5),
        ])
    elif not is_dot_profile and not is_shield_atk and not is_minion:
        kws.extend([
            ("critical damage bonus", 2.0),
            ("critical hit chance", 1.8),
        ])
    if offense_profile == "chaos_dot":
        kws.extend([
            ("chaos damage", 7.0),
            ("damage over time", 7.5),
            ("wither", 6.5),
            ("spell damage", 5.0),
            ("cast speed", 4.5),
        ])
    if is_shield_atk:
        kws.extend([("shield", 7.0), ("armour", 4.5), ("block", 4.0)])
    if offense_profile == "elemental_hit":
        kws.extend([
            ("elemental damage", 6.5),
            ("attack speed", 5.5),
            ("damage penetrates", 6.0),
            ("ailment", 4.5),
            ("lightning damage", 4.0),
            ("cold damage", 4.0),
            ("fire damage", 4.0),
        ])
    elif offense_profile == "bleed":
        kws.extend([("bleeding", 7.5), ("aggravated", 7.0), ("magnitude of bleeding", 8.0), ("ailment", 4.5)])
    elif offense_profile == "ignite":
        kws.extend([("ignite", 7.5), ("burning", 6.0), ("magnitude of ignite", 8.0), ("flammability", 6.5), ("ailment", 4.5)])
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
        if elem in eff_elem_tags:
            kws.append((f"{elem} damage", 5.5))
    if sk_prof.payoff_condition == "freeze":
        kws.extend([("frozen", 5.5), ("freeze", 3.5)])
    if "crossbow" in eff_elem_tags or "ammunition" in tags:
        kws.append(("reload", 5.5))
    if defense_profile == "ci_es":
        kws.extend([("maximum energy shield", 5.0), ("energy shield recharge", 3.5), ("faster start of energy shield recharge", 3.5)])
    elif defense_profile == "ci_evasion_es":
        kws.extend([("maximum energy shield", 4.5), ("evasion", 3.5), ("deflection", 3.5), ("energy shield from equipped helmet", 4.5)])
    elif defense_profile == "es_hybrid":
        kws.append(("maximum energy shield", 3.5))
    elif defense_profile == "evasion_es":
        kws.extend([("deflection", 3.5), ("maximum energy shield", 3.5), ("evasion", 2.5)])
    elif defense_profile == "life_evasion":
        kws.append(("deflection", 3.5))
    if "trap" in tags or "hazard" in tags:
        kws.extend([("hazard", 8.0), ("trap", 8.0), ("cooldown recovery", 6.5)])
    wt_low = weapon_type.lower()
    if "bow" in wt_low:
        kws.append(("bow", 5.0))
    elif "quarterstaff" in wt_low:
        kws.append(("quarterstaff", 5.0))
    elif "spear" in wt_low:
        kws.append(("spear", 4.5))
    elif "crossbow" in wt_low:
        kws.append(("crossbow", 4.5))
    sa = _normalize_stat_axis(stat_axis)
    if sa == "str_stack":
        kws.extend([("increased strength", 9.0), ("to strength", 5.5), ("all attributes", 8.0), ("increased attributes", 8.5)])
    elif sa == "dex_stack":
        kws.extend([("increased dexterity", 9.0), ("to dexterity", 5.5), ("all attributes", 8.0), ("increased attributes", 8.5)])
    elif sa == "int_stack":
        kws.extend([("increased intelligence", 9.0), ("to intelligence", 5.5), ("all attributes", 8.0), ("increased attributes", 8.5)])
    elif sa == "mana_stack":
        kws.extend([("maximum mana", 8.5), ("mana regeneration", 6.5), ("increased intelligence", 6.0), ("damage is taken from mana", 7.0)])

    recipe_map = _get_anoint_recipes(game_data.tree_version)
    has_node_recipes = any(bool(n.get("recipe")) for n in game_data.nodes.values())

    best_name = ""
    best_val = 0.0
    for node in game_data.nodes.values():
        if not node.get("isNotable") or node.get("ascendancyName"):
            continue
        name = str(node.get("name", "")).strip()
        if not name or not all(ch.isalpha() or ch in (" ", "'", "-") for ch in name):
            continue
        if name.lower() in excl:
            continue
        recipe = node.get("recipe") if has_node_recipes else recipe_map.get(name)
        if not recipe:
            recipe = recipe_map.get(name)
        if recipe_map or has_node_recipes:
            if not recipe:
                continue
            if _anoint_recipe_max_tier(recipe) > max_emotion_tier:
                continue
        text = " ".join(node.get("stats", [])).lower()
        if not text or "cannot " in text or "less " in text:
            continue
        # Avoid conditional dead traps on passive minion builds (e.g. "if you've Hit Recently" on Emboldening Lead)
        if is_minion and ("if you've hit recently" in text or "if you have hit recently" in text):
            continue
        if not has_ele_damage and "penetrates" in text and "elemental resistance" in text:
            continue
        if not is_minion and "command skills" in text:
            continue
        val = sum(w for kw, w in kws if kw in text)
        if val > best_val:
            best_val = val
            best_name = name
    return best_name


def _replace_amulet_anoint_in_raw(raw: str, new_notable: str) -> str:
    """Replace or insert `{enchant}Allocates <new_notable>` on an Amulet item raw text while keeping `Implicits:` exact."""
    lines = raw.splitlines()
    old_idx = next((i for i, ln in enumerate(lines) if ln.strip().startswith("{enchant}Allocates ")), None)
    if old_idx is not None:
        if new_notable:
            lines[old_idx] = f"{{enchant}}Allocates {new_notable}"
        else:
            lines.pop(old_idx)
            imp_idx = next((i for i, ln in enumerate(lines) if ln.strip().startswith("Implicits:")), None)
            if imp_idx is not None:
                try:
                    cur_imp = int(lines[imp_idx].split(":", 1)[1].strip())
                    lines[imp_idx] = f"Implicits: {max(0, cur_imp - 1)}"
                except ValueError:
                    pass
        return "\n".join(lines)
    if not new_notable:
        return raw
    imp_idx = next((i for i, ln in enumerate(lines) if ln.strip().startswith("Implicits:")), None)
    if imp_idx is not None:
        try:
            cur_imp = int(lines[imp_idx].split(":", 1)[1].strip())
            lines[imp_idx] = f"Implicits: {cur_imp + 1}"
        except ValueError:
            pass
        lines.insert(imp_idx + 1, f"{{enchant}}Allocates {new_notable}")
    else:
        lines.append("Implicits: 1")
        lines.append(f"{{enchant}}Allocates {new_notable}")
    return "\n".join(lines)


def reselect_amulet_anoint(
    gear_plan: GearPlan,
    game_data: GameData,
    main_gem: GemInfo,
    tier_name: str = "endgame",
    excluded_notables: set[str] | None = None,
    has_brutality: bool = False,
) -> GearPlan:
    """Re-select a budget-legal Amulet anoint if the current anoint duplicates an allocated tree notable, exceeds tier cap, or is dead."""
    tlow = (tier_name or "endgame").strip().lower()
    t_key = "starter" if tlow == "league_start" else ("mid" if tlow == "mid_game" else tlow)
    t = TIER_MODS.get(t_key, TIER_MODS["starter"])
    if not t.get("use_anoint"):
        return gear_plan

    from poe2_engine.skill_profiles import get_skill_profile

    excl = {n.strip().lower() for n in (excluded_notables or ()) if n and n.strip()}
    recipe_map = _get_anoint_recipes(game_data.tree_version)
    max_tier = TIER_MAX_ANOINT_EMOTION.get(tlow, 11)
    cur = (gear_plan.anoint_notable or "").strip()
    cur_recipe = recipe_map.get(cur)
    is_minion = "minion" in set(main_gem.tags) or gear_plan.offense_profile == "minion_spirit"
    eff_elem_tags = get_skill_profile(game_data, main_gem).effective_element_tags(main_gem)
    has_ele_damage = (not has_brutality) and (
        bool(eff_elem_tags & {"fire", "cold", "lightning"})
        or gear_plan.offense_profile in ("elemental_hit", "ignite")
        or is_minion
    )
    cur_node_text = next(
        (" ".join(nd.get("stats", [])).lower() for nd in game_data.nodes.values() if str(nd.get("name", "")).strip().lower() == cur.lower()),
        "",
    )
    cur_is_dead = (
        (not has_ele_damage and "penetrates" in cur_node_text and "elemental resistance" in cur_node_text)
        or (not is_minion and "command skills" in cur_node_text)
    )
    cur_ok = bool(cur) and (not cur_is_dead) and (cur.lower() not in excl) and (cur_recipe is None or _anoint_recipe_max_tier(cur_recipe) <= max_tier)
    if cur_ok:
        return gear_plan

    new_anoint = _pick_anoint_notable(
        game_data=game_data,
        main_gem=main_gem,
        weapon_type=gear_plan.weapon_type,
        defense_profile=gear_plan.defense_profile,
        offense_profile=gear_plan.offense_profile,
        tier_name=tlow,
        excluded_notables=excluded_notables,
        stat_axis=gear_plan.stat_axis,
        has_brutality=has_brutality,
    )
    new_items = []
    for it in gear_plan.items:
        if it.get("slot") == "Amulet":
            new_items.append({"slot": "Amulet", "raw": _replace_amulet_anoint_in_raw(str(it.get("raw", "")), new_anoint)})
        else:
            new_items.append(dict(it))
    return GearPlan(
        items=new_items,
        estimated_divines=gear_plan.estimated_divines,
        weapon_type=gear_plan.weapon_type,
        defense_profile=gear_plan.defense_profile,
        offense_profile=gear_plan.offense_profile,
        equipped_uniques=list(gear_plan.equipped_uniques),
        jewel_raw=gear_plan.jewel_raw,
        unique_jewel_raw=gear_plan.unique_jewel_raw,
        anoint_notable=new_anoint,
        character_runes=dict(gear_plan.character_runes),
        empty_offhand=gear_plan.empty_offhand,
        jewel_pool=list(gear_plan.jewel_pool),
        giants_blood_shield=gear_plan.giants_blood_shield,
        dual_wield=gear_plan.dual_wield,
        stat_axis=gear_plan.stat_axis,
        skill_minion_id=gear_plan.skill_minion_id,
    )


def _clamp_int(val: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(val))))


_JEWEL_ROMANS = ("I", "II", "III", "IV", "V", "VI")


def synthesize_rare_jewel(
    main_gem: GemInfo,
    defense_profile: str,
    tier_name: str,
    offense_profile: str = "hit_crit",
    variant_index: int = 0,
    stat_axis: str = "",
) -> str:
    """Create a strictly legal 2P+2S PoE2 Rare Jewel (Ruby/Emerald/Sapphire) validated against ModJewel.lua.

    `variant_index` generates distinct per-socket jewel names and legal roll/mod variations so multi-socket
    builds never rely on cloned identical jewels.
    """
    t = TIER_MODS.get(tier_name, TIER_MODS["starter"])
    if not t.get("use_jewels"):
        return ""
    sa = _normalize_stat_axis(stat_axis)
    tags = set(main_gem.tags)
    is_spell = "spell" in tags and "attack" not in tags
    is_minion = "minion" in tags or offense_profile == "minion_spirit"
    is_melee = "melee" in tags
    v_idx = max(0, int(variant_index))
    base_scale = 1.0 if tier_name == "endgame" else (0.85 if tier_name == "mid" else 0.70)
    # Subtle deterministic roll variation across distinct jewel sockets (never exceeds T1 ceiling)
    scale = max(0.55, base_scale - 0.04 * (v_idx % 4))
    is_1_0_j = str(load_game_constants().get("treeVersion", "0_5")) != "0_5"

    # Select jewel base whose ModJewel.lua tag pool (strjewel / dexjewel / intjewel) legally supports the archetype.
    # Offense-specific ailment/minion pools take priority before generic defense_profile fallbacks!
    if sa == "mana_stack" or (sa == "int_stack" and offense_profile not in ("bleed", "poison")):
        base = "Sapphire"
    elif sa == "str_stack" and not is_spell and not is_minion and offense_profile != "poison":
        base = "Ruby"
    elif sa == "dex_stack" and not is_spell and not is_minion and offense_profile != "bleed":
        base = "Emerald"
    elif offense_profile == "bleed":
        base = "Ruby"
    elif offense_profile == "poison":
        base = "Emerald"
    elif offense_profile == "ignite":
        base = "Ruby" if defense_profile == "life_armour" else "Sapphire"
    elif is_minion or offense_profile == "chaos_dot":
        base = "Sapphire"
    elif is_spell or defense_profile in ("es_hybrid", "ci_es"):
        base = "Sapphire"
    elif defense_profile in ("evasion_es", "ci_evasion_es"):
        base = "Emerald" if (v_idx % 2 == 0) else "Sapphire"
    elif defense_profile == "life_evasion":
        base = "Emerald"
    elif defense_profile == "life_armour":
        base = "Ruby"
    else:
        base = "Emerald"

    prefixes: list[str] = []
    suffixes: list[str] = []

    if base == "Sapphire":
        # intjewel-legal 2P + 2S
        if is_minion:
            prefixes = [
                f"{_clamp_int(18 * scale, 12, 18) if is_1_0_j else _clamp_int(18 * scale, 10, 20)}% increased maximum Energy Shield",
                f"Minions deal {_clamp_int(15 * scale, 5, 15)}% increased Damage",
            ]
            if _is_crit_caster_minion(main_gem):
                if is_1_0_j:
                    suffixes = [
                        f"Minions have {_clamp_int(24 * scale, 16, 24)}% increased Critical Damage Bonus",
                        f"Minions have {_clamp_int(4 * scale, 2, 4)}% increased Attack and Cast Speed",
                    ]
                elif v_idx % 3 == 2:
                    suffixes = [
                        f"Minions have {_clamp_int(25 * scale, 15, 25)}% increased Critical Damage Bonus",
                        f"Minions have {_clamp_int(4 * scale, 2, 4)}% increased Attack and Cast Speed",
                    ]
                else:
                    suffixes = [
                        f"Minions have {_clamp_int(20 * scale, 10, 20)}% increased Critical Hit Chance",
                        f"Minions have {_clamp_int(25 * scale, 15, 25)}% increased Critical Damage Bonus",
                    ]
            else:
                suffixes = [
                    f"Minions have {_clamp_int(4 * scale, 2, 4)}% increased Attack and Cast Speed",
                    f"Minions have +{_clamp_int(10 * scale, 5, 10)}% to all Elemental Resistances",
                ]
        elif offense_profile == "chaos_dot":
            prefixes = [
                f"{_clamp_int(12 * scale, 7, 12) if is_1_0_j else _clamp_int(13 * scale, 7, 13)}% increased Chaos Damage",
                f"{_clamp_int(12 * scale, 5, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Spell Damage",
            ]
            suffixes = [
                f"{_clamp_int(4 * scale, 2, 4)}% increased Cast Speed",
                f"{_clamp_int(12 * scale, 8, 12)}% increased Mana Regeneration Rate" if is_1_0_j else f"Damaging Ailments deal damage {_clamp_int(7 * scale, 3, 7)}% faster",
            ]
        elif offense_profile == "ignite":
            prefixes = [
                f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Ignite Magnitude",
                f"{_clamp_int(18 * scale, 12, 18) if is_1_0_j else _clamp_int(18 * scale, 10, 20)}% increased maximum Energy Shield",
            ]
            suffixes = [
                f"{_clamp_int(18 * scale, 12, 18) if is_1_0_j else _clamp_int(19 * scale, 10, 20)}% increased Flammability Magnitude",
                f"Damaging Ailments deal damage {_clamp_int(6 * scale, 4, 6) if is_1_0_j else _clamp_int(7 * scale, 3, 7)}% faster",
            ]
        elif offense_profile == "elemental_hit":
            prefixes = [
                f"{_clamp_int(18 * scale, 12, 18) if is_1_0_j else _clamp_int(18 * scale, 10, 20)}% increased maximum Energy Shield",
                f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Elemental Damage",
            ]
            suffixes = (
                [
                    f"{_clamp_int(18 * scale, 12, 18)}% increased Critical Damage Bonus",
                    f"{_clamp_int(4 * scale, 2, 4)}% increased Attack Speed",
                ]
                if is_1_0_j
                else [
                    f"{_clamp_int(19 * scale, 10, 20)}% increased Critical Damage Bonus",
                    f"{_clamp_int(14 * scale, 5, 15)}% increased Critical Hit Chance",
                ]
            )
        elif sa == "mana_stack":
            # ModJewel.lua intjewel-legal Mana Regeneration Rate + Spell/ES scaling
            prefixes = [
                f"{_clamp_int(18 * scale, 12, 18) if is_1_0_j else _clamp_int(18 * scale, 10, 20)}% increased maximum Energy Shield",
                (f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Spell Damage" if is_spell else f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Elemental Damage"),
            ]
            suffixes = [
                f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Mana Regeneration Rate",
                (
                    f"{_clamp_int(18 * scale, 12, 18)}% increased Critical Damage Bonus"
                    if is_1_0_j
                    else (f"{_clamp_int(19 * scale, 10, 20)}% increased Critical Spell Damage Bonus" if is_spell else f"{_clamp_int(19 * scale, 10, 20)}% increased Critical Damage Bonus")
                ),
            ]
        elif is_spell:
            if defense_profile == "es_hybrid" and v_idx % 2 == 1:
                prefixes = [
                    f"{_clamp_int(18 * scale, 12, 18) if is_1_0_j else _clamp_int(18 * scale, 10, 20)}% increased maximum Energy Shield",
                    f"{_clamp_int(14 * scale, 10, 15)}% faster start of Energy Shield Recharge",
                ]
            else:
                prefixes = [
                    f"{_clamp_int(18 * scale, 12, 18) if is_1_0_j else _clamp_int(18 * scale, 10, 20)}% increased maximum Energy Shield",
                    f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Spell Damage",
                ]
            suffixes = (
                [
                    f"{_clamp_int(18 * scale, 12, 18)}% increased Critical Damage Bonus",
                    f"{_clamp_int(4 * scale, 2, 4)}% increased Cast Speed",
                ]
                if is_1_0_j
                else [
                    f"{_clamp_int(19 * scale, 10, 20)}% increased Critical Spell Damage Bonus",
                    f"{_clamp_int(14 * scale, 5, 15)}% increased Critical Hit Chance for Spells",
                ]
            )
        else:
            # es_hybrid attack (e.g. Hollow Palm / Invoker)
            prefixes = [
                f"{_clamp_int(18 * scale, 10, 20)}% increased maximum Energy Shield",
                f"{_clamp_int(14 * scale, 10, 15)}% faster start of Energy Shield Recharge",
            ]
            suffixes = (
                [
                    f"{_clamp_int(18 * scale, 12, 18)}% increased Critical Damage Bonus",
                    f"{_clamp_int(4 * scale, 2, 4)}% increased Attack Speed",
                ]
                if is_1_0_j
                else [
                    f"{_clamp_int(19 * scale, 10, 20)}% increased Critical Damage Bonus",
                    f"{_clamp_int(14 * scale, 5, 15)}% increased Critical Hit Chance",
                ]
            )
    elif base == "Emerald":
        # dexjewel-legal 2P + 2S
        if offense_profile == "poison":
            prefixes = [
                f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Magnitude of Poison you inflict",
                f"{_clamp_int(18 * scale, 10, 20)}% increased Evasion Rating",
            ]
            suffixes = (
                [
                    f"{_clamp_int(9 * scale, 6, 9)}% increased Poison Duration",
                    f"Damaging Ailments deal damage {_clamp_int(6 * scale, 3, 6)}% faster",
                ]
                if is_1_0_j
                else [
                    f"{_clamp_int(10 * scale, 5, 10)}% chance to Poison on Hit",
                    f"Damaging Ailments deal damage {_clamp_int(7 * scale, 3, 7)}% faster",
                ]
            )
        elif offense_profile == "elemental_hit" and v_idx % 2 == 1:
            prefixes = [
                f"{_clamp_int(18 * scale, 10, 20)}% increased Evasion Rating",
                f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Attack Damage",
            ]
            suffixes = [
                f"{_clamp_int(18 * scale, 12, 18)}% increased Critical Damage Bonus" if is_1_0_j else f"{_clamp_int(19 * scale, 10, 20)}% increased Critical Damage Bonus for Attack Damage",
                f"{_clamp_int(4 * scale, 2, 4)}% increased Attack Speed",
            ]
        else:
            prefixes = [
                f"{_clamp_int(18 * scale, 10, 20)}% increased Evasion Rating",
                f"{_clamp_int(12 * scale, 8, 12) if is_1_0_j else _clamp_int(15 * scale, 5, 15)}% increased Attack Damage",
            ]
            suffixes = (
                [
                    f"{_clamp_int(18 * scale, 12, 18)}% increased Critical Damage Bonus",
                    f"{_clamp_int(4 * scale, 2, 4)}% increased Attack Speed",
                ]
                if is_1_0_j
                else [
                    f"{_clamp_int(19 * scale, 10, 20)}% increased Critical Damage Bonus for Attack Damage",
                    f"{_clamp_int(15 * scale, 6, 16)}% increased Critical Hit Chance for Attacks",
                ]
            )
    else:
        # Ruby (strjewel-legal 2P + 2S)
        if offense_profile == "bleed":
            prefixes = (
                [
                    f"{_clamp_int(12 * scale, 8, 12)}% increased Magnitude of Bleeding you inflict",
                    f"{_clamp_int(18 * scale, 10, 20)}% increased Armour",
                ]
                if is_1_0_j
                else [
                    f"{_clamp_int(15 * scale, 5, 15)}% increased Magnitude of Bleeding you inflict",
                    f"{_clamp_int(7 * scale, 3, 7)}% chance to inflict Bleeding on Hit",
                ]
            )
            suffixes = [
                f"{_clamp_int(9 * scale, 6, 9) if is_1_0_j else _clamp_int(10 * scale, 5, 10)}% increased Bleeding Duration",
                f"{_clamp_int(10 * scale, 5, 10)}% increased Life Regeneration rate",
            ]
        elif offense_profile == "ignite":
            prefixes = [
                f"{_clamp_int(15 * scale, 5, 15)}% increased Ignite Magnitude",
                f"{_clamp_int(15 * scale, 5, 15)}% increased Fire Damage",
            ]
            suffixes = [
                f"{_clamp_int(19 * scale, 10, 20)}% increased Flammability Magnitude",
                f"{_clamp_int(10 * scale, 5, 10)}% increased Life Regeneration rate",
            ]
        elif offense_profile == "elemental_hit":
            prefixes = [
                f"{_clamp_int(15 * scale, 5, 15)}% increased Elemental Damage",
                f"{_clamp_int(15 * scale, 5, 15)}% increased Attack Damage",
            ]
            suffixes = [
                "+1% to Maximum Fire Resistance",
                f"{_clamp_int(10 * scale, 5, 10)}% increased Life Regeneration rate",
            ]
        else:
            prefixes = [
                f"{_clamp_int(18 * scale, 10, 20)}% increased Armour",
                f"{_clamp_int(15 * scale, 5, 15)}% increased Attack Damage",
            ]
            suffixes = [
                "Gain 1 Rage on Melee Hit" if is_melee else "+1% to Maximum Fire Resistance",
                f"{_clamp_int(10 * scale, 5, 10)}% increased Life Regeneration rate",
            ]

    title = "Engine Jewel" if v_idx == 0 else f"Engine Jewel {_JEWEL_ROMANS[v_idx] if v_idx < len(_JEWEL_ROMANS) else v_idx + 1}"
    lines = prefixes[:2] + suffixes[:2]
    if is_1_0_j:
        from .rare_legality import fitted_jewel

        if base == "Sapphire":  # no attack speed on this base
            lines = [re.sub(r"^\d+% increased Attack Speed$", "12% increased Mana Regeneration Rate", x) for x in lines]
        lines = fitted_jewel(base, lines)
    return _make_raw_item(title, base, lines, quality=0)


def synthesize_rare_jewel_pool(
    main_gem: GemInfo,
    defense_profile: str,
    tier_name: str,
    offense_profile: str = "hit_crit",
    count: int = 4,
    stat_axis: str = "",
) -> list[str]:
    """Create `count` distinct legal 2P+2S PoE2 Rare Jewels so every socket receives its own distinct item."""
    t = TIER_MODS.get(tier_name, TIER_MODS["starter"])
    if not t.get("use_jewels"):
        return []
    return [
        synthesize_rare_jewel(main_gem, defense_profile, tier_name, offense_profile, variant_index=i, stat_axis=stat_axis)
        for i in range(max(1, int(count)))
    ]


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
    if def_profile == "ci_es":
        mult += 0.12  # Triple-ES pure CI bases
    elif def_profile == "ci_evasion_es":
        mult += 0.10  # Triple EV/ES + pure-ES Subterfuge Mask CI bases
    elif def_profile == "es_hybrid":
        mult += 0.10  # Triple-ES + Spirit + Recharge bases are structurally priciest
    elif def_profile == "evasion_es":
        mult += 0.08  # EV/ES + Deflection + pure-ES Subterfuge Mask helm
    elif def_profile == "life_evasion":
        mult += 0.04  # Evasion + Deflection
    else:
        mult -= 0.05  # Armour + Life bases are easiest to roll

    # 4. Extra ascendancy gear / rune slots
    if "Ring 3" in by_slot:
        mult += 0.10  # Ritualist extra catalyzed ring slot
    if character_runes:
        mult += 0.06  # Martial Artist 5/5 Chakra runes

    # 5. Soul Core & Endgame Pinnacle Beast Rune premium
    soul_cores = sum(it["raw"].count("Soul Core") for it in items) + sum(
        1 for v in character_runes.values() if "Soul Core" in v
    )
    if soul_cores > 4:
        mult += min(0.08, (soul_cores - 4) * 0.015)

    mult = max(0.62, min(1.45, mult))
    est = base_cost * mult
    if tier_name == "endgame":
        # Price Endgame Pinnacle Beast weapon/chakra runes transparently from economy.py floors
        seen_beast_runes: set[str] = set()
        for it in items:
            if "Swap" in str(it.get("slot", "")):
                continue
            for ln in str(it.get("raw", "")).splitlines():
                if ln.startswith("Rune: "):
                    rlow = ln[6:].strip().lower()
                    if rlow in ENDGAME_RUNE_FLOOR_DIVINES and "soul core" not in rlow and rlow not in seen_beast_runes:
                        est += ENDGAME_RUNE_FLOOR_DIVINES[rlow]
                        seen_beast_runes.add(rlow)
    return round(est, 1) if est >= 10.0 else round(est, 2)


def _flatten_affixes(
    prefixes: list[str | tuple[str, ...]],
    suffixes: list[str | tuple[str, ...]],
) -> list[str]:
    """Flatten strictly <=3 Prefixes and <=3 Suffixes (supporting 2-line hybrid affixes) into PoB2 mod lines."""
    if len(prefixes) > 3 or len(suffixes) > 3:
        raise ValueError(f"Rare item affix cap exceeded: {len(prefixes)}P/{len(suffixes)}S (max 3P/3S)")
    out: list[str] = []
    for entry in (*prefixes, *suffixes):
        if isinstance(entry, tuple):
            out.extend(m for m in entry if m)
        elif entry:
            out.append(entry)
    return out


_LARGE_WEAPONS = {"Two Hand Mace", "Two Hand Sword", "Two Hand Axe", "Quarterstaff", "Talisman",
                  "Crossbow", "TrapTool", "Trap"}


@lru_cache(maxsize=1)
def _local_damage_tiers():
    """Read paired local rolls from this installation. Keep fixed endpoints such as 1 lightning."""
    path = POB_SRC / "Data" / "ModItem.lua"
    if not path.is_file():
        return {}
    pattern = re.compile(
        r'\["LocalAdded(Physical|Cold|Fire|Lightning)Damage(TwoHand)?\d+_*"\].*?'
        r'"Adds (\d+|\(\d+-\d+\)) to (\d+|\(\d+-\d+\)) \1 Damage"'
    )
    tiers = {}
    for element, size, low, high in pattern.findall(path.read_text(encoding="utf8")):
        bounds = []
        for value in (low, high):
            ends = value.strip("()").split("-")
            bounds.extend((int(ends[0]), int(ends[-1])))
        tiers.setdefault((element, bool(size)), []).append(tuple(bounds))
    return tiers


def _legal_range(element, large, target):
    """Project both endpoints onto one attainable affix, never two different tiers."""
    lo, hi = target
    choices = [(max(a, min(b, lo)), max(c, min(d, hi)))
               for a, b, c, d in _local_damage_tiers().get((element, large), ())]
    return min(choices, key=lambda pair: ((pair[0]-lo)**2 + (pair[1]-hi)**2, pair), default=target)


def _weapon_flat_phys_range(weapon_type: str, t: dict[str, Any]) -> tuple[int, int]:
    large = weapon_type in _LARGE_WEAPONS
    if large:
        sc = float(t.get("scale", 0.78))
        target = (_clamp_int(48 * sc, 5, 51), _clamp_int(84 * sc, 9, 86))
    else:
        lo, hi = t["flat_phys"]
        target = (_clamp_int(lo, 4, 39), _clamp_int(hi, 8, 66))
    return _legal_range("Physical", large, target)


# Targets are also used for installations without ModItem.lua. Each pair is
# attainable within a single tier in the 1.0 tables.
_LOCAL_TARGETS = {
    ("Lightning", False): [(1, 25), (2, 46), (4, 82), (6, 125), (7, 158), (9, 210)],
    ("Lightning", True): [(2, 38), (3, 70), (6, 128), (9, 192), (11, 245), (15, 325)],
    ("Cold", False): [(7, 13), (20, 32), (38, 58), (50, 76), (62, 95), (76, 116)],
    ("Cold", True): [(11, 19), (32, 49), (53, 81), (74, 111), (96, 146), (108, 165)],
    ("Fire", False): [(9, 15), (25, 39), (44, 71), (59, 96), (78, 118), (94, 144)],
    ("Fire", True): [(14, 22), (38, 60), (72, 110), (96, 148), (118, 182), (134, 206)],
}


def _weapon_flat_ele_range(element: str, weapon_type: str, t: dict[str, Any]) -> tuple[int, int]:
    sc = float(t.get("scale", 0.78))
    large = weapon_type in _LARGE_WEAPONS
    key = element if element in ("Cold", "Lightning") else "Fire"
    idx = sum(sc > threshold for threshold in (.40, .56, .70, .82, .92))
    return _legal_range(key, large, _LOCAL_TARGETS[key, large][idx])


def _one_tier(low: int, high: int, damage: str) -> tuple[int, int]:
    """Move a target like 20 to 32 onto the nearest pair that a single tier holds. Between two tiers there is none."""
    if not (POB_SRC / "Data" / "ModItem.lua").exists():
        return low, high
    from .rare_legality import closest

    found = re.findall(r"\d+", closest(f"Adds {low} to {high} {damage} Damage to Attacks", "ring", "Ring"))
    return int(found[0]), int(found[1])


def _attack_flat_ele_range(element: str, t: dict[str, Any]) -> tuple[int, int]:
    """Legal ModItem.lua flat Elemental Damage to Attacks roll on Quiver / Gloves / Rings."""
    return _one_tier(*_flat_ele_target(element, t), element if element in ("Lightning", "Cold") else "Fire")


def _flat_ele_target(element: str, t: dict[str, Any]) -> tuple[int, int]:
    sc = float(t.get("scale", 0.78))
    if element == "Lightning":
        return (_clamp_int(3 * sc, 1, 4), _clamp_int(64 * sc, 8, 71))
    if element == "Cold":
        return (_clamp_int(22 * sc, 3, 24), _clamp_int(34 * sc, 6, 37))
    # Fire
    return (_clamp_int(26 * sc, 4, 29), _clamp_int(41 * sc, 7, 45))


def _attack_flat_phys_range(t: dict[str, Any]) -> tuple[int, int]:
    """Legal ModItem.lua flat Physical Damage to Attacks roll on Quiver / Gloves / Rings (<= 19-32)."""
    sc = float(t.get("scale", 0.78))
    return _one_tier(_clamp_int(17 * sc, 2, 19), _clamp_int(29 * sc, 4, 32), "Physical")


def _base_defense_kind(game_data: GameData, base_name: str, base_type: str) -> str:
    """Inspect real PoE2 base armour fields -> 'str', 'dex', 'int', 'str_int', 'dex_int', or 'str_dex'."""
    rec = _find_base_record(game_data, base_name, base_type=base_type)
    arm = (rec or {}).get("armour") or {}
    ar = int(arm.get("Armour") or arm.get("ArmourBaseMin") or 0)
    ev = int(arm.get("Evasion") or arm.get("EvasionBaseMin") or 0)
    es = int(arm.get("EnergyShield") or arm.get("EnergyShieldBaseMin") or 0)
    if ev > 0 and es > 0:
        return "dex_int"
    if ar > 0 and es > 0:
        return "str_int"
    if ar > 0 and ev > 0:
        return "str_dex"
    if es > 0:
        return "int"
    if ev > 0:
        return "dex"
    if ar > 0:
        return "str"
    sub = str((rec or {}).get("subType") or "").lower()
    if "evasion" in sub and "energy" in sub:
        return "dex_int"
    if "armour" in sub and "energy" in sub:
        return "str_int"
    if "armour" in sub and "evasion" in sub:
        return "str_dex"
    if "energy" in sub:
        return "int"
    if "evasion" in sub or "buckler" in base_name.lower():
        return "dex"
    return "str"


def _resolve_mod_caps(game_data: GameData) -> dict[str, float]:
    """Read live PoB2 `ModItem.lua` T1 ceilings from `game_data.constants['modItemCaps']` with safe defaults."""
    base_caps = dict(DEFAULT_GAME_CONSTANTS.get("modItemCaps") or {})
    live_caps = (getattr(game_data, "constants", None) or {}).get("modItemCaps")
    if isinstance(live_caps, dict):
        for k, v in live_caps.items():
            if isinstance(v, (int, float)) and v > 0:
                base_caps[str(k)] = float(v)
    return base_caps


def _armour_defence_prefixes(
    slot_key: str,
    def_kind: str,
    sc: float,
    def_pct: int,
    include_flat: bool = True,
    mod_caps: dict[str, float] | None = None,
) -> list[str | tuple[str, ...]]:
    """Return legal local defence Prefix mod(s) matching live ModItem.lua slot & base-tag T1 ceilings."""
    mc = mod_caps or {}
    es_body_cap = int(mc.get("flat_es_body", 96))
    es_focus_cap = int(mc.get("flat_es_focus", 90))
    es_helm_cap = int(mc.get("flat_es_helm", 73))
    es_small_cap = max(20, int(round(es_helm_cap * (60.0 / 73.0))))
    # Exact PoE2 ModItem.lua flat defence T1 caps per slot & base kind (ES ceilings live-driven from modItemCaps)
    flat_caps: dict[str, dict[str, tuple[int, ...]]] = {
        "body": {
            "str": (310,),
            "dex": (300,),
            "int": (es_body_cap,),
            "dex_int": (161, 48),
            "str_int": (170, 48),
            "str_dex": (170, 161),
        },
        "shield": {
            "str": (277,),
            "dex": (261,),
            "int": (es_focus_cap,),
            "dex_int": (141, 42),
            "str_int": (149, 42),
            "str_dex": (149, 141),
        },
        "helmet": {
            "str": (221,),
            "dex": (207,),
            "int": (es_helm_cap,),
            "dex_int": (94, 29),
            "str_int": (102, 29),
            "str_dex": (102, 94),
        },
        "gloves": {
            "str": (190,),
            "dex": (176,),
            "int": (es_small_cap,),
            "dex_int": (78, 25),
            "str_int": (85, 25),
            "str_dex": (85, 78),
        },
        "boots": {
            "str": (190,),
            "dex": (176,),
            "int": (es_small_cap,),
            "dex_int": (78, 25),
            "str_int": (85, 25),
            "str_dex": (85, 78),
        },
    }
    pct_cap = int(mc.get("armour_def_pct_body", 110)) if slot_key in ("body", "shield") else int(mc.get("armour_def_pct_slot", 100))
    pct_val = _clamp_int(def_pct, 15, pct_cap)
    out: list[str | tuple[str, ...]] = []
    caps = flat_caps[slot_key].get(def_kind, flat_caps[slot_key]["str"])

    if def_kind == "dex_int":
        if include_flat:
            # Exact ModItem.lua LocalBaseEvasionRatingAndEnergyShield tiers (paired so both values match the same tier!)
            max_t = 7 if slot_key == "body" else (6 if slot_key == "shield" else (4 if slot_key == "helmet" else 3))
            dex_int_tiers = [(8, 6), (28, 12), (54, 18), (72, 23), (86, 27), (108, 33), (132, 40), (154, 46)]
            t_idx = min(max_t, _clamp_int(max_t * sc, 0, max_t))
            ev_v, es_v = dex_int_tiers[t_idx]
            out.append((f"+{ev_v} to Evasion Rating", f"+{es_v} to maximum Energy Shield"))
        out.append(f"{pct_val}% increased Evasion and Energy Shield")
    elif def_kind == "str_int":
        if include_flat:
            max_t = 7 if slot_key == "body" else (6 if slot_key == "shield" else (4 if slot_key == "helmet" else 3))
            str_int_tiers = [(12, 6), (32, 12), (58, 18), (78, 23), (94, 27), (116, 33), (140, 40), (162, 46)]
            t_idx = min(max_t, _clamp_int(max_t * sc, 0, max_t))
            ar_v, es_v = str_int_tiers[t_idx]
            out.append((f"+{ar_v} to Armour", f"+{es_v} to maximum Energy Shield"))
        out.append(f"{pct_val}% increased Armour and Energy Shield")
    elif def_kind == "str_dex":
        if include_flat:
            max_t = 7 if slot_key == "body" else (6 if slot_key == "shield" else (4 if slot_key == "helmet" else 3))
            str_dex_tiers = [(12, 8), (32, 28), (58, 54), (78, 72), (94, 86), (116, 108), (140, 132), (162, 154)]
            t_idx = min(max_t, _clamp_int(max_t * sc, 0, max_t))
            ar_v, ev_v = str_dex_tiers[t_idx]
            out.append((f"+{ar_v} to Armour", f"+{ev_v} to Evasion Rating"))
        out.append(f"{pct_val}% increased Armour and Evasion")
    elif def_kind == "int":
        if include_flat:
            es_v = _clamp_int(caps[0] * 0.94 * sc, 8, caps[0])
            out.append(f"+{es_v} to maximum Energy Shield")
        out.append(f"{pct_val}% increased Energy Shield")
    elif def_kind == "dex":
        if include_flat:
            ev_v = _clamp_int(caps[0] * 0.94 * sc, 15, caps[0])
            out.append(f"+{ev_v} to Evasion Rating")
        out.append(f"{pct_val}% increased Evasion Rating")
    else:
        if include_flat:
            ar_v = _clamp_int(caps[0] * 0.94 * sc, 15, caps[0])
            out.append(f"+{ar_v} to Armour")
        out.append(f"{pct_val}% increased Armour")
    return out


def _weapon_ele_dmg_pct(weapon_type: str, t: dict[str, Any]) -> int:
    """Legal ModItem.lua `increased Elemental Damage with Attacks` Prefix roll (1H/Bow <=100%, 2H non-Bow <=139%)."""
    sc = float(t.get("scale", 0.78))
    is_2h_non_bow = weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe", "Quarterstaff", "Talisman", "Crossbow", "TrapTool", "Trap")
    if is_2h_non_bow:
        return _clamp_int(134 * sc, 34, 139)
    return _clamp_int(96 * sc, 19, 100)


_CAMPAIGN_RES_RE = re.compile(r"^\+(\d+)% to (Fire|Cold|Lightning) Resistance$")
_CAMPAIGN_CHAOS_RES_RE = re.compile(r"^\+(\d+)% to Chaos Resistance$")
_CAMPAIGN_LIFE_RE = re.compile(r"^\+(\d+) to maximum Life$")
_CAMPAIGN_ES_RE = re.compile(r"^\+(\d+) to maximum Energy Shield$")
_CAMPAIGN_FLAT_DEF_RE = re.compile(r"^\+(\d+) to (Armour|Evasion Rating)$")
_CAMPAIGN_PCT_DEF_RE = re.compile(r"^(\d+)% increased (Armour|Evasion Rating|Energy Shield|Armour and Evasion|Armour and Energy Shield|Evasion and Energy Shield)$")
_CAMPAIGN_LIFE_REGEN_RE = re.compile(r"^([\d.]+) Life Regeneration per second$")
_CAMPAIGN_MS_RE = re.compile(r"^(\d+)% increased Movement Speed$")
_CAMPAIGN_PHYS_PCT_RE = re.compile(r"^(\d+)% increased Physical Damage$")
_CAMPAIGN_ACC_RE = re.compile(r"^\+(\d+) to Accuracy Rating$")
_CAMPAIGN_FLAT_PHYS_RE = re.compile(r"^Adds (\d+) to (\d+) Physical Damage$")
_CAMPAIGN_FLAT_PHYS_ATK_RE = re.compile(r"^Adds (\d+) to (\d+) Physical Damage to Attacks$")
_CAMPAIGN_PLUS_LVL_RE = re.compile(r"^\+(\d+) to Level of all (Melee|Projectile|Spell|Minion) Skills$")
_CAMPAIGN_ARM_ELE_RE = re.compile(r"^\+(\d+)% of Armour also applies to Elemental Damage$")
_CAMPAIGN_MANA_REGEN_RE = re.compile(r"^(\d+)% increased Mana Regeneration Rate$")
_CAMPAIGN_FLASK_CHG_RE = re.compile(r"^(\d+)% increased Flask Charges gained$")
_CAMPAIGN_STUN_RE = re.compile(r"^\+(\d+) to Stun Threshold$")
_CAMPAIGN_ATTR_RE = re.compile(r"^\+(\d+) to (Strength|Dexterity|Intelligence)$")
_CAMPAIGN_ALL_ATTR_RE = re.compile(r"^\+(\d+) to all Attributes$")


def _sanitize_campaign_rare_items(
    items: list[dict[str, Any]],
    char_level: int,
    weapon_type: str = "",
) -> list[dict[str, Any]]:
    """Clamp campaign rare explicit affixes to ModItem.lua-legal ilvl caps and realistic mod counts.

    Pure-Python with zero filesystem dependency so it runs identically in native Python and Pyodide WASM.
    """
    lvl = max(1, int(char_level))
    if lvl > 55:
        return items
    is_act1 = lvl <= 18
    is_act2 = 19 <= lvl <= 35
    if not (is_act1 or is_act2):
        return items

    max_mods = 4 if is_act1 else 5
    is_2h = weapon_type.startswith("Two Hand") or weapon_type in ("Bow", "Crossbow", "Staff")

    out: list[dict[str, Any]] = []
    for it in items:
        raw = str(it.get("raw", "") or "")
        if not raw or "Rarity: RARE" not in raw:
            out.append(it)
            continue
        lines = raw.splitlines()
        imp_idx = next((i for i, ln in enumerate(lines) if ln.startswith("Implicits:")), None)
        if imp_idx is None:
            out.append(it)
            continue
        try:
            imp_cnt = int(lines[imp_idx].split(":", 1)[1].strip())
        except (ValueError, IndexError):
            out.append(it)
            continue
        start = imp_idx + 1 + imp_cnt
        header = lines[:start]
        slot = str(it.get("slot", "") or "")
        is_amulet = slot == "Amulet"
        is_ring = slot.startswith("Ring")
        is_jewellery = is_amulet or is_ring or slot == "Belt"
        is_weapon = slot.startswith("Weapon") and "Shield" not in raw and "Focus" not in raw and "Quiver" not in raw

        cleaned: list[str] = []
        for raw_ln in lines[start:]:
            ln = raw_ln.strip()
            if not ln:
                continue
            # Drop +skill level rolls before ilvl 18 (not legal in ModItem.lua)
            if (m := _CAMPAIGN_PLUS_LVL_RE.match(ln)):
                v = int(m.group(1))
                if lvl < 18:
                    continue
                if is_act2 and m.group(2) == "Melee":
                    cap = 2 if (is_weapon and is_2h) else 1
                    v = min(v, cap)
                ln = f"+{v} to Level of all {m.group(2)} Skills"
            elif (m := _CAMPAIGN_CHAOS_RES_RE.match(ln)):
                if lvl < 16:
                    continue
                cap = 11 if lvl <= 35 else 16
                ln = f"+{min(int(m.group(1)), cap)}% to Chaos Resistance"
            elif (m := _CAMPAIGN_RES_RE.match(ln)):
                cap = 15 if is_act1 else 20
                ln = f"+{min(int(m.group(1)), cap)}% to {m.group(2)} Resistance"
            elif (m := _CAMPAIGN_LIFE_RE.match(ln)):
                cap = 29 if is_act1 else 59
                ln = f"+{min(int(m.group(1)), cap)} to maximum Life"
            elif (m := _CAMPAIGN_ES_RE.match(ln)):
                cap = (20 if is_jewellery else 24) if is_act1 else (33 if is_jewellery else 45)
                ln = f"+{min(int(m.group(1)), cap)} to maximum Energy Shield"
            elif (m := _CAMPAIGN_FLAT_DEF_RE.match(ln)):
                if is_act1:
                    cap = 51 if is_jewellery else 56
                else:
                    cap = 98
                ln = f"+{min(int(m.group(1)), cap)} to {m.group(2)}"
            elif (m := _CAMPAIGN_PCT_DEF_RE.match(ln)):
                if is_jewellery:
                    cap = 14 if is_act1 else 20
                else:
                    cap = 26 if is_act1 else 42
                ln = f"{min(int(m.group(1)), cap)}% increased {m.group(2)}"
            elif (m := _CAMPAIGN_LIFE_REGEN_RE.match(ln)):
                cap = 4 if is_act1 else 9
                val = min(float(m.group(1)), float(cap))
                ln = f"{int(val) if val.is_integer() else val:g} Life Regeneration per second"
            elif (m := _CAMPAIGN_MS_RE.match(ln)):
                cap = 10 if is_act1 else 15
                ln = f"{min(int(m.group(1)), cap)}% increased Movement Speed"
            elif (m := _CAMPAIGN_PHYS_PCT_RE.match(ln)):
                cap = 64 if is_act1 else 84
                ln = f"{min(int(m.group(1)), cap)}% increased Physical Damage"
            elif (m := _CAMPAIGN_ACC_RE.match(ln)):
                cap = 60 if is_act1 else 100
                ln = f"+{min(int(m.group(1)), cap)} to Accuracy Rating"
            elif (m := _CAMPAIGN_FLAT_PHYS_RE.match(ln)):
                a, b = int(m.group(1)), int(m.group(2))
                if is_act1:
                    ca, cb = (5, 10) if is_2h else (3, 6)
                else:
                    ca, cb = (10, 18) if is_2h else (6, 12)
                if a > ca or b > cb:
                    ln = f"Adds {ca} to {cb} Physical Damage"
            elif (m := _CAMPAIGN_FLAT_PHYS_ATK_RE.match(ln)):
                a, b = int(m.group(1)), int(m.group(2))
                ca, cb = (3, 6) if is_act1 else (4, 8)
                if a > ca or b > cb:
                    ln = f"Adds {ca} to {cb} Physical Damage to Attacks"
            elif (m := _CAMPAIGN_ARM_ELE_RE.match(ln)):
                cap = 19 if is_act1 else 25
                ln = f"+{min(int(m.group(1)), cap)}% of Armour also applies to Elemental Damage"
            elif (m := _CAMPAIGN_MANA_REGEN_RE.match(ln)):
                cap = 19 if is_act1 else 39
                ln = f"{min(int(m.group(1)), cap)}% increased Mana Regeneration Rate"
            elif (m := _CAMPAIGN_FLASK_CHG_RE.match(ln)):
                cap = 10 if is_act1 else 16
                ln = f"{min(int(m.group(1)), cap)}% increased Flask Charges gained"
            elif (m := _CAMPAIGN_STUN_RE.match(ln)):
                cap = 49 if is_act1 else 80
                ln = f"+{min(int(m.group(1)), cap)} to Stun Threshold"
            elif (m := _CAMPAIGN_ATTR_RE.match(ln)):
                cap = 12 if is_act1 else 16
                ln = f"+{min(int(m.group(1)), cap)} to {m.group(2)}"
            elif (m := _CAMPAIGN_ALL_ATTR_RE.match(ln)):
                cap = 7 if is_act1 else 10
                ln = f"+{min(int(m.group(1)), cap)} to all Attributes"
            cleaned.append(ln)
            if len(cleaned) >= max_mods:
                break
        out.append(dict(it, raw="\n".join([*header, *cleaned])))
    return out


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
    force_hollow_palm: bool = False,
    excluded_notables: set[str] | None = None,
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    weapon_type_override: str | None = None,
    stat_axis: str = "",
    explore_offhand: str | None = None,
    base_trace: list | None = None,
    force_smith_masterwork: bool | None = None,
    allocated_nodes: list[int] | tuple[int, ...] | set[int] | None = None,
) -> GearPlan:
    """Create a realistic, level- and budget-appropriate PoE2 0.5 gear set (strict <=3P/3S, legal bases/implicits/runes)."""
    pick_base = partial(_pick_best_base, trace=base_trace)
    sa = _normalize_stat_axis(stat_axis)
    t = TIER_MODS.get(tier_name, TIER_MODS["starter"])
    sc = float(t.get("scale", 0.78))
    mc = _resolve_mod_caps(game_data)
    cap_chaos_res = int(mc.get("chaos_res", 27))
    cap_all_attr_amulet = int(mc.get("all_attr_amulet", 24))
    cap_all_attr_ring = int(mc.get("all_attr_ring", 13))
    cap_single_attr_high = int(mc.get("single_attr_high", 36))
    cap_single_attr_std = int(mc.get("single_attr_std", 33))
    cap_weapon_phys_pct = int(mc.get("weapon_phys_pct", 179))
    cap_ranged_spd = int(mc.get("ranged_attack_speed", 19))
    cap_sceptre_minion_lvl = int(mc.get("sceptre_minion_lvl", 4))
    cap_proj_bow_spear = int(mc.get("proj_lvl_bow_spear", 4))
    cap_proj_crossbow = int(mc.get("proj_lvl_crossbow", 5))
    cap_melee_1h = int(mc.get("melee_lvl_1h", 4))
    cap_melee_2h = int(mc.get("melee_lvl_2h", 5))
    cap_focus_spell_lvl = int(mc.get("focus_spell_lvl", 2))
    cap_amulet_skill_lvl = int(mc.get("amulet_skill_lvl", 3))
    cap_wand_spell_pct = int(mc.get("wand_spell_pct", 119))
    cap_wand_spell_crit = int(mc.get("wand_spell_crit", 73))
    cap_focus_spell_crit = int(mc.get("focus_spell_crit", 59))
    cap_sceptre_allies_dmg = int(mc.get("sceptre_allies_dmg", 119))
    cap_sceptre_allies_spd = int(mc.get("sceptre_allies_spd", 16))
    cap_sceptre_spirit_pct = int(mc.get("sceptre_spirit_pct", 65))
    cap_ring_life = int(mc.get("ring_life", 119))
    cap_armour_def_slot = int(mc.get("armour_def_pct_slot", 100))
    cap_flat_es_focus = int(mc.get("flat_es_focus", 90))
    cap_spirit_body = int(mc.get("spirit_body", 61))
    cap_spirit_amulet = int(mc.get("spirit_amulet", 50))
    cap_mana_regen = int(mc.get("mana_regen_pct", 69))
    cap_helmet_crit = int(mc.get("helmet_crit", 34))
    cap_ring_mana_leech = float(mc.get("ring_mana_leech", 6.9))

    max_lvl = min(char_level, int(t["max_req_level"]))
    is_1_0 = str(game_data.tree_version) != "0_5"
    asc_low = ascendancy_name.strip().lower()
    is_meta_trigger = main_gem.name.lower() in ("cast on critical", "cast on elemental ailment")
    is_manifest_weapon = main_gem.name.lower() == "manifest weapon"
    is_shield_skill = _is_shield_attack_skill(main_gem)
    is_grenade = ("grenade" in main_gem.name.lower()) or ("grenade" in set(main_gem.tags))
    is_hollow_palm = bool(force_hollow_palm) and not tier_name.startswith("campaign")
    base_weapon_type = "Unarmed" if is_hollow_palm else _weapon_type_for_skill(main_gem, game_data)
    element = _element_for_skill(main_gem)
    is_spell = is_meta_trigger or ("spell" in main_gem.tags and "attack" not in main_gem.tags)
    is_minion = "minion" in main_gem.tags and not is_manifest_weapon and "attack" not in main_gem.tags
    is_crit_minion = _is_crit_caster_minion(main_gem)
    is_command_minion = is_minion and (
        "command" in main_gem.tags
        or main_gem.name.lower().startswith(("kelari", "navira", "ruzhan"))
        or asc_low == "disciple of varashta"
    )
    is_smith_masterwork = (
        bool(force_smith_masterwork)
        if force_smith_masterwork is not None
        else (asc_low == "smith of kitava" and not tier_name.startswith("campaign"))
    )
    is_invoker_grace = asc_low == "invoker" and not tier_name.startswith("campaign")
    valid_profiles = DEFENSE_PROFILES
    if is_shield_skill:
        def_profile = "life_armour"
    elif is_hollow_palm:
        if defense_profile_override in ("ci_es", "ci_evasion_es"):
            def_profile = "ci_evasion_es"
        else:
            def_profile = "evasion_es"
    elif defense_profile_override in valid_profiles:
        def_profile = defense_profile_override
    else:
        def_profile = _defense_profile_for_gem(main_gem, ascendancy_name=ascendancy_name)
    # Mercenary Crossbow builds (Gemling / Tactician / Witchhunter) sit at bottom STR/DEX corner — never pure es_hybrid / ci_es!
    if (
        asc_low in ("gemling legionnaire", "tactician", "witchhunter")
        and base_weapon_type == "Crossbow"
        and def_profile in ("es_hybrid", "ci_es")
    ):
        def_profile = "ci_evasion_es" if (def_profile == "ci_es" and asc_low != "witchhunter") else "life_evasion"
    weapon_type = base_weapon_type
    if weapon_type_override and not is_hollow_palm:
        weapon_type = weapon_type_override
    elif is_shield_skill and giants_blood_shield and not is_hollow_palm:
        # Giant's Blood on Shield Wall / Fortifying Cry pairs a +5/+6 Melee / Extra-Phys 2H Mace with our 1,700+ Armour Tower Shield!
        weapon_type = "Two Hand Mace"
    elif is_spell and not is_minion and not is_meta_trigger and weapon_type == "Wand" and _prefers_two_hand_spell_staff(main_gem, def_profile):
        # Pure high-level-scaling spells (Flameblast, Frostbolt, Bone Cage) gain 2.0x-2.3x DPS from a +7/+8 Two-Handed Spell Staff!
        weapon_type = "Staff"
    is_unarmed_weapon = is_hollow_palm or weapon_type == "Unarmed"
    is_bear_armour = (def_profile == "life_armour") and ("bear" in set(main_gem.tags) or main_gem.name.lower() == "rampage")
    is_ci_profile = def_profile in ("ci_es", "ci_evasion_es")
    elig_off = eligible_offense_profiles(main_gem, ascendancy_name)
    if is_minion:
        off_profile = "minion_spirit"
    elif offense_profile_override in elig_off:
        off_profile = offense_profile_override
    elif elig_off and elig_off[0] in ("chaos_dot", "poison", "bleed"):
        off_profile = elig_off[0]
    else:
        off_profile = "hit_crit"
    is_ele_spell = is_spell and (element in ("Lightning", "Cold", "Fire")) and off_profile != "chaos_dot"
    allow_crit_mods = (not is_shield_skill) and (off_profile in ("hit_crit", "elemental_hit"))
    arm_pref = (
        "ev_es" if (is_hollow_palm or (is_invoker_grace and def_profile != "ci_es") or def_profile in ("evasion_es", "ci_evasion_es"))
        else ("es" if def_profile in ("es_hybrid", "ci_es") else ("armour" if def_profile == "life_armour" else "evasion"))
    )
    if sa == "str_stack" and not is_ci_profile:
        if def_profile == "life_evasion":
            arm_pref = "ar_ev"
        elif def_profile in ("es_hybrid", "evasion_es"):
            arm_pref = "ar_es"
        else:
            arm_pref = "armour"
    elif sa == "dex_stack" and def_profile != "ci_es":
        if def_profile == "life_armour":
            arm_pref = "ar_ev"
        elif def_profile in ("es_hybrid", "evasion_es", "ci_evasion_es"):
            arm_pref = "ev_es"
        else:
            arm_pref = "evasion"
    elif sa in ("int_stack", "mana_stack"):
        if def_profile == "life_armour":
            arm_pref = "ar_es"
        elif def_profile == "life_evasion":
            arm_pref = "ev_es"
    sa_attr_std = min(cap_single_attr_std, int(t["attr"]))
    sa_attr_high = min(
        cap_single_attr_high,
        int(t["attr"]) + (3 if tier_name == "endgame" else (2 if tier_name == "mid" else 1)),
    )
    sa_all_amu = min(cap_all_attr_amulet, int(t["all_attr_amulet"]))
    sa_all_ring = min(cap_all_attr_ring, int(t["all_attr_ring"]))
    q = 0 if tier_name.startswith("campaign") else 20
    cat_q = 20 if tier_name in ("mid", "endgame") else (10 if tier_name in ("ssf", "starter") else 0)

    items: list[dict[str, str]] = []

    # 1. Weapon 1 (EMPTY hands for Hollow Palm / Pathfinder Concoctions Unarmed!) — strict <=3P / <=3S
    rune_tier = str(t.get("rune_tier", "none"))
    is_proj_weapon = ("projectile" in main_gem.tags) or (weapon_type in ("Bow", "Crossbow"))
    is_proj_ranged_weapon = weapon_type in ("Bow", "Crossbow", "Spear")
    is_melee_gem = "melee" in main_gem.tags
    is_ranged_weapon = weapon_type in ("Bow", "Crossbow", "TrapTool", "Trap")
    is_trap_weapon = (weapon_type in ("TrapTool", "Trap")) or ("trap" in set(main_gem.tags))
    is_2h_melee = weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe", "Quarterstaff", "Talisman")
    if not is_unarmed_weapon:
        w_base = _pick_weapon_base(game_data, weapon_type, max_lvl, offense_profile=off_profile, main_gem=main_gem)
        w_imps = _resolve_base_implicits(game_data, w_base, tier_name)
        w_pre: list[str | tuple[str, ...]] = []
        w_suf: list[str | tuple[str, ...]] = []
        if (is_spell or weapon_type in ("Wand", "Staff")) or (is_minion and weapon_type == "Sceptre"):
            if is_minion and weapon_type == "Sceptre":
                m_lvl = min(cap_sceptre_minion_lvl, int(t["gem_lvl"]))
                if is_1_0:
                    # PoE2 1.0 Sceptre: +Level of all Minion Skills moved to Prefix! (3P + 3S)
                    w_pre = [
                        f"{_clamp_int(min(int(t['sceptre_spirit_pct']), cap_sceptre_spirit_pct), min(20, cap_sceptre_spirit_pct), cap_sceptre_spirit_pct)}% increased Spirit",
                        f"+{m_lvl} to Level of all Minion Skills",
                        f"Allies in your Presence deal {_clamp_int(t['spell_pct'], 25, cap_sceptre_allies_dmg)}% increased Damage",
                    ]
                    if is_crit_minion and tier_name in ("mid", "endgame"):
                        if "mage" in main_gem.name.lower():
                            w_suf = [
                                f"Allies in your Presence have {_clamp_int(20 * sc, 5, 20)}% increased Cast Speed",
                                f"Allies in your Presence have {_clamp_int(38 * sc, 10, 39)}% increased Critical Damage Bonus",
                                f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence",
                            ]
                        else:
                            w_suf = [
                                f"Allies in your Presence have {_clamp_int(37 * sc, 10, 38)}% increased Critical Hit Chance",
                                f"Allies in your Presence have {_clamp_int(38 * sc, 10, 39)}% increased Critical Damage Bonus",
                                f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence",
                            ]
                    else:
                        w_suf = [
                            f"Allies in your Presence have {_clamp_int(t['spd'] * 0.68, 5, cap_sceptre_allies_spd)}% increased Attack Speed",
                            f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence",
                            f"{_clamp_int(t['mana_regen_pct'], 15, cap_mana_regen)}% increased Mana Regeneration Rate",
                        ]
                else:
                    # Sceptre: LocalIncreasedSpiritPercent, Allies Dmg, +Mana = 3P; +Minion Lvl + Allies Crit/Speed = 3S
                    w_pre = [
                        f"{_clamp_int(min(int(t['sceptre_spirit_pct']), cap_sceptre_spirit_pct), min(20, cap_sceptre_spirit_pct), cap_sceptre_spirit_pct)}% increased Spirit",
                        f"Allies in your Presence deal {_clamp_int(t['spell_pct'], 25, cap_sceptre_allies_dmg)}% increased Damage",
                        f"+{_clamp_int(155 * sc, 25, 164)} to maximum Mana",
                    ]
                    if is_crit_minion and tier_name in ("mid", "endgame"):
                        # ModItem.lua standard Sceptre suffixes for crit/caster minions (Cast Speed <=20%, Crit Chance <=38%, Crit Multi <=39%)
                        if "mage" in main_gem.name.lower():
                            w_suf = [
                                f"+{m_lvl} to Level of all Minion Skills",
                                f"Allies in your Presence have {_clamp_int(20 * sc, 5, 20)}% increased Cast Speed",
                                f"Allies in your Presence have {_clamp_int(38 * sc, 10, 39)}% increased Critical Damage Bonus",
                            ]
                        else:
                            w_suf = [
                                f"+{m_lvl} to Level of all Minion Skills",
                                f"Allies in your Presence have {_clamp_int(37 * sc, 10, 38)}% increased Critical Hit Chance",
                                f"Allies in your Presence have {_clamp_int(38 * sc, 10, 39)}% increased Critical Damage Bonus",
                            ]
                    else:
                        w_suf = [
                            f"+{m_lvl} to Level of all Minion Skills",
                            f"Allies in your Presence have {_clamp_int(t['spd'] * 0.68, 5, cap_sceptre_allies_spd)}% increased Attack Speed",
                            f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence",
                        ]
            else:
                # Wand (1H) vs Staff (2H) legal ModItem.lua ceilings — NO unrollable Critical Damage Bonus!
                is_staff_w = weapon_type == "Staff"
                is_true_phys_spell = (element == "Physical") and ("physical" in set(main_gem.tags))
                lvl_tag = element if (element in ("Lightning", "Cold", "Fire", "Chaos") or is_true_phys_spell) else "Spell"
                staff_spell_cap = int(round(cap_wand_spell_pct * 2.0))
                staff_mreg_cap = int(round(cap_mana_regen * 1.5))
                staff_scrit_cap = int(round(cap_wand_spell_crit * 1.493))
                w_spell_pct = _clamp_int(t["spell_pct"] * (1.98 if is_staff_w else 1.0), 25, staff_spell_cap if is_staff_w else cap_wand_spell_pct)
                w_mana = _clamp_int((315 if is_staff_w else 162) * sc, 25, 328 if is_staff_w else 164)
                w_cspd = _clamp_int(t["spd"] * (1.88 if is_staff_w else 1.34), 8, (48 if is_1_0 else 49) if is_staff_w else (30 if is_1_0 else 32))
                w_mreg = _clamp_int(t["mana_regen_pct"] * (1.45 if is_staff_w else 1.0), 15, staff_mreg_cap if is_staff_w else cap_mana_regen)
                w_scrit = _clamp_int(t["spell_crit"] * (1.48 if is_staff_w else 1.0), 0, staff_scrit_cap if is_staff_w else cap_wand_spell_crit)
                if is_1_0:
                    # PoE2 1.0 Patch Notes Section G:
                    # - Wand/Staff Spell Damage prefixes are now `% more Spell Damage` (Wand <=57%, Staff <=99%)
                    # - Gem Level modifiers moved to Prefixes & lowered (Wand +3 all / +4 tag, Staff +4 all / +5 tag)
                    max_spell_lvl = (4 if lvl_tag == "Spell" else 5) if is_staff_w else (3 if lvl_tag == "Spell" else 4)
                    staff_lvl_bonus = 1 if (is_staff_w and tier_name in ("endgame", "mid")) else 0
                    w_lvl = max(1, min(max_spell_lvl, int(t["gem_lvl"]) - 1 + staff_lvl_bonus))
                    more_cap = 99 if is_staff_w else 57
                    more_min = 32 if is_staff_w else 20
                    w_more_sp = _clamp_int(more_cap * 0.96 * sc, more_min, more_cap)
                    lvl_line = f"+{w_lvl} to Level of all Spell Skills" if lvl_tag == "Spell" else f"+{w_lvl} to Level of all {lvl_tag} Spell Skills"
                    w_pre.append(f"{w_more_sp}% more Spell Damage")
                    w_pre.append(lvl_line)
                    if element in ("Lightning", "Cold", "Fire") and sa != "mana_stack" and off_profile != "chaos_dot":
                        extra_cap = 60 if is_staff_w else 30
                        extra_min = 25 if is_staff_w else 13
                        extra_v = _clamp_int(extra_cap * 0.93 * sc, extra_min, extra_cap)
                        w_pre.append(f"Gain {extra_v}% of Damage as Extra {element} Damage")
                    else:
                        w_pre.append(f"+{w_mana} to maximum Mana")

                    w_suf.append(f"{w_cspd}% increased Cast Speed")
                    if off_profile == "ignite" and element == "Fire":
                        w_suf.append(f"{_clamp_int(95 * sc, 51, 100)}% increased Flammability Magnitude")
                        w_suf.append(f"{w_mreg}% increased Mana Regeneration Rate")
                    elif off_profile != "chaos_dot" and w_scrit > 0:
                        w_suf.append(f"{w_scrit}% increased Critical Hit Chance for Spells")
                        w_suf.append(f"{w_mreg}% increased Mana Regeneration Rate")
                    else:
                        w_suf.append(f"{w_mreg}% increased Mana Regeneration Rate")
                        w_suf.append(f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence")
                else:
                    max_spell_lvl = (6 if lvl_tag == "Spell" else 7) if is_staff_w else (4 if lvl_tag == "Spell" else 5)
                    staff_lvl_bonus = 2 if (is_staff_w and tier_name == "endgame") else (1 if (is_staff_w and tier_name in ("mid", "ssf", "starter")) else 0)
                    w_lvl = min(max_spell_lvl, int(t["gem_lvl"]) + staff_lvl_bonus)

                    w_pre.append(f"{w_spell_pct}% increased Spell Damage")
                    if off_profile == "chaos_dot":
                        w_chaos = _clamp_int(w_spell_pct * 0.95, 20, staff_spell_cap if is_staff_w else cap_wand_spell_pct)
                        w_pre.append(f"{w_chaos}% increased Chaos Damage")
                        w_pre.append(f"+{w_mana} to maximum Mana")
                    elif element in ("Lightning", "Cold", "Fire"):
                        extra_cap = 60 if is_staff_w else 30
                        extra_min = 25 if is_staff_w else 13
                        extra_v = _clamp_int(extra_cap * 0.93 * sc, extra_min, extra_cap)
                        w_pre.append(f"Gain {extra_v}% of Damage as Extra {element} Damage")
                        if is_staff_w and sa != "mana_stack":
                            # Legal distinct ModItem.lua Staff Prefix group: Fire/Cold/LightningDamageWeaponPrefix (<=238%)!
                            w_ele_pct = _clamp_int(225 * sc, 50, staff_spell_cap)
                            w_pre.append(f"{w_ele_pct}% increased {element} Damage")
                        else:
                            w_pre.append(f"+{w_mana} to maximum Mana")
                    elif is_staff_w and is_true_phys_spell:
                        # Legal ModItem.lua Staff Prefix: PhysicalDamagePrefixOnTwoHandWeapon8 (<=238% Spell Physical Damage)!
                        w_phys_sp = _clamp_int(225 * sc, 50, staff_spell_cap)
                        w_pre.append(f"{w_phys_sp}% increased Spell Physical Damage")
                        w_pre.append(f"+{w_mana} to maximum Mana")
                    else:
                        w_pre.append(f"+{w_mana} to maximum Mana")

                    if lvl_tag == "Spell":
                        w_suf.append(f"+{w_lvl} to Level of all Spell Skills")
                    else:
                        w_suf.append(f"+{w_lvl} to Level of all {lvl_tag} Spell Skills")
                    w_suf.append(f"{w_cspd}% increased Cast Speed")
                    if sa == "mana_stack" and off_profile != "ignite":
                        w_suf.append(f"{w_mreg}% increased Mana Regeneration Rate")
                    elif off_profile == "ignite" and element == "Fire":
                        w_suf.append(f"{_clamp_int(95 * sc, 51, 100)}% increased Flammability Magnitude")
                    elif off_profile != "chaos_dot" and w_scrit > 0:
                        w_suf.append(f"{w_scrit}% increased Critical Hit Chance for Spells")
                    else:
                        w_suf.append(f"{w_mreg}% increased Mana Regeneration Rate")
        elif is_grenade and weapon_type == "Crossbow":
            # Grenade Crossbow / Trarthan Cannon: scale huge Phys/Fire + Grenade CDR (up to 40% on cannon) + +Proj Skills + Atk Spd!
            is_cannon_base = "cannon" in w_base.lower()
            if off_profile == "elemental_hit":
                e1_lo, e1_hi = _weapon_flat_ele_range("Fire", weapon_type, t)
                e2_lo, e2_hi = _weapon_flat_ele_range("Lightning", weapon_type, t)
                w_pre.append(f"Adds {e1_lo} to {e1_hi} Fire Damage")
                w_pre.append(f"Adds {e2_lo} to {e2_hi} Lightning Damage")
                w_pre.append(f"{_weapon_ele_dmg_pct(weapon_type, t)}% increased Elemental Damage with Attacks")
            else:
                lo, hi = _weapon_flat_phys_range(weapon_type, t)
                elo, ehi = _weapon_flat_ele_range("Fire", weapon_type, t)
                w_pre.append(f"{min(cap_weapon_phys_pct, int(t['phys_pct']))}% increased Physical Damage")
                w_pre.append(f"Adds {lo} to {hi} Physical Damage")
                w_pre.append(f"Adds {elo} to {ehi} Fire Damage")

            atk_spd = min(cap_ranged_spd, int(t["ranged_spd"]))
            proj_cap = cap_proj_crossbow
            proj_min = min(proj_cap, 2)
            w_suf.append(f"{atk_spd}% increased Attack Speed")
            w_suf.append(f"+{_clamp_int(int(t['gem_lvl']), proj_min, proj_cap)} to Level of all Projectile Skills")
            if is_cannon_base:
                w_suf.append(f"{_clamp_int(38 * sc, 15, 40)}% increased Cooldown Recovery Rate for Grenade Skills")
            elif float(t["local_crit"]) > 0 and allow_crit_mods:
                w_suf.append(
                    f"{_clamp_int(64 * sc, 15, 66)}% increased Critical Hit Chance"
                    if is_1_0
                    else f"+{min(5.0, float(t['local_crit'])):.1f}% to Critical Hit Chance"
                )
            elif float(t["life_leech_pct"]) > 0 and not is_ci_profile:
                w_suf.append(f"Leeches {min(9.9, float(t['life_leech_pct'])):g}% of Physical Damage as Life")
        elif weapon_type in ("TrapTool", "Trap"):
            # PoE2 1.0 Two-Handed TrapTool: legal ModItem.lua 2H Phys/Ele Prefixes + +2..+5 Trap Skill Level + Trap CDR Suffixes!
            if off_profile == "elemental_hit":
                ele1 = element if element in ("Lightning", "Cold", "Fire") else "Lightning"
                ele2 = "Cold" if ele1 != "Cold" else "Fire"
                e1_lo, e1_hi = _weapon_flat_ele_range(ele1, weapon_type, t)
                e2_lo, e2_hi = _weapon_flat_ele_range(ele2, weapon_type, t)
                w_pre.append(f"Adds {e1_lo} to {e1_hi} {ele1} Damage")
                w_pre.append(f"Adds {e2_lo} to {e2_hi} {ele2} Damage")
                w_pre.append(f"{_weapon_ele_dmg_pct(weapon_type, t)}% increased Elemental Damage with Attacks")
            elif off_profile in ("bleed", "poison"):
                lo, hi = _weapon_flat_phys_range(weapon_type, t)
                base_phys_pct = min(cap_weapon_phys_pct, int(t["phys_pct"]))
                hyb_phys = _clamp_int(75 * sc, 25, 79)
                hyb_acc = _clamp_int(190 * sc, 45, 200)
                w_pre.append(f"{base_phys_pct + hyb_phys}% increased Physical Damage")
                w_pre.append(f"+{hyb_acc} to Accuracy Rating")
                w_pre.append(f"Adds {lo} to {hi} Physical Damage")
            else:
                lo, hi = _weapon_flat_phys_range(weapon_type, t)
                base_phys_pct = min(cap_weapon_phys_pct, int(t["phys_pct"]))
                w_pre.append(f"{base_phys_pct}% increased Physical Damage")
                w_pre.append(f"Adds {lo} to {hi} Physical Damage")
                if element in ("Lightning", "Cold", "Fire"):
                    elo, ehi = _weapon_flat_ele_range(element, weapon_type, t)
                    w_pre.append(f"Adds {elo} to {ehi} {element} Damage")

            # GlobalTrapSkillGemLevelWeapon2..5 (+2 at lv18, +3 at lv36, +4 at lv55, +5 at lv81)
            trap_lvl_cap = 5 if max_lvl >= 81 else (4 if max_lvl >= 55 else (3 if max_lvl >= 36 else 2))
            trap_lvl = _clamp_int(int(t["gem_lvl"]) + (1 if tier_name == "endgame" else 0), 2, trap_lvl_cap)
            if max_lvl >= 18:
                w_suf.append(f"+{trap_lvl} to Level of all Trap Skills")
            w_suf.append(f"{_clamp_int(36 * sc, 16, 38)}% increased Cooldown Recovery Rate for throwing Traps")
            if float(t["local_crit"]) > 0 and allow_crit_mods:
                w_suf.append(f"{_clamp_int(64 * sc, 15, 66)}% increased Critical Hit Chance")
            else:
                w_suf.append(f"{min(cap_ranged_spd, int(t['ranged_spd']))}% increased Attack Speed")
        elif is_shield_skill:
            # Shield Wall / Shield Attack Mace (1H or Giant's Blood 2H): Essence Gain % as Extra Phys + +Melee Skills + Speed (ZERO dead Crit!)
            lo, hi = _weapon_flat_phys_range(weapon_type, t)
            w_pre.append(f"{min(cap_weapon_phys_pct, int(t['phys_pct']))}% increased Physical Damage")
            w_pre.append(f"Adds {lo} to {hi} Physical Damage")
            if tier_name in ("mid", "endgame"):
                extra_phys = _clamp_int((32 if is_2h_melee else 20) * sc, 15, 33 if is_2h_melee else 20)
                w_pre.append(f"Gain {extra_phys}% of Damage as Extra Physical Damage")

            atk_spd = min(28, int(t["spd"]))
            melee_cap = cap_melee_2h if is_2h_melee else cap_melee_1h
            melee_min = min(melee_cap, 2 if is_2h_melee else 1)
            w_suf.append(f"{atk_spd}% increased Attack Speed")
            if is_melee_gem:
                w_suf.append(f"+{_clamp_int(int(t['gem_lvl']), melee_min, melee_cap)} to Level of all Melee Skills")
            elif int(t["local_crit_dmg"]) > 0:
                w_suf.append(f"+{min(25, int(t['local_crit_dmg']))}% to Critical Damage Bonus")
            if float(t["life_leech_pct"]) > 0 and not is_ci_profile:
                w_suf.append(f"Leeches {min(9.9, float(t['life_leech_pct'])):g}% of Physical Damage as Life")
        elif off_profile == "elemental_hit":
            # Tri-Elemental Attack Weapon: 2x flat Elemental Damage + % increased Elemental Damage with Attacks = 3P
            ele1 = element if element in ("Lightning", "Cold", "Fire") else "Lightning"
            ele2 = "Cold" if ele1 != "Cold" else "Fire"
            e1_lo, e1_hi = _weapon_flat_ele_range(ele1, weapon_type, t)
            e2_lo, e2_hi = _weapon_flat_ele_range(ele2, weapon_type, t)
            w_pre.append(f"Adds {e1_lo} to {e1_hi} {ele1} Damage")
            w_pre.append(f"Adds {e2_lo} to {e2_hi} {ele2} Damage")
            w_pre.append(f"{_weapon_ele_dmg_pct(weapon_type, t)}% increased Elemental Damage with Attacks")

            atk_spd = min(cap_ranged_spd, int(t["ranged_spd"])) if is_ranged_weapon else min(28, int(t["spd"]))
            w_suf.append(f"{atk_spd}% increased Attack Speed")
            if is_melee_gem:
                melee_cap = cap_melee_2h if is_2h_melee else cap_melee_1h
                melee_min = min(melee_cap, 2 if is_2h_melee else 1)
                w_suf.append(f"+{_clamp_int(int(t['gem_lvl']), melee_min, melee_cap)} to Level of all Melee Skills")
            elif is_proj_ranged_weapon:
                proj_cap = cap_proj_crossbow if weapon_type == "Crossbow" else cap_proj_bow_spear
                proj_min = min(proj_cap, 2 if weapon_type == "Crossbow" else 1)
                w_suf.append(f"+{_clamp_int(int(t['gem_lvl']), proj_min, proj_cap)} to Level of all Projectile Skills")
            elif int(t["local_crit_dmg"]) > 0 and allow_crit_mods:
                w_suf.append(f"+{min(25, int(t['local_crit_dmg']))}% to Critical Damage Bonus")
            if float(t["local_crit"]) > 0:
                w_suf.append(
                    f"{_clamp_int(64 * sc, 15, 66)}% increased Critical Hit Chance"
                    if is_1_0
                    else f"+{min(5.0, float(t['local_crit'])):.1f}% to Critical Hit Chance"
                )
            elif int(t["local_crit_dmg"]) > 0:
                w_suf.append(f"+{min(25, int(t['local_crit_dmg']))}% to Critical Damage Bonus")
        else:
            # Attack Weapon: strict <=3P / <=3S
            lo, hi = _weapon_flat_phys_range(weapon_type, t)
            base_phys_pct = min(cap_weapon_phys_pct, int(t["phys_pct"]))
            if off_profile in ("bleed", "poison") and asc_low != "amazon":
                # Pure Physical Bleed/Poison weapon: T1 % Phys + T1 Hybrid % Phys/Accuracy (Dictator's <=79%/200) + Flat Phys = 3P!
                hyb_phys = _clamp_int(75 * sc, 25, 79)
                hyb_acc = _clamp_int(190 * sc, 45, 200)
                w_pre.append(f"{base_phys_pct + hyb_phys}% increased Physical Damage")
                w_pre.append(f"+{hyb_acc} to Accuracy Rating")
                w_pre.append(f"Adds {lo} to {hi} Physical Damage")
            else:
                w_pre.append(f"{base_phys_pct}% increased Physical Damage")
                w_pre.append(f"Adds {lo} to {hi} Physical Damage")
                if asc_low == "amazon":
                    # Amazon Penetrate (+25% Weapon Accuracy as flat Phys) replaces 3rd flat ele prefix -> strictly 3P!
                    w_pre.append(f"+{_clamp_int(440 * sc, 100, 460)} to Accuracy Rating")
                elif element in ("Lightning", "Cold", "Fire"):
                    elo, ehi = _weapon_flat_ele_range(element, weapon_type, t)
                    w_pre.append(f"Adds {elo} to {ehi} {element} Damage")

            atk_spd = min(cap_ranged_spd, int(t["ranged_spd"])) if is_ranged_weapon else min(28, int(t["spd"]))
            w_suf.append(f"{atk_spd}% increased Attack Speed")
            if is_melee_gem:
                melee_cap = cap_melee_2h if is_2h_melee else cap_melee_1h
                melee_min = min(melee_cap, 2 if is_2h_melee else 1)
                w_suf.append(f"+{_clamp_int(int(t['gem_lvl']), melee_min, melee_cap)} to Level of all Melee Skills")
            elif is_proj_ranged_weapon:
                proj_cap = cap_proj_crossbow if weapon_type == "Crossbow" else cap_proj_bow_spear
                proj_min = min(proj_cap, 2 if weapon_type == "Crossbow" else 1)
                w_suf.append(f"+{_clamp_int(int(t['gem_lvl']), proj_min, proj_cap)} to Level of all Projectile Skills")
            elif int(t["local_crit_dmg"]) > 0 and allow_crit_mods:
                w_suf.append(f"+{min(25, int(t['local_crit_dmg']))}% to Critical Damage Bonus")
            if float(t["local_crit"]) > 0 and off_profile == "hit_crit" and allow_crit_mods:
                w_suf.append(
                    f"{_clamp_int(64 * sc, 15, 66)}% increased Critical Hit Chance"
                    if is_1_0
                    else f"+{min(5.0, float(t['local_crit'])):.1f}% to Critical Hit Chance"
                )
            elif float(t["life_leech_pct"]) > 0 and not is_ci_profile:
                w_suf.append(f"Leeches {min(9.9, float(t['life_leech_pct'])):g}% of Physical Damage as Life")

        w_mods = _flatten_affixes(w_pre, w_suf)
        w_runes = _pick_weapon_runes(
            weapon_type, element, is_spell, is_minion, rune_tier,
            offense_profile=off_profile, tier_name=tier_name,
            is_grenade=is_grenade, is_command_minion=is_command_minion,
            stat_axis=sa,
        )
        w1_raw = _make_raw_item("Engine Weapon", w_base, w_mods, quality=q, runes=w_runes, implicits=w_imps)
        items.append({"slot": "Weapon 1", "raw": w1_raw})
        items.append({"slot": "Weapon 1 Swap", "raw": w1_raw})

    # 2. Weapon 2 (Offhand: EMPTY ONLY for Hollow Palm/Unarmed or explicitly enabled 1H martial Dance with Death;
    #    1H melee/dagger/claw/spell/minion builds ALWAYS equip a legal Weapon 2 — Focus/Shield/offhand weapon — unless 2H or Hollow Palm!)
    _can_empty_offhand_weapon = (
        not is_shield_skill
        and not is_spell
        and not is_minion
        and not is_unarmed_weapon
        and weapon_type in ("Spear", *DUAL_WIELD_1H_TYPES)
    )
    eff_empty_offhand = bool(empty_offhand) and _can_empty_offhand_weapon and (
        has_empty_offhand_enabler(game_data, allocated_nodes)
        if allocated_nodes is not None
        else _tree_has_empty_offhand_keystone(game_data)
    )
    eff_dual_wield = (
        bool(dual_wield)
        and not eff_empty_offhand
        and not is_shield_skill
        and not is_unarmed_weapon
        and not is_spell
        and not is_minion
        and (weapon_type in DUAL_WIELD_1H_TYPES or weapon_type in GIANTS_BLOOD_2H_TYPES)
    )
    eff_gb_shield = (
        bool(giants_blood_shield)
        and not eff_dual_wield
        and not eff_empty_offhand
        and not is_unarmed_weapon
        and weapon_type in GIANTS_BLOOD_2H_TYPES
    )
    w2_raw: str | None = None
    if is_unarmed_weapon or eff_empty_offhand:
        w2_raw = None
    elif eff_dual_wield:
        # Matching off-hand weapon (Dual-1H or Giant's Blood Dual-2H, e.g. Warlug's dual 2H Greatswords)
        w2_suf = list(w_suf)
        if float(t["life_leech_pct"]) > 0 and not is_ci_profile and not any("Leeches " in str(s) for s in w2_suf):
            if len(w2_suf) >= 3:
                w2_suf[-1] = f"Leeches {min(9.9, float(t['life_leech_pct'])):g}% of Physical Damage as Life"
            else:
                w2_suf.append(f"Leeches {min(9.9, float(t['life_leech_pct'])):g}% of Physical Damage as Life")
        _limited_runes, _ = load_mod_rune_rules()
        _fallback_rune = (
            "Greater Storm Rune" if (off_profile == "elemental_hit" and element == "Lightning")
            else ("Greater Glacial Rune" if (off_profile == "elemental_hit" and element == "Cold")
                  else ("Greater Desert Rune" if (off_profile == "elemental_hit" and element == "Fire")
                        else ("Greater Iron Rune" if rune_tier in ("greater", "soul_core") else "Iron Rune")))
        )
        w2_runes = [(_fallback_rune if r in _limited_runes else r) for r in w_runes]
        w2_raw = _make_raw_item("Engine Offhand Weapon", w_base, _flatten_affixes(w_pre, w2_suf), quality=q, runes=w2_runes, implicits=w_imps)
    elif is_shield_skill:
        # Triple-Armour Tawhoan Tower Shield (1,700+ Armour @ endgame!): Flat Armour + % Armour + Hybrid % Armour/Stun (strict 3P/3S, ZERO wasted +Life!)
        s_base = pick_base(
            game_data, "Shield", max_lvl, prefer_defense="armour",
            prefer_names=("Tawhoan Tower Shield", "Vaal Tower Shield", "Fortress Tower Shield", "Blacksteel Tower Shield"),
        )
        s_imps = _resolve_base_implicits(game_data, s_base, tier_name, base_type="Shield")
        s_flat_ar = _clamp_int(270 * sc, 40, 277)
        s_pct_ar = _clamp_int(150 * sc, 35, 152)  # T1 110% + T1 LocalArmourAndStunThreshold6 42% <= 152%
        s_stun = _clamp_int(128 * sc, 25, 136)
        s_pre: list[str | tuple[str, ...]] = [
            f"+{s_flat_ar} to Armour",
            f"{s_pct_ar}% increased Armour",
            f"+{s_stun} to Stun Threshold",
        ]
        s_suf: list[str | tuple[str, ...]] = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Cold Resistance",
            f"+{int(t['res'])}% to Lightning Resistance",
        ]
        s_runes = (
            ["Perfect Iron Rune", "Perfect Iron Rune"] if (rune_tier == "soul_core" and tier_name == "endgame")
            else (["Greater Iron Rune"] if rune_tier in ("greater", "soul_core") else (["Iron Rune"] if rune_tier == "basic" else []))
        )
        w2_raw = _make_raw_item("Engine Shield", s_base, _flatten_affixes(s_pre, s_suf), quality=q, runes=s_runes, implicits=s_imps)
    elif eff_gb_shield and not game_data.gem_has_skill_type(main_gem, "SkillConsumesFrenzyChargesOnUse"):
        # Giant's Blood 2H Melee + High-Block Tower Shield (strict 3P/3S: Life + % Block + % Armour / 3x Ele Res)
        s_base = pick_base(
            game_data, "Shield", max_lvl, prefer_defense="armour",
            prefer_names=("Tawhoan Tower Shield", "Vaal Tower Shield", "Fortress Tower Shield", "Blacksteel Tower Shield"),
        )
        s_imps = _resolve_base_implicits(game_data, s_base, tier_name, base_type="Shield")
        s_pre = [
            f"+{_clamp_int(178 * sc, 30, 189)} to maximum Life",
            f"{_clamp_int(30 * sc, 15, 30)}% increased Block chance",
            f"{_clamp_int(int(t['def_pct']), 15, int(mc.get('armour_def_pct_body', 110)))}% increased Armour",
        ]
        s_suf = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Cold Resistance",
            f"+{int(t['res'])}% to Lightning Resistance",
        ]
        s_runes = _pick_armour_runes(
            "Shield", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name,
            use_armour_to_ele_rune=(def_profile == "life_armour"),
            stat_axis=sa,
        )
        w2_raw = _make_raw_item("Engine Shield", s_base, _flatten_affixes(s_pre, s_suf), quality=q, runes=s_runes, implicits=s_imps)
    elif weapon_type == "Bow":
        # Quiver: strict 3P/3S, NO +maximum Life (cannot roll on Quiver in PoE2 0.5!)
        disc_quivers: tuple[str, ...] | None = None
        if max_lvl >= 65:
            try:
                from poe2_engine.mechanism_engine import get_discovered_optimal_bases

                dq = get_discovered_optimal_bases("offhands", "Quiver", off_profile)
                if dq:
                    disc_quivers = tuple(dq)
            except Exception:
                disc_quivers = None
        q_base = pick_base(game_data, "Quiver", max_lvl, prefer_names=disc_quivers)
        q_imps = _resolve_base_implicits(game_data, q_base, tier_name, base_type="Quiver")
        q_bow_cap = 45 if is_1_0 else 59
        q_pspd_cap = 40 if is_1_0 else 46
        if is_1_0:
            # PoE2 1.0 Patch Notes Section G: Added Fire/Cold/Lightning to Attacks removed from Quivers; Bow Skill <=45%, Proj Speed <=40%
            q_lo, q_hi = _attack_flat_phys_range(t)
            q_pre: list[str | tuple[str, ...]] = [
                f"Adds {q_lo} to {q_hi} Physical Damage to Attacks",
                f"{_clamp_int(44 * sc, 15, q_bow_cap)}% increased Damage with Bow Skills",
                f"+{_clamp_int(500 * sc, 100, 550)} to Accuracy Rating" if asc_low == "amazon" else f"{_clamp_int(38 * sc, 15, q_pspd_cap)}% increased Projectile Speed",
            ]
        elif off_profile == "elemental_hit":
            ql_lo, ql_hi = _attack_flat_ele_range("Lightning", t)
            qc_lo, qc_hi = _attack_flat_ele_range("Cold", t)
            q_pre = [
                f"Adds {ql_lo} to {ql_hi} Lightning Damage to Attacks",
                f"Adds {qc_lo} to {qc_hi} Cold Damage to Attacks",
                f"{_clamp_int(56 * sc, 15, q_bow_cap)}% increased Damage with Bow Skills",
            ]
        else:
            q_lo, q_hi = _attack_flat_phys_range(t)
            q_pre = [
                f"Adds {q_lo} to {q_hi} Physical Damage to Attacks",
                f"{_clamp_int(56 * sc, 15, q_bow_cap)}% increased Damage with Bow Skills",
            ]
            if asc_low == "amazon":
                q_pre.append(f"+{_clamp_int(500 * sc, 100, 550)} to Accuracy Rating")
            elif element in ("Lightning", "Cold", "Fire") and off_profile != "poison":
                q_elo, q_ehi = _attack_flat_ele_range(element, t)
                q_pre.append(f"Adds {q_elo} to {q_ehi} {element} Damage to Attacks")
            else:
                q_pre.append(f"{_clamp_int(42 * sc, 15, q_pspd_cap)}% increased Projectile Speed")

        q_suf: list[str | tuple[str, ...]] = [
            f"{_clamp_int(15 * sc, 5, 16)}% increased Attack Speed",
        ]
        if sa == "dex_stack":
            if int(t["global_crit"]) > 0 and off_profile in ("hit_crit", "elemental_hit"):
                q_suf.append(f"{_clamp_int(36 * sc, 12, 38)}% increased Critical Hit Chance for Attacks")
            else:
                q_suf.append(
                    f"Gain {_clamp_int(t['mana_on_kill'], 3, 28)} Mana per enemy killed"
                    if is_ci_profile
                    else f"Gain {_clamp_int(t['life_on_kill'], 6, 53)} Life per enemy killed"
                )
            q_suf.append(f"+{sa_attr_std} to Dexterity")
        elif int(t["global_crit"]) > 0 and off_profile in ("hit_crit", "elemental_hit"):
            q_suf.append(f"{_clamp_int(36 * sc, 12, 38)}% increased Critical Hit Chance for Attacks")
            q_suf.append(f"{_clamp_int(37 * sc, 12, 39)}% increased Critical Damage Bonus for Attack Damage")
        else:
            q_suf.append(f"+{min(cap_single_attr_std, int(t['attr']))} to Dexterity")
            q_suf.append(
                f"Gain {_clamp_int(t['mana_on_kill'], 3, 28)} Mana per enemy killed"
                if is_ci_profile
                else f"Gain {_clamp_int(t['life_on_kill'], 6, 53)} Life per enemy killed"
            )

        w2_raw = _make_raw_item("Engine Quiver", q_base, _flatten_affixes(q_pre, q_suf), quality=0, implicits=q_imps)
    elif weapon_type == "Wand" and explore_offhand == "Sceptre" and is_1_0:
        # A caster may trade the offensive focus for reservation capacity.
        # Require a full affix witness even when PoB labels a sceptre as a non-weapon.
        from .affix_witness import explain_explicit
        name = pick_base(game_data, "Sceptre", max_lvl)
        rec = _find_base_record(game_data, name, "Sceptre")
        mods = [
            f"{min(int(t['sceptre_spirit_pct']), cap_sceptre_spirit_pct)}% increased Spirit",
            f"+{_clamp_int(150 * sc, 25, 164)} to maximum Mana",
            f"+{sa_attr_std} to Intelligence",
            f"{_clamp_int(t['mana_regen_pct'], 15, cap_mana_regen)}% increased Mana Regeneration Rate",
        ]
        if not rec or not explain_explicit(mods, rec["tags"], item_level=char_level):
            raise ValueError("No legal offhand affix witness for this sceptre layout")
        else:
            w2_raw = _make_raw_item("Engine Sceptre", name, mods, quality=q,
                                    implicits=_resolve_base_implicits(game_data, name, tier_name, base_type="Sceptre"))
    elif (weapon_type in ("Wand", "Sceptre") and explore_offhand != "Shield") or (weapon_type == "Staff" and asc_low == "disciple of varashta"):
        # Focus: strict 3P/3S with ceilings live-clamped from game_data.constants['modItemCaps']
        disc_foci: tuple[str, ...] | None = None
        if max_lvl >= 65:
            try:
                from poe2_engine.mechanism_engine import get_discovered_optimal_bases

                df = get_discovered_optimal_bases("offhands", "Focus", off_profile)
                if df:
                    disc_foci = tuple(df)
            except Exception:
                disc_foci = None
        f_base = pick_base(game_data, "Focus", max_lvl, prefer_defense="es", prefer_names=disc_foci)
        f_imps = _resolve_base_implicits(game_data, f_base, tier_name, base_type="Focus")
        if is_minion:
            if is_1_0:
                # PoE2 1.0 Focus: Desecrated Amanamu's +1 Minion Skills moved to Prefix (cap +1)
                f_pre: list[str | tuple[str, ...]] = [
                    f"+{_clamp_int(cap_flat_es_focus * 0.955 * sc, min(18, cap_flat_es_focus), cap_flat_es_focus)} to maximum Energy Shield",
                    f"{_clamp_int(t['def_pct_small'], min(20, cap_armour_def_slot), cap_armour_def_slot)}% increased Energy Shield",
                    "+1 to Level of all Minion Skills" if tier_name in ("mid", "endgame", "ssf", "starter", "super_budget") else f"+{_clamp_int(155 * sc, 25, 164)} to maximum Mana",
                ]
                f_suf: list[str | tuple[str, ...]] = [
                    f"+{int(t['res'])}% to Fire Resistance",
                    f"+{int(t['res'])}% to Cold Resistance",
                    f"{min(27, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate",
                ]
            else:
                # Minion Focus: pure ES + Mana + Desecrated +2 Minion Skills (ModVeiled.lua) + Ele Res!
                f_pre = [
                    f"+{_clamp_int(cap_flat_es_focus * 0.955 * sc, min(18, cap_flat_es_focus), cap_flat_es_focus)} to maximum Energy Shield",
                    f"{_clamp_int(t['def_pct_small'], min(20, cap_armour_def_slot), cap_armour_def_slot)}% increased Energy Shield",
                    f"+{_clamp_int(155 * sc, 25, 164)} to maximum Mana",
                ]
                f_suf = [
                    f"+{int(t['res'])}% to Fire Resistance",
                    f"+{int(t['res'])}% to Cold Resistance",
                ]
                if tier_name in ("mid", "endgame"):
                    f_suf.append("+2 to Level of all Minion Skills")
                elif tier_name in ("ssf", "starter", "super_budget"):
                    f_suf.append("+1 to Level of all Minion Skills")
                else:
                    f_suf.append(f"{min(27, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate")
        elif is_1_0:
            # PoE2 1.0 Caster Focus: `(20-21)% more Spell Damage` (Prefix) + `+1 to Level of all Spell Skills` (Prefix) + Flat ES/Mana (3P / 3S)
            f_more_v = _clamp_int(21 * sc, 11, 21)
            f_es_v = _clamp_int(cap_flat_es_focus * 0.955 * sc, min(18, cap_flat_es_focus), cap_flat_es_focus)
            f_pre = [
                f"{f_more_v}% more Spell Damage",
                "+1 to Level of all Spell Skills",
                f"+{_clamp_int(158 * sc, 28, 164)} to maximum Mana" if sa == "mana_stack" else f"+{f_es_v} to maximum Energy Shield",
            ]
            f_crit_v = _clamp_int(cap_focus_spell_crit * 0.95 * sc, min(18, cap_focus_spell_crit), cap_focus_spell_crit)
            f_cspd_v = _clamp_int(27 * sc, 10, 27)
            if off_profile == "chaos_dot":
                f_suf = [
                    f"{f_cspd_v}% increased Cast Speed",
                    f"{min(27, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate" if is_ci_profile else f"+{int(t['res'])}% to Fire Resistance",
                    f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate",
                ]
            elif sa == "mana_stack":
                f_suf = [
                    f"{f_cspd_v}% increased Cast Speed",
                    f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate",
                    f"{f_crit_v}% increased Critical Hit Chance for Spells" if int(t["spell_crit"]) > 0 else f"+{int(t['res'])}% to Fire Resistance",
                ]
            elif int(t["spell_crit"]) > 0 and off_profile == "hit_crit":
                f_suf = [
                    f"{f_cspd_v}% increased Cast Speed",
                    f"{f_crit_v}% increased Critical Hit Chance for Spells",
                    f"{_clamp_int(33 * sc, 12, 34)}% increased Critical Spell Damage Bonus",
                ]
            else:
                f_suf = [
                    f"{f_cspd_v}% increased Cast Speed",
                    f"+{int(t['res'])}% to Fire Resistance",
                    f"{min(27, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate",
                ]
        elif off_profile == "chaos_dot":
            # Chaos DoT Focus: Chaos Damage + Spell Damage + Flat ES / +2 Spell Skills + Cast Speed + Fire Res or ES Recharge (ZERO dead Spell Crit!)
            f_pre = [
                f"{_clamp_int(84 * sc, 20, 89)}% increased Chaos Damage",
                f"{_clamp_int(84 * sc, 20, 89)}% increased Spell Damage",
                f"+{_clamp_int(cap_flat_es_focus * 0.955 * sc, min(18, cap_flat_es_focus), cap_flat_es_focus)} to maximum Energy Shield",
            ]
            f_suf = [
                f"+{min(cap_focus_spell_lvl, max(1, int(t['gem_lvl']) - 2))} to Level of all Spell Skills",
                f"{_clamp_int(27 * sc, 10, 27)}% increased Cast Speed",
                f"{min(27, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate"
                if is_ci_profile
                else f"+{int(t['res'])}% to Fire Resistance",
            ]
        elif sa == "mana_stack":
            f_pre = [
                f"{_clamp_int(84 * sc, 20, 89)}% increased Spell Damage",
                f"+{_clamp_int(cap_flat_es_focus * 0.955 * sc, min(18, cap_flat_es_focus), cap_flat_es_focus)} to maximum Energy Shield",
                f"+{_clamp_int(158 * sc, 28, 164)} to maximum Mana",
            ]
            f_suf = [
                f"+{min(cap_focus_spell_lvl, max(1, int(t['gem_lvl']) - 2))} to Level of all Spell Skills",
                f"{_clamp_int(27 * sc, 10, 27)}% increased Cast Speed",
                f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate",
            ]
        else:
            f_pre = [
                f"{_clamp_int(84 * sc, 20, 89)}% increased Spell Damage",
                f"+{_clamp_int(cap_flat_es_focus * 0.955 * sc, min(18, cap_flat_es_focus), cap_flat_es_focus)} to maximum Energy Shield",
                f"{_clamp_int(t['def_pct_small'], min(20, cap_armour_def_slot), cap_armour_def_slot)}% increased Energy Shield",
            ]
            f_suf = [
                f"+{min(cap_focus_spell_lvl, max(1, int(t['gem_lvl']) - 2))} to Level of all Spell Skills",
            ]
            f_crit_v = _clamp_int(cap_focus_spell_crit * 0.95 * sc, min(18, cap_focus_spell_crit), cap_focus_spell_crit)
            is_fast_ele_spell = (
                is_spell
                and (element == "Lightning" or main_gem.name.lower() in ("spark", "arc", "ball lightning"))
            )
            if int(t["spell_crit"]) > 0 and off_profile == "hit_crit":
                if is_fast_ele_spell:
                    # Archmage / Spark / Lightning casters keep BOTH T1 Focus Cast Speed (<=27%) AND Critical Spell Damage Bonus!
                    f_suf.append(f"{_clamp_int(27 * sc, 10, 27)}% increased Cast Speed")
                else:
                    f_suf.append(f"{f_crit_v}% increased Critical Hit Chance for Spells")
                f_suf.append(f"{_clamp_int(33 * sc, 12, 34)}% increased Critical Spell Damage Bonus")
            elif int(t["spell_crit"]) > 0:
                f_suf.append(f"+{int(t['res'])}% to Fire Resistance")
                f_suf.append(f"{f_crit_v}% increased Critical Hit Chance for Spells")
            else:
                f_suf.append(f"+{int(t['res'])}% to Fire Resistance")
                f_suf.append(f"{min(27, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate")
        if sa:
            f_runes = _pick_armour_runes(
                "Focus", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name,
                is_ele_spell=is_ele_spell, stat_axis=sa,
            )
        elif is_ci_profile and rune_tier == "soul_core":
            # Atmohua's Soul Core of Retreat (focus, limit=1): 30% increased Energy Shield from Equipped Body Armour!
            f_runes = ["Atmohua's Soul Core of Retreat"]
        elif is_command_minion and rune_tier in ("greater", "soul_core"):
            # Owl Idol (focus): 12% increased Cooldown Recovery Rate for Djinn Command skills!
            f_runes = ["Owl Idol"]
        elif rune_tier == "soul_core" and tier_name == "endgame":
            f_runes = []
        elif rune_tier in ("greater", "soul_core"):
            f_runes = []
        elif rune_tier == "basic":
            f_runes = []
        else:
            f_runes = []
        w2_raw = _make_raw_item("Engine Focus", f_base, _flatten_affixes(f_pre, f_suf), quality=q, runes=f_runes, implicits=f_imps)
    elif weapon_type not in TWO_HAND_WEAPON_TYPES or eff_gb_shield:
        # Shield: strict 3P/3S, defense mods strictly match the chosen Shield base's real armour/evasion/ES tags!
        # A tower shield disables Parry even when the sword grants the skill.
        parry_bases = None
        if game_data.gem_has_skill_type(main_gem, "SkillConsumesFrenzyChargesOnUse"):
            parry_bases = tuple(
                b["name"] for b in sorted(
                    game_data.bases_by_type.get("Shield", []),
                    key=lambda base: int(base.get("reqLevel", 1)), reverse=True,
                )
                if "Grants Skill: Parry" in (b.get("implicit") or "")
            )
        s_base = pick_base(game_data, "Shield", max_lvl, prefer_defense=arm_pref, prefer_names=parry_bases)
        s_imps = _resolve_base_implicits(game_data, s_base, tier_name, base_type="Shield")
        s_kind = _base_defense_kind(game_data, s_base, "Shield")
        if is_ci_profile:
            s_pre = [
                *_armour_defence_prefixes("shield", s_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc),
                f"{_clamp_int(30 * sc, 15, 30)}% increased Block chance",
            ]
        else:
            s_pre = [
                f"+{_clamp_int(178 * sc, 30, 189)} to maximum Life",
                *_armour_defence_prefixes("shield", s_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc),
            ]
        s_suf = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Cold Resistance",
            f"+{int(t['res'])}% to Lightning Resistance",
        ]
        s_runes = _pick_armour_runes(
            "Shield", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name,
            use_armour_to_ele_rune=(def_profile == "life_armour"),
            stat_axis=sa,
        )
        w2_raw = _make_raw_item("Engine Shield", s_base, _flatten_affixes(s_pre, s_suf), quality=q, runes=s_runes, implicits=s_imps)
    if w2_raw is not None:
        items.append({"slot": "Weapon 2", "raw": w2_raw})
        items.append({"slot": "Weapon 2 Swap", "raw": w2_raw})

    # 3. Body Armour (strict <=3P / <=3S; Smith of Kitava uses Rarity: NORMAL Q20 2-socket chest!)
    use_armour_ele_gear = (is_shield_skill or eff_gb_shield or is_bear_armour) and (def_profile == "life_armour")
    body_pref_names = (
        ("Vile Robe", "Feathered Raiment", "Flowing Raiment") if (def_profile == "ci_es" and arm_pref == "es")
        else (("Sleek Jacket", "Primal Markings", "Austere Garb", "Falconer's Jacket") if (def_profile in ("evasion_es", "ci_evasion_es") and arm_pref == "ev_es") else None)
    )
    body_base = pick_base(
        game_data, "Body Armour", max_lvl,
        prefer_defense="armour" if is_smith_masterwork else arm_pref,
        prefer_names=None if is_smith_masterwork else body_pref_names,
    )
    body_imps = _resolve_base_implicits(game_data, body_base, tier_name, base_type="Body Armour")
    ev_es_iron = "Perfect Iron Rune" if (rune_tier == "soul_core" and tier_name == "endgame") else "Greater Iron Rune"
    body_runes = (
        _pick_armour_runes("Body Armour", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name, is_ele_spell=is_ele_spell, stat_axis=sa)
        if (sa or is_ci_profile)
        else (
            [ev_es_iron, ev_es_iron]
            if ((is_hollow_palm or is_invoker_grace or def_profile == "evasion_es") and rune_tier in ("greater", "soul_core"))
            else (
                ["Iron Rune", "Iron Rune"]
                if (def_profile == "evasion_es" and rune_tier == "basic")
                else _pick_armour_runes(
                    "Body Armour", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name,
                    is_ele_spell=is_ele_spell, use_armour_to_ele_rune=use_armour_ele_gear,
                )
            )
        )
    )
    if is_smith_masterwork:
        sm_runes = list(body_runes)
        if rune_tier == "soul_core" and tier_name == "endgame" and "Tecrod's Gaze" not in sm_runes:
            # Exceptional 3-socket Normal Body Armour for Smith's Masterwork: +1.5% Life Regen/s via Tecrod's Gaze (limit=1)
            sm_runes.append("Tecrod's Gaze")
        items.append({
            "slot": "Body Armour",
            "raw": _make_raw_item("Engine Chest", body_base, [], quality=q, runes=sm_runes, implicits=body_imps, rarity="NORMAL"),
        })
    else:
        body_kind = _base_defense_kind(game_data, body_base, "Body Armour")
        body_pre: list[str | tuple[str, ...]] = []
        if def_profile == "ci_es":
            # Pure CI ES Body (Vile Robe, ZERO Life!): Triple-ES (Flat + % + Hybrid Divine <=+30/+42%) or Flat+%%+Spirit for Minions/Meta
            if (is_minion or is_meta_trigger) and int(t["spirit"]) > 0:
                body_pre.extend(_armour_defence_prefixes("body", body_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc))
                body_pre.append(f"+{min(cap_spirit_body, int(t['spirit']))} to Spirit")
            elif body_kind == "int":
                es_b_cap = int(mc.get("flat_es_body", 96))
                es_flat = _clamp_int(es_b_cap * 0.94 * sc, 12, es_b_cap) + _clamp_int(28 * sc, 6, 30)
                es_pct = _clamp_int(int(t["def_pct"]), 20, int(mc.get("armour_def_pct_body", 110))) + _clamp_int(40 * sc, 12, 42)
                body_pre.extend([f"+{es_flat} to maximum Energy Shield", f"{es_pct}% increased Energy Shield"])
            else:
                body_pre.extend(_armour_defence_prefixes("body", body_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc))
        elif def_profile == "ci_evasion_es":
            # Pure CI EV/ES Body (Sleek Jacket, ZERO Life!): Triple EV/ES (Flat EV/ES + % EV/ES + Hybrid Stalker's <=+50 EV/+15 ES/+42%)
            if body_kind == "dex_int":
                dex_int_tiers = [(8, 6), (28, 12), (54, 18), (72, 23), (86, 27), (108, 33), (132, 40), (154, 46)]
                ev_b, es_b = dex_int_tiers[_clamp_int(7 * sc, 0, 7)]
                ev_v = ev_b + _clamp_int(48 * sc, 10, 50)
                es_v = es_b + _clamp_int(14 * sc, 4, 15)
                pct_v = _clamp_int(int(t["def_pct"]), 20, int(mc.get("armour_def_pct_body", 110))) + _clamp_int(40 * sc, 12, 42)
                body_pre.append((f"+{ev_v} to Evasion Rating", f"+{es_v} to maximum Energy Shield"))
                body_pre.append(f"{pct_v}% increased Evasion and Energy Shield")
            else:
                body_pre.extend(_armour_defence_prefixes("body", body_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc))
        elif is_hollow_palm or is_invoker_grace:
            # Strictly 2 ModItem Prefixes (3 stat lines: +EV, +ES, % EV/ES) — NO +Life or +Spirit!
            body_pre.extend(_armour_defence_prefixes("body", body_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc))
        elif def_profile in ("es_hybrid", "evasion_es"):
            body_pre.extend(_armour_defence_prefixes("body", body_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc))
            if int(t["spirit"]) > 0:
                body_pre.append(f"+{min(cap_spirit_body, int(t['spirit']))} to Spirit")
            else:
                body_pre.append(f"+{_clamp_int(185 * sc, 35, 214)} to maximum Life")
        else:
            body_pre.append(f"+{_clamp_int(185 * sc, 35, 214)} to maximum Life")
            if int(t["spirit"]) > 0 and (is_minion or is_meta_trigger or is_spell):
                body_pre.extend(_armour_defence_prefixes("body", body_kind, sc, int(t["def_pct"]), include_flat=False, mod_caps=mc))
                body_pre.append(f"+{min(cap_spirit_body, int(t['spirit']))} to Spirit")
            else:
                body_pre.extend(_armour_defence_prefixes("body", body_kind, sc, int(t["def_pct"]), include_flat=True, mod_caps=mc))
        if sa:
            if sa == "dex_stack" and body_kind in ("dex", "dex_int", "str_dex"):
                body_suf: list[str | tuple[str, ...]] = [
                    f"+{int(t['res'])}% to Cold Resistance",
                    f"+{int(t['res'])}% to Lightning Resistance",
                    f"+{sa_attr_std} to Dexterity",
                ]
            elif sa in ("int_stack", "mana_stack") and body_kind in ("int", "dex_int", "str_int"):
                body_suf = [
                    f"+{int(t['res'])}% to Cold Resistance",
                    f"+{int(t['res'])}% to Lightning Resistance",
                    f"+{sa_attr_std} to Intelligence",
                ]
            else:
                body_suf = [
                    f"+{int(t['res'])}% to Fire Resistance",
                    f"+{int(t['res'])}% to Cold Resistance",
                    f"+{int(t['res'])}% to Lightning Resistance",
                ]
        elif def_profile in ("evasion_es", "ci_evasion_es") and body_kind in ("dex", "dex_int", "str_dex"):
            body_suf = [
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{int(t['res'])}% to Lightning Resistance",
                f"Gain Deflection Rating equal to {min(25, int(t['deflect_pct']))}% of Evasion Rating",
            ]
        elif use_armour_ele_gear and body_kind in ("str", "str_dex", "str_int"):
            # Shield Wall / Fortifying Cry / Giant's Blood / Rampage Ele Max Hit unlock: ModItem.lua ArmourAppliesToElementalDamage6 (Body <=50%)!
            body_suf = [
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{int(t['res'])}% to Lightning Resistance",
                f"+{_clamp_int(48 * sc, 26, 50)}% of Armour also applies to Elemental Damage",
            ]
        else:
            body_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{int(t['res'])}% to Lightning Resistance",
            ]
        items.append({
            "slot": "Body Armour",
            "raw": _make_raw_item("Engine Chest", body_base, _flatten_affixes(body_pre, body_suf), quality=q, runes=body_runes, implicits=body_imps),
        })

    # 4. Helmet (strict 3P / 3S; evasion_es & CI use pure-ES Ancestral Tiara for max ES / Subterfuge Mask!)
    use_pure_es_helm = (
        def_profile in ("evasion_es", "ci_es", "ci_evasion_es")
        and (not sa or sa in ("int_stack", "mana_stack") or def_profile == "ci_es")
    )
    helm_pref = "es" if use_pure_es_helm else arm_pref
    helm_pref_names = ("Ancestral Tiara", "Kamasan Tiara", "Sorcerous Tiara") if use_pure_es_helm else None
    helm_base = pick_base(game_data, "Helmet", max_lvl, prefer_defense=helm_pref, prefer_names=helm_pref_names)
    helm_imps = _resolve_base_implicits(game_data, helm_base, tier_name, base_type="Helmet")
    helm_kind = _base_defense_kind(game_data, helm_base, "Helmet")
    if sa == "mana_stack":
        # Mana Stacker Helmet: Legal T1 +to maximum Mana (<=149) + Flat/%% Defences = strict 3P!
        helm_pre: list[str | tuple[str, ...]] = [
            f"+{_clamp_int(145 * sc, 28, 149)} to maximum Mana",
            *_armour_defence_prefixes("helmet", helm_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc),
        ]
    elif def_profile in ("evasion_es", "ci_es", "ci_evasion_es") and helm_kind == "int":
        # Pure-ES Ancestral Tiara (feeds Subterfuge Mask -> +900 base Evasion & 450+ ES!): Flat ES + (% ES + Hybrid Angel's <=42%) + Hybrid Mana (<=39) = 3P!
        es_h_cap = int(mc.get("flat_es_helm", 73))
        h_es = _clamp_int(es_h_cap * 0.94 * sc, 10, es_h_cap)
        h_pct = _clamp_int(int(t["def_pct_small"]), 18, int(mc.get("armour_def_pct_slot", 100))) + _clamp_int(40 * sc, 12, 42)
        h_mana = _clamp_int(36 * sc, 10, 39)
        helm_pre = [
            f"+{h_es} to maximum Energy Shield",
            f"{h_pct}% increased Energy Shield",
            f"+{h_mana} to maximum Mana",
        ]
    elif is_hollow_palm or is_invoker_grace or is_ci_profile:
        helm_pre = _armour_defence_prefixes("helmet", helm_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc)
    else:
        helm_pre = [
            f"+{_clamp_int(158 * sc, 30, 174)} to maximum Life",
            *_armour_defence_prefixes("helmet", helm_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc),
        ]
    if sa:
        helm_suf: list[str | tuple[str, ...]] = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Cold Resistance",
        ]
        if sa == "str_stack" and helm_kind in ("str", "str_dex", "str_int"):
            helm_suf.append(f"+{sa_attr_std} to Strength")
        elif sa == "dex_stack" and helm_kind in ("dex", "dex_int", "str_dex"):
            helm_suf.append(f"+{sa_attr_std} to Dexterity")
        elif sa in ("int_stack", "mana_stack"):
            helm_suf.append(f"+{sa_attr_high} to Intelligence")
        elif int(t["global_crit"]) > 0 and allow_crit_mods:
            helm_suf.append(f"{min(cap_helmet_crit, int(t['global_crit']))}% increased Critical Hit Chance")
        else:
            helm_suf.append(f"+{sa_attr_high} to Intelligence")
    elif eff_gb_shield and def_profile == "life_armour":
        # Tower Shield provides +3x Ele Res; convert 1 surplus res on Helm/Gloves to +Strength to meet Giant's Blood 3x weapon STR req!
        helm_suf = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{min(cap_single_attr_std, int(t['attr']))} to Strength",
        ]
        if is_minion and tier_name in ("mid", "endgame"):
            helm_suf.append("+2 to Level of all Minion Skills")
        elif is_minion and tier_name in ("ssf", "starter"):
            helm_suf.append("+1 to Level of all Minion Skills")
        elif is_shield_skill and helm_kind in ("str", "str_dex", "str_int"):
            helm_suf.append(f"+{_clamp_int(42 * sc, 20, 43)}% of Armour also applies to Elemental Damage")
        elif int(t["global_crit"]) > 0 and allow_crit_mods:
            helm_suf.append(f"{min(cap_helmet_crit, int(t['global_crit']))}% increased Critical Hit Chance")
        elif int(t["chaos_res"]) > 0 and not is_ci_profile:
            helm_suf.append(f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance")
        else:
            helm_suf.append(f"+{min(cap_single_attr_high, int(t['attr']) + (2 if tier_name == 'endgame' else 0))} to Intelligence")
    else:
        helm_suf = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to {'Lightning' if def_profile in ('evasion_es', 'ci_evasion_es') else 'Cold'} Resistance",
        ]
        if is_minion and tier_name in ("mid", "endgame"):
            helm_suf.append("+2 to Level of all Minion Skills")
        elif is_minion and tier_name in ("ssf", "starter"):
            helm_suf.append("+1 to Level of all Minion Skills")
        elif is_shield_skill and helm_kind in ("str", "str_dex", "str_int"):
            # Shield Wall Ele Max Hit: ModItem.lua ArmourAppliesToElementalDamage5 (Helmet <=43%)
            helm_suf.append(f"+{_clamp_int(42 * sc, 20, 43)}% of Armour also applies to Elemental Damage")
        elif int(t["global_crit"]) > 0 and allow_crit_mods:
            helm_suf.append(f"{min(cap_helmet_crit, int(t['global_crit']))}% increased Critical Hit Chance")
        elif int(t["chaos_res"]) > 0 and not is_ci_profile:
            helm_suf.append(f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance")
        else:
            helm_suf.append(f"+{min(cap_single_attr_high, int(t['attr']) + (2 if tier_name == 'endgame' else 0))} to Intelligence")
    helm_runes = (
        _pick_armour_runes("Helmet", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name, is_ele_spell=is_ele_spell, stat_axis=sa)
        if (sa or is_ci_profile)
        else (
            ["Idol of Eeshta"]
            if (is_ele_spell and rune_tier == "soul_core")
            else (
                [ev_es_iron]
                if ((is_hollow_palm or def_profile == "evasion_es") and rune_tier in ("greater", "soul_core"))
                else (
                    ["Iron Rune"]
                    if (def_profile == "evasion_es" and rune_tier == "basic")
                    else _pick_armour_runes("Helmet", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name, is_ele_spell=is_ele_spell)
                )
            )
        )
    )
    items.append({
        "slot": "Helmet",
        "raw": _make_raw_item("Engine Helm", helm_base, _flatten_affixes(helm_pre, helm_suf), quality=q, runes=helm_runes, implicits=helm_imps),
    })

    # 5. Gloves (strict 3P / 3S; NO unrollable Bleed/Poison/Ignite mods!)
    gloves_pref_names = (
        ("Sirenscale Gloves", "Vaal Gloves", "Opulent Gloves") if (def_profile == "ci_es" and arm_pref == "es")
        else (("Secured Wraps", "Vaal Wraps", "Elegant Wraps") if (def_profile == "ci_evasion_es" and arm_pref == "ev_es") else None)
    )
    gloves_base = pick_base(game_data, "Gloves", max_lvl, prefer_defense=arm_pref, prefer_names=gloves_pref_names)
    gloves_imps = _resolve_base_implicits(game_data, gloves_base, tier_name, base_type="Gloves")
    gloves_kind = _base_defense_kind(game_data, gloves_base, "Gloves")
    gloves_pre: list[str | tuple[str, ...]] = []
    if sa == "mana_stack":
        # Mana Stacker Gloves: Legal T1 +to maximum Mana (<=124) + 2P = strict 3P!
        gloves_pre.append(f"+{_clamp_int(120 * sc, 24, 124)} to maximum Mana")
        if not is_spell and not is_minion:
            if off_profile == "elemental_hit":
                gl_lo, gl_hi = _attack_flat_ele_range("Lightning", t)
                gloves_pre.append(f"Adds {gl_lo} to {gl_hi} Lightning Damage to Attacks")
            else:
                g_lo, g_hi = _attack_flat_phys_range(t)
                gloves_pre.append(f"Adds {g_lo} to {g_hi} Physical Damage to Attacks")
            gloves_pre.extend(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=False, mod_caps=mc))
        else:
            gloves_pre.extend(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc))
    elif is_ci_profile:
        # CI Gloves: ZERO Life! Spells/Minions get Flat ES + % ES + Mana; Attacks get Flat EV/ES + 2x Flat Attack Damage (or Flat + % + Flat Phys)
        if not is_spell and not is_minion:
            gloves_pre.append(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc)[0])
            if off_profile == "elemental_hit":
                gl_lo, gl_hi = _attack_flat_ele_range("Lightning", t)
                gf_lo, gf_hi = _attack_flat_ele_range("Fire", t)
                gloves_pre.append(f"Adds {gl_lo} to {gl_hi} Lightning Damage to Attacks")
                gloves_pre.append(f"Adds {gf_lo} to {gf_hi} Fire Damage to Attacks")
            else:
                g_lo, g_hi = _attack_flat_phys_range(t)
                gloves_pre.append(f"Adds {g_lo} to {g_hi} Physical Damage to Attacks")
                gloves_pre.extend(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=False, mod_caps=mc))
        else:
            gloves_pre.extend(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc))
            gloves_pre.append(f"+{_clamp_int(118 * sc, 22, 124)} to maximum Mana")
    elif is_hollow_palm:
        # 2 ModItem Prefixes (3 stat lines: Hybrid +EV/+ES + Flat Dmg to Attacks)
        gloves_pre.append(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc)[0])
        if off_profile == "elemental_hit":
            gl_lo, gl_hi = _attack_flat_ele_range("Lightning", t)
            gloves_pre.append(f"Adds {gl_lo} to {gl_hi} Lightning Damage to Attacks")
        else:
            g_lo, g_hi = _attack_flat_phys_range(t)
            gloves_pre.append(f"Adds {g_lo} to {g_hi} Physical Damage to Attacks")
    elif not is_spell and not is_minion and off_profile == "elemental_hit":
        # Tri-Elemental Attack Gloves: +Life + Flat Lightning + Flat Fire to Attacks = 3P
        gl_lo, gl_hi = _attack_flat_ele_range("Lightning", t)
        gf_lo, gf_hi = _attack_flat_ele_range("Fire", t)
        gloves_pre.append(f"+{_clamp_int(138 * sc, 28, 149)} to maximum Life")
        gloves_pre.append(f"Adds {gl_lo} to {gl_hi} Lightning Damage to Attacks")
        gloves_pre.append(f"Adds {gf_lo} to {gf_hi} Fire Damage to Attacks")
    elif not is_spell and not is_minion:
        g_lo, g_hi = _attack_flat_phys_range(t)
        gloves_pre.append(f"+{_clamp_int(138 * sc, 28, 149)} to maximum Life")
        gloves_pre.append(f"Adds {g_lo} to {g_hi} Physical Damage to Attacks")
        if asc_low == "amazon":
            gloves_pre.append(f"+{_clamp_int(480 * sc, 90, 550)} to Accuracy Rating")
        elif element in ("Lightning", "Cold", "Fire") and off_profile not in ("bleed", "poison"):
            g_elo, g_ehi = _attack_flat_ele_range(element, t)
            gloves_pre.append(f"Adds {g_elo} to {g_ehi} {element} Damage to Attacks")
        else:
            gloves_pre.extend(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=False, mod_caps=mc))
    else:
        gloves_pre.append(f"+{_clamp_int(138 * sc, 28, 149)} to maximum Life")
        gloves_pre.extend(_armour_defence_prefixes("gloves", gloves_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc))

    if sa:
        if sa == "str_stack":
            gloves_suf: list[str | tuple[str, ...]] = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"{_clamp_int(16 * sc, 5, 16)}% increased Attack Speed" if (not is_spell and not is_minion) else f"+{int(t['res'])}% to Cold Resistance",
                f"+{sa_attr_std} to Strength" if gloves_kind in ("str", "str_dex", "str_int") else f"+{int(t['res'])}% to Cold Resistance",
            ]
        elif sa == "dex_stack":
            gloves_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"{_clamp_int(16 * sc, 5, 16)}% increased Attack Speed" if (not is_spell and not is_minion) else f"+{int(t['res'])}% to Fire Resistance",
                f"+{sa_attr_high} to Dexterity",
            ]
        else:
            # int_stack / mana_stack
            g_mid = (
                f"{_clamp_int(16 * sc, 5, 16)}% increased Attack Speed"
                if (not is_spell and not is_minion)
                else (
                    (
                        f"{min(34, max(12, int(t['global_crit']) or int(t['crit_dmg'])))}% increased Critical Hit Chance"
                        if is_1_0
                        else f"{min(34, int(t['crit_dmg']))}% increased Critical Damage Bonus"
                    )
                    if (is_spell and off_profile == "hit_crit" and int(t["crit_dmg"]) > 0)
                    else f"+{int(t['res'])}% to Cold Resistance"
                )
            )
            gloves_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                g_mid,
                f"+{sa_attr_std} to Intelligence" if gloves_kind in ("int", "dex_int", "str_int") else f"+{int(t['res'])}% to Cold Resistance",
            ]
    else:
        if eff_gb_shield and def_profile == "life_armour":
            gloves_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"+{min(cap_single_attr_std, int(t['attr']))} to Strength",
            ]
        elif def_profile == "ci_evasion_es":
            # Balances Fire/Cold/Lightning across CI EV/ES (Body+Helm+Boots already carry Lightning!)
            gloves_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{int(t['res'])}% to Cold Resistance",
            ]
        else:
            gloves_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"+{int(t['res'])}% to Cold Resistance",
            ]
        if not is_spell and not is_minion:
            if allow_crit_mods and int(t["crit_dmg"]) > 0 and is_hollow_palm:
                gloves_suf.append(
                    f"{min(34, max(12, int(t['global_crit']) or int(t['crit_dmg'])))}% increased Critical Hit Chance"
                    if is_1_0
                    else f"{min(34, int(t['crit_dmg']))}% increased Critical Damage Bonus"
                )
            elif "melee" in main_gem.tags and max_lvl >= 41 and tier_name in ("mid", "endgame", "endgame_ssf"):
                # ModItem.lua GlobalMeleeSkillGemLevel2 (Suffix, ilvl 41+, gloves): +2 to Level of all Melee Skills!
                gloves_suf.append("+2 to Level of all Melee Skills")
            else:
                gloves_suf.append(f"{_clamp_int(16 * sc, 5, 16)}% increased Attack Speed")
        elif is_spell and off_profile == "hit_crit" and int(t["crit_dmg"]) > 0:
            gloves_suf.append(
                f"{min(34, max(12, int(t['global_crit']) or int(t['crit_dmg'])))}% increased Critical Hit Chance"
                if is_1_0
                else f"{min(34, int(t['crit_dmg']))}% increased Critical Damage Bonus"
            )
        elif int(t["chaos_res"]) > 0 and not is_ci_profile:
            gloves_suf.append(f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance")
        elif is_ci_profile:
            gloves_suf.append(f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence")
        else:
            gloves_suf.append(f"+{min(cap_single_attr_high, int(t['attr']) + (2 if tier_name == 'endgame' else 0))} to Dexterity")
    gloves_runes = (
        _pick_armour_runes("Gloves", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name, is_ele_spell=is_ele_spell, stat_axis=sa)
        if sa
        else (
            ["Greater Iron Rune"]
            if (is_hollow_palm and not is_ci_profile and rune_tier in ("greater", "soul_core"))
            else _pick_armour_runes("Gloves", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name, is_ele_spell=is_ele_spell)
        )
    )
    items.append({
        "slot": "Gloves",
        "raw": _make_raw_item("Engine Gloves", gloves_base, _flatten_affixes(gloves_pre, gloves_suf), quality=q, runes=gloves_runes, implicits=gloves_imps),
    })

    # 6. Boots (strict 3P / 3S; NO disabled % faster start of ES Recharge!)
    boots_pref_names = (
        ("Sekhema Sandals", "Sandsworn Sandals", "Luxurious Slippers") if (def_profile == "ci_es" and arm_pref == "es")
        else (("Daggerfoot Shoes", "Quickslip Shoes", "Charmed Shoes") if (def_profile == "ci_evasion_es" and arm_pref == "ev_es") else None)
    )
    boots_base = pick_base(game_data, "Boots", max_lvl, prefer_defense=arm_pref, prefer_names=boots_pref_names)
    boots_imps = _resolve_base_implicits(game_data, boots_base, tier_name, base_type="Boots")
    boots_kind = _base_defense_kind(game_data, boots_base, "Boots")
    boots_pre: list[str | tuple[str, ...]] = [f"{min(35, int(t['ms']))}% increased Movement Speed"]
    if sa == "mana_stack":
        # Mana Stacker Boots: Move Speed + Legal T1 +to maximum Mana (<=124) + % Def = strict 3P!
        boots_pre.append(f"+{_clamp_int(120 * sc, 24, 124)} to maximum Mana")
        boots_pre.extend(_armour_defence_prefixes("boots", boots_kind, sc, int(t["def_pct_small"]), include_flat=False, mod_caps=mc))
    elif is_ci_profile:
        # CI Boots: Movement Speed + Flat ES/EV+ES + % ES/EV+ES = 3P (ZERO Life!)
        boots_pre.extend(_armour_defence_prefixes("boots", boots_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc))
    elif is_hollow_palm:
        # Strictly 2 ModItem Prefixes (3 stat lines: Move Speed + Hybrid (+EV, +ES))
        boots_pre.append(_armour_defence_prefixes("boots", boots_kind, sc, int(t["def_pct_small"]), include_flat=True, mod_caps=mc)[0])
    else:
        boots_pre.append(f"+{_clamp_int(138 * sc, 28, 149)} to maximum Life")
        boots_pre.extend(_armour_defence_prefixes("boots", boots_kind, sc, int(t["def_pct_small"]), include_flat=False, mod_caps=mc))

    if sa:
        boots_suf: list[str | tuple[str, ...]] = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Lightning Resistance",
        ]
        if sa == "str_stack" and boots_kind in ("str", "str_dex", "str_int"):
            boots_suf.append(f"+{sa_attr_std} to Strength")
        elif sa == "dex_stack" and boots_kind in ("dex", "dex_int", "str_dex"):
            boots_suf.append(f"+{sa_attr_std} to Dexterity")
        elif sa in ("int_stack", "mana_stack") and boots_kind in ("int", "dex_int", "str_int"):
            boots_suf.append(f"+{sa_attr_std} to Intelligence")
        elif def_profile in ("ci_es", "es_hybrid"):
            boots_suf.append(f"{min(19, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate")
        else:
            boots_suf.append(f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance" if int(t["chaos_res"]) > 0 else f"{min(23, int(t['life_regen']))} Life Regeneration per second")
    elif is_shield_skill and boots_kind in ("str", "str_dex", "str_int"):
        # Shield Wall / Fortifying Cry Boots: Lightning Res + Chaos Res + Armour applies to Elemental Damage (<=43%)
        boots_suf = [
            f"+{int(t['res'])}% to Lightning Resistance",
            f"+{_clamp_int(42 * sc, 20, 43)}% of Armour also applies to Elemental Damage",
            (
                f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance"
                if int(t["chaos_res"]) > 0
                else f"+{int(t['res'])}% to Fire Resistance"
            ),
        ]
    elif use_armour_ele_gear and boots_kind in ("str", "str_dex", "str_int"):
        # Giant's Blood / Rampage Titan Boots: Fire + Lightning Res + Armour applies to Elemental Damage (<=43%)!
        boots_suf = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Lightning Resistance",
            f"+{_clamp_int(42 * sc, 20, 43)}% of Armour also applies to Elemental Damage",
        ]
    else:
        boots_suf = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Lightning Resistance",
        ]
        if def_profile in ("life_evasion", "evasion_es", "ci_evasion_es") or is_hollow_palm or (is_invoker_grace and def_profile != "ci_es"):
            boots_suf.append(f"Gain Deflection Rating equal to {min(23, int(t['deflect_pct']))}% of Evasion Rating")
        elif def_profile in ("ci_es", "es_hybrid"):
            boots_suf.append(f"{min(19, int(t['es_recharge_rate']))}% increased Energy Shield Recharge Rate")
        elif int(t["chaos_res"]) > 0:
            boots_suf.append(f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance")
        else:
            boots_suf.append(f"{min(23, int(t['life_regen']))} Life Regeneration per second")
    boots_runes = (
        _pick_armour_runes("Boots", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name, stat_axis=sa)
        if sa
        else (
            ["Greater Iron Rune"]
            if (is_hollow_palm and not is_ci_profile and rune_tier in ("greater", "soul_core"))
            else (
                ["Farrul's Rune of the Chase"]
                if (is_shield_skill and def_profile == "life_armour" and rune_tier == "soul_core" and tier_name == "endgame")
                else _pick_armour_runes("Boots", def_profile, rune_tier, offense_profile=off_profile, tier_name=tier_name)
            )
        )
    )
    items.append({
        "slot": "Boots",
        "raw": _make_raw_item("Engine Boots", boots_base, _flatten_affixes(boots_pre, boots_suf), quality=q, runes=boots_runes, implicits=boots_imps),
    })

    # 7. Amulet (strict 3P / 3S; standard base + real Implicits + Liquid Emotion Anoint + Adaptive/Neural Catalyst!)
    if sa == "str_stack":
        amu_pref = ("Stellar Amulet", "Amber Amulet", "Pearlescent Amulet", "Solar Amulet")
    elif sa == "dex_stack":
        amu_pref = ("Stellar Amulet", "Jade Amulet", "Pearlescent Amulet", "Solar Amulet")
    elif sa == "int_stack":
        amu_pref = ("Stellar Amulet", "Lapis Amulet", "Pearlescent Amulet", "Solar Amulet")
    elif sa == "mana_stack":
        amu_pref = ("Azure Amulet", "Solar Amulet", "Stellar Amulet", "Pearlescent Amulet")
    else:
        amu_pref = (
            ("Solar Amulet", "Pearlescent Amulet", "Stellar Amulet", "Bloodstone Amulet")
            if (is_minion or is_spell or is_meta_trigger or def_profile in ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es"))
            else ("Pearlescent Amulet", "Stellar Amulet", "Solar Amulet", "Bloodstone Amulet")
        )
    amu_base = pick_base(game_data, "Amulet", max_lvl, prefer_names=amu_pref)
    amu_imps = _resolve_base_implicits(game_data, amu_base, tier_name, base_type="Amulet")
    if sa == "mana_stack":
        # Mana Stacker Amulet: Legal T1 +to maximum Mana (<=189) + % increased maximum Mana (<=8%) + Spirit/ES = 3P!
        amu_pre: list[str | tuple[str, ...]] = [
            f"+{_clamp_int(184 * sc, 35, 189)} to maximum Mana",
            f"{_clamp_int(8 * sc, 4, 8)}% increased maximum Mana",
            (
                f"+{_clamp_int(cap_spirit_amulet * 0.96 * sc, min(30, cap_spirit_amulet), cap_spirit_amulet)} to Spirit"
                if int(t["spirit"]) > 0
                else f"+{_clamp_int(84 * sc, 18, 89)} to maximum Energy Shield"
            ),
        ]
    elif is_ci_profile:
        # CI Amulet: ZERO Life! Flat ES + Spirit (or Mana) + % inc max ES (up to 50%!) = 3P!
        amu_pre = [
            f"+{_clamp_int(84 * sc, 18, 89)} to maximum Energy Shield",
            (
                f"+{_clamp_int(cap_spirit_amulet * 0.96 * sc, min(30, cap_spirit_amulet), cap_spirit_amulet)} to Spirit"
                if int(t["spirit"]) > 0
                else f"+{_clamp_int(155 * sc, 25, 164)} to maximum Mana"
            ),
            f"{_clamp_int(48 * sc, 15, 50)}% increased maximum Energy Shield",
        ]
    else:
        amu_pre = [
            f"+{_clamp_int(138 * sc, 30, 149)} to maximum Life",
        ]
        if int(t["spirit"]) > 0:
            amu_pre.append(f"+{_clamp_int(cap_spirit_amulet * 0.96 * sc, min(30, cap_spirit_amulet), cap_spirit_amulet)} to Spirit")
        else:
            amu_pre.append(f"+{_clamp_int(76 * sc, 15, 89)} to maximum Energy Shield")
        if is_spell:
            amu_pre.append(f"{_clamp_int(28 * sc, 8, 30)}% increased Spell Damage")
        elif def_profile in ("es_hybrid", "evasion_es"):
            amu_pre.append(f"{_clamp_int(46 * sc, 15, 50)}% increased maximum Energy Shield")
        elif def_profile == "life_evasion":
            amu_pre.append(f"{_clamp_int(46 * sc, 15, 50)}% increased Evasion Rating")
        else:
            amu_pre.append(f"{_clamp_int(46 * sc, 15, 50)}% increased Armour")

    amu_suf: list[str | tuple[str, ...]] = [
        f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate"
        if sa == "mana_stack"
        else f"+{min(cap_all_attr_amulet, int(t['all_attr_amulet']))} to all Attributes",
    ]
    amu_high_lvl = max(1, cap_amulet_skill_lvl)
    if is_minion and tier_name in ("mid", "endgame"):
        amu_suf.append(f"+{amu_high_lvl} to Level of all Minion Skills")
    elif is_minion and tier_name in ("ssf", "starter", "super_budget"):
        amu_suf.append("+1 to Level of all Minion Skills")
    elif tier_name in ("mid", "endgame"):
        amu_suf.append(
            f"+{amu_high_lvl} to Level of all Spell Skills" if is_spell
            else f"+{min(3, amu_high_lvl)} to Level of all Trap Skills" if is_trap_weapon
            else f"+{amu_high_lvl} to Level of all Projectile Skills" if is_proj_weapon
            else (f"+{amu_high_lvl} to Level of all Melee Skills" if is_melee_gem else f"+{int(t['res'])}% to Fire Resistance")
        )
    elif tier_name in ("ssf", "starter", "super_budget"):
        amu_suf.append(
            "+1 to Level of all Spell Skills" if is_spell
            else "+1 to Level of all Trap Skills" if is_trap_weapon
            else "+1 to Level of all Projectile Skills" if is_proj_weapon
            else ("+1 to Level of all Melee Skills" if is_melee_gem else f"+{int(t['res'])}% to Fire Resistance")
        )
    else:
        amu_suf.append(f"+{int(t['res'])}% to Fire Resistance")

    if sa == "str_stack":
        amu_suf.append(f"+{sa_attr_std} to Strength")
    elif sa == "dex_stack":
        amu_suf.append(f"+{sa_attr_std} to Dexterity")
    elif sa in ("int_stack", "mana_stack"):
        amu_suf.append(f"+{sa_attr_std} to Intelligence")
    elif is_command_minion and tier_name in ("mid", "endgame"):
        # Desecrated Amulet suffix (ModVeiled.lua): Minions have (12-20)% increased Cooldown Recovery Rate!
        amu_suf.append(f"Minions have {_clamp_int(20 * sc, 12, 20)}% increased Cooldown Recovery Rate")
    elif int(t["crit_dmg"]) > 0 and allow_crit_mods:
        amu_suf.append(f"{_clamp_int(37 * sc, 12, 39)}% increased Critical Damage Bonus")
    else:
        amu_suf.append(f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate")

    anoint_notable = (
        _pick_anoint_notable(
            game_data,
            main_gem,
            weapon_type,
            def_profile,
            off_profile,
            tier_name=tier_name,
            excluded_notables=excluded_notables,
            stat_axis=sa,
        )
        if t.get("use_anoint")
        else ""
    )
    amu_enchants = [f"Allocates {anoint_notable}"] if anoint_notable else []
    amu_cat = ("Neural" if sa == "mana_stack" else "Adaptive") if cat_q > 0 else None
    items.append({
        "slot": "Amulet",
        "raw": _make_raw_item(
            "Engine Amulet", amu_base, _flatten_affixes(amu_pre, amu_suf), quality=0,
            enchants=amu_enchants, implicits=amu_imps,
            catalyst=amu_cat, catalyst_quality=cat_q,
        ),
    })

    # 8. Belt (strict <=3P / <=3S; standard Belt with real Charm Slots implicit!)
    belt_base = pick_base(game_data, "Belt", max_lvl, prefer_names=("Fine Belt", "Utility Belt", "Heavy Belt", "Double Belt", "Mail Belt", "Plate Belt", "Wide Belt", "Rawhide Belt"))
    belt_imps = _resolve_base_implicits(game_data, belt_base, tier_name, base_type="Belt")
    if sa == "mana_stack":
        belt_pre: list[str | tuple[str, ...]] = [
            f"+{_clamp_int(122 * sc, 25, 124)} to maximum Mana",
            f"{_clamp_int(38 * sc, 10, 42)}% increased Flask Mana Recovery rate",
        ]
        if not is_ci_profile:
            belt_pre.append(f"+{_clamp_int(162 * sc, 30, 174)} to maximum Life")
        belt_suf: list[str | tuple[str, ...]] = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Cold Resistance",
            f"+{int(t['res'])}% to Lightning Resistance",
        ]
    elif is_ci_profile:
        # CI Belt: ZERO Life, ZERO Chaos Res -> Mana + Flask Mana Recovery / 3x Ele Res (or +STR on str_stack)!
        belt_pre = [
            f"+{_clamp_int(122 * sc, 25, 124)} to maximum Mana",
            f"{_clamp_int(38 * sc, 10, 42)}% increased Flask Mana Recovery rate",
        ]
        belt_suf = [
            f"+{int(t['res'])}% to Fire Resistance",
            f"+{int(t['res'])}% to Cold Resistance",
            f"+{sa_attr_high} to Strength" if sa == "str_stack" else f"+{int(t['res'])}% to Lightning Resistance",
        ]
    else:
        belt_pre = [
            f"+{_clamp_int(162 * sc, 30, 174)} to maximum Life",
            f"+{_clamp_int(320 * sc, 45, 351)} to Armour" if def_profile == "life_armour" else f"+{_clamp_int(114 * sc, 25, 124)} to maximum Mana",
        ]
        if sa == "str_stack":
            belt_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{sa_attr_high} to Strength",
            ]
        elif sa in ("dex_stack", "int_stack"):
            belt_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{int(t['res'])}% to Lightning Resistance",
            ]
        else:
            belt_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{min(cap_single_attr_high, int(t['attr']) + (2 if tier_name == 'endgame' else 0))} to Strength"
                if (def_profile == "life_armour" or int(t["chaos_res"]) == 0)
                else f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance",
            ]
    # An unused endgame belt prefix can mitigate repeated physical hits even
    # on builds without armour bases. ModItem IncreasedPhysicalDamageReductionRating10.
    if tier_name == "endgame" and char_level >= 80 and len(belt_pre) < 3 and not any(
        "to Armour" in mod for mod in belt_pre
    ):
        belt_pre.append("+320 to Armour")
    items.append({
        "slot": "Belt",
        "raw": _make_raw_item("Engine Belt", belt_base, _flatten_affixes(belt_pre, belt_suf), quality=0, implicits=belt_imps),
    })

    # 9. Rings 1 & 2 (+ Ring 3 for Ritualist's AdditionalRingSlot!) — strict <=3P / <=3S + matched Catalysts!
    ring_base = pick_base(
        game_data, "Ring", max_lvl,
        prefer_names=("Prismatic Ring", "Topaz Ring", "Sapphire Ring", "Ruby Ring", "Lazuli Ring", "Iron Ring")
        if (is_ci_profile or sa)
        else ("Prismatic Ring", "Amethyst Ring", "Topaz Ring", "Sapphire Ring", "Ruby Ring", "Lazuli Ring", "Iron Ring"),
    )
    ring_imps = _resolve_base_implicits(game_data, ring_base, tier_name, base_type="Ring")
    ring_life = _clamp_int(cap_ring_life * 0.941 * sc, min(28, cap_ring_life), cap_ring_life)
    ring_mana = _clamp_int(174 * sc, 30, 179)
    r_lo, r_hi = _attack_flat_phys_range(t)

    # Ring 1
    r1_pre: list[str | tuple[str, ...]] = [] if is_ci_profile else [f"+{ring_life} to maximum Life"]
    if sa == "mana_stack":
        r1_pre.append(f"+{ring_mana} to maximum Mana")
        if is_spell and element in ("Lightning", "Cold", "Fire", "Chaos"):
            r1_pre.append(f"{_clamp_int(28 * sc, 8, 30)}% increased {element} Damage")
        elif not is_spell and not is_minion:
            r1_pre.append(f"Adds {r_lo} to {r_hi} Physical Damage to Attacks")
        if is_ci_profile and def_profile == "ci_evasion_es" and len(r1_pre) < 3:
            r1_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
    elif is_spell:
        if element in ("Lightning", "Cold", "Fire", "Chaos"):
            r1_pre.append(f"{_clamp_int(28 * sc, 8, 30)}% increased {element} Damage")
        r1_pre.append(f"+{ring_mana} to maximum Mana")
        if def_profile == "ci_evasion_es":
            r1_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
    elif is_minion:
        r1_pre.append(f"+{ring_mana} to maximum Mana")
        if def_profile == "ci_evasion_es":
            r1_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
    elif off_profile == "elemental_hit":
        rc_lo, rc_hi = _attack_flat_ele_range("Cold", t)
        rf_lo, rf_hi = _attack_flat_ele_range("Fire", t)
        r1_pre.append(f"Adds {rc_lo} to {rc_hi} Cold Damage to Attacks")
        r1_pre.append(f"Adds {rf_lo} to {rf_hi} Fire Damage to Attacks")
        if is_ci_profile:
            if def_profile == "ci_evasion_es":
                r1_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
            else:
                rl_lo, rl_hi = _attack_flat_ele_range("Lightning", t)
                r1_pre.append(f"Adds {rl_lo} to {rl_hi} Lightning Damage to Attacks")
    else:
        r1_pre.append(f"Adds {r_lo} to {r_hi} Physical Damage to Attacks")
        if element in ("Lightning", "Cold", "Fire") and off_profile not in ("bleed", "poison"):
            r_elo, r_ehi = _attack_flat_ele_range(element, t)
            r1_pre.append(f"Adds {r_elo} to {r_ehi} {element} Damage to Attacks")
        elif def_profile in ("life_evasion", "ci_evasion_es"):
            r1_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
        if is_ci_profile and len(r1_pre) < 3:
            r1_pre.append(f"+{ring_mana} to maximum Mana")

    if sa:
        if sa == "str_stack":
            r1_suf: list[str | tuple[str, ...]] = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"+{sa_attr_std} to Strength",
                f"+{sa_all_ring} to all Attributes",
            ]
        elif sa == "dex_stack":
            r1_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{sa_attr_std} to Dexterity",
                f"+{sa_all_ring} to all Attributes",
            ]
        elif sa == "int_stack":
            r1_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{sa_attr_std} to Intelligence",
                f"+{sa_all_ring} to all Attributes",
            ]
        else:
            # mana_stack
            r1_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate",
                f"+{sa_attr_std} to Intelligence",
            ]
        r1_cat = ("Neural" if sa == "mana_stack" else "Adaptive") if cat_q > 0 else None
    else:
        if eff_gb_shield and def_profile == "life_armour":
            r1_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"+{min(cap_single_attr_std, int(t['attr']))} to Strength",
            ]
        elif is_shield_skill and def_profile == "life_armour" and not is_ci_profile and int(t["chaos_res"]) > 0:
            # Tower Shield + Helm + Belt already overcap Fire Res; cap Chaos Res at 75% on Ring 1 (freeing Boots for Farrul's Rune of the Chase!)
            r1_suf = [
                f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance",
                f"+{int(t['res'])}% to Lightning Resistance",
            ]
        elif is_ele_spell and not tier_name.startswith("campaign"):
            # High-mana elemental casters (Spark/Arc/Comet/etc.) convert surplus 5th Fire Res into legal T1 % Mana Regeneration Rate!
            r1_suf = [
                f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate",
                f"+{int(t['res'])}% to Lightning Resistance",
            ]
        else:
            r1_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{int(t['res'])}% to Lightning Resistance",
            ]
        if is_spell:
            r1_suf.append(f"{_clamp_int(20 * sc, 9, 20)}% increased Cast Speed")
        elif is_crit_minion and tier_name in ("mid", "endgame"):
            # ModItem.lua MinionCriticalStrikeChanceRing (<=52%): crit scaling for Frost Mage / Storm Mage / Sniper
            r1_suf.append(f"Minions have {_clamp_int(44 * sc, 23, 52)}% increased Critical Hit Chance")
        elif is_minion:
            r1_suf.append(f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence")
        elif off_profile == "elemental_hit" or is_ci_profile:
            r1_suf.append(f"+{min(cap_all_attr_ring, int(t['all_attr_ring']))} to all Attributes")
        elif float(t["life_leech_pct"]) > 0:
            r1_suf.append(f"Leech {min(7.9, float(t['life_leech_pct'])):g}% of Physical Attack Damage as Life")
        else:
            r1_suf.append(f"+{min(cap_single_attr_std, int(t['attr']))} to Dexterity")

        # Ring 1 Catalyst strictly matches actual mod tags present on Ring 1
        r1_cat = ("Sibilant" if is_spell else ("Neural" if (is_minion and is_ci_profile) else ("Flesh" if is_minion else "Reaver"))) if cat_q > 0 else None

    # Ring 2
    r2_pre: list[str | tuple[str, ...]] = [] if is_ci_profile else [f"+{ring_life} to maximum Life"]
    if sa == "mana_stack":
        r2_pre.append(f"+{ring_mana} to maximum Mana")
        if is_spell and element in ("Lightning", "Cold", "Fire", "Chaos"):
            r2_pre.append(f"{_clamp_int(28 * sc, 8, 30)}% increased {element} Damage")
        elif not is_spell and not is_minion:
            r2_pre.append(f"Adds {r_lo} to {r_hi} Physical Damage to Attacks")
        if is_ci_profile and def_profile == "ci_evasion_es" and len(r2_pre) < 3:
            r2_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
    elif is_spell or is_minion:
        r2_pre.append(f"+{ring_mana} to maximum Mana")
        if is_spell and element in ("Lightning", "Cold", "Fire", "Chaos"):
            r2_pre.append(f"{_clamp_int(28 * sc, 8, 30)}% increased {element} Damage")
        if def_profile == "ci_evasion_es":
            r2_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
    elif off_profile == "elemental_hit":
        rl_lo, rl_hi = _attack_flat_ele_range("Lightning", t)
        rc_lo, rc_hi = _attack_flat_ele_range("Cold", t)
        r2_pre.append(f"Adds {rl_lo} to {rl_hi} Lightning Damage to Attacks")
        r2_pre.append(f"Adds {rc_lo} to {rc_hi} Cold Damage to Attacks")
        if is_ci_profile:
            if def_profile == "ci_evasion_es":
                r2_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
            else:
                r2_pre.append(f"+{ring_mana} to maximum Mana")
    else:
        if element in ("Lightning", "Cold", "Fire") and off_profile not in ("bleed", "poison"):
            r_elo, r_ehi = _attack_flat_ele_range(element, t)
            r2_pre.append(f"Adds {r_elo} to {r_ehi} {element} Damage to Attacks")
        else:
            r2_pre.append(f"Adds {r_lo} to {r_hi} Physical Damage to Attacks")
        if is_ci_profile:
            if def_profile == "ci_evasion_es":
                r2_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating")
            r2_pre.append(f"+{ring_mana} to maximum Mana")

    if sa:
        if sa == "str_stack":
            r2_suf: list[str | tuple[str, ...]] = [
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{sa_attr_std} to Strength",
                f"+{sa_all_ring} to all Attributes",
            ]
        elif sa == "dex_stack":
            r2_suf = [
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{sa_attr_std} to Dexterity",
                f"+{sa_all_ring} to all Attributes",
            ]
        elif sa == "int_stack":
            r2_suf = [
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{sa_attr_std} to Intelligence",
                f"+{sa_all_ring} to all Attributes",
            ]
        else:
            # mana_stack
            r2_suf = [
                f"+{int(t['res'])}% to Cold Resistance",
                f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate",
                f"+{sa_attr_std} to Intelligence",
            ]
        r2_cat = ("Neural" if sa == "mana_stack" else "Adaptive") if cat_q > 0 else None
    else:
        if is_crit_minion and tier_name in ("mid", "endgame"):
            # Ring 2 preserves BOTH Minion Crit Chance + Crit Multi + Lightning Res even when Evergrasping Ring equips into Ring 1 & Bones of Ullr into Boots!
            r2_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"Minions have {_clamp_int(44 * sc, 23, 52)}% increased Critical Hit Chance",
                f"Minions have {_clamp_int(30 * sc, 16, 35)}% increased Critical Damage Bonus",
            ]
        else:
            r2_suf = [
                f"+{int(t['res'])}% to Cold Resistance",
            ]
            if is_spell or is_minion:
                r2_suf.append(f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate")
            elif float(t["mana_leech_pct"]) > 0:
                # Legal PoE2 0.5 Mana Leech on Ring 2 (also works on elemental_hit attacks with Walker of the Wilds keystone!)
                r2_suf.append(f"Leech {min(cap_ring_mana_leech, float(t['mana_leech_pct'])):g}% of Physical Attack Damage as Mana")
            elif off_profile == "elemental_hit":
                r2_suf.append(f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate")
            else:
                r2_suf.append(f"+{int(t['res'])}% to Lightning Resistance")
            if int(t["chaos_res"]) > 0 and not is_ci_profile:
                r2_suf.append(f"+{min(cap_chaos_res, int(t['chaos_res']))}% to Chaos Resistance")
            elif is_ci_profile and is_spell:
                # CI Casters (Spark/Comet/Essence Drain) convert freed Chaos Res suffix on Ring 2 into a 2nd Cast Speed roll!
                r2_suf.append(f"{_clamp_int(20 * sc, 9, 20)}% increased Cast Speed")
            else:
                r2_suf.append(f"+{min(cap_single_attr_std, int(t['attr']))} to Intelligence")

        # Ring 2 Catalyst strictly matches actual mod tags on Ring 2
        r2_cat = ("Neural" if (is_spell or is_minion or is_ci_profile) else ("Reaver" if off_profile == "elemental_hit" else "Flesh")) if cat_q > 0 else None

    def fill_ring_defence(prefixes: list[str | tuple[str, ...]]) -> None:
        # IncreasedEvasionRating9 is a ring prefix. Some spell, minion and
        # single-element attack setups leave this slot empty on both rings.
        if tier_name == "endgame" and char_level >= 70 and len(prefixes) < 3 and not any(
            "to Evasion Rating" in mod for mod in prefixes
        ):
            prefixes.append("+215 to Evasion Rating")

    fill_ring_defence(r1_pre)
    fill_ring_defence(r2_pre)
    items.append({
        "slot": "Ring 1",
        "raw": _make_raw_item("Engine Ring I", ring_base, _flatten_affixes(r1_pre, r1_suf), quality=0, implicits=ring_imps, catalyst=r1_cat, catalyst_quality=cat_q),
    })
    items.append({
        "slot": "Ring 2",
        "raw": _make_raw_item("Engine Ring II", ring_base, _flatten_affixes(r2_pre, r2_suf), quality=0, implicits=ring_imps, catalyst=r2_cat, catalyst_quality=cat_q),
    })

    # Ritualist ascendancy unlocks Ring 3 (3rd Ring Slot!) — Ring All Attributes capped <= 13!
    if asc_low == "ritualist":
        r3_pre: list[str | tuple[str, ...]] = [] if is_ci_profile else [f"+{ring_life} to maximum Life"]
        if sa == "mana_stack":
            r3_pre.append(f"+{ring_mana} to maximum Mana")
            if is_spell and element in ("Lightning", "Cold", "Fire", "Chaos"):
                r3_pre.append(f"{_clamp_int(28 * sc, 8, 30)}% increased {element} Damage")
            elif not is_spell and not is_minion:
                r3_pre.append(f"Adds {r_lo} to {r_hi} Physical Damage to Attacks")
        elif is_spell and element in ("Lightning", "Cold", "Fire", "Chaos"):
            r3_pre.append(f"{_clamp_int(28 * sc, 8, 30)}% increased {element} Damage")
        elif is_spell or is_minion:
            r3_pre.append(f"+{ring_mana} to maximum Mana")
        elif off_profile == "elemental_hit":
            rf_lo, rf_hi = _attack_flat_ele_range("Fire", t)
            rl_lo, rl_hi = _attack_flat_ele_range("Lightning", t)
            r3_pre.append(f"Adds {rf_lo} to {rf_hi} Fire Damage to Attacks")
            r3_pre.append(f"Adds {rl_lo} to {rl_hi} Lightning Damage to Attacks")
        else:
            r3_pre.append(f"Adds {r_lo} to {r_hi} Physical Damage to Attacks")
        if is_ci_profile and len(r3_pre) < 3:
            r3_pre.append(f"+{_clamp_int(215 * sc, 35, 233)} to Evasion Rating" if def_profile == "ci_evasion_es" else f"+{ring_mana} to maximum Mana")
        if sa == "str_stack":
            r3_suf: list[str | tuple[str, ...]] = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{sa_attr_std} to Strength",
                f"+{sa_all_ring} to all Attributes",
            ]
        elif sa == "dex_stack":
            r3_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"+{sa_attr_std} to Dexterity",
                f"+{sa_all_ring} to all Attributes",
            ]
        elif sa == "int_stack":
            r3_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"+{sa_attr_std} to Intelligence",
                f"+{sa_all_ring} to all Attributes",
            ]
        elif sa == "mana_stack":
            r3_suf = [
                f"+{int(t['res'])}% to Lightning Resistance",
                f"{min(cap_mana_regen, int(t['mana_regen_pct']))}% increased Mana Regeneration Rate",
                f"+{sa_attr_std} to Intelligence",
            ]
        else:
            r3_suf = [
                f"+{int(t['res'])}% to Fire Resistance",
                f"+{int(t['res'])}% to Cold Resistance",
                f"+{min(cap_all_attr_ring, int(t['all_attr_ring']))} to all Attributes",
            ]
        r3_cat = ("Neural" if sa == "mana_stack" else "Adaptive") if cat_q > 0 else None
        fill_ring_defence(r3_pre)
        items.append({
            "slot": "Ring 3",
            "raw": _make_raw_item("Engine Ring III", ring_base, _flatten_affixes(r3_pre, r3_suf), quality=0, implicits=ring_imps, catalyst=r3_cat, catalyst_quality=cat_q),
        })

    # Shadow Assassin's Prospero's Blade unlocks Prospero's Coin 1 & 2 (PoB2 PR #2732 auto-gates behind EnableProsperosCoins!)
    if asc_low == "assassin" and "Prospero's Coin" in game_data.bases_by_type and not tier_name.startswith("campaign"):
        g_tags_low = {tg.lower() for tg in main_gem.tags}
        is_cd_or_trap = "trap" in g_tags_low or getattr(main_gem, "cooldown", 0.0) > 0
        if is_cd_or_trap:
            c1_pre = f"{_clamp_int(14 * sc, 10, 15)}% increased Cooldown Recovery Rate"
        elif off_profile in ("poison", "ignite", "bleed"):
            c1_pre = f"{_clamp_int(23 * sc, 12, 25)}% increased Magnitude of Ailments you inflict"
        elif off_profile == "chaos_dot":
            c1_pre = f"{_clamp_int(29 * sc, 15, 31)}% increased Chaos Damage"
        else:
            c1_pre = f"{_clamp_int(26 * sc, 14, 28)}% increased Critical Damage Bonus"

        used_dex_lvl = False
        if "dexterity" in g_tags_low:
            c1_suf = "+1 to Level of all Skills with a Dexterity requirement"
            used_dex_lvl = True
        elif "intelligence" in g_tags_low:
            c1_suf = "+1 to Level of all Skills with an Intelligence requirement"
        else:
            c1_suf = "+1 to Level of all Skills with a Strength requirement"

        c2_pre = f"{_clamp_int(23 * sc, 12, 25)}% increased Global Armour, Evasion and Energy Shield"
        if used_dex_lvl and "intelligence" in g_tags_low:
            c2_suf = "+1 to Level of all Skills with an Intelligence requirement"
        elif is_cd_or_trap:
            c2_suf = f"{_clamp_int(19 * sc, 15, 20)}% increased Cooldown Recovery Rate"
        else:
            c2_suf = f"{_clamp_int(29 * sc, 25, 30)}% of Evasion Rating also grants Elemental Damage reduction"  # 1.0.1

        items.append({
            "slot": "Prospero's Coin 1",
            "raw": f"Rarity: MAGIC\nProspero's Coin\nProspero's Coin\nImplicits: 0\n{c1_pre}\n{c1_suf}",
        })
        items.append({
            "slot": "Prospero's Coin 2",
            "raw": f"Rarity: MAGIC\nProspero's Coin\nProspero's Coin\nImplicits: 0\n{c2_pre}\n{c2_suf}",
        })

    # 10. Flasks & Charms (PoE2 0.5 Saturated T1 Life/Mana Flasks + Experimenter's Charms with real Implicits!)
    if not tier_name.startswith("campaign"):
        if def_profile not in ("ci_es", "ci_evasion_es"):
            items.append({
                "slot": "Flask 1",
                "raw": "Rarity: MAGIC\nSaturated Ultimate Life Flask\nUltimate Life Flask\nQuality: 20\nImplicits: 0\n78% increased Amount Recovered",
            })
        items.append({
            "slot": "Flask 2",
            "raw": "Rarity: MAGIC\nSaturated Ultimate Mana Flask\nUltimate Mana Flask\nQuality: 20\nImplicits: 0\n78% increased Amount Recovered",
        })
        items.append({
            "slot": "Charm 1",
            "raw": "Rarity: MAGIC\nExperimenter's Thawing Charm of the Brewer\nThawing Charm\nImplicits: 1\nUsed when you become Frozen\n38% increased Duration\n28% reduced Charges per use",
        })
        items.append({
            "slot": "Charm 2",
            "raw": "Rarity: MAGIC\nExperimenter's Stone Charm of the Brewer\nStone Charm\nImplicits: 1\nUsed when you become Stunned\n38% increased Duration\n28% reduced Charges per use",
        })
        if tier_name in ("mid", "endgame"):
            items.append({
                "slot": "Charm 3",
                "raw": "Rarity: MAGIC\nExperimenter's Staunching Charm of the Brewer\nStaunching Charm\nImplicits: 1\nUsed when you start Bleeding\n38% increased Duration\n28% reduced Charges per use",
            })
        items = cap_charms_to_belt(items)

    # Martial Artist ascendancy unlocks 5 Character Chakra Rune slots (ALL must have canSocketInChakraSlots=true & respect limit=1!)
    character_runes: dict[str, str] = {}
    if asc_low == "martial artist" and rune_tier != "none":
        if sa:
            ch_r = _stat_rune_for_axis(sa, rune_tier, tier_name, prefer_mana_regen=False)
            ch_r2 = _stat_rune_for_axis(sa, rune_tier, tier_name, prefer_mana_regen=True) if sa == "mana_stack" else ch_r
            character_runes = {
                "Helmet Rune #1": ch_r,
                "Body Armour Rune #1": ch_r,
                "Body Armour Rune #2": ch_r,
                "Gloves Rune #1": ch_r2,
                "Boots Rune #1": ch_r,
            }
        elif rune_tier == "soul_core":
            character_runes = {
                "Helmet Rune #1": "Perfect Mind Rune" if is_ci_profile else "Perfect Body Rune",
                "Body Armour Rune #1": "Craiceann's Rune of Recovery",
                "Body Armour Rune #2": "Perfect Adept Rune",
                "Gloves Rune #1": "The Greatwolf's Rune of Claws",
                "Boots Rune #1": "Farrul's Rune of the Chase",
            }
        elif rune_tier == "greater":
            character_runes = {
                "Helmet Rune #1": "Greater Mind Rune" if is_ci_profile else "Greater Body Rune",
                "Body Armour Rune #1": "Greater Mind Rune" if is_ci_profile else "Greater Body Rune",
                "Body Armour Rune #2": "Greater Adept Rune",
                "Gloves Rune #1": "Greater Storm Rune",
                "Boots Rune #1": "Greater Glacial Rune",
            }
        else:
            character_runes = {
                "Helmet Rune #1": "Mind Rune" if is_ci_profile else "Body Rune",
                "Body Armour Rune #1": "Mind Rune" if is_ci_profile else "Body Rune",
                "Body Armour Rune #2": "Adept Rune",
                "Gloves Rune #1": "Storm Rune",
                "Boots Rune #1": "Glacial Rune",
            }

    jewel_pool = synthesize_rare_jewel_pool(main_gem, def_profile, tier_name, off_profile, count=4, stat_axis=sa)
    jewel_raw = jewel_pool[0] if jewel_pool else ""

    est_div = _estimate_structural_rare_cost(
        base_cost=float(t["cost_div"]),
        tier_name=tier_name,
        items=items,
        weapon_type=weapon_type,
        def_profile=def_profile,
        character_runes=character_runes,
    )
    # Zero is the existing self-found/campaign sentinel. For a trade cap
    # rebuild actual items at the next affordable tier. Never discount the
    # same items just because the caller supplied a lower ceiling.
    if max_divines == 0:
        est_div = 0.
    elif max_divines is not None and est_div > max_divines:
        lower = {"endgame": "mid", "mid": "starter", "starter": "super_budget"}.get(tier_name)
        if lower:
            return synthesize_gear_plan(
                game_data, main_gem, tier_name=lower, char_level=char_level,
                economy=economy, max_divines=max_divines, ascendancy_name=ascendancy_name,
                defense_profile_override=def_profile, offense_profile_override=off_profile,
                force_hollow_palm=force_hollow_palm, excluded_notables=excluded_notables,
                empty_offhand=empty_offhand, giants_blood_shield=giants_blood_shield,
                dual_wield=dual_wield, weapon_type_override=weapon_type_override,
                explore_offhand=explore_offhand, base_trace=base_trace,
                stat_axis=stat_axis, allocated_nodes=allocated_nodes,
            )

    if tier_name.startswith("campaign") and char_level <= 55:
        items = _sanitize_campaign_rare_items(items, char_level, weapon_type=weapon_type)

    return GearPlan(
        items=items,
        estimated_divines=est_div,
        rare_tier=tier_name,
        weapon_type=weapon_type,
        defense_profile=def_profile,
        offense_profile=off_profile,
        jewel_raw=jewel_raw,
        anoint_notable=anoint_notable,
        character_runes=character_runes,
        empty_offhand=eff_empty_offhand,
        jewel_pool=jewel_pool,
        giants_blood_shield=eff_gb_shield,
        dual_wield=eff_dual_wield,
        stat_axis=sa,
    )


def _tree_has_empty_offhand_keystone(game_data: GameData | None) -> bool:
    """Return True iff the loaded passive tree actually defines a non-unarmed empty-offhand enabler (e.g. Dance with Death)."""
    if game_data is None:
        return False
    for nd in game_data.nodes.values():
        if not isinstance(nd, dict):
            continue
        nlow = str(nd.get("name", "")).strip().lower()
        if nlow == "dance with death":
            return True
        st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
        if "empty off-hand" in st_low or "no off-hand" in st_low:
            return True
    return False


def has_empty_offhand_enabler(
    game_data: GameData | None,
    nodes: list[int] | tuple[int, ...] | set[int] | None,
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> bool:
    """Return True iff allocated passives or equipped items explicitly require/reward an empty off-hand."""
    if game_data is not None and nodes:
        for nid in nodes:
            nd = game_data.nodes.get(int(nid))
            if not isinstance(nd, dict):
                continue
            nlow = str(nd.get("name", "")).strip().lower()
            if nlow in ("dance with death", "hollow palm technique"):
                return True
            st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
            if "empty off-hand" in st_low or "no off-hand" in st_low or "while unarmed" in st_low:
                return True
    for it in (items or ()):
        raw_low = str(it.get("raw", "")).lower()
        if "empty off-hand" in raw_low or "off-hand is empty" in raw_low or "while unarmed" in raw_low:
            return True
    return False


def ensure_legal_offhand(
    game_data: GameData | None,
    gear_plan: GearPlan,
    main_gem: GemInfo,
    *,
    nodes: list[int] | tuple[int, ...] | set[int] | None = None,
    char_level: int = 95,
    ascendancy_name: str = "",
) -> GearPlan:
    """Guarantee a legal `Weapon 2` (Focus / Shield / offhand weapon / Quiver) on non-2H, non-Hollow-Palm builds.

    Preserves empty off-hand strictly when:
    - `weapon_type` is Unarmed / Hollow Palm (`Unarmed`, `None`, `""`), OR
    - `weapon_type` is a 2H weapon (except `Bow` which equips a Quiver, and Varashta `Staff` which equips a Focus), OR
    - `nodes` / `items` explicitly allocate an empty-offhand enabler (`Dance with Death`, `Hollow Palm Technique`).
    """
    if game_data is None:
        return gear_plan
    wtype = (gear_plan.weapon_type or "").strip()
    if wtype in ("", "Unarmed", "None"):
        return gear_plan
    asc_low = (ascendancy_name or "").strip().lower()
    is_2h_no_offhand = (
        wtype in TWO_HAND_WEAPON_TYPES
        and wtype != "Bow"
        and not gear_plan.giants_blood_shield
        and not (wtype == "Staff" and asc_low == "disciple of varashta")
    )
    if is_2h_no_offhand:
        return gear_plan
    has_w2 = any(it.get("slot") == "Weapon 2" and str(it.get("raw", "")).strip() for it in (gear_plan.items or ()))
    if has_w2 and not gear_plan.empty_offhand:
        return gear_plan
    if has_empty_offhand_enabler(game_data, nodes, gear_plan.items):
        return gear_plan

    prefer_dw = bool(gear_plan.dual_wield) or (
        wtype in ("Dagger", "Claw", "One Hand Sword") and "attack" in set(main_gem.tags)
    )
    tier_name = gear_plan.rare_tier or ("endgame" if char_level >= 85 else ("mid" if char_level >= 72 else "starter"))
    rebuilt = synthesize_gear_plan(
        game_data,
        main_gem,
        tier_name=tier_name,
        char_level=char_level,
        ascendancy_name=ascendancy_name,
        defense_profile_override=gear_plan.defense_profile or None,
        offense_profile_override=gear_plan.offense_profile or None,
        empty_offhand=False,
        giants_blood_shield=gear_plan.giants_blood_shield,
        dual_wield=prefer_dw,
        weapon_type_override=wtype,
        stat_axis=gear_plan.stat_axis,
    )
    w2_items = [dict(it) for it in rebuilt.items if it.get("slot") in ("Weapon 2", "Weapon 2 Swap")]
    if not w2_items:
        return gear_plan
    kept_items = [dict(it) for it in (gear_plan.items or ()) if it.get("slot") not in ("Weapon 2", "Weapon 2 Swap")]
    w1_pos = next((i for i, it in enumerate(kept_items) if it.get("slot") in ("Weapon 1 Swap", "Weapon 1")), -1)
    insert_at = (w1_pos + 1) if w1_pos >= 0 else 0
    new_items = kept_items[:insert_at] + w2_items + kept_items[insert_at:]
    return replace(
        gear_plan,
        items=new_items,
        empty_offhand=False,
        dual_wield=bool(gear_plan.dual_wield or rebuilt.dual_wield),
    )


def optimize_weapon_base_pob(
    worker: Any,
    game_data: GameData,
    gear_plan: GearPlan,
    char_level: int = 95,
    max_candidates: int = 8,
    payoff_ctx: Any = None,
    base_spec: dict[str, Any] | None = None,
) -> tuple[GearPlan, bool]:
    """Run a live ~25ms PoB2 weapon-base tournament across top level-eligible bases via `ENGINE_SCORE_ITEMS`.

    Grafts the synthesized rare affixes/runes of `Weapon 1` onto up to `max_candidates` distinct
    bases (covering top Crit, Attack Speed, Base Damage, and distinct Implicits) and keeps the
    PoB2-measured winner without relying on hardcoded base-name priority tuples.
    When `payoff_ctx` is active (`payoff_ctx.kind != "none"`) and `base_spec` is provided, scores the top
    weapon bases on joint driver+payoff output via `driver_payoff.apply_joint_stats_to_eval`.
    """
    if not hasattr(worker, "score_items") or gear_plan.weapon_type in ("Unarmed", "None", ""):
        return gear_plan, False
    w1_idx = next(
        (
            i for i, it in enumerate(gear_plan.items)
            if it.get("slot") == "Weapon 1" and "Rarity: UNIQUE" not in str(it.get("raw", ""))
        ),
        None,
    )
    if w1_idx is None:
        return gear_plan, False

    wtype = gear_plan.weapon_type
    if wtype == "Quarterstaff":
        pool = [
            b for b in game_data.bases_by_type.get("Staff", [])
            if (b.get("subType") == "Warstaff" or "quarterstaff" in str(b.get("name", "")).lower())
            and not _is_excluded_special_base(b)
            and int(b.get("reqLevel", 1)) <= char_level
        ]
    elif wtype == "Staff":
        pool = [
            b for b in game_data.bases_by_type.get("Staff", [])
            if b.get("subType") != "Warstaff"
            and "quarterstaff" not in str(b.get("name", "")).lower()
            and not _is_excluded_special_base(b)
            and int(b.get("reqLevel", 1)) <= char_level
        ]
    elif wtype in ("TrapTool", "Trap"):
        tb = "Trap" if "Trap" in game_data.bases_by_type else "TrapTool"
        pool = [
            b for b in game_data.bases_by_type.get(tb, [])
            if not _is_excluded_special_base(b) and int(b.get("reqLevel", 1)) <= char_level
        ]
    else:
        pool = [
            b for b in game_data.bases_by_type.get(wtype, [])
            if not _is_excluded_special_base(b) and int(b.get("reqLevel", 1)) <= char_level
        ]
    if len(pool) <= 1:
        return gear_plan, False

    w1_raw = str(gear_plan.items[w1_idx].get("raw", ""))
    lines = w1_raw.splitlines()
    if len(lines) < 4 or not lines[0].startswith("Rarity:"):
        return gear_plan, False
    cur_base_name = lines[2].strip()
    imp_idx = next((i for i, ln in enumerate(lines) if ln.startswith("Implicits:")), None)
    if imp_idx is None:
        return gear_plan, False
    try:
        old_imp_cnt = int(lines[imp_idx].split(":", 1)[1].strip())
    except Exception:
        old_imp_cnt = 0
    explicit_text = "\n".join(lines[imp_idx + 1 + max(0, old_imp_cnt) :])
    if wtype in ("Wand", "Staff"):
        pool = [b for b in pool if _base_allows_explicit_mods(b, explicit_text)]
    if len(pool) <= 1:
        return gear_plan, False

    def _wep_stats(b: dict[str, Any]) -> tuple[float, float, float]:
        wp = b.get("weapon") or {}
        pavg = 0.5 * (float(wp.get("PhysicalMin", 0) or 0) + float(wp.get("PhysicalMax", 0) or 0))
        aps = float(wp.get("AttackRateBase", 1.0) or 1.0)
        crit = float(wp.get("CritChanceBase", 5.0) or 5.0)
        return pavg * aps, crit, aps

    # Select diverse top candidates: top reqLevel, top DPS, top Crit, top APS, and distinct implicits
    chosen_bases: list[dict[str, Any]] = []
    seen_bnames: set[str] = set()
    for sorter in (
        lambda b: (int(b.get("reqLevel", 1)), _wep_stats(b)[0]),
        lambda b: (_wep_stats(b)[1], int(b.get("reqLevel", 1))),
        lambda b: (_wep_stats(b)[0], int(b.get("reqLevel", 1))),
        lambda b: (_wep_stats(b)[2], int(b.get("reqLevel", 1))),
    ):
        for b in sorted(pool, key=sorter, reverse=True)[:4]:
            bn = str(b.get("name", ""))
            if bn and bn not in seen_bnames:
                chosen_bases.append(b)
                seen_bnames.add(bn)
            if len(chosen_bases) >= max_candidates:
                break
        if len(chosen_bases) >= max_candidates:
            break

    lookup_btype = (
        "Staff"
        if wtype in ("Quarterstaff", "Staff")
        else (("Trap" if "Trap" in game_data.bases_by_type else "TrapTool") if wtype in ("Trap", "TrapTool") else wtype)
    )
    rare_tier = gear_plan.rare_tier or "endgame"
    cands_payload: list[dict[str, Any]] = []
    raw_by_base: dict[str, str] = {}
    for b in chosen_bases:
        bname = str(b.get("name", "")).strip()
        if not bname or bname == cur_base_name:
            continue
        cand_raw = swap_rare_item_base_raw(game_data, w1_raw, bname, lookup_btype, tier_name=rare_tier)
        if not cand_raw:
            continue
        raw_by_base[bname] = cand_raw
        cands_payload.append({"id": bname, "slot": "Weapon 1", "raw": cand_raw})

    if not cands_payload:
        return gear_plan, False
    res = worker.score_items(cands_payload)
    if not res.get("ok") or not res.get("baseline"):
        return gear_plan, False

    valid_scores: list[tuple[float, str]] = []
    for bname, sc in (res.get("scores") or {}).items():
        if not isinstance(sc, dict) or bname not in raw_by_base:
            continue
        if float(sc.get("reqDeficit", 0.0) or 0.0) > 0.0:
            continue
        if float(sc.get("spiritUnreserved", 0.0) or 0.0) < -0.5:
            continue
        valid_scores.append((float(sc.get("dps", 0.0) or 0.0), bname))

    base_dps = float(res["baseline"].get("dps", 0.0) or 0.0)
    best_bname = ""
    best_dps = base_dps * 1.005
    for cdps, bname in valid_scores:
        if cdps > best_dps:
            best_dps = cdps
            best_bname = bname

    # When a driver+payoff context is active, re-score the top 3 valid bases on joint driver+payoff output.
    if (
        payoff_ctx is not None
        and getattr(payoff_ctx, "kind", "none") != "none"
        and base_spec is not None
        and hasattr(worker, "evaluate_spec")
        and valid_scores
    ):
        try:
            from .driver_payoff import apply_joint_stats_to_eval
            from .rotation_optimizer import mana_sustainability_factor
        except ImportError:
            apply_joint_stats_to_eval = None
            mana_sustainability_factor = None

        driver_gem = getattr(payoff_ctx, "driver_gem", None)
        if apply_joint_stats_to_eval is not None and driver_gem is not None:
            needs_witness = bool(getattr(payoff_ctx, "needs_group_witness", False))

            def _joint_score(spec_in: dict[str, Any]) -> float:
                ev = worker.evaluate_spec(
                    dict(spec_in, includeGroupWitness=needs_witness, includeExports=False)
                )
                if not ev.ok or ev.stats.spirit_unreserved < -0.5:
                    return 0.0
                if (
                    ev.stats.req_str > ev.stats.str_val + 0.5
                    or ev.stats.req_dex > ev.stats.dex_val + 0.5
                    or ev.stats.req_int > ev.stats.int_val + 0.5
                ):
                    return 0.0
                ev_adj = apply_joint_stats_to_eval(game_data, driver_gem, ev, payoff_ctx)
                st_adj = ev_adj.stats
                if mana_sustainability_factor is not None and st_adj.speed > 0:
                    mf = mana_sustainability_factor(st_adj.mana_cost, st_adj.speed, st_adj)[0]
                    return st_adj.effective_dps * mf
                return st_adj.effective_dps

            base_joint = _joint_score(base_spec)
            top_names = [bn for _, bn in sorted(valid_scores, key=lambda x: (-x[0], x[1]))[:3]]
            joint_best_name = ""
            joint_best_val = base_joint * 1.005
            for bname in top_names:
                cand_raw = raw_by_base[bname]
                cand_items = []
                for it in base_spec.get("items") or ():
                    sl = it.get("slot")
                    if sl == "Weapon 1" or (sl == "Weapon 1 Swap" and it.get("raw") == w1_raw):
                        cand_items.append(dict(it, raw=cand_raw))
                    else:
                        cand_items.append(it)
                jval = _joint_score(dict(base_spec, items=cand_items))
                if jval > joint_best_val:
                    joint_best_val = jval
                    joint_best_name = bname
            best_bname = joint_best_name

    if not best_bname or best_bname not in raw_by_base:
        return gear_plan, False

    win_raw = raw_by_base[best_bname]
    new_items = [dict(it) for it in gear_plan.items]
    old_w1_raw = new_items[w1_idx]["raw"]
    new_items[w1_idx]["raw"] = win_raw
    for it in new_items:
        if it.get("slot") == "Weapon 1 Swap" and it.get("raw") == old_w1_raw:
            it["raw"] = win_raw
    updated = replace(gear_plan, items=new_items)
    return updated, True
